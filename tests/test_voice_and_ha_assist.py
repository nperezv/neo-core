"""Tests for voice synthesis, audio clip streaming, HA speaker cast, and Assist API."""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from neo_core.config import Settings
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import LLMResponse, TokenUsage
from neo_core.main import create_app
from neo_core.tools.home_assistant import HomeAssistantClient
from neo_core.voice.tts import (
    AudioClipStore,
    VoiceBroadcaster,
    clean_text_for_speech,
    split_ready_sentences,
)


class DummySynthesizer:
    """Deterministic fake MP3 synthesizer that tracks call count for cache tests."""

    def __init__(self) -> None:
        self.calls: int = 0

    async def synthesize_mp3(self, text: str) -> bytes:
        self.calls += 1
        cleaned = clean_text_for_speech(text)
        return f"MP3:{cleaned}".encode()


def test_clean_text_for_speech_strips_code_and_markdown() -> None:
    raw = "Listo, **señor**. Aquí está el playbook:\n```yaml\n- hosts: all\n```\n`ok`"
    cleaned = clean_text_for_speech(raw)
    assert "```" not in cleaned
    assert "**" not in cleaned
    assert "He dejado el código en pantalla." in cleaned


def test_audio_clip_store_evicts_oldest() -> None:
    store = AudioClipStore(max_clips=2)
    c1 = store.put(b"one")
    c2 = store.put(b"two")
    c3 = store.put(b"three")
    assert store.get(c1) is None
    assert store.get(c2) == b"two"
    assert store.get(c3) == b"three"


@pytest.mark.asyncio
async def test_voice_broadcaster_casts_to_home_assistant_speaker() -> None:
    played: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/services/media_player/play_media":
            played.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    client = httpx.AsyncClient(base_url="http://ha.local", transport=httpx.MockTransport(handler))
    cfg = Settings(
        ha_url="http://ha.local",
        ha_token="test-token",
        public_base_url="http://10.100.30.106:8080",
        ha_media_player="media_player.xiaomi_l05g",
    )
    ha = HomeAssistantClient(cfg, client=client, verify_delay_s=0.0)
    clips = AudioClipStore()
    broadcaster = VoiceBroadcaster(cfg, DummySynthesizer(), clips, ha)

    async with ha:
        res = await broadcaster.speak_on_house_speaker("Buenos días, señor.")

    assert res["ok"] is True
    assert res["entity_id"] == "media_player.xiaomi_l05g"
    assert str(res["audio_url"]).startswith("http://10.100.30.106:8080/v1/voice/clips/")
    assert len(played) == 1
    assert played[0]["entity_id"] == "media_player.xiaomi_l05g"


def test_voice_chat_and_openai_assist_endpoints(monkeypatch) -> None:
    cfg = Settings(
        llm_api_key="sk-ant-test",
        ha_token="",
        assist_api_token="ha-secret-token",
    )
    app = create_app(cfg, synthesizer=DummySynthesizer(), enable_background=False)

    async def fake_complete(messages, **kwargs):
        return LLMResponse(
            text="Luces listas, señor.",
            tool_calls=[],
            model="claude-haiku-5-5",
            provider="anthropic",
            usage=TokenUsage(input_tokens=40, output_tokens=10),
        )

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.container.router, "complete", fake_complete)

        # Web HUD voice chat generates playable MP3 clip
        chat = client.post(
            "/v1/chat",
            json={"message": "estado", "speak_mode": "browser"},
        )
        assert chat.status_code == 200
        audio_url = chat.json()["audio_url"]
        assert audio_url.startswith("/v1/voice/clips/")

        clip_resp = client.get(audio_url)
        assert clip_resp.status_code == 200
        assert clip_resp.headers["content-type"].startswith("audio/mpeg")
        assert b"Luces listas" in clip_resp.content

        # Assist OpenAI-compatible endpoints reject missing auth when token is configured
        unauth = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hola"}]},
        )
        assert unauth.status_code == 401

        auth_hdr = {"Authorization": "Bearer ha-secret-token"}
        assist = client.post(
            "/v1/chat/completions",
            headers=auth_hdr,
            json={"messages": [{"role": "user", "content": "hola"}]},
        )
        assert assist.status_code == 200
        assert assist.json()["choices"][0]["message"]["content"] == "Luces listas, señor."

        stream_resp = client.post(
            "/v1/chat/completions",
            headers=auth_hdr,
            json={"messages": [{"role": "user", "content": "hola"}], "stream": True},
        )
        assert stream_resp.status_code == 200
        assert "chat.completion.chunk" in stream_resp.text
        assert "[DONE]" in stream_resp.text

        tts_resp = client.post(
            "/v1/audio/speech",
            headers=auth_hdr,
            json={"input": "Prueba de voz."},
        )
        assert tts_resp.status_code == 200
        assert b"Prueba de voz." in tts_resp.content


@pytest.mark.asyncio
async def test_voice_broadcaster_caches_repeated_phrases_and_overlaps_cast() -> None:
    synth_started = asyncio.Event()
    ha_started = asyncio.Event()
    release_synth = asyncio.Event()
    synth_calls = 0

    class ConcurrentSynth:
        async def synthesize_mp3(self, text: str) -> bytes:
            nonlocal synth_calls
            synth_calls += 1
            synth_started.set()
            await release_synth.wait()
            return f"MP3:{text}".encode()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/services/media_player/play_media":
            await synth_started.wait()
            ha_started.set()
            # Prove HA play_media receives the clip URL while synthesis is still in flight
            release_synth.set()
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    client = httpx.AsyncClient(base_url="http://ha.local", transport=httpx.MockTransport(handler))
    cfg = Settings(
        ha_url="http://ha.local",
        ha_token="test-token",
        public_base_url="http://10.100.30.106:8080",
        ha_media_player="media_player.xiaomi_l05g",
    )
    ha = HomeAssistantClient(cfg, client=client, verify_delay_s=0.0)
    clips = AudioClipStore(max_clips=4)
    broadcaster = VoiceBroadcaster(cfg, ConcurrentSynth(), clips, ha)

    async with ha:
        first = await broadcaster.speak_on_house_speaker("Hola, señor.")
        assert first["ok"] is True
        assert first["cached"] is False
        assert ha_started.is_set()
        assert synth_calls == 1

        # Repeating the exact phrase hits RAM cache (zero extra synthesis calls)
        second = await broadcaster.speak_on_house_speaker("Hola, señor.")
        assert second["ok"] is True
        assert second["cached"] is True
        assert second["audio_url"] == first["audio_url"]
        assert synth_calls == 1


def test_chat_both_mode_deduplicates_synthesis_and_supports_byte_range(monkeypatch) -> None:
    synth = DummySynthesizer()
    played: list[dict] = []

    def ha_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/services/media_player/play_media":
            played.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    cfg = Settings(
        llm_api_key="sk-ant-test",
        ha_url="http://ha.local",
        ha_token="test-token",
        ha_media_player="media_player.mi_smart_speaker_lite1372",
        public_base_url="http://10.100.30.106:8080",
    )
    app = create_app(cfg, synthesizer=synth, enable_background=False)
    app.state.container.ha = HomeAssistantClient(
        cfg,
        client=httpx.AsyncClient(
            base_url="http://ha.local",
            transport=httpx.MockTransport(ha_handler),
        ),
        verify_delay_s=0.0,
    )
    app.state.container._rebuild_runtime_services()

    async def fake_complete(messages, **kwargs):
        return LLMResponse(
            text="Todo verificado.",
            tool_calls=[],
            model="claude-haiku-5-5",
            provider="anthropic",
            usage=TokenUsage(input_tokens=30, output_tokens=8),
        )

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.container.router, "complete", fake_complete)
        chat = client.post(
            "/v1/chat",
            json={"message": "estado", "speak_mode": "both"},
        )
        assert chat.status_code == 200
        body = chat.json()
        assert body["speaker_cast"]["queued"] is True
        assert body["speaker_cast"]["audio_url"].endswith(body["audio_url"])

        # Range request (used by Chromecast / HTML5 audio) waits cleanly if needed and serves 206
        partial = client.get(body["audio_url"], headers={"Range": "bytes=0-3"})
        assert partial.status_code == 206
        assert partial.content == b"MP3:"
        assert partial.headers["accept-ranges"] == "bytes"
        assert partial.headers["content-range"].startswith("bytes 0-3/")
        assert synth.calls == 1


def test_tts_rate_and_pitch_normalization() -> None:
    cfg = Settings(tts_rate="8%", tts_pitch="-6hz")
    assert cfg.tts_rate == "+8%"
    assert cfg.tts_pitch == "-6Hz"

    cfg_bare = Settings(tts_rate="-5", tts_pitch="-10")
    assert cfg_bare.tts_rate == "-5%"
    assert cfg_bare.tts_pitch == "-10Hz"

    with pytest.raises(ValueError):
        Settings(tts_pitch="invalid")


def test_voice_speak_supports_per_request_pitch_and_voice_overrides() -> None:
    seen_calls: list[tuple[str, str, str]] = []

    class OptionsSynth:
        async def synthesize_mp3(self, text: str) -> bytes:
            return await self.synthesize_mp3_with_options(
                text, voice="es-MX-JorgeNeural", rate="+0%", pitch="+0Hz"
            )

        async def synthesize_mp3_with_options(
            self, text: str, *, voice: str = "", rate: str = "", pitch: str = ""
        ) -> bytes:
            seen_calls.append((voice, rate, pitch))
            return f"MP3:{voice}:{rate}:{pitch}:{text}".encode()

    def ha_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/services/media_player/play_media":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    cfg = Settings(
        llm_api_key="sk-ant-test",
        ha_url="http://ha.local",
        ha_token="test-token",
        ha_media_player="media_player.mi_smart_speaker_lite1372",
        tts_voice="es-MX-JorgeNeural",
        public_base_url="http://10.100.30.106:8080",
    )
    app = create_app(cfg, synthesizer=OptionsSynth(), enable_background=False)
    app.state.container.ha = HomeAssistantClient(
        cfg,
        client=httpx.AsyncClient(
            base_url="http://ha.local",
            transport=httpx.MockTransport(ha_handler),
        ),
        verify_delay_s=0.0,
    )
    app.state.container._rebuild_runtime_services()

    with TestClient(app) as client:
        r1 = client.post(
            "/v1/voice/speak",
            json={"text": "Sistemas listos.", "pitch": "-6hz", "rate": "5%"},
        )
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["pitch"] == "-6Hz"
        assert b1["rate"] == "+5%"

        r2 = client.post(
            "/v1/voice/speak",
            json={
                "text": "Sistemas listos.",
                "voice": "es-US-AlonsoNeural",
                "pitch": "-10Hz",
            },
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["voice"] == "es-US-AlonsoNeural"
        assert b2["pitch"] == "-10Hz"
        assert b2["audio_url"] != b1["audio_url"]
        assert seen_calls == [
            ("es-MX-JorgeNeural", "+5%", "-6Hz"),
            ("es-US-AlonsoNeural", "+0%", "-10Hz"),
        ]

        bad = client.post(
            "/v1/voice/speak",
            json={"text": "Fallo esperado.", "pitch": "grave"},
        )
        assert bad.status_code == 422


def test_split_ready_sentences_protects_ips_and_abbreviations() -> None:
    buf = "El servidor 10.100.30.106 está a 21.5 grados Sr. Pérez. Todo en orden por aquí. Falta"
    ready, rest = split_ready_sentences(buf, min_chars=18)
    assert ready == [
        "El servidor 10.100.30.106 está a 21.5 grados Sr. Pérez.",
        "Todo en orden por aquí.",
    ]
    assert rest == "Falta"

    clause_buf = "Ahora mismo el tiempo en Madrid está bastante despejado, y las luces listas. "
    clause_ready, clause_rest = split_ready_sentences(clause_buf, allow_clause_break=True)
    assert clause_ready == ["Ahora mismo el tiempo en Madrid está bastante despejado,"]
    assert clause_rest == "y las luces listas. "


@pytest.mark.asyncio
async def test_progressive_clip_streaming_yields_chunks_before_completion() -> None:
    gate = asyncio.Event()

    async def chunk_gen():
        yield b"CHUNK1-"
        await gate.wait()
        yield b"CHUNK2"

    store = AudioClipStore(max_clips=4)
    task, cached = store.start_or_get_stream("streamclip1", chunk_gen)
    assert cached is False and task is not None

    stream_buf = store.get_stream("streamclip1")
    assert stream_buf is not None

    received: list[bytes] = []

    async def reader() -> None:
        async for ch in stream_buf.iter_chunks():
            received.append(ch)
            if ch == b"CHUNK1-":
                # Proves chunk 1 arrived BEFORE chunk 2 gate was released
                gate.set()

    await asyncio.gather(reader(), task)
    assert received == [b"CHUNK1-", b"CHUNK2"]
    assert store.get("streamclip1") == b"CHUNK1-CHUNK2"


def test_chat_stream_sse_joins_multi_sentence_audio_and_casts_early(monkeypatch) -> None:
    class StreamingSynth(DummySynthesizer):
        async def stream_mp3_with_options(
            self, text: str, *, voice: str = "", rate: str = "", pitch: str = ""
        ):
            self.calls += 1
            cleaned = clean_text_for_speech(text)
            # Fake ID3v2 header on segments to verify strip_id3v2 removes mid-stream headers
            id3_prefix = b"ID3\x03\x00\x00\x00\x00\x00\x02hi"
            yield id3_prefix + f"MP3:{cleaned}|".encode()

    played: list[dict] = []

    def ha_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/services/media_player/play_media":
            played.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    synth = StreamingSynth()
    cfg = Settings(
        llm_api_key="sk-ant-test",
        ha_url="http://ha.local",
        ha_token="test-token",
        ha_media_player="media_player.mi_smart_speaker_lite1372",
        tts_voice="es-US-AlonsoNeural",
        public_base_url="http://10.100.30.106:8080",
    )
    app = create_app(cfg, synthesizer=synth, enable_background=False)
    app.state.container.ha = HomeAssistantClient(
        cfg,
        client=httpx.AsyncClient(
            base_url="http://ha.local",
            transport=httpx.MockTransport(ha_handler),
        ),
        verify_delay_s=0.0,
    )
    app.state.container._rebuild_runtime_services()

    async def fake_stream(messages, **kwargs):
        cb = kwargs.get("on_text_delta")
        parts = [
            "Buenas noches, señor. He terminado la revisión de los equipos del laboratorio "
            + "y ya tengo el informe de esta noche "
            + "con todos los datos " * 25
            + ". ",
            "Todos los sistemas están listos y los servicios que quería comprobar "
            + "han respondido durante la última prueba "
            + "en el laboratorio " * 25
            + ". ",
            "Luces comprobadas.",
        ]
        for p in parts:
            if cb:
                await cb(p)
        return LLMResponse(
            text="".join(parts),
            tool_calls=[],
            model="claude-haiku-5-5",
            provider="anthropic",
            usage=TokenUsage(input_tokens=45, output_tokens=16),
        )

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.container.router, "complete_stream", fake_stream)
        with client.stream(
            "POST",
            "/v1/chat/stream",
            json={"message": "estado", "speak_mode": "both"},
        ) as resp:
            assert resp.status_code == 200
            events = [
                json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")
            ]

        types = [ev["type"] for ev in events]
        assert "delta" in types
        assert "audio" in types
        assert types[-1] == "done"

        audio_events = [ev for ev in events if ev["type"] == "audio"]
        assert len(audio_events) == 1
        assert types.index("audio") < max(i for i, t in enumerate(types) if t == "delta")
        stream_url = audio_events[0]["url"]
        assert stream_url.startswith("/v1/voice/clips/turn_")

        done_ev = events[-1]
        assert done_ev["speaker_cast"]["queued"] is True
        assert done_ev["speaker_cast"]["audio_url"].endswith(stream_url)
        assert len(played) == 1

        clip = client.get(stream_url)
        assert clip.status_code == 200
        # Segment 0 keeps prefix, segments 1+ have ID3 tags stripped cleanly
        assert clip.content.count(b"ID3") == 1
        assert b"Buenas noches" in clip.content
        assert b"Luces comprobadas." in clip.content
        assert synth.calls == 3

        hud = client.get("/")
        assert hud.status_code == 200
        assert "Altavoz casa" not in hud.text
        assert "Sync voz" not in hud.text
        assert ">Altavoz<" in hud.text
        assert ">Navegador + Altavoz<" in hud.text


def test_chat_stream_sse_emits_early_voice_ack_on_tool_turns(monkeypatch) -> None:
    from neo_core.llm.router import ToolCall

    cfg = Settings(
        llm_api_key="sk-ant-test",
        ha_token="",
        tts_enabled=True,
        awx_url="http://awx.local",
        awx_token="tok",
    )
    synth = DummySynthesizer()
    app = create_app(cfg, synthesizer=synth, enable_background=False)

    step = 0

    async def fake_stream(messages, **kwargs):
        nonlocal step
        step += 1
        if step == 1:
            return LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(
                        id="call_awx_1",
                        name="awx_manage",
                        arguments={"action": "wait_job", "job_id": 6},
                    )
                ],
                model="claude-haiku-5-5",
                provider="anthropic",
                usage=TokenUsage(),
            )
        cb = kwargs.get("on_text_delta")
        final = "Ejecución finalizada, señor."
        if cb:
            await cb(final)
        return LLMResponse(
            text=final,
            tool_calls=[],
            model="claude-haiku-5-5",
            provider="anthropic",
            usage=TokenUsage(),
        )

    async def fake_wait(job_id: int, **kwargs):
        return {"ok": True, "job_id": job_id, "status": "successful"}

    with TestClient(app) as client:
        container = client.app.state.container
        monkeypatch.setattr(container.router, "complete_stream", fake_stream)
        monkeypatch.setattr(container.awx, "wait_for_job", fake_wait)

        with client.stream(
            "POST",
            "/v1/chat/stream",
            json={"message": "Espera el resultado del trabajo en AWX", "speak_mode": "browser"},
        ) as resp:
            assert resp.status_code == 200
            events = [
                json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")
            ]

        audio_events = [ev for ev in events if ev["type"] == "audio"]
        assert len(audio_events) == 1
        spoken = client.get(audio_events[0]["url"]).content.decode()

    types = [ev["type"] for ev in events]
    assert "tool" in types and "ack" in types and types[-1] == "done"
    ack_ev = next(ev for ev in events if ev["type"] == "ack")
    assert "AWX" in ack_ev["text"]
    assert spoken.count("AWX") == 1
    assert spoken.index("AWX") < spoken.index("Ejecución finalizada")
    assert types.index("ack") < types.index("done")
    assert types.index("audio") < events.index(next(e for e in events if e["type"] == "done"))


async def test_cast_serialized_prevents_ack_cutoffs() -> None:
    from neo_core.main import AppContainer

    cfg = Settings(
        llm_api_key="",
        ha_url="http://ha.local",
        ha_token="tok",
        ha_media_player="media_player.mi_smart_speaker_lite1372",
        tts_enabled=True,
    )
    container = AppContainer(cfg, store=InMemoryStore(), synthesizer=DummySynthesizer())
    timestamps: list[tuple[str, float]] = []

    class _FakeHA:
        async def play_audio_url(self, target: str, url: str) -> None:
            timestamps.append((url, asyncio.get_running_loop().time()))

    container.ha = _FakeHA()  # type: ignore[assignment]
    container._rebuild_runtime_services()

    container.dispatch_house_speaker("Conectando con AWX, señor.", reserve_seconds=0.15)
    clip_id, _, _ = container.broadcaster.prepare_clip("Resultado completo.")
    assert clip_id is not None
    container.dispatch_clip_cast(clip_id)

    await asyncio.gather(*list(container._bg_tasks))
    assert len(timestamps) == 2
    assert (timestamps[1][1] - timestamps[0][1]) >= 0.12


def test_voice_ack_is_selective_and_non_repetitive(monkeypatch) -> None:
    from neo_core.llm.router import ToolCall
    from neo_core.main import _should_emit_early_tool_ack, _voice_ack_phrase

    first = _voice_ack_phrase(None, user_text="hola")
    assert "Recibido" not in first
    second = _voice_ack_phrase(None, user_text="hola", exclude=first)
    assert second != first

    assert (
        _should_emit_early_tool_ack("awx_manage", {"action": "launch_job", "confirmed": False})
        is False
    )
    assert (
        _should_emit_early_tool_ack("awx_manage", {"action": "launch_job", "confirmed": True})
        is True
    )
    assert _should_emit_early_tool_ack("open_project", {"name": "Atlas"}) is False

    cfg = Settings(
        llm_api_key="sk-ant-test",
        ha_token="",
        tts_enabled=True,
        awx_url="http://awx.local",
        awx_token="tok",
    )
    app = create_app(cfg, synthesizer=DummySynthesizer(), enable_background=False)
    step = 0

    async def fake_stream(messages, **kwargs):
        nonlocal step
        step += 1
        if step == 1:
            return LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(
                        id="call_open",
                        name="open_project",
                        arguments={"name": "Atlas"},
                    )
                ],
                model="claude-haiku-5-5",
                provider="anthropic",
                usage=TokenUsage(),
            )
        cb = kwargs.get("on_text_delta")
        final = "Proyecto Atlas abierto, señor. ¿Qué objetivo tiene?"
        if cb:
            await cb(final)
        return LLMResponse(
            text=final,
            tool_calls=[],
            model="claude-haiku-5-5",
            provider="anthropic",
            usage=TokenUsage(),
        )

    with TestClient(app) as client:
        monkeypatch.setattr(client.app.state.container.router, "complete_stream", fake_stream)
        with client.stream(
            "POST",
            "/v1/chat/stream",
            json={"message": "Vamos a empezar un nuevo proyecto", "speak_mode": "browser"},
        ) as resp:
            assert resp.status_code == 200
            events = [
                json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")
            ]

    types = [ev["type"] for ev in events]
    assert "ack" not in types
    assert types[-1] == "done"


def test_long_recipe_and_bullets_are_spoken_in_full(monkeypatch) -> None:
    recipe_bullets = "Ingredientes:\n• 500 g de lomo de ternera\n• 1 kg de papas\nPreparación:\n"
    cleaned_bullets = clean_text_for_speech(recipe_bullets)
    assert "•" not in cleaned_bullets
    assert "500 g de lomo de ternera, 1 kg de papas" in cleaned_bullets
    long_tail = " ".join(f"Paso {i}: saltear y mezclar bien." for i in range(1, 95))
    assert len(long_tail) > 2200
    assert clean_text_for_speech(long_tail).endswith("Paso 94: saltear y mezclar bien.")

    full_recipe = (
        "Señor, aquí tiene la receta completa del lomo saltado para cuatro personas.\n\n"
        + recipe_bullets
        + "\n".join(
            f"{i}. Saltee la carne en tandas muy caliente y sirva al momento con arroz."
            for i in range(1, 20)
        )
    )
    assert len(full_recipe) > 1100

    cfg = Settings(llm_api_key="sk-ant-test", ha_token="", tts_enabled=True)
    app = create_app(cfg, synthesizer=DummySynthesizer(), enable_background=False)

    async def fake_stream(messages, **kwargs):
        cb = kwargs.get("on_text_delta")
        if cb:
            for i in range(0, len(full_recipe), 80):
                await cb(full_recipe[i : i + 80])
        return LLMResponse(
            text=full_recipe,
            tool_calls=[],
            model="claude-haiku-5-5",
            provider="anthropic",
            usage=TokenUsage(),
        )

    with TestClient(app) as client:
        monkeypatch.setattr(client.app.state.container.router, "complete_stream", fake_stream)
        prompt = "Pásame la receta completa del lomo saltado con ingredientes y preparación"
        with client.stream(
            "POST",
            "/v1/chat/stream",
            json={"message": prompt, "speak_mode": "browser"},
        ) as resp:
            events = [
                json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")
            ]
        urls = [ev["url"] for ev in events if ev["type"] == "audio"]
        assert len(urls) == 1
        spoken = client.get(urls[0]).content.decode("utf-8")

    assert "500 g de lomo de ternera" in spoken
    assert "19. Saltee la carne en tandas muy caliente" in spoken
