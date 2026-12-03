"""LLMAgent: the common shape of a conversational agent.

Subclass it, set name / description / ROLE, and return tools from tools().
You get the LangGraph loop simon uses (think -> tools -> think ... -> reply),
the shared guide as the system prompt, the agent's lane, and one checkpointed
conversation thread per user ("<agent>:<user>"), trimmed to `history` messages.

    class Cal(LLMAgent):
        name = "cal"
        ROLE = "Your role: ..."
        def tools(self): return [add_event, list_events]
        def context(self): return "Upcoming dates: ..."   # optional, per turn
"""

from __future__ import annotations

from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition

from ..envelope import Incoming
from ..runner import Agent


class ChatState(TypedDict, total=False):
    messages: Annotated[list, add_messages]


class LLMAgent(Agent):
    ROLE = ""
    history = 16          # messages kept in the context window per conversation

    def __init__(self, ctx, model=None) -> None:
        super().__init__(ctx)
        self.model = ctx.chat_model(model)
        self.graph = self._build()

    def tools(self) -> list:
        return []

    def context(self) -> str:
        """Extra per-turn context appended to the system prompt (e.g. a date strip)."""
        return ""

    def handle(self, msg: Incoming) -> str | None:
        out = self.graph.invoke({"messages": [HumanMessage(msg.text)]},
                                {"configurable": {"thread_id": f"{self.name}:{msg.reply_to}"}})
        last = (out.get("messages") or [AIMessage("")])[-1]
        text = last.content if isinstance(last.content, str) else str(last.content)
        return text.strip() or None

    def _build(self):
        tools = self.tools()
        model = self.model.bind_tools(tools) if tools else self.model

        def think(state: ChatState) -> dict:
            msgs = list(state.get("messages") or [])[-self.history:]
            while msgs and not isinstance(msgs[0], HumanMessage):
                msgs.pop(0)                      # never start the window mid tool-call
            prompt = self.ctx.system_prompt(self.ROLE)
            extra = self.context()
            if extra:
                prompt += "\n\n" + extra
            return {"messages": [model.invoke([SystemMessage(prompt), *msgs])]}

        g = StateGraph(ChatState)
        g.add_node("think", think)
        g.add_edge(START, "think")
        if tools:
            g.add_node("tools", ToolNode(tools))
            g.add_conditional_edges("think", tools_condition, {"tools": "tools", END: END})
            g.add_edge("tools", "think")
        else:
            g.add_edge("think", END)
        return g.compile(checkpointer=self.ctx.checkpointer)
