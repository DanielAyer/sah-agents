"""Agents stream their final answer sentence by sentence (needs zenoh; SaH next to this repo)."""

import json
import os
import socket
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, os.environ.get("SAH_PATH", str(ROOT.parent / "switchboard-at-home")))

from langchain_core.messages import AIMessage, AIMessageChunk  # noqa: E402
from langchain_core.tools import tool  # noqa: E402

from sah_agents import config, db  # noqa: E402
from sah_agents.agents.base import LLMAgent, complete_sentences  # noqa: E402
from sah_agents.envelope import wrap  # noqa: E402


class StreamModel:
    """Each script entry is a list of chunks, written with a short delay between them."""

    def __init__(self):
        self.script = []

    def bind_tools(self, tools):
        return self

    def stream(self, messages):
        for chunk in self.script.pop(0):
            time.sleep(0.15)
            yield chunk

    def invoke(self, messages):
        whole = None
        for chunk in self.script.pop(0):
            whole = chunk if whole is None else whole + chunk
        return whole


@tool
def clock() -> str:
    """The time."""
    return "noon"


class Talker(LLMAgent):
    name = "talker"
    ROLE = "Your role: test."

    def tools(self):
        return [clock]


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SplitTest(unittest.TestCase):
    def test_complete_sentences(self):
        self.assertEqual(complete_sentences("One. Two! Thr"), (["One.", "Two!"], "Thr"))
        self.assertEqual(complete_sentences("No end yet"), ([], "No end yet"))
        self.assertEqual(complete_sentences("It's 3.5 hours. Ok"), (["It's 3.5 hours."], "Ok"))


class StreamingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import zenoh
        from switchboard_at_home import config as sah_config
        from switchboard_at_home.client import TrunkApp
        from switchboard_at_home.hub import Hub
        from switchboard_at_home.zenoh_session import open_session

        from sah_agents.runner import Runner

        endpoint = f"tcp/127.0.0.1:{_free_port()}"
        rc = zenoh.Config()
        rc.insert_json5("mode", '"router"')
        rc.insert_json5("scouting/multicast/enabled", "false")
        rc.insert_json5("listen/endpoints", json.dumps([endpoint]))
        cls.router = zenoh.open(rc)
        scfg = sah_config.defaults()
        scfg["backend"]["class"] = "switchboard_at_home.backends.stub:StubBackend"
        scfg["zenoh"]["connect"] = [endpoint]
        scfg["service"]["prefix"] = "sah-agent-stream"
        cls.hub = Hub(scfg)
        cfg = config.defaults()
        cfg["zenoh"]["connect"] = [endpoint]
        cfg["sah"]["prefix"] = "sah-agent-stream"
        cfg["db"]["store"] = "memory"
        cls.cfg = cfg
        cls.session = open_session(config.sah_cfg(cfg))
        cls.model = StreamModel()

        class T(Talker):
            def __init__(self, ctx):
                super().__init__(ctx, model=cls.model)

        cls.runner = Runner(cfg, T, session=cls.session, memory=db.open_memory(cfg)).start()
        cls.phone = TrunkApp(cls.session, "sah-agent-stream", "phone", "audio", kind="user")
        cls.simon = TrunkApp(cls.session, "sah-agent-stream", "simon", "text", kind="agent")
        cls.parts = []
        from switchboard_at_home import protocol
        cls.sub = cls.session.declare_subscriber(
            protocol.publisher_key("sah-agent-stream", "talker"),
            lambda s: cls.parts.append((time.monotonic(), protocol.sample_meta(s),
                                        s.payload.to_bytes().decode())))
        time.sleep(0.5)

    @classmethod
    def tearDownClass(cls):
        cls.sub.undeclare()
        cls.phone.close()
        cls.simon.close()
        cls.runner.stop()
        cls.hub.close()
        cls.session.close()
        cls.router.close()

    def setUp(self):
        self.parts.clear()

    def ask(self, text):
        self.simon.send("talker", wrap(text, reply_to="phone", via="simon"))

    def test_answer_streams_in_sentences(self):
        self.model.script = [[AIMessageChunk(content=c) for c in
                              ["Sure. ", "Lunch is ", "at noon. ", "Anything ", "else?"]]]
        start = time.monotonic()
        self.ask("when is lunch")
        reply = self.phone.messages.get(timeout=10)
        self.assertEqual(reply.sentences, ["Sure.", "Lunch is at noon.", "Anything else?"])
        texts = [p for _, m, p in self.parts if not m.get("end")]
        self.assertEqual([t.strip() for t in texts], ["Sure.", "Lunch is at noon.", "Anything else?"])
        self.assertTrue(self.parts[-1][1].get("end"))
        self.assertEqual([m["seq"] for _, m, _ in self.parts], [0, 1, 2, 3])
        first_part_at = self.parts[0][0] - start
        self.assertLess(first_part_at, 0.6)        # sent after ~2 chunks, not after all 5

    def test_tool_step_is_not_spoken(self):
        self.model.script = [
            [AIMessageChunk(content="", tool_call_chunks=[
                {"name": "clock", "args": "{}", "id": "c1", "index": 0}])],
            [AIMessageChunk(content="It's noon.")],
        ]
        self.ask("what time is it")
        reply = self.phone.messages.get(timeout=10)
        self.assertEqual(reply.sentences, ["It's noon."])
        self.assertEqual([p.strip() for _, m, p in self.parts if not m.get("end")], ["It's noon."])


if __name__ == "__main__":
    unittest.main()
