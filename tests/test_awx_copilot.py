"""Tests for Mark II AWX / Ansible Copilot (read-only API, YAML auditor, and scaffold)."""

import json
import textwrap
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from neo_core.config import Settings
from neo_core.core.protocols import ProtocolManager
from neo_core.db.store import InMemoryStore
from neo_core.main import create_app
from neo_core.tools.awx import AWXClient, audit_ansible_playbook
from neo_core.tools.registry import ToolRegistry


@pytest.mark.parametrize(
    ("variables", "status"),
    [
        ("ansible_host: 10.100.30.150\nansible_password: hidden", "stored"),
        ('{"ansible_host":"10.100.30.150"}', "stored"),
        ("{}", "not_set_on_host"),
        ("[invalid", "unreadable"),
        ("ansible_host: '{{ target }}'", "unresolved"),
        (None, "unavailable"),
    ],
)
async def test_inventory_address(variables: str | None, status: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path == "/api/v2/inventories/2/hosts/":
            row = {"id": 2, "name": "neo-lab-test-debian"}
            if variables and variables.startswith("{"):
                row["variables"] = variables
            return httpx.Response(200, json={"results": [row]})
        assert request.url.path == "/api/v2/hosts/2/"
        return httpx.Response(200, json={"inventory": 2, "id": 2, "variables": variables})

    cfg = Settings(awx_url="http://awx.test", awx_token="test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await AWXClient(cfg, client=client).list_inventory_hosts(2)
    host = result["hosts"][0]
    assert host["ansible_host_status"] == status
    assert host.get("ansible_host") == ("10.100.30.150" if status == "stored" else None)
    assert "hidden" not in json.dumps(result)


@pytest.mark.asyncio
async def test_awx_client_read_only_queries_and_redaction() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.headers.get("Authorization") == "Bearer awx-secret-tok"
        p = request.url.path

        if p == "/api/v2/ping/":
            return httpx.Response(
                200,
                json={
                    "ha": False,
                    "version": "24.6.1",
                    "active_node": "pmadinf-awx01",
                    "instances": [{"node": "pmadinf-awx01", "node_type": "hybrid", "capacity": 42}],
                },
            )
        if p == "/api/v2/job_templates/":
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "results": [
                        {
                            "id": 7,
                            "name": "Patch Debian",
                            "description": "Unattended updates",
                            "job_type": "run",
                            "playbook": "patch.yml",
                            "survey_enabled": True,
                            "summary_fields": {
                                "inventory": {"name": "Homelab"},
                                "project": {"name": "Infra Playbooks"},
                            },
                        }
                    ],
                },
            )
        if p == "/api/v2/job_templates/7/":
            return httpx.Response(
                200,
                json={
                    "id": 7,
                    "name": "Patch Debian",
                    "job_type": "run",
                    "playbook": "patch.yml",
                    "extra_vars": "target_env: prod\ndb_password: super_secret_value\n",
                    "survey_enabled": True,
                    "summary_fields": {
                        "inventory": {"name": "Homelab"},
                        "project": {"name": "Infra Playbooks"},
                    },
                },
            )
        if p == "/api/v2/job_templates/7/survey_spec/":
            return httpx.Response(
                200,
                json={
                    "name": "Patch Survey",
                    "spec": [
                        {
                            "question_name": "Vault Password",
                            "variable": "vault_pass",
                            "type": "password",
                            "required": True,
                            "default": "plaintext-default-leak",
                        },
                        {
                            "question_name": "Reboot Flag",
                            "variable": "allow_reboot",
                            "type": "multiplechoice",
                            "required": True,
                            "default": "false",
                            "choices": "true\nfalse",
                        },
                    ],
                },
            )
        if p == "/api/v2/inventories/":
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "results": [
                        {
                            "id": 3,
                            "name": "Homelab",
                            "total_hosts": 4,
                            "hosts_with_active_failures": 1,
                            "variables": "",
                            "summary_fields": {"organization": {"name": "Default"}},
                        }
                    ],
                },
            )
        if p == "/api/v2/inventories/3/hosts/":
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "results": [
                        {
                            "id": 11,
                            "name": "pmadinf-neo01",
                            "enabled": True,
                            "has_active_failures": False,
                            "description": "NEO Core CT",
                        }
                    ],
                },
            )
        if p == "/api/v2/projects/":
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "results": [
                        {
                            "id": 2,
                            "name": "Infra Playbooks",
                            "scm_type": "git",
                            "scm_url": "https://github.com/nperezv/ansible.git",
                            "scm_branch": "main",
                            "status": "successful",
                        }
                    ],
                },
            )
        if p == "/api/v2/jobs/":
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "results": [
                        {
                            "id": 42,
                            "name": "Patch Debian",
                            "status": "failed",
                            "failed": True,
                            "playbook": "patch.yml",
                            "elapsed": 12.4,
                        }
                    ],
                },
            )
        if p == "/api/v2/jobs/42/":
            return httpx.Response(
                200,
                json={
                    "id": 42,
                    "name": "Patch Debian",
                    "status": "failed",
                    "failed": True,
                    "playbook": "patch.yml",
                },
            )
        if p == "/api/v2/jobs/42/stdout/":
            lines = [f"TASK [step {i}]" for i in range(1, 26)]
            lines.append("fatal: [pmadinf-neo01]: FAILED! => unreachable")
            return httpx.Response(200, text="\n".join(lines))
        return httpx.Response(404)

    cfg = Settings(awx_url="http://10.100.30.104", awx_token="awx-secret-tok")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        awx = AWXClient(cfg, client=c)
        ping = await awx.ping()
        assert ping["version"] == "24.6.1"

        tpls = await awx.list_job_templates()
        assert tpls["templates"][0]["playbook"] == "patch.yml"

        detail = await awx.get_job_template_detail(7)
        assert detail["template"]["extra_vars"]["db_password"] == "***REDACTED***"
        assert detail["template"]["survey"]["spec"][0]["default"] == "***MASKED***"

        invs = await awx.list_inventories()
        assert invs["inventories"][0]["hosts_with_active_failures"] == 1
        hosts = await awx.list_inventory_hosts(3)
        assert hosts["hosts"][0]["name"] == "pmadinf-neo01"

        projs = await awx.list_projects()
        assert projs["projects"][0]["scm_branch"] == "main"

        jobs = await awx.list_jobs(status="failed")
        assert jobs["jobs"][0]["id"] == 42

        log = await awx.get_job_log(42, tail_lines=10)
        assert log["truncated"] is True
        assert "unreachable" in log["stdout_tail"]


def test_audit_ansible_playbook_detects_secrets_shell_and_vault() -> None:
    risky_yaml = textwrap.dedent(
        """
        - hosts: all
          vars:
            api_token: "hardcoded-live-token"
          tasks:
            - apt:
                name: nginx
                state: latest
            - shell: systemctl restart nginx
        """
    )
    res = audit_ansible_playbook(risky_yaml)
    rules = {f["rule"] for f in res["findings"]}
    assert "plaintext-secret" in rules
    assert "fqcn-builtins" in rules
    assert "no-idempotent-shell-guard" in rules
    assert "package-latest" in rules
    assert res["idempotent_ready"] is False

    vault_yaml = textwrap.dedent(
        """
        - name: Encrypted Vault Play
          hosts: all
          vars:
            db_password: !vault |
              $ANSIBLE_VAULT;1.1;AES256
              313233
          tasks:
            - name: Check service cleanly
              ansible.builtin.command: uptime
              changed_when: false
        """
    )
    clean_res = audit_ansible_playbook(vault_yaml)
    assert clean_res["valid_yaml"] is True
    assert clean_res["idempotent_ready"] is True
    assert clean_res["summary"]["high"] == 0

    encrypted_blob = "$ANSIBLE_VAULT;1.1;AES256\n30313233"
    blob_res = audit_ansible_playbook(encrypted_blob)
    assert blob_res["encrypted_vault"] is True
    assert blob_res["idempotent_ready"] is True


@pytest.mark.asyncio
async def test_scaffold_awx_bundle_and_fastapi_awx_status(tmp_path: Path, monkeypatch) -> None:
    cfg = Settings(llm_api_key="sk-ant-test", ha_token="", workspace_root=str(tmp_path))
    store = InMemoryStore()
    protocols = ProtocolManager()
    tools = ToolRegistry(cfg, store, protocols)

    names = {t.name for t in tools.definitions()}
    assert {
        "awx_inspect",
        "awx_audit_playbook",
        "awx_scaffold_bundle",
        "awx_manage",
    }.issubset(names)

    out, is_err = await tools.execute(
        "awx_scaffold_bundle",
        {
            "slug": "deploy-app",
            "name": "Deploy Homelab App",
            "hosts": "app_servers",
            "survey_vars": [
                {"variable": "app_version", "type": "text", "required": True, "default": "1.2.0"},
                {
                    "variable": "db_admin_password",
                    "type": "password",
                    "required": True,
                    "default": "should-never-leak",
                },
            ],
        },
        session_id="s1",
        model_used="claude-sonnet-5-5",
    )
    assert is_err is False
    parsed = json.loads(out)
    assert parsed["audit"]["idempotent_ready"] is True
    assert "ansible/deploy-app/playbook.yml" in parsed["files"]
    assert "ansible/deploy-app/survey_spec.json" in parsed["files"]

    survey_data = json.loads((tmp_path / "ansible" / "deploy-app" / "survey_spec.json").read_text())
    assert survey_data["spec"][1]["default"] == ""

    audit_out, audit_err = await tools.execute(
        "awx_audit_playbook",
        {"workspace_path": "ansible/deploy-app/playbook.yml"},
        session_id="s1",
        model_used="claude-sonnet-5-5",
    )
    assert audit_err is False
    assert json.loads(audit_out)["idempotent_ready"] is True

    app = create_app(cfg, enable_background=False)
    with TestClient(app) as client:
        status = client.get("/v1/status").json()
        assert status["integrations"]["awx_configured"] is False
        unconf = client.get("/v1/awx/status").json()
        assert unconf["configured"] is False
        assert unconf["ok"] is False

    cfg_live = Settings(
        llm_api_key="sk-ant-test",
        ha_token="",
        workspace_root=str(tmp_path),
        awx_url="http://10.100.30.104",
        awx_token="tok-123",
    )
    app_live = create_app(cfg_live, enable_background=False)

    async def fake_ping():
        return {"ok": True, "version": "24.6.1", "active_node": "pmadinf-awx01"}

    with TestClient(app_live) as client:
        monkeypatch.setattr(app_live.state.container.awx, "ping", fake_ping)
        assert client.get("/v1/status").json()["integrations"]["awx_configured"] is True
        assert client.get("/v1/status").json()["integrations"]["awx_write_enabled"] is False
        live = client.get("/v1/awx/status").json()
        assert live["ok"] is True
        assert live["write_enabled"] is False
        assert live["active_node"] == "pmadinf-awx01"


@pytest.mark.asyncio
async def test_awx_write_create_template_launch_and_wait_flow() -> None:
    posts: list[tuple[str, dict]] = []
    job_polls = 0
    proj_polls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal job_polls, proj_polls
        p = request.url.path
        m = request.method
        if m == "GET":
            if p == "/api/v2/organizations/":
                return httpx.Response(200, json={"count": 1, "results": [{"id": 1, "name": "Ops"}]})
            if p == "/api/v2/credentials/":
                return httpx.Response(
                    200,
                    json={
                        "count": 1,
                        "results": [
                            {
                                "id": 5,
                                "name": "SSH Homelab",
                                "summary_fields": {"credential_type": {"name": "Machine"}},
                            }
                        ],
                    },
                )
            if p == "/api/v2/projects/2/playbooks/":
                return httpx.Response(200, json=["patch.yml", "docker_setup.yml"])
            if p == "/api/v2/project_updates/30/":
                proj_polls += 1
                st = "running" if proj_polls == 1 else "successful"
                return httpx.Response(200, json={"id": 30, "status": st})
            if p == "/api/v2/job_templates/99/":
                return httpx.Response(
                    200,
                    json={
                        "id": 99,
                        "name": "Patch Debian",
                        "playbook": "patch.yml",
                        "job_type": "run",
                        "limit": "",
                        "summary_fields": {"inventory": {"name": "Lab Hosts"}},
                    },
                )
            if p == "/api/v2/jobs/77/":
                job_polls += 1
                st = "running" if job_polls == 1 else "successful"
                return httpx.Response(
                    200,
                    json={
                        "id": 77,
                        "name": "Patch Debian",
                        "status": st,
                        "failed": False,
                        "playbook": "patch.yml",
                    },
                )
            if p == "/api/v2/jobs/77/stdout/":
                return httpx.Response(200, text="PLAY RECAP\npmadinf-neo01 : ok=3 changed=1")

        if m == "POST":
            body = json.loads(request.content.decode() or "{}")
            posts.append((p, body))
            if p == "/api/v2/inventories/":
                return httpx.Response(201, json={"id": 10, "name": body["name"]})
            if p == "/api/v2/inventories/10/hosts/":
                return httpx.Response(201, json={"id": 101, "name": body["name"]})
            if p == "/api/v2/projects/2/update/":
                return httpx.Response(202, json={"project_update": 30})
            if p == "/api/v2/job_templates/":
                return httpx.Response(201, json={"id": 99, "name": body["name"]})
            if p == "/api/v2/job_templates/99/credentials/":
                return httpx.Response(204)
            if p == "/api/v2/job_templates/99/survey_spec/":
                return httpx.Response(200, json={"ok": True})
            if p == "/api/v2/job_templates/99/launch/":
                return httpx.Response(201, json={"job": 77, "status": "pending"})

        return httpx.Response(404)

    ro_cfg = Settings(awx_url="http://10.100.30.104", awx_token="tok", awx_allow_write=False)
    rw_cfg = Settings(awx_url="http://10.100.30.104", awx_token="tok", awx_allow_write=True)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        ro_awx = AWXClient(ro_cfg, client=c, poll_interval=0.01)
        with pytest.raises(PermissionError, match="NEO_AWX_ALLOW_WRITE"):
            await ro_awx.create_inventory("Test Inv")

        awx = AWXClient(rw_cfg, client=c, poll_interval=0.01)
        assert (await awx.list_organizations())["organizations"][0]["name"] == "Ops"
        assert (await awx.list_credentials())["credentials"][0]["id"] == 5
        assert "patch.yml" in (await awx.list_project_playbooks(2))["playbooks"]

        inv = await awx.create_inventory("Lab Hosts")
        assert inv["inventory"]["id"] == 10
        host = await awx.add_inventory_host(10, "neo-lab-web1")
        assert host["host"]["id"] == 101
        sync = await awx.sync_project(2, wait=True)
        assert sync["status"] == "successful"

        # Confirmation gates MUST prevent HTTP POST before confirmed=True
        tpl_gate = await awx.create_job_template(
            name="Patch Debian",
            inventory_id=10,
            project_id=2,
            playbook="patch.yml",
            credential_ids=[5],
            extra_vars={"api_token": "plain-secret"},
            confirmed=False,
        )
        assert tpl_gate["requires_confirmation"] is True
        assert tpl_gate["plan"]["extra_vars"]["api_token"] == "***REDACTED***"
        assert not any(p == "/api/v2/job_templates/" for p, _ in posts)

        tpl_ok = await awx.create_job_template(
            name="Patch Debian",
            inventory_id=10,
            project_id=2,
            playbook="patch.yml",
            credential_ids=[5],
            survey_spec={"name": "Patch", "spec": [{"variable": "reboot", "type": "text"}]},
            confirmed=True,
        )
        assert tpl_ok["template"]["id"] == 99

        launch_gate = await awx.launch_job_template(99, limit="web*", confirmed=False)
        assert launch_gate["requires_confirmation"] is True
        assert not any(p.endswith("/launch/") for p, _ in posts)

        launched = await awx.launch_job_template(99, limit="web*", wait=True, confirmed=True)
        assert launched["ok"] is True
        assert launched["job"]["status"] == "successful"
        assert "PLAY RECAP" in launched["stdout_tail"]


@pytest.mark.asyncio
async def test_awx_create_credential_and_project_via_registry(tmp_path: Path) -> None:
    posts: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        m = request.method
        p = request.url.path
        if m == "GET":
            if p == "/api/v2/organizations/":
                return httpx.Response(200, json={"results": [{"id": 1, "name": "Default"}]})
            if p == "/api/v2/credential_types/":
                return httpx.Response(200, json={"results": [{"id": 1, "name": "Machine"}]})
            if p == "/api/v2/project_updates/44/":
                return httpx.Response(200, json={"id": 44, "status": "successful"})
        if m == "POST":
            body = json.loads(request.content.decode() or "{}")
            posts.append((p, body))
            if p == "/api/v2/credentials/":
                return httpx.Response(201, json={"id": 12, "name": body["name"]})
            if p == "/api/v2/projects/":
                return httpx.Response(
                    201,
                    json={"id": 18, "name": body["name"], "status": "pending"},
                )
            if p == "/api/v2/projects/18/update/":
                return httpx.Response(202, json={"project_update": 44})
        return httpx.Response(404)

    ws_dir = tmp_path / "ws"
    cfg = Settings(
        awx_url="http://10.100.30.104",
        awx_token="tok",
        awx_allow_write=True,
        workspace_root=str(ws_dir),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        awx = AWXClient(cfg, client=c, poll_interval=0.01)
        tools = ToolRegistry(cfg, InMemoryStore(), ProtocolManager(), awx=awx)

        gate_out, err = await tools.execute(
            "awx_manage",
            {"action": "create_credential", "name": "NEO Lab SSH", "confirmed": False},
            session_id="s1",
            model_used="test",
        )
        assert not err
        assert json.loads(gate_out)["requires_confirmation"] is True
        assert not any(p == "/api/v2/credentials/" for p, _ in posts)
        assert "OPENSSH PRIVATE KEY" not in gate_out

        cred_out, err = await tools.execute(
            "awx_manage",
            {"action": "create_credential", "name": "NEO Lab SSH", "confirmed": True},
            session_id="s1",
            model_used="test",
        )
        assert not err
        cred_json = json.loads(cred_out)
        assert cred_json["ok"] is True
        assert cred_json["credential"]["id"] == 12
        assert cred_json["credential"]["auth_method"] == "neo_lab_ed25519"
        assert "OPENSSH PRIVATE KEY" not in cred_out
        sent_cred = next(b for p, b in posts if p == "/api/v2/credentials/")
        assert "OPENSSH PRIVATE KEY" in sent_cred["inputs"]["ssh_key_data"]

        proj_out, err = await tools.execute(
            "awx_manage",
            {
                "action": "create_project",
                "name": "Neo Lab Ops",
                "scm_type": "git",
                "scm_url": "https://github.com/example/ansible-ops.git",
                "confirmed": True,
            },
            session_id="s1",
            model_used="test",
        )
        assert not err
        proj_json = json.loads(proj_out)
        assert proj_json["ok"] is True
        assert proj_json["project"]["id"] == 18
        assert proj_json["sync"]["status"] == "successful"


@pytest.mark.asyncio
async def test_awx_delete_teardown_actions_require_confirmation(tmp_path: Path) -> None:
    deletes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        m = request.method
        p = request.url.path
        if m == "GET":
            if p == "/api/v2/inventories/3/":
                return httpx.Response(200, json={"id": 3, "name": "atlas-lab", "total_hosts": 1})
            if p == "/api/v2/job_templates/8/":
                return httpx.Response(
                    200, json={"id": 8, "name": "atlas-ssh-check", "playbook": "hello_world.yml"}
                )
            if p == "/api/v2/projects/18/":
                return httpx.Response(200, json={"id": 18, "name": "Ops", "scm_url": "https://x"})
        if m == "DELETE":
            deletes.append(p)
            return httpx.Response(204)
        return httpx.Response(404)

    cfg = Settings(
        awx_url="http://10.100.30.104",
        awx_token="tok",
        awx_allow_write=True,
        workspace_root=str(tmp_path),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        awx = AWXClient(cfg, client=c, poll_interval=0.01)
        tools = ToolRegistry(cfg, InMemoryStore(), ProtocolManager(), awx=awx)
        for act, key, val in (
            ("delete_inventory", "inventory_id", 3),
            ("delete_template", "template_id", 8),
            ("delete_project", "project_id", 18),
        ):
            gate, err = await tools.execute(
                "awx_manage",
                {"action": act, key: val, "confirmed": False},
                session_id="s1",
                model_used="test",
            )
            assert not err and json.loads(gate)["requires_confirmation"] is True
        assert deletes == []

        for act, key, val in (
            ("delete_inventory", "inventory_id", 3),
            ("delete_template", "template_id", 8),
            ("delete_project", "project_id", 18),
        ):
            res, err = await tools.execute(
                "awx_manage",
                {"action": act, key: val, "confirmed": True},
                session_id="s1",
                model_used="test",
            )
            assert not err and json.loads(res)["ok"] is True
        assert deletes == [
            "/api/v2/inventories/3/",
            "/api/v2/job_templates/8/",
            "/api/v2/projects/18/",
        ]


@pytest.mark.asyncio
async def test_awx_delete_host_and_cancel_job(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    job_state = {"status": "running", "can_cancel": True}

    def handler(request: httpx.Request) -> httpx.Response:
        m = request.method
        p = request.url.path
        calls.append((m, p))
        if m == "GET" and p == "/api/v2/hosts/12/":
            return httpx.Response(
                200,
                json={
                    "id": 12,
                    "name": "neo-lab-node1",
                    "inventory": 3,
                    "enabled": True,
                    "summary_fields": {"inventory": {"name": "atlas-lab"}},
                },
            )
        if m == "DELETE" and p == "/api/v2/hosts/12/":
            return httpx.Response(204)
        if m == "GET" and p == "/api/v2/jobs/55/":
            return httpx.Response(
                200,
                json={
                    "id": 55,
                    "name": "Deploy nginx",
                    "status": job_state["status"],
                    "playbook": "nginx.yml",
                },
            )
        if m == "GET" and p == "/api/v2/jobs/55/cancel/":
            return httpx.Response(200, json={"can_cancel": job_state["can_cancel"]})
        if m == "POST" and p == "/api/v2/jobs/55/cancel/":
            return httpx.Response(202)
        return httpx.Response(404)

    cfg = Settings(
        awx_url="http://10.100.30.104",
        awx_token="tok",
        awx_allow_write=True,
        workspace_root=str(tmp_path),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        awx = AWXClient(cfg, client=c, poll_interval=0.01)
        tools = ToolRegistry(cfg, InMemoryStore(), ProtocolManager(), awx=awx)

        gate_host, err = await tools.execute(
            "awx_manage",
            {"action": "delete_host", "host_id": 12, "confirmed": False},
            session_id="s1",
            model_used="test",
        )
        assert not err and json.loads(gate_host)["requires_confirmation"] is True

        del_host, err = await tools.execute(
            "awx_manage",
            {"action": "delete_host", "host_id": 12, "confirmed": True},
            session_id="s1",
            model_used="test",
        )
        assert not err and json.loads(del_host)["deleted"]["kind"] == "host"

        gate_job, err = await tools.execute(
            "awx_manage",
            {"action": "cancel_job", "job_id": 55, "confirmed": False},
            session_id="s1",
            model_used="test",
        )
        assert not err and json.loads(gate_job)["requires_confirmation"] is True

        cancel_res, err = await tools.execute(
            "awx_manage",
            {"action": "cancel_job", "job_id": 55, "confirmed": True},
            session_id="s1",
            model_used="test",
        )
        assert not err and json.loads(cancel_res)["canceled"]["job_id"] == 55

        job_state["status"] = "successful"
        done_res, err = await tools.execute(
            "awx_manage",
            {"action": "cancel_job", "job_id": 55, "confirmed": True},
            session_id="s1",
            model_used="test",
        )
        assert not err and json.loads(done_res)["ok"] is False
        assert ("DELETE", "/api/v2/hosts/12/") in calls
        assert ("POST", "/api/v2/jobs/55/cancel/") in calls
