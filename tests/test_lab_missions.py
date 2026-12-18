"""Tests for isolated Docker worker VM and ephemeral mission lifecycle."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest

from neo_core.config import Settings
from neo_core.core.protocols import ProtocolManager
from neo_core.db.store import InMemoryStore
from neo_core.tools.proxmox_lab import ProxmoxLabOrchestrator
from neo_core.tools.registry import ToolRegistry
from neo_core.tools.workspace import WorkspaceWorkshop
from tests.test_proxmox_lab import _FakePVEBackend


@pytest.mark.asyncio
async def test_lab_docker_mission_lifecycle_kali_7z_and_captcha_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fast_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("neo_core.tools.lab_missions.asyncio.sleep", _fast_sleep)

    backend = _FakePVEBackend()
    backend.import_items.append(
        {"volid": "local:import/rocky-9-genericcloud-amd64.qcow2", "size": 300 * 1024 * 1024}
    )
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(parents=True)
    (secrets_dir / "neo_lab_ed25519").write_text("PRIV", encoding="utf-8")
    (secrets_dir / "neo_lab_ed25519.pub").write_text(
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey neo@lab\n", encoding="utf-8"
    )

    ssh_history: list[str] = []
    ssh_argvs: list[list[str]] = []
    running_containers: list[str] = []
    probe_attempts = 0
    captcha_mode = False

    async def fake_ssh(argv: list[str], stdin_data: bytes, timeout: float) -> tuple[int, str, str]:
        nonlocal probe_attempts
        script = stdin_data.decode("utf-8")
        ssh_history.append(script)
        ssh_argvs.append(argv)

        if script == "true":
            probe_attempts += 1
            if probe_attempts == 1:
                return 255, "", "ssh: connect to host 10.100.50.10 port 22: Connection refused"
            return 0, "", ""

        if "WORKER_READY=1" in script:
            return 0, "WORKER_READY=1 IMAGES=neo-mission-base:rocky9\n", ""

        if "docker run -d" in script:
            name = ""
            for token in script.split():
                if token.startswith("neo-mission-"):
                    name = token.strip("'\"")
                    break
            if name:
                running_containers.append(name)
            return 0, f"{name or 'cid'}\n", ""

        if "---DF---" in script:
            rows = [f"{c}|Up 5 seconds|neo-mission-base:rocky9" for c in running_containers]
            rows.extend(["---DF---", "31G"])
            return 0, "\n".join(rows) + "\n", ""

        if "docker exec -i" in script:
            inner = base64.b64decode(script.split()[1].strip("'\"")).decode("utf-8")
            # Determine what inner script ran inside the container.
            if "curl -fSL" in inner:
                return 0, "/work/kali-linux-2026-qemu-amd64.qcow2.7z\n", ""
            if "NEO_DOWNLOADED_FILE" in inner:
                return (
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "filename": "kali-linux-2026-qemu-amd64.qcow2",
                            "content_type": "import",
                            "size": 1024 * 1024,
                        }
                    )
                    + "\n",
                    "",
                )
            if "NEO_FETCH_CFG" in inner and captcha_mode:
                return (
                    0,
                    json.dumps(
                        {
                            "ok": False,
                            "blocked_reason": "captcha_or_antibot",
                            "url": "https://www.microsoft.com/en-us/evalcenter",
                        }
                    )
                    + "\n",
                    "",
                )
            return 0, "MISSION_EXEC_OK\n", ""

        if "serve.py" in script:
            return 0, "4242\n", ""

        if "kill 4242" in script:
            return 0, "", ""

        if "docker rm -f" in script:
            removed = list(running_containers) if "docker ps -a" in script else []
            if not removed:
                for c in list(running_containers):
                    if c in script:
                        running_containers.remove(c)
                        removed.append(c)
            else:
                running_containers.clear()
            return 0, "\n".join(removed) + ("\n" if removed else ""), ""

        return 0, "", ""

    cfg = Settings(
        _env_file=None,
        llm_api_key="sk-ant-test",
        ha_token="",
        workspace_root=str(tmp_path / "ws"),
        lab_secrets_dir=str(secrets_dir),
        pve_url="https://10.100.30.101:8006",
        pve_lab_token_id="neo-lab@pve!lab",
        pve_lab_token_secret="secret",
        pve_lab_pool="neo-lab",
        pve_lab_vmid_min=9000,
        pve_lab_vmid_max=9999,
        pve_lab_bridge="vmbr1",
        pve_lab_vlan_tag="40",
        pve_lab_worker_disk_gb=40,
        pve_lab_worker_memory_mb=2048,
    )
    protocols = ProtocolManager()
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as client:
        orch = ProxmoxLabOrchestrator(
            cfg,
            protocols,
            workshop=WorkspaceWorkshop(cfg),
            client=client,
            ssh_runner=fake_ssh,
            task_poll_interval=0.01,
        )
        registry = ToolRegistry(cfg, InMemoryStore(), protocols, pve_lab=orch)

        # Before creation, status reports worker does not exist yet.
        st0_raw, err = await registry.execute(
            "lab_docker_mission", {"action": "status"}, session_id="s1", model_used="test"
        )
        assert not err and json.loads(st0_raw)["worker_exists"] is False

        # Starting first research mission auto-provisions the 40 GB / 2 GB worker VM on bridge/VLAN
        # and executes the initial command in a single tool call.
        m1_raw, err = await registry.execute(
            "lab_docker_mission",
            {
                "action": "start_mission",
                "name": "investigacion pandas",
                "profile": "research",
                "command": "uname -a",
            },
            session_id="s1",
            model_used="test",
        )
        assert not err
        m1 = json.loads(m1_raw)
        assert m1["mission_id"].startswith("neo-mission-investigacion-pandas-")
        assert m1["image"] == "neo-mission-base:rocky9"
        assert m1["worker_distro"] == "rocky9"
        assert "MISSION_EXEC_OK" in m1["stdout"]
        rocky_b64 = base64.b64encode(b"FROM rockylinux").decode("ascii")
        assert any(rocky_b64 in s for s in ssh_history)
        assert probe_attempts >= 2
        assert backend.qemu_create_calls[0]["memory"] == "2048"
        assert backend.qemu_create_calls[0]["ciuser"] == "rocky"
        assert "bridge=vmbr1,tag=40" in backend.qemu_create_calls[0]["net0"]
        assert any(f"rocky@{m1['host']}" in argv for argv in ssh_argvs)
        assert any(
            "cloud-init status --wait" in s
            and "pgrep -x dnf" in s
            and "docker-ce" in s
            and "p7zip-plugins" in s
            and "firewall-cmd" in s
            for s in ssh_history
        )
        assert any(":/work:z" in s for s in ssh_history)

        # Running a task inside the active mission works; invalid mission IDs are rejected.
        ex_raw, err = await registry.execute(
            "lab_docker_mission",
            {"action": "exec_mission", "mission_id": m1["mission_id"], "command": "python3 -V"},
            session_id="s1",
            model_used="test",
        )
        assert not err and "MISSION_EXEC_OK" in json.loads(ex_raw)["stdout"]

        _, err_bad = await registry.execute(
            "lab_docker_mission",
            {"action": "exec_mission", "mission_id": "neo-postgres", "command": "id"},
            session_id="s1",
            model_used="test",
        )
        assert err_bad

        # Fetch + unpack Kali .7z -> serve HTTP from worker -> import into Proxmox & clean up.
        imp_raw, err = await registry.execute(
            "lab_docker_mission",
            {
                "action": "fetch_and_import_image",
                "url": "https://cdimage.kali.org/kali-2026/kali-linux-2026-qemu-amd64.qcow2.7z",
            },
            session_id="s1",
            model_used="test",
        )
        assert not err
        imp = json.loads(imp_raw)
        assert imp["ok"] is True
        assert imp["volid"] == "local:import/kali-linux-2026-qemu-amd64.qcow2"
        assert imp["content"] == "import"
        assert any(
            d["url"].startswith(f"http://{m1['host']}:8877/") for d in backend.download_url_calls
        )
        assert any("kill 4242" in s for s in ssh_history)
        assert imp["mission_id"] not in running_containers

        # CAPTCHA gate on browser form stops cleanly without bypassing, and deletes temp container.
        captcha_mode = True
        cap_raw, err = await registry.execute(
            "lab_docker_mission",
            {
                "action": "fetch_and_import_image",
                "url": "https://www.microsoft.com/en-us/evalcenter",
                "browser_form": {
                    "fields": {"input[name='firstName']": "Nelson"},
                    "submit_selector": "button[type='submit']",
                },
            },
            session_id="s1",
            model_used="test",
        )
        assert not err
        cap = json.loads(cap_raw)
        assert cap["ok"] is False
        assert cap["blocked_reason"] == "captcha_or_antibot"
        assert len(running_containers) == 1  # only m1 remains

        # Closing all active missions and shutting down worker cleans containers and stops VM.
        close_raw, err = await registry.execute(
            "lab_docker_mission",
            {"action": "close_mission", "all_missions": True, "shutdown_worker": True},
            session_id="s1",
            model_used="test",
        )
        assert not err
        closed = json.loads(close_raw)
        assert closed["removed_missions"] == [m1["mission_id"]]
        assert closed["worker_shutdown"] is True
        assert not running_containers
        assert backend.pool_members[m1["vmid"]]["status"] == "stopped"
