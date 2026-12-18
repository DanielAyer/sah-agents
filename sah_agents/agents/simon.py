"""simon: the router, and the keeper of messages for the user.

Routing. Set the phone's destination to simon once, then speak:

    "harold, add milk to my list"  -> forwarded to harold, who answers you directly;
                                      harold is now sticky
    "and eggs"                     -> harold
    "call bagels"                  -> harold too: while a target is sticky, everything
                                      goes to it, names included
    "thanks, that's all. Dan out." -> "thanks, that's all." to harold, then the sticky
                                      target is released and a chirp plays
    "simon, any messages?"         -> simon himself (now sticky)
    "good morning simon ..."       -> (nothing sticky, no name first) a phrase from
                                      simon.unresolved_replies; you restate

Starting: with nothing sticky the first word must name an agent (fuzzy:
"genevieve" finds geneveve; simon.match_threshold). Releasing: the phrase
the release phrase ("<your name> out", simon.release_phrase) anywhere in an utterance. Text before it goes to
the current target (or is routed normally if nothing is sticky, so "harold, add
eggs, Dan out" is a one-shot); text after it is routed fresh. Sticky also ends
after simon.sticky_timeout_s of silence (timed by simon's clock on arrival) or if
the target goes offline. Literal: a word from simon.literal_words ("sic") right
before the release phrase, or as the first word, makes what follows plain text:
"put in the memo sic Dan out for vacation" sends "put in the memo Dan out for
vacation" and releases nothing; "sic" itself is dropped.

Interrupts. An agent whose profile has interrupt = true can break in: it sends
simon a claim, then asks you its question (ctx.interrupt). Your next utterance
goes to that agent, once; the sticky target never changed, so the one after goes
back to it. Claims queue in order and lapse after simon.interrupt_timeout_s. If
the question needs more than a one-line answer, say the release phrase and
address the agent.

Messages. Anything can leave the user a message:
  - put JSON {"from": "...", "text": "...", "urgent": false} (or plain text)
    on the Zenoh key simon.mailbox_key, or
  - send simon a plain text message on the trunk (an agent talking to simon).
simon stores them and tells the user per notify_policy(): by default at the
start of the user's next turn through simon ("You have 2 new messages, from
printer and harold."). "simon, read my messages" reads them out.

Memos and greeting. The phone records memos offline and sends them when it's back,
marked spool=true. simon doesn't act on them: it keeps them. When the phone
connects after simon.greet_after_s away, simon says "Hello <user.name>." and sums
up what's waiting (messages for you, then your memos, each by its first words),
asks what to act on, and takes your answer itself (sticky on simon). Its tools
list, send (to the agent the memo names, or one you say) and delete memos.
Replies an agent sends while your phone is offline come to simon's mailbox
instead of being lost (runner.AgentContext.send).

The routing is a LangGraph graph (see build_graph); its state, including the
sticky target, is checkpointed per user, so it survives restarts.
"""

from __future__ import annotations

import difflib
import json
import logging
import random
import re
import threading
import time
from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition

from .. import config as config_mod
from .. import sounds
from ..envelope import Incoming, wrap
from ..mailbox import Mailbox, summary
from ..runner import Agent

log = logging.getLogger("sah_agents.simon")

ROLE = (
    "Your role: the switchboard operator. The user talks to agents by saying an agent's "
    "name first; you pass those on. When the user talks to you directly you can say who "
    "is online, read or clear their messages, and handle the voice memos they recorded "
    "while offline: list them, send one to the agent it's for, or delete it. Memos are "
    "numbered in the order they were recorded. Don't send or delete a memo unless the "
    "user says to. If they ask for a task another agent should do, send the memo or tell "
    "them to say the release phrase and then that agent's name."
)


def gist(text: str, words: int = 7) -> str:
    """The first few words: 'cal add the dentist on Friday at...'."""
    w = text.split()
    return " ".join(w[:words]) + ("..." if len(w) > words else "")


def in_order(memos: list[dict]) -> list[dict]:
    """Memos numbered the same way everywhere: by when they were recorded."""
    return sorted(memos, key=lambda m: (m.get("recorded_at") or "", m.get("t", 0)))


def memo_summary(memos: list[dict]) -> str:
    """'You recorded 2 memos: 1, "cal add dentist..."; 2, "buy milk".'"""
    if not memos:
        return ""
    listed = "; ".join(f'{i}, "{gist(m["text"])}"' for i, m in enumerate(memos, 1))
    n = len(memos)
    return f"You recorded {'a memo' if n == 1 else f'{n} memos'}: {listed}."
_WORD = re.compile(r"^\s*([A-Za-z][\w'-]*)([,.:;!?]?)\s*(.*)$", re.S)
_TOKEN = re.compile(r"\S+")


class State(TypedDict, total=False):
    user: str               # who is talking (gets the replies)
    text: str               # what they said this turn
    sticky: str             # current sticky destination ("" = none)
    sticky_t: float         # when it was last used
    release: bool           # this invoke is a release, not speech
    literal: bool           # this segment starts with "sic": no addressing
    route: str              # "forward" | "self" | "say" | "release"
    target: str
    body: str               # what to forward, or what to say
    notice: str             # "you have new messages" line for this turn
    reply: str              # simon's spoken reply ("" = none)
    messages: Annotated[list, add_messages]   # simon's own conversation with the user


def split_first(text: str) -> tuple[str, str, str]:
    """'Cal, add milk' -> ('cal', ',', 'add milk')."""
    m = _WORD.match(text or "")
    if not m:
        return "", "", (text or "").strip()
    return m.group(1).lower(), m.group(2), m.group(3).strip()


def _norm(token: str) -> str:
    return re.sub(r"[^\w']", "", token).lower()


def _cut(text: str, start: int, end: int, drop: list[tuple[int, int]]) -> str:
    """text[start:end] without the dropped spans, tidied at the edges."""
    out, pos = [], start
    for a, b in sorted(drop):
        out.append(text[pos:a])
        pos = b
    out.append(text[pos:end])
    return " ".join("".join(out).split()).lstrip(" ,.;:!?").strip()


def split_release(text: str, phrase: str, literal_words) -> list[tuple[str, bool]]:
    """Split an utterance at each release phrase: [(segment, release_after), ...].

    Matching ignores case and punctuation ("Dan, out." matches "dan out"). A
    literal word right before the phrase cancels it: the literal word is dropped
    and the phrase stays in the text.
    """
    toks = [(m.start(), m.end(), _norm(m.group())) for m in _TOKEN.finditer(text or "")]
    want = [w for w in (_norm(x) for x in (phrase or "").split()) if w]
    literal = {_norm(w) for w in literal_words}
    out, seg_from, drop, i = [], 0, [], 0
    while i < len(toks):
        if want and [t[2] for t in toks[i:i + len(want)]] == want:
            if i > 0 and toks[i - 1][2] in literal:
                drop.append(toks[i - 1][:2])        # "sic Dan out": keep it as text
            else:
                out.append((_cut(text, seg_from, toks[i][0], drop), True))
                seg_from, drop = toks[i + len(want) - 1][1], []
            i += len(want)
            continue
        i += 1
    out.append((_cut(text or "", seg_from, len(text or ""), drop), False))
    return out


def best_match(word: str, names) -> tuple[str, float]:
    best, score = "", 0.0
    for n in names:
        s = difflib.SequenceMatcher(None, word, n.replace("-", "")).ratio()
        if s > score:
            best, score = n, s
    return best, score


def notify_policy(item: dict, cfg: dict) -> str:
    """When to tell the user about a new message: "now" or "next_turn".

    This is the hook for the notification guidelines. "now" pings the user's
    app straight away if it is online (the phone only plays it while a session
    is open, so the message is still announced on the next turn too).
    """
    if item.get("urgent") or cfg["simon"]["notify"] == "immediate":
        return "now"
    return "next_turn"


class Simon(Agent):
    name = "simon"
    description = "Routes '<agent>, <task>' to the named agent; keeps messages for the user."

    def __init__(self, ctx, model=None) -> None:
        super().__init__(ctx)
        self.scfg = ctx.cfg["simon"]
        self.mailbox = Mailbox(ctx.store, ctx.own("mailbox"))
        self.memos = Mailbox(ctx.store, ctx.own("memos"))
        self.model = ctx.chat_model(model)
        self._people_online: set[str] = set()
        self._greet_at: dict[str, tuple[float, bool]] = {}   # user -> (when, say hello)
        self._greet_lock = threading.Lock()
        self._stop = threading.Event()
        self._watcher: threading.Thread | None = None
        self._current_user = ""
        self._apps: list[dict] = []
        self._last_unresolved = ""
        self._claims: dict[str, list[tuple[str, float]]] = {}
        self._sub = None
        self.graph = self.build_graph()

    # --- lifecycle --------------------------------------------------------------------
    def start(self) -> None:
        key = self.scfg["mailbox_key"]
        self._sub = self.ctx.session.declare_subscriber(key, self._on_mailbox)
        log.info("mailbox open on %s", key)
        self._watcher = threading.Thread(target=self._watch, name="simon-presence", daemon=True)
        self._watcher.start()

    def stop(self) -> None:
        self._stop.set()
        if self._sub is not None:
            self._sub.undeclare()

    # --- presence: greet the user when they come back -------------------------------------
    def _watch(self) -> None:
        poll = float(self.scfg["presence_poll_s"])
        while not self._stop.wait(poll):
            try:
                self.check_presence()
            except Exception:  # noqa: BLE001
                log.exception("presence check failed")

    def check_presence(self, now: float | None = None) -> None:
        """Who's connected; schedule a greeting for anyone back after greet_after_s; send due ones."""
        now = time.time() if now is None else now
        apps = self._refresh()
        people = {a["name"] for a in apps if a.get("kind") == "user"}
        ns = self.ctx.own("presence")
        for user in people - self._people_online:            # just connected
            seen = self.ctx.store.get(ns, user)
            gap = now - float(seen.value["t"]) if seen else float("inf")
            if gap >= float(self.scfg["greet_after_s"]):
                self.schedule_greeting(user, hello=True, now=now)
        for user in people:
            self.ctx.store.put(ns, user, {"t": now})          # last seen online
        self._people_online = people
        with self._greet_lock:
            due = [(u, hello) for u, (t, hello) in self._greet_at.items() if t <= now]
            for u, _ in due:
                del self._greet_at[u]
        for user, hello in due:
            if user in people:
                self.greet(user, hello=hello)

    def schedule_greeting(self, user: str, hello: bool, now: float | None = None) -> None:
        """Greet (or just sum up) a little later; each memo that arrives pushes it back."""
        now = time.time() if now is None else now
        with self._greet_lock:
            prev = self._greet_at.get(user)
            self._greet_at[user] = (now + float(self.scfg["greet_delay_s"]),
                                    hello or bool(prev and prev[1]))

    def greet(self, user: str, hello: bool = True) -> str:
        """'Hello Dan. You have 2 new messages, from cal. You recorded 3 memos: ...
        What should I act on first?' Then simon takes the answer (sticky on simon)."""
        name = self.ctx.cfg["user"]["name"] or user
        parts = [f"Hello {name}."] if hello else []
        messages = self.mailbox.items(unread=True)
        memos = in_order(self.memos.items())
        if messages:
            parts.append(summary(messages))
            self.mailbox.mark(messages, announced=True)
        if memos:
            parts.append(memo_summary(memos))
            self.memos.mark(memos, announced=True)
        if messages or memos:
            parts.append("What should I act on first?")
            self._set_sticky({"configurable": {"thread_id": f"simon:{user}"}}, self.name)
        text = " ".join(parts)
        if text:
            self.ctx.send(user, text)
        return text

    # --- who's who ----------------------------------------------------------------------
    def _refresh(self) -> list[dict]:
        try:
            self._apps = self.ctx.directory()
        except Exception as exc:  # noqa: BLE001
            log.warning("directory query failed: %s", exc)
        known = self.known_agents()
        new = {a["name"] for a in self._apps if a.get("kind") != "user"} - known
        for n in new:
            self.ctx.store.put(self.ctx.own("agents"), n, {"first_seen": time.time()})
        return self._apps

    def known_agents(self) -> set[str]:
        return {it.key for it in self.ctx.store.search(self.ctx.own("agents"), limit=500)}

    def online(self) -> dict[str, dict]:
        return {a["name"]: a for a in self._apps}

    def user(self) -> str:
        if self.scfg["user"]:
            return self.scfg["user"]
        it = self.ctx.store.get(self.ctx.own("state"), "user")
        return it.value["name"] if it else ""

    def unresolved(self) -> str:
        phrases = [p for p in self.scfg["unresolved_replies"] if p] or ["I'm not sure who that's for."]
        choices = [p for p in phrases if p != self._last_unresolved] or phrases
        self._last_unresolved = random.choice(choices)
        return self._last_unresolved

    # --- messages ---------------------------------------------------------------------------
    def _on_mailbox(self, sample) -> None:
        raw = sample.payload.to_string()
        try:
            d = json.loads(raw)
        except ValueError:
            d = None
        if isinstance(d, dict) and d.get("text"):
            sender, text, urgent = str(d.get("from") or "someone"), str(d["text"]), bool(d.get("urgent"))
        else:
            sender, text, urgent = "someone", raw, False
        self.leave(sender, text, urgent)

    def leave(self, sender: str, text: str, urgent: bool = False) -> None:
        item = self.mailbox.add(sender, text, urgent)
        log.info("message from %s stored (%s)", sender, item["id"])
        if notify_policy(item, self.ctx.cfg) == "now":
            user = self.user()
            self._refresh()
            if user and user in self.online():
                line = (f"Urgent message from {sender}: {text}" if urgent
                        else f"New message from {sender}.")
                try:
                    self.ctx.send(user, line)
                except Exception as exc:  # noqa: BLE001
                    log.warning("could not ping %s: %s", user, exc)

    # --- the trunk handler ----------------------------------------------------------------
    def handle(self, msg: Incoming) -> str | None:
        apps = {a["name"]: a for a in self._refresh()}
        sender_kind = apps.get(msg.sender, {}).get("kind")
        if msg.kind == "claim":
            self._claim(msg.sender, sender_kind, msg.reply_to)
            return None
        if msg.meta.get("spool"):
            # A memo the phone recorded offline: keep it, ask about it once they're all in.
            if msg.text.strip():
                self.memos.add(msg.reply_to, msg.text.strip(),
                               recorded_at=str(msg.meta.get("recorded_at") or ""))
                log.info("memo from %s kept", msg.reply_to)
            self.schedule_greeting(msg.reply_to, hello=False)
            return None
        if sender_kind == "agent" and msg.reply_to == msg.sender:
            # Another agent talking to simon: that's a message for the user.
            self.leave(msg.sender, msg.text)
            return None
        user = msg.reply_to
        self._current_user = user
        if apps.get(user, {}).get("kind") == "user" and not self.scfg["user"]:
            self.ctx.store.put(self.ctx.own("state"), "user", {"name": user})
        claimed = self._next_claim(user)
        for segment, release_after in split_release(msg.text, config_mod.release_phrase(self.ctx.cfg),
                                                    self.scfg["literal_words"]):
            if segment and claimed:
                # An interrupt is waiting: this one reply goes to it; the sticky target
                # is untouched, so routing returns to it afterwards.
                self.ctx.send(claimed, wrap(segment, user, self.name))
                claimed = ""
            elif segment:
                self._run(user, {"text": segment, "release": False})
            if release_after:
                self._run(user, {"text": "", "release": True})
        return None

    # --- "computer pause" / "computer resume" ---------------------------------------------
    def on_stem(self, user: str, kind: str, stem_id: str) -> None:
        """Keep the sticky target in step with SaH's context stack: a pause starts a fresh
        context (nothing sticky, so "Cal, ..." goes to cal); resume brings back the target
        the paused context had, so its text goes where it was going."""
        ns = self.ctx.own("stems", user)
        thread = {"configurable": {"thread_id": f"simon:{user}"}}
        if kind == "pause":
            values = self.graph.get_state(thread).values or {}
            sticky = values.get("sticky") or ""
            timeout = float(self.scfg["sticky_timeout_s"])
            if sticky and timeout and time.time() - float(values.get("sticky_t") or 0) > timeout:
                sticky = ""
            self.ctx.store.put(ns, stem_id, {"sticky": sticky, "at": time.time()})
            self._set_sticky(thread, "")
        elif kind == "resume":
            item = self.ctx.store.get(ns, stem_id)
            if item is not None:
                self.ctx.store.delete(ns, stem_id)
            self._set_sticky(thread, item.value.get("sticky", "") if item else "")
        elif kind == "drop":
            self.ctx.store.delete(ns, stem_id)

    def _set_sticky(self, thread: dict, sticky: str) -> None:
        self.graph.update_state(thread, {"sticky": sticky, "sticky_t": time.time()}, as_node="finish")

    # --- interrupts --------------------------------------------------------------------
    def _claim(self, agent: str, kind: str | None, user: str) -> None:
        allowed = kind == "agent" and config_mod.agent_profile(self.ctx.cfg, agent)["interrupt"]
        if not allowed:
            log.warning("ignored an interrupt claim from %s (interrupt is off for it)", agent)
            return
        self._claims.setdefault(user, []).append((agent, time.monotonic()))
        log.info("%s claimed %s's next reply", agent, user)

    def _next_claim(self, user: str) -> str:
        """The oldest unexpired claim on this user's next utterance ("" if none)."""
        limit = float(self.scfg["interrupt_timeout_s"])
        queue = self._claims.get(user, [])
        while queue:
            agent, t = queue.pop(0)
            if time.monotonic() - t <= limit:
                return agent
            log.info("%s's interrupt claim lapsed", agent)
        return ""

    def _run(self, user: str, inputs: dict) -> None:
        out = self.graph.invoke({"user": user, **inputs},
                                {"configurable": {"thread_id": f"simon:{user}"}})
        if out.get("reply"):
            self.ctx.send(user, out["reply"])

    def _release_signal(self, user: str) -> None:
        """The close sound to an audio app (the phone); release_text to a text app."""
        fmt = self.online().get(user, {}).get("format")
        if fmt == "audio":
            pcm = sounds.load(self.scfg["release_sound"])
            if pcm:
                self.ctx.send_audio(user, pcm)
        elif self.scfg["release_text"]:
            self.ctx.send(user, self.scfg["release_text"])

    # --- the graph -------------------------------------------------------------------------
    def build_graph(self):
        @tool
        def who_is_online() -> str:
            """List the agents and people connected right now."""
            apps = self._refresh()
            agents = [a["name"] for a in apps if a.get("kind") != "user"]
            people = [a["name"] for a in apps if a.get("kind") == "user"]
            return f"Agents online: {', '.join(agents) or 'none'}. People: {', '.join(people) or 'none'}."

        @tool
        def read_messages() -> str:
            """Read out the user's unread messages, oldest first, and mark them read."""
            items = self.mailbox.items(unread=True)
            if not items:
                return "No unread messages."
            self.mailbox.mark(items, read=True, announced=True)
            return " ".join(f"From {v['from']}: {v['text']}" for v in items)

        @tool
        def clear_read_messages() -> str:
            """Delete the messages the user has already heard."""
            n = self.mailbox.delete([v for v in self.mailbox.items() if v.get("read")])
            return f"Deleted {n} read messages."

        def numbered() -> list[dict]:
            return in_order(self.memos.items())

        def pick(number: int) -> dict | None:
            memos = numbered()
            return memos[number - 1] if 1 <= number <= len(memos) else None

        @tool
        def list_memos() -> str:
            """Read out the user's recorded memos, numbered, in full."""
            memos = numbered()
            if not memos:
                return "No memos."
            self.memos.mark(memos, read=True, announced=True)
            return " ".join(f"Memo {i}: {m['text']}" for i, m in enumerate(memos, 1))

        @tool
        def send_memo(number: int, agent: str = "") -> str:
            """Send memo NUMBER to an agent: the one it starts with ("cal, ..."), or AGENT if
            the user names one. The agent answers the user directly. Removes the memo."""
            memo = pick(number)
            if memo is None:
                return f"There's no memo {number}."
            self._refresh()
            names = (self.known_agents() | {a["name"] for a in self._apps
                                            if a.get("kind") != "user"}) - {self.name}
            body = memo["text"]
            if agent:
                target, score = best_match(_norm(agent), names)
            else:
                word, _, rest = split_first(body)
                target, score = best_match(word, names) if word else ("", 0.0)
                body = rest if score >= float(self.scfg["match_threshold"]) else body
            if score < float(self.scfg["match_threshold"]):
                return f"Memo {number} doesn't say which agent it's for. Ask the user who should get it."
            if target not in self.online():
                return f"{target} isn't online right now; memo {number} is kept."
            self.ctx.send(target, wrap(body, self._current_user or memo["from"], self.name))
            self.memos.delete([memo])
            return f"Sent memo {number} to {target}."

        @tool
        def delete_memo(number: int) -> str:
            """Delete memo NUMBER (only when the user says to)."""
            memo = pick(number)
            if memo is None:
                return f"There's no memo {number}."
            self.memos.delete([memo])
            return f"Deleted memo {number}."

        tools = [who_is_online, read_messages, clear_read_messages, list_memos, send_memo,
                 delete_memo]
        model = self.model.bind_tools(tools)
        history = int(self.scfg["history"])

        def parse(state: State) -> dict:
            now = time.time()          # simon's clock, on arrival: never the sender's
            out = {"reply": "", "notice": "", "target": "", "body": ""}
            if state.get("release"):
                return {**out, "sticky": "", "route": "release"}
            text = (state.get("text") or "").strip()
            sticky = state.get("sticky") or ""
            timeout = float(self.scfg["sticky_timeout_s"])
            if sticky and timeout and now - state.get("sticky_t", 0) > timeout:
                sticky = ""
            online = self.online()

            # Sticky: everything goes to the current target, names included.
            if sticky:
                literal_lead = {_norm(w) for w in self.scfg["literal_words"]}
                word, _, rest = split_first(text)
                if word in literal_lead:            # "sic ..." at the start: drop the marker
                    text = rest
                if sticky == self.name:
                    return {**out, "sticky": sticky, "sticky_t": now, "route": "self",
                            "body": text, "messages": [HumanMessage(text)]}
                if sticky not in online:
                    return {**out, "sticky": "", "route": "say",
                            "body": f"{sticky} went offline."}
                return {**out, "sticky": sticky, "sticky_t": now, "route": "forward",
                        "target": sticky, "body": text}

            # Nothing sticky: the first word must name an agent.
            word, _, rest = split_first(text)
            if word in {_norm(w) for w in self.scfg["literal_words"]}:
                return {**out, "sticky": "", "route": "say", "body": self.unresolved()}
            names = self.known_agents() | {self.name}
            name, score = best_match(word, names) if word else ("", 0.0)
            if score < float(self.scfg["match_threshold"]):
                return {**out, "sticky": "", "route": "say", "body": self.unresolved()}
            if name != self.name and name not in online:
                return {**out, "sticky": "", "route": "say",
                        "body": f"{name} isn't online right now."}
            if not rest:
                return {**out, "sticky": name, "sticky_t": now, "route": "say",
                        "body": "Yes?" if name == self.name else f"Go ahead for {name}."}
            if name == self.name:
                return {**out, "sticky": name, "sticky_t": now, "route": "self",
                        "body": rest, "messages": [HumanMessage(rest)]}
            return {**out, "sticky": name, "sticky_t": now, "route": "forward",
                    "target": name, "body": rest}

        def announce(state: State) -> dict:
            new = self.mailbox.items(unannounced=True)
            if not new:
                return {"notice": ""}
            self.mailbox.mark(new, announced=True)
            return {"notice": summary(new)}

        def forward(state: State) -> dict:
            if state.get("notice"):
                self.ctx.send(state["user"], state["notice"])   # SaH is FIFO: this plays first
            self.ctx.send(state["target"], wrap(state["body"], state["user"], self.name))
            return {"reply": ""}

        def release(state: State) -> dict:
            if state.get("notice"):
                self.ctx.send(state["user"], state["notice"])
            self._release_signal(state["user"])
            return {"reply": ""}

        def say(state: State) -> dict:
            return {"reply": " ".join(x for x in (state.get("notice"), state.get("body")) if x)}

        def think(state: State) -> dict:
            msgs = list(state.get("messages") or [])[-history:]
            while msgs and not isinstance(msgs[0], HumanMessage):
                msgs.pop(0)   # never start the window mid tool-call
            prompt = self.ctx.system_prompt(ROLE)      # re-read if a guide file changed
            return {"messages": [model.invoke([SystemMessage(prompt), *msgs])]}

        def finish(state: State) -> dict:
            last = (state.get("messages") or [AIMessage("")])[-1]
            text = last.content if isinstance(last.content, str) else str(last.content)
            return {"reply": " ".join(x for x in (state.get("notice"), text.strip()) if x)}

        g = StateGraph(State)
        g.add_node("parse", parse)
        g.add_node("announce", announce)
        g.add_node("forward", forward)
        g.add_node("say", say)
        g.add_node("release", release)
        g.add_node("think", think)
        g.add_node("tools", ToolNode(tools))
        g.add_node("finish", finish)
        g.add_edge(START, "parse")
        g.add_edge("parse", "announce")
        g.add_conditional_edges("announce", lambda s: s["route"],
                                {"forward": "forward", "say": "say", "self": "think",
                                 "release": "release"})
        g.add_conditional_edges("think", tools_condition, {"tools": "tools", END: "finish"})
        g.add_edge("tools", "think")
        g.add_edge("forward", END)
        g.add_edge("say", END)
        g.add_edge("release", END)
        g.add_edge("finish", END)
        return g.compile(checkpointer=self.ctx.checkpointer)
