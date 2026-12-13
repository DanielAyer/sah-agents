"""sah-agents command line.

    sah-agents                               start everything local, follow the logs,
                                             stop it all on Ctrl-C (or closing the terminal)
    sah-agents up | down | status            start, stop, or show everything local
    sah-agents run simon                     put one agent on the trunk in this terminal
    sah-agents list                          the agents this install knows
    sah-agents check                         Zenoh/SaH, Ollama and every database
    sah-agents message --from me "text"      leave the user a message (simon's mailbox)
    sah-agents service show|render DIR       the systemd units built from config
    sah-agents guide init|show AGENT|path    the shared guide (morals > user guidelines > defaults)
    sah-agents firewall show|render FILE     the per-agent outbound firewall (nftables)
    sah-agents ollama pull MODEL             open 443 for Ollama just for this pull (sudo)
    sah-agents config show|path|get KEY|set KEY VALUE
    sah-agents config add|remove KEY ITEM    edit a list, e.g. simon.unresolved_replies
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

from . import config as config_mod


def _cmd_run(cfg, args) -> int:
    """Run one agent. Any startup failure ends the process for certain (Zenoh keeps
    background threads alive otherwise), so systemd sees it and retries."""
    import os

    from .agents import load
    from .runner import Runner

    log = logging.getLogger("sah_agents")
    try:
        Runner(cfg, load(args.agent, cfg)).run_forever()
    except Exception as exc:  # noqa: BLE001
        log.error("%s could not start: %s", args.agent, exc)
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1)
    return 0


def _cmd_lifecycle(cfg, args) -> int:
    from . import lifecycle
    return {"session": lifecycle.session, "up": lifecycle.up, "down": lifecycle.down,
            "status": lambda c: lifecycle.status(c, getattr(args, "json", False)),
            "apply": lifecycle.apply}[args.cmd](cfg)


def _cmd_list(cfg, args) -> int:
    from .agents import load, names
    from .service import enabled_agents

    on = set(enabled_agents(cfg))
    if args.json:
        from .agents import BUILTIN, defined
        defs = defined(cfg)
        out = []
        for name in names(cfg):
            cls = load(name, cfg)
            out.append({"name": name, "enabled": name in on, "builtin": name in BUILTIN,
                        "description": cls.description, "role": getattr(cls, "ROLE", ""),
                        "definition": defs.get(name),
                        "profile": config_mod.agent_profile(cfg, name)})
        print(json.dumps(out, indent=2))
        return 0
    for name in names(cfg):
        print(f"{name:12} {'on ' if name in on else 'off'}  {load(name, cfg).description}")
    return 0


CHECK_HELPER = "/usr/local/sbin/sah-agents-check"


def _as_service_user(cfg) -> list[str] | None:
    """The command that re-runs `check` as the service user, if the services are
    installed and we're not already that user (or root)."""
    import os
    import pwd

    s = cfg["service"]
    py = f"{s['app_dir']}/venv/bin/python"
    if not (os.path.exists(s["config"]) and os.path.exists(py)) or os.geteuid() == 0:
        return None
    try:
        svc = pwd.getpwnam(s["user"])
    except KeyError:
        return None
    if os.geteuid() == svc.pw_uid:
        return None
    if os.path.exists(CHECK_HELPER):           # allowed for the admin user by sudoers, no password
        return ["sudo", "-n", "-u", s["user"], CHECK_HELPER]
    return ["sudo", "-u", s["user"], "env", f"SAH_AGENTS_CONFIG={s['config']}",
            f"PYTHONPATH={s['app_dir']}:{s['app_dir']}/vendor", f"HOME={svc.pw_dir}",
            py, "-m", "sah_agents", "check", "--as-me"]


def _cmd_check(cfg, args) -> int:
    from . import db, llm

    if not args.as_me:
        cmd = _as_service_user(cfg)
        if cmd:
            import subprocess
            print(f"(checking as the {cfg['service']['user']} service user; --as-me to check as you)")
            return subprocess.run(cmd).returncode

    import os
    if not os.environ.get("PGUSER") and cfg["service"]["agents"]:
        os.environ["PGUSER"] = cfg["service"]["agents"][0]     # log in to the agents' Postgres as an agent
    ok_all = True

    def show(label, ok, detail):
        nonlocal ok_all
        ok_all &= ok
        print(f"{'ok  ' if ok else 'FAIL'} {label:18} {detail}")

    try:
        from switchboard_at_home.client import directory
        from switchboard_at_home.zenoh_session import open_session
    except ImportError:
        show("switchboard-at-home", False, "code not found: run ./install.sh again")
    else:
        try:
            session = open_session(config_mod.sah_cfg(cfg))
            try:
                apps = directory(session, cfg["sah"]["prefix"])
                show("SaH", True, f"{len(apps)} app(s) registered: "
                     + (", ".join(a["name"] for a in apps) or "none"))
            except Exception as exc:  # noqa: BLE001
                show("SaH", False, str(exc))
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001
            show("Zenoh", False, str(exc))
    show("Ollama", *llm.check(cfg))
    for name, ok, detail in db.check(cfg):
        label = f"db {name}" + (" (store)" if name == cfg["db"]["store"] else "")
        show(label, ok or detail == "not configured" and name != cfg["db"]["store"], detail)
    return 0 if ok_all else 1


def _cmd_message(cfg, args) -> int:
    from switchboard_at_home.zenoh_session import open_session

    session = open_session(config_mod.sah_cfg(cfg))
    try:
        session.put(cfg["simon"]["mailbox_key"],
                    json.dumps({"from": args.sender, "text": " ".join(args.text),
                                "urgent": args.urgent}))
    finally:
        session.close()
    print("Left.")
    return 0


def _cmd_service(cfg, args) -> int:
    from . import service

    if args.action == "show":
        for rel, content in service.render(cfg).items():
            print(f"### /etc/systemd/system/{rel}\n{content}")
    else:
        if not args.dir:
            raise ValueError("service render needs a DIR")
        for rel in service.write(cfg, args.dir):
            print(rel)
    return 0


def _cmd_firewall(cfg, args) -> int:
    from . import firewall

    text = firewall.render(cfg)
    if args.action == "show":
        print(text, end="")
    else:
        if not args.file:
            raise ValueError("firewall render needs a FILE")
        with open(args.file, "w") as f:
            f.write(text)
    return 0


def _cmd_ollama(cfg, args) -> int:
    from . import firewall
    return firewall.ollama_pull(cfg, args.model, args.minutes)


def _cmd_guide(cfg, args) -> int:
    from . import guide

    if args.action == "path":
        print(guide.guide_dir(cfg))
    elif args.action == "init":
        made = guide.init(cfg)
        print("\n".join(made) if made else f"Nothing to do: {guide.guide_dir(cfg)} is complete.")
    else:
        from .agents import load
        name = args.agent or "simon"
        cls = load(name, cfg)
        role = getattr(cls, "ROLE", "") or getattr(__import__(cls.__module__, fromlist=["ROLE"]), "ROLE", "")
        print(guide.system_prompt(cfg, name, role))
    return 0


def _cmd_agent(cfg, args) -> int:
    from . import agents

    if args.action == "define":
        path = agents.write_definition(cfg, json.load(sys.stdin))
        print(f"Wrote {path}")
    elif args.action == "show":
        if not args.name:
            raise ValueError("agent show needs a NAME")
        print(json.dumps(agents.defined(cfg).get(args.name), indent=2))
    elif args.action == "delete":
        if not args.name:
            raise ValueError("agent delete needs a NAME")
        if args.name in cfg["service"]["agents"]:
            config_mod.edit_list("service.agents", args.name, add=False)
        print(f"Deleted {agents.delete_definition(cfg, args.name)}")
    return 0


def _cmd_roles(cfg, args) -> int:
    """Render the agents' Postgres roles and .pgpass into DIR (the apply helper runs this)."""
    from pathlib import Path
    from . import pgroles
    from .service import enabled_agents
    from .validate import validate

    validate(cfg)
    out = Path(args.dir)
    sql, pgpass = pgroles.render(cfg, enabled_agents(cfg), pgroles.read_pgpass(args.pgpass))
    (out / "roles.sql").write_text(sql)
    old = __import__("os").umask(0o077)
    try:
        (out / "pgpass").write_text(pgpass)
    finally:
        __import__("os").umask(old)
    host, port = pgroles.cluster_endpoint(cfg)
    print(port)
    return 0


def _cmd_packs(cfg, args) -> int:
    from .packs import PACKS
    print(json.dumps({n: {"description": p.description,
                          "settings": {k: {"type": t, "help": h} for k, (t, h) in p.settings.items()}}
                      for n, p in PACKS.items()}, indent=2))
    return 0


def _cmd_config(cfg, args) -> int:
    if args.action == "path":
        print(config_mod.config_path())
    elif args.action == "show":
        print(json.dumps(cfg, indent=2))
    elif args.action == "get":
        print(json.dumps(config_mod.get(cfg, args.key)))
    elif args.action == "set":
        value = config_mod.set_value(args.key, args.value)
        print(f"{args.key} = {json.dumps(value)}")
    elif args.action in ("add", "remove"):
        items = config_mod.edit_list(args.key, args.value, add=args.action == "add")
        print(f"{args.key} = {json.dumps(items, indent=2)}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="sah-agents", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("up", help="start everything local (firewall, Ollama, agents)")
    sub.add_parser("down", help="stop everything local")
    st = sub.add_parser("status", help="show what's running")
    st.add_argument("--json", action="store_true")
    sub.add_parser("apply", help="write units and firewall from the config; restart what's running")
    r = sub.add_parser("run", help="put an agent on the trunk")
    r.add_argument("agent")
    ls = sub.add_parser("list", help="list agents")
    ls.add_argument("--json", action="store_true")
    ag = sub.add_parser("agent", help="agents defined as role + tool packs")
    ag.add_argument("action", choices=["define", "show", "delete"],
                    help="define: read a JSON definition on stdin")
    ag.add_argument("name", nargs="?")
    sub.add_parser("packs", help="the tool packs (JSON)")
    rl = sub.add_parser("roles", help="(apply helper) render the agents' Postgres roles")
    rl.add_argument("dir")
    rl.add_argument("--pgpass", default="/var/lib/sah-agents/.pgpass")
    ck = sub.add_parser("check", help="check Zenoh/SaH, Ollama and databases")
    ck.add_argument("--as-me", action="store_true",
                    help="check as yourself, not as the service user")
    m = sub.add_parser("message", help="leave the user a message")
    m.add_argument("--from", dest="sender", default="sah-agents")
    m.add_argument("--urgent", action="store_true")
    m.add_argument("text", nargs="+")
    sv = sub.add_parser("service", help="systemd units built from config")
    sv.add_argument("action", choices=["show", "render"])
    sv.add_argument("dir", nargs="?")
    fw = sub.add_parser("firewall", help="the per-agent outbound firewall")
    fw.add_argument("action", choices=["show", "render"])
    fw.add_argument("file", nargs="?")
    ol = sub.add_parser("ollama", help="Ollama helpers")
    ol.add_argument("action", choices=["pull"])
    ol.add_argument("model")
    ol.add_argument("--minutes", type=int, default=30, help="how long 443 may stay open")
    gd = sub.add_parser("guide", help="the shared guide")
    gd.add_argument("action", choices=["init", "show", "path"])
    gd.add_argument("agent", nargs="?")
    c = sub.add_parser("config", help="show or change settings")
    c.add_argument("action", choices=["show", "path", "get", "set", "add", "remove"])
    c.add_argument("key", nargs="?")
    c.add_argument("value", nargs="?")
    args = p.parse_args(argv)
    if args.cmd is None:
        args.cmd = "session"                 # plain `sah-agents`: an on-demand session

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    for noisy in ("httpx", "zenoh"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if args.cmd == "config" and args.action in ("get", "set", "add", "remove") and not args.key:
        p.error(f"config {args.action} needs a KEY")
    if args.cmd == "config" and args.action in ("set", "add", "remove") and args.value is None:
        p.error(f"config {args.action} needs a VALUE")
    cfg = config_mod.load()
    handler = {"session": _cmd_lifecycle, "up": _cmd_lifecycle, "down": _cmd_lifecycle,
               "status": _cmd_lifecycle, "apply": _cmd_lifecycle, "run": _cmd_run, "list": _cmd_list, "check": _cmd_check,
               "message": _cmd_message, "service": _cmd_service, "guide": _cmd_guide, "firewall": _cmd_firewall,
               "ollama": _cmd_ollama, "config": _cmd_config,
               "agent": _cmd_agent, "packs": _cmd_packs, "roles": _cmd_roles}[args.cmd]
    try:
        return handler(cfg, args)
    except (RuntimeError, KeyError, ValueError) as exc:
        print(f"sah-agents: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
