# Copyright (c) 2026 @EatRice. SPDX-License-Identifier: MIT
"""Per-user Paper-Radar data paths and safe one-time desktop migration.

Windows uses the real Known Folder location for Documents. If Documents is
redirected into OneDrive, the application keeps its active SQLite workspace in
LOCALAPPDATA to avoid cloud-placeholder and concurrent-sync failures.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile


def _windows_documents_dir(env, home: Path) -> Path:
    """Resolve FOLDERID_Documents, respecting Windows Known Folder redirection."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            import uuid

            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            folder_id = GUID.from_buffer_copy(
                uuid.UUID("FDD39AD0-238F-46AF-ADB4-6C85480369C7").bytes_le
            )
            result_path = ctypes.c_wchar_p()
            shell32 = ctypes.windll.shell32
            ole32 = ctypes.windll.ole32
            shell32.SHGetKnownFolderPath.argtypes = [
                ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE,
                ctypes.POINTER(ctypes.c_wchar_p),
            ]
            shell32.SHGetKnownFolderPath.restype = wintypes.HRESULT
            hr = shell32.SHGetKnownFolderPath(
                ctypes.byref(folder_id), 0, None, ctypes.byref(result_path)
            )
            if hr == 0 and result_path.value:
                value = Path(result_path.value)
                ole32.CoTaskMemFree(ctypes.cast(result_path, ctypes.c_void_p))
                return value
        except (AttributeError, OSError, TypeError, ValueError):
            pass
    return Path(env.get("USERPROFILE") or home) / "Documents"


def _is_within(path: Path, root: Path) -> bool:
    try:
        Path(path).expanduser().resolve().relative_to(
            Path(root).expanduser().resolve()
        )
        return True
    except (OSError, ValueError):
        return False


def _is_onedrive_path(path: Path, env) -> bool:
    for key in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        value = str(env.get(key) or "").strip()
        if value and _is_within(path, Path(value)):
            return True
    # Known Folder redirection can remain detectable even when OneDrive's
    # environment variables are unavailable to a GUI-launched application.
    return any(
        part.casefold() == "onedrive" or part.casefold().startswith("onedrive -")
        for part in Path(path).parts
    )


def legacy_user_data_dir(*, env=None, home: Path | None = None) -> Path:
    """The Windows location used by desktop builds through v1.52.1."""
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    base = Path(
        env.get("LOCALAPPDATA")
        or env.get("APPDATA")
        or home / "AppData" / "Local"
    )
    return (base / "Paper-Radar").resolve()


def user_data_dir(*, platform: str | None = None, env=None, home: Path | None = None) -> Path:
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    home = Path.home() if home is None else Path(home)
    override = env.get("PAPER_RADAR_USER_HOME", "")
    if override:
        location = Path(override).expanduser()
        if not location.is_absolute():
            raise ValueError("PAPER_RADAR_USER_HOME must be an absolute directory")
        return location.resolve()
    if platform == "win32":
        documents = _windows_documents_dir(env, home)
        if _is_onedrive_path(documents, env):
            # Active SQLite files should not be synchronized while the app is
            # running. LOCALAPPDATA is per-user and independent of app updates.
            return legacy_user_data_dir(env=env, home=home)
        return (documents / "Paper-Radar").resolve()
    if platform == "darwin":
        return (home / "Library" / "Application Support" / "Paper-Radar").resolve()
    return (Path(env.get("XDG_DATA_HOME") or home / ".local" / "share") / "paper-radar").resolve()


def _local_service_active() -> bool:
    """Conservatively avoid moving a workspace while any local service is listening."""
    for port in range(8765, 8777):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.04):
                return True
        except OSError:
            continue
    return False


def _file_manifest(root: Path) -> dict[str, tuple[int, str]]:
    result: dict[str, tuple[int, str]] = {}
    for item in root.rglob("*"):
        if item.is_symlink():
            raise ValueError("symbolic links are not copied during workspace migration")
        if not item.is_file():
            continue
        digest = hashlib.sha256()
        with item.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        result[item.relative_to(root).as_posix()] = (item.stat().st_size, digest.hexdigest())
    return result


def migrate_legacy_user_data(legacy_root: Path, preferred_root: Path) -> bool:
    """Copy the old LOCALAPPDATA workspace to Documents without deleting the source.

    This function is intended to run in the desktop manager's worker thread.
    It refuses to migrate while a Paper-Radar/local service or task lock exists,
    never merges two non-empty workspaces, verifies every copied file, and
    leaves the original directory intact as a rollback copy.
    """
    legacy = Path(legacy_root).expanduser()
    preferred = Path(preferred_root).expanduser()
    try:
        if legacy.is_symlink() or preferred.is_symlink():
            return False
        legacy = legacy.resolve()
        preferred = preferred.resolve()
        if legacy == preferred or not legacy.is_dir():
            return False
        if (legacy / "data" / "running.lock").exists() or _local_service_active():
            return False
        # Do not merge workspaces. An empty directory may have been created by
        # module initialization before the desktop manager starts.
        if preferred.exists():
            if not preferred.is_dir() or any(preferred.iterdir()):
                return False
            preferred.rmdir()
        for item in legacy.rglob("*"):
            if item.is_symlink():
                return False
        preferred.parent.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(
            prefix=f".{preferred.name}.migration-", dir=str(preferred.parent)
        ))
        try:
            shutil.copytree(legacy, stage, dirs_exist_ok=True, copy_function=shutil.copy2)
            if _file_manifest(legacy) != _file_manifest(stage):
                raise OSError("workspace migration verification failed")
            os.replace(stage, preferred)
            return True
        finally:
            if stage.exists():
                shutil.rmtree(stage, ignore_errors=True)
    except (OSError, ValueError, PermissionError):
        return False


def ensure_data_dir(path: Path) -> Path:
    path = Path(path).expanduser()
    # Reject symlink directories even if the final resolved target looks valid.
    if path.is_symlink():
        raise ValueError("Refusing symlinked application data directory")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        path.chmod(0o700)
    return path.resolve()
