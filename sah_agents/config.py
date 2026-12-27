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
    "user": {
        # Your name (the installer asks). The release phrase is "<name> out".
        "name": "",
    },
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
    "llm": {
        # "ollama": the [ollama] settings below (installed locally, or another machine's).
        # "openai": any OpenAI-compatible server or API (llama.cpp server, vLLM,
        #           LM Studio, OpenAI, ...): base_url, model, and a key file if needed.
        "provider": "ollama",
        "base_url": "",
        "model": "",
        # File holding the API key (one line). Keep it readable by the service user
        # only; the key never goes in this config.
        "api_key_file": "",
    },
    "ollama": {
        "base_url": "http://localhost:11434",
        # One model for every agent; two requests at a time (num_parallel) so a short
        # task never waits behind a long one. qwen3:8b x 2 slots ~ 9 GB of the 16 GB GPU.
        "model": "qwen3:8b",
        "temperature": 0.2,
        "num_ctx": 8192,
        # Thinking mode off: replies are spoken, so latency matters more.
        "reasoning": False,
        # Keep the model loaded between turns.
        "keep_alive": "30m",
        # Server settings, written into Ollama's systemd drop-in by install.sh --service.
        "num_parallel": 2,
        "max_loaded_models": 1,
        # Hardening for ollama.service (install.sh --service). It already runs as the
        # `ollama` user; this confines it to its own directory and the GPU devices.
        "harden": True,
        # The ollama user's home; models live in <home>/.ollama. Its only writable place.
        "home": "/usr/share/ollama",
        # The systemd outer bound for Ollama. With service.firewall on (the default),
        # Ollama is loopback-only anyway and `sah-agents ollama pull` opens 443 just
        # for the pull, so leave this at "internet" or pulls can't get out at all.
        # "internet": public addresses + localhost, no LAN.  "local": localhost only.
        "network": "internet",
    },
    "service": {
        # Where install.sh --service puts things (outside /home: services can't see it).
        "user": "sah-agents",
        "app_dir": "/opt/sah-agents",
        "config": "/etc/sah-agents/config.toml",
        # The pool: agents.slice holds Ollama and every agent. Together they never
        # exceed this. CPUs 0-5 (three P-cores) are left to you.
        "pool_cpus": "6-19",
        "pool_cpu_quota": "1000%",      # 10 cores' worth of time
        "pool_memory_max": "24G",
        # Inside the pool: Ollama on P-cores 6-11, agents on E-cores 12-19.
        # Weights split CPU time between the two only when both want more.
        "llm_cpus": "6-11",
        "llm_weight": 100,
        "agent_cpus": "12-19",
        "agent_weight": 100,
        # Per-agent outbound firewall (nftables, by cgroup). See sah_agents/firewall.py.
        "firewall": True,
        # Agents that get a service (the others are installed but not started).
        "agents": ["simon"],
        # Agents defined as role + tool packs (TOML files). "" = "agents.d" next to the config.
        "agents_dir": "",
        # Files you hand to agents (CSV data, schema files): you write, agents read.
        "inbox": "/srv/agents-at-home/inbox",
        # Other units started and stopped with the agents (e.g. the at_home web hub).
        "extra_units": [],
        # The agents' Postgres cluster's unit, e.g. "postgresql@16-agents.service"
        # (set by install.sh --service; started before the agents, on demand).
        "db_unit": "",
        # false (on demand): nothing starts at boot; `sah-agents` starts the agents,
        # Ollama and the firewall, and stops them when you end the session.
        # true: they start at boot and keep running.
        "autostart": False,
        "firewall_file": "/etc/sah-agents/firewall.nft",
    },
    # Per-agent profile: every key falls back to [agent_defaults].
    #   network  "local"     localhost + the Zenoh router(s) in zenoh.connect
    #            "lan"       local + the hosts in allow
    #            "internet"  lan + public addresses (the rest of the LAN stays blocked)
    #   allow    LAN hostnames or IPs this agent may reach (resolved at install time)
    #   memory   hard memory cap (MemoryMax)
    #   cpu      CPU ceiling (CPUQuota, e.g. "200%"); "" = may use the whole agent pool
    #   weight   CPU priority under contention (CPUWeight, default 100)
    #   lane     "interactive" or "background": background LLM calls run one at a
    #            time across all agents, so one Ollama slot is always free for you
    #   interrupt  may break in with a one-line question (true/false)
    #   connect  extra host:port entries the firewall lets it reach
    "agent_defaults": {
        "network": "local",
        "allow": [],
        "memory": "1G",
        "cpu": "",
        "weight": 100,
        "lane": "interactive",
        # May break in with a one-line question while you're sticky with another
        # agent (AgentContext.interrupt). Your next utterance goes to it, once.
        "interrupt": False,
        # Extra places it may connect to (firewall): "host:port" or "host:port/udp".
        "connect": [],
        # Ports open to public addresses when network = "internet".
        "internet_ports": [80, 443],
        # Send the final answer sentence by sentence as the model writes it, so the
        # first sentence plays while the rest is still being generated.
        "stream_replies": True,
    },
    "cal": {
        # Named connection holding the primary calendar (Postgres on nidavellir).
        "db": "nidavellir",
        # Schema for cal's tables (<schema>.events); created on first start.
        "schema": "calendar",
        # Dates (with weekdays) shown to cal each turn, so "next Tuesday" resolves right.
        "strip_days": 14,
        # Messages kept in cal's context window per conversation.
        "history": 16,
    },
    "guide": {
        # Where morals.md, user_guidelines.md and defaults.md live.
        # "" = a "guide" folder next to the config file in use.
        "dir": "",
        # Time zone for the date and time every agent is told ("" = the system's).
        "timezone": "",
    },
    "agents": {
        "simon": {"network": "lan", "allow": ["nidavellir"], "weight": 200},
        "cal": {"network": "lan", "allow": ["nidavellir"]},
    },
    "db": {
        # Which connection holds the LangGraph store and checkpoints.
        # "memory" keeps everything in RAM (tests; lost on restart).
        "store": "agents",
        # Named Postgres connections (libpq URIs). Agents reach any of these
        # through ctx.db("<name>"). Empty means not configured. A connection with
        # no user logs in as the agent itself (PGUSER is the agent's name).
        "connections": {
            # The agents' own Postgres (install.sh --service creates it): one role per
            # agent, all in the group role "agents", which owns everything they make.
            "agents": "host=127.0.0.1 port=5433 dbname=agents",
            "local": "",                       # e.g. a database elsewhere (DN installs)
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
        # Release the sticky target after this many idle seconds (0 = never).
        "sticky_timeout_s": 300,
        # Said anywhere in an utterance, this releases the sticky target.
        # "" = "<user.name> out" (or "user out" if no name is set).
        "release_phrase": "",
        # An interrupt claim nobody answers lapses after this many seconds.
        "interrupt_timeout_s": 120,
        # A word right before the release phrase (or first in an utterance) that makes
        # what follows plain text. STT may spell "sic" as "sick": test before adding it.
        "literal_words": ["sic"],
        # Played to an audio app (the phone) on release: "chirp" (the bundled
        # sah_agents/assets/chirp.wav), "sweep" (generated), a path to a WAV
        # (mono, 16 kHz, 16-bit), or "" for nothing.
        "release_sound": "chirp",
        # Sent to a text app on release ("" = nothing).
        "release_text": "",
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
        # Greeting: when your phone connects after this long away, simon says "Hello <name>"
        # and sums up what's waiting (messages for you, memos you recorded).
        "greet_after_s": 300,
        # Wait this long after you connect (or the last memo arrives) before greeting, so the
        # phone's queued memos are in first.
        "greet_delay_s": 5,
        # How often simon checks who is connected.
        "presence_poll_s": 5,
    },
}


def defaults() -> dict[str, Any]:
    return copy.deepcopy(DEFAULTS)


SERVICE_CONFIG = Path("/etc/sah-agents/config.toml")


def config_path() -> Path:
    """$SAH_AGENTS_CONFIG, else the services' file if installed, else your own."""
    override = os.environ.get("SAH_AGENTS_CONFIG")
    if override:
        return Path(override)
    if SERVICE_CONFIG.exists():
        return SERVICE_CONFIG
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
        items = [p.strip() for p in raw.split(",") if p.strip()]
        if current and all(isinstance(c, int) and not isinstance(c, bool) for c in current):
            return [int(i) for i in items]
        return items
    return raw


def _template_for(cfg: dict, dotted: str) -> Any:
    """The current value of a key, or for keys you may add (a new database
    connection, a new agent profile setting) the value that sets its type."""
    try:
        return get(cfg, dotted)
    except KeyError:
        parts = dotted.split(".")
        if parts[:2] == ["db", "connections"] and len(parts) == 3:
            return ""                                      # any connection name
        if parts[0] == "agents" and len(parts) == 3 and parts[2] in cfg["agent_defaults"]:
            return cfg["agent_defaults"][parts[2]]         # any agent's profile key
        raise


def set_value(dotted: str, raw: str, path: Path | None = None) -> Any:
    """Set one key in the user file (not the defaults) and return the parsed value."""
    path = path or config_path()
    current = _template_for(load(path), dotted)   # KeyError for unknown keys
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
    current = _template_for(load(path), dotted)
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


def release_phrase(cfg: dict) -> str:
    return cfg["simon"]["release_phrase"] or f"{cfg['user']['name'] or 'user'} out"


def agent_profile(cfg: dict, name: str) -> dict:
    """[agent_defaults] overlaid with [agents.<name>]."""
    profile = copy.deepcopy(cfg["agent_defaults"])
    profile.update(cfg.get("agents", {}).get(name, {}))
    if profile["network"] not in ("local", "lan", "internet"):
        raise ValueError(f"agents.{name}.network must be local, lan or internet")
    if profile["lane"] not in ("interactive", "background"):
        raise ValueError(f"agents.{name}.lane must be interactive or background")
    return profile


def sah_cfg(cfg: dict) -> dict:
    """The dict SaH's own zenoh_session.open_session() expects."""
    return {"zenoh": cfg["zenoh"], "service": {"prefix": cfg["sah"]["prefix"]}}
