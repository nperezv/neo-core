"""Tests for Mark II web research tools (SearXNG, DuckDuckGo fallback, and SSRF-safe fetch)."""

import json

import httpx
import pytest

from neo_core.config import Settings
from neo_core.core.protocols import ProtocolManager
from neo_core.db.store import InMemoryStore
from neo_core.tools.registry import ToolRegistry
from neo_core.tools.web import fetch_url, html_to_readable_text, validate_public_url, web_search


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1:8080/health",
        "http://10.100.30.102/api/states",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost:5432/",
        "http://homeassistant.local/",
        "file:///etc/passwd",
        "ftp://example.com/file",
    ],
)
async def test_validate_public_url_blocks_ssrf_and_non_http_schemes(blocked_url: str) -> None:
    with pytest.raises(ValueError):
        await validate_public_url(blocked_url, resolve_dns=False)


def test_html_to_readable_text_strips_scripts_and_preserves_headings() -> None:
    raw_html = """
    <html>
      <head><title>Proxmox Guide</title><script>alert(1)</script><style>.x{}</style></head>
      <body>
        <h1>Install Notes</h1>
        <p>Run <code>docker compose up -d</code> inside the CT.</p>
        <ul><li>Step one</li><li>Step two</li></ul>
      </body>
    </html>
    """
    title, text = html_to_readable_text(raw_html)
    assert title == "Proxmox Guide"
    assert "alert(1)" not in text
    assert "# Install Notes" in text
    assert "- Step one" in text


@pytest.mark.asyncio
async def test_web_search_prefers_searxng_and_falls_back_to_duckduckgo() -> None:
    searx_payload = {
        "results": [
            {
                "title": "SearXNG Docs",
                "url": "https://docs.searxng.org/",
                "content": "Privacy-respecting metasearch engine.",
                "engine": "duckduckgo",
            }
        ]
    }
    ddg_html = """
    <html><body>
      <div class="result">
        <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.ansible.com%2F">
          Ansible Docs
        </a>
        <a class="result__snippet">Official Ansible documentation.</a>
      </div>
    </body></html>
    """

    def handler_searx(request: httpx.Request) -> httpx.Response:
        if request.url.host == "searxng" and request.url.params.get("format") == "json":
            return httpx.Response(200, json=searx_payload)
        return httpx.Response(500)

    cfg = Settings(searxng_url="http://searxng:8080")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_searx)) as c:
        res = await web_search("searxng", cfg, limit=3, client=c)
    assert res["ok"] is True
    assert res["engine"] == "searxng"
    assert res["results"][0]["url"] == "https://docs.searxng.org/"

    def handler_fallback(request: httpx.Request) -> httpx.Response:
        if request.url.host == "searxng":
            return httpx.Response(503)
        return httpx.Response(200, text=ddg_html)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_fallback)) as c:
        fb = await web_search("ansible", cfg, limit=3, client=c)
    assert fb["ok"] is True
    assert fb["engine"] == "duckduckgo_html"
    assert "searxng_fallback_reason" in fb
    assert fb["results"][0]["url"] == "https://docs.ansible.com/"
    assert fb["results"][0]["title"] == "Ansible Docs"


@pytest.mark.asyncio
async def test_fetch_url_blocks_redirect_to_lan_and_reads_public_page() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://example.org/redirect-lan":
            return httpx.Response(302, headers={"Location": "http://10.100.30.102/secrets"})
        if str(request.url) == "https://example.org/doc":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                text="<html><title>Doc</title><body><h2>Title</h2><p>Hello world</p></body></html>",
            )
        if str(request.url) == "https://example.org/bin":
            return httpx.Response(200, headers={"Content-Type": "application/pdf"}, content=b"%PDF")
        if str(request.url) == "https://example.org/long":
            body = "A" * 600 + "TAIL-SECTION"
            return httpx.Response(
                200,
                headers={"Content-Type": "text/plain; charset=utf-8"},
                text=body,
            )
        return httpx.Response(404)

    cfg = Settings()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=False
    ) as c:
        with pytest.raises(ValueError):
            await fetch_url("https://example.org/redirect-lan", cfg, client=c, resolve_dns=False)

        page = await fetch_url("https://example.org/doc", cfg, client=c, resolve_dns=False)
        assert page["ok"] is True
        assert page["title"] == "Doc"
        assert "## Title" in page["content"]

        first = await fetch_url(
            "https://example.org/long", cfg, max_chars=500, offset=0, client=c, resolve_dns=False
        )
        assert first["truncated"] is True
        assert first["next_offset"] == 500
        second = await fetch_url(
            "https://example.org/long",
            cfg,
            max_chars=500,
            offset=first["next_offset"],
            client=c,
            resolve_dns=False,
        )
        assert second["truncated"] is False
        assert second["next_offset"] is None
        assert "TAIL-SECTION" in second["content"]

        binary = await fetch_url("https://example.org/bin", cfg, client=c, resolve_dns=False)
        assert binary["ok"] is False
        assert "Unsupported binary" in binary["error"]


@pytest.mark.asyncio
async def test_tool_registry_exposes_and_validates_web_tools() -> None:
    store = InMemoryStore()
    await store.initialize()
    reg = ToolRegistry(Settings(), store, ProtocolManager())
    names = {d.name for d in reg.definitions()}
    assert {"web_search", "fetch_url"}.issubset(names)

    out_str, is_err = await reg.execute(
        "fetch_url",
        {"url": "http://127.0.0.1:8080/health"},
        session_id="test",
        model_used="test",
    )
    assert is_err is True
    assert json.loads(out_str)["ok"] is False
