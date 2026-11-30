"""v1.52.2 Windows desktop data-home, migration and responsiveness regressions."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
import threading
import time

import pytest

from paper_radar.desktop_paths import (
    _is_onedrive_path,
    legacy_user_data_dir,
    migrate_legacy_user_data,
    user_data_dir,
)
from paper_radar.desktop_manager import backend_working_directory, read_log, run_background
from paper_radar.storage_layout import INSTALL_ROOT


def test_windows_documents_home_is_default_for_local_documents(tmp_path, monkeypatch):
    import paper_radar.desktop_paths as paths
    monkeypatch.setattr(paths, "_windows_documents_dir", lambda env, home: tmp_path / "Documents")
    path = user_data_dir(
        platform="win32",
        env={"USERPROFILE": str(tmp_path), "LOCALAPPDATA": str(tmp_path / "local")},
        home=tmp_path,
    )
    assert path == (tmp_path / "Documents" / "Paper-Radar").resolve()


def test_windows_documents_redirected_to_onedrive_falls_back_to_localappdata(tmp_path, monkeypatch):
    import paper_radar.desktop_paths as paths
    onedrive = tmp_path / "OneDrive - Research"
    monkeypatch.setattr(paths, "_windows_documents_dir", lambda env, home: onedrive / "Documents")
    path = user_data_dir(
        platform="win32",
        env={
            "USERPROFILE": str(tmp_path),
            "LOCALAPPDATA": str(tmp_path / "local"),
            "OneDrive": str(onedrive),
        },
        home=tmp_path,
    )
    assert path == (tmp_path / "local" / "Paper-Radar").resolve()
    assert _is_onedrive_path(onedrive / "Documents", {"OneDrive": str(onedrive)})


def test_windows_legacy_home_remains_known_for_migration(tmp_path):
    old = legacy_user_data_dir(
        env={"LOCALAPPDATA": str(tmp_path / "AppData" / "Local")},
        home=tmp_path,
    )
    assert old == (tmp_path / "AppData" / "Local" / "Paper-Radar").resolve()


def test_workspace_migration_copies_and_verifies_without_deleting_source(tmp_path, monkeypatch):
    import paper_radar.desktop_paths as paths

    monkeypatch.setattr(paths, "_local_service_active", lambda: False)
    legacy = tmp_path / "old"
    preferred = tmp_path / "Documents" / "Paper-Radar"
    (legacy / "data").mkdir(parents=True)
    (legacy / "reports").mkdir()
    (legacy / "settings.json").write_text(
        json.dumps({"keywords": ["neural operator"]}), encoding="utf-8"
    )
    (legacy / "data" / "papers.sqlite3").write_bytes(b"paper database")
    (legacy / "reports" / "report.md").write_text("# Report", encoding="utf-8")

    assert migrate_legacy_user_data(legacy, preferred) is True
    assert (preferred / "data" / "papers.sqlite3").read_bytes() == b"paper database"
    assert (preferred / "reports" / "report.md").read_text(encoding="utf-8") == "# Report"
    assert (legacy / "data" / "papers.sqlite3").read_bytes() == b"paper database"


def test_workspace_migration_replaces_only_new_generated_supervision_key(tmp_path, monkeypatch):
    import paper_radar.desktop_paths as paths

    monkeypatch.setattr(paths, "_local_service_active", lambda: False)
    legacy = tmp_path / "old"
    preferred = tmp_path / "Documents" / "Paper-Radar"
    (legacy / "data").mkdir(parents=True)
    (preferred / "data").mkdir(parents=True)
    (legacy / "settings.json").write_text('{"keywords":["saved"]}', encoding="utf-8")
    (legacy / "data" / ".desktop_supervision.key").write_text("old-key", encoding="ascii")
    # The desktop doctor may have created this key before the manager starts.
    (preferred / "data" / ".desktop_supervision.key").write_text("new-empty-key", encoding="ascii")

    assert paths.is_bootstrap_only_workspace(preferred) is True
    assert migrate_legacy_user_data(legacy, preferred) is True
    assert (preferred / "settings.json").read_text(encoding="utf-8") == '{"keywords":["saved"]}'
    assert (preferred / "data" / ".desktop_supervision.key").read_text(encoding="ascii") == "old-key"
    assert (legacy / "settings.json").exists()


def test_workspace_migration_refuses_active_task(tmp_path, monkeypatch):
    import subprocess
    import sys
    import paper_radar.desktop_paths as paths

    monkeypatch.setattr(paths, "_local_service_active", lambda: False)
    legacy = tmp_path / "old"
    preferred = tmp_path / "Documents" / "Paper-Radar"
    (legacy / "data").mkdir(parents=True)
    lock_path = legacy / "data" / "running.lock"
    lock_path.write_bytes(b"0")
    (legacy / "settings.json").write_text("{}", encoding="utf-8")

    code = (
        "from pathlib import Path; import sys; "
        "from paper_radar.desktop_paths import _acquire_file_lock; "
        "lock = _acquire_file_lock(Path(sys.argv[1])); "
        "print('LOCKED' if lock else 'FAILED', flush=True); "
        "sys.stdin.read(1)"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout.readline().strip() == "LOCKED"
        assert migrate_legacy_user_data(legacy, preferred) is False
        assert not preferred.exists()
        assert (legacy / "settings.json").exists()
    finally:
        if process.stdin:
            process.stdin.write("\\n")
            process.stdin.flush()
        process.wait(timeout=5)


def test_workspace_migration_ignores_stale_unlocked_running_lock(tmp_path, monkeypatch):
    import paper_radar.desktop_paths as paths

    monkeypatch.setattr(paths, "_local_service_active", lambda: False)
    legacy = tmp_path / "old"
    preferred = tmp_path / "Documents" / "Paper-Radar"
    (legacy / "data").mkdir(parents=True)
    # core.single_instance leaves this file on disk after releasing the OS lock.
    (legacy / "data" / "running.lock").write_bytes(b"0")
    (legacy / "settings.json").write_text("{}", encoding="utf-8")

    assert migrate_legacy_user_data(legacy, preferred) is True
    assert (preferred / "settings.json").exists()
    assert (legacy / "settings.json").exists()


def test_workspace_migration_refuses_to_merge_existing_data(tmp_path, monkeypatch):
    import paper_radar.desktop_paths as paths

    monkeypatch.setattr(paths, "_local_service_active", lambda: False)
    legacy = tmp_path / "old"
    preferred = tmp_path / "Documents" / "Paper-Radar"
    legacy.mkdir()
    preferred.mkdir(parents=True)
    (legacy / "settings.json").write_text("{}", encoding="utf-8")
    (preferred / "settings.json").write_text('{"other": true}', encoding="utf-8")

    assert migrate_legacy_user_data(legacy, preferred) is False
    assert (preferred / "settings.json").read_text(encoding="utf-8") == '{"other": true}'


def test_source_service_keeps_import_root_separate_from_user_data(tmp_path, monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert backend_working_directory(tmp_path) == INSTALL_ROOT
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert backend_working_directory(tmp_path) == tmp_path


def test_log_tail_decodes_legacy_cp936_chinese(tmp_path):
    path = tmp_path / "desktop_server.log"
    expected = "[Paper-Radar] 配置文件读取异常：当前处于只读恢复模式。"
    path.write_bytes(expected.encode("gb18030"))
    assert expected in read_log(path)


def test_log_tail_decodes_new_utf8_chinese(tmp_path):
    path = tmp_path / "desktop_server.log"
    expected = "[Paper-Radar] 已迁移到文档目录。"
    path.write_text(expected, encoding="utf-8")
    assert expected in read_log(path)


def test_background_action_does_not_run_on_caller_thread():
    caller = threading.get_ident()
    action_thread = []
    callback_thread = []
    completed = threading.Event()

    def action():
        action_thread.append(threading.get_ident())
        return "ok"

    def callback(result, error):
        callback_thread.append((threading.get_ident(), result, error))
        completed.set()

    worker = run_background(action, callback)
    assert completed.wait(3)
    worker.join(timeout=1)
    assert action_thread[0] != caller
    assert callback_thread[0][1:] == ("ok", None)


def test_background_action_delivers_exception_without_raising():
    completed = threading.Event()
    outcome = []

    def action():
        raise RuntimeError("expected failure")

    def callback(result, error):
        outcome.append((result, error))
        completed.set()

    run_background(action, callback)
    assert completed.wait(3)
    assert outcome[0][0] is None
    assert isinstance(outcome[0][1], RuntimeError)
