"""LLMAgent: the common shape of a conversational agent.

Subclass it, set name / description / ROLE, and return tools from tools().
You get the LangGraph loop simon uses (think -> tools -> think ... -> reply),
the shared guide as the system prompt, the agent's lane, and one checkpointed
conversation thread per user ("<agent>:<user>"), trimmed to `history` messages.

Replies stream (profile stream_replies, on by default): the final answer is sent
sentence by sentence while the model is still writing it. Tool-call turns are
never spoken; only text the model writes as its answer is.

    class Cal(LLMAgent):
        name = "cal"
        ROLE = "Your role: ..."
        def tools(self): return [add_event, list_events]
        def context(self): return "Upcoming dates: ..."   # optional, per turn
"""

from __future__ import annotations

import re
from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, message_chunk_to_message
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition

from ..envelope import Incoming
from ..runner import Agent


class ChatState(TypedDict, total=False):
    messages: Annotated[list, add_messages]


_BOUNDARY = re.compile(r"(?<=[.!?])\s+")


def complete_sentences(buf: str) -> tuple[list[str], str]:
    """Split off the finished sentences; return them and the unfinished rest."""
    pieces = _BOUNDARY.split(buf)
    return [p for p in pieces[:-1] if p.strip()], pieces[-1]


class LLMAgent(Agent):
    ROLE = ""
    history = 16          # messages kept in the context window per conversation

    def __init__(self, ctx, model=None) -> None:
        super().__init__(ctx)
        self.model = ctx.chat_model(model)
        self._sink = None              # the ReplyStream for the turn being handled
        self.graph = self._build()

    def tools(self) -> list:
        return []

    def context(self) -> str:
        """Extra per-turn context appended to the system prompt (e.g. a date strip)."""
        return ""

    def handle(self, msg: Incoming) -> str | None:
        stream = self.ctx.profile.get("stream_replies", True) and self.ctx.trunk is not None
        self._sink = self.ctx.open_reply(msg.reply_to) if stream else None
        try:
            out = self.graph.invoke({"messages": [HumanMessage(msg.text)]},
                                    {"configurable": {"thread_id": f"{self.name}:{msg.reply_to}"}})
        finally:
            sink, self._sink = self._sink, None
            if sink is not None:
                sink.close()
        if sink is not None and sink.sent:
            return None                # already spoken, part by part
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
            request = [SystemMessage(prompt), *msgs]
            if self._sink is None:
                return {"messages": [model.invoke(request)]}
            # Stream: speak each finished sentence of the answer as it's written. Once
            # the model starts a tool call this turn is a tool step, not the answer.
            whole, buf, tool = None, "", False
            for chunk in model.stream(request):
                whole = chunk if whole is None else whole + chunk
                if getattr(chunk, "tool_call_chunks", None) or getattr(chunk, "tool_calls", None):
                    tool = True
                content = chunk.content if isinstance(chunk.content, str) else ""
                if content and not tool:
                    buf += content
                    done, buf = complete_sentences(buf)
                    for sentence in done:
                        self._sink.say(sentence)
            if not tool and buf.strip():
                self._sink.say(buf)
            return {"messages": [message_chunk_to_message(whole) if whole is not None
                                 else AIMessage("")]}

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
