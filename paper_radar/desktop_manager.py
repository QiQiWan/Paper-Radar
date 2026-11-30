# Copyright (c) 2026 @EatRice. SPDX-License-Identifier: MIT
"""Small dependency-free desktop process controller and runtime monitor.

Blocking process, HTTP, browser and filesystem operations run outside Tk's
main loop. Worker results are delivered through a thread-safe queue so that
all Tk widgets are updated only by the main thread.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import time
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import webbrowser

from . import __app_id__, __version__
from .core import APP_ROOT
from .desktop_identity import instance_fingerprint, read_or_create_secret
from .desktop_paths import (
    ensure_data_dir,
    is_bootstrap_only_workspace,
    legacy_user_data_dir,
    migrate_legacy_user_data,
)
from .storage_layout import INSTALL_ROOT

PORTS = tuple(range(8765, 8777))


def read_health(port: int, *, timeout: float = 0.5):
    try:
        with urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as response:
            value = json.loads(response.read(4096))
        if value.get("app") == __app_id__:
            return {
                "port": port,
                "version": str(value.get("version") or ""),
                "desktop_instance": str(value.get("desktop_instance") or ""),
            }
    except (OSError, ValueError, TimeoutError):
        pass
    return None


def read_runtime(port: int):
    """Read non-secret operational fields from localhost only."""
    try:
        with urlopen(f"http://127.0.0.1:{port}/api/state", timeout=0.75) as response:
            result = json.loads(response.read(512_000))
        runtime = result.get("runtime") or {}
        last = result.get("last_run") or {}
        try:
            from math import isfinite
            percent = float((runtime.get("progress") or {}).get("percent") or 0)
            percent = max(0.0, min(100.0, percent)) if isfinite(percent) else 0.0
        except (TypeError, ValueError):
            percent = 0.0
        return {
            "progress_percent": percent,
            "busy": bool(runtime.get("busy")),
            "phase": str(runtime.get("phase") or "")[:120],
            "job": str(runtime.get("job") or "")[:90],
            "last_run_state": str(last.get("state") or "")[:40],
            "last_run_finished": str(last.get("finished_at") or "")[:80],
        }
    except (OSError, ValueError, TimeoutError):
        return {}


def find_service(owner_instance: str | None = None):
    for port in PORTS:
        result = read_health(port)
        if result and (
            owner_instance is None
            or result.get("desktop_instance") == owner_instance
        ):
            return result
    return None


def free_port():
    for port in PORTS:
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    return None


def backend_command(port: int):
    if getattr(sys, "frozen", False):
        # Windows GUI executables have no usable stdio streams. The sidecar is
        # a console-mode PyInstaller binary, started without a popup window.
        service = Path(sys.executable).with_name("Paper-Radar-Service.exe")
        exe = str(service) if os.name == "nt" and service.is_file() else sys.executable
        return [exe, "--serve", "--port", str(port)]
    return [
        sys.executable,
        "-m",
        "paper_radar.desktop_app",
        "--serve",
        "--port",
        str(port),
    ]


def backend_working_directory(data_dir: Path) -> Path:
    """Keep source imports resolvable while storing user data elsewhere."""
    if getattr(sys, "frozen", False):
        return Path(data_dir)
    return INSTALL_ROOT


def read_log(path: Path, max_bytes: int = 6500):
    """Tail a bounded log; support current UTF-8 and historical CP936 logs."""
    if path.is_symlink() or not path.is_file():
        return ""
    with path.open("rb") as file:
        file.seek(0, 2)
        file.seek(max(0, file.tell() - max_bytes))
        raw = file.read(max_bytes)
    if not raw:
        return ""
    # A bounded tail can start in the middle of a UTF-8 character.
    decoded = None
    for offset in range(min(4, len(raw))):
        try:
            decoded = raw[offset:].decode("utf-8-sig")
            break
        except UnicodeDecodeError:
            continue
    if decoded is None:
        try:
            decoded = raw.decode("gb18030")
        except UnicodeDecodeError:
            decoded = raw.decode("utf-8", errors="replace")
    return decoded[-4500:]


def doctor():
    from .run_status import read_status

    secret = read_or_create_secret(APP_ROOT / "data")
    service = find_service(instance_fingerprint(secret))
    try:
        last_run = read_status()
    except (OSError, ValueError):
        last_run = {}
    return {
        "version": __version__,
        "data_dir": str(APP_ROOT),
        "service": service,
        "last_run": last_run,
        "log_file": str(APP_ROOT / "logs" / "desktop_server.log"),
    }


class Controller:
    def __init__(self, data_dir: Path = APP_ROOT):
        preferred = Path(data_dir).expanduser().resolve()
        self.preferred_data_dir = preferred
        self.legacy_data_dir: Path | None = None

        # v1.52.1 and earlier Windows desktop builds stored user data in
        # LOCALAPPDATA. Keep that workspace active until a safe background
        # copy to the Documents Known Folder has completed.
        if (
            os.name == "nt"
            and getattr(sys, "frozen", False)
            and not os.environ.get("PAPER_RADAR_USER_HOME")
            and preferred == Path(APP_ROOT).resolve()
        ):
            legacy = legacy_user_data_dir()
            try:
                legacy_has_data = (
                    legacy != preferred
                    and legacy.is_dir()
                    and any(legacy.iterdir())
                )
                # --doctor may have created the new workspace's supervision
                # key before the first GUI launch. That generated key alone
                # must not prevent migration of the user's old research data.
                preferred_is_empty = is_bootstrap_only_workspace(preferred)
            except OSError:
                legacy_has_data = False
                preferred_is_empty = False
            if legacy_has_data and preferred_is_empty:
                self.legacy_data_dir = legacy
                data_dir = legacy

        self.data_dir = ensure_data_dir(data_dir)
        self.secret = read_or_create_secret(self.data_dir / "data")
        self.instance_id = instance_fingerprint(self.secret)
        self.process: subprocess.Popen | None = None
        self.port: int | None = None
        self.log = self.data_dir / "logs" / "desktop_server.log"
        self.log.parent.mkdir(parents=True, exist_ok=True)

    def start(self):
        active = find_service(self.instance_id)
        if active:
            self.port = active["port"]
            if active.get("version") != __version__:
                return {
                    "state": "error",
                    "port": self.port,
                    "message": "发现仍在运行的旧版本服务。请先在旧版工作台安全停止服务，再启动本版本。",
                }
            return {
                "state": "attached",
                "port": self.port,
                "version": active["version"],
            }

        if self.legacy_data_dir is not None:
            # This can copy a large PDF library, so start() must run on a
            # worker thread. The source directory remains as a rollback copy.
            migrated = migrate_legacy_user_data(
                self.legacy_data_dir, self.preferred_data_dir
            )
            if migrated:
                self.data_dir = ensure_data_dir(self.preferred_data_dir)
                self.secret = read_or_create_secret(self.data_dir / "data")
                self.instance_id = instance_fingerprint(self.secret)
                self.log = self.data_dir / "logs" / "desktop_server.log"
                self.log.parent.mkdir(parents=True, exist_ok=True)
                self.legacy_data_dir = None
                with self.log.open("a", encoding="utf-8", newline="\n") as log:
                    log.write(
                        "[Paper-Radar] 已将旧版个人数据复制到 Windows 文档目录。"
                        "原目录保留，可在确认新版本数据完整后自行清理。\n"
                    )

        port = free_port()
        if port is None:
            return {"state": "error", "message": "本机 8765—8776 端口均不可用"}

        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        child_env = os.environ.copy()
        # The child writes directly to desktop_server.log. Pin Python's runtime
        # and standard streams to UTF-8 to avoid Windows console code pages.
        child_env["PAPER_RADAR_USER_HOME"] = str(self.data_dir)
        child_env["PYTHONUTF8"] = "1"
        child_env["PYTHONIOENCODING"] = "utf-8:backslashreplace"
        with self.log.open("a", encoding="utf-8", newline="\n") as output:
            self.process = subprocess.Popen(
                backend_command(port),
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                close_fds=True,
                creationflags=flags,
                cwd=str(backend_working_directory(self.data_dir)),
                env=child_env,
                start_new_session=os.name != "nt",
            )
        self.port = port
        return {"state": "starting", "port": port}

    def status(self):
        if self.process is not None and self.process.poll() is not None:
            code = self.process.returncode
            self.process = None
            return {"state": "stopped", "exit_code": code, "port": self.port}
        if self.port is not None:
            online = read_health(self.port)
            if online:
                return {"state": "running", **online, "owned": self.process is not None}
        online = find_service(self.instance_id)
        if online:
            self.port = online["port"]
            return {"state": "running", **online, "owned": False}
        return {"state": "starting" if self.process else "stopped", "port": self.port}

    def stop(self):
        info = self.status()
        if info.get("state") != "running" and self.process is None:
            return False

        # Graceful shutdown refuses active research jobs. This method is
        # invoked from a worker thread by the desktop UI.
        if self.port is not None and info.get("state") == "running":
            try:
                req = Request(
                    f"http://127.0.0.1:{self.port}/api/desktop/stop",
                    data=b"{}",
                    headers={
                        "X-Desktop-Supervision-Key": self.secret,
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                with urlopen(req, timeout=2) as response:
                    if response.status != 200:
                        return False
            except (OSError, ValueError, TimeoutError, HTTPError):
                return False

            if self.process:
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    return False

            old_port = self.port
            self.process = None
            self.port = None
            for _ in range(20):
                if read_health(old_port) is None:
                    break
                time.sleep(0.05)
            return read_health(old_port) is None

        if self.process is not None and self.process.poll() is None:
            # During incomplete startup, terminate only the exact child
            # process created by this controller.
            self.process.terminate()
            try:
                self.process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=4)
            self.process = None
            self.port = None
            return True
        return False

    def open_browser(self):
        status = self.status()
        if status.get("state") != "running":
            return False
        return bool(webbrowser.open(f'http://127.0.0.1:{status["port"]}/'))


def run_background(action, callback, *, dispatch=None):
    """Run blocking desktop work outside the Tk event loop.

    dispatch receives a zero-argument callback. The GUI supplies a thread-safe
    queue writer; the Tk main thread drains that queue and updates widgets.
    """
    if dispatch is None:
        dispatch = lambda fn: fn()

    def worker():
        try:
            result = action()
            error = None
        except Exception as exc:
            result = None
            error = exc
        try:
            dispatch(lambda: callback(result, error))
        except Exception:
            # The user may have closed the manager while the worker was running.
            pass

    thread = Thread(target=worker, daemon=True)
    thread.start()
    return thread


def main():
    try:
        import tkinter as tk
        from tkinter import ttk, messagebox
    except ImportError:
        print("当前系统缺少图形组件 Tcl/Tk；请使用平台原生安装包。", file=sys.stderr)
        return 2

    controller = Controller()
    root = tk.Tk()
    root.title(f"Paper-Radar {__version__} · 运行管理")
    root.geometry('680x365')
    root.minsize(560, 330)
    root.configure(bg="#f5f8fb")

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure("TFrame", background="#f5f8fb")
    style.configure("TLabel", background="#f5f8fb", foreground="#19384a", font=("Arial", 10))
    style.configure(
        "TButton",
        padding=(13, 9),
        background="#e9f1f5",
        foreground="#19384a",
        font=("Arial", 10),
    )
    style.map("TButton", background=[("active", "#d8e7ed")])
    style.configure(
        "Primary.TButton",
        padding=(16, 10),
        background="#0d6178",
        foreground="#ffffff",
        font=("Arial", 11, "bold"),
    )
    style.map(
        "Primary.TButton",
        background=[("active", "#0e7890")],
        foreground=[("active", "#ffffff")],
    )

    frame = ttk.Frame(root, padding=25)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="Paper-Radar", font=("Arial", 19, "bold")).pack(anchor="w")
    ttk.Label(frame, text="本地科研工作台", font=("Arial", 10)).pack(anchor="w", pady=(2, 14))

    state = tk.StringVar(value="正在检查服务…")
    ttk.Label(frame, textvariable=state, font=("Arial", 11, "bold")).pack(anchor="w", pady=(0, 11))

    buttons = ttk.Frame(frame)
    buttons.pack(fill="x", pady=(0, 14))
    open_button = ttk.Button(buttons, text="打开研究工作台", style="Primary.TButton")
    open_button.pack(side="left", padx=(0, 12))
    start_button = ttk.Button(buttons, text="启动")
    start_button.pack(side="left", padx=(0, 6))
    restart_button = ttk.Button(buttons, text="重启")
    restart_button.pack(side="left", padx=(0, 6))
    stop_button = ttk.Button(buttons, text="停止")
    stop_button.pack(side="left")
    guide_button = ttk.Button(buttons, text="使用教程")
    guide_button.pack(side="left", padx=(8, 0))
    action_buttons = [open_button, start_button, restart_button, stop_button, guide_button]

    operation = tk.StringVar(value="正在检查科研任务…")
    ttk.Label(frame, textvariable=operation, wraplength=620).pack(anchor="w", pady=(0, 8))
    progress_value = tk.DoubleVar(value=0)
    style.configure("Horizontal.TProgressbar", background="#0d6178", troughcolor="#e2eaf0")
    bar = ttk.Progressbar(frame, mode="determinate", maximum=100, variable=progress_value)
    bar.pack(fill="x", pady=(0, 14))

    controls = ttk.Frame(frame)
    controls.pack(fill="x", pady=(0, 7))
    detail_visible = [False]
    log_visible = [False]
    details = tk.StringVar(value="")
    path_label = ttk.Label(frame, textvariable=details, wraplength=610)

    log_frame = ttk.Frame(frame)
    ttk.Label(log_frame, text="最近运行日志", font=("Arial", 11, "bold")).pack(anchor="w", pady=(0, 7))
    scroll = ttk.Frame(log_frame)
    scroll.pack(fill="both", expand=True)
    textbox = tk.Text(
        scroll,
        height=11,
        wrap="word",
        font=("Courier New", 10),
        state="disabled",
        bg="#ffffff",
        fg="#213c4b",
        relief="flat",
        borderwidth=0,
        highlightthickness=1,
        highlightbackground="#d7e2e9",
        padx=10,
        pady=9,
    )
    scrollbar = ttk.Scrollbar(scroll, command=textbox.yview)
    textbox.configure(yscrollcommand=scrollbar.set)
    textbox.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")

    def toggle_logs():
        log_visible[0] = not log_visible[0]
        if log_visible[0]:
            log_frame.pack(fill="both", expand=True, pady=(7, 0))
            root.geometry('680x610')
        else:
            log_frame.pack_forget()
            root.geometry("680x365")
        log_button.configure(text="收起日志" if log_visible[0] else "查看运行日志")

    def toggle_data():
        detail_visible[0] = not detail_visible[0]
        if detail_visible[0]:
            path_label.pack(fill="x", anchor="w", pady=(5, 0))
        else:
            path_label.pack_forget()
        data_button.configure(text="收起存储位置" if detail_visible[0] else "查看数据位置")

    log_button = ttk.Button(controls, text="查看运行日志", command=toggle_logs)
    log_button.pack(side="left", padx=(0, 8))
    data_button = ttk.Button(controls, text="查看数据位置", command=toggle_data)
    data_button.pack(side="left")

    closed = [False]
    ui_queue: queue.Queue = queue.Queue()

    def post_ui(callback):
        if not closed[0]:
            ui_queue.put(callback)

    def drain_ui_queue():
        if closed[0]:
            return
        while True:
            try:
                callback = ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                callback()
            except tk.TclError:
                pass
        root.after(40, drain_ui_queue)

    action_running = [False]
    poll_running = [False]
    auto_open = [True]
    last_log = ""

    def set_action_buttons(enabled):
        for button in action_buttons:
            button.configure(state="normal" if enabled else "disabled")

    def run_action(label, action, on_complete=None):
        if action_running[0] or closed[0]:
            return
        action_running[0] = True
        set_action_buttons(False)
        state.set(f"● {label}")
        operation.set(label)

        def completed(result, error):
            if closed[0]:
                return
            action_running[0] = False
            set_action_buttons(True)
            if error is not None:
                messagebox.showerror("操作失败", str(error))
            elif on_complete is not None:
                on_complete(result)
            update()

        run_background(action, completed, dispatch=post_ui)

    def on_started(result):
        if result and result.get("state") == "error":
            messagebox.showerror("启动失败", result.get("message", "未知启动错误"))

    def do_start():
        run_action("正在启动本地服务…", controller.start, on_started)

    def do_stop():
        def complete(stopped):
            if not stopped:
                messagebox.showinfo(
                    "运行管理",
                    "服务仍在运行。可能有科研任务正在处理，或服务未能及时响应；请查看日志。",
                )
        run_action("正在安全停止服务…", controller.stop, complete)

    def do_restart():
        def restart():
            info = controller.status()
            if info.get("state") in ("running", "starting") or controller.process is not None:
                if not controller.stop():
                    return {
                        "state": "blocked",
                        "message": "当前任务可能仍在运行，暂时无法重启。",
                    }
            return controller.start()

        def complete(result):
            if result and result.get("state") == "error":
                messagebox.showerror("重启失败", result.get("message", "未知错误"))
            elif result and result.get("state") == "blocked":
                messagebox.showinfo("运行管理", result.get("message", "当前无法重启。"))
        run_action("正在重启本地服务…", restart, complete)

    def do_open():
        def complete(opened):
            if not opened:
                messagebox.showinfo("运行管理", "服务尚未就绪，请等待状态显示运行正常。")
        run_action("正在打开研究工作台…", lambda: controller.open_browser(), complete)

    def do_guide():
        def open_guide():
            info = controller.status()
            if info.get("state") != "running":
                return False
            return bool(webbrowser.open(
                f'http://127.0.0.1:{info["port"]}/guide/quickstart'
            ))

        def complete(opened):
            if not opened:
                messagebox.showinfo("使用教程", "请先启动本地服务，随后即可打开教程。")
        run_action("正在打开使用教程…", open_guide, complete)

    open_button.configure(command=do_open)
    start_button.configure(command=do_start)
    restart_button.configure(command=do_restart)
    stop_button.configure(command=do_stop)
    guide_button.configure(command=do_guide)

    def update():
        nonlocal last_log
        if poll_running[0] or closed[0]:
            return
        poll_running[0] = True

        def collect():
            info = controller.status()
            runtime = (
                read_runtime(info["port"])
                if info.get("state") == "running" and info.get("port")
                else {}
            )
            return info, runtime, read_log(controller.log)

        def apply_snapshot(result, error):
            nonlocal last_log
            poll_running[0] = False
            if closed[0]:
                return
            if error is not None:
                if not action_running[0]:
                    state.set("● 状态读取失败")
                    operation.set(f"无法读取运行状态：{error}")
                return

            info, running, value = result
            names = {"running": "运行正常", "starting": "正在启动", "stopped": "未运行"}
            if not action_running[0]:
                state.set(
                    f'● {names.get(info["state"], info["state"])}   '
                    f'端口：{info.get("port") or "—"}   '
                    f'版本：{info.get("version", __version__)}'
                    + (
                        "（由其他窗口管理）"
                        if info["state"] == "running" and not info.get("owned")
                        else ""
                    )
                )

            details.set(
                f"个人数据目录：{controller.data_dir}\n运行日志：{controller.log}"
            )
            if info["state"] == "running":
                if auto_open[0]:
                    auto_open[0] = False
                    url = f'http://127.0.0.1:{info["port"]}/'
                    Thread(target=webbrowser.open, args=(url,), daemon=True).start()
                if running:
                    phase = running["phase"] or running["job"] or "空闲"
                    progress_value.set(
                        running["progress_percent"] if running["busy"] else 0
                    )
                    if not action_running[0]:
                        operation.set(
                            ("科研任务执行中" if running["busy"] else "科研任务空闲")
                            + (
                                f' · 进度 {running["progress_percent"]:.0f}%'
                                if running["busy"]
                                else ""
                            )
                            + f' · 当前阶段：{phase} · 最近任务：'
                            f'{running["last_run_state"] or "无"}'
                        )
                else:
                    progress_value.set(0)
                    if not action_running[0]:
                        operation.set("服务正在运行；详细任务状态暂不可用")
            else:
                progress_value.set(0)
                if not action_running[0]:
                    operation.set("本地科研服务未启动")

            if value != last_log:
                textbox.configure(state="normal")
                textbox.delete("1.0", "end")
                textbox.insert("1.0", value or "暂无日志，点击“启动”开始使用。")
                textbox.see("end")
                textbox.configure(state="disabled")
                last_log = value

        run_background(collect, apply_snapshot, dispatch=post_ui)

    def tick():
        update()
        if not closed[0]:
            root.after(2000, tick)

    def on_close():
        closed[0] = True
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.after(20, drain_ui_queue)
    root.after(300,do_start)
    root.after(500,tick)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
