"""Messages left for the user, kept in the LangGraph store.

Each message is one store item in a namespace (simon uses ("agent", "simon", "mailbox")):

    {"from": "cal", "text": "...", "urgent": false, "t": 1764720000.0,
     "announced": false, "read": false}

announced: the user has been told it arrived.  read: it has been read out.
"""

from __future__ import annotations

import time
import uuid


class Mailbox:
    def __init__(self, store, namespace: tuple[str, ...]) -> None:
        self.store, self.ns = store, namespace

    def add(self, sender: str, text: str, urgent: bool = False, **extra) -> dict:
        item = {"id": uuid.uuid4().hex[:12], "from": sender, "text": text, "urgent": bool(urgent),
                "t": time.time(), "announced": False, "read": False, **extra}
        self.store.put(self.ns, item["id"], {k: v for k, v in item.items() if k != "id"})
        return item

    def items(self, *, unread: bool = False, unannounced: bool = False) -> list[dict]:
        out = []
        offset = 0
        while True:
            page = self.store.search(self.ns, limit=100, offset=offset)
            for it in page:
                v = dict(it.value, id=it.key)
                if unread and v.get("read"):
                    continue
                if unannounced and v.get("announced"):
                    continue
                out.append(v)
            if len(page) < 100:
                break
            offset += 100
        return sorted(out, key=lambda v: v.get("t", 0))

    def mark(self, items: list[dict], **fields) -> None:
        for v in items:
            value = {k: x for k, x in v.items() if k != "id"}
            value.update(fields)
            self.store.put(self.ns, v["id"], value)

    def delete(self, items: list[dict]) -> int:
        for v in items:
            self.store.delete(self.ns, v["id"])
        return len(items)


def summary(items: list[dict]) -> str:
    """'You have 2 new messages, from cal and printer.'"""
    if not items:
        return ""
    senders = list(dict.fromkeys(v["from"] for v in items))
    who = senders[0] if len(senders) == 1 else ", ".join(senders[:-1]) + " and " + senders[-1]
    if len(items) == 1:
        return f"You have a new message from {who}."
    return f"You have {len(items)} new messages, from {who}."
