"""Starting and stopping everything local, on demand.

    sah-agents            a session: start it all, follow the logs, stop it all on
                          Ctrl-C or when the terminal closes
    sah-agents up         start it all and return
    sah-agents down       stop it all
    sah-agents status     what's running

"Everything local" is, in start order: the agent firewall (if service.firewall),
Ollama (if it's the model server and runs on this machine), the agents' Postgres
(service.db_unit), and each agent in
service.agents, then service.extra_units (e.g. the at_home web hub). With service.autostart = false (on demand) none of them start at
boot. The installer lets your user start and stop exactly these units without
sudo (a polkit rule); without that rule the commands fall back to sudo.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from urllib.parse import urlparse

FIREWALL = "sah-agents-firewall.service"
OLLAMA = "ollama.service"


def systemctl() -> str:
    return os.environ.get("SAH_AGENTS_SYSTEMCTL", "systemctl")


def _unit_exists(unit: str) -> bool:
    """Is the unit installed? Ask systemd whether it loads: works for instances of
    templates (postgresql@18-agents.service) and for any user, unlike searching unit files."""
    r = subprocess.run([systemctl(), "show", "-p", "LoadState", "--value", unit],
                       capture_output=True, text=True)
    return r.stdout.strip() == "loaded"


def units(cfg: dict) -> list[str]:
    """Everything local, in start order."""
    from .service import enabled_agents

    out = []
    if cfg["service"]["firewall"] and _unit_exists(FIREWALL):
        out.append(FIREWALL)
    host = urlparse(cfg["ollama"]["base_url"]).hostname
    if (cfg["llm"]["provider"] == "ollama" and host in ("localhost", "127.0.0.1", "::1")
            and _unit_exists(OLLAMA)):
        out.append(OLLAMA)
    db_unit = cfg["service"].get("db_unit", "")
    if db_unit and _unit_exists(db_unit):
        out.append(db_unit)                     # the agents' Postgres, before the agents
    out += [f"sah-agent@{a}.service" for a in enabled_agents(cfg)]
    out += [u for u in cfg["service"].get("extra_units", []) if _unit_exists(u)]
    keep = set(os.environ.get("SAH_AGENTS_KEEP", "").split())     # e.g. the hub stopping the rest
    return [u for u in out if u not in keep]


APPLY = "/usr/local/sbin/sah-agents-apply"


def apply(cfg: dict) -> int:
    """Write units and firewall from the config and restart what's running (root helper).

    Checks the config here first, so a mistake is reported without asking for root."""
    from .validate import validate
    validate(cfg)
    from .agents import defined
    defined(cfg)
    helper = os.environ.get("SAH_AGENTS_APPLY", APPLY)
    if not os.path.exists(helper):
        print(f"{helper} isn't installed: run ./install.sh --service first.", file=sys.stderr)
        return 1
    if os.geteuid() == 0:
        return subprocess.run([helper]).returncode
    pkexec = shutil.which("pkexec")
    if pkexec:
        r = subprocess.run([pkexec, helper])
        if r.returncode not in (126, 127):          # 126/127: not authorized / dismissed
            return r.returncode
    return subprocess.run(["sudo", helper]).returncode


def _ctl(verb: str, unit_list: list[str]) -> int:
    """systemctl VERB units, as you (polkit rule) or, failing that, with sudo."""
    if not unit_list:
        return 0
    cmd = [systemctl(), verb, *unit_list]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 and ("denied" in r.stderr.lower() or "authentication" in r.stderr.lower()
                              or "interactive" in r.stderr.lower()):
        r = subprocess.run(["sudo", *cmd])
    elif r.returncode != 0:
        sys.stderr.write(r.stderr)
    return r.returncode


def active(unit_list: list[str]) -> dict[str, str]:
    r = subprocess.run([systemctl(), "is-active", *unit_list], capture_output=True, text=True)
    states = r.stdout.split()
    return dict(zip(unit_list, states + ["unknown"] * (len(unit_list) - len(states))))


def up(cfg: dict) -> int:
    us = units(cfg)
    db_unit = cfg["service"].get("db_unit", "")
    if db_unit and db_unit not in us:
        print(f"MISSING {db_unit}: the agents' Postgres isn't installed (install.sh --service)",
              file=sys.stderr)
    rc = _ctl("start", us)
    for u, s in active(us).items():
        print(f"{'up  ' if s == 'active' else s[:4]:4} {u}")
        if s == "failed":
            print(f"     why: journalctl -u {u} -n 20", file=sys.stderr)
            rc = rc or 1
    return rc


def down(cfg: dict) -> int:
    # Agents first, then the model server, then the firewall (the reverse of start).
    us = list(reversed(units(cfg)))
    running = [u for u, s in active(us).items() if s in ("active", "activating", "reloading")]
    rc = _ctl("stop", running)
    for u in us:
        print(f"down {u}")
    return rc


def status(cfg: dict, as_json: bool = False) -> int:
    us = units(cfg)
    states = active(us)
    if as_json:
        import json
        print(json.dumps(states))
        return 0
    for u in us:
        print(f"{states[u]:12} {u}")
    return 0 if all(s == "active" for s in states.values()) else 3


def session(cfg: dict) -> int:
    """Up, follow the logs, down when the session ends (Ctrl-C, terminal closed, TERM)."""
    rc = up(cfg)
    if rc != 0:
        print("Some units didn't start; stopping everything again.")
        down(cfg)
        return rc
    us = units(cfg)
    print("\nRunning. Ctrl-C (or closing this terminal) stops everything.\n")
    follow = None
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True
        if follow and follow.poll() is None:
            follow.terminate()

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    try:
        if shutil.which("journalctl") and not os.environ.get("SAH_AGENTS_NO_FOLLOW"):
            args = ["journalctl", "-f", "-n", "0", "-o", "short"]
            for u in us:
                args += ["-u", u]
            follow = subprocess.Popen(args, start_new_session=True)   # our signals, not its
            while not stopping and follow.poll() is None:
                time.sleep(0.3)
        else:
            while not stopping:
                time.sleep(0.3)
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)     # don't interrupt the shutdown
        print("\nStopping...")
        down(cfg)
    return 0
