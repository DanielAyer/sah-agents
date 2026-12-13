"""The agents' Postgres roles (pgroles.render) run against a real Postgres.

Set SAH_AGENTS_TEST_PG to a superuser DSN; psql must be installed. The test uses
role names prefixed t_ and its own group name so it can't touch real roles.
"""

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sah_agents import config, pgroles  # noqa: E402

PG = os.environ.get("SAH_AGENTS_TEST_PG", "")


class RenderTest(unittest.TestCase):
    def test_keeps_other_lines_and_passwords(self):
        cfg = config.defaults()
        old = ["nidavellir:5432:*:eitri:secret", "127.0.0.1:5433:*:simon:keepme",
               "127.0.0.1:5433:*:gone:x"]
        sql, pgpass = pgroles.render(cfg, ["simon", "cal"], old)
        lines = pgpass.splitlines()
        self.assertIn("nidavellir:5432:*:eitri:secret", lines)
        self.assertIn("127.0.0.1:5433:*:simon:keepme", lines)
        self.assertFalse(any(l.startswith("127.0.0.1:5433:*:gone:") for l in lines))
        cal = [l for l in lines if l.startswith("127.0.0.1:5433:*:cal:")]
        self.assertEqual(len(cal), 1)
        self.assertGreater(len(cal[0].split(":")[-1]), 20)
        self.assertIn("ALTER ROLE \"simon\" SET role = 'agents';", sql)
        self.assertIn("NOT (m.rolname = ANY (ARRAY['simon', 'cal']::text[]))", sql)


@unittest.skipUnless(PG and shutil.which("psql"), "set SAH_AGENTS_TEST_PG (and install psql)")
class RolesOnPostgresTest(unittest.TestCase):
    GROUP = "t_agents"

    def psql(self, sql, dsn=PG):
        return subprocess.run(["psql", "-X", "-q", "-At", dsn], input=sql, text=True,
                              capture_output=True, check=False)

    def setUp(self):
        self._group = pgroles.GROUP
        pgroles.GROUP = self.GROUP
        self.cleanup()

    def tearDown(self):
        self.cleanup()
        pgroles.GROUP = self._group

    def cleanup(self):
        self.psql(f"DROP DATABASE IF EXISTS {self.GROUP};\n"
                  "DROP DATABASE IF EXISTS t_garden;\n"
                  + "".join(f"DROP ROLE IF EXISTS {r};\n" for r in ("t_simon", "t_eitri", self.GROUP)))

    def login(self, role, db):
        from psycopg.conninfo import conninfo_to_dict, make_conninfo
        d = conninfo_to_dict(PG)
        d.update(user=role, dbname=db)
        return make_conninfo(**d)

    def test_open_by_default(self):
        cfg = config.defaults()
        cfg["db"]["connections"]["agents"] = "host=127.0.0.1 port=5432 dbname=t_agents"
        sql, _ = pgroles.render(cfg, ["t_simon", "t_eitri"], [])
        for _ in range(2):                                  # safe to repeat
            r = self.psql(sql)
            self.assertEqual(r.returncode, 0, r.stderr)
        r = self.psql("select current_user; create table notes (t text); insert into notes values ('hi');",
                      self.login("t_simon", "t_agents"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("t_agents", r.stdout)                 # switched to the group on login
        r = self.psql("select t from notes; create database t_garden;", self.login("t_eitri", "t_agents"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("hi", r.stdout)                       # another agent reads it
        r = self.psql("select pg_get_userbyid(datdba) from pg_database where datname = 't_garden'")
        self.assertEqual(r.stdout.strip(), "t_agents")       # owned by the group
        r = self.psql("select rolsuper or rolcreaterole from pg_roles where rolname = 't_simon'")
        self.assertEqual(r.stdout.strip(), "f")
        # Disable t_eitri: it loses its login, keeps its role.
        sql, _ = pgroles.render(cfg, ["t_simon"], [])
        self.assertEqual(self.psql(sql).returncode, 0)
        r = self.psql("select rolcanlogin from pg_roles where rolname = 't_eitri'")
        self.assertEqual(r.stdout.strip(), "f")


if __name__ == "__main__":
    unittest.main()
