"""Isolated Unix-socket execution server running inside the neo-sandbox container."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socketserver
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import IO, Any

MAX_CAPTURE_BYTES = 65_536
DEFAULT_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 120
DEFAULT_CONCURRENCY = 4

WORKSPACE_ROOT = Path(os.environ.get("SANDBOX_WORKSPACE_ROOT", "/workspace")).resolve()
SOCKET_PATH = Path(os.environ.get("SANDBOX_SOCKET_PATH", "/run/neo-sandbox/runner.sock"))
_EXEC_SEMAPHORE = threading.Semaphore(DEFAULT_CONCURRENCY)


def resolve_sandbox_cwd(workspace_root: Path, cwd: str) -> Path:
    """Resolve cwd relative to workspace_root and block path or symlink escapes."""
    root = workspace_root.resolve()
    raw = (cwd or ".").strip() or "."
    candidate = Path(raw)
    if candidate.is_absolute() or raw.startswith(("/", "\\")):
        raise ValueError("Absolute paths are not allowed inside the workspace.")
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Path {cwd!r} escapes the workspace root.") from exc
    if not resolved.exists() or not resolved.is_dir():
        raise ValueError(f"Working directory does not exist: {cwd!r}")
    return resolved


def _read_bounded_stream(pipe: IO[bytes] | None, max_bytes: int) -> tuple[bytes, bool]:
    """Drain a subprocess pipe without exceeding max_bytes in memory."""
    if pipe is None:
        return b"", False
    chunks: list[bytes] = []
    stored = 0
    truncated = False
    try:
        while True:
            chunk = pipe.read(4096)
            if not chunk:
                break
            if stored < max_bytes:
                take = min(len(chunk), max_bytes - stored)
                chunks.append(chunk[:take])
                stored += take
                if take < len(chunk):
                    truncated = True
            else:
                truncated = True
    finally:
        pipe.close()
    return b"".join(chunks), truncated


def _build_sandbox_env() -> dict[str, str]:
    """Return a minimal, clean environment with writable caches confined to /tmp."""
    Path("/tmp/sandbox-home").mkdir(parents=True, exist_ok=True)
    Path("/tmp/go-build").mkdir(parents=True, exist_ok=True)
    Path("/tmp/gopath").mkdir(parents=True, exist_ok=True)
    Path("/tmp/npm").mkdir(parents=True, exist_ok=True)
    Path("/tmp/ansible").mkdir(parents=True, exist_ok=True)
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": "/tmp/sandbox-home",
        "TMPDIR": "/tmp",
        "GOCACHE": "/tmp/go-build",
        "GOPATH": "/tmp/gopath",
        "npm_config_cache": "/tmp/npm",
        "ANSIBLE_HOME": "/tmp/ansible",
        "ANSIBLE_LOCAL_TEMP": "/tmp/ansible",
        "LANG": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
    }


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    """Terminate the entire process group started by a sandbox command."""
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        pass


def execute_sandbox_command(
    command: str,
    *,
    workspace_root: Path = WORKSPACE_ROOT,
    cwd: str = ".",
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Execute a command inside workspace_root with hard timeout and bounded output."""
    if not command or not command.strip():
        raise ValueError("Command must be non-empty.")

    resolved_cwd = resolve_sandbox_cwd(workspace_root, cwd)
    bounded_timeout = max(1, min(int(timeout_seconds), MAX_TIMEOUT_SECONDS))

    if not _EXEC_SEMAPHORE.acquire(timeout=10):
        raise RuntimeError("Sandbox execution queue is busy; retry shortly.")

    started = time.monotonic()
    timed_out = False
    try:
        shell_bin = "/bin/bash" if Path("/bin/bash").exists() else "/bin/sh"
        popen_kwargs: dict[str, Any] = {
            "cwd": str(resolved_cwd),
            "env": _build_sandbox_env(),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if hasattr(os, "setsid"):
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen([shell_bin, "-lc", command], **popen_kwargs)

        stdout_res: list[tuple[bytes, bool]] = []
        stderr_res: list[tuple[bytes, bool]] = []
        t_out = threading.Thread(
            target=lambda: stdout_res.append(
                _read_bounded_stream(proc.stdout, MAX_CAPTURE_BYTES)
            ),
            daemon=True,
        )
        t_err = threading.Thread(
            target=lambda: stderr_res.append(
                _read_bounded_stream(proc.stderr, MAX_CAPTURE_BYTES)
            ),
            daemon=True,
        )
        t_out.start()
        t_err.start()

        try:
            exit_code = proc.wait(timeout=bounded_timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_group(proc)
            exit_code = proc.wait(timeout=5)

        t_out.join(timeout=2)
        t_err.join(timeout=2)
    finally:
        _EXEC_SEMAPHORE.release()

    raw_out, out_trunc = stdout_res[0] if stdout_res else (b"", False)
    raw_err, err_trunc = stderr_res[0] if stderr_res else (b"", False)
    duration_ms = round((time.monotonic() - started) * 1000)
    return {
        "ok": (exit_code == 0 and not timed_out),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_ms": duration_ms,
        "cwd": str(resolved_cwd),
        "stdout": raw_out.decode("utf-8", errors="replace"),
        "stderr": raw_err.decode("utf-8", errors="replace"),
        "truncated": out_trunc or err_trunc,
    }


def _probe_runtimes() -> dict[str, bool]:
    """Check which multi-language runtimes are present in PATH."""
    return {
        "python": shutil.which("python3") is not None,
        "pytest": shutil.which("pytest") is not None,
        "ruff": shutil.which("ruff") is not None,
        "go": shutil.which("go") is not None,
        "node": shutil.which("node") is not None,
        "bash": shutil.which("bash") is not None,
        "git": shutil.which("git") is not None,
        "rg": shutil.which("rg") is not None,
        "ansible_lint": shutil.which("ansible-lint") is not None,
    }


class SandboxRequestHandler(BaseHTTPRequestHandler):
    """Minimal HTTP/JSON handler served over the shared Unix Domain Socket."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "workspace_root": str(WORKSPACE_ROOT),
                    "runtimes": _probe_runtimes(),
                },
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/exec":
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
            return
        try:
            content_len = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid Content-Length"}
            )
            return
        if content_len <= 0 or content_len > 1_048_576:
            self._send_json(
                HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid payload size"}
            )
            return

        try:
            body = json.loads(self.rfile.read(content_len).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Bad JSON: {exc}"})
            return

        if not isinstance(body, dict):
            self._send_json(
                HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Expected JSON object"}
            )
            return

        try:
            result = execute_sandbox_command(
                str(body.get("command", "")),
                workspace_root=WORKSPACE_ROOT,
                cwd=str(body.get("cwd", ".")),
                timeout_seconds=int(body.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)),
            )
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return
        except Exception as exc:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)}
            )
            return

        self._send_json(HTTPStatus.OK, result)


if hasattr(socketserver, "ThreadingUnixStreamServer"):

    class ThreadingUnixHTTPServer(socketserver.ThreadingUnixStreamServer):
        """Concurrent Unix-domain HTTP server for isolated command execution."""

        allow_reuse_address = True

        def server_bind(self) -> None:
            sock_path = Path(str(self.server_address))
            if sock_path.exists():
                sock_path.unlink()
            super().server_bind()
            os.chmod(sock_path, 0o666)


def serve(socket_path: Path = SOCKET_PATH) -> None:
    """Start the Unix-socket runner server and block until terminated."""
    if not hasattr(socketserver, "ThreadingUnixStreamServer"):
        raise RuntimeError("Unix domain sockets are not supported on this OS.")
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    server = ThreadingUnixHTTPServer(str(socket_path), SandboxRequestHandler)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    serve()
