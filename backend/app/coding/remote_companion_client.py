"""Client library in IRIS backend to interact with Remote Execution Companion (Google Colab / Cloud)."""
from __future__ import annotations

import json
import os
from typing import Any, AsyncIterator

import httpx

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("iris.coding.remote_companion_client")


class RemoteCompanionError(RuntimeError):
    """Raised when an operation on the remote companion fails."""


class RemoteCompanionUnavailableError(RemoteCompanionError):
    """Raised when the remote companion runtime is unreachable, sleeping, or disconnected."""


class RemoteCompanionAuthError(RemoteCompanionError):
    """Raised when authentication with the remote companion fails."""


def _is_cloudflare_tunnel_offline(status_code: int, body: str) -> bool:
    if status_code in (502, 503, 504, 530):
        return True
    lower = body.lower()
    return "error code: 1033" in lower or "argo tunnel" in lower or "tunnel" in lower and "unavailable" in lower


class RemoteCompanionClient:
    """Communicates with the Remote Execution Companion (Google Colab / Cloudflare Tunnel / Docker)."""

    def __init__(self, base_url: str | None = None, secret_token: str | None = None, timeout: float = 30.0) -> None:
        self.base_url = (
            base_url
            or os.getenv("REMOTE_COMPANION_URL")
            or getattr(settings, "remote_companion_url", None)
            or "http://localhost:7860"
        ).rstrip("/")
        self.secret_token = (
            secret_token
            or os.getenv("IRIS_COMPANION_SECRET")
            or getattr(settings, "iris_companion_secret", None)
            or "dev-secret-token"
        )
        self.timeout = timeout

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.secret_token}",
            "Content-Type": "application/json",
        }

    def _raise_for_http_error(self, action: str, resp: httpx.Response) -> None:
        text = resp.text[:500]
        if resp.status_code in (401, 403):
            raise RemoteCompanionAuthError(
                f"{action} rejected by remote companion authentication (HTTP {resp.status_code}). "
                "Verify IRIS_COMPANION_SECRET matches your Colab companion."
            )
        if _is_cloudflare_tunnel_offline(resp.status_code, text):
            raise RemoteCompanionUnavailableError(
                f"Google Colab remote companion at {self.base_url} is offline or sleeping (HTTP {resp.status_code}). "
                "Open the Colab notebook, run the companion cell, and retry."
            )
        if resp.status_code == 500 and "insecure companion secret" in text.lower():
            raise RemoteCompanionAuthError(
                "Remote companion rejected the default insecure secret in production mode."
            )
        raise RemoteCompanionError(f"{action} failed (HTTP {resp.status_code}): {text}")

    async def health(self) -> dict[str, Any]:
        """Check status and readiness of remote companion."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"{self.base_url}/health")
                if resp.status_code != 200:
                    self._raise_for_http_error("Health check", resp)
                return resp.json()
        except RemoteCompanionError:
            raise
        except httpx.TimeoutException as exc:
            raise RemoteCompanionUnavailableError(
                f"Timed out connecting to remote companion at {self.base_url}."
            ) from exc
        except httpx.RequestError as exc:
            raise RemoteCompanionUnavailableError(
                f"Cannot reach remote companion at {self.base_url}: {type(exc).__name__}"
            ) from exc

    async def ready(self) -> dict[str, Any]:
        """Check if remote companion has git available and storage is writable."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"{self.base_url}/ready")
                if resp.status_code != 200:
                    self._raise_for_http_error("Readiness check", resp)
                return resp.json()
        except RemoteCompanionError:
            raise
        except httpx.TimeoutException as exc:
            raise RemoteCompanionUnavailableError(
                f"Timed out checking readiness at {self.base_url}."
            ) from exc
        except httpx.RequestError as exc:
            raise RemoteCompanionUnavailableError(
                f"Cannot reach remote companion at {self.base_url}: {type(exc).__name__}"
            ) from exc

    async def check_runtime_status(self) -> dict[str, Any]:
        """Probe remote companion health and readiness, returning factual runtime state."""
        try:
            health_data = await self.health()
        except RemoteCompanionAuthError as exc:
            return {
                "available": False,
                "reachable": True,
                "ready": False,
                "status": "auth_error",
                "companion_url": self.base_url,
                "antigravity_available": False,
                "git": None,
                "detail": str(exc),
                "error": str(exc),
            }
        except RemoteCompanionError as exc:
            return {
                "available": False,
                "reachable": False,
                "ready": False,
                "status": "unavailable",
                "companion_url": self.base_url,
                "antigravity_available": False,
                "git": None,
                "detail": str(exc),
                "error": str(exc),
            }

        try:
            ready_data = await self.ready()
            is_ready = bool(ready_data.get("ready"))
        except RemoteCompanionError as exc:
            return {
                "available": False,
                "reachable": True,
                "ready": False,
                "status": "degraded",
                "companion_url": self.base_url,
                "git": health_data.get("git"),
                "antigravity": health_data.get("antigravity"),
                "antigravity_available": bool(health_data.get("antigravity_available")),
                "active_tasks_count": health_data.get("active_tasks_count", 0),
                "detail": str(exc),
                "error": str(exc),
            }

        agy_avail = bool(health_data.get("antigravity_available") or health_data.get("codex_available"))
        detail_msg = (
            None
            if (is_ready and agy_avail)
            else "Remote companion is online, but no coding engine CLI ('agy' or 'codex') was detected."
        )
        return {
            "available": bool(is_ready and agy_avail),
            "reachable": True,
            "ready": is_ready,
            "status": "ready" if is_ready and agy_avail else "degraded",
            "companion_url": self.base_url,
            "git": health_data.get("git"),
            "antigravity": health_data.get("antigravity"),
            "antigravity_available": agy_avail,
            "active_tasks_count": health_data.get("active_tasks_count", 0),
            "detail": detail_msg,
            "error": detail_msg,
        }

    async def provision_workspace(
        self,
        workspace_id: str,
        repo_url: str,
        branch: str = "main",
        github_pat: str | None = None,
    ) -> dict[str, Any]:
        """Clone repository and provision isolated workspace in the remote container."""
        payload = {
            "workspace_id": workspace_id,
            "repo_url": repo_url,
            "branch": branch,
            "github_pat": github_pat,
        }
        try:
            async with httpx.AsyncClient(timeout=max(self.timeout, 60.0)) as client:
                resp = await client.post(
                    f"{self.base_url}/api/workspaces/provision",
                    headers=self.headers,
                    json=payload,
                )
                if resp.status_code != 200:
                    self._raise_for_http_error("Workspace provisioning", resp)
                return resp.json()
        except RemoteCompanionError:
            raise
        except httpx.TimeoutException as exc:
            raise RemoteCompanionUnavailableError(
                f"Workspace provisioning timed out connecting to {self.base_url}."
            ) from exc
        except httpx.RequestError as exc:
            raise RemoteCompanionUnavailableError(
                f"Cannot reach remote companion at {self.base_url}: {type(exc).__name__}"
            ) from exc

    async def execute_task_stream(
        self,
        workspace_id: str,
        task_id: str,
        prompt: str,
        task_branch: str,
        conversation_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream real-time NDJSON events from remote companion."""
        payload = {
            "task_id": task_id,
            "prompt": prompt,
            "task_branch": task_branch,
            "conversation_id": conversation_id,
        }
        stream_timeout = httpx.Timeout(connect=12.0, read=120.0, write=15.0, pool=10.0)
        try:
            async with httpx.AsyncClient(timeout=stream_timeout) as client:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/api/workspaces/{workspace_id}/execute",
                    headers=self.headers,
                    json=payload,
                ) as response:
                    if response.status_code != 200:
                        await response.aread()
                        self._raise_for_http_error("Execution dispatch", response)
                    async for line in response.aiter_lines():
                        line = line.strip()
                        if line:
                            try:
                                yield json.loads(line)
                            except json.JSONDecodeError:
                                yield {"event": "raw_log", "text": line}
        except RemoteCompanionError:
            raise
        except httpx.TimeoutException as exc:
            raise RemoteCompanionUnavailableError(
                "Remote execution stream timed out waiting for Colab output."
            ) from exc
        except httpx.RequestError as exc:
            raise RemoteCompanionUnavailableError(
                f"Connection to Google Colab companion lost during execution: {type(exc).__name__}"
            ) from exc

    async def stop(self, workspace_id: str) -> dict[str, Any]:
        """Terminate active execution processes on remote companion."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    f"{self.base_url}/api/workspaces/{workspace_id}/stop",
                    headers=self.headers,
                )
                return resp.json() if resp.status_code == 200 else {"stopped": False, "error": resp.text}
        except httpx.RequestError as exc:
            return {"stopped": False, "error": f"Companion unreachable: {type(exc).__name__}"}

    async def get_diff(self, workspace_id: str) -> dict[str, Any]:
        """Fetch changed files, diff stat, and unified diff from remote workspace."""
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.get(
                    f"{self.base_url}/api/workspaces/{workspace_id}/diff",
                    headers=self.headers,
                )
                if resp.status_code != 200:
                    self._raise_for_http_error("Diff retrieval", resp)
                return resp.json()
        except RemoteCompanionError:
            raise
        except httpx.RequestError as exc:
            raise RemoteCompanionUnavailableError(
                f"Cannot retrieve diff from remote companion: {type(exc).__name__}"
            ) from exc

    async def checkpoint(self, workspace_id: str) -> dict[str, Any]:
        """Capture in-flight uncommitted patch for durable persistence."""
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(
                    f"{self.base_url}/api/workspaces/{workspace_id}/checkpoint",
                    headers=self.headers,
                )
                if resp.status_code != 200:
                    self._raise_for_http_error("Checkpoint", resp)
                return resp.json()
        except RemoteCompanionError:
            raise
        except httpx.RequestError as exc:
            raise RemoteCompanionUnavailableError(
                f"Cannot checkpoint remote companion workspace: {type(exc).__name__}"
            ) from exc

    async def restore(
        self,
        workspace_id: str,
        branch: str,
        patch: str | None = None,
        expected_hash: str | None = None,
    ) -> dict[str, Any]:
        """Restore uncommitted patch into workspace with optional hash verification."""
        payload: dict[str, Any] = {"branch": branch, "patch": patch}
        if expected_hash:
            payload["expected_hash"] = expected_hash
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(
                    f"{self.base_url}/api/workspaces/{workspace_id}/restore",
                    headers=self.headers,
                    json=payload,
                )
                if resp.status_code != 200:
                    self._raise_for_http_error("Workspace restore", resp)
                return resp.json()
        except RemoteCompanionError:
            raise
        except httpx.RequestError as exc:
            raise RemoteCompanionUnavailableError(
                f"Cannot restore remote workspace: {type(exc).__name__}"
            ) from exc

    async def commit(
        self,
        workspace_id: str,
        message: str,
        author_name: str = "IRIS Coding Co-worker",
        author_email: str = "coworker@iris.dev",
    ) -> dict[str, Any]:
        """Commit changes on remote task branch."""
        payload = {
            "message": message,
            "author_name": author_name,
            "author_email": author_email,
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(
                    f"{self.base_url}/api/workspaces/{workspace_id}/commit",
                    headers=self.headers,
                    json=payload,
                )
                if resp.status_code != 200:
                    self._raise_for_http_error("Commit", resp)
                return resp.json()
        except RemoteCompanionError:
            raise
        except httpx.RequestError as exc:
            raise RemoteCompanionUnavailableError(
                f"Cannot commit on remote workspace: {type(exc).__name__}"
            ) from exc

    async def push(self, workspace_id: str, branch: str, github_pat: str) -> dict[str, Any]:
        """Push approved commit to GitHub repository."""
        payload = {"branch": branch, "github_pat": github_pat}
        try:
            async with httpx.AsyncClient(timeout=max(self.timeout, 60.0)) as client:
                resp = await client.post(
                    f"{self.base_url}/api/workspaces/{workspace_id}/push",
                    headers=self.headers,
                    json=payload,
                )
                if resp.status_code != 200:
                    self._raise_for_http_error("Push", resp)
                return resp.json()
        except RemoteCompanionError:
            raise
        except httpx.RequestError as exc:
            raise RemoteCompanionUnavailableError(
                f"Cannot push from remote workspace: {type(exc).__name__}"
            ) from exc
