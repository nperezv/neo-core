"""Tests for Mark II asynchronous background subagent jobs and HTTP/tool controls."""

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from neo_core.agent.loop import NeoAgent
from neo_core.config import Settings
from neo_core.core.jobs import BackgroundJobManager, JobStatus
from neo_core.core.protocols import ProtocolManager
from neo_core.core.scheduler import ProactiveNotification
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import LLMResponse, LLMRouter, TokenUsage
from neo_core.main import create_app
from neo_core.tools.registry import ToolRegistry


@pytest.mark.asyncio
async def test_background_job_runs_isolated_notifies_and_blocks_recursion(monkeypatch) -> None:
    cfg = Settings(llm_api_key="sk-ant-test", ha_token="")
    store = InMemoryStore()
    protocols = ProtocolManager()
    router = LLMRouter(cfg)
    tools = ToolRegistry(cfg, store, protocols)
    agent = NeoAgent(cfg, store, router, protocols, tools)

    notifications: list[ProactiveNotification] = []

    async def capture_notify(notif: ProactiveNotification) -> None:
        notifications.append(notif)

    jobs = BackgroundJobManager(cfg, agent, on_notify=capture_notify)
    tools.set_job_manager(jobs)

    seen_tool_names: list[str] = []

    async def fake_complete(messages, **kwargs):
        seen_tool_names.extend(t.name for t in (kwargs.get("tools") or []))
        return LLMResponse(
            text="Auditoría completada: sin anomalías en Proxmox ni AWX.",
            tool_calls=[],
            model="claude-sonnet-5-5",
            provider="anthropic",
            usage=TokenUsage(input_tokens=40, output_tokens=20),
        )

    monkeypatch.setattr(router, "complete", fake_complete)

    out, is_err = await tools.execute(
        "spawn_background_job",
        {
            "title": "Auditar homelab",
            "objective": "Revisa nodos y última ejecución AWX.",
            "tier": "engineer",
        },
        session_id="hud_main",
        model_used="claude-haiku-5-5",
    )
    assert is_err is False
    job_id = json.loads(out)["job"]["job_id"]

    # Wait briefly for background task to complete
    for _ in range(50):
        cur = jobs.get(job_id)
        if cur is not None and cur.status == JobStatus.COMPLETED:
            break
        await asyncio.sleep(0.02)

    completed = jobs.get(job_id)
    assert completed is not None
    assert completed.status == JobStatus.COMPLETED
    assert "sin anomalías" in completed.result
    assert "spawn_background_job" not in seen_tool_names
    assert "cancel_background_job" not in seen_tool_names
    assert len(notifications) == 1
    assert notifications[0].kind == "background_job"
    assert "Auditar homelab" in notifications[0].title

    list_out, _ = await tools.execute(
        "list_background_jobs",
        {"status": "completed"},
        session_id="hud_main",
        model_used="claude-haiku-5-5",
    )
    listed = json.loads(list_out)
    assert listed["active_count"] == 0
    assert listed["jobs"][0]["job_id"] == job_id


@pytest.mark.asyncio
async def test_background_job_failure_and_cancellation_and_api(monkeypatch) -> None:
    cfg = Settings(llm_api_key="sk-ant-test", ha_token="")
    app = create_app(cfg, enable_background=False)

    async def slow_or_failing_complete(messages, **kwargs):
        text = messages[-1].text
        if "explode" in text:
            raise RuntimeError("Upstream timeout")
        await asyncio.sleep(5)
        return LLMResponse(text="done", model="claude-sonnet-5-5", provider="anthropic")

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.container.router, "complete", slow_or_failing_complete)

        hud = client.get("/")
        assert "Trabajos en 2º Plano" in hud.text

        fail_res = client.post(
            "/v1/jobs",
            json={"title": "Failing probe", "objective": "Please explode now"},
        )
        assert fail_res.status_code == 200
        fail_id = fail_res.json()["job"]["job_id"]

        # Let failure path settle asynchronously via polling GET /v1/jobs/{id}
        failed_body = {}
        for _ in range(40):
            failed_body = client.get(f"/v1/jobs/{fail_id}").json()["job"]
            if failed_body["status"] == "failed":
                break
        assert failed_body["status"] == "failed"
        assert "Upstream timeout" in failed_body["error"]

        slow_res = client.post(
            "/v1/jobs",
            json={"title": "Long probe", "objective": "Run long validation"},
        )
        assert slow_res.status_code == 200
        slow_id = slow_res.json()["job"]["job_id"]

        cancel_res = client.post(f"/v1/jobs/{slow_id}/cancel")
        assert cancel_res.status_code == 200
        assert cancel_res.json()["job"]["status"] == "cancelled"

        listed = client.get("/v1/jobs").json()
        assert len(listed["jobs"]) >= 2


def test_modules_using_type_checking_enable_future_annotations() -> None:
    """Guard against Python 3.12 NameError when running code built/tested on Python 3.14."""
    src_root = Path(__file__).resolve().parent.parent / "src"
    for py_file in src_root.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        if "TYPE_CHECKING" in text:
            assert "from __future__ import annotations" in text, str(py_file)
