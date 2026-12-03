"""Tests for native Windows SystemAppRegistry, usage awareness, and fast-path launch_app."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock

from app.computer.app_registry import (
    SystemAppRegistry,
    normalize_app_name,
    parse_start_apps_json,
)
from app.execution.contracts import ExecutionResult, ExecutionStatus, PermissionClass


def test_parse_start_apps_json_handles_list_single_object_and_bom():
    raw_list = "\ufeff" + json.dumps([
        {"Name": "YouTube", "AppID": "Chrome._crx_agimnkijcaahngcdmfeangaknmldooml"},
        {"Name": "Notepad", "AppID": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"},
        {"Name": "Uninstall Some Tool", "AppID": "Some.Uninstaller"},
    ])
    parsed = parse_start_apps_json(raw_list)
    names = [p["name"] for p in parsed]
    assert names == ["YouTube", "Notepad"]
    assert parsed[0]["app_id"] == "Chrome._crx_agimnkijcaahngcdmfeangaknmldooml"

    single = parse_start_apps_json(json.dumps({"Name": "Spotify", "AppID": "SpotifyAB.SpotifyMusic!Spotify"}))
    assert len(single) == 1
    assert single[0]["name"] == "Spotify"


def test_registry_indexes_start_apps_shortcuts_and_taskbar_pins_and_prefers_aumid(tmp_path: Path):
    db_path = tmp_path / "system_apps.db"
    sm_dir = tmp_path / "start_menu"
    pin_dir = tmp_path / "taskbar"
    sm_dir.mkdir()
    pin_dir.mkdir()

    # Start menu shortcut for YouTube and VS Code
    (sm_dir / "YouTube.lnk").write_bytes(b"shortcut")
    (sm_dir / "Visual Studio Code.lnk").write_bytes(b"shortcut")
    (sm_dir / "Uninstall Demo.lnk").write_bytes(b"shortcut")
    # Taskbar pin for YouTube and Terminal
    (pin_dir / "YouTube.lnk").write_bytes(b"pin")
    (pin_dir / "Windows Terminal.lnk").write_bytes(b"pin")

    start_apps = [
        {"Name": "YouTube", "AppID": "Chrome._crx_agimnkijcaahngcdmfeangaknmldooml"},
        {"Name": "Notepad", "AppID": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"},
    ]

    reg = SystemAppRegistry(db_path=db_path)
    records = asyncio.run(
        reg.refresh_app_registry(
            start_apps=[{"name": a["Name"], "app_id": a["AppID"]} for a in start_apps],
            start_menu_dirs=[sm_dir],
            taskbar_pin_dir=pin_dir,
        )
    )
    assert len(records) == 4
    assert not reg.is_stale(max_age_hours=24.0)

    # Native PWA AUMID must win over .lnk shortcut AND preserve taskbar is_pinned=True
    yt = reg.find_app("youtube")
    assert yt is not None
    assert yt.launch_type == "aumid"
    assert yt.target == "Chrome._crx_agimnkijcaahngcdmfeangaknmldooml"
    assert yt.is_pinned is True

    # Prefix / acronym / token fuzzy lookup
    vsc = reg.find_app("visual studio")
    assert vsc is not None
    assert vsc.name == "Visual Studio Code"
    assert vsc.launch_type == "shortcut"

    # Summary ranks pinned apps first
    summary = reg.get_top_apps_summary(limit=10)
    assert "YouTube (pinned,native)" in summary
    assert "Windows Terminal (pinned)" in summary


def test_fast_path_launch_app_uses_execution_registry_and_increments_usage(tmp_path: Path):
    db_path = tmp_path / "system_apps.db"
    reg = SystemAppRegistry(db_path=db_path)
    reg.refresh_sync(
        start_apps=[
            {"name": "YouTube", "app_id": "Chrome._crx_agimnkijcaahngcdmfeangaknmldooml"},
            {"name": "Notepad", "app_id": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"},
        ],
        start_menu_dirs=[],
        taskbar_pin_dir=None,
    )

    fake_executor = MagicMock()
    fake_executor.execute.return_value = ExecutionResult(
        request_id="req_1",
        status=ExecutionStatus.SUCCESS,
        exit_code=0,
        stdout="Launched YouTube",
        permission_class=PermissionClass.CLASS_B_ROUTINE,
    )

    res = reg.launch_app("YouTube", execution_registry=fake_executor)
    assert res["success"] is True
    assert res["launch_type"] == "aumid"
    assert res["launch_count"] == 1
    assert res["duration_ms"] < 200.0

    # Verify DesktopExecutionRegistry was called with exact shell:AppsFolder\<AppID>
    call_req = fake_executor.execute.call_args[0][0]
    assert call_req.capability == "launch_app"
    assert call_req.command == r"explorer.exe shell:AppsFolder\Chrome._crx_agimnkijcaahngcdmfeangaknmldooml"
    assert call_req.metadata["launch_type"] == "aumid"
    assert call_req.metadata["fast_path_registry"] is True

    # Reload from SQLite to confirm persistence of launch_count and last_used_at
    reg2 = SystemAppRegistry(db_path=db_path)
    yt = reg2.find_app("youtube")
    assert yt is not None
    assert yt.launch_count == 1
    assert yt.last_used_at is not None
    assert normalize_app_name("YouTube - Shortcut") == "youtube"
