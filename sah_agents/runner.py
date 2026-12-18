"""The Zenoh wrapper: puts one agent on the SaH trunk and keeps it there.

    sah-agents run simon

The runner registers the agent with SaH as a text app (kind "agent"), holds
its liveliness token, takes whole messages off its inbox one at a time, hands
each to the agent, and sends the reply. If SaH restarts (it forgets every
app) the runner notices and registers again.

Agents never touch Zenoh themselves. They get an AgentContext:

    ctx.name                 this agent's name
    ctx.cfg                  the whole config
    ctx.store                LangGraph store (long-term memory)
    ctx.own("notes")         ("agent", <name>, "notes"): this agent's silo
    ctx.shared("calendar")   ("shared", "calendar"): every agent's common space
    ctx.checkpointer         LangGraph checkpointer (conversation threads)
    ctx.db("nidavellir")     psycopg pool for a named Postgres connection
    ctx.chat_model()         the shared Ollama model, gated by this agent's lane
    ctx.system_prompt(role)  the shared guide (morals > user guidelines > defaults) + role
    ctx.profile              this agent's [agents.<name>] profile (lane, limits)
    ctx.directory()          who is on the trunk: [{"name", "format", "kind"}]
    ctx.send(to, text)       send a text message through SaH
    ctx.send_audio(to, pcm)  send a sound (16 kHz mono 16-bit PCM); SaH passes it through
    ctx.open_reply(to)       a reply sent in parts (.say(sentence) ... .close()); SaH
                             speaks each part to an audio app as it arrives
    ctx.interrupt(user, q)   break in with a one-line question; the user's next
                             utterance comes back to this agent (needs interrupt = true)
    ctx.session              the raw Zenoh session (for extra channels)
"""

from __future__ import annotations

import logging
import queue
import threading
import time

from . import config as config_mod
from . import db as db_mod
from .envelope import Incoming, unwrap

log = logging.getLogger("sah_agents.runner")


class AgentContext:
    def __init__(self, name: str, cfg: dict, session, store, checkpointer) -> None:
        self.name, self.cfg, self.session = name, cfg, session
        self.store, self.checkpointer = store, checkpointer
        self.prefix = cfg["sah"]["prefix"]
        self.trunk = None            # the SaH TrunkApp; set by the runner
        self.profile = config_mod.agent_profile(cfg, name)
        self._send_lock = threading.Lock()
        self._dir: tuple[float, list[dict]] = (0.0, [])

    # --- storage -------------------------------------------------------------------
    def own(self, *parts: str) -> tuple[str, ...]:
        return ("agent", self.name, *parts)

    @staticmethod
    def shared(*parts: str) -> tuple[str, ...]:
        return ("shared", *parts)

    def db(self, name: str):
        return db_mod.pool(self.cfg, name)

    def system_prompt(self, role: str) -> str:
        from . import guide
        return guide.system_prompt(self.cfg, self.name, role)

    def chat_model(self, model=None):
        """The shared model (or the one given), wrapped in this agent's lane gate."""
        from . import llm
        return llm.Gated(model if model is not None else llm.chat_model(self.cfg),
                         llm.lane_gate(self.cfg, self.profile["lane"]))

    # --- trunk ---------------------------------------------------------------------
    def directory(self) -> list[dict]:
        from switchboard_at_home.client import directory
        return directory(self.session, self.prefix)

    def _apps(self) -> list[dict]:
        """The SaH directory, cached for a couple of seconds; remembers who is a person."""
        t, apps = self._dir
        if time.monotonic() - t > 2:
            try:
                apps = self.directory()
            except Exception as exc:  # noqa: BLE001
                log.warning("directory query failed: %s", exc)
                return apps
            self._dir = (time.monotonic(), apps)
            for a in apps:
                if a.get("kind") == "user":
                    self.store.put(self.shared("people"), a["name"], {"seen": time.time()})
        return apps

    def person_offline(self, to: str) -> bool:
        """True if `to` is a person's app (the phone) that isn't connected right now."""
        if any(a.get("name") == to for a in self._apps()):
            return False
        return self.store.get(self.shared("people"), to) is not None

    def hold_for_user(self, to: str, text: str) -> None:
        """The user's app is offline: leave the message with simon, who keeps it for them."""
        import json
        key = self.cfg["simon"]["mailbox_key"]
        self.session.put(key, json.dumps({"from": self.name, "text": text, "for": to}))
        log.info("%s is offline: message from %s left with simon", to, self.name)

    def send(self, to: str, text: str) -> str:
        if self.trunk is None:
            raise RuntimeError("not registered with SaH")
        if self.person_offline(to):
            self.hold_for_user(to, text)
            return ""
        with self._send_lock:
            return self.trunk.send(to, text)

    def open_reply(self, to: str) -> ReplyStream:
        return ReplyStream(self, to)

    def interrupt(self, user: str, question: str, router: str = "simon") -> None:
        """Claim the user's next utterance, then ask. SaH delivers in order, so the
        router has the claim before the user hears the question."""
        from .envelope import claim
        self.send(router, claim(user, self.name))
        self.send(user, question)

    def send_audio(self, to: str, pcm: bytes) -> str:
        """Send audio even though the agent is a text app: SaH takes each message's
        format from its metadata and passes audio to an audio app untouched."""
        import secrets

        from switchboard_at_home import protocol
        if self.trunk is None:
            raise RuntimeError("not registered with SaH")
        if self.person_offline(to):
            return ""                                 # a sound for nobody: skip it
        frame = 640                                   # 20 ms at 16 kHz
        pieces = [pcm[i:i + frame] for i in range(0, len(pcm), frame)] or [b""]
        turn = secrets.token_hex(6)
        with self._send_lock:
            for seq, piece in enumerate(pieces):
                self.session.put(self.trunk.keys["publisher"], piece, attachment=protocol.meta(
                    self.name, to, "audio", turn, seq, end=seq == len(pieces) - 1,
                    rate=protocol.AUDIO_IN_RATE))
        return turn


class ReplyStream:
    """One reply sent as a multi-part text turn: seq 0, 1, ... then an empty end frame.

    SaH speaks each part to an audio app as soon as it arrives; a text app gets
    the parts joined. Nothing is sent until the first say()."""

    def __init__(self, ctx: "AgentContext", to: str) -> None:
        import secrets
        self.ctx, self.to = ctx, to
        self.turn = secrets.token_hex(6)
        self.seq = 0
        self.sent = False
        self.closed = False
        self.held: list[str] | None = None     # the user is offline: collect, leave with simon

    def _put(self, payload: bytes, end: bool) -> None:
        from switchboard_at_home import protocol
        trunk = self.ctx.trunk
        if trunk is None:
            raise RuntimeError("not registered with SaH")
        with self.ctx._send_lock:
            self.ctx.session.put(trunk.keys["publisher"], payload, attachment=protocol.meta(
                self.ctx.name, self.to, "text", self.turn, self.seq, end=end))
        self.seq += 1

    def say(self, text: str) -> None:
        if not text.strip() or self.closed:
            return
        if not self.sent and self.held is None and self.ctx.person_offline(self.to):
            self.held = []
        if self.held is not None:
            self.held.append(text.strip())
            return
        self._put((text.strip() + " ").encode(), end=False)
        self.sent = True

    def close(self) -> None:
        if self.held and not self.closed:
            self.ctx.hold_for_user(self.to, " ".join(self.held))
        elif self.sent and not self.closed:
            self._put(b"", end=True)
        self.closed = True


class Agent:
    """Subclass this. handle() returns the reply text, or None to say nothing."""

    name = "agent"
    description = ""

    def __init__(self, ctx: AgentContext) -> None:
        self.ctx = ctx

    def on_stem(self, user: str, kind: str, stem_id: str) -> None:
        """SaH's context signals ("computer pause" / "resume", and "drop" when a paused
        context times out). Ignored unless an agent keeps its own context (simon does)."""

    def start(self) -> None:
        """Called once before the agent goes on the trunk (set up tables, open extra
        channels). If it raises, the agent never registers and the process exits."""

    def handle(self, msg: Incoming) -> str | None:
        raise NotImplementedError

    def stop(self) -> None:
        """Called once at shutdown."""


class Runner:
    def __init__(self, cfg: dict, agent_cls: type[Agent], session=None, memory=None) -> None:
        from switchboard_at_home.zenoh_session import open_session

        self.cfg = cfg
        self._own_session = session is None
        self.session = session or open_session(config_mod.sah_cfg(cfg))
        store, saver = memory or db_mod.open_memory(cfg)
        self.ctx = AgentContext(agent_cls.name, cfg, self.session, store, saver)
        self.agent = agent_cls(self.ctx)
        self._stop = threading.Event()
        self._registered = threading.Event()
        self._thread: threading.Thread | None = None

    # --- registration --------------------------------------------------------------
    def _register(self) -> None:
        from switchboard_at_home.client import TrunkApp

        old, self.ctx.trunk = self.ctx.trunk, None
        if old is not None:
            try:
                old.close()       # drop the old liveliness token first...
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)       # ...so SaH sees it go before the new one appears
        self.ctx.trunk = TrunkApp(self.session, self.ctx.prefix, self.agent.name, "text",
                                  kind="agent")
        self._registered.set()
        log.info("%s is on the trunk", self.agent.name)

    def _on_trunk(self) -> bool:
        try:
            return any(a["name"] == self.agent.name for a in self.ctx.directory())
        except Exception:  # noqa: BLE001
            return False

    # --- main loop ------------------------------------------------------------------
    def start(self) -> "Runner":
        """Start the agent, then register (retrying until SaH answers), then the loop.

        The agent's own setup runs first, so an agent that can't start never shows
        up in SaH's directory looking healthy."""
        self.agent.start()
        while not self._stop.is_set():
            try:
                self._register()
                break
            except Exception as exc:  # noqa: BLE001
                log.warning("could not register %s: %s; retrying in 5 s", self.agent.name, exc)
                self._stop.wait(5)
        self._thread = threading.Thread(target=self._loop, name=f"{self.agent.name}-loop",
                                        daemon=True)
        self._thread.start()
        return self

    def _loop(self) -> None:
        recheck = float(self.cfg["sah"]["recheck_s"])
        next_check = time.monotonic() + recheck
        while not self._stop.is_set():
            trunk = self.ctx.trunk
            if trunk is None:
                self._retry_register()
                continue
            self._drain_notices(trunk)
            if time.monotonic() >= next_check:
                next_check = time.monotonic() + recheck
                if not self._on_trunk():
                    log.warning("%s is missing from SaH's directory; registering again",
                                self.agent.name)
                    self._retry_register()
                    continue
            try:
                received = trunk.messages.get(timeout=0.5)
            except queue.Empty:
                continue
            self._handle(received)

    def _retry_register(self) -> None:
        try:
            self._register()
        except Exception as exc:  # noqa: BLE001
            log.warning("re-register failed: %s; retrying in 5 s", exc)
            self.ctx.trunk = None
            self._stop.wait(5)

    def _drain_notices(self, trunk) -> None:
        while True:
            try:
                n = trunk.notices.get_nowait()
            except queue.Empty:
                return
            event = n.get("event")
            if event == "error":
                log.warning("SaH: %s", n.get("reason"))
            elif event == "shutdown":
                log.info("SaH is shutting down; will register again when it is back")
                self.ctx.trunk = None
                try:
                    trunk.close()
                except Exception:  # noqa: BLE001
                    pass
                self._stop.wait(3)
                return

    def _handle(self, received) -> None:
        meta = getattr(received, "meta", None) or {}
        if meta.get("stem"):
            # "computer pause/resume": a context signal from SaH, not something said.
            log.info("%s <- %s: stem %s (%s)", self.agent.name, received.sender,
                     meta["stem"], meta.get("stem_id"))
            try:
                self.agent.on_stem(received.sender, str(meta["stem"]), str(meta.get("stem_id") or ""))
            except Exception:  # noqa: BLE001
                log.exception("%s failed on a stem signal", self.agent.name)
            return
        msg = unwrap(received.sender, received.text)
        msg.meta = {k: meta[k] for k in ("spool", "recorded_at", "memo") if k in meta}
        log.info("%s <- %s%s: %s", self.agent.name, msg.sender,
                 f" (for {msg.reply_to})" if msg.reply_to != msg.sender else "", msg.text)
        try:
            reply = self.agent.handle(msg)
        except Exception:  # noqa: BLE001
            log.exception("%s failed on a message from %s", self.agent.name, msg.sender)
            reply = f"Sorry, {self.agent.name} hit an error with that."
        if reply:
            try:
                self.ctx.send(msg.reply_to, reply)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not send reply to %s: %s", msg.reply_to, exc)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(3)
        try:
            self.agent.stop()
        finally:
            if self.ctx.trunk is not None:
                self.ctx.trunk.close()
            if self._own_session:
                self.session.close()

    def run_forever(self) -> None:
        try:
            self.start()
        except BaseException:
            self.stop()
            raise
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
