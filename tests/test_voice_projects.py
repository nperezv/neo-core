"""Regression tests for voice, full Claude routing, and isolated project contexts."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from neo_core.agent.loop import NeoAgent
from neo_core.config import Settings
from neo_core.core.protocols import ProtocolManager
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import LLMResponse, LLMRouter, ModelTier, TokenUsage, ToolCall
from neo_core.main import create_app
from neo_core.tools.registry import ToolRegistry
from neo_core.voice.tts import clean_text_for_speech


class _FakeSynthesizer:
    async def synthesize_mp3(self, text: str) -> bytes:
        cleaned = clean_text_for_speech(text)
        return f"MP3:{cleaned}".encode()


def _make_agent(cfg: Settings, store: InMemoryStore):
    protocols = ProtocolManager()
    tools = ToolRegistry(cfg, store, protocols)
    router = LLMRouter(cfg)
    return NeoAgent(cfg, store, router, protocols, tools), tools, router, protocols


async def test_project_atlas_keeps_claude_all_tools_and_isolates_context(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = Settings(
        workspace_root=str(tmp_path / "workspace"),
        llm_api_key="sk-ant-test",
        ha_token="",
    )
    store = InMemoryStore()
    agent, tools, router, protocols = _make_agent(cfg, store)

    calls: list[dict[str, Any]] = []

    async def fake_complete(messages, **kwargs):
        calls.append({"messages": messages, **kwargs})
        last_user = messages[-1].text
        tool_names = {t.name for t in kwargs["tools"]}
        assert {"pve_lab_provision", "awx_manage", "sandbox_run", "web_search"}.issubset(tool_names)
        assert kwargs["tier"] in {ModelTier.FAST, ModelTier.ENGINEER}
        assert kwargs["private_mode"] is False

        if "Llámalo Atlas" in last_user and not any(
            m.role == "tool_results" for m in messages
        ):
            return LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(id="t1", name="open_project", arguments={"name": "Atlas"}),
                    ToolCall(
                        id="t2",
                        name="save_memory",
                        arguments={
                            "kind": "decision",
                            "title": "SO base",
                            "body": "Usaremos Debian 12 para el clúster.",
                        },
                    ),
                ],
                model="claude-haiku-5-5",
                provider="anthropic",
                usage=TokenUsage(),
            )
        if "proyecto Sur" in last_user and not any(m.role == "tool_results" for m in messages):
            return LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(id="t3", name="open_project", arguments={"name": "Sur"}),
                    ToolCall(
                        id="t4",
                        name="save_memory",
                        arguments={
                            "kind": "note",
                            "title": "Puerto",
                            "body": "Puerto 9090 solo en Sur.",
                        },
                    ),
                ],
                model="claude-haiku-5-5",
                provider="anthropic",
                usage=TokenUsage(),
            )
        return LLMResponse(
            text="Proyecto Atlas abierto y aislado en su propio expediente, señor.",
            tool_calls=[],
            model="claude-haiku-5-5",
            provider="anthropic",
            usage=TokenUsage(),
        )

    monkeypatch.setattr(router, "complete", fake_complete)

    r1 = await agent.chat(
        "Neo, abre un proyecto nuevo, todo queda entre nosotros. Llámalo Atlas.",
        session_id="hud_1",
    )
    assert r1.project_slug == "atlas"
    assert r1.project_name == "Atlas"
    assert r1.provider == "anthropic"

    # Workspace files inside Atlas write to /workspace/projects/atlas/
    out, err = await tools.execute(
        "workspace_write",
        {"path": "design.md", "content": "Atlas v1"},
        session_id="hud_1",
        model_used="test",
    )
    assert not err, out
    assert (tmp_path / "workspace" / "projects" / "atlas" / "design.md").read_text() == "Atlas v1"

    gen_mems, _ = await tools.execute(
        "search_memories", {}, session_id="hud_gen", model_used="t"
    )
    assert "Debian 12" not in gen_mems

    r2 = await agent.chat("Abre el proyecto Sur", session_id="hud_2")
    assert r2.project_slug == "sur"
    sur_mems, _ = await tools.execute("search_memories", {}, session_id="hud_2", model_used="t")
    assert "Puerto 9090" in sur_mems and "Debian 12" not in sur_mems

    await agent.chat("Siguiente paso en el despliegue", session_id="hud_1")
    last_atlas_call = calls[-1]
    combined = "\n".join(m.text for m in last_atlas_call["messages"])
    assert "Usaremos Debian 12" in combined
    assert "Puerto 9090" not in combined
    assert "proyecto Sur" not in combined

    resumed_raw, err = await tools.execute(
        "resume_project", {"name_or_slug": "Atlas"}, session_id="hud_3", model_used="test"
    )
    assert not err
    resumed_data = json.loads(resumed_raw)
    assert resumed_data["project"]["slug"] == "atlas"
    assert any("Debian 12" in m["body"] for m in resumed_data["memories"])
    assert any(f["path"] == "design.md" for f in resumed_data["files"])

    closed_raw, err = await tools.execute(
        "close_project", {"archive": True}, session_id="hud_3", model_used="test"
    )
    assert not err and json.loads(closed_raw)["archived"] is True
    assert (await store.project_session("hud_3"))["project"] is None

    reopened_raw, err = await tools.execute(
        "resume_project", {"name_or_slug": "atlas"}, session_id="hud_3", model_used="test"
    )
    assert not err and json.loads(reopened_raw)["project"]["status"] == "active"

    protocols.activate("private_server")
    tier, priv = agent.select_tier("Diseña arquitectura Kubernetes")
    assert tier == ModelTier.LOCAL and priv is True


def test_project_chat_stream_and_projects_endpoints_preserve_voice(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = Settings(
        workspace_root=str(tmp_path / "workspace"),
        llm_api_key="sk-ant-test",
        ha_token="ha-tok",
        ha_media_player="media_player.mi_smart_speaker_lite1372",
        tts_enabled=True,
        pg_dsn="",
    )
    store = InMemoryStore()
    app = create_app(
        cfg, enable_background=False, store=store, synthesizer=_FakeSynthesizer()
    )

    with TestClient(app) as client:
        container = client.app.state.container

        async def fake_stream(messages, *, on_text_delta, **kwargs):
            text = "Proyecto Atlas preparado, señor. Todo listo para continuar."
            await on_text_delta(text)
            return LLMResponse(
                text=text,
                tool_calls=[],
                model="claude-haiku-5-5",
                provider="anthropic",
                usage=TokenUsage(),
            )

        cast_clips: list[str] = []

        def fake_cast(clip_id: str) -> dict[str, object]:
            cast_clips.append(clip_id)
            return {"ok": True, "entity_id": cfg.ha_media_player, "clip_id": clip_id}

        monkeypatch.setattr(container.router, "complete_stream", fake_stream)
        monkeypatch.setattr(container, "dispatch_clip_cast", fake_cast)

        asyncio.run(store.upsert_project("private:legacyhash:atlas", "Atlas"))
        asyncio.run(store.upsert_project("atlas", "Atlas"))
        sel = client.post(
            "/v1/projects/select", json={"session_id": "hud_main", "slug": "atlas"}
        )
        assert sel.status_code == 200
        assert sel.json()["active_project"]["slug"] == "atlas"

        proj_list = client.get("/v1/projects", params={"session_id": "hud_main"}).json()
        assert proj_list["active_project"]["slug"] == "atlas"
        assert [p["slug"] for p in proj_list["projects"]] == ["atlas"]

        resp = client.post(
            "/v1/chat/stream",
            json={
                "message": "Hola Neo, estado de Atlas",
                "session_id": "hud_main",
                "speak_mode": "both",
            },
        )
        assert resp.status_code == 200
        events = [
            json.loads(line[6:])
            for line in resp.text.splitlines()
            if line.startswith("data: ")
        ]
        event_types = [e["type"] for e in events]
        assert "audio" in event_types
        assert event_types[-1] == "done"
        done_ev = events[-1]
        assert done_ev["project_slug"] == "atlas"
        assert done_ev["project_name"] == "Atlas"
        assert done_ev["provider"] == "anthropic"
        assert len(cast_clips) == 1

        audio_ev = next(e for e in events if e["type"] == "audio")
        clip_path = audio_ev["url"].removeprefix("http://localhost:8080")
        clip_res = client.get(clip_path)
        assert clip_res.status_code in {200, 206}

        # delete_project requires confirmation, then cleans DB + legacy private slugs + folder
        gate_out, err = asyncio.run(
            container.tools.execute(
                "delete_project",
                {"delete_all": True, "confirmed": False},
                session_id="hud_main",
                model_used="test",
            )
        )
        assert not err and json.loads(gate_out)["requires_confirmation"] is True

        # Provisioned resources inside an active project are recorded in project memory
        asyncio.run(
            container.tools._track_project_resource(
                {"slug": "atlas", "name": "Atlas"},
                "pve_lab_provision",
                {"action": "create_lxc"},
                {"ok": True, "vmid": 9001, "name": "neo-lab-k8s-master", "type": "lxc"},
            )
        )
        atlas_facts = asyncio.run(store.search_memories(project_slug="atlas"))
        assert any("vmid=9001" in m["body"] for m in atlas_facts)

        container.workshop.for_project("atlas").write_file("tmp.txt", "bye")
        del_out, err = asyncio.run(
            container.tools.execute(
                "delete_project",
                {"delete_all": True, "confirmed": True},
                session_id="hud_main",
                model_used="test",
            )
        )
        assert not err and len(json.loads(del_out)["deleted"]) == 2
        assert not (tmp_path / "workspace" / "projects" / "atlas").exists()
        rem = client.get("/v1/projects", params={"include_archived": True}).json()
        assert rem["projects"] == []


async def test_delete_memory_and_session_topic_purge(tmp_path: Path) -> None:
    cfg = Settings(workspace_root=str(tmp_path), llm_api_key="sk-ant-test", ha_token="")
    store = InMemoryStore()
    tools = ToolRegistry(cfg, store, ProtocolManager())

    await store.save_memory("fact", "Atlas viejo", "Restos de Atlas", project_slug=None)
    await store.save_memory("note", "GitLab pendiente", "Revisar runner GitLab", project_slug=None)
    await store.save_memory("fact", "DNS casa", "OPNsense en 10.100.99.1", project_slug=None)

    await store.append_message("hud_main", "user", "Hola")
    await store.append_message("hud_main", "assistant", "Retomamos lo del GitLab cuando quiera.")
    await store.append_message("hud_main", "user", "Qué hora es?")

    gate_raw, err = await tools.execute(
        "delete_memory",
        {"query": "Atlas"},
        session_id="hud_main",
        model_used="test",
    )
    assert not err
    gate = json.loads(gate_raw)
    assert gate["requires_confirmation"] is True
    assert gate["target"]["matched_memories"][0]["title"] == "Atlas viejo"

    del_raw, err = await tools.execute(
        "delete_memory",
        {"query": "Atlas", "confirmed": True},
        session_id="hud_main",
        model_used="test",
    )
    assert not err and json.loads(del_raw)["memories_deleted"] == 1

    del_git, err = await tools.execute(
        "delete_memory",
        {"query": "GitLab", "confirmed": True, "also_clear_session_topic": True},
        session_id="hud_main",
        model_used="test",
    )
    assert not err
    git_res = json.loads(del_git)
    assert git_res["memories_deleted"] == 1
    assert git_res["chat_messages_cleared"] == 1

    remaining_mems = await store.search_memories(limit=10)
    assert [m["title"] for m in remaining_mems] == ["DNS casa"]
    remaining_msgs = await store.get_recent_messages("hud_main", limit=10)
    assert all("GitLab" not in m["content"] for m in remaining_msgs)
