"""The local model, shared by every agent (one Ollama model, different prompts and tools)."""

from __future__ import annotations

SPOKEN_STYLE = (
    "Your replies are spoken aloud. Answer in one to three short, plain sentences. "
    "No lists, markdown, emoji, code or URLs."
)


def chat_model(cfg: dict):
    from langchain_ollama import ChatOllama

    o = cfg["ollama"]
    return ChatOllama(model=o["model"], base_url=o["base_url"], temperature=o["temperature"],
                      num_ctx=o["num_ctx"], reasoning=o["reasoning"], keep_alive=o["keep_alive"])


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
    return True, f"{o['model']} ready"
