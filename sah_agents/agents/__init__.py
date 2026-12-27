"""The agents: built-in ones (Python classes) and ones defined in files (role + tool packs).

Built-in: write a module with an Agent subclass and list it in BUILTIN.

Defined: a TOML file per agent in the agents directory ([service].agents_dir, by
default "agents.d" next to the config file), usually written by the at_home web hub:

    name = "eitri"
    description = "Builder: databases, tables, CSV imports."
    role = "Your role: builder. ..."
    packs = ["dbbuilder"]

    [pack.dbbuilder]
    targets = ["eitri_local", "eitri_nid"]     # database connections it may build on

Names are lowercase: a-z, 0-9 and '-', 1-32 characters, starting with a letter.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

BUILTIN = {
    "simon": "sah_agents.agents.simon:Simon",
    "cal": "sah_agents.agents.cal:Cal",
}
AGENTS = BUILTIN            # kept for older callers; use names(cfg) to include defined agents
NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


def agents_dir(cfg: dict | None) -> Path:
    from .. import config as config_mod
    if cfg and cfg["service"].get("agents_dir"):
        return Path(cfg["service"]["agents_dir"])
    return config_mod.config_path().parent / "agents.d"


def check_definition(d: dict, where: str = "") -> dict:
    from ..packs import PACKS

    name = d.get("name", "")
    if not NAME.match(str(name)):
        raise ValueError(f"{where}: name must be lowercase letters, digits or '-', 1-32 chars")
    if name in BUILTIN:
        raise ValueError(f"{where}: '{name}' is a built-in agent")
    if name in ("agents", "postgres", "public"):
        raise ValueError(f"{where}: '{name}' is reserved (agents' names are their database roles)")
    if not isinstance(d.get("role", ""), str) or not isinstance(d.get("description", ""), str):
        raise ValueError(f"{where}: role and description must be text")
    packs = d.get("packs", [])
    if not isinstance(packs, list) or any(p not in PACKS for p in packs):
        raise ValueError(f"{where}: unknown pack in {packs} (have: {', '.join(sorted(PACKS))})")
    for p in packs:
        PACKS[p].check_settings(d.get("pack", {}).get(p, {}), where)
    return d


def defined(cfg: dict | None) -> dict[str, dict]:
    """Agents defined in files: {name: definition}. A bad file is an error, not skipped."""
    out = {}
    d = agents_dir(cfg)
    if not d.is_dir():
        return out
    for f in sorted(d.glob("*.toml")):
        with f.open("rb") as fh:
            data = tomllib.load(fh)
        check_definition(data, str(f))
        if f.stem != data["name"]:
            raise ValueError(f"{f}: file name must be {data['name']}.toml")
        out[data["name"]] = data
    return out


def names(cfg: dict | None) -> list[str]:
    return sorted(set(BUILTIN) | set(defined(cfg)))


def load(name: str, cfg: dict | None = None):
    import importlib

    if name in BUILTIN:
        module, cls = BUILTIN[name].split(":")
        return getattr(importlib.import_module(module), cls)
    defs = defined(cfg)
    if name not in defs:
        raise KeyError(f"no agent named '{name}' (have: {', '.join(names(cfg))})")
    from .packed import make_agent_class
    return make_agent_class(defs[name])


def connections(cfg: dict, name: str) -> list[str]:
    """Database connections an agent uses (for the firewall and network allow-lists)."""
    from ..packs import PACKS

    out = []
    own = cfg.get(name)
    if isinstance(own, dict) and own.get("db"):
        out.append(own["db"])                       # built-in agents like cal: [cal].db
    d = defined(cfg).get(name)
    if d:
        for p in d.get("packs", []):
            out += PACKS[p].connections(d.get("pack", {}).get(p, {}))
    return list(dict.fromkeys(out))


def write_definition(cfg: dict, d: dict) -> Path:
    """Check a definition and write it to the agents directory as <name>.toml."""
    from .. import config as config_mod

    d = {k: d[k] for k in ("name", "description", "role", "packs", "pack") if k in d}
    d.setdefault("description", "")
    d.setdefault("role", "")
    d.setdefault("packs", [])
    check_definition(d, "definition")
    head = {k: d[k] for k in ("name", "description", "role", "packs")}
    text = config_mod._dump_toml(head)
    if d.get("pack"):
        text += "\n" + config_mod._dump_toml({"pack": d["pack"]})
    folder = agents_dir(cfg)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{d['name']}.toml"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.replace(path)
    return path


def delete_definition(cfg: dict, name: str) -> Path:
    if not NAME.match(name) or name in BUILTIN:
        raise ValueError(f"can't delete '{name}'")
    path = agents_dir(cfg) / f"{name}.toml"
    if not path.exists():
        raise ValueError(f"no defined agent named '{name}'")
    path.unlink()
    return path
