"""Application configuration.

All runtime configuration is loaded from environment variables (optionally via
a local `.env` file). Nothing here is ever hard-coded elsewhere in the app.
"""

import json
import os
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import AliasChoices, Field, PrivateAttr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent.parent
LOCAL_TOKEN_FILE = BASE_DIR / ".iris_local_token"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- App ---
    environment: str = "development"
    log_level: str = "INFO"
    default_timezone: str = "Asia/Kolkata"
    api_prefix: str = "/api"

    # --- Database ---
    database_url: str = "sqlite:///./iris.db"

    # --- Security & Network ---
    secret_key: str | None = None
    iris_api_token: str | None = None
    local_dev_auto_auth: bool = Field(
        default=True,
        validation_alias=AliasChoices("IRIS_LOCAL_AUTO_AUTH", "LOCAL_DEV_AUTO_AUTH", "local_dev_auto_auth"),
    )
    cors_origins: list[str] = []
    allowed_extension_ids: str = ""
    allowed_hosts: str = ""
    iris_local_vision_model: str | None = None
    ollama_base_url: str = "http://127.0.0.1:11434"

    _cached_local_token: str | None = PrivateAttr(default=None)

    # --- AI ---
    # Which backend serves the model. Any OpenAI-compatible endpoint works:
    # nvidia | openai | openrouter | groq | together | deepseek | mistral |
    # fireworks | anthropic | ollama | lmstudio | vllm | openai_compatible |
    # gemini | mock. See app/ai/factory.py for presets.
    ai_provider: str = "gemini"
    ai_context_max_tasks: int = 25

    # Provider-neutral model settings. These win over the legacy per-vendor
    # variables below, so switching models is only ever an .env change.
    ai_model: str | None = "gemini-4-hydrogen"
    ai_fallback_model: str | None = "gemini-3.8-flash"
    ai_hydrogen_thinking_level: str = "medium"
    ai_handsfree_thinking_level: str = "low"
    ai_base_url: str | None = None
    ai_api_key: str | None = None
    ai_timeout_seconds: float | None = None
    ai_temperature: float | None = None
    ai_max_tokens: int | None = None
    # Transport retries on 429/5xx-style transient errors.
    ai_max_retries: int = 3
    # Extra attempts to repair invalid structured (JSON) output.
    ai_structured_retries: int = 1
    # Model calls per agent turn. Past the soft limit the loop continues only while
    # each step makes new, successful progress, up to the hard cap.
    ai_agent_max_steps: int = 8
    ai_agent_max_steps_hard: int = 24
    # Free context caching on supported Gemini Flash models (gemini-3.8-flash).
    ai_context_cache_enabled: bool = True
    ai_context_cache_ttl_seconds: int = 300
    # JSON overrides for ModelCapabilities, e.g. {"native_tools": false}.
    ai_capabilities: str | None = None
    # JSON merged into every request body, e.g. {"reasoning_effort": "high"}.
    ai_extra_body: str | None = None
    # JSON of extra HTTP headers, e.g. {"HTTP-Referer": "https://iris.local"}.
    ai_extra_headers: str | None = None

    # --- Voice & Live Conversational Audio ---
    # groq (ultra-fast Whisper LPU) | gemini | openai_compatible | none.
    ai_stt_provider: str = "groq"
    ai_stt_model: str = "whisper-large-v3-turbo"
    ai_tts_provider: str = "gemini"
    # Comma-separated: later models are tried when an earlier one is rate-limited or unavailable.
    # Never place gemini-3.8-live in REST TTS; Live is reserved for bidirectional WS audio.
    ai_tts_model: str = "gemini-3.8-flash-lite-tts,gemini-3.8-flash-tts"
    ai_tts_voice: str = "Aoede"
    ai_tts_kokoro_enabled: bool = True
    ai_tts_kokoro_voice: str = "af_heart"
    ai_prefer_kokoro_first: bool = False
    ai_live_model: str = "gemini-4-live"
    ai_live_fallback_models: str = "gemini-3.8-live"
    ai_live_thinking_level: str = "low"
    ai_live_enabled: bool = True
    ai_live_smart_vision: bool = False
    # Offline "HEY IRIS" wake-word listener is disabled by default (zero idle mic/RAM).
    wake_word_enabled: bool = False
    # Spoken replies stay in English (India) unless the client explicitly
    # requests another supported English variant.
    ai_voice_language: str = "en-IN"
    # For openai_compatible voice providers (or to override the Gemini key).
    ai_voice_base_url: str | None = None
    ai_voice_api_key: str | None = None
    ai_voice_timeout_seconds: float = 30.0

    # Legacy per-vendor settings (used when the AI_* equivalents are unset).
    # NVIDIA NIM (OpenAI-compatible API)
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_api_key: str | None = None
    nvidia_model: str = "google/gemma-4-31b-it"
    nvidia_timeout_seconds: float = 90.0

    # Gemini (AI Studio free-tier aligned)
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-4-hydrogen"
    gemini_fallback_model: str | None = "gemini-3.8-flash"
    gemini_timeout_seconds: float = 45.0

    # Groq Cloud (Ultra-fast LPU inference)
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_api_key: str | None = None
    groq_model: str = "qwen/qwen3.8-27b"
    groq_timeout_seconds: float = 30.0

    # Multi-Agent Routing & System 1 Decision Router (Jev alternative)
    ai_multi_agent_enabled: bool = True
    ai_router_model: str = "gemini:gemini-3.5-flash-lite"
    ai_orchestrator_model: str = "gemini:gemini-4-hydrogen"
    ai_operator_model: str = "gemini:gemini-4-hydrogen"
    ai_planner_model: str = "gemini:gemini-4-hydrogen"
    ai_scribe_model: str = "gemini:gemini-3.5-flash-lite"
    ai_bubba_model: str = "gemini:gemini-4-hydrogen"
    ai_notification_model: str = "gemini:gemini-3.5-flash-lite"
    ai_vision_model: str = "gemini:gemini-3.1-flash-lite"

    # --- Sleep-Time Memory Distillation (Opt-In) ---
    enable_sleep_llm_distillation: bool = False
    ai_sleep_distiller_model: str = "gemini-2.5-flash-lite"

    # --- Ephemeral Vision ---
    # Default to ultra-fast Gemini Flash Lite with resilient serial fallback on rate limits
    # and secondary fallback to NVIDIA NIM.
    vision_provider: str = "gemini"
    vision_model_name: str = "gemini-3.1-flash-lite"
    vision_max_image_mb: int = 10
    vision_timeout_seconds: float = 45.0
    vision_fallback_model: str | None = "gemini-3.5-flash-lite"
    vision_serial_processing: bool = False

    # --- Antigravity (agy) ConPTY Bridge ---
    # Executable or command used to launch the Antigravity CLI inside the PTY.
    agy_cli_command: str = "agy"
    agy_default_directory: str = r"C:\kirtan\IRIS"
    # Seconds of quiet output after a prompt before a task counts as complete.
    agy_quiet_window_seconds: float = 2.5
    agy_buffer_lines: int = 500
    agy_auto_voice: bool = True
    agy_tts_enabled: bool = True
    # JSON object mapping project aliases to absolute paths.
    agy_project_aliases: str | None = None

    # --- Gmail Integration ---
    gmail_client_id: str | None = None
    gmail_client_secret: str | None = None
    gmail_redirect_uri: str = "http://localhost:8000/api/email/auth/callback"

    # --- Google Drive Integration ---
    google_drive_client_id: str | None = None
    google_drive_client_secret: str | None = None
    google_drive_redirect_uri: str = "http://localhost:8085/"

    # --- Desktop CLI & Controlled Windows Execution ---
    desktop_cli_enabled: bool = True
    desktop_cli_require_approval_for_class_c: bool = True
    desktop_cli_block_class_d: bool = True

    # --- Remote Coding Companion ---
    remote_companion_url: str = "https://irisforgecode.dpdns.org"
    iris_companion_secret: str | None = None

    # --- Wave 3A: Autonomy Daemon (Backup, Sleep Consolidation, Proactive Briefings) ---
    enable_autonomy_daemon: bool = True
    autonomy_poll_seconds: float = 300.0
    autonomy_morning_hour_ist: int = 8
    autonomy_evening_hour_ist: int = 21
    autonomy_max_auto_backups: int = 14

    # --- Knowledge System ---
    # Automatic, silent capture is on by default. It never asks for approval.
    knowledge_capture_enabled: bool = True
    # Durable background jobs run in the long-lived backend; serverless drains
    # them on demand through the jobs endpoint.
    # Legacy KG v1 background worker is disabled by default so IRIS Brain v2 (`kb_*`)
    # is the sole active memory store. Set ENABLE_LEGACY_KG_V1_WORKER=true to opt in.
    enable_legacy_kg_v1_worker: bool = False
    knowledge_worker_enabled: bool = True
    knowledge_worker_batch: int = 5
    knowledge_worker_poll_seconds: float = 5.0
    knowledge_job_lease_seconds: int = 120
    # Semantic retrieval abstraction. The local provider is deterministic and
    # free; a remote embedding provider can be added behind the same interface.
    knowledge_embeddings_enabled: bool = True
    knowledge_embedding_model: str = "iris-hash-v1"
    knowledge_embedding_dimensions: int = 256
    knowledge_max_context_chars: int = 6000
    knowledge_default_principal: str = "iris_core"
    # Existing Supabase project. Storage is used through the Storage REST API;
    # when the service key is absent IRIS falls back to a local vault for
    # development and tests. Production must set these values.
    supabase_url: str | None = None
    supabase_service_role_key: str | None = None
    supabase_anon_key: str | None = None
    knowledge_vault_bucket: str = "iris-knowledge-vault"
    knowledge_vault_local_dir: str | None = None
    # Optional pgvector. The service checks availability at runtime; it never
    # assumes the extension exists.
    knowledge_pgvector_enabled: bool = True

    @model_validator(mode="after")
    def _validate_runtime_security(self) -> "Settings":
        in_test = bool(os.getenv("PYTEST_CURRENT_TEST") or os.getenv("TESTING") == "1")
        if not self.is_development and not in_test:
            self.validate_security_posture(strict=True)
        return self

    def validate_security_posture(self, *, strict: bool = False) -> None:
        """Fail closed when required secrets are missing outside development."""
        if not self.is_development or strict:
            missing: list[str] = []
            if not (self.secret_key and self.secret_key.strip()):
                missing.append("SECRET_KEY")
            if not (self.iris_api_token and self.iris_api_token.strip()):
                missing.append("IRIS_API_TOKEN")
            if missing:
                raise RuntimeError(
                    f"Missing required security configuration for environment={self.environment!r}: "
                    f"{', '.join(missing)} must be set."
                )

    def _load_or_create_local_token(self, token_path: Path | None = None) -> str:
        """Load or auto-provision a random local development token on disk."""
        if self._cached_local_token:
            return self._cached_local_token
        path = token_path or LOCAL_TOKEN_FILE
        try:
            if path.exists():
                existing = path.read_text(encoding="utf-8").strip()
                if len(existing) >= 16:
                    self._cached_local_token = existing
                    return existing
        except OSError:
            pass

        generated = secrets.token_urlsafe(32)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(generated + "\n", encoding="utf-8")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except OSError:
            pass
        self._cached_local_token = generated
        return generated

    def get_effective_api_token(self) -> str | None:
        """Return configured owner API token, or auto-provisioned local dev token."""
        if self.iris_api_token and self.iris_api_token.strip():
            return self.iris_api_token.strip()
        if self.is_development:
            return self._load_or_create_local_token()
        return None

    def get_effective_secret_key(self) -> str | None:
        """Return configured signing secret key, or local dev fallback derived from local token."""
        if self.secret_key and self.secret_key.strip():
            return self.secret_key.strip()
        if self.is_development:
            return self._load_or_create_local_token()
        return None

    @property
    def parsed_allowed_extension_ids(self) -> list[str]:
        raw = (self.allowed_extension_ids or "").strip()
        if not raw:
            return []
        return [item.strip() for item in raw.split(",") if item.strip()]

    @property
    def parsed_allowed_hosts(self) -> list[str]:
        raw = (self.allowed_hosts or "").strip()
        if not raw:
            return []
        return [item.strip().lower() for item in raw.split(",") if item.strip()]

    @property
    def is_development(self) -> bool:
        return self.environment.lower() == "development"

    def json_setting(self, field_name: str) -> dict[str, Any]:
        """Parse a JSON-object setting (blank/invalid -> {})."""
        raw = getattr(self, field_name, None)
        if not raw or not str(raw).strip():
            return {}
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return value if isinstance(value, dict) else {}

    @property
    def ai_enabled(self) -> bool:
        """Whether the configured AI provider is usable (delegates to the factory)."""
        from app.ai.factory import get_ai_provider

        try:
            return get_ai_provider().enabled
        except Exception:
            return False


@lru_cache
def get_settings() -> Settings:
    """Cached settings accessor; import this instead of constructing Settings."""
    return Settings()


settings = get_settings()
