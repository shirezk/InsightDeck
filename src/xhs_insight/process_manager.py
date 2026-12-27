"""本机 MCP 进程托管：为配置了 managed_process 的数据源提供状态查询、启动、停止与重启。"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import ManagedProcessConfig, Settings, SourceConfig


class ProcessManagerError(RuntimeError):
    """托管进程未配置、启动失败或被外部进程占用。"""


def _create_kill_on_close_job() -> int | None:
    """Windows：创建随父进程关闭自动终止子进程的 Job Object，避免强制退出留下孤儿进程。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            job, 9, ctypes.byref(info), ctypes.sizeof(info)
        )
        if not ok:
            kernel32.CloseHandle(job)
            return None
        return int(job)
    except Exception:  # noqa: BLE001
        return None


def _assign_process_to_job(job_handle: int | None, proc: subprocess.Popen) -> None:
    if job_handle is None or os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject(ctypes.c_void_p(job_handle), ctypes.c_void_p(int(proc._handle)))
    except Exception:  # noqa: BLE001
        pass


def _close_handle(handle: int | None) -> None:
    if handle is None or os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:  # noqa: BLE001
        pass


class ManagedProcess:
    def __init__(self, source: SourceConfig, settings: Settings, log_dir: Path) -> None:
        self.source = source
        self.settings = settings
        self.cfg: ManagedProcessConfig = source.managed_process  # type: ignore[assignment]
        self.log_dir = log_dir
        self.log_path = log_dir / f"mcp-{source.id}.log"
        self.host, self.port = self._target_host_port()
        self.proc: subprocess.Popen | None = None
        self.owned = False
        self.started_at: float | None = None
        self.last_error: str | None = None
        self._log_handle: Any = None
        self._job_handle: int | None = None
        self._lock = threading.Lock()

    def _target_host_port(self) -> tuple[str, int]:
        parsed = urlparse(self.source.url or "")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return host, port

    def _resolved_command(self) -> list[str]:
        command = list(self.cfg.command or [])
        if not command:
            raise ProcessManagerError("托管进程未配置启动命令")
        first = command[0]
        candidate = Path(first)
        if not candidate.is_absolute():
            candidate = (self.settings.base_dir / candidate).resolve()
        if candidate.exists():
            command[0] = str(candidate)
        else:
            which = shutil.which(first)
            if which:
                command[0] = which
        return command

    def _cwd(self) -> Path:
        if self.cfg.cwd:
            cwd = Path(self.cfg.cwd)
            return cwd if cwd.is_absolute() else (self.settings.base_dir / cwd).resolve()
        return self.settings.base_dir

    def port_open(self) -> bool:
        try:
            with socket.create_connection((self.host, self.port), timeout=0.6):
                return True
        except OSError:
            return False

    def _tail_log(self, max_chars: int = 500) -> str:
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return " | ".join(lines[-4:])[-max_chars:]

    def _resolve_binary_status(self) -> tuple[str, bool]:
        try:
            command = self._resolved_command()
        except ProcessManagerError as exc:
            self.last_error = str(exc)
            return "", False
        binary = command[0]
        exists = Path(binary).exists() or shutil.which(binary) is not None
        return binary, exists

    def status(self) -> dict[str, Any]:
        proc = self.proc
        managed_alive = proc is not None and proc.poll() is None
        port_up = self.port_open()
        binary, binary_exists = self._resolve_binary_status()
        return {
            "source_id": self.source.id,
            "managed": True,
            "running": managed_alive or port_up,
            "owned": managed_alive and self.owned,
            "external": (not managed_alive) and port_up,
            "pid": proc.pid if managed_alive else None,
            "command": binary,
            "url": self.source.url,
            "binary_exists": binary_exists,
            "auto_start": bool(self.cfg.auto_start),
            "started_at": self.started_at,
            "uptime_s": (
                round(time.time() - self.started_at, 1)
                if managed_alive and self.started_at
                else None
            ),
            "last_error": self.last_error,
            "log_path": str(self.log_path),
        }

    def _wait_ready(self, proc: subprocess.Popen, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return False
            if self.port_open():
                return True
            time.sleep(0.25)
        return False

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self.proc is not None and self.proc.poll() is None:
                self.owned = True
                self.last_error = None
                return self.status()
            if self.port_open():
                # 已由外部启动（例如用户手动运行），直接复用，不接管所有权
                self.proc = None
                self.owned = False
                self.last_error = None
                return self.status()
            command = self._resolved_command()
            binary = command[0]
            if not Path(binary).exists() and shutil.which(binary) is None:
                self.last_error = f"未找到启动程序：{binary}"
                raise ProcessManagerError(self.last_error)
            self.log_dir.mkdir(parents=True, exist_ok=True)
            handle = self.log_path.open("a", encoding="utf-8", errors="replace")
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            handle.write(f"\n--- starting {self.source.id} at {stamp}: {' '.join(command)} ---\n")
            handle.flush()
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            job_handle = _create_kill_on_close_job()
            try:
                proc = subprocess.Popen(
                    command,
                    cwd=str(self._cwd()),
                    stdin=subprocess.DEVNULL,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    env=os.environ.copy(),
                    creationflags=creationflags,
                )
            except OSError as exc:
                handle.close()
                _close_handle(job_handle)
                self.last_error = f"启动失败：{exc}"
                raise ProcessManagerError(self.last_error) from exc
            _assign_process_to_job(job_handle, proc)
            self.proc = proc
            self._job_handle = job_handle
            self._log_handle = handle
            self.owned = True
            self.started_at = time.time()
            self.last_error = None
            timeout_s = float(self.cfg.startup_timeout_s or 15.0)
            if self._wait_ready(proc, timeout_s):
                return self.status()
            detail = self._tail_log()
            if proc.poll() is not None:
                self.last_error = f"进程提前退出（退出码 {proc.returncode}）" + (
                    f"：{detail}" if detail else ""
                )
                self._clear_proc()
            else:
                self.last_error = f"等待端口 {self.host}:{self.port} 超时（{timeout_s:.0f}s）"
                self._terminate_proc(proc)
                self._clear_proc()
            raise ProcessManagerError(self.last_error)

    def _terminate_proc(self, proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
        except OSError:
            pass
        timeout_s = float(self.cfg.stop_timeout_s or 5.0)
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass

    def _clear_proc(self) -> None:
        self.proc = None
        self.owned = False
        self.started_at = None
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except OSError:
                pass
            self._log_handle = None
        if self._job_handle is not None:
            _close_handle(self._job_handle)
            self._job_handle = None

    def _wait_port_closed(self, timeout_s: float = 2.0) -> None:
        deadline = time.monotonic() + timeout_s
        while self.port_open() and time.monotonic() < deadline:
            time.sleep(0.05)

    def stop(self) -> dict[str, Any]:
        with self._lock:
            proc = self.proc
            if proc is None or proc.poll() is not None:
                if self.port_open():
                    self.last_error = "端口由外部启动的进程占用，不由本应用托管，无法停止"
                    raise ProcessManagerError(self.last_error)
                self._clear_proc()
                self.last_error = None
                return self.status()
            self._terminate_proc(proc)
            self._clear_proc()
            self._wait_port_closed()
            self.last_error = None
            return self.status()

    def restart(self) -> dict[str, Any]:
        with self._lock:
            proc = self.proc
            if proc is None or proc.poll() is not None:
                if self.port_open():
                    self.last_error = "端口由外部启动的进程占用，无法由应用重启"
                    raise ProcessManagerError(self.last_error)
                self._clear_proc()
            else:
                self._terminate_proc(proc)
                self._clear_proc()
                # 等待旧进程监听端口释放，避免新进程绑定失败
                self._wait_port_closed()
        return self.start()


class ProcessManager:
    def __init__(self, settings: Settings, logger: Any = None) -> None:
        self.settings = settings
        self.logger = logger
        self.log_dir = settings.data_dir_path / "logs"
        self._processes: dict[str, ManagedProcess] = {}
        for source in settings.sources:
            if source.type == "mcp" and source.managed_process is not None:
                self._processes[source.id] = ManagedProcess(source, settings, self.log_dir)

    def _log(self, event: str, **fields: Any) -> None:
        if self.logger is not None:
            try:
                self.logger.log(event, **fields)
            except Exception:  # noqa: BLE001
                pass

    def source_ids(self) -> list[str]:
        return list(self._processes)

    def get(self, source_id: str) -> ManagedProcess | None:
        return self._processes.get(source_id)

    def status(self, source_id: str) -> dict[str, Any]:
        process = self.get(source_id)
        if process is None:
            raise ProcessManagerError("该数据源未配置进程托管")
        return process.status()

    def all_statuses(self) -> dict[str, dict[str, Any]]:
        return {source_id: process.status() for source_id, process in self._processes.items()}

    def start(self, source_id: str) -> dict[str, Any]:
        process = self.get(source_id)
        if process is None:
            raise ProcessManagerError("该数据源未配置进程托管")
        try:
            status = process.start()
        except ProcessManagerError as exc:
            self._log("managed_process_failed", source_id=source_id, action="start", error=str(exc)[:300])
            raise
        self._log(
            "managed_process_started",
            source_id=source_id,
            pid=status.get("pid"),
            external=status.get("external"),
        )
        return status

    def stop(self, source_id: str) -> dict[str, Any]:
        process = self.get(source_id)
        if process is None:
            raise ProcessManagerError("该数据源未配置进程托管")
        try:
            status = process.stop()
        except ProcessManagerError as exc:
            self._log("managed_process_failed", source_id=source_id, action="stop", error=str(exc)[:300])
            raise
        self._log("managed_process_stopped", source_id=source_id)
        return status

    def restart(self, source_id: str) -> dict[str, Any]:
        process = self.get(source_id)
        if process is None:
            raise ProcessManagerError("该数据源未配置进程托管")
        try:
            status = process.restart()
        except ProcessManagerError as exc:
            self._log("managed_process_failed", source_id=source_id, action="restart", error=str(exc)[:300])
            raise
        self._log("managed_process_restarted", source_id=source_id, pid=status.get("pid"))
        return status

    def auto_start(self) -> list[str]:
        started: list[str] = []
        for source_id, process in self._processes.items():
            if not process.source.enabled or not process.cfg.auto_start:
                continue
            try:
                status = process.start()
                started.append(source_id)
                self._log(
                    "managed_process_started",
                    source_id=source_id,
                    pid=status.get("pid"),
                    external=status.get("external"),
                    auto=True,
                )
            except ProcessManagerError as exc:
                process.last_error = str(exc)
                self._log(
                    "managed_process_failed",
                    source_id=source_id,
                    action="auto_start",
                    error=str(exc)[:300],
                )
        return started

    def shutdown(self) -> None:
        """应用退出时只停止由本应用启动并持有的进程。"""
        for process in self._processes.values():
            if process.owned:
                try:
                    process.stop()
                except Exception:  # noqa: BLE001
                    pass
