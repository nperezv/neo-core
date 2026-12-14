"""Loopback HUD for a trusted home LAN. No permanent service or microphone access."""

import http.client
import re
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
PORT = 18437
LOCAL = f"127.0.0.1:{PORT}"
ORIGIN = "http://" + LOCAL
GET = re.compile(
    r"/v1/(status|approvals/status|projects|infra/health|protocols|home/lights|wake-schedules|"
    r"agenda|jobs|notifications|voice/clips/[\w-]+\.mp3|voice/alarm\.wav)"
)
POST = re.compile(
    r"/v1/(chat/stream|approvals/voice|projects/select|protocols/[\w-]+/activate|"
    r"home/lights|briefing/trigger)"
)


class Panel(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _headers(self, status, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Permissions-Policy", "microphone=(self), camera=()")

    def serve(self):
        origin = self.headers.get("Origin")
        if (
            self.headers.get("Host") != LOCAL
            or (origin and origin != ORIGIN)
            or self.headers.get("Sec-Fetch-Site", "none") not in {"none", "same-origin"}
            or (self.command == "POST" and origin != ORIGIN)
            or not self.path.startswith("/")
            or self.path.startswith("//")
            or ".." in self.path
            or "Transfer-Encoding" in self.headers
        ):
            return self.send_error(403)
        path = self.path.partition("?")[0]
        if self.command == "GET" and path in {"/", "/owner-mic.js"}:
            name, mime = (
                ("index.html", "text/html")
                if path == "/"
                else ("owner-mic.js", "application/javascript")
            )
            content = (ROOT / name).read_bytes()
            self._headers(200, mime + "; charset=utf-8")
            self.end_headers()
            self.wfile.write(content)
            return
        if not (POST if self.command == "POST" else GET).fullmatch(path):
            return self.send_error(404)
        length = self.headers.get("Content-Length", "0")
        if not re.fullmatch(r"[0-9]{1,8}", length) or int(length) > 25_000_000:
            return self.send_error(413)
        body = self.rfile.read(int(length)) if self.command == "POST" else None
        headers = {k: self.headers[k] for k in ("Content-Type", "Range") if k in self.headers}
        if cookie := re.search(
            r"(?:^|; *)neo_conversation=([a-f0-9]{48}\.[a-f0-9]{64})(?:;|$)",
            self.headers.get("Cookie", ""),
        ):
            headers["Cookie"] = "neo_conversation=" + cookie[1]
        host = self.server.upstream
        cls = http.client.HTTPSConnection if host.scheme == "https" else http.client.HTTPConnection
        conn = cls(host.hostname, host.port, timeout=155)
        sent = False
        try:
            conn.request(self.command, self.path, body, headers)
            res = conn.getresponse()
            if 300 <= res.status < 400:
                return self.send_error(502)
            content_type = res.getheader("Content-Type", "application/octet-stream")
            if content_type.split(";")[0] not in {
                "application/json",
                "application/octet-stream",
                "text/event-stream",
                "audio/mpeg",
                "audio/wav",
            }:
                return self.send_error(502)
            self._headers(res.status, content_type)
            for k in ("Accept-Ranges", "Content-Range", "Content-Length"):
                if value := res.getheader(k):
                    self.send_header(k, value)
            match = re.match(
                r"neo_conversation=([a-f0-9]{48}\.[a-f0-9]{64});", res.getheader("Set-Cookie", "")
            )
            if match:
                self.send_header(
                    "Set-Cookie", f"neo_conversation={match[1]}; Path=/; HttpOnly; SameSite=Strict"
                )
            self.end_headers()
            sent = True
            while chunk := res.read1(65536):
                self.wfile.write(chunk)
        except (OSError, http.client.HTTPException):
            if not sent:
                self.send_error(502)
        finally:
            conn.close()

    do_GET = serve
    do_POST = serve


def server():
    upstream = urlsplit((ROOT / "server.txt").read_text(encoding="utf-8-sig").strip())
    if (
        upstream.scheme not in {"http", "https"}
        or not upstream.hostname
        or upstream.username
        or upstream.query
        or upstream.path not in ("", "/")
        or upstream.fragment
    ):
        raise ValueError("Dirección de servidor no válida")
    listener = ThreadingHTTPServer(("127.0.0.1", PORT), Panel)
    listener.upstream = upstream
    return listener


def main():
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.title("NEO · Panel del PC")
    root.configure(bg="#0b1725")
    try:
        listener = server()
    except Exception:
        messagebox.showerror(
            "NEO", "No pude abrir el panel. Compruebe si ya está abierto y revise server.txt."
        )
        return
    threading.Thread(target=listener.serve_forever, daemon=True).start()
    tk.Label(
        root, text="NEO   /   MARK II", bg="#0b1725", fg="#72decd", font=("Segoe UI", 15, "bold")
    ).pack(padx=44, pady=(26, 6))
    tk.Label(
        root,
        text="Panel disponible solo en este PC.\nMinimice la ventana mientras lo usa.",
        font=("Segoe UI", 10),
        bg="#0b1725",
        fg="white",
    ).pack(padx=34, pady=8)

    def launch():
        webbrowser.open(ORIGIN + "/")

    tk.Button(root, text="Abrir el panel", command=launch).pack(pady=(6, 24))
    root.after(100, launch)
    root.mainloop()
    listener.shutdown()
    listener.server_close()


if __name__ == "__main__":
    main()
