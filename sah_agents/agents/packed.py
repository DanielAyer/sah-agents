"""Agents defined by a role and tool packs (no code of their own)."""

from __future__ import annotations

from .base import LLMAgent


def make_agent_class(definition: dict) -> type[LLMAgent]:
    from ..packs import PACKS

    d = dict(definition)

    class DefinedAgent(LLMAgent):
        name = d["name"]
        description = d.get("description", "")
        ROLE = d.get("role", "")

        def tools(self) -> list:
            tools = []
            for p in d.get("packs", []):
                tools += PACKS[p].tools(self, d.get("pack", {}).get(p, {}))
            return tools

    DefinedAgent.__name__ = DefinedAgent.__qualname__ = f"Defined_{d['name'].replace('-', '_')}"
    return DefinedAgent
