"""Async web search (SearXNG + DuckDuckGo fallback) and SSRF-safe page reader."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

import httpx

from neo_core.config import Settings

MAX_RESPONSE_BYTES = 1024 * 1024
DEFAULT_USER_AGENT = "NEO-Core/0.2 (+https://github.com/nperezv/neo-core)"


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def validate_public_url(url: str, *, resolve_dns: bool = True) -> str:
    """Validate HTTP(S) URL and reject localhost, LAN, or metadata SSRF targets."""
    cleaned = url.strip()
    parts = urlsplit(cleaned)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise ValueError(f"Unsupported or invalid URL: {url!r}")

    host = parts.hostname.strip().lower()
    if host in {"localhost"} or host.endswith(".local") or host.endswith(".internal"):
        raise ValueError(f"Blocked internal hostname in fetch_url: {host!r}")

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_blocked_ip(literal_ip):
            raise ValueError(f"Blocked private/reserved IP address: {host!r}")
        return cleaned

    if resolve_dns:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        try:
            infos = await asyncio.to_thread(
                socket.getaddrinfo, host, port, type=socket.SOCK_STREAM
            )
        except OSError as exc:
            raise ValueError(f"DNS lookup failed for {host!r}: {exc}") from exc
        if not infos:
            raise ValueError(f"No IP addresses resolved for {host!r}")
        for info in infos:
            resolved_str = str(info[4][0]).split("%", 1)[0]
            ip_obj = ipaddress.ip_address(resolved_str)
            if _is_blocked_ip(ip_obj):
                raise ValueError(f"Host {host!r} resolves to blocked private IP {resolved_str!r}")

    return cleaned


class _HtmlToMarkdownParser(HTMLParser):
    """Minimal dependency-free HTML-to-readable-text extractor."""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "iframe", "template"}
    _BLOCK_TAGS = {
        "p", "div", "section", "article", "header", "footer", "aside", "main",
        "blockquote", "pre", "tr", "ul", "ol",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self._out: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "title":
            self._in_title = True
        elif t in {"h1", "h2", "h3", "h4"}:
            level = int(t[1])
            self._out.append("\n\n" + ("#" * level) + " ")
        elif t == "li":
            self._out.append("\n- ")
        elif t == "br":
            self._out.append("\n")
        elif t in self._BLOCK_TAGS:
            self._out.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if t == "title":
            self._in_title = False
        elif t in {"h1", "h2", "h3", "h4"} or t in self._BLOCK_TAGS:
            self._out.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
            return
        normalized = re.sub(r"[ \t\r\n]+", " ", data)
        if normalized.strip():
            self._out.append(normalized)
        elif self._out and not self._out[-1].endswith((" ", "\n")):
            self._out.append(" ")

    def extract(self) -> tuple[str, str]:
        title = re.sub(r"\s+", " ", "".join(self.title_parts)).strip()
        raw = "".join(self._out)
        lines = [line.strip() for line in raw.splitlines()]
        compact = "\n".join(lines)
        compact = re.sub(r"\n{3,}", "\n\n", compact).strip()
        return title, compact


def html_to_readable_text(html_text: str) -> tuple[str, str]:
    """Convert raw HTML into (title, clean Markdown-like text)."""
    parser = _HtmlToMarkdownParser()
    parser.feed(html_text)
    parser.close()
    return parser.extract()


class _DuckDuckGoHtmlParser(HTMLParser):
    """Extract search results from DuckDuckGo's lightweight HTML endpoint."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._current: dict[str, str] | None = None
        self._capture: str = ""
        self._buf: list[str] = []

    @staticmethod
    def _clean_ddg_href(href: str) -> str:
        if href.startswith("//"):
            href = "https:" + href
        parsed = urlsplit(href)
        if "duckduckgo.com" in parsed.netloc and parsed.path.startswith("/l/"):
            target = parse_qs(parsed.query).get("uddg", [""])[0]
            if target:
                return unquote(target)
        return href

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        cls_tokens = set((attr_map.get("class") or "").split())
        if tag == "a" and "result__a" in cls_tokens:
            if self._current and self._current.get("url"):
                self.results.append(self._current)
            self._current = {
                "title": "",
                "url": self._clean_ddg_href(attr_map.get("href") or ""),
                "snippet": "",
            }
            self._capture = "title"
            self._buf = []
        elif self._current is not None and "result__snippet" in cls_tokens:
            self._capture = "snippet"
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        if self._current is not None and self._capture == "title" and tag == "a":
            self._current["title"] = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            self._capture = ""
            self._buf = []
        elif self._current is not None and self._capture == "snippet" and tag in {"a", "div", "td"}:
            self._current["snippet"] = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            self._capture = ""
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._capture:
            self._buf.append(data)

    def finalize(self) -> list[dict[str, str]]:
        if self._current and self._current.get("url"):
            self.results.append(self._current)
            self._current = None
        return [r for r in self.results if r.get("url") and r.get("title")]


def parse_duckduckgo_html(html_text: str, *, limit: int = 5) -> list[dict[str, str]]:
    """Parse title, URL, and snippet rows from DuckDuckGo HTML search output."""
    parser = _DuckDuckGoHtmlParser()
    parser.feed(html_text)
    parser.close()
    return parser.finalize()[:limit]


async def web_search(
    query: str,
    settings: Settings,
    *,
    limit: int = 5,
    client: httpx.AsyncClient | None = None,
    ddg_endpoint: str = "https://html.duckduckgo.com/html/",
) -> dict[str, Any]:
    """Search the web via self-hosted SearXNG when available, with DuckDuckGo fallback."""
    cleaned_query = query.strip()
    if not cleaned_query:
        raise ValueError("Search query cannot be empty.")
    capped_limit = max(1, min(10, int(limit)))

    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=settings.web_timeout_seconds,
        headers={"User-Agent": DEFAULT_USER_AGENT},
    )
    searx_error: str | None = None
    try:
        searx_base = settings.searxng_url.strip().rstrip("/")
        if searx_base:
            try:
                resp = await http.get(
                    f"{searx_base}/search",
                    params={"q": cleaned_query, "format": "json"},
                )
                resp.raise_for_status()
                payload = resp.json()
                raw_results = payload.get("results") or []
                items = [
                    {
                        "title": str(item.get("title") or "").strip(),
                        "url": str(item.get("url") or "").strip(),
                        "snippet": str(item.get("content") or item.get("snippet") or "").strip(),
                        "engine": str(item.get("engine") or "searxng"),
                    }
                    for item in raw_results
                    if item.get("url")
                ][:capped_limit]
                return {
                    "ok": True,
                    "engine": "searxng",
                    "query": cleaned_query,
                    "results": items,
                }
            except Exception as exc:
                searx_error = str(exc)

        ddg_resp = await http.post(ddg_endpoint, data={"q": cleaned_query})
        ddg_resp.raise_for_status()
        ddg_items = parse_duckduckgo_html(ddg_resp.text, limit=capped_limit)
        out: dict[str, Any] = {
            "ok": True,
            "engine": "duckduckgo_html",
            "query": cleaned_query,
            "results": ddg_items,
        }
        if searx_error:
            out["searxng_fallback_reason"] = searx_error
        return out
    finally:
        if owns_client:
            await http.aclose()


async def fetch_url(
    url: str,
    settings: Settings,
    *,
    max_chars: int = 8000,
    offset: int = 0,
    client: httpx.AsyncClient | None = None,
    resolve_dns: bool = True,
) -> dict[str, Any]:
    """Fetch a public HTTP(S) page safely and extract paginated Markdown/text."""
    capped_chars = max(500, min(16000, int(max_chars)))
    start = max(0, int(offset))
    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=settings.web_timeout_seconds,
        headers={"User-Agent": DEFAULT_USER_AGENT},
        follow_redirects=False,
    )

    try:
        current_url = await validate_public_url(url, resolve_dns=resolve_dns)
        resp: httpx.Response | None = None
        for _ in range(4):
            async with http.stream("GET", current_url) as candidate:
                if candidate.is_redirect:
                    location = candidate.headers.get("location")
                    if not location:
                        raise ValueError("Redirect response missing Location header.")
                    next_url = urljoin(current_url, location)
                    current_url = await validate_public_url(next_url, resolve_dns=resolve_dns)
                    continue
                candidate.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                truncated_bytes = False
                async for part in candidate.aiter_bytes():
                    chunks.append(part)
                    total += len(part)
                    if total >= MAX_RESPONSE_BYTES:
                        truncated_bytes = True
                        break
                body_bytes = b"".join(chunks)[:MAX_RESPONSE_BYTES]
                content_type = (candidate.headers.get("content-type") or "").lower()
                encoding = candidate.encoding or "utf-8"
                status_code = candidate.status_code
                resp = candidate
                break
        else:
            raise ValueError("Too many redirects while fetching URL.")

        assert resp is not None
        is_text_like = (
            not content_type
            or content_type.startswith("text/")
            or "json" in content_type
            or "xml" in content_type
            or "javascript" in content_type
        )
        if not is_text_like:
            return {
                "ok": False,
                "url": current_url,
                "status_code": status_code,
                "content_type": content_type,
                "error": f"Unsupported binary content-type: {content_type}",
            }

        decoded = body_bytes.decode(encoding, errors="replace")
        title = ""
        if "json" in content_type:
            try:
                text_out = json.dumps(json.loads(decoded), indent=2, ensure_ascii=False)
            except json.JSONDecodeError:
                text_out = decoded
        elif "html" in content_type or "<html" in decoded[:512].lower():
            title, text_out = html_to_readable_text(decoded)
        else:
            text_out = decoded.strip()

        total_chars = len(text_out)
        end = start + capped_chars
        next_offset = end if end < total_chars else None
        truncated = truncated_bytes or next_offset is not None
        return {
            "ok": True,
            "url": current_url,
            "status_code": status_code,
            "content_type": content_type.split(";", 1)[0].strip(),
            "title": title,
            "offset": start,
            "total_chars": total_chars,
            "next_offset": next_offset,
            "truncated": truncated,
            "content": text_out[start:end],
        }
    finally:
        if owns_client:
            await http.aclose()
