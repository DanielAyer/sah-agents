"""cal against a real Postgres (standing in for nidavellir), with a scripted LLM.

Set SAH_AGENTS_TEST_PG=postgresql://... to run; skipped otherwise.
"""

import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from langchain_core.messages import AIMessage, SystemMessage, ToolMessage  # noqa: E402

from sah_agents import config, db  # noqa: E402
from sah_agents.agents.cal import Cal, day_range, parse_when, spoken  # noqa: E402
from sah_agents.envelope import Incoming  # noqa: E402
from sah_agents.runner import AgentContext  # noqa: E402

PG = os.environ.get("SAH_AGENTS_TEST_PG", "")
NY = ZoneInfo("America/New_York")


def call(name, **args):
    return AIMessage("", tool_calls=[{"name": name, "args": args, "id": name, "type": "tool_call"}])


class FakeModel:
    def __init__(self):
        self.script, self.seen = [], []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.seen.append(messages)
        return self.script.pop(0) if self.script else AIMessage("Okay.")


class TimeTest(unittest.TestCase):
    def test_parsing_and_speaking(self):
        dt = parse_when("2026-12-08T15:00", NY)
        self.assertEqual(dt.tzinfo, NY)
        self.assertEqual(spoken(dt, NY), "Tue Dec 8, 3 PM")
        self.assertEqual(spoken(parse_when("2026-12-08T15:30", NY), NY), "Tue Dec 8, 3:30 PM")
        self.assertEqual(spoken(dt, NY, all_day=True), "Tue Dec 8, all day")
        start, end = day_range("2026-12-08", "", NY)
        self.assertEqual(end - start, timedelta(days=1))
        start, end = day_range("2026-12-08", "2026-12-10", NY)
        self.assertEqual(end - start, timedelta(days=3))


@unittest.skipUnless(PG, "set SAH_AGENTS_TEST_PG to test cal")
class CalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg = config.defaults()
        cfg["db"]["store"] = "memory"
        cfg["db"]["connections"]["nidavellir"] = PG
        cfg["guide"]["timezone"] = "America/New_York"
        cfg["cal"]["schema"] = "cal_test"
        cls.cfg = cfg
        store, saver = db.open_memory(cfg)
        cls.ctx = AgentContext("cal", cfg, None, store, saver)
        with db.pool(cfg, "nidavellir").connection() as conn:
            conn.execute("drop schema if exists cal_test cascade")
        cls.model = FakeModel()
        cls.cal = Cal(cls.ctx, model=cls.model)
        cls.cal.start()

    @classmethod
    def tearDownClass(cls):
        db.close_all()

    def say(self, text, *script):
        self.model.script = list(script)
        return self.cal.handle(Incoming("simon", "phone", text, "simon"))

    def tool_output(self):
        return [m for m in self.model.seen[-1] if isinstance(m, ToolMessage)][-1].content

    def test_add_list_update_delete(self):
        reply = self.say("lunch with Sam next Tuesday at noon",
                         call("add_event", title="Lunch with Sam", start="2026-12-08T12:00",
                              end="2026-12-08T13:00", location="Deli"),
                         AIMessage("Lunch with Sam is on Tuesday at noon."))
        self.assertEqual(reply, "Lunch with Sam is on Tuesday at noon.")
        self.assertIn("Added [", self.tool_output())
        self.assertIn("Lunch with Sam: Tue Dec 8, 12 PM to 1 PM, at Deli", self.tool_output())

        self.say("what's on Tuesday?", call("list_events", start_date="2026-12-08"),
                 AIMessage("Lunch with Sam at noon."))
        listed = self.tool_output()
        self.assertIn("Lunch with Sam", listed)
        event_id = int(listed.split("]")[0].strip("["))

        self.say("move it to 2", call("update_event", event_id=event_id, start="2026-12-08T14:00"),
                 AIMessage("Moved to 2 PM."))
        self.assertIn("Tue Dec 8, 2 PM to 3 PM", self.tool_output())      # duration kept

        self.say("cancel lunch", call("delete_event", event_id=event_id),
                 AIMessage("Delete Lunch with Sam on Tuesday at 2?"))
        self.assertIn("Ask the user to confirm", self.tool_output())
        self.assertIsNotNone(self.cal.db.get(event_id))                   # not yet
        self.say("yes", call("delete_event", event_id=event_id, confirmed=True),
                 AIMessage("Deleted."))
        self.assertIsNone(self.cal.db.get(event_id))

    def test_find_and_nothing_scheduled(self):
        self.say("dentist friday at 9", call("add_event", title="Dentist",
                                             start="2026-12-11T09:00"), AIMessage("Done."))
        self.say("when's the dentist?", call("find_events", query="dent"), AIMessage("Friday."))
        self.assertIn("Dentist: Fri Dec 11, 9 AM", self.tool_output())
        self.say("anything on the 25th?", call("list_events", start_date="2026-12-25"),
                 AIMessage("Nothing."))
        self.assertEqual(self.tool_output(), "Nothing scheduled.")

    def test_todo_lists(self):
        with self.cal.db.pool.connection() as conn:
            conn.execute("delete from cal_test.tasks")
        self.say("add milk and eggs to groceries",
                 call("add_task", title="Milk", list_name="Groceries"), AIMessage("Added."))
        self.assertIn("Added to groceries: [", self.tool_output())       # list made on the fly
        self.say("x", call("add_task", title="Eggs", list_name="groceries"), AIMessage("Added."))
        self.say("x", call("add_task", title="File taxes", due="2026-12-31"), AIMessage("Added."))
        self.assertIn("File taxes, due Thu Dec 31, all day", self.tool_output())
        self.say("x", call("add_task", title="Call the bank", due="2026-12-21T10:00"),
                 AIMessage("Added."))
        self.assertIn("due Mon Dec 21, 10 AM", self.tool_output())

        self.say("what lists?", call("list_task_lists"), AIMessage("Two."))
        self.assertEqual(self.tool_output(), "groceries: 2 open, 0 done; to-do: 2 open, 0 done")
        self.say("groceries?", call("list_tasks", list_name="groceries"), AIMessage("Milk, eggs."))
        listed = self.tool_output()
        self.assertTrue(listed.startswith("groceries: [") and listed.index("Milk") < listed.index("Eggs"))
        ids = {t["title"]: t["id"] for t in self.cal.db.tasks()}

        self.say("eggs first", call("move_task", task_id=ids["Eggs"], position=1), AIMessage("Done."))
        self.assertEqual([t["title"] for t in self.cal.db.tasks("groceries")], ["Eggs", "Milk"])
        self.say("got milk", call("complete_task", task_id=ids["Milk"]), AIMessage("Done."))
        self.assertEqual([t["title"] for t in self.cal.db.tasks("groceries")], ["Eggs"])
        self.assertEqual(len(self.cal.db.tasks("groceries", include_done=True)), 2)
        self.say("oops", call("reopen_task", task_id=ids["Milk"]), AIMessage("Reopened."))
        self.assertEqual(len(self.cal.db.tasks("groceries")), 2)

        self.say("taxes go on work", call("update_task", task_id=ids["File taxes"], list_name="work",
                                          clear_due=True), AIMessage("Moved."))
        t = self.cal.db.get_task(ids["File taxes"])
        self.assertEqual((t["list"], t["due_at"]), ("work", None))

        self.say("delete eggs", call("delete_task", task_id=ids["Eggs"]), AIMessage("Sure?"))
        self.assertIn("Ask the user to confirm", self.tool_output())
        self.assertIsNotNone(self.cal.db.get_task(ids["Eggs"]))
        self.say("yes", call("delete_task", task_id=ids["Eggs"], confirmed=True), AIMessage("Deleted."))
        self.assertIsNone(self.cal.db.get_task(ids["Eggs"]))

    def test_bad_times_are_refused(self):
        self.say("x", call("add_event", title="Backwards", start="2026-12-08T14:00",
                           end="2026-12-08T13:00"), AIMessage("Check the times?"))
        self.assertIn("end is before the start", self.tool_output())

    def test_prompt_has_guide_role_and_date_strip(self):
        self.say("hi", AIMessage("Hi."))
        system = self.model.seen[-1][0]
        self.assertIsInstance(system, SystemMessage)
        p = system.content
        self.assertIn("You are cal", p)
        self.assertIn("Your role: scheduler", p)
        self.assertIn("## Morals", p)
        today = datetime.now(NY).date()
        self.assertIn(f"{today:%a} {today.isoformat()} (today)", p)
        self.assertIn((today + timedelta(days=13)).isoformat(), p)
        self.assertNotIn((today + timedelta(days=14)).isoformat(), p)

    def test_conversation_is_per_user(self):
        self.say("remember the code word is apple", AIMessage("Noted."))
        self.cal.handle(Incoming("simon", "tablet", "hello", "simon"))
        humans = [m.content for m in self.model.seen[-1] if m.type == "human"]
        self.assertEqual(humans, ["hello"])                  # tablet's thread, not phone's


@unittest.skipUnless(PG, "set SAH_AGENTS_TEST_PG to test cal")
class LeastPrivilegeSetupTest(unittest.TestCase):
    """The recommended nidavellir setup: cal owns its schema but may not create schemas."""

    def test_setup_with_only_schema_ownership(self):
        from psycopg import connect
        from sah_agents.agents.cal import CalendarDB
        from psycopg_pool import ConnectionPool

        with connect(PG, autocommit=True) as admin:
            admin.execute("drop schema if exists cal_lp cascade")
            admin.execute("drop role if exists cal_lp")
            admin.execute("create role cal_lp login")
            admin.execute("create schema cal_lp authorization cal_lp")
            db_name = admin.execute("select current_database()").fetchone()[0]
            admin.execute(f'revoke create on database "{db_name}" from public, cal_lp')
        dsn = PG.replace("postgres@", "cal_lp@")
        pool = ConnectionPool(dsn, min_size=1, max_size=1, open=True, kwargs={
            "autocommit": True, "prepare_threshold": 0})
        try:
            with pool.connection() as conn:          # confirm the restriction is real
                with self.assertRaises(Exception):
                    conn.execute("create schema if not exists cal_lp")
            CalendarDB(pool, "cal_lp").setup()        # must succeed anyway
            CalendarDB(pool, "cal_lp").setup()        # and again (idempotent)
            with pool.connection() as conn:
                self.assertEqual(conn.execute("select count(*) from cal_lp.events").fetchone()[0], 0)
                self.assertEqual(conn.execute("select count(*) from cal_lp.tasks").fetchone()[0], 0)
        finally:
            pool.close()
            with connect(PG, autocommit=True) as admin:
                admin.execute("drop schema if exists cal_lp cascade")
                admin.execute("drop role if exists cal_lp")


if __name__ == "__main__":
    unittest.main()
