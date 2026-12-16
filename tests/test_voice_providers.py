from unittest.mock import AsyncMock
from xml.etree import ElementTree

import httpx
import pytest

from neo_core.config import Settings
from neo_core.db.store import InMemoryStore
from neo_core.main import AppContainer
from neo_core.voice.dialogue import VoiceTurn
from neo_core.voice.tts import AzureSpeechEngine, EdgeTTSEngine, build_synthesizer


def azure(**kw):
    return Settings(
        _env_file=None,
        **{
            "tts_provider": "azure",
            "azure_speech_key": "dummy-secret",
            "azure_speech_region": "westeurope",
            **kw,
        },
    )


async def test_official_tts_ssml_and_stream():
    calls = []

    def handler(req):
        calls.append(req)
        assert str(req.url) == "https://westeurope.tts.speech.microsoft.com/cognitiveservices/v1"
        assert req.headers["Ocp-Apim-Subscription-Key"] == "dummy-secret"
        assert req.headers["X-Microsoft-OutputFormat"] == "audio-24khz-48kbitrate-mono-mp3"
        root = ElementTree.fromstring(req.content)
        assert root[0].get("name") == "es-ES-AlvaroNeural"
        assert root[0][0].get("rate") == "+5%"
        assert root[0][0].get("pitch") == "-1Hz"
        assert len(root[0][0]) == 0 and "&" in root[0][0].text
        return httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, content=b"MP3")

    engine = AzureSpeechEngine(
        azure(tts_rate="+5%", tts_pitch="-1Hz"), transport=httpx.MockTransport(handler)
    )
    try:
        assert await engine.synthesize_mp3("Dos & <break/> tres.") == b"MP3"
        with pytest.raises(ValueError):
            await anext(engine.stream_mp3_with_options("Hola", voice='"><voice>'))
        assert len(calls) == 1
    finally:
        await engine.close()


def test_preserve_default_provider_and_deny_invalid_azure_config():
    assert isinstance(build_synthesizer(Settings(_env_file=None)), EdgeTTSEngine)
    assert "dummy-secret" not in repr(azure())
    for bad in [azure(azure_speech_region="example.org/"), azure(azure_speech_key="")]:
        with pytest.raises(ValueError):
            build_synthesizer(bad)
    assert VoiceTurn.spoken("Buenos días.\n### Detalles técnicos\nID 42") == "Buenos días."
    assert (
        VoiceTurn.spoken("Estado correcto.\r\n## Detalles técnicos  \r\nLogs") == "Estado correcto."
    )

    from datetime import datetime

    from neo_core.core.conversation import Intent

    for mode in ("browser", "both"):
        vt = VoiceTurn(
            mode=mode,
            intent=Intent.read("dame la receta del lomo saltado"),
            now=datetime.now().astimezone(),
            title="señor",
        )
        guide = vt.guidance()
        assert "recipes" in guide and "never hide" in guide


async def test_prewarm_does_not_play_and_reuses_clips():
    cfg = Settings(_env_file=None, ha_token="", llm_api_key="")
    assert not cfg.tts_prewarm

    class Synth:
        synthesize_mp3 = AsyncMock(return_value=b"MP3")

    c = AppContainer(cfg, store=InMemoryStore(), synthesizer=Synth())
    try:
        await c._prewarm_voice()
        assert await c.broadcaster.synthesize_cached("Consulto la previsión.") == b"MP3"
        assert Synth.synthesize_mp3.await_count == 4 and not c._bg_tasks
    finally:
        await c.close()
