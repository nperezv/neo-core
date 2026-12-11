"""Confined workspace file/git operations and isolated Docker sandbox runner client."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import fnmatch
import hashlib
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from neo_core.config import Settings
from neo_core.core.projects import normalize_project_slug

_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".keys",
        ".neo-secrets",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
    }
)
_MAX_READ_FILE_BYTES = 2 * 1024 * 1024
_MAX_WRITE_BYTES = 512 * 1024
_MAX_OUTPUT_CHARS = 32_000


def _ensure_safe_ref(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{label} must be non-empty.")
    if cleaned.startswith("-") or "\x00" in cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError(f"Unsafe {label}: {value!r}")
    return cleaned


def _truncate_text(raw: str, max_chars: int = _MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    if len(raw) <= max_chars:
        return raw, False
    return raw[:max_chars] + "\n... [output truncated]", True


def _sanitize_git_url(raw_url: str) -> str:
    """Validate an HTTPS/HTTP Git URL and strip any embedded userinfo credentials."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError("Git repository URL must be non-empty.")
    if any(ch.isspace() for ch in cleaned) or cleaned.startswith("-"):
        raise ValueError("Invalid repository URL.")
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Git URL must use http:// or https:// with a valid host.")
    host_port = parsed.hostname
    if ":" in host_port and not host_port.startswith("["):
        host_port = f"[{host_port}]"
    if parsed.port is not None:
        host_port = f"{host_port}:{parsed.port}"
    return urlunsplit((parsed.scheme, host_port, parsed.path, parsed.query, ""))


class WorkspaceWorkshop:
    """Provides confined workspace tools (read/write/edit/search/git) and sandbox execution."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._root = Path(settings.workspace_root).resolve()
        self._sandbox_root = self._root

    def for_project(self, project_slug: str) -> WorkspaceWorkshop:
        """Return a confined Workshop scoped strictly inside projects/<slug>/."""
        clean_slug = normalize_project_slug(project_slug)
        base = self._sandbox_root / "projects"
        folder = base / clean_slug
        if base.is_symlink() or folder.is_symlink():
            raise ValueError("Invalid project directory (symlink not permitted).")
        child = WorkspaceWorkshop(self._settings)
        child._sandbox_root = self._sandbox_root
        child._root = folder.resolve()
        if not child._root.is_relative_to(self._sandbox_root):
            raise ValueError("Project workspace must remain confined inside workspace_root.")
        return child

    def delete_project_dir(self, project_slug: str) -> bool:
        """Remove a confined /workspace/projects/<slug>/ directory safely if present."""
        clean_slug = normalize_project_slug(project_slug)
        base = (self._sandbox_root / "projects").resolve()
        target = (base / clean_slug).resolve()
        if target.parent != base or not target.is_relative_to(self._sandbox_root):
            raise ValueError("Refusing to delete directory outside projects/ root.")
        if target.is_symlink():
            raise ValueError("Refusing to delete symlinked project directory.")
        if target.exists() and target.is_dir():
            shutil.rmtree(target)
            return True
        return False

    def delete_lab_inventory_dir(self, lab_name: str) -> bool:
        """Remove ansible/labs/<lab_name>/ inside current workspace safely if present."""
        clean_lab = normalize_project_slug(lab_name)
        base = (self._root / "ansible" / "labs").resolve()
        target = (base / clean_lab).resolve()
        if target.parent != base or not target.is_relative_to(self._root):
            raise ValueError("Refusing to delete directory outside ansible/labs/.")
        if target.is_symlink():
            raise ValueError("Refusing to delete symlinked lab inventory directory.")
        if target.exists() and target.is_dir():
            shutil.rmtree(target)
            return True
        return False

    def _lab_secrets_dir(self) -> Path:
        configured = self._settings.lab_secrets_dir.strip()
        target = (
            Path(configured).resolve()
            if configured
            else (self._sandbox_root.parent / ".neo-secrets").resolve()
        )
        if target.is_relative_to(self._sandbox_root):
            raise ValueError("Lab SSH secrets directory must reside outside workspace_root.")
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        return target

    def ensure_lab_ssh_key(self) -> tuple[Path, str]:
        """Return (private_key_path, public_key_text), generating Ed25519 pair if missing."""
        secrets_dir = self._lab_secrets_dir()
        priv_path = secrets_dir / "neo_lab_ed25519"
        pub_path = secrets_dir / "neo_lab_ed25519.pub"
        if not priv_path.exists() or not pub_path.exists():
            ssh_keygen = shutil.which("ssh-keygen")
            if not ssh_keygen:
                raise RuntimeError(
                    "ssh-keygen binary not available; cannot generate managed Lab SSH keypair."
                )
            if priv_path.exists():
                priv_path.unlink()
            if pub_path.exists():
                pub_path.unlink()
            proc = subprocess.run(
                [ssh_keygen, "-t", "ed25519", "-N", "", "-C", "neo-lab", "-f", str(priv_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0 or not priv_path.exists() or not pub_path.exists():
                err = (proc.stderr or proc.stdout or "").strip()
                raise RuntimeError(f"ssh-keygen failed: {err or proc.returncode}")
            try:
                os.chmod(priv_path, 0o600)
                os.chmod(pub_path, 0o644)
            except OSError:
                pass
        pub_text = pub_path.read_text(encoding="utf-8").strip()
        if not pub_text.startswith("ssh-"):
            raise RuntimeError("Managed Lab SSH public key file has invalid format.")
        return priv_path, pub_text

    def get_lab_ssh_private_key(self) -> str:
        """Read private Ed25519 key content strictly for internal AWX credential calls."""
        priv_path, _ = self.ensure_lab_ssh_key()
        return priv_path.read_text(encoding="utf-8")

    def get_lab_ssh_public_key_info(self) -> dict[str, Any]:
        """Return public key and SHA256 fingerprint (never exposing the private key)."""
        _, pub_text = self.ensure_lab_ssh_key()
        parts = pub_text.split()
        fingerprint = ""
        if len(parts) >= 2:
            try:
                digest = hashlib.sha256(base64.b64decode(parts[1])).digest()
                b64 = base64.b64encode(digest).decode("ascii").rstrip("=")
                fingerprint = f"SHA256:{b64}"
            except Exception:
                fingerprint = ""
        return {
            "key_name": "neo_lab_ed25519",
            "public_key": pub_text,
            "fingerprint_sha256": fingerprint,
        }

    @property
    def root(self) -> Path:
        """Return resolved workspace root directory."""
        return self._root

    def _ensure_root(self) -> Path:
        self._root.mkdir(parents=True, exist_ok=True)
        self._apply_ownership(self._root)
        return self._root

    def _apply_ownership(self, target: Path, *, recursive: bool = False) -> None:
        uid = self._settings.workspace_uid
        gid = self._settings.workspace_gid
        if uid is None or gid is None or not hasattr(os, "chown"):
            return
        try:
            os.chown(target, uid, gid)
            if recursive and target.is_dir():
                for child in target.rglob("*"):
                    os.chown(child, uid, gid)
        except OSError:
            pass

    def _resolve_path(
        self,
        raw_path: str = ".",
        *,
        allow_root: bool = True,
        must_exist: bool = False,
        must_be_dir: bool = False,
        must_be_file: bool = False,
    ) -> Path:
        root = self._ensure_root()
        cleaned = (raw_path or ".").strip() or "."
        if "\x00" in cleaned:
            raise ValueError("Null bytes are not allowed in workspace paths.")
        candidate = Path(cleaned)
        if candidate.is_absolute() or cleaned.startswith(("/", "\\")):
            raise ValueError(
                f"Absolute path not allowed; pass path relative to workspace: {cleaned!r}"
            )
        resolved = (root / candidate).resolve()
        try:
            rel = resolved.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Path {cleaned!r} escapes the workspace root.") from exc
        if not allow_root and rel == Path("."):
            raise ValueError("A non-root relative file or folder path is required.")
        if rel.parts and rel.parts[0] in {".keys", ".neo-secrets"}:
            raise PermissionError("Direct workspace access to managed SSH key paths is forbidden.")
        if must_exist and not resolved.exists():
            raise FileNotFoundError(f"Path not found in workspace: {cleaned!r}")
        if must_be_dir and (not resolved.exists() or not resolved.is_dir()):
            raise NotADirectoryError(f"Directory not found in workspace: {cleaned!r}")
        if must_be_file and (not resolved.exists() or not resolved.is_file()):
            raise FileNotFoundError(f"File not found in workspace: {cleaned!r}")
        return resolved

    def _assert_writable_target(self, target: Path) -> None:
        rel_parts = target.relative_to(self._root).parts
        if rel_parts and rel_parts[0] == ".git":
            raise ValueError("Modifying files inside .git is forbidden; use workspace_git.")
        if target.exists() and target.is_dir():
            raise IsADirectoryError(f"Target path is a directory: {target.relative_to(self._root)}")

    def list_files(
        self,
        path: str = ".",
        *,
        max_depth: int = 3,
        max_entries: int = 200,
    ) -> dict[str, Any]:
        """List files and subdirectories inside the workspace."""
        base = self._resolve_path(path, must_exist=True, must_be_dir=True)
        bounded_depth = max(1, min(int(max_depth), 6))
        bounded_entries = max(1, min(int(max_entries), 500))

        entries: list[dict[str, Any]] = []
        truncated = False

        def walk(current: Path, depth: int) -> None:
            nonlocal truncated
            if depth > bounded_depth or len(entries) >= bounded_entries:
                if len(entries) >= bounded_entries:
                    truncated = True
                return
            try:
                children = sorted(
                    current.iterdir(),
                    key=lambda p: (not p.is_dir(), p.name.lower()),
                )
            except OSError:
                return
            for child in children:
                if child.name in _IGNORED_DIRS:
                    continue
                if len(entries) >= bounded_entries:
                    truncated = True
                    return
                rel = child.relative_to(self._root).as_posix()
                is_dir = child.is_dir()
                entries.append(
                    {
                        "path": rel,
                        "type": "dir" if is_dir else "file",
                        "size": 0 if is_dir else child.stat().st_size,
                    }
                )
                if is_dir and depth < bounded_depth:
                    walk(child, depth + 1)

        walk(base, 1)
        return {
            "ok": True,
            "base": base.relative_to(self._root).as_posix() or ".",
            "entries": entries,
            "truncated": truncated,
        }

    def read_raw_text(self, path: str) -> tuple[Path, str]:
        """Read bounded UTF-8 text from a confined workspace file."""
        target = self._resolve_path(path, allow_root=False, must_exist=True, must_be_file=True)
        if target.stat().st_size > _MAX_READ_FILE_BYTES:
            raise ValueError(f"File exceeds maximum readable size ({_MAX_READ_FILE_BYTES} bytes).")
        raw_bytes = target.read_bytes()
        if b"\x00" in raw_bytes[:4096]:
            raise ValueError("Cannot read binary file as UTF-8 text.")
        return target, raw_bytes.decode("utf-8", errors="replace")

    def read_file(
        self,
        path: str,
        *,
        start_line: int = 1,
        end_line: int = 200,
    ) -> dict[str, Any]:
        """Read a bounded 1-based line range from a UTF-8 text file in workspace."""
        target, text = self.read_raw_text(path)
        lines = text.splitlines()
        total = len(lines)
        start = max(1, int(start_line))
        end = min(total, max(start, int(end_line)), start + 299)

        numbered = [f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1)] if total else []
        return {
            "ok": True,
            "path": target.relative_to(self._root).as_posix(),
            "start_line": start if total else 0,
            "end_line": end if total else 0,
            "total_lines": total,
            "content": "\n".join(numbered),
            "truncated": end < total,
        }

    def write_file(
        self,
        path: str,
        content: str,
        *,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Create or overwrite a UTF-8 file inside the workspace."""
        target = self._resolve_path(path, allow_root=False)
        self._assert_writable_target(target)
        encoded = content.encode("utf-8")
        if len(encoded) > _MAX_WRITE_BYTES:
            raise ValueError(f"Content exceeds {_MAX_WRITE_BYTES} bytes limit.")
        if target.exists() and not overwrite:
            raise FileExistsError(
                f"File {target.relative_to(self._root).as_posix()!r} already exists; "
                "set overwrite=true or use workspace_edit."
            )

        # Track missing ancestors so created directories match sandbox ownership.
        to_create: list[Path] = []
        cursor = target.parent
        while cursor != self._root and not cursor.exists():
            to_create.append(cursor)
            cursor = cursor.parent
        target.parent.mkdir(parents=True, exist_ok=True)
        for created_dir in reversed(to_create):
            self._apply_ownership(created_dir)

        target.write_bytes(encoded)
        self._apply_ownership(target)
        return {
            "ok": True,
            "path": target.relative_to(self._root).as_posix(),
            "bytes_written": len(encoded),
            "lines": len(content.splitlines()),
        }

    def edit_file(
        self,
        path: str,
        *,
        old_text: str,
        new_text: str,
        replace_all: bool = False,
    ) -> dict[str, Any]:
        """Replace an exact snippet inside an existing workspace text file."""
        target = self._resolve_path(path, allow_root=False, must_exist=True, must_be_file=True)
        self._assert_writable_target(target)
        if not old_text:
            raise ValueError("old_text must be non-empty.")
        if old_text == new_text:
            raise ValueError("new_text must differ from old_text.")

        raw_bytes = target.read_bytes()
        if b"\x00" in raw_bytes[:4096]:
            raise ValueError("Cannot edit binary file.")
        original = raw_bytes.decode("utf-8")

        count = original.count(old_text)
        if count == 0:
            raise ValueError("Target snippet (old_text) was not found in file.")
        if count > 1 and not replace_all:
            raise ValueError(
                f"Target snippet matched {count} times; provide more surrounding lines "
                "or set replace_all=true."
            )

        updated = original.replace(old_text, new_text) if replace_all else original.replace(
            old_text, new_text, 1
        )
        encoded = updated.encode("utf-8")
        if len(encoded) > _MAX_WRITE_BYTES:
            raise ValueError(f"Edited file exceeds {_MAX_WRITE_BYTES} bytes limit.")

        target.write_bytes(encoded)
        self._apply_ownership(target)
        return {
            "ok": True,
            "path": target.relative_to(self._root).as_posix(),
            "replacements": count if replace_all else 1,
        }

    def delete_path(
        self,
        path: str,
        *,
        recursive: bool = False,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Delete a file or directory inside current workspace after explicit confirmation."""
        cleaned = (path or "").strip()
        if not cleaned:
            raise ValueError("A relative file or directory path is required.")
        raw_candidate = self._ensure_root() / cleaned
        if raw_candidate.is_symlink():
            raise ValueError("Refusing to delete symlink paths.")

        target = self._resolve_path(cleaned, allow_root=False, must_exist=True)
        rel = target.relative_to(self._root)
        if rel.parts and rel.parts[0] == ".git":
            raise ValueError("Deleting files inside .git is forbidden; use workspace_git.")

        is_dir = target.is_dir()
        if is_dir and any(target.iterdir()) and not recursive:
            raise ValueError(
                f"Directory {rel.as_posix()!r} is not empty; pass recursive=true to delete it."
            )

        kind = "directory" if is_dir else "file"
        if not confirmed:
            return {
                "ok": False,
                "requires_confirmation": True,
                "action": "workspace_delete",
                "target": {
                    "path": rel.as_posix(),
                    "kind": kind,
                    "recursive": bool(recursive),
                },
                "message": (
                    f"Deleting {rel.as_posix()} ({kind}) requires explicit confirmation "
                    "(confirmed=true)."
                ),
            }

        if is_dir:
            if recursive:
                shutil.rmtree(target)
            else:
                target.rmdir()
        else:
            target.unlink()
        return {"ok": True, "deleted": {"path": rel.as_posix(), "kind": kind}}

    def search(
        self,
        pattern: str,
        *,
        path: str = ".",
        glob: str = "",
        regex: bool = False,
        max_results: int = 50,
    ) -> dict[str, Any]:
        """Search text or regex patterns across UTF-8 workspace files."""
        if not pattern:
            raise ValueError("Search pattern must be non-empty.")
        base = self._resolve_path(path, must_exist=True)
        bounded_max = max(1, min(int(max_results), 100))

        compiled: re.Pattern[str] | None = None
        if regex:
            try:
                compiled = re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"Invalid regular expression: {exc}") from exc

        files: list[Path] = []
        if base.is_file():
            files = [base]
        else:
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
                for fname in sorted(filenames):
                    rel_candidate = Path(dirpath, fname).relative_to(self._root).as_posix()
                    if glob and not (
                        fnmatch.fnmatch(fname, glob) or fnmatch.fnmatch(rel_candidate, glob)
                    ):
                        continue
                    files.append(Path(dirpath, fname))

        matches: list[dict[str, Any]] = []
        truncated = False
        for file_path in files:
            try:
                if file_path.stat().st_size > _MAX_READ_FILE_BYTES:
                    continue
                sample = file_path.read_bytes()
            except OSError:
                continue
            if b"\x00" in sample[:4096]:
                continue
            rel = file_path.relative_to(self._root).as_posix()
            for lineno, line in enumerate(
                sample.decode("utf-8", errors="replace").splitlines(), start=1
            ):
                hit = bool(compiled.search(line)) if compiled else (pattern in line)
                if hit:
                    matches.append({"path": rel, "line": lineno, "text": line[:240]})
                    if len(matches) >= bounded_max:
                        truncated = True
                        break
            if truncated:
                break

        return {
            "ok": True,
            "pattern": pattern,
            "matches": matches,
            "count": len(matches),
            "truncated": truncated,
        }

    def _git_subprocess_env(self, *, use_auth: bool = False) -> dict[str, str]:
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        token = self._settings.git_token.strip()
        if use_auth and token:
            username = self._settings.git_username.strip() or "x-access-token"
            encoded = base64.b64encode(f"{username}:{token}".encode()).decode("ascii")
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = "http.extraHeader"
            env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {encoded}"
        return env

    def _redact_git_text(self, text: str) -> str:
        token = self._settings.git_token.strip()
        if token and token in text:
            return text.replace(token, "[REDACTED]")
        return text

    async def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path,
        timeout: int = 30,
        use_auth: bool = False,
    ) -> tuple[int, str, str]:
        if not shutil.which("git"):
            raise RuntimeError("git binary is not installed in the neo-core container.")
        cmd = ["git", "-C", str(cwd), "-c", "safe.directory=*", *args]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=self._git_subprocess_env(use_auth=use_auth),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError as exc:
            proc.kill()
            await proc.communicate()
            raise TimeoutError(f"git command timed out after {timeout}s.") from exc
        return (
            proc.returncode or 0,
            self._redact_git_text(raw_out.decode("utf-8", errors="replace")),
            self._redact_git_text(raw_err.decode("utf-8", errors="replace")),
        )

    async def git(
        self,
        action: str,
        *,
        path: str = ".",
        message: str = "",
        paths: list[str] | None = None,
        target: str = "",
        remote: str = "origin",
        create_branch: bool = False,
        url: str = "",
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Execute a curated, non-shell git operation strictly inside workspace."""
        act = action.strip().lower()
        if act == "clone":
            raw_url = url.strip() or self._settings.git_playbooks_repo_url.strip()
            clone_url = _sanitize_git_url(raw_url)
            dest = self._resolve_path(path, allow_root=False)
            if dest.exists():
                raise FileExistsError(f"Clone target already exists: {path!r}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            proc = await asyncio.create_subprocess_exec(
                "git",
                "clone",
                "--depth",
                "1",
                "--",
                clone_url,
                str(dest),
                env=self._git_subprocess_env(use_auth=True),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=60)
            except TimeoutError as exc:
                proc.kill()
                await proc.communicate()
                raise TimeoutError("git clone timed out after 60s.") from exc
            if proc.returncode == 0:
                self._apply_ownership(dest, recursive=True)
            out_txt, _ = _truncate_text(
                self._redact_git_text(raw_out.decode("utf-8", errors="replace"))
            )
            err_txt, _ = _truncate_text(
                self._redact_git_text(raw_err.decode("utf-8", errors="replace"))
            )
            return {
                "ok": proc.returncode == 0,
                "action": "clone",
                "exit_code": proc.returncode or 0,
                "path": dest.relative_to(self._root).as_posix(),
                "stdout": out_txt,
                "stderr": err_txt,
            }

        repo_dir = self._resolve_path(path, must_exist=True, must_be_dir=True)
        rel_cwd = repo_dir.relative_to(self._root).as_posix() or "."
        use_auth = False
        timeout = 30
        git_args: list[str]
        if act == "status":
            git_args = ["status", "--short", "--branch"]
        elif act == "diff":
            safe_paths = [
                self._resolve_path(p, allow_root=False).relative_to(repo_dir).as_posix()
                for p in (paths or [])
            ]
            git_args = ["diff", "--stat", "--patch", *(["--", *safe_paths] if safe_paths else [])]
        elif act == "log":
            git_args = ["log", "-n", "15", "--oneline", "--decorate"]
        elif act == "init":
            git_args = ["init", "-b", "main"]
        elif act == "add":
            if paths:
                resolved_paths: list[str] = []
                for p in paths:
                    item = self._resolve_path(p, allow_root=False)
                    resolved_paths.append(item.relative_to(repo_dir).as_posix())
                git_args = ["add", "--", *resolved_paths]
            else:
                git_args = ["add", "-A"]
        elif act == "commit":
            commit_msg = message.strip()
            if not commit_msg:
                raise ValueError("git commit requires a non-empty message.")
            git_args = [
                "-c",
                "user.name=NEO Workshop",
                "-c",
                "user.email=neo@workshop.local",
                "commit",
                "-m",
                commit_msg,
            ]
        elif act == "branch":
            if target.strip():
                branch_name = _ensure_safe_ref(target, "branch name")
                git_args = ["branch", branch_name]
            else:
                git_args = ["branch", "--all"]
        elif act == "checkout":
            ref = _ensure_safe_ref(target, "checkout target")
            git_args = ["checkout", "-b", ref] if create_branch else ["checkout", ref]
        elif act == "remote_status":
            rc, out, err = await self._run_git(["remote", "-v"], cwd=repo_dir)
            clean_lines = []
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 2 and (
                    parts[1].startswith("http://") or parts[1].startswith("https://")
                ):
                    with contextlib.suppress(ValueError):
                        parts[1] = _sanitize_git_url(parts[1])
                clean_lines.append(" ".join(parts))
            default_repo = ""
            if self._settings.git_playbooks_repo_url.strip():
                with contextlib.suppress(ValueError):
                    default_repo = _sanitize_git_url(self._settings.git_playbooks_repo_url)
            return {
                "ok": rc == 0,
                "action": "remote_status",
                "exit_code": rc,
                "cwd": rel_cwd,
                "stdout": "\n".join(clean_lines),
                "stderr": err,
                "configured_playbooks_repo": default_repo,
                "auth_token_configured": bool(self._settings.git_token.strip()),
            }
        elif act == "set_remote":
            remote_name = _ensure_safe_ref(remote or "origin", "remote name")
            raw_url = url.strip() or self._settings.git_playbooks_repo_url.strip()
            clean_url = _sanitize_git_url(raw_url)
            check_rc, _, _ = await self._run_git(["remote", "get-url", remote_name], cwd=repo_dir)
            verb = "set-url" if check_rc == 0 else "add"
            git_args = ["remote", verb, remote_name, clean_url]
        elif act == "pull":
            remote_name = _ensure_safe_ref(remote or "origin", "remote name")
            use_auth = True
            timeout = 60
            git_args = ["pull", "--ff-only", remote_name]
            if target.strip():
                git_args.append(_ensure_safe_ref(target, "branch name"))
        elif act == "push":
            remote_name = _ensure_safe_ref(remote or "origin", "remote name")
            rc_url, out_url, err_url = await self._run_git(
                ["remote", "get-url", remote_name], cwd=repo_dir
            )
            if rc_url != 0:
                raise RuntimeError(
                    f"Git remote {remote_name!r} is not configured in {rel_cwd}: "
                    f"{err_url.strip() or 'run set_remote first.'}"
                )
            safe_remote_url = out_url.strip()
            with contextlib.suppress(ValueError):
                safe_remote_url = _sanitize_git_url(safe_remote_url)
            if target.strip():
                branch_name = _ensure_safe_ref(target, "branch name")
            else:
                rc_br, out_br, _ = await self._run_git(
                    ["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir
                )
                branch_name = out_br.strip() if rc_br == 0 and out_br.strip() else "main"
            if not confirmed:
                return {
                    "ok": False,
                    "requires_confirmation": True,
                    "action": "push",
                    "plan": {
                        "cwd": rel_cwd,
                        "remote": remote_name,
                        "remote_url": safe_remote_url,
                        "branch": branch_name,
                    },
                    "message": (
                        f"Pushing branch {branch_name!r} to {remote_name!r} requires explicit "
                        "confirmation (confirmed=true)."
                    ),
                }
            use_auth = True
            timeout = 60
            git_args = ["push", "-u", remote_name, branch_name]
        else:
            raise ValueError(
                f"Unsupported git action {action!r}; allowed: status, diff, log, init, add, "
                "commit, branch, checkout, clone, remote_status, set_remote, pull, push."
            )

        rc, out, err = await self._run_git(
            git_args, cwd=repo_dir, timeout=timeout, use_auth=use_auth
        )
        if rc == 0 and act in {"init", "checkout"}:
            self._apply_ownership(repo_dir, recursive=(act == "init"))
        out_txt, out_trunc = _truncate_text(out)
        err_txt, err_trunc = _truncate_text(err)
        return {
            "ok": rc == 0,
            "action": act,
            "exit_code": rc,
            "cwd": rel_cwd,
            "stdout": out_txt,
            "stderr": err_txt,
            "truncated": out_trunc or err_trunc,
        }

    def _sandbox_socket_ready(self) -> bool:
        sock = Path(self._settings.sandbox_socket_path)
        if not sock.exists():
            return False
        try:
            mode = sock.stat().st_mode
            return stat.S_ISSOCK(mode) or sock.is_socket()
        except OSError:
            return False

    async def sandbox_health(self) -> dict[str, Any]:
        """Probe the isolated neo-sandbox sidecar (or local fallback availability)."""
        root_str = str(self._root)
        if self._sandbox_socket_ready():
            connector = aiohttp.UnixConnector(path=self._settings.sandbox_socket_path)
            timeout = aiohttp.ClientTimeout(total=4)
            try:
                async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                    async with session.get("http://localhost/health") as resp:
                        data = await resp.json()
                        return {
                            "ok": bool(data.get("ok")),
                            "mode": "docker_sandbox",
                            "workspace_root": root_str,
                            "runtimes": data.get("runtimes", {}),
                        }
            except Exception as exc:
                return {
                    "ok": False,
                    "mode": "docker_sandbox_error",
                    "workspace_root": root_str,
                    "error": str(exc),
                }

        if self._settings.sandbox_allow_local_fallback:
            has_python = (
                shutil.which("python3") is not None or shutil.which("python") is not None
            )
            return {
                "ok": True,
                "mode": "local_fallback",
                "workspace_root": root_str,
                "runtimes": {
                    "python": has_python,
                    "go": shutil.which("go") is not None,
                    "node": shutil.which("node") is not None,
                    "bash": shutil.which("bash") is not None,
                    "git": shutil.which("git") is not None,
                    "ansible_lint": shutil.which("ansible-lint") is not None,
                },
            }

        return {
            "ok": False,
            "mode": "unavailable",
            "workspace_root": root_str,
            "error": (
                f"Sandbox socket not found at {self._settings.sandbox_socket_path}. "
                "Start the neo-sandbox service or enable NEO_SANDBOX_ALLOW_LOCAL_FALLBACK."
            ),
        }

    async def run_sandbox(
        self,
        command: str,
        *,
        cwd: str = ".",
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Run code, tests, or linters inside the isolated Docker sandbox container."""
        if not command or not command.strip():
            raise ValueError("Command must be non-empty.")

        resolved_cwd = self._resolve_path(cwd, must_exist=True, must_be_dir=True)
        rel_cwd = resolved_cwd.relative_to(self._sandbox_root).as_posix() or "."
        bounded_timeout = max(
            5,
            min(
                int(timeout_seconds or self._settings.sandbox_timeout_seconds),
                120,
            ),
        )

        if self._sandbox_socket_ready():
            connector = aiohttp.UnixConnector(path=self._settings.sandbox_socket_path)
            timeout = aiohttp.ClientTimeout(total=bounded_timeout + 10)
            payload = {
                "command": command,
                "cwd": rel_cwd,
                "timeout_seconds": bounded_timeout,
            }
            async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                async with session.post("http://localhost/exec", json=payload) as resp:
                    data = await resp.json()
                    if resp.status != 200:
                        return {
                            "ok": False,
                            "mode": "docker_sandbox",
                            "error": data.get("error", f"Sandbox HTTP {resp.status}"),
                        }
                    out_txt, out_trunc = _truncate_text(str(data.get("stdout", "")))
                    err_txt, err_trunc = _truncate_text(str(data.get("stderr", "")))
                    return {
                        "ok": bool(data.get("ok")),
                        "mode": "docker_sandbox",
                        "exit_code": int(data.get("exit_code", -1)),
                        "timed_out": bool(data.get("timed_out", False)),
                        "duration_ms": int(data.get("duration_ms", 0)),
                        "cwd": rel_cwd,
                        "stdout": out_txt,
                        "stderr": err_txt,
                        "truncated": bool(data.get("truncated")) or out_trunc or err_trunc,
                    }

        if not self._settings.sandbox_allow_local_fallback:
            sock_path = self._settings.sandbox_socket_path
            return {
                "ok": False,
                "mode": "unavailable",
                "error": f"Sandbox container socket is not mounted at {sock_path}.",
            }

        return await self._run_local_fallback(
            command=command,
            resolved_cwd=resolved_cwd,
            rel_cwd=rel_cwd,
            timeout_seconds=bounded_timeout,
        )

    async def _run_local_fallback(
        self,
        *,
        command: str,
        resolved_cwd: Path,
        rel_cwd: str,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        started = time.monotonic()
        timed_out = False
        shell_bin = shutil.which("bash") or shutil.which("sh")
        if os.name != "nt" and shell_bin:
            proc = await asyncio.create_subprocess_exec(
                shell_bin,
                "-lc",
                command,
                cwd=str(resolved_cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        else:
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=str(resolved_cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        try:
            raw_out, raw_err = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_seconds
            )
        except TimeoutError:
            timed_out = True
            proc.kill()
            raw_out, raw_err = await proc.communicate()

        exit_code = -1 if proc.returncode is None else proc.returncode
        out_txt, out_trunc = _truncate_text(raw_out.decode("utf-8", errors="replace"))
        err_txt, err_trunc = _truncate_text(raw_err.decode("utf-8", errors="replace"))
        return {
            "ok": (exit_code == 0 and not timed_out),
            "mode": "local_fallback",
            "exit_code": exit_code,
            "timed_out": timed_out,
            "duration_ms": round((time.monotonic() - started) * 1000),
            "cwd": rel_cwd,
            "stdout": out_txt,
            "stderr": err_txt,
            "truncated": out_trunc or err_trunc,
        }
