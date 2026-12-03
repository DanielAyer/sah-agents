"""Configuration: defaults, load, save, and dotted-key get/set.

TOML at ~/.config/sah-agents/config.toml (or $SAH_AGENTS_CONFIG). Every key
has a default, so the file only needs what you change:

    sah-agents config set zenoh.connect tcp/nidavellir:7447
    sah-agents config set db.connections.nidavellir postgresql://dan@nidavellir/dan
"""

from __future__ import annotations

import copy
import json
import os
import tomllib
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "zenoh": {
        # Same shape as SaH's [zenoh] table: the router SaH runs on.
        "mode": "client",
        "connect": ["tcp/nidavellir:7447"],
        "tls": {"enabled": False, "root_ca": "", "cert": "", "key": ""},
    },
    "sah": {
        # SaH's service.prefix: trunk keys start with <prefix>/stt-tts
        "prefix": "sah",
        # Seconds between checks that this agent is still in SaH's directory
        # (SaH forgets everyone when it restarts; the runner re-registers).
        "recheck_s": 15,
    },
    "ollama": {
        "base_url": "http://localhost:11434",
        "model": "qwen3:14b",
        "temperature": 0.2,
        "num_ctx": 8192,
        # Thinking mode off: replies are spoken, so latency matters more.
        "reasoning": False,
        # Keep the model loaded between turns.
        "keep_alive": "30m",
    },
    "db": {
        # Which connection holds the LangGraph store and checkpoints.
        # "memory" keeps everything in RAM (tests; lost on restart).
        "store": "local",
        # Named Postgres connections (libpq URIs). Agents reach any of these
        # through ctx.db("<name>"). Empty means not configured.
        "connections": {
            "local": "postgresql:///sah_agents",
            "nidavellir": "",
        },
    },
    "simon": {
        # A spoken first word matching an agent's name this closely addresses it (0-1).
        "match_threshold": 0.85,
        # Said (one at random) when an utterance names no agent and nothing is sticky.
        # Edit with: sah-agents config add|remove simon.unresolved_replies "..."
        "unresolved_replies": [
            "I'm not sure who that's for.",
            "Who's that for?",
            "Sorry, who was that for?",
            "Start with a name, please.",
        ],
        # Forget the sticky destination after this many idle seconds (0 = never).
        "sticky_timeout_s": 300,
        # Zenoh key where any agent or script can leave a message for the user.
        "mailbox_key": "sah-agents/simon/mailbox",
        # The user's app name on SaH. Empty = learn it from whoever talks to simon.
        "user": "",
        # When to tell the user about new messages (see simon.notify_policy):
        #   "next_turn"  at the start of the user's next turn through simon
        #   "immediate"  also ping the user right away if their app is online
        "notify": "next_turn",
        # Messages kept in the LLM's context window per conversation.
        "history": 12,
    },
}


def defaults() -> dict[str, Any]:
    return copy.deepcopy(DEFAULTS)


def config_path() -> Path:
    override = os.environ.get("SAH_AGENTS_CONFIG")
    if override:
        return Path(override)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "sah-agents" / "config.toml"


def _merge(base: dict, override: dict) -> dict:
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def _user_values(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open("rb") as f:
        return tomllib.load(f)


def load(path: Path | None = None) -> dict[str, Any]:
    return _merge(defaults(), _user_values(path or config_path()))


def get(cfg: dict, dotted: str) -> Any:
    node: Any = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            raise KeyError(dotted)
        node = node[part]
    return node


def _parse(raw: str, current: Any) -> Any:
    if isinstance(current, bool):
        if raw.lower() in ("true", "1", "yes", "on"):
            return True
        if raw.lower() in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"expected true/false, got {raw!r}")
    if isinstance(current, int):
        return int(raw)
    if isinstance(current, float):
        return float(raw)
    if isinstance(current, list):
        return [p.strip() for p in raw.split(",") if p.strip()]
    return raw


def set_value(dotted: str, raw: str, path: Path | None = None) -> Any:
    """Set one key in the user file (not the defaults) and return the parsed value."""
    path = path or config_path()
    current = get(load(path), dotted)   # KeyError for unknown keys
    value = _parse(raw, current)
    user = _user_values(path)
    node = user
    parts = dotted.split(".")
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_dump_toml(user))
    return value


def edit_list(dotted: str, item: str, add: bool, path: Path | None = None) -> list:
    """Add or remove one item of a list setting (items may contain commas)."""
    path = path or config_path()
    current = get(load(path), dotted)
    if not isinstance(current, list):
        raise ValueError(f"{dotted} is not a list")
    items = list(current)
    if add:
        if item not in items:
            items.append(item)
    elif item in items:
        items.remove(item)
    else:
        raise ValueError(f"{item!r} is not in {dotted}")
    user = _user_values(path)
    node = user
    parts = dotted.split(".")
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = items
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_dump_toml(user))
    return items


def _dump_toml(data: dict, prefix: str = "") -> str:
    scalars, tables = [], []
    for k, v in data.items():
        (tables if isinstance(v, dict) else scalars).append((k, v))
    out = []
    if prefix and scalars:
        out.append(f"[{prefix}]")
    out += [f"{k} = {json.dumps(v)}" for k, v in scalars]
    if out:
        out.append("")
    for k, v in tables:
        out.append(_dump_toml(v, f"{prefix}.{k}" if prefix else k))
    return "\n".join(out)


def sah_cfg(cfg: dict) -> dict:
    """The dict SaH's own zenoh_session.open_session() expects."""
    return {"zenoh": cfg["zenoh"], "service": {"prefix": cfg["sah"]["prefix"]}}
