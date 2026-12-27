"""Agents defined as role + tool packs, config validation, and the dbbuilder pack.

The dbbuilder tests need Postgres: set SAH_AGENTS_TEST_PG=postgresql://... (a
superuser DSN; the tests create a CREATEDB role like the real eitri role).
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sah_agents import agents, config, db, service, firewall  # noqa: E402
from sah_agents.packs.dbbuilder import split_sql, ALLOWED  # noqa: E402
from sah_agents.runner import AgentContext  # noqa: E402
from sah_agents.validate import validate  # noqa: E402

PG = os.environ.get("SAH_AGENTS_TEST_PG", "")

EITRI = """name = "eitri"
description = "Builder."
role = "Your role: builder."
packs = ["dbbuilder"]

[pack.dbbuilder]
targets = ["local", "nidavellir"]
"""


def cfg_with_dir(tmp):
    cfg = config.defaults()
    cfg["db"]["store"] = "memory"
    cfg["service"]["agents_dir"] = tmp
    cfg["service"]["inbox"] = tmp + "/inbox"
    cfg["db"]["connections"]["nidavellir"] = "host=192.168.20.4 port=5440 dbname=postgres user=eitri"
    cfg["zenoh"]["connect"] = ["tcp/192.168.20.3:7447"]     # nidavellir isn't resolvable here
    cfg["agents"]["simon"]["allow"] = ["192.168.20.3"]
    return cfg


class DefinedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = cfg_with_dir(self.tmp)

    def write(self, name, text):
        Path(self.tmp, name).write_text(text)

    def test_listed_and_loaded(self):
        self.write("eitri.toml", EITRI)
        self.assertIn("eitri", agents.names(self.cfg))
        cls = agents.load("eitri", self.cfg)
        self.assertEqual(cls.ROLE, "Your role: builder.")
        self.assertEqual(agents.connections(self.cfg, "eitri"), ["local", "nidavellir"])

    def test_bad_definitions_rejected(self):
        for text, why in [
            (EITRI.replace('"eitri"', '"Eitri"'), "name"),
            (EITRI.replace('"dbbuilder"]', '"shell"]'), "unknown pack"),
            (EITRI + "bogus = 1\n", "[pack.dbbuilder]"),
            (EITRI.replace('"eitri"', '"simon"'), "built-in"),
        ]:
            self.write("eitri.toml", text)
            with self.assertRaises(ValueError, msg=why):
                agents.defined(self.cfg)
        self.write("eitri.toml", EITRI.replace('name = "eitri"', 'name = "brokkr"'))
        with self.assertRaisesRegex(ValueError, "file name"):
            agents.defined(self.cfg)

    def test_service_allows_pack_databases(self):
        self.write("eitri.toml", EITRI)
        self.cfg["service"]["agents"] = ["simon", "eitri"]
        self.cfg["db"]["store"] = "agents"
        units = service.render(self.cfg)
        self.assertIn("sah-agent@eitri.service.d/profile.conf", units)
        self.assertIn("192.168.20.4", units["sah-agent@eitri.service.d/profile.conf"])
        fw = firewall.render(self.cfg)
        self.assertIn("ip daddr 192.168.20.4 tcp dport 5440 accept", fw)          # key=value DSN, own port
        self.assertIn('oif "lo" ip daddr 127.0.0.1 tcp dport 5433 accept', fw)    # the agents' Postgres
        self.assertNotIn("dport 5432 accept", fw)                                 # never the main Postgres

    def test_tools(self):
        self.write("eitri.toml", EITRI)
        store, saver = db.open_memory(self.cfg)
        ctx = AgentContext("eitri", self.cfg, None, store, saver)
        agent = agents.load("eitri", self.cfg)(ctx, model=_Model())
        names = [t.name for t in agent.tools()]
        self.assertEqual(names, ["list_targets", "list_databases", "create_database", "list_inbox",
                                 "preview_file", "create_tables", "import_csv", "describe"])
        tools = {t.name: t for t in agent.tools()}
        self.assertIn("local, nidavellir", tools["list_targets"].invoke({}))
        self.assertIn("doesn't exist", tools["list_inbox"].invoke({}))
        self.assertIn("Can't", tools["create_database"].invoke({"target": "mars", "name": "x"}))
        self.assertIn("Can't", tools["preview_file"].invoke({"file": "../../etc/passwd"}))


class _Model:
    def bind_tools(self, tools):
        return self


class ValidateTest(unittest.TestCase):
    def test_defaults_pass(self):
        validate(config.defaults())

    def test_injection_refused(self):
        bad = [
            ("service", "app_dir", "/opt/x\nExecStartPre=/bin/sh"),
            ("service", "user", "root\n"),
            ("service", "agent_cpus", "1-3 ; x"),
            ("service", "pool_memory_max", "24G\nUser=root"),
            ("ollama", "home", "/usr/share/ollama dir"),
            ("ollama", "base_url", "http://x\n"),
        ]
        for section, key, value in bad:
            cfg = config.defaults()
            cfg[section][key] = value
            with self.assertRaises(ValueError, msg=f"{section}.{key}"):
                validate(cfg)
        cfg = config.defaults()
        cfg["agents"]["simon"]["allow"] = ["nidavellir\nUser=root"]
        with self.assertRaises(ValueError):
            service.render(cfg)
        cfg = config.defaults()
        cfg["agents"]["simon"]["memory"] = "1G\nUser=root"
        with self.assertRaises(ValueError):
            firewall.render(cfg)
        cfg = config.defaults()
        cfg["service"]["extra_units"] = ["at-home-hub.service", "x.service\n"]
        with self.assertRaises(ValueError):
            validate(cfg)


class SqlTest(unittest.TestCase):
    def test_split_and_allow(self):
        text = """-- people
create table people (id int primary key, note text default 'a;b');
CREATE INDEX people_note on people (note);
drop table people;
"""
        stmts = split_sql(text)
        self.assertEqual(len(stmts), 3)
        self.assertTrue(ALLOWED.match(stmts[0]) and ALLOWED.match(stmts[1]))
        self.assertFalse(ALLOWED.match(stmts[2]))
        self.assertFalse(ALLOWED.match("alter table people drop column note"))
        self.assertTrue(ALLOWED.match("alter table people add column age int"))


@unittest.skipUnless(PG, "set SAH_AGENTS_TEST_PG to test dbbuilder")
class DbBuilderTest(unittest.TestCase):
    ROLE = "eitri_test"
    DB = "eitri_test_db"

    @classmethod
    def setUpClass(cls):
        from psycopg import connect
        from psycopg.conninfo import conninfo_to_dict, make_conninfo
        with connect(PG, autocommit=True) as admin:
            admin.execute(f"drop database if exists {cls.DB}")
            admin.execute(f"drop role if exists {cls.ROLE}")
            admin.execute(f"create role {cls.ROLE} login createdb password 'x'")
        parts = conninfo_to_dict(PG)
        parts.update(user=cls.ROLE, password="x", dbname="postgres")
        parts.setdefault("host", "127.0.0.1")
        cls.tmp = tempfile.mkdtemp()
        cls.cfg = cfg_with_dir(cls.tmp)
        cls.cfg["db"]["connections"]["local"] = make_conninfo(**parts)
        Path(cls.tmp, "eitri.toml").write_text(EITRI.replace('"local", "nidavellir"', '"local"'))
        inbox = Path(cls.cfg["service"]["inbox"])
        inbox.mkdir()
        (inbox / "people.sql").write_text(
            "create table people (id int primary key, name text, born date);\n"
            "comment on table people is 'from the inbox';\n")
        (inbox / "evil.sql").write_text("create table x (id int); drop database postgres;")
        (inbox / "people.csv").write_text("id,name,born\n1,Ada,1815-12-10\n2,Alan,1912-06-23\n")
        store, saver = db.open_memory(cls.cfg)
        ctx = AgentContext("eitri", cls.cfg, None, store, saver)
        agent = agents.load("eitri", cls.cfg)(ctx, model=_Model())
        cls.t = {t.name: t for t in agent.tools()}

    @classmethod
    def tearDownClass(cls):
        from psycopg import connect
        with connect(PG, autocommit=True) as admin:
            admin.execute(f"drop database if exists {cls.DB}")
            admin.execute(f"drop role if exists {cls.ROLE}")

    def call(self, tool_name, **args):
        return self.t[tool_name].invoke(args)

    def test_build_flow(self):
        self.assertIn("Ask the user to confirm",
                      self.call("create_database", target="local", name=self.DB))
        self.assertNotIn(self.DB, self.call("list_databases", target="local"))
        self.assertIn("Created", self.call("create_database", target="local", name=self.DB,
                                           confirmed=True))
        self.assertIn(f"{self.DB} (agents')", self.call("list_databases", target="local"))
        self.assertIn("people.csv", self.call("list_inbox"))
        self.assertIn("1,Ada", self.call("preview_file", file="people.csv"))
        self.assertIn("refused", self.call("create_tables", target="local", database=self.DB,
                                           schema_file="evil.sql", confirmed=True))
        self.assertIn("2 statement", self.call("create_tables", target="local", database=self.DB,
                                               schema_file="people.sql"))
        self.assertIn("Ran 2", self.call("create_tables", target="local", database=self.DB,
                                         schema_file="people.sql", confirmed=True))
        plan = self.call("import_csv", target="local", database=self.DB, table="people",
                         file="people.csv")
        self.assertIn("2 row(s)", plan)
        self.assertIn("Imported 2", self.call("import_csv", target="local", database=self.DB,
                                              table="people", file="people.csv", confirmed=True))
        self.assertIn("people: id integer, name text, born date",
                      self.call("describe", target="local", database=self.DB))
        self.assertIn("Can't", self.call("create_database", target="local", name="Bad Name",
                                         confirmed=True))


if __name__ == "__main__":
    unittest.main()
