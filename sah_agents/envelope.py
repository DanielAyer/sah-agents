"""What one agent puts in a text payload when it passes work to another.

SaH relays text between text apps untouched but only carries from/to, so
"who should hear the answer" rides inside the payload:

    {"envelope": "sah-agents/1", "reply_to": "phone", "via": "simon", "text": "add milk to my list"}

An agent replies straight to reply_to, so the answer comes from the agent that
did the work (its name shows on the phone, and later its own voice). A plain
text payload (someone picked the agent directly) is a normal message whose
reply goes back to the sender.

A claim (kind "claim") is an interrupt: an agent tells simon "route this user's
next utterance to me, once". See AgentContext.interrupt().
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

TAG = "sah-agents/1"


@dataclass
class Incoming:
    sender: str        # who published it on the trunk
    reply_to: str      # who should hear the answer
    text: str
    via: str = ""      # the agent that forwarded it, if any
    kind: str = ""     # "" for a normal message, "claim" for an interrupt claim
    meta: dict = field(default_factory=dict)   # SaH metadata passed through (e.g. spool)


def wrap(text: str, reply_to: str, via: str) -> str:
    return json.dumps({"envelope": TAG, "reply_to": reply_to, "via": via, "text": text})


def claim(user: str, agent: str) -> str:
    """Ask the router to send `user`'s next utterance to `agent`, once."""
    return json.dumps({"envelope": TAG, "kind": "claim", "reply_to": user, "via": agent, "text": ""})


def unwrap(sender: str, raw: str) -> Incoming:
    if raw.startswith("{"):
        try:
            d = json.loads(raw)
        except ValueError:
            d = None
        if isinstance(d, dict) and d.get("envelope") == TAG and d.get("reply_to"):
            return Incoming(sender, str(d["reply_to"]), str(d.get("text", "")),
                            str(d.get("via", "")), str(d.get("kind", "")))
    return Incoming(sender, sender, raw)
