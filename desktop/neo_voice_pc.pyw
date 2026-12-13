"""Start with pythonw -I -B neo_voice_pc.pyw. Microphone use requires a button press."""

import queue
import secrets
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from voice_owner import Engine, Station, phrase, verify  # noqa: E402

BG = "#0a111c"
PANEL = "#101e2e"
MUTED = "#afc1d5"
WHITE = "#f0f7ff"
CYAN = "#69e1de"
AMBER = "#ffd28b"


class Window:
    def __init__(self, root):
        self.root = root
        self.station = Station()
        self.engine = None
        self.events = queue.Queue()
        self.busy = False
        self.pending = None
        self.next_poll = 0
        self.last_ticket = None
        self.challenge = ""
        self.kind = ""
        self.attempts = {}
        root.title("NEO Voz · Autorización personal")
        root.configure(bg=BG)
        root.geometry("710x680")
        root.minsize(650, 640)
        body = tk.Frame(root, bg=BG, padx=32, pady=24)
        body.pack(fill="both", expand=True)
        self.body = body
        self.label("N E O     /     M A R K   I I", CYAN, 11, "bold")
        self.title = self.label("", WHITE, 23, "bold", pad=6)
        self.hint = self.label("", MUTED, 11, pad=3)
        self.card = tk.Frame(body, bg=PANEL, padx=18, pady=14)
        self.card.pack(fill="x", pady=14)
        self.step = self.label("", CYAN, 10, "bold", parent=self.card)
        self.details = tk.Text(
            self.card,
            height=4,
            width=50,
            bg=PANEL,
            fg=WHITE,
            relief="flat",
            wrap="word",
            font=("Consolas", 11),
            selectbackground="#294562",
            padx=2,
            pady=4,
        )
        self.details.pack(fill="x", pady=4)
        self.sentence = self.label("", WHITE, 15, "bold", parent=self.card, wrap=580)
        self.entry = tk.Entry(
            body,
            bg=PANEL,
            fg=WHITE,
            insertbackground=WHITE,
            relief="flat",
            font=("Consolas", 14),
            show="*",
        )
        self.actions = tk.Frame(body, bg=BG)
        self.actions.pack(fill="x", pady=6)
        self.go = self.button("Continuar", self.start, CYAN, BG)
        self.no = self.button("Rechazar", self.decline, PANEL, WHITE)
        self.status = self.label("", AMBER, 11, pad=10)
        self.footer = self.label(
            "El micrófono solo se activa al pulsar Grabar. El audio se procesa "
            "en este PC y se descarta. El perfil queda cifrado para su cuenta de Windows.",
            MUTED,
            10,
        )
        self.display()
        self.tick()

    def label(self, text, color, size, weight="normal", parent=None, pad=0, wrap=620):
        frame = parent or self.body
        item = tk.Label(
            frame,
            text=text,
            fg=color,
            bg=frame["bg"],
            anchor="w",
            justify="left",
            font=("Segoe UI", size, weight),
            wraplength=wrap,
        )
        item.pack(fill="x", pady=pad)
        return item

    def button(self, text, command, bg, fg):
        return tk.Button(
            self.actions,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground="#b7f1f0",
            activeforeground=BG,
            font=("Segoe UI", 11, "bold"),
            relief="flat",
            cursor="hand2",
            padx=17,
            pady=9,
            disabledforeground="#59758b",
        )

    def render(self, title, hint, step, details, sentence, action):
        self.title.config(text=title)
        self.hint.config(text=hint)
        self.step.config(text=step)
        self.details.config(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", details)
        self.details.config(state="disabled")
        self.sentence.config(text=sentence)
        self.go.pack_forget()
        self.no.pack_forget()
        if action:
            self.go.config(text=action)
            self.go.pack(side="left", padx=(0, 12))
        if self.pending:
            self.no.pack(side="left")
        if self.kind == "pair":
            self.entry.pack(before=self.actions, fill="x", ipady=8, pady=4)
            self.entry.focus_set()
        else:
            self.entry.pack_forget()

    def display(self):
        cfg = self.station.cfg
        n = len(cfg.get("samples", []))
        if not cfg.get("verified"):
            self.kind = "enroll" if n < 3 else "test"
            self.challenge = "".join(
                secrets.SystemRandom().sample("0123456789abcdefghijklmnopqrstuv", 4)
            )
            self.render(
                "Registre su voz" if n < 3 else "Compruebe su voz",
                "Tres lecturas y una prueba final. Utilice su micrófono habitual "
                "en una habitación tranquila.",
                f"LECTURA {n + 1} DE 4" if n < 3 else "PRUEBA LOCAL · 4 DE 4",
                "Pulse Grabar, espere a que aparezca «Grabando» y lea la frase completa. "
                "Pronuncie bien cada palabra, con naturalidad, durante al menos cuatro segundos.",
                phrase(self.challenge),
                "Grabar mi voz · 10 s",
            )
        elif not cfg.get("device"):
            self.kind = "pair"
            self.render(
                "Vincule este PC",
                "Su voz superó la prueba local. Falta vincular el equipo una sola vez.",
                "CÓDIGO DE VINCULACIÓN",
                "Después de actualizar el servidor, ejecute allí\n"
                "docker compose exec neo-core python -m neo_core.voice.pair",
                "Pegue debajo el código privado de 44 caracteres.",
                "Vincular equipo",
            )
        elif not self.pending:
            self.kind = "idle"
            self.render(
                "Autorización por voz",
                "Puede seguir hablando con NEO desde su panel habitual.",
                "A LA ESPERA DE UNA SOLICITUD",
                "El micrófono está cerrado. Cuando haya una operación "
                "pendiente, compruebe aquí el destino y el cambio antes de autorizar.",
                "",
                "",
            )
        else:
            self.kind = "decision"
            p = self.pending
            self.challenge = p["challenge"]
            self.render(
                "Revise esta operación",
                "Compruebe todos los argumentos. Desplace el texto para leerlo completo.",
                f"{p['channel']}   /   {p['project']}",
                p["label"],
                phrase(self.challenge),
                "Grabar autorización · 10 s",
            )

    def run(self, func, done, *, poll=False):
        if self.busy:
            return
        self.busy = True
        self.go.config(state="disabled")
        self.no.config(state="disabled")

        def worker():
            try:
                self.events.put((done, func(), None, poll))
            except Exception as exc:
                self.events.put((done, None, exc, poll))

        threading.Thread(target=worker, daemon=True).start()

    def tick(self):
        while not self.events.empty():
            done, value, err, poll = self.events.get()
            if done is None:
                self.status.config(text=value)
                continue
            self.busy = False
            self.go.config(state="normal")
            self.no.config(state="normal")
            if err:
                if isinstance(err, ValueError) and type(err) is ValueError:
                    error = str(err)[:160]
                else:
                    error = (
                        f"No pude completar la operación ({type(err).__name__}). "
                        "Compruebe el micrófono y el servidor."
                    )
                if self.kind == "decision" and not poll:
                    self.pending = None
                    self.display()
                    error += " Consulte el resultado en el panel antes de repetir."
                elif self.kind in {"enroll", "test"}:
                    self.display()
                    error += " Pruebe la nueva frase."
                self.status.config(text=error)
            else:
                done(value)
            self.next_poll = time.monotonic() + (4 if err else 1.8)
        now = time.monotonic()
        if not self.busy and self.kind in {"idle", "decision"} and now >= self.next_poll:
            self.run(lambda: self.station.exchange("poll"), self.polled, poll=True)
        if self.pending and not self.busy:
            left = int(self.pending["until"] - now)
            if left <= 0:
                self.pending = None
                self.display()
                self.status.config(text="Solicitud caducada. No se ha autorizado nada.")
            else:
                self.step.config(
                    text=f"{self.pending['channel']}   /   {self.pending['project']}   ·   {left} s"
                )
                self.go.config(state="normal" if left >= 13 else "disabled")
                self.no.config(state="normal")
        self.root.after(120, self.tick)

    def polled(self, response):
        if self.pending:
            if any(row["ticket"] == self.pending["ticket"] for row in response["pending"]):
                return
            self.pending = None
            self.display()
            self.status.config(text="Solicitud cerrada. Consulte el resultado en NEO.")
        if not response["pending"]:
            return
        p = response["pending"][0]
        if p["ttl"] <= 12:
            return
        p["until"] = time.monotonic() + p["ttl"]
        self.pending = p
        if self.last_ticket != p["ticket"]:
            self.last_ticket = p["ticket"]
            self.status.config(text="Compruebe que usted ha solicitado esta operación.")
            self.root.bell()
            self.root.deiconify()
            self.root.lift()
        self.display()
        if self.attempts.get(p["ticket"], 0) >= 3:
            self.decline()

    def decided(self, reply):
        self.pending = None
        self.display()
        self.status.config(text=reply["message"])

    def decline(self):
        p = self.pending
        if p and not self.busy:
            self.run(
                lambda: self.station.exchange(
                    "decline", ticket=p["ticket"], challenge=p["challenge"]
                ),
                self.decided,
            )

    def start(self):
        if self.busy:
            return
        if self.kind == "pair":
            code = self.entry.get().strip()
            self.entry.delete(0, "end")
            self.status.config(text="Vinculando el equipo…")
            self.run(lambda: self.station.link(code), self.saved)
            return
        p = self.pending
        if self.kind == "decision" and not p:
            return

        def report(text):
            self.events.put((None, text, None, False))

        def capture():
            if self.engine is None:
                self.engine = Engine()
            sample = self.engine.capture(self.challenge, report)
            if p:
                report("Comprobando identidad y esperando el resultado…")
                return self.station.authorize(p, sample)
            cfg = self.station.cfg
            refs = cfg.setdefault("samples", [])
            if refs:
                verify(sample, refs)
            if len(refs) == 3:
                cfg["verified"] = True
            else:
                refs.append(sample)
            self.station.save()

        self.status.config(text="Preparando el micrófono. Espere…")
        if p:
            self.attempts[p["ticket"]] = self.attempts.get(p["ticket"], 0) + 1
        self.run(capture, self.decided if p else self.saved)

    def saved(self, _):
        self.display()
        self.status.config(
            text="PC vinculado."
            if self.kind == "idle"
            else "Lectura comprobada. Micrófono cerrado."
        )


if __name__ == "__main__":
    root = tk.Tk()
    try:
        Window(root)
        root.mainloop()
    except Exception as exc:
        messagebox.showerror(
            "NEO Voz",
            f"No se pudo abrir la estación ({type(exc).__name__}). "
            "Revise la instalación y la cuenta de Windows.",
        )
