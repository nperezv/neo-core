"""Tests for Mark II AWX / Ansible Copilot (read-only API, YAML auditor, and scaffold)."""

import json
import textwrap
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from neo_core.config import Settings
from neo_core.core.protocols import ProtocolManager
from neo_core.db.store import InMemoryStore
from neo_core.main import create_app
from neo_core.tools.awx import AWXClient, audit_ansible_playbook
from neo_core.tools.registry import ToolRegistry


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
    assert {"awx_inspect", "awx_audit_playbook", "awx_scaffold_bundle"}.issubset(names)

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
        live = client.get("/v1/awx/status").json()
        assert live["ok"] is True
        assert live["active_node"] == "pmadinf-awx01"
