"""Strict checks on every setting that ends up in a systemd unit or firewall rule.

Units are written as root (install.sh --service, or the hub's apply helper), so
a value with a newline or an unexpected character could smuggle in a directive
that runs as root. Everything rendered must match a narrow pattern first.
"""

from __future__ import annotations

import re

PATTERNS = {
    "name": r"[a-z][a-z0-9-]{0,31}",                       # agent names
    "unit": r"[A-Za-z0-9@_.-]{1,80}\.(service|slice|target)",
    "user": r"[a-z_][a-z0-9_-]{0,31}",
    "path": r"/[A-Za-z0-9._/@-]{0,200}",
    "cpus": r"\d{1,4}(-\d{1,4})?(,\d{1,4}(-\d{1,4})?)*",
    "percent": r"\d{1,5}%",
    "bytes": r"\d{1,12}[KMGT]?",
    "duration": r"\d{1,6}[smhd]?",
    "host": r"[A-Za-z0-9]([A-Za-z0-9.-]{0,252})?|\[?[0-9A-Fa-f:.]{2,45}\]?",
    "hostport": r"([A-Za-z0-9][A-Za-z0-9.-]{0,252}|\[[0-9A-Fa-f:.]{2,45}\]):\d{1,5}(/(tcp|udp))?",
    "endpoint": r"(tcp|udp|tls|quic)/([A-Za-z0-9][A-Za-z0-9.-]{0,252}|\[[0-9A-Fa-f:.]{2,45}\]):\d{1,5}",
    "db_unit": r"postgresql@\d{1,3}-[a-z0-9_-]{1,40}\.service",
    "url": r"https?://[A-Za-z0-9.\[\]:_-]{1,260}(/[A-Za-z0-9._~/-]*)?",
}


RESERVED = {"agents", "postgres", "public"}     # Postgres roles: an agent's name is its role


def _check(kind: str, value, where: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(PATTERNS[kind], value):
        raise ValueError(f"{where} = {value!r} isn't a valid {kind}")


def _int(value, lo: int, hi: int, where: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ValueError(f"{where} = {value!r} must be a whole number {lo}-{hi}")


def validate(cfg: dict) -> None:
    """Raise ValueError naming the first bad setting."""
    from . import config as config_mod
    from .agents import names
    from .service import _host_of_dsn

    s = cfg["service"]
    _check("user", s["user"], "service.user")
    for k in ("app_dir", "config", "firewall_file", "inbox"):
        _check("path", s[k], f"service.{k}")
    for k in ("pool_cpus", "llm_cpus", "agent_cpus"):
        _check("cpus", s[k], f"service.{k}")
    _check("percent", s["pool_cpu_quota"], "service.pool_cpu_quota")
    _check("bytes", s["pool_memory_max"], "service.pool_memory_max")
    _int(s["llm_weight"], 1, 10000, "service.llm_weight")
    _int(s["agent_weight"], 1, 10000, "service.agent_weight")
    for u in s.get("extra_units", []):
        _check("unit", u, "service.extra_units")
    if s.get("db_unit"):
        _check("db_unit", s["db_unit"], "service.db_unit")

    o = cfg["ollama"]
    _check("url", o["base_url"], "ollama.base_url")
    _int(o["num_parallel"], 1, 16, "ollama.num_parallel")
    _int(o["max_loaded_models"], 1, 8, "ollama.max_loaded_models")
    _check("duration", str(o["keep_alive"]), "ollama.keep_alive")
    _check("path", o["home"], "ollama.home")
    if o["network"] not in ("local", "internet"):
        raise ValueError("ollama.network must be local or internet")
    if cfg["llm"]["provider"] == "openai":
        _check("url", cfg["llm"]["base_url"], "llm.base_url")

    for e in cfg["zenoh"]["connect"]:
        _check("endpoint", e, "zenoh.connect")
    for name, dsn in cfg["db"]["connections"].items():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
            raise ValueError(f"db.connections.{name}: bad connection name")
        if dsn and _host_of_dsn(dsn):
            _check("host", _host_of_dsn(dsn), f"db.connections.{name} host")

    known = names(cfg)
    for name in set(s["agents"]) | set(cfg.get("agents", {})):
        _check("name", name, "agent name")
        if name in RESERVED:
            raise ValueError(f"'{name}' can't be an agent name (it's a database role)")
    for name in s["agents"]:
        if name not in known:
            raise ValueError(f"service.agents names unknown agent {name!r}")
        p = config_mod.agent_profile(cfg, name)
        where = f"agents.{name}"
        _check("bytes", p["memory"], f"{where}.memory")
        if p["cpu"]:
            _check("percent", p["cpu"], f"{where}.cpu")
        _int(p["weight"], 1, 10000, f"{where}.weight")
        for h in p["allow"]:
            _check("host", h, f"{where}.allow")
        for c in p.get("connect", []):
            _check("hostport", c, f"{where}.connect")
        for port in p.get("internet_ports", []):
            _int(port, 1, 65535, f"{where}.internet_ports")
