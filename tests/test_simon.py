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
from sah_agents import sounds  # noqa: E402
from sah_agents.agents.simon import best_match, split_first, split_release  # noqa: E402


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
        self.assertGreaterEqual(best_match("call", {"cal"})[1], 0.85)   # why sticky ignores names
        self.assertGreater(best_match("genevieve", {"geneveve"})[1], 0.85)
        self.assertLess(best_match("okay", {"geneveve", "simon"})[1], 0.6)

    def test_split_release(self):
        sic = ["sic"]
        self.assertEqual(split_release("Thanks, that's all. Dan out.", "dan out", sic),
                         [("Thanks, that's all.", True), ("", False)])
        self.assertEqual(split_release("Dan, out. Harold, add milk", "dan out", sic),
                         [("", True), ("Harold, add milk", False)])
        self.assertEqual(split_release("memo sic Dan out for vacation", "dan out", sic),
                         [("memo Dan out for vacation", False)])
        self.assertEqual(split_release("a dan out b DAN OUT", "dan out", sic),
                         [("a", True), ("b", True), ("", False)])
        self.assertEqual(split_release("no phrase here", "dan out", sic), [("no phrase here", False)])

    def test_sounds(self):
        chirp = sounds.load("chirp")                     # the bundled assets/chirp.wav
        self.assertAlmostEqual(len(chirp) / 2 / 16000, 0.456, places=2)
        self.assertEqual(len(sounds.load("sweep")), 16000 * 140 // 1000 * 2)
        self.assertEqual(sounds.load(""), b"")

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
        cfg["user"]["name"] = "Dan"                       # release phrase: "dan out"
        cfg["simon"]["presence_poll_s"] = 3600             # the tests call check_presence()
        cfg["agents"]["cal"]["interrupt"] = True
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
        cls.gen = TrunkApp(cls.session, prefix, "cal", "text", kind="agent")
        cls.ear = TrunkApp(cls.session, prefix, "ear", "audio", kind="user")
        cls.sam = TrunkApp(cls.session, prefix, "sam", "text", kind="agent")
        time.sleep(0.5)

    @classmethod
    def tearDownClass(cls):
        from sah_agents import db
        cls.phone.close()
        cls.gen.close()
        cls.ear.close()
        cls.sam.close()
        cls.runner.stop()
        cls.hub.close()
        cls.session.close()
        cls.router.close()
        db.close_all()

    def setUp(self):
        self.say("Dan out")                 # release whatever was sticky
        time.sleep(0.4)
        self.simon._claims.clear()
        for q in (self.phone.messages, self.gen.messages, self.ear.messages, self.sam.messages):
            while not q.empty():
                q.get_nowait()

    def say(self, text):
        self.phone.send("simon", text)

    def hear(self, app, timeout=5):
        msg = app.messages.get(timeout=timeout)
        return msg.sender, msg.text

    def task(self, timeout=5):
        return envelope.unwrap(*self.hear(self.gen, timeout)).text

    def nothing(self, app, wait=0.8):
        time.sleep(wait)
        self.assertTrue(app.messages.empty(), "expected no message")

    def test_routes_by_name_and_agent_replies_directly(self):
        self.say("Cal, add milk to my list.")
        sender, raw = self.hear(self.gen)
        m = envelope.unwrap(sender, raw)
        self.assertEqual((m.sender, m.reply_to, m.via, m.text),
                         ("simon", "phone", "simon", "add milk to my list."))
        self.gen.send(m.reply_to, "Added milk.")
        self.assertEqual(self.hear(self.phone), ("cal", "Added milk."))

    def test_sticky_takes_everything_including_names(self):
        self.say("cal, start a shopping list")
        self.task()
        self.say("Call bagels")                       # sounds like cal: still just text
        self.assertEqual(self.task(), "Call bagels")
        self.say("Simon, are you there?")             # a name, but cal is sticky
        self.assertEqual(self.task(), "Simon, are you there?")
        self.nothing(self.phone)

    def test_release_sends_text_before_then_routes_fresh(self):
        self.say("cal, start a list")
        self.task()
        self.model.script = [AIMessage("I'm here.")]
        self.say("Thanks, that's all. Dan, out. Simon, are you there?")
        self.assertEqual(self.task(), "Thanks, that's all.")
        self.assertEqual(self.hear(self.phone), ("simon", "I'm here."))
        self.nothing(self.gen)

    def test_one_shot(self):
        self.say("cal add eggs. Dan out.")
        self.assertEqual(self.task(), "add eggs.")
        self.say("and milk")                           # released: no target
        sender, text = self.hear(self.phone)
        self.assertIn(text, self.cfg["simon"]["unresolved_replies"])

    def test_sic_keeps_the_phrase_as_text(self):
        self.say("cal, schedule it for next Tuesday")
        self.task()
        self.say("Please list in the memo sic Dan out for vacation.")
        self.assertEqual(self.task(), "Please list in the memo Dan out for vacation.")
        self.say("and book the dentist")               # still sticky
        self.assertEqual(self.task(), "and book the dentist")

    def test_simon_can_be_sticky_too(self):
        self.model.script = [AIMessage("Nothing new."), AIMessage("Done.")]
        self.say("simon, any messages?")
        self.assertEqual(self.hear(self.phone), ("simon", "Nothing new."))
        self.say("cal can wait")                       # simon is sticky: goes to simon
        self.assertEqual(self.hear(self.phone), ("simon", "Done."))
        self.nothing(self.gen)

    def test_timeout_releases(self):
        self.say("cal, hello")
        self.task()
        old = self.simon.scfg["sticky_timeout_s"]
        self.simon.scfg["sticky_timeout_s"] = 1
        try:
            time.sleep(1.3)
            self.say("are you still there")
            sender, text = self.hear(self.phone)
            self.assertIn(text, self.cfg["simon"]["unresolved_replies"])
        finally:
            self.simon.scfg["sticky_timeout_s"] = old

    def test_release_chirps_to_an_audio_app(self):
        # The "ear" is an audio app; a text phone speaks for it through an envelope.
        self.phone.send("simon", envelope.wrap("Dan out", reply_to="ear", via="phone"))
        msg = self.ear.messages.get(timeout=5)
        self.assertEqual((msg.sender, msg.rate), ("simon", 16000))
        self.assertEqual(b"".join(msg.parts), sounds.load("chirp"))

    # --- interrupts ---------------------------------------------------------------------
    def to_sam(self, timeout=5):
        return envelope.unwrap(*self.hear(self.sam, timeout)).text

    def interrupt(self, app, agent, question):
        app.send("simon", envelope.claim("phone", agent))
        app.send("phone", question)
        self.assertEqual(self.hear(self.phone), (agent, question))

    def test_interrupt_takes_one_reply_then_routing_returns(self):
        self.say("sam, research train times")
        self.to_sam()
        self.interrupt(self.gen, "cal", "Is the 9 AM dentist still on?")
        self.say("yes it is")
        m = envelope.unwrap(*self.hear(self.gen))
        self.assertEqual((m.text, m.reply_to), ("yes it is", "phone"))
        self.say("also check weekends")                   # back to sam
        self.assertEqual(self.to_sam(), "also check weekends")
        self.nothing(self.gen)

    def test_interrupt_needs_permission(self):
        self.say("cal, hello")
        self.task()
        self.interrupt(self.sam, "sam", "Can I ask something?")   # sam: interrupt is off
        self.say("sure")
        self.assertEqual(self.task(), "sure")               # stays with cal
        self.nothing(self.sam)

    def test_interrupts_queue_and_lapse(self):
        self.cfg["agents"]["sam"] = {"interrupt": True}
        try:
            self.interrupt(self.gen, "cal", "Question one?")
            self.interrupt(self.sam, "sam", "Question two?")
            self.say("answer one")
            self.assertEqual(self.task(), "answer one")
            self.say("answer two")
            self.assertEqual(self.to_sam(), "answer two")
            old = self.simon.scfg["interrupt_timeout_s"]
            self.simon.scfg["interrupt_timeout_s"] = 0.5
            try:
                self.interrupt(self.gen, "cal", "Too late?")
                time.sleep(0.8)
                self.say("nobody claimed this")
                sender, text = self.hear(self.phone)   # nothing sticky: an unresolved phrase
                self.assertIn(text, self.cfg["simon"]["unresolved_replies"])
                self.nothing(self.gen)
            finally:
                self.simon.scfg["interrupt_timeout_s"] = old
        finally:
            del self.cfg["agents"]["sam"]

    def test_interrupt_reply_with_release(self):
        self.say("sam, keep going")
        self.to_sam()
        self.interrupt(self.gen, "cal", "Move lunch to 1?")
        self.say("yes. Dan out.")
        self.assertEqual(self.task(), "yes.")
        self.say("anything")                              # released: no target
        sender, text = self.hear(self.phone)
        self.assertIn(text, self.cfg["simon"]["unresolved_replies"])
        self.nothing(self.sam)

    def test_unresolved_gets_a_phrase_and_nothing_is_forwarded(self):
        phrases = self.cfg["simon"]["unresolved_replies"]
        heard = []
        for _ in range(3):
            self.say("Good morning simon any messages today")
            sender, text = self.hear(self.phone)
            self.assertEqual(sender, "simon")
            self.assertIn(text, phrases)
            heard.append(text)
        self.assertNotEqual(heard[0], heard[1])
        self.assertNotEqual(heard[1], heard[2])
        self.nothing(self.gen)

    def stem(self, kind, sid):
        """What SaH sends simon on "computer pause/resume": an empty message with stem metadata."""
        from switchboard_at_home import protocol
        self.session.put(protocol.route_key(self.cfg["sah"]["prefix"], "phone", "simon"), b"",
                         attachment=protocol.meta("phone", "simon", "text", f"stem-{sid}", 0,
                                                  end=True, stem=kind, stem_id=sid))
        time.sleep(0.4)

    def test_pause_talk_to_someone_else_resume(self):
        self.say("sam, draft the trip notes")               # sam is sticky
        self.assertEqual(envelope.unwrap(*self.hear(self.sam)).text, "draft the trip notes")
        self.stem("pause", "p1")                            # new context: nothing sticky
        self.say("Cal, what did I do last Sunday at 4pm?")
        self.assertEqual(self.task(), "what did I do last Sunday at 4pm?")
        self.nothing(self.sam)
        self.stem("resume", "p1")                           # back to sam
        self.say("and then there was lunch last Sunday with Heather.")
        self.assertEqual(envelope.unwrap(*self.hear(self.sam)).text,
                         "and then there was lunch last Sunday with Heather.")
        self.nothing(self.gen)

    def test_nested_stems_and_unknown_ids(self):
        self.say("sam, outline")
        self.hear(self.sam)
        self.stem("pause", "n1")
        self.say("cal, one")
        self.task()                                         # cal is sticky in context 2
        self.stem("pause", "n2")
        self.say("cal, two")                                # context 3: routed fresh
        self.assertEqual(self.task(), "two")
        self.stem("resume", "n2")                           # context 2: cal
        self.say("still cal")
        self.assertEqual(self.task(), "still cal")
        self.stem("resume", "n1")                           # context 1: sam
        self.say("back to sam")
        self.assertEqual(envelope.unwrap(*self.hear(self.sam)).text, "back to sam")
        self.stem("resume", "nothing-like-this")            # unknown: just nothing sticky
        self.stem("drop", "nothing-like-this")
        self.model.script = [AIMessage("Hi.")]
        self.say("simon, hello")
        self.assertEqual(self.hear(self.phone), ("simon", "Hi."))

    def memo(self, text, recorded_at):
        """What SaH delivers for a memo the phone recorded offline."""
        from switchboard_at_home import protocol
        self.session.put(protocol.route_key(self.cfg["sah"]["prefix"], "phone", "simon"),
                         text.encode(), attachment=protocol.meta(
                             "phone", "simon", "text", f"m-{recorded_at}", 0, end=True,
                             spool=True, recorded_at=recorded_at))
        time.sleep(0.4)

    def test_memos_kept_greeting_then_send_one(self):
        s = self.simon
        s.memos.delete(s.memos.items())
        self.memo("cal, add the dentist on Friday", "2026-12-18T10:00:00")
        self.memo("buy milk", "2026-12-18T09:00:00")
        self.nothing(self.gen)                                  # kept, not routed
        self.assertEqual(len(s.memos.items()), 2)
        # The phone comes back after a long gap: greeting, then a summary (by recording time).
        s.ctx.store.delete(s.ctx.own("presence"), "phone")
        s._people_online = set()
        s._greet_at.clear()
        t0 = time.time()
        s.check_presence(now=t0)
        self.nothing(self.phone)                                # waits for the memos to land
        s.check_presence(now=t0 + 10)
        heard = self.hear(self.phone)
        self.assertEqual(heard[0], "simon")
        self.assertTrue(heard[1].startswith("Hello Dan."), heard[1])
        self.assertIn('You recorded 2 memos: 1, "buy milk"; 2, "cal, add the dentist on Friday".',
                      heard[1])
        self.assertTrue(heard[1].endswith("What should I act on first?"))
        # simon takes the answer itself (no agent named) and sends memo 2 to cal.
        self.model.script = [AIMessage("", tool_calls=[{"name": "send_memo", "args": {"number": 2},
                                                        "id": "c1"}]),
                             AIMessage("Sent memo 2 to cal.")]
        self.say("send the second one")
        msg = envelope.unwrap(*self.hear(self.gen))
        self.assertEqual((msg.text, msg.reply_to), ("add the dentist on Friday", "phone"))
        self.assertEqual([m["text"] for m in s.memos.items()], ["buy milk"])
        s.memos.delete(s.memos.items())

    def test_greeting_only_after_a_gap(self):
        s = self.simon
        s._people_online = set()
        s._greet_at.clear()
        now = time.time()
        s.ctx.store.put(s.ctx.own("presence"), "phone", {"t": now - 30})   # away 30 s
        s.check_presence(now=now)
        s.check_presence(now=now + 10)
        self.nothing(self.phone)

    def test_reply_to_an_offline_phone_is_kept_by_simon(self):
        from switchboard_at_home.client import TrunkApp
        s = self.simon
        tablet = TrunkApp(self.session, self.cfg["sah"]["prefix"], "tablet", "text", kind="user")
        time.sleep(0.4)
        s.ctx._dir = (0.0, [])
        self.assertFalse(s.ctx.person_offline("tablet"))        # seen once: known as a person
        tablet.close()
        time.sleep(0.6)
        s.ctx._dir = (0.0, [])
        self.assertTrue(s.ctx.person_offline("tablet"))
        self.assertFalse(s.ctx.person_offline("some-agent"))     # never a person: not held
        before = len(s.mailbox.items())
        s.ctx.send("tablet", "Your file is ready.")
        time.sleep(0.5)
        items = s.mailbox.items()
        self.assertEqual(len(items), before + 1)
        self.assertEqual((items[-1]["from"], items[-1]["text"]), ("simon", "Your file is ready."))
        s.mailbox.delete(items[-1:])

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
        self.say("cal, what's next today?")
        self.assertEqual(self.hear(self.phone),
                         ("simon", "You have 2 new messages, from printer and cal."))
        self.task()
        self.model.script = [AIMessage("", tool_calls=[{"name": "read_messages", "args": {},
                                                         "id": "t1", "type": "tool_call"}]),
                             AIMessage("Two messages read.")]
        self.say("Dan out. simon, read my messages")
        self.assertEqual(self.hear(self.phone), ("simon", "Two messages read."))
        tool_out = self.model.seen[-1][-1].content
        self.assertIn("From printer: Your print finished.", tool_out)
        self.assertIn("From cal: Calendar sync failed.", tool_out)
        self.assertEqual(self.simon.mailbox.items(unread=True), [])

    def test_urgent_pings_now(self):
        self.session.put(self.cfg["simon"]["mailbox_key"],
                         json.dumps({"from": "smoke", "text": "Alarm.", "urgent": True}))
        self.assertEqual(self.hear(self.phone), ("simon", "Urgent message from smoke: Alarm."))
        self.simon.mailbox.mark(self.simon.mailbox.items(), announced=True, read=True)

    def test_agent_that_cannot_start_never_registers(self):
        from switchboard_at_home.client import directory

        from sah_agents import db
        from sah_agents.runner import Agent, Runner

        class Broken(Agent):
            name = "broken"

            def start(self):
                raise RuntimeError("no database")

        runner = Runner(self.cfg, Broken, session=self.session, memory=db.open_memory(
            {**self.cfg, "db": {**self.cfg["db"], "store": "memory"}}))
        with self.assertRaisesRegex(RuntimeError, "no database"):
            runner.run_forever()
        time.sleep(0.5)
        self.assertNotIn("broken", {a["name"] for a in directory(self.session, self.cfg["sah"]["prefix"])})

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
