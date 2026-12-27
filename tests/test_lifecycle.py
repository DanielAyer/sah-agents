"""On-demand start/stop: sah-agents (session), up, down, status. Uses a stand-in systemctl."""

import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sah_agents import config, lifecycle  # noqa: E402


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = Path(self.tmp, "state")
        self.state.mkdir()
        self.log = Path(self.tmp, "log")
        self.env = {"SAH_AGENTS_SYSTEMCTL": str(ROOT / "tests/fake_systemctl"),
                    "FAKE_LOG": str(self.log), "FAKE_STATE": str(self.state),
                    "FAKE_UNITS": "sah-agents-firewall.service ollama.service"}
        self.old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        self.cfg = config.defaults()
        self.cfg["service"]["agents"] = ["simon", "cal"]

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def calls(self, verb):
        return [l.split()[1:] for l in self.log.read_text().splitlines() if l.split()[0] == verb]

    def test_units_in_start_order(self):
        self.assertEqual(lifecycle.units(self.cfg), [
            "sah-agents-firewall.service", "ollama.service",
            "sah-agent@cal.service", "sah-agent@simon.service"])
        self.cfg["ollama"]["base_url"] = "http://192.168.20.3:11434"      # remote Ollama: not ours
        self.assertNotIn("ollama.service", lifecycle.units(self.cfg))
        self.cfg["service"]["firewall"] = False
        self.assertNotIn("sah-agents-firewall.service", lifecycle.units(self.cfg))

    def test_agents_postgres_instance_starts_before_agents(self):
        # An instance unit has no unit file of its own; its template does.
        self.cfg["service"]["db_unit"] = "postgresql@18-agents.service"
        self.assertNotIn("postgresql@18-agents.service", lifecycle.units(self.cfg))
        os.environ["FAKE_UNITS"] += " postgresql@.service"
        us = lifecycle.units(self.cfg)
        self.assertIn("postgresql@18-agents.service", us)
        self.assertLess(us.index("postgresql@18-agents.service"), us.index("sah-agent@simon.service"))

    def test_agents_postgres_starts_before_the_agents(self):
        self.cfg["service"]["db_unit"] = "postgresql@18-agents.service"
        self.assertNotIn("postgresql@18-agents.service", lifecycle.units(self.cfg))
        os.environ["FAKE_UNITS"] += " postgresql@18-agents.service"
        us = lifecycle.units(self.cfg)
        self.assertLess(us.index("postgresql@18-agents.service"),
                        us.index("sah-agent@simon.service"))

    def test_extra_units_only_if_installed(self):
        self.cfg["service"]["extra_units"] = ["at-home-hub.service"]
        self.assertNotIn("at-home-hub.service", lifecycle.units(self.cfg))
        os.environ["FAKE_UNITS"] += " at-home-hub.service"
        self.assertEqual(lifecycle.units(self.cfg)[-1], "at-home-hub.service")
        os.environ["SAH_AGENTS_KEEP"] = "at-home-hub.service"
        try:
            self.assertNotIn("at-home-hub.service", lifecycle.units(self.cfg))
        finally:
            os.environ.pop("SAH_AGENTS_KEEP")

    def test_apply_checks_config_then_runs_helper(self):
        helper = Path(self.tmp, "apply")
        helper.write_text(f"#!/bin/sh\necho applied >> {self.log}\n")
        helper.chmod(0o755)
        os.environ["SAH_AGENTS_APPLY"] = str(helper)
        try:
            bad = config.defaults()
            bad["service"]["app_dir"] = "/opt/x\nUser=root"
            with self.assertRaises(ValueError):
                lifecycle.apply(bad)
            self.assertFalse(self.log.exists())
            if os.geteuid() == 0:                 # the sandbox runs as root: no pkexec needed
                self.assertEqual(lifecycle.apply(self.cfg), 0)
                self.assertIn("applied", self.log.read_text())
        finally:
            os.environ.pop("SAH_AGENTS_APPLY")

    def test_up_down_status(self):
        self.assertEqual(lifecycle.status(self.cfg), 3)
        self.assertEqual(lifecycle.up(self.cfg), 0)
        self.assertEqual(self.calls("start"), [lifecycle.units(self.cfg)])
        self.assertEqual(lifecycle.status(self.cfg), 0)
        self.assertEqual(lifecycle.down(self.cfg), 0)
        self.assertEqual(self.calls("stop"), [list(reversed(lifecycle.units(self.cfg)))])
        self.assertEqual(list(self.state.iterdir()), [])

    def test_session_stops_everything_when_it_ends(self):
        cfg_file = Path(self.tmp, "c.toml")
        cfg_file.write_text('[service]\nagents = ["simon"]\n')
        env = dict(os.environ, SAH_AGENTS_CONFIG=str(cfg_file), SAH_AGENTS_NO_FOLLOW="1",
                   PYTHONPATH=str(ROOT))
        p = subprocess.Popen([sys.executable, "-m", "sah_agents"], env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        deadline = time.time() + 15
        while time.time() < deadline and not Path(self.state, "sah-agent@simon.service").exists():
            time.sleep(0.1)
        self.assertTrue(Path(self.state, "sah-agent@simon.service").exists())
        p.send_signal(signal.SIGINT)                       # Ctrl-C
        out, _ = p.communicate(timeout=15)
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("Stopping...", out)
        self.assertEqual(list(self.state.iterdir()), [])     # everything down again


if __name__ == "__main__":
    unittest.main()
