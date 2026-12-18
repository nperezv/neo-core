"""Replay untrusted tool suggestions through the real turn, store and private callbacks."""

import asyncio
import json
from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from neo_core.config import Settings
from neo_core.core.approvals import (
    Approvals,
    Origin,
    Proposal,
    _action_phrase,
    is_ring0_tool,
    model_tools,
    protection,
)
from neo_core.core.protocols import ProtocolManager
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import LLMResponse, TokenUsage, ToolCall
from neo_core.main import create_app
from neo_core.tools.registry import ToolRegistry
from neo_core.voice.owner_audio import BiometricTurn
from neo_core.voice.verifier import is_destructive_tool

HUD = Origin("web", "room", "tab-1")
WHEN = datetime(2032, 12, 13, 10, 30, tzinfo=ZoneInfo("Europe/Madrid"))


def settings(**overrides):
    opts = dict(
        _env_file=None,
        telegram_bot_token="fake",
        telegram_allowed_user_ids="71",
        ha_token="",
        llm_api_key="",
    )
    return Settings(**{**opts, **overrides})


def gate(**overrides):
    cfg = settings(**overrides)
    manager = Approvals(cfg, ToolRegistry(cfg, InMemoryStore(), ProtocolManager()))
    manager.notify = AsyncMock()
    return manager


def close(row):
    return ToolCall(
        "1", "close_agenda_item", {"item_id": row["id"], "status": "cancelled", "confirmed": True}
    )


def infra():
    return ToolCall("2", "pve_lab_lifecycle", {"vmid": 9000, "action": "stop", "confirmed": True})


def mock_response(text, *calls):
    return LLMResponse(
        text=text, tool_calls=list(calls), model="mock", provider="mock", usage=TokenUsage()
    )


def test_independent_gate_and_schema():
    a = gate()
    published = model_tools(a.tools.definitions())
    assert all("confirmed" not in t.input_schema["properties"] for t in published)
    assert protection("future_tool", {}) == "owner"
    assert protection("awx_manage", {"action": "wait_job"}) == "direct"
    assert protection("manage_routine", {"action": []}) == "session"
    assert protection("workspace_write", {"overwrite": True}) == "owner"
    assert protection("schedule_wake_up", {"days_of_week": [1]}) == "session"
    assert protection("control_lights", {}) == "direct"
    assert protection("set_protocol", {"name": "clean_slate", "confirmed": True}) == "owner"
    assert protection("set_protocol", {"name": "private_server"}) == "owner"
    assert protection("set_protocol", {"name": "sleep_mode"}) == "direct"
    assert is_ring0_tool("control_lights") and is_ring0_tool("party_control")
    assert is_ring0_tool("get_weather") and is_ring0_tool("web_search")
    assert not is_ring0_tool("pve_lab_inspect") and not is_ring0_tool("sandbox_run")
    assert not is_ring0_tool("set_protocol") and not is_ring0_tool("workspace_read")
    assert gate(telegram_allowed_user_ids="71,72").owner is None
    assert gate(telegram_allowed_user_ids="71,72", approval_telegram_user_id=71).owner == 71
    assert gate(approval_telegram_user_id=72).owner is None


async def test_two_items_one_confirmation_and_readback():
    a = gate()
    event, notice = [
        await a.store.create_agenda_item(kind, "Consejo", WHEN) for kind in ("event", "reminder")
    ]
    proposal = await a.propose(HUD, [close(event), close(notice)])
    assert "varios" in proposal.message
    for other in (
        Origin("web", "room", "tab-2"),
        Origin("telegram", "room", "tab-1"),
        Origin("web", "new", "tab-1"),
    ):
        assert await a.reply(other, "sí") is None
    assert not (await a.reply(HUD, "sí")).executed
    result = await a.reply(HUD, "Sí, solo el aviso.")
    assert "la cita sigue" in result.message and result.executed == "close_agenda_item"
    assert await a.store.list_agenda_items() == [event]
    assert await a.reply(HUD, "sí") is None


@pytest.mark.parametrize(
    "reply", ["no", "1", "la semana próxima", "sí, pero borra también la cita"]
)
async def test_refusal_or_change_of_topic_cannot_be_used_later(reply):
    a = gate()
    notice = await a.store.create_agenda_item("reminder", "Consejo", WHEN)
    await a.propose(HUD, [close(notice)])
    await a.reply(HUD, reply)
    assert await a.reply(HUD, "sí") is None
    assert await a.store.agenda_item(notice["id"]) == notice


@pytest.mark.parametrize("changed", ["time", "version", "restart", "project"])
async def test_stale_confirmation_fails_closed(changed):
    a = gate()
    row = await a.store.create_agenda_item("reminder", "Consejo", WHEN)
    await a.propose(HUD, [close(row)])
    if changed == "time":
        a.clock = lambda: float("inf")
    elif changed == "restart":
        a = Approvals(a.cfg, a.tools)
    elif changed == "version":
        a.store.agenda[0]["title"] = "Otra cita"
    else:
        await a.store.upsert_project("atlas", "Atlas")
        await a.store.set_project_session(HUD.session, "atlas")
    reply = await a.reply(HUD, "sí")
    assert not reply or not reply.executed
    assert (await a.store.agenda_item(row["id"]))["status"] == "pending"


async def test_no_owner_untrusted_origin_unknown_target_and_failed_send():
    a = gate(telegram_allowed_user_ids="")
    assert "Telegram" in (await a.propose(HUD, [infra()])).message
    a = gate()
    for origin in [Origin("background", "b", ""), Origin("telegram", "tg_72", "tg:72")]:
        await a.propose(origin, [infra()])
    await a.propose(HUD, [close({"id": 123})])
    await a.propose(HUD, [ToolCall("3", "sandbox_run", {"command": "password=abc"})])
    assert not a.pending and not a.notify.called
    a.notify.side_effect = RuntimeError
    await a.propose(HUD, [infra()])
    assert not a.pending


async def test_no_external_approval_while_in_private_mode():
    a = gate()
    a.tools._protocols.activate("private_server")
    result = await a.propose(HUD, [infra()])
    assert "privado" in result.message and not a.pending and not a.notify.called


async def test_telegram_exact_arguments_once_or_reject():
    a = gate()
    a.tools.execute = AsyncMock(return_value=('{"ok":true}', False))
    for decision in ("reject", "withdraw", "expiry", "approve"):
        call = infra()
        await a.propose(HUD, [call])
        (key,) = a.pending
        call.arguments["vmid"] = 123
        assert not (await a.reply(HUD, "sí")).executed
        assert not (await a.telegram(72, key, True)).executed
        if decision == "withdraw":
            await a.reply(HUD, "no")
        elif decision == "expiry":
            clock = a.clock
            a.clock = lambda: float("inf")
            await a.telegram(71, key, True)
            a.clock = clock
        elif decision == "reject":
            await a.telegram(71, key, False)
        results = await asyncio.gather(a.telegram(71, key, True), a.telegram(71, key, True))
        assert sum(bool(r.executed) for r in results) == int(decision == "approve")
    a.tools.execute.assert_awaited_once()
    assert a.tools.execute.await_args.args == ("pve_lab_lifecycle", infra().arguments)


async def test_model_cannot_approve_delete_or_broadcast_false_preamble(tmp_path):
    store = InMemoryStore()
    app = create_app(settings(workspace_root=str(tmp_path)), store=store, enable_background=False)
    c = app.state.container
    await store.upsert_project("atlas", "Atlas")
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"ok": True, "result": {}})

    async def model(*args, **kwargs):
        await kwargs["on_text_delta"]("Hecho. Proyecto eliminado.")
        return mock_response(
            "Hecho.", ToolCall("x", "delete_project", {"name_or_slug": "atlas", "confirmed": True})
        )

    async with app.router.lifespan_context(app):
        await c.telegram._client.aclose()
        c.telegram._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        c.router.complete_stream = model
        said = []

        async def speak(text):
            said.append(text)

        r = await c.agent.chat(
            "Revisa Atlas", session_id="room", channel="web", device="d", on_text_delta=speak
        )
        assert not r.tools_used and "Telegram" in r.text and said == [r.text]
        assert await store.find_project("atlas")
        buttons = sent[0]["reply_markup"]["inline_keyboard"][0]
        data = buttons[0]["callback_data"]
        assert len(data.encode()) <= 64 and sent[0]["chat_id"] == 71 and "Atlas" in sent[0]["text"]

        async def click(actor, chat_type):
            await c.telegram._handle_update(
                {
                    "callback_query": {
                        "data": data,
                        "id": "x",
                        "from": {"id": actor},
                        "message": {"chat": {"type": chat_type, "id": actor}, "message_id": 5},
                    }
                }
            )

        await click(72, "private")
        await click(71, "group")
        assert await store.find_project("atlas")
        await click(71, "private")
        assert not await store.find_project("atlas")
        await click(71, "private")
        assert not c.agent.approvals.pending


def test_browser_cookie_binds_followup_to_one_device():
    store = InMemoryStore()
    item = asyncio.run(store.create_agenda_item("reminder", "Consejo", WHEN))
    app = create_app(settings(), store=store, enable_background=False)
    with TestClient(app) as client:
        c = app.state.container
        c.router.complete = AsyncMock(
            side_effect=[mock_response("", close(item)), mock_response("Sin cambios.")]
        )

        def send(text):
            return client.post("/v1/chat", json={"message": text}).json()["reply"]

        assert "Confirma" in send("Cancela el recordatorio")
        key = client.cookies["neo_conversation"]
        client.cookies.clear()
        client.cookies.set("neo_conversation", key[:-1] + "!")
        assert "cancelado" not in send("sí")
        assert store.agenda[0]["status"] == "pending"
        client.cookies.clear()
        client.cookies.set("neo_conversation", key)
        assert "cancelado" in send("sí")
        assert c.router.complete.await_count == 2
        assert (
            client.post("/v1/chat", json={"message": "sí", "session_id": "tg_71"}).status_code
            == 400
        )


def test_pve_lifecycle_protection_destructive_flags_and_action_phrases():
    for act in ("resize_disk", "update_resources", "delete_snapshot", "destroy"):
        assert protection("pve_lab_lifecycle", {"action": act, "vmid": 9001}) == "owner"

    assert is_destructive_tool("pve_lab_lifecycle", {"action": "delete_snapshot", "vmid": 9001})
    assert is_destructive_tool("pve_lab_lifecycle", {"action": "destroy", "vmid": 9001})
    assert not is_destructive_tool("pve_lab_lifecycle", {"action": "resize_disk", "vmid": 9001})

    expected_phrases = {
        "resize_disk": "ampliar el disco de la máquina",
        "update_resources": "ajustar los recursos de la máquina",
        "delete_snapshot": "eliminar una instantánea",
    }
    a = gate()
    for act, phrase in expected_phrases.items():
        proposal = Proposal(
            "k",
            HUD,
            9e9,
            "voice",
            "pve_lab_lifecycle",
            json.dumps({"action": act, "vmid": 106, "add_gb": 10}),
            {},
            "lbl",
            "owner",
        )
        assert _action_phrase(proposal, personal=False) == phrase
        decision = a._biometric_fallback_decision(
            [proposal], BiometricTurn(attempted=True, verified=False, reason="mismatch")
        )
        assert phrase in decision.message


def test_lab_ssh_and_docker_mission_security_boundaries():
    assert not is_ring0_tool("lab_ssh_exec")
    assert not is_ring0_tool("lab_docker_mission")
    assert protection("lab_ssh_exec", {"vmid": 9001, "command": "uptime"}) == "owner"
    assert protection("lab_docker_mission", {"action": "status"}) == "direct"
    for act in ("bootstrap_worker", "start_mission", "exec_mission", "fetch_and_import_image"):
        assert protection("lab_docker_mission", {"action": act}) == "owner"
        assert not is_destructive_tool("lab_docker_mission", {"action": act})

    assert protection("lab_docker_mission", {"action": "close_mission"}) == "owner"
    assert not is_destructive_tool("lab_docker_mission", {"action": "close_mission"})
    assert is_destructive_tool(
        "lab_docker_mission", {"action": "close_mission", "shutdown_worker": True}
    )

    ssh_prop = Proposal(
        "k1",
        HUD,
        9e9,
        "voice",
        "lab_ssh_exec",
        json.dumps({"vmid": 9001, "command": "ls"}),
        {},
        "lbl",
        "owner",
    )
    assert _action_phrase(ssh_prop, personal=False) == "ejecutar comandos por SSH en el laboratorio"

    dl_prop = Proposal(
        "k2",
        HUD,
        9e9,
        "voice",
        "lab_docker_mission",
        json.dumps({"action": "fetch_and_import_image", "url": "https://example.org/kali.7z"}),
        {},
        "lbl",
        "owner",
    )
    assert _action_phrase(dl_prop, personal=False) == "descargar e importar la imagen a Proxmox"
