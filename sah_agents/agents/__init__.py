"""The agents. Add one by writing a module with an Agent subclass and listing it here.

Names are lowercase (SaH allows a-z, 0-9 and '-', 1-32 characters).
"""

AGENTS = {
    "simon": "sah_agents.agents.simon:Simon",
    "cal": "sah_agents.agents.cal:Cal",
}


def load(name: str):
    import importlib

    if name not in AGENTS:
        raise KeyError(f"no agent named '{name}' (have: {', '.join(sorted(AGENTS))})")
    module, cls = AGENTS[name].split(":")
    return getattr(importlib.import_module(module), cls)
