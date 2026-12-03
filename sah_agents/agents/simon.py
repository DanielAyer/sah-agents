"""simon: the router, and the keeper of messages for the user.

Routing. Set the phone's destination to simon once, then speak:

    "geneveve, add milk to my list"   -> forwarded to geneveve; geneveve answers you directly
    "and eggs"                        -> still geneveve (sticky) until you name someone else
    "simon, who's online?"            -> simon answers himself (and drops the sticky destination)
    "good morning simon, any messages" (nothing sticky) -> "I'm not sure who that's for."

The first word is matched against agent names SaH has listed (fuzzy, so
"genevieve" finds geneveve; threshold simon.match_threshold). A name later in the
sentence is a mention, not an address. The sticky destination lasts until
another name is spoken, the agent goes offline, or simon.sticky_timeout_s of
silence. With no name and nothing sticky, simon replies with a phrase picked
from simon.unresolved_replies (never the same one twice in a row) and you
restate. The structure is strict: "<agent> <command>", name first.

Messages. Anything can leave the user a message:
  - put JSON {"from": "...", "text": "...", "urgent": false} (or plain text)
    on the Zenoh key simon.mailbox_key, or
  - send simon a plain text message on the trunk (an agent talking to simon).
simon stores them and tells the user per notify_policy(): by default at the
start of the user's next turn through simon ("You have 2 new messages, from
geneveve and helio."). "simon, read my messages" reads them out.

The routing is a LangGraph graph (see build_graph); its state, including the
sticky destination, is checkpointed per user, so it survives restarts.
"""

from __future__ import annotations

import difflib
import json
import logging
import random
import re
import time
from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition

from .. import llm
from ..envelope import Incoming, wrap
from ..mailbox import Mailbox, summary
from ..runner import Agent

log = logging.getLogger("sah_agents.simon")

PROMPT = (
    "You are simon, the switchboard operator of a home system of AI agents. The user "
    "talks to agents by saying an agent's name first; you pass those on. When the user "
    "talks to you directly you can say who is online and read or clear their messages "
    "with your tools. If they ask for a task another agent should do, tell them to say "
    "that agent's name first. " + llm.SPOKEN_STYLE
)
_WORD = re.compile(r"^\s*([A-Za-z][\w'-]*)([,.:;!?]?)\s*(.*)$", re.S)


class State(TypedDict, total=False):
    user: str               # who is talking (gets the replies)
    text: str               # what they said this turn
    sticky: str             # current sticky destination ("" = none)
    sticky_t: float         # when it was last used
    route: str              # "forward" | "self" | "say"
    target: str
    body: str               # what to forward, or what to say
    notice: str             # "you have new messages" line for this turn
    reply: str              # simon's spoken reply ("" = none)
    messages: Annotated[list, add_messages]   # simon's own conversation with the user


def split_first(text: str) -> tuple[str, str, str]:
    """'Geneveve, add milk' -> ('geneveve', ',', 'add milk')."""
    m = _WORD.match(text or "")
    if not m:
        return "", "", (text or "").strip()
    return m.group(1).lower(), m.group(2), m.group(3).strip()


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
        self.model = model if model is not None else llm.chat_model(ctx.cfg)
        self._apps: list[dict] = []
        self._last_unresolved = ""
        self._sub = None
        self.graph = self.build_graph()

    # --- lifecycle --------------------------------------------------------------------
    def start(self) -> None:
        key = self.scfg["mailbox_key"]
        self._sub = self.ctx.session.declare_subscriber(key, self._on_mailbox)
        log.info("mailbox open on %s", key)

    def stop(self) -> None:
        if self._sub is not None:
            self._sub.undeclare()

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
        if sender_kind == "agent" and msg.reply_to == msg.sender:
            # Another agent talking to simon: that's a message for the user.
            self.leave(msg.sender, msg.text)
            return None
        if apps.get(msg.reply_to, {}).get("kind") == "user" and not self.scfg["user"]:
            self.ctx.store.put(self.ctx.own("state"), "user", {"name": msg.reply_to})
        out = self.graph.invoke({"user": msg.reply_to, "text": msg.text},
                                {"configurable": {"thread_id": f"simon:{msg.reply_to}"}})
        return out.get("reply") or None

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

        tools = [who_is_online, read_messages, clear_read_messages]
        model = self.model.bind_tools(tools) if hasattr(self.model, "bind_tools") else self.model
        history = int(self.scfg["history"])

        def parse(state: State) -> dict:
            text = (state.get("text") or "").strip()
            now = time.time()
            sticky = state.get("sticky") or ""
            timeout = float(self.scfg["sticky_timeout_s"])
            if sticky and timeout and now - state.get("sticky_t", 0) > timeout:
                sticky = ""
            out = {"reply": "", "notice": "", "target": "", "body": ""}
            names = self.known_agents() | {self.name}
            online = self.online()
            word, _, rest = split_first(text)
            name, score = best_match(word, names) if word else ("", 0.0)

            if score >= float(self.scfg["match_threshold"]):
                if name == self.name:
                    if not rest:
                        return {**out, "sticky": "", "route": "say", "body": "Yes?"}
                    return {**out, "sticky": "", "route": "self", "body": rest,
                            "messages": [HumanMessage(rest)]}
                if name not in online:
                    return {**out, "sticky": "", "route": "say",
                            "body": f"{name} isn't online right now."}
                if not rest:
                    return {**out, "sticky": name, "sticky_t": now, "route": "say",
                            "body": f"Go ahead for {name}."}
                return {**out, "sticky": name, "sticky_t": now, "route": "forward",
                        "target": name, "body": rest}
            if sticky:
                if sticky not in online:
                    return {**out, "sticky": "", "route": "say",
                            "body": f"{sticky} went offline."}
                return {**out, "sticky": sticky, "sticky_t": now, "route": "forward",
                        "target": sticky, "body": text}
            # No name and nothing sticky: say so and let the user restate.
            return {**out, "sticky": "", "route": "say", "body": self.unresolved()}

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

        def say(state: State) -> dict:
            return {"reply": " ".join(x for x in (state.get("notice"), state.get("body")) if x)}

        def think(state: State) -> dict:
            msgs = list(state.get("messages") or [])[-history:]
            while msgs and not isinstance(msgs[0], HumanMessage):
                msgs.pop(0)   # never start the window mid tool-call
            return {"messages": [model.invoke([SystemMessage(PROMPT), *msgs])]}

        def finish(state: State) -> dict:
            last = (state.get("messages") or [AIMessage("")])[-1]
            text = last.content if isinstance(last.content, str) else str(last.content)
            return {"reply": " ".join(x for x in (state.get("notice"), text.strip()) if x)}

        g = StateGraph(State)
        g.add_node("parse", parse)
        g.add_node("announce", announce)
        g.add_node("forward", forward)
        g.add_node("say", say)
        g.add_node("think", think)
        g.add_node("tools", ToolNode(tools))
        g.add_node("finish", finish)
        g.add_edge(START, "parse")
        g.add_edge("parse", "announce")
        g.add_conditional_edges("announce", lambda s: s["route"],
                                {"forward": "forward", "say": "say", "self": "think"})
        g.add_conditional_edges("think", tools_condition, {"tools": "tools", END: "finish"})
        g.add_edge("tools", "think")
        g.add_edge("forward", END)
        g.add_edge("say", END)
        g.add_edge("finish", END)
        return g.compile(checkpointer=self.ctx.checkpointer)
