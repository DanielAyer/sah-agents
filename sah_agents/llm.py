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


def api_key(cfg: dict) -> str:
    path = cfg["llm"]["api_key_file"]
    if not path:
        return ""
    with open(path) as f:
        return f.read().strip()


def endpoint(cfg: dict) -> str:
    """The URL agents send model requests to."""
    if cfg["llm"]["provider"] == "openai":
        return cfg["llm"]["base_url"]
    return cfg["ollama"]["base_url"]


def chat_model(cfg: dict):
    if cfg["llm"]["provider"] == "openai":
        from langchain_openai import ChatOpenAI

        l = cfg["llm"]
        if not l["base_url"] or not l["model"]:
            raise RuntimeError("llm.provider is openai: set llm.base_url and llm.model")
        return ChatOpenAI(base_url=l["base_url"], model=l["model"],
                          api_key=api_key(cfg) or "none",
                          temperature=cfg["ollama"]["temperature"])
    if cfg["llm"]["provider"] != "ollama":
        raise RuntimeError(f"llm.provider must be ollama or openai, not {cfg['llm']['provider']!r}")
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
    """Is the model server up, and does it have the configured model?"""
    import json
    import urllib.request

    if cfg["llm"]["provider"] == "openai":
        l = cfg["llm"]
        req = urllib.request.Request(l["base_url"].rstrip("/") + "/models")
        try:
            key = api_key(cfg)
        except OSError as exc:
            return False, f"can't read llm.api_key_file: {exc}"
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                ids = {m.get("id") for m in json.load(r).get("data", [])}
        except Exception as exc:  # noqa: BLE001
            return False, f"{l['base_url']} not reachable: {exc}"
        if ids and l["model"] not in ids:
            return False, f"{l['model']} isn't offered by {l['base_url']}"
        return True, f"{l['model']} at {l['base_url']}"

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
