"""The local model, shared by every agent (one Ollama model, different prompts and tools).

Lanes. Ollama runs ollama.num_parallel requests at once (2 by default). Agents
in the "background" lane take a turn-wide lock before each LLM call, so at most
one background call runs at a time across every agent process; the other slot
stays free for "interactive" agents, which never wait on the lock. Long jobs
should therefore be many short calls (one per article, not one per briefing):
the lock is released between calls.

The lock is a Postgres advisory lock on the store database (works across
processes), or a thread lock when db.store is "memory".
"""

from __future__ import annotations

import contextlib
import threading

BACKGROUND_LOCK_KEY = 0x5A4A_0001       # pg_advisory_lock key for the background lane
_memory_lock = threading.Lock()


def chat_model(cfg: dict):
    from langchain_ollama import ChatOllama

    o = cfg["ollama"]
    return ChatOllama(model=o["model"], base_url=o["base_url"], temperature=o["temperature"],
                      num_ctx=o["num_ctx"], reasoning=o["reasoning"], keep_alive=o["keep_alive"])


def lane_gate(cfg: dict, lane: str):
    """A context-manager factory: enter before an LLM call, leave after it."""
    if lane != "background":
        return contextlib.nullcontext
    if cfg["db"]["store"] == "memory":
        return lambda: _memory_lock

    from . import db

    pool = db.pool(cfg, cfg["db"]["store"])

    @contextlib.contextmanager
    def gate():
        with pool.connection() as conn:
            conn.execute("select pg_advisory_lock(%s)", (BACKGROUND_LOCK_KEY,))
            try:
                yield
            finally:
                conn.execute("select pg_advisory_unlock(%s)", (BACKGROUND_LOCK_KEY,))
    return gate


class Gated:
    """Wraps a chat model so every invoke() runs inside the lane's gate."""

    def __init__(self, model, gate) -> None:
        self.model, self.gate = model, gate

    def bind_tools(self, tools, **kwargs) -> "Gated":
        return Gated(self.model.bind_tools(tools, **kwargs), self.gate)

    def invoke(self, *args, **kwargs):
        with self.gate():
            return self.model.invoke(*args, **kwargs)

    def stream(self, *args, **kwargs):
        """Chunks as the model writes them; the lane gate is held for the whole call.
        A model without stream() yields its whole answer as one chunk."""
        with self.gate():
            if hasattr(self.model, "stream"):
                yield from self.model.stream(*args, **kwargs)
            else:
                yield self.model.invoke(*args, **kwargs)


def check(cfg: dict) -> tuple[bool, str]:
    """Is Ollama up, and is the configured model pulled?"""
    import json
    import urllib.request

    o = cfg["ollama"]
    try:
        with urllib.request.urlopen(o["base_url"].rstrip("/") + "/api/tags", timeout=5) as r:
            names = {m["name"] for m in json.load(r).get("models", [])}
    except Exception as exc:  # noqa: BLE001
        return False, f"Ollama not reachable at {o['base_url']}: {exc}"
    want = o["model"] if ":" in o["model"] else o["model"] + ":latest"
    if want not in names:
        return False, f"model {o['model']} not pulled (ollama pull {o['model']})"
    # If it's loaded, make sure it's on the GPU (a sandbox that hides the GPU
    # devices makes Ollama fall back to the CPU without an error).
    try:
        with urllib.request.urlopen(o["base_url"].rstrip("/") + "/api/ps", timeout=5) as r:
            loaded = {m["name"]: m for m in json.load(r).get("models", [])}
    except Exception:  # noqa: BLE001
        loaded = {}
    m = loaded.get(want)
    if m is None:
        return True, f"{o['model']} pulled (not loaded; GPU use shows once it runs)"
    size, vram = m.get("size", 0), m.get("size_vram", 0)
    if not vram:
        return False, f"{o['model']} is running on the CPU, not the GPU (check the GPU devices)"
    return True, f"{o['model']} loaded, {100 * vram // max(size, 1)}% on GPU"
