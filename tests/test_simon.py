"""simon on a real trunk. Run with: python3 -m unittest discover -s tests

Starts a private Zenoh router and a SaH hub (stub speech backend) in the test
process, so no router, Ollama or Postgres is needed. The LLM is a scripted
fake. Needs switchboard-at-home on the path: SAH_PATH (default
../switchboard-at-home). Set SAH_AGENTS_TEST_PG=postgresql://... to run the
same tests on a Postgres store as well.
"""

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

from langchain_core.messages import AIMessage  # noqa: E402

from sah_agents import config, envelope  # noqa: E402
from sah_agents.agents.simon import best_match, split_first  # noqa: E402


class FakeModel:
    """Scripted chat model: returns the queued AIMessages in order."""

    def __init__(self):
        self.script = []
        self.seen = []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.seen.append(messages)
        return self.script.pop(0) if self.script else AIMessage("Okay.")


class UnitTest(unittest.TestCase):
    def test_split_first(self):
        self.assertEqual(split_first("Geneveve, add milk."), ("geneveve", ",", "add milk."))
        self.assertEqual(split_first("simon"), ("simon", "", ""))
        self.assertEqual(split_first("  "), ("", "", ""))

    def test_best_match_is_fuzzy(self):
        self.assertEqual(best_match("genevieve", {"geneveve", "simon"})[0], "geneveve")
        self.assertGreater(best_match("genevieve", {"geneveve"})[1], 0.85)
        self.assertLess(best_match("okay", {"geneveve", "simon"})[1], 0.6)

    def test_envelope(self):
        m = envelope.unwrap("simon", envelope.wrap("hi", "phone", "simon"))
        self.assertEqual((m.sender, m.reply_to, m.text, m.via), ("simon", "phone", "hi", "simon"))
        m = envelope.unwrap("phone", "{not an envelope")
        self.assertEqual((m.reply_to, m.text), ("phone", "{not an envelope"))


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TrunkTest(unittest.TestCase):
    store = "memory"

    @classmethod
    def setUpClass(cls):
        import zenoh
        from switchboard_at_home import config as sah_config
        from switchboard_at_home.client import TrunkApp
        from switchboard_at_home.hub import Hub
        from switchboard_at_home.zenoh_session import open_session

        from sah_agents import db
        from sah_agents.agents.simon import Simon
        from sah_agents.runner import Runner

        endpoint = f"tcp/127.0.0.1:{_free_port()}"
        rc = zenoh.Config()
        rc.insert_json5("mode", '"router"')
        rc.insert_json5("scouting/multicast/enabled", "false")
        rc.insert_json5("listen/endpoints", json.dumps([endpoint]))
        cls.router = zenoh.open(rc)

        prefix = "sah-test-memory" if cls.store == "memory" else "sah-test-pg"
        scfg = sah_config.defaults()
        scfg["backend"]["class"] = "switchboard_at_home.backends.stub:StubBackend"
        scfg["zenoh"]["connect"] = [endpoint]
        scfg["service"]["prefix"] = prefix
        cls.hub = Hub(scfg)

        cfg = config.defaults()
        cfg["zenoh"]["connect"] = [endpoint]
        cfg["sah"]["prefix"] = prefix
        cfg["sah"]["recheck_s"] = 1
        cfg["simon"]["mailbox_key"] = f"{prefix}/mailbox"
        if cls.store == "memory":
            cfg["db"]["store"] = "memory"
        else:
            cfg["db"]["connections"]["local"] = cls.store
            cfg["db"]["store"] = "local"
        cls.cfg = cfg
        cls.session = open_session(config.sah_cfg(cfg))

        cls.model = FakeModel()
        memory = db.open_memory(cfg)
        if cls.store != "memory":   # fresh data each run
            with db.pool(cfg, "local").connection() as conn:
                conn.execute("delete from store where prefix like 'agent.simon%'")
                conn.execute("delete from checkpoints where thread_id like 'simon:%'")

        class TestSimon(Simon):
            def __init__(self, ctx):
                super().__init__(ctx, model=cls.model)

        cls.runner = Runner(cfg, TestSimon, session=cls.session, memory=memory).start()
        cls.simon = cls.runner.agent
        # The user (a text "phone" so no speech engines are needed) and a worker agent.
        cls.phone = TrunkApp(cls.session, prefix, "phone", "text", kind="user")
        cls.gen = TrunkApp(cls.session, prefix, "geneveve", "text", kind="agent")
        time.sleep(0.5)

    @classmethod
    def tearDownClass(cls):
        from sah_agents import db
        cls.phone.close()
        cls.gen.close()
        cls.runner.stop()
        cls.hub.close()
        cls.session.close()
        cls.router.close()
        db.close_all()

    def setUp(self):
        for q in (self.phone.messages, self.gen.messages):
            while not q.empty():
                q.get_nowait()
        self.say("simon, hello")          # reset the sticky destination
        self.hear(self.phone)

    def say(self, text):
        self.phone.send("simon", text)

    def hear(self, app, timeout=5):
        msg = app.messages.get(timeout=timeout)
        return msg.sender, msg.text

    def nothing(self, app, wait=0.8):
        time.sleep(wait)
        self.assertTrue(app.messages.empty(), "expected no message")

    def test_routes_by_name_and_agent_replies_directly(self):
        self.say("Genevieve, add milk to my list.")
        sender, raw = self.hear(self.gen)
        m = envelope.unwrap(sender, raw)
        self.assertEqual((m.sender, m.reply_to, m.via, m.text),
                         ("simon", "phone", "simon", "add milk to my list."))
        self.gen.send(m.reply_to, "Added milk.")
        self.assertEqual(self.hear(self.phone), ("geneveve", "Added milk."))

    def test_sticky_until_simon_is_named(self):
        self.say("geneveve, add eggs")
        self.hear(self.gen)
        self.say("and also bread, mention helio")
        self.assertEqual(envelope.unwrap(*self.hear(self.gen)).text, "and also bread, mention helio")
        self.model.script = [AIMessage("I'm here.")]
        self.say("Simon, are you there?")
        self.assertEqual(self.hear(self.phone), ("simon", "I'm here."))
        self.nothing(self.gen)

    def test_unresolved_gets_a_phrase_and_nothing_is_forwarded(self):
        phrases = self.cfg["simon"]["unresolved_replies"]
        heard = []
        for _ in range(3):
            self.say("Good morning simon any messages today")
            sender, text = self.hear(self.phone)
            self.assertEqual(sender, "simon")
            self.assertIn(text, phrases)
            heard.append(text)
        self.assertNotEqual(heard[0], heard[1])      # never the same twice in a row
        self.assertNotEqual(heard[1], heard[2])
        self.nothing(self.gen)

    def test_offline_agent(self):
        self.simon.ctx.store.put(self.simon.ctx.own("agents"), "helio", {"first_seen": 0})
        self.say("helio, start the dryer")
        self.assertEqual(self.hear(self.phone), ("simon", "helio isn't online right now."))

    def test_mailbox_announce_then_read_with_tool(self):
        self.session.put(self.cfg["simon"]["mailbox_key"],
                         json.dumps({"from": "printer", "text": "Your print finished."}))
        self.gen.send("simon", "Calendar sync failed.")     # an agent talking to simon = a message
        time.sleep(0.8)
        self.nothing(self.phone, 0)                          # next_turn: nothing pushed yet
        # Announced before the forwarded task's reply, as its own message from simon.
        self.say("geneveve, what's next today?")
        self.assertEqual(self.hear(self.phone),
                         ("simon", "You have 2 new messages, from printer and geneveve."))
        self.hear(self.gen)
        # Read them through the LLM's tool call.
        self.model.script = [AIMessage("", tool_calls=[{"name": "read_messages", "args": {},
                                                         "id": "t1", "type": "tool_call"}]),
                             AIMessage("Two messages read.")]
        self.say("simon, read my messages")
        self.assertEqual(self.hear(self.phone), ("simon", "Two messages read."))
        tool_out = self.model.seen[-1][-1].content
        self.assertIn("From printer: Your print finished.", tool_out)
        self.assertIn("From geneveve: Calendar sync failed.", tool_out)
        self.assertEqual(self.simon.mailbox.items(unread=True), [])

    def test_urgent_pings_now(self):
        self.session.put(self.cfg["simon"]["mailbox_key"],
                         json.dumps({"from": "smoke", "text": "Alarm.", "urgent": True}))
        self.assertEqual(self.hear(self.phone), ("simon", "Urgent message from smoke: Alarm."))
        self.simon.mailbox.mark(self.simon.mailbox.items(), announced=True, read=True)

    def test_reregisters_after_sah_forgets_it(self):
        with self.hub.lock:
            del self.hub.apps["simon"]
        time.sleep(2.5)
        from switchboard_at_home.client import directory
        self.assertIn("simon", {a["name"] for a in directory(self.session, self.cfg["sah"]["prefix"])})


@unittest.skipUnless(os.environ.get("SAH_AGENTS_TEST_PG"), "set SAH_AGENTS_TEST_PG to test Postgres")
class PostgresTrunkTest(TrunkTest):
    store = os.environ.get("SAH_AGENTS_TEST_PG", "")


if __name__ == "__main__":
    unittest.main()
