"""The per-agent nftables ruleset and the unit lines that feed it."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sah_agents import config, firewall, service  # noqa: E402

ROUTER = "192.168.1.20"


def cfg_with(**agents):
    cfg = config.defaults()
    cfg["zenoh"]["connect"] = [f"tcp/{ROUTER}:7447"]
    cfg["db"]["connections"]["nidavellir"] = f"postgresql://dan@{ROUTER}:5432/dan"
    for name in ("simon", "cal"):
        cfg["agents"][name]["allow"] = [ROUTER]
    for name, profile in agents.items():
        cfg["agents"].setdefault(name, {}).update(profile)
    return cfg


def chain(ruleset, name):
    start = ruleset.index(f"chain {name} ")
    return ruleset[start:ruleset.index("  }", start)]


class FirewallTest(unittest.TestCase):
    def test_least_privilege_per_agent(self):
        r = firewall.render(cfg_with(), ["simon", "cal"])
        simon, cal = chain(r, "agent_simon"), chain(r, "agent_cal")
        self.assertIn(f"ip daddr {ROUTER} tcp dport 7447 accept", simon)     # everyone: router
        self.assertIn(f"ip daddr {ROUTER} tcp dport 7447 accept", cal)
        self.assertIn(f"ip daddr {ROUTER} tcp dport 5432 accept", cal)       # cal uses that db
        self.assertNotIn("5432", simon)                                     # simon doesn't
        for c in (simon, cal):
            self.assertIn("jump common", c)
            self.assertTrue(c.rstrip().endswith("counter drop"))
            self.assertNotIn("dport { 80, 443 }", c)
        common = chain(r, "common")
        self.assertIn('oif "lo" udp dport 53 accept', common)
        self.assertIn('oif "lo" ip daddr 127.0.0.1 tcp dport 11434 accept', common)

    def test_internet_connect_and_unknowns(self):
        cfg = cfg_with(newsy={"network": "internet", "connect": ["192.168.1.50:9100",
                                                                  "192.168.1.51:161/udp"]})
        r = firewall.render(cfg, ["newsy"])
        newsy = chain(r, "agent_newsy")
        self.assertIn("ip daddr != @private4 tcp dport { 80, 443 } accept", newsy)
        self.assertIn("ip daddr 192.168.1.50 tcp dport 9100 accept", newsy)
        self.assertIn("ip daddr 192.168.1.51 udp dport 161 accept", newsy)
        self.assertIn('socket cgroupv2 level 1 "agents.slice" counter drop', r)   # fail closed
        with self.assertRaises(ValueError):
            firewall.render(cfg_with(bad={"connect": ["nohostport"]}), ["bad"])

    def test_ollama_local_with_pull_window(self):
        llm = chain(firewall.render(cfg_with(), []), "llm")
        self.assertNotIn('oif "lo" accept', llm)           # not all of loopback: other local services
        self.assertIn(f'tcp dport {{ 11434, {firewall.ephemeral_range()} }} accept', llm)
        self.assertNotIn("5432", llm)
        self.assertIn("ip daddr != @private4 tcp dport @pull_window accept", llm)
        self.assertTrue(llm.rstrip().endswith("counter drop"))

    def test_ephemeral_range(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("40000\t50000\n")
        self.assertEqual(firewall.ephemeral_range(f.name), "40000-50000")
        self.assertEqual(firewall.ephemeral_range("/nonexistent"), "32768-60999")

    def test_units_feed_the_sets(self):
        u = service.render(cfg_with(), agents=["simon", "cal"])
        self.assertIn("""ExecStartPre=+/usr/sbin/nft add element inet sah_agents agent_cal """
                      """'{ "agents.slice/agents-work.slice/sah-agent@cal.service" }'""",
                      u["sah-agent@cal.service.d/profile.conf"])
        self.assertIn('llm \'{ "agents.slice/agents-llm.slice/ollama.service" }\'',
                      u["ollama.service.d/sah-agents.conf"])
        for name in ("sah-agent@.service", "ollama.service.d/sah-agents.conf"):
            self.assertIn("Requires=sah-agents-firewall.service", u[name])
            self.assertIn("PartOf=sah-agents-firewall.service", u[name])
        self.assertIn("ExecStart=/usr/sbin/nft -f /etc/sah-agents/firewall.nft",
                      u["sah-agents-firewall.service"])
        cfg = cfg_with()
        cfg["service"]["firewall"] = False
        u = service.render(cfg, agents=["simon"])
        self.assertNotIn("sah-agents-firewall.service", u)
        self.assertNotIn("nft", u["sah-agent@simon.service.d/profile.conf"])

    @unittest.skipUnless(shutil.which("nft") and os.geteuid() == 0, "needs nft and root")
    def test_nft_accepts_the_ruleset(self):
        r = firewall.render(cfg_with(newsy={"network": "internet"}), ["simon", "cal", "newsy"])
        # The catch-all names agents.slice's cgroup, which only exists on the real host.
        r = "\n".join(l for l in r.splitlines() if 'level 1 "agents.slice"' not in l)
        with tempfile.NamedTemporaryFile("w", suffix=".nft") as f:
            f.write(r)
            f.flush()
            check = subprocess.run(["nft", "-c", "-f", f.name], capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)


if __name__ == "__main__":
    unittest.main()
