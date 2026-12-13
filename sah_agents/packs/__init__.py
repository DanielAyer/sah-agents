"""Tool packs: reviewed bundles of tools that defined agents are built from.

A pack declares its settings (validated when an agent definition is loaded),
the database connections it uses (so the firewall lets the agent reach them),
and returns its tools for a given agent.
"""

from __future__ import annotations


class Pack:
    name = ""
    description = ""
    # setting -> (type, help); types: "connections" (list of db connection names), "text", "bool"
    settings: dict[str, tuple[str, str]] = {}

    def check_settings(self, s: dict, where: str = "") -> None:
        if not isinstance(s, dict):
            raise ValueError(f"{where}: [pack.{self.name}] must be a table")
        for key, value in s.items():
            if key not in self.settings:
                raise ValueError(f"{where}: [pack.{self.name}] has no setting '{key}'")
            kind = self.settings[key][0]
            if kind == "connections" and not (isinstance(value, list) and all(
                    isinstance(v, str) and v.replace("_", "").replace("-", "").isalnum() for v in value)):
                raise ValueError(f"{where}: [pack.{self.name}].{key} must be a list of connection names")
            if kind == "text" and not isinstance(value, str):
                raise ValueError(f"{where}: [pack.{self.name}].{key} must be text")
            if kind == "bool" and not isinstance(value, bool):
                raise ValueError(f"{where}: [pack.{self.name}].{key} must be true or false")

    def connections(self, s: dict) -> list[str]:
        return []

    def tools(self, agent, s: dict) -> list:
        raise NotImplementedError


def _catalog() -> dict[str, Pack]:
    from .dbbuilder import DbBuilder
    return {p.name: p for p in (DbBuilder(),)}


PACKS = _catalog()
