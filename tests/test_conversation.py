"""Replay natural conversations, different hours and delivery routes without a real speaker."""

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from neo_core.agent.loop import NeoAgent
from neo_core.config import Settings
from neo_core.core.conversation import Conversation, Intent
from neo_core.core.local_schedule import ScheduleContext, date_context, next_alarm
from neo_core.core.protocols import ProtocolManager
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import LLMResponse, LLMRouter, TokenUsage, ToolCall
from neo_core.main import create_app
from neo_core.tools.registry import ToolRegistry, TurnReadings

TZ = ZoneInfo("Europe/Madrid")
LATE = datetime(2026, 12, 12, 23, 50, tzinfo=TZ)
MORNING = datetime(2026, 12, 13, 8, 30, tzinfo=TZ)


def config(**kwargs):
    return Settings(_env_file=None, timezone="Europe/Madrid", ha_token="", llm_api_key="", **kwargs)


def response(text="", calls=()):
    return LLMResponse(
        text=text, tool_calls=list(calls), model="mock", provider="mock", usage=TokenUsage()
    )


def make_agent(store, now, answer, captures):
    cfg = config()
    protocols = ProtocolManager()
    router = LLMRouter(cfg)
    agent = NeoAgent(cfg, store, router, protocols, ToolRegistry(cfg, store, protocols))
    agent._now = lambda: now

    async def complete(messages, **kwargs):
        captures.append(messages)
        if send := kwargs.get("on_text_delta"):
            await send(answer)
        return response(answer)

    router.complete = router.complete_stream = complete
    return agent


def test_long_session_requires_real_work_and_resets_after_idle():
    cfg = config()
    previous = {}
    for minute, question in [
        (0, "Diseñemos la red del laboratorio"),
        (30, "Revisa el código Python"),
        (65, "Preparemos un playbook de Ansible"),
        (95, "Sigamos con el proyecto"),
    ]:
        turn = Conversation.plan(
            cfg,
            MORNING + timedelta(minutes=minute),
            Intent.read(question),
            previous,
            [],
            "standard",
        )
        answer = turn.finish("Listo.", [], allow_cue=True)
        assert ("pausa" in answer) == (minute == 95)
        previous = turn.activity
    assert "Python" not in json.dumps(previous)
    same = Conversation.plan(
        cfg,
        MORNING + timedelta(minutes=102),
        Intent.read("Otro proyecto"),
        previous,
        [],
        "standard",
    )
    assert not same.cue
    idle = Conversation.plan(
        cfg, MORNING + timedelta(hours=7), Intent.read("Otra prueba"), previous, [], "standard"
    )
    assert not idle.cue and idle.activity["work"] == 0


async def test_midnight_reanchors_alarms_and_agenda_without_mutating_the_history():
    store = InMemoryStore()
    await store.create_wake_schedule(MORNING.time(), one_shot_date=MORNING.date())
    meeting = MORNING + timedelta(hours=2)
    for kind in ("event", "reminder"):
        await store.create_agenda_item(kind, "Consejo privado", meeting)
    captures = []
    answer = "La alarma de mañana a las 08:30 está programada."
    agent = make_agent(store, LATE, answer, captures)
    store._now = lambda: agent._now()
    received = []

    async def collect(text):
        received.append(text)

    try:
        before = await agent.chat("¿A qué hora está la alarma?", session_id="hud")
        assert before.text == answer
        assert "mañana (domingo 2026-12-13) 08:30" in captures[-1][-1].text
        agent._now = lambda: LATE + timedelta(minutes=11)
        after = await agent.chat(
            "¿En qué hemos estado trabajando últimamente?", session_id="hud", on_text_delta=collect
        )
        current = captures[-1][-1].text
        assert captures[-1][-2].text == f"[Turn @ 2026-12-12 23:50]\n{answer}"
        assert "hoy (domingo 2026-12-13) 08:30" in current
        assert "mañana (lunes 2026-12-14)" in current
        assert "event hoy (domingo 2026-12-13) 10:30" in current
        assert "reminder hoy (domingo 2026-12-13) 10:30" in current
        assert "Consejo privado" not in current
        assert after.text == "La alarma de hoy a las 08:30 está programada."
        assert received == [after.text]
        assert store.chat_history[1]["content"] == answer
        assert store.chat_history[-1]["content"] == after.text
        assert len(await store.list_wake_schedules()) == 1
        assert len(await store.list_agenda_items()) == 2
    finally:
        await agent._router.close()


def test_local_calendar_year_rollover_and_weekly_wakes():
    assert "mañana (viernes 2027-01-01)" in date_context(LATE.replace(day=31))
    after_midnight = LATE + timedelta(minutes=12)
    weekly = {"enabled": True, "days_of_week": [7], "wake_time": "08:30:00"}
    assert next_alarm(weekly, LATE) == MORNING
    assert next_alarm(weekly, after_midnight) == MORNING
    assert next_alarm(weekly, MORNING + timedelta(minutes=1)) == MORNING + timedelta(days=7)
    assert next_alarm(dict(weekly, enabled=False), LATE) is None
    assert next_alarm(dict(weekly, actions={"paused": True}), LATE) is None
    once = dict(weekly, one_shot_date="2026-12-13", days_of_week=[1, 2, 3])
    assert next_alarm(once, LATE) == MORNING
    assert next_alarm(once, MORNING + timedelta(minutes=1)) is None
    once["last_triggered_at"] = "2026-12-12T23:01:00+00:00"
    assert next_alarm(once, after_midnight) is None
    skipped = datetime(2026, 3, 29, 1, 25, tzinfo=TZ)
    assert next_alarm(dict(weekly, one_shot_date="2026-03-29", wake_time="02:30"), skipped) is None


def test_ambiguous_or_unavailable_alarms_leave_relative_language_untouched():
    now = LATE + timedelta(minutes=12)
    today = ScheduleContext(now, (MORNING,), (), True)
    text = "La alarma de mañana a las 08:30 está programada."
    assert (
        ScheduleContext(now, (MORNING, MORNING + timedelta(days=1)), (), True).verify(text) == text
    )
    assert ScheduleContext.read(now, None, []).verify(text) == text
    for phrase in [
        "¿Cambio la alarma de mañana?",
        "Ayer pidió la alarma de mañana.",
        "La alarma de mañana a las 09:00 está pendiente.",
        "La alarma de las ocho de la mañana está activa.",
        "No hay alarma para mañana.",
        "Le sugiero programar la alarma para mañana.",
        "Si deja la alarma de mañana, le aviso.",
    ]:
        assert today.verify(phrase) == phrase


def test_daily_wake_and_distinct_agenda_roles():
    now = LATE + timedelta(minutes=15)
    wake = {"enabled": True, "days_of_week": [6, 7, 1], "wake_time": "08:30:00"}
    pair = [{"kind": kind, "due_at": "2026-12-13T09:30:00+00:00"} for kind in ("event", "reminder")]
    schedule = ScheduleContext.read(now, [wake], pair)
    assert schedule.alarms == (MORNING, MORNING + timedelta(days=1))
    assert schedule.verify("La alarma de mañana está activa.") == "La alarma de mañana está activa."
    assert schedule.verify("La alarma de hoy está activa.") == "La alarma de hoy está activa."
    assert schedule.verify("No es una entrada duplicada.") == "No es una entrada duplicada."
    stale = (
        "Hemos estado con la agenda de mañana. No hay ningún proyecto abierto. "
        "Sigue pendiente una entrada duplicada. Propongo cerrar el evento."
    )
    result = schedule.verify(stale)
    assert "agenda de hoy" in result and "No hay ningún proyecto abierto." in result
    assert result.count("10:30") == 1 and "cerrar" not in result and "duplicada" not in result
    assert (
        schedule.verify("Aquí estoy. Sigue pendiente esa entrada duplicada.", night_review=True)
        == "Aquí estoy."
    )
    single = ScheduleContext(now, (MORNING,), (), True)
    assert single.verify("La alarma de las 08:30 seguirá sonando.") == (
        "La alarma de las 08:30 está programada."
    )


async def test_failed_alarm_read_and_night_review_are_explicit(monkeypatch):
    store = InMemoryStore()
    monkeypatch.setattr(store, "list_wake_schedules", AsyncMock(side_effect=RuntimeError))
    captures = []
    agent = make_agent(store, LATE, "No tengo avisos registrados.", captures)
    try:
        await agent.chat("Antes de acostarme, ¿puedo dormir tranquilo?")
        context = captures[-1][-1].text
        assert "Alarm status unavailable" in context
        assert "Night check-in" in context
        assert "Optional closing cue" not in context
    finally:
        await agent._router.close()


async def test_project_switch_counts_without_copying_names_or_time_spent_chatting():
    store = InMemoryStore()
    captures = []
    agent = make_agent(store, MORNING, "Entendido.", captures)
    await store.upsert_project("atlas", "Atlas")
    await store.set_project_session("hud", "atlas")
    try:
        for minute, question in [
            (0, "Buenos días"),
            (40, "¿Qué tiempo hace?"),
            (80, "Revisa mi proyecto"),
            (90, "Revisa los objetivos del proyecto"),
        ]:
            agent._now = lambda m=minute: MORNING + timedelta(minutes=m)
            await agent.chat(question, session_id="hud")
        # A real project change via the registry, not a second technical domain.
        agent._now = lambda: MORNING + timedelta(minutes=105)
        original = agent._router.complete
        agent._router.complete = AsyncMock(
            side_effect=[
                response(calls=[ToolCall(id="1", name="open_project", arguments={"name": "Polo"})]),
                response("Proyecto abierto."),
            ]
        )
        await agent.chat("Abre el proyecto Polo", session_id="hud")
        agent._router.complete = original
        state = await store.conversation_activity("web", "hud")
        assert state["switched"] and state["areas"] == ["project"]
        assert "atlas" not in str(state).lower() and "polo" not in str(state).lower()
        agent._now = lambda: MORNING + timedelta(minutes=140)
        early = await agent.chat("¿Seguimos?", session_id="hud")
        assert "pausa" not in early.text
        agent._now = lambda: MORNING + timedelta(minutes=175)
        later = await agent.chat("¿Seguimos?", session_id="hud")
        assert "pausa" in later.text
        assert "Atlas" not in str(captures[-1])
    finally:
        await agent._router.close()


async def test_night_review_does_not_infer_safety_or_playback_from_empty_queue():
    store = InMemoryStore()
    await store.create_wake_schedule(MORNING.time(), one_shot_date=MORNING.date())
    captures = []
    answer = (
        "Sí puede dormir tranquilo, señor. El servidor y los contenedores están bien. "
        "No afecta a la seguridad y la alarma de las 08:30 seguirá sonando."
    )
    agent = make_agent(store, LATE + timedelta(minutes=12), answer, captures)
    agent._ha = SimpleNamespace(
        get_lights_snapshot=AsyncMock(
            return_value=[
                SimpleNamespace(entity_id=f"light.living_{n}", state="unavailable")
                for n in range(3)
            ]
        )
    )
    deltas = []

    async def receive(delta):
        deltas.append(delta)

    try:
        reply = await agent.chat(
            "Neo, antes de acostarme, ¿hay algo en casa que deba preocuparme "
            "o puedo dormir tranquilo?",
            on_text_delta=receive,
        )
        assert "3 luces que no responden" in reply.text
        assert "incidencias pendientes" in reply.text
        assert "seguridad" not in reply.text and "sonando" not in reply.text
        assert deltas == [reply.text] == [store.chat_history[-1]["content"]]
        assert "hoy (domingo 2026-12-13) 08:30" in captures[-1][-1].text
    finally:
        await agent._router.close()


def test_night_review_keeps_the_actual_incident_and_ordinary_greetings():
    check = Conversation.verify_night_review
    report = "Hay una incidencia de red pendiente."
    assert check("Todo está bien.", report, 0) == report
    assert check("Aquí estoy.", report, 0) == "Aquí estoy."


@pytest.mark.parametrize(
    "text,protocol",
    [
        ("Buenos días, Neo.", "standard"),
        ("Buenas noches.", "standard"),
        ("Neo, gracias.", "standard"),
        ("El servidor de producción está caído, es urgente", "standard"),
        ("Necesito un servidor para el proyecto", "incident_room"),
        ("Empecemos otro proyecto", "deep_work"),
        ("Pon una alarma para probar el altavoz", "standard"),
        ("Háblame del proyecto por el altavoz", "standard"),
        ("Vamos a trabajar en el laboratorio", "sleep_mode"),
    ],
)
def test_silence_for_social_operational_and_urgent_turns(text, protocol):
    plan = Conversation.plan(config(), LATE, Intent.read(text), {}, [], protocol)
    assert not plan.cue
    assert plan.finish("De acuerdo.", [], allow_cue=True) == "De acuerdo."


def test_rest_can_be_disabled_and_has_no_place_in_a_confirmation():
    request = Intent.read("Vamos a crear otro proyecto")
    assert not Conversation.plan(
        config(rest_suggestions=False), LATE, request, {}, [], "standard"
    ).cue
    plan = Conversation.plan(config(), LATE, request, {}, [], "standard")
    assert plan.cue == "night"
    assert plan.finish("¿Confirma la operación?", [], allow_cue=True) == "¿Confirma la operación?"
    assert plan.activity["night"] is None
    assert plan.finish("Ha fallado.", [], allow_cue=False) == "Ha fallado."


async def test_midnight_and_restart_keep_one_bedtime_suggestion_without_disclosing_titles():
    store = InMemoryStore()
    await store.create_agenda_item("reminder", "Aviso asociado", MORNING)
    await store.create_agenda_item("event", "Asunto reservado", MORNING + timedelta(hours=2))
    captures = []
    first = make_agent(store, LATE, "He revisado el proyecto.", captures)
    deltas = []

    async def received(text):
        deltas.append(text)

    try:
        answer = await first.chat(
            "Vamos a trabajar en Atlas", session_id="a", on_text_delta=received
        )
        assert "Mañana tiene una cita a las 10:30." in answer.text
        assert "08:30" not in answer.text and "Asunto reservado" not in answer.text
        assert "Asunto reservado" not in captures[-1][-1].text
        assert deltas == [answer.text] and store.chat_history[-1]["content"] == answer.text
        assert "Atlas" not in str(await store.conversation_activity("web", "a"))
    finally:
        await first._router.close()
    second = make_agent(store, LATE + timedelta(minutes=20), "Seguimos.", captures)
    try:
        again = await second.chat("Solo una cosa más", session_id="a")
        assert again.text == "Seguimos."
        other = await second.chat("Vamos a trabajar en otro proyecto", session_id="b")
        assert "Hoy tiene una cita a las 10:30." in other.text
        assert not await store.conversation_activity("telegram", "a")
        second._now = lambda: MORNING
        await second.chat("Buenos días, Neo", session_id="a")
        assert "First morning interaction" in captures[-1][-1].text
        assert "Optional closing cue" not in captures[-1][-1].text
    finally:
        await second._router.close()


async def test_respect_dismissal_across_projects_and_exclude_background_and_private_mode():
    store = InMemoryStore()
    captures = []
    agent = make_agent(store, LATE, "De acuerdo.", captures)
    try:
        await agent.chat("Esta noche no insistas, vamos a trabajar", session_id="a")
        await store.upsert_project("atlas", "Atlas")
        await store.set_project_session("a", "atlas")
        answer = await agent.chat("Otro proyecto", session_id="a")
        assert answer.text == "De acuerdo."
        assert "Esta noche no insistas" not in str(captures[-1])
        await agent.chat("Revisa el proyecto", channel="background", session_id="bg")
        assert await store.conversation_activity("background", "bg") == {}
        agent._protocols.activate("private_server")
        await agent.chat("Revisa el proyecto", session_id="p")
        assert await store.conversation_activity("web", "p") == {}
    finally:
        await agent._router.close()


def test_generative_rest_suggestion_is_kept_once():
    turn = Conversation.plan(config(), LATE, Intent.read("Otra prueba más"), {}, [], "standard")
    text = "El ensayo ha terminado. ¿Y si dejamos para mañana la siguiente prueba y se va a dormir?"
    assert turn.finish(text, [], allow_cue=True) == text
    assert turn.activity["night"] == "2026-12-12"


def test_stay_focused_after_an_incident_and_when_an_appointment_is_imminent():
    cfg = config()
    initial = Conversation.plan(cfg, LATE, Intent.read("Se ha caído la red"), {}, [], "standard")
    initial.finish("Revisemos el enlace.", [], allow_cue=True)
    followup = Intent.read("Revisa el servidor")
    waiting = Conversation.plan(
        cfg, LATE + timedelta(minutes=12), followup, initial.activity, [], "standard"
    )
    assert not waiting.cue
    after = LATE + timedelta(minutes=21)
    meeting = {"kind": "event", "due_at": (after + timedelta(minutes=55)).isoformat()}
    assert not Conversation.plan(cfg, after, followup, waiting.activity, [meeting], "standard").cue
    assert Conversation.plan(cfg, after, followup, waiting.activity, [], "standard").cue == "night"


def test_late_open_ended_request_and_daytime_briefings():
    cfg = config()
    question = Intent.read("Neo, ¿qué hacemos ahora?")
    assert Conversation.plan(cfg, LATE, question, {}, [], "standard").cue == "night"
    assert not Conversation.plan(cfg, MORNING, question, {}, [], "standard").cue
    assert not Intent.read("Ponme al día sobre el proyecto Atlas").briefing
    assert not Intent.read("Pon una alarma con resumen matinal para mañana").briefing
    assert Intent.read("Neo, ponme al día sobre el tiempo y mis compromisos").briefing


async def test_assist_owns_playback_and_activity_failure_does_not_break_chat(monkeypatch):
    store = InMemoryStore()
    captures = []
    agent = make_agent(store, LATE, "Aquí estoy.", captures)
    monkeypatch.setattr(store, "conversation_activity", AsyncMock(side_effect=RuntimeError))
    try:
        answer = await agent.chat("Vamos a trabajar", channel="ha_assist")
        assert answer.text == "Aquí estoy."
        assert "voice channel delivers" in captures[-1][-1].text
        assert "Optional closing cue" not in captures[-1][-1].text
    finally:
        await agent._router.close()


class Synth:
    async def synthesize_mp3(self, text):
        return text.encode()


def chat_case(
    monkeypatch, app, *, now=MORNING, answer="Buenos días, señor. Hay niebla.", calls=(), slow=False
):
    """Drive the real agent, tool registry and SSE handler, with fake model and Cast."""
    c = app.state.container
    steps = []

    async def model(messages, **kwargs):
        steps.append(kwargs["tools"])
        if slow:
            await asyncio.sleep(0.05)
        if len(steps) == 1 and calls:
            return response(calls=calls)
        if send := kwargs.get("on_text_delta"):
            await send(answer)
        return response(answer)

    monkeypatch.setattr(c.agent, "_now", lambda: now)
    monkeypatch.setattr(c.router, "complete_stream", model)
    monkeypatch.setattr(c.router, "complete", model)
    monkeypatch.setattr(c.tools, "_speak", AsyncMock(return_value={"ok": True}))
    monkeypatch.setattr(c, "dispatch_clip_cast", Mock(return_value={"ok": True}))
    monkeypatch.setattr(c, "dispatch_house_speaker", Mock(return_value={"ok": True}))
    monkeypatch.setattr("neo_core.main.ACK_DELAY_SECONDS", 0.01)
    return c, steps


def sse(client, message, mode="both"):
    resp = client.post("/v1/chat/stream", json={"message": message, "speak_mode": mode})
    events = [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith("data: ")]
    assert events[-1]["type"] == "done", events
    return events


@pytest.mark.parametrize("mode", ["speaker", "both", "browser", "none"])
@pytest.mark.parametrize("stream", [False, True])
def test_explicit_speaker_request_has_one_owner(monkeypatch, mode, stream):
    app = create_app(config(), store=InMemoryStore(), synthesizer=Synth(), enable_background=False)
    call = ToolCall(id="s", name="speak_on_speaker", arguments={"text": "Buenos días."})
    with TestClient(app) as client:
        c, steps = chat_case(monkeypatch, app, calls=[call, call])
        message = "Neo, dame el resumen matinal. Háblame por el altavoz."
        if stream:
            events = sse(client, message, mode)
            assert all(e["type"] != "ack" for e in events)
            browser_audio = any(e["type"] == "audio" for e in events)
        else:
            body = client.post("/v1/chat", json={"message": message, "speak_mode": mode}).json()
            browser_audio = bool(body["audio_url"])
        automatic = mode in {"speaker", "both"}
        assert any(t.name == "speak_on_speaker" for t in steps[0]) is not automatic
        assert c.tools._speak.await_count == int(not automatic)
        assert c.dispatch_clip_cast.call_count + c.dispatch_house_speaker.call_count == int(
            automatic
        )
        assert browser_audio == (mode == "both")


def test_evening_replay_keeps_one_utterance_and_does_not_claim_delivery(monkeypatch):
    question = (
        "Neo, ¿qué día es hoy? ¿A qué hora tengo la alarma y qué compromisos tengo "
        "después? ¿Crees que debería irme a dormir?"
    )
    answer = (
        "Hoy es domingo, 13 de diciembre, y son las 19:44.\n\n"
        "No tiene ninguna alarma pendiente. La del domingo a las 08:30 ya sonó esta mañana. "
        "La reunión de esta mañana sigue abierta en la agenda. " + "Un detalle más. " * 24
    )
    synth = Synth()
    synth.synthesize_mp3 = AsyncMock(wraps=synth.synthesize_mp3)
    app = create_app(config(), store=InMemoryStore(), synthesizer=synth, enable_background=False)
    with TestClient(app) as client:
        c, _ = chat_case(monkeypatch, app, now=MORNING.replace(hour=19, minute=44), answer=answer)
        events = sse(client, question)
        reply = events[-1]["reply"]
        assert reply.count("señor") == 1 and "ya sonó" not in reply
        assert "08:30" in reply and "prevista" in reply and "19:44" in reply
        urls = [e["url"] for e in events if e["type"] == "audio"]
        assert len(urls) == 1 and client.get(urls[0]).is_success
        assert synth.synthesize_mp3.await_count == 1 and c.dispatch_clip_cast.call_count == 1


def test_slow_greeting_continues_in_same_cast_and_same_text(monkeypatch):
    app = create_app(config(), store=InMemoryStore(), synthesizer=Synth(), enable_background=False)
    with TestClient(app) as client:
        c, _ = chat_case(monkeypatch, app, slow=True)
        events = sse(client, "Buenos días, Neo. ¿Cómo hemos pasado la noche?")
        assert [e["text"] for e in events if e["type"] == "ack"] == ["Buenos días, señor."]
        clips = [e["url"] for e in events if e["type"] == "audio"]
        assert len(clips) == 1
        spoken = client.get(clips[0]).content.decode()
        assert spoken.count("Buenos días") == 1 and "Hay niebla." in spoken
        assert events[-1]["reply"] == "Buenos días, señor. Hay niebla."
        assert c.store.chat_history[-1]["content"] == events[-1]["reply"]
        c.dispatch_clip_cast.assert_called_once()
        c.dispatch_house_speaker.assert_not_called()


def test_voice_keeps_vocative_with_sentence_and_uses_verified_date(monkeypatch):
    store = InMemoryStore()
    asyncio.run(store.create_wake_schedule(MORNING.time(), one_shot_date=MORNING.date()))
    synth = Synth()
    synth.synthesize_mp3 = AsyncMock(wraps=synth.synthesize_mp3)
    app = create_app(config(), store=store, synthesizer=synth, enable_background=False)
    answer = (
        "Por mi parte, no hay nada urgente en curso, señor. "
        "La alarma de mañana está programada para las 08:30."
    )
    with TestClient(app) as client:
        c, _ = chat_case(monkeypatch, app, now=LATE + timedelta(minutes=11), answer=answer)
        events = sse(client, "Neo, ¿qué hacemos ahora?")
        expected = answer.replace("de mañana", "de hoy")
        assert events[-1]["reply"] == expected
        urls = [e["url"] for e in events if e["type"] == "audio"]
        assert len(urls) == 1
        assert client.get(urls[0]).content.decode() == expected
        synth.synthesize_mp3.assert_awaited_once()
        c.dispatch_clip_cast.assert_called_once()


def test_slow_greeting_respects_personalized_salutation(monkeypatch):
    app = create_app(
        config(user_name="Ana Gómez", user_title="doctora"),
        store=InMemoryStore(),
        synthesizer=Synth(),
        enable_background=False,
    )
    with TestClient(app) as client:
        c, _ = chat_case(monkeypatch, app, slow=True, answer="¡Buenos días, Ana! Todo en orden.")
        events = sse(client, "Buenos días, Neo. ¿Qué me espera hoy?")
        assert events[-1]["reply"] == "Buenos días, doctora. Todo en orden."
        c.dispatch_clip_cast.assert_called_once()


@pytest.mark.parametrize(
    "text,now",
    [
        ("Buenos días, Neo.", MORNING),
        ("Neo, gracias", MORNING),
        ("Hola, Neo", MORNING),
        ("Buenos días, Neo. ¿Qué me espera hoy?", LATE),
        ("¿Sigues ahí?", LATE),
        ("Buenos días, Neo. Es urgente, el servidor se ha caído.", MORNING),
    ],
)
def test_no_filler_for_social_or_incongruous_greeting(monkeypatch, text, now):
    app = create_app(config(), store=InMemoryStore(), synthesizer=Synth(), enable_background=False)
    with TestClient(app) as client:
        c, _ = chat_case(monkeypatch, app, now=now, slow=True, answer="Aquí estoy.")
        events = sse(client, text)
        assert not any(e["type"] == "ack" for e in events)
        assert events[-1]["reply"] == "Aquí estoy."
        c.dispatch_clip_cast.assert_called_once()


@pytest.mark.parametrize(
    "order", [("get_weather", "get_morning_digest"), ("get_morning_digest", "get_weather")]
)
async def test_same_forecast_per_turn_and_dated_night_preview(monkeypatch, order):
    cfg = config()
    store = InMemoryStore()
    tools = ToolRegistry(cfg, store, ProtocolManager())
    weather = AsyncMock(
        return_value={
            "current": {"temperature_c": 4},
            "forecast_days": {
                "time": ["2026-12-12", "2026-12-13"],
                "temperature_2m_max": [13, 9],
                "temperature_2m_min": [1, -1],
                "weather_code": [45, 0],
            },
        }
    )
    monkeypatch.setattr("neo_core.tools.registry.fetch_weather", weather)
    await store.create_agenda_item("event", "Consejo", MORNING + timedelta(hours=2))
    await store.create_agenda_item("reminder", "Consejo", MORNING)
    await store.create_agenda_item("event", "Ya pasó", LATE - timedelta(hours=3))
    turn = TurnReadings(LATE, "Buenos días, Neo. ¿Cómo hemos pasado la noche?")
    results = {}
    for name in order:
        results[name] = await tools._dispatch(name, {}, "hud", None, readings=turn)
    assert weather.await_count == 1
    digest = results["get_morning_digest"]
    assert [r["kind"] for r in digest["pending_agenda"]] == ["reminder", "event"]
    assert all("actions" not in r for r in digest["pending_agenda"])
    assert digest["weather"]["forecast_date"] == "2026-12-13"
    assert digest["weather"]["forecast"]["minimum_c"] == -1
    assert digest["weather"]["forecast"]["condition"] == "despejado"
    other = TurnReadings(LATE, "¿Qué tiempo ha hecho hoy?")
    result = await tools._dispatch("get_morning_digest", {}, "hud", None, readings=other)
    assert result["weather"]["forecast_date"] == "2026-12-12"
    assert weather.await_count == 2
    morning = TurnReadings(LATE.replace(hour=9), "¿Qué me espera mañana por la mañana?")
    assert morning.briefing_weather(weather.return_value)["forecast_date"] == "2026-12-13"
