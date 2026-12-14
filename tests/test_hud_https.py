"""Real loopback TLS and LAN HTTP against a single isolated NEO app and one approval gate."""

import asyncio
import socket
import ssl
from contextlib import closing
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography import x509
from fastapi.testclient import TestClient
from hypercorn.asyncio import serve
from test_mobile import Phone

from neo_core.config import Settings
from neo_core.db.store import InMemoryStore
from neo_core.hud_tls import check_listeners, directory, provision, public_certificate, tls_config
from neo_core.llm.router import LLMResponse, TokenUsage, ToolCall
from neo_core.main import create_app


def config(tmp_path):
    return Settings(
        _env_file=None,
        ha_token="",
        llm_api_key="",
        workspace_root=str(tmp_path / "work"),
        lab_secrets_dir=str(tmp_path / "keys"),
        hud_https_ip="10.20.30.40",
    )


def test_certificate_persistence_and_limits(tmp_path):
    cfg = config(tmp_path)
    provision(cfg)
    ca = public_certificate(cfg)
    key = directory(cfg) / "hud.key"
    private = key.read_bytes()
    assert set(p.name for p in directory(cfg).iterdir()) == {"hud.pem", "hud.key", "neo.cer"}
    provision(cfg)
    assert public_certificate(cfg) == ca and key.read_bytes() == private
    leaf = x509.load_pem_x509_certificate((directory(cfg) / "hud.pem").read_bytes())
    assert leaf.issuer != leaf.subject
    assert not leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert tls_config(cfg).insecure_bind == ["0.0.0.0:8080"]
    cfg.hud_https_ip = "10.20.30.41"
    with pytest.raises(ValueError):
        provision(cfg)
    assert public_certificate(cfg) == ca
    for bad in ["127.0.0.1", "8.8.8.8", "0.0.0.0", "10.0.0.1:8080", "not-a-host"]:
        cfg.hud_https_ip = bad
        with pytest.raises(ValueError):
            provision(cfg)
    cfg.hud_https_ip = "10.20.30.40"
    cfg.lab_secrets_dir = cfg.workspace_root
    with pytest.raises(ValueError):
        provision(cfg)


def test_hud_without_tls_unaffected(tmp_path):
    cfg = config(tmp_path)
    cfg.hud_https_ip = ""
    app = create_app(cfg, store=InMemoryStore(), enable_background=False)
    with TestClient(app) as c:
        assert c.get("/hud/neo.cer").status_code == 404
        assert c.get("/v1/approvals/status?session_id=hud_main").json()["secure_hud"] == ""
        assert "owner-mic.js" in c.get("/").text


def free_ports():
    with closing(socket.socket()) as a, closing(socket.socket()) as b:
        for sock in (a, b):
            sock.bind(("127.0.0.1", 0))
        return a.getsockname()[1], b.getsockname()[1]


async def test_real_https_and_http_single_approval_gate(tmp_path):
    cfg = config(tmp_path)
    provision(cfg)
    app = create_app(cfg, store=InMemoryStore(), enable_background=False)
    call = ToolCall("test", "sandbox_run", {"command": "echo 4"})
    app.state.container.router.complete = AsyncMock(
        return_value=LLMResponse(
            text="", tool_calls=[call], model="mock", provider="mock", usage=TokenUsage()
        )
    )
    opts = tls_config(cfg)
    plain, secure = free_ports()
    opts.bind = [f"127.0.0.1:{secure}"]
    opts.insecure_bind = [f"127.0.0.1:{plain}"]
    done = asyncio.Event()
    server = asyncio.create_task(serve(app, opts, shutdown_trigger=done.wait))
    phone_http = httpx.Client(base_url=f"http://127.0.0.1:{plain}", trust_env=False)
    try:
        for _ in range(100):
            if server.done():
                await server
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", plain)
                writer.close()
                await writer.wait_closed()
                break
            except OSError:
                await asyncio.sleep(0.02)
        await asyncio.wait_for(asyncio.to_thread(check_listeners, cfg, plain, secure), 5)
        gate = app.state.container.agent.approvals
        gate.tools.execute = AsyncMock(
            return_value=('{"ok":true,"stdout":"4","exit_code":0}', False)
        )
        phone = Phone(phone_http, gate)
        await asyncio.to_thread(phone.pair)
        url = "/v1/approvals/status?session_id=hud_main"
        audio = "/v1/approvals/voice?session_id=hud_main&pairing=true"
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{plain}", trust_env=False) as lan:
            assert (await lan.get("/health")).status_code == 200
            assert (await lan.get(url)).json()["secure_hud"] == "https://10.20.30.40:8443"
            assert (await lan.post(audio, content=b"")).status_code == 403
            ca = (await lan.get("/hud/neo.cer")).content
            assert ca == public_certificate(cfg)
            root = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            root.load_verify_locations(cadata=ca)
            secure_url = f"https://127.0.0.1:{secure}"
            async with httpx.AsyncClient(
                base_url=secure_url, verify=root, trust_env=False
            ) as browser:
                ext = {"sni_hostname": cfg.hud_https_ip}
                with pytest.raises(httpx.ConnectError):
                    await browser.get("/")
                home = await browser.get("/", extensions=ext)
                assert home.status_code == 200 and "owner-mic.js" in home.text
                assert (await browser.get("/owner-mic.js", extensions=ext)).status_code == 200
                assert (await browser.post(audio, content=b"", extensions=ext)).status_code == 415
                result = await browser.post(
                    "/v1/chat", json={"message": "Ejecuta la prueba"}, extensions=ext
                )
                assert "autoriza" in result.json()["reply"]
                cookie = browser.cookies["__Host-neo_conversation"]
                assert "Secure" in result.headers["set-cookie"]
                assert (await browser.get(url, extensions=ext)).json()["challenge_required"]
                lan.cookies.set("neo_conversation", cookie)
                assert not (await lan.get(url)).json()["waiting"]
                (p,) = (await asyncio.to_thread(phone.send, phone.packet("poll")))["pending"]
                await asyncio.to_thread(phone.send, phone.approve(p))
                receipt = (await browser.get(url, extensions=ext)).json()
                assert not receipt["waiting"] and receipt["method"] == "Android · biometría"
                gate.tools.execute.assert_awaited_once()
    finally:
        phone_http.close()
        done.set()
        await asyncio.wait_for(server, 5)
