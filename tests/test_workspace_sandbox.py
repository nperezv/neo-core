"""Tests for Mark II Sandbox Coding Workshop (workspace tools, git, runner, and FastAPI)."""

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from neo_core.agent.loop import NeoAgent
from neo_core.config import Settings
from neo_core.core.protocols import ProtocolManager
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import LLMRouter, ModelTier
from neo_core.main import create_app
from neo_core.tools.registry import ToolRegistry
from neo_core.tools.workspace import WorkspaceWorkshop


def _load_runner_module():
    runner_path = Path(__file__).resolve().parent.parent / "deploy" / "sandbox" / "runner.py"
    spec = importlib.util.spec_from_file_location("sandbox_runner", runner_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_workspace_crud_search_and_path_confinement(tmp_path: Path) -> None:
    cfg = Settings(workspace_root=str(tmp_path))
    ws = WorkspaceWorkshop(cfg)

    write_res = ws.write_file("app/main.py", "def greet():\n    return 'hola'\n")
    assert write_res["ok"] is True
    assert write_res["lines"] == 2

    with pytest.raises(FileExistsError):
        ws.write_file("app/main.py", "overwrite me")

    read_res = ws.read_file("app/main.py", start_line=1, end_line=10)
    assert "1: def greet():" in read_res["content"]

    edit_res = ws.edit_file("app/main.py", old_text="'hola'", new_text="'buenas tardes'")
    assert edit_res["replacements"] == 1
    assert "'buenas tardes'" in ws.read_file("app/main.py")["content"]

    ws.write_file("app/helper.py", "token = 1\ntoken = 1\n")
    with pytest.raises(ValueError, match="matched 2 times"):
        ws.edit_file("app/helper.py", old_text="token = 1", new_text="token = 2")
    all_edit = ws.edit_file(
        "app/helper.py", old_text="token = 1", new_text="token = 2", replace_all=True
    )
    assert all_edit["replacements"] == 2

    search_res = ws.search("buenas tardes", glob="*.py")
    assert search_res["count"] == 1
    assert search_res["matches"][0]["path"] == "app/main.py"

    listed = ws.list_files()
    paths = [e["path"] for e in listed["entries"]]
    assert "app/main.py" in paths

    with pytest.raises(ValueError, match="escapes"):
        ws.read_file("../../etc/passwd")

    with pytest.raises(ValueError, match="Absolute path"):
        ws.write_file("/tmp/pwn.py", "x = 1")

    with pytest.raises(ValueError, match=".git"):
        ws.write_file(".git/hooks/pre-commit", "echo pwn")

    # Verify symlink escapes are rejected when OS permits creating symlinks
    escape_link = tmp_path / "escape_dir"
    outside = tmp_path.parent
    try:
        escape_link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pass
    else:
        with pytest.raises(ValueError, match="escapes"):
            ws.list_files("escape_dir")


@pytest.mark.asyncio
async def test_workspace_git_workflow_and_safety(tmp_path: Path) -> None:
    cfg = Settings(workspace_root=str(tmp_path))
    ws = WorkspaceWorkshop(cfg)

    ws.write_file("demo/hello.py", "print('hello')\n")
    init_res = await ws.git("init", path="demo")
    assert init_res["ok"] is True

    add_res = await ws.git("add", path="demo")
    assert add_res["ok"] is True

    commit_res = await ws.git("commit", path="demo", message="Initial commit")
    assert commit_res["ok"] is True

    branch_res = await ws.git("checkout", path="demo", target="feat/test", create_branch=True)
    assert branch_res["ok"] is True

    log_res = await ws.git("log", path="demo")
    assert "Initial commit" in log_res["stdout"]

    with pytest.raises(ValueError, match="Unsafe"):
        await ws.git("checkout", path="demo", target="--orphan")

    with pytest.raises(ValueError, match="https://"):
        await ws.git("clone", path="mirror", url="file:///etc")


@pytest.mark.asyncio
async def test_sandbox_execution_unavailable_and_local_fallback(tmp_path: Path) -> None:
    missing_sock = str(tmp_path / "missing.sock")
    strict_cfg = Settings(
        workspace_root=str(tmp_path),
        sandbox_socket_path=missing_sock,
        sandbox_allow_local_fallback=False,
    )
    strict_ws = WorkspaceWorkshop(strict_cfg)
    unavailable = await strict_ws.run_sandbox("echo hi")
    assert unavailable["ok"] is False
    assert unavailable["mode"] == "unavailable"

    fallback_cfg = Settings(
        workspace_root=str(tmp_path),
        sandbox_socket_path=missing_sock,
        sandbox_allow_local_fallback=True,
    )
    fallback_ws = WorkspaceWorkshop(fallback_cfg)
    fallback_ws.write_file("calc.py", "print(6 * 7)\n")
    py_exe = f'"{sys.executable}"' if os.name == "nt" else sys.executable
    run_res = await fallback_ws.run_sandbox(f"{py_exe} calc.py")
    assert run_res["ok"] is True
    assert run_res["mode"] == "local_fallback"
    assert "42" in run_res["stdout"]


def test_runner_module_confinement_and_execution(tmp_path: Path) -> None:
    runner = _load_runner_module()
    with pytest.raises(ValueError, match="escapes"):
        runner.resolve_sandbox_cwd(tmp_path, "../outside")

    if os.name != "nt":
        res = runner.execute_sandbox_command(
            "python3 -c 'print(123)'", workspace_root=tmp_path, cwd=".", timeout_seconds=10
        )
        assert res["ok"] is True
        assert "123" in res["stdout"]


@pytest.mark.asyncio
async def test_registry_and_api_expose_workshop_and_engineer_routing(tmp_path: Path) -> None:
    cfg = Settings(
        llm_api_key="sk-ant-test",
        ha_token="",
        workspace_root=str(tmp_path),
        sandbox_socket_path=str(tmp_path / "missing.sock"),
        sandbox_allow_local_fallback=True,
    )
    store = InMemoryStore()
    protocols = ProtocolManager()
    router = LLMRouter(cfg)
    tools = ToolRegistry(cfg, store, protocols)

    names = {t.name for t in tools.definitions()}
    assert {
        "workspace_list",
        "workspace_read",
        "workspace_write",
        "workspace_edit",
        "workspace_search",
        "workspace_git",
        "sandbox_run",
    }.issubset(names)

    out, is_err = await tools.execute(
        "workspace_write",
        {"path": "notes.txt", "content": "ok\n"},
        session_id="s1",
        model_used="claude-sonnet-5-5",
    )
    assert is_err is False
    assert json.loads(out)["ok"] is True

    agent = NeoAgent(cfg, store, router, protocols, tools)
    assert agent.select_tier("Revisa el workspace y ejecuta pytest") == (ModelTier.ENGINEER, False)

    app = create_app(cfg, enable_background=False)
    with TestClient(app) as client:
        status = client.get("/v1/status").json()
        assert status["integrations"]["workspace_root"] == str(tmp_path.resolve())
        workshop = client.get("/v1/workshop/status")
        assert workshop.status_code == 200
        body = workshop.json()
        assert body["ok"] is True
        assert body["mode"] == "local_fallback"
        assert any(e["path"] == "notes.txt" for e in body["entries"])


@pytest.mark.asyncio
async def test_workspace_delete_and_git_remote_sync(tmp_path: Path, monkeypatch) -> None:
    cfg = Settings(
        workspace_root=str(tmp_path),
        git_playbooks_repo_url="https://user:secretpass@github.com/nperezv/neo-playbooks.git",
        git_username="neo-bot",
        git_token="ghp_super_secret_token",
    )
    store = InMemoryStore()
    tools = ToolRegistry(cfg, store, ProtocolManager())
    ws = WorkspaceWorkshop(cfg)

    ws.write_file("ansible/labs/test-debian/hosts.yml", "all: {}\n")
    gate_out, err = await tools.execute(
        "workspace_delete",
        {"path": "ansible/labs/test-debian/hosts.yml"},
        session_id="s1",
        model_used="test",
    )
    assert not err and json.loads(gate_out)["requires_confirmation"] is True
    assert (tmp_path / "ansible/labs/test-debian/hosts.yml").exists()

    del_out, err = await tools.execute(
        "workspace_delete",
        {"path": "ansible/labs/test-debian/hosts.yml", "confirmed": True},
        session_id="s1",
        model_used="test",
    )
    assert not err and json.loads(del_out)["deleted"]["kind"] == "file"
    assert not (tmp_path / "ansible/labs/test-debian/hosts.yml").exists()

    with pytest.raises(ValueError, match="not empty"):
        ws.write_file("tmp_dir/item.txt", "x\n")
        ws.delete_path("tmp_dir", recursive=False, confirmed=True)
    ws.delete_path("tmp_dir", recursive=True, confirmed=True)
    assert not (tmp_path / "tmp_dir").exists()

    ws.write_file("playbooks/site.yml", "---\n")
    await ws.git("init", path="playbooks")
    await ws.git("add", path="playbooks")
    await ws.git("commit", path="playbooks", message="Add site playbook")

    set_res = await ws.git("set_remote", path="playbooks")
    assert set_res["ok"] is True
    rem_res = await ws.git("remote_status", path="playbooks")
    assert "secretpass" not in rem_res["stdout"]
    assert "ghp_super_secret_token" not in rem_res["configured_playbooks_repo"]
    assert "https://github.com/nperezv/neo-playbooks.git" in rem_res["stdout"]
    assert rem_res["auth_token_configured"] is True

    push_gate = await ws.git("push", path="playbooks", confirmed=False)
    assert push_gate["requires_confirmation"] is True
    assert push_gate["plan"]["remote"] == "origin"

    calls: list[tuple[list[str], bool]] = []

    async def fake_run_git(args, *, cwd, timeout=30, use_auth=False):
        calls.append((args, use_auth))
        if args[:2] == ["remote", "get-url"]:
            return 0, "https://github.com/nperezv/neo-playbooks.git\n", ""
        if args[:2] == ["rev-parse", "--abbrev-ref"]:
            return 0, "main\n", ""
        return 0, f"token={cfg.git_token} pushed", ""

    monkeypatch.setattr(ws, "_run_git", fake_run_git)
    push_ok = await ws.git("push", path="playbooks", confirmed=True)
    assert push_ok["ok"] is True
    assert any(args[:2] == ["push", "-u"] and auth for args, auth in calls)
    env = ws._git_subprocess_env(use_auth=True)
    assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    assert "Authorization: Basic " in env["GIT_CONFIG_VALUE_0"]
    assert "[REDACTED]" in ws._redact_git_text("err ghp_super_secret_token")
