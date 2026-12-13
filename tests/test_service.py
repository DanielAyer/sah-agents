"""Rendered systemd units and the LLM lanes. Needs nothing running.

Set SAH_AGENTS_TEST_PG=postgresql://... to also test the cross-process lane lock in Postgres.
"""

import os
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sah_agents import config, llm, service  # noqa: E402


def cfg_with(**agents):
    cfg = config.defaults()
    cfg["zenoh"]["connect"] = ["tcp/192.168.1.20:7447"]
    cfg["agents"]["simon"]["allow"] = ["192.168.1.20"]     # nidavellir isn't resolvable here
    for name, profile in agents.items():                   # merge, as a config file would
        cfg["agents"].setdefault(name, {}).update(profile)
    return cfg


class RenderTest(unittest.TestCase):
    def units(self, cfg, names):
        return service.render(cfg, agents=names)

    def test_pool_and_ollama(self):
        u = self.units(cfg_with(), ["simon"])
        self.assertIn("AllowedCPUs=6-19", u["agents.slice"])
        self.assertIn("CPUQuota=1000%", u["agents.slice"])
        self.assertIn("MemoryMax=24G", u["agents.slice"])
        self.assertIn("AllowedCPUs=6-11", u["agents-llm.slice"])
        self.assertIn("AllowedCPUs=12-19", u["agents-work.slice"])
        o = u["ollama.service.d/sah-agents.conf"]
        for line in ("Slice=agents-llm.slice", "OLLAMA_HOST=127.0.0.1:11434",
                     "OLLAMA_NUM_PARALLEL=2", "OLLAMA_MAX_LOADED_MODELS=1"):
            self.assertIn(line, o)
        t = u["sah-agent@.service"]
        for line in ("User=sah-agents", "Slice=agents-work.slice", "ProtectHome=yes",
                     "ProtectSystem=strict", "run %i"):
            self.assertIn(line, t)

    def test_ollama_hardening(self):
        cfg = cfg_with()
        o = self.units(cfg, [])["ollama.service.d/sah-agents.conf"]
        for line in ("ProtectSystem=strict", "ProtectHome=yes", "ReadWritePaths=/usr/share/ollama",
                     "DevicePolicy=closed", "DeviceAllow=/dev/nvidiactl rw",
                     "DeviceAllow=/dev/nvidia-uvm rw", "IPAddressAllow=localhost",
                     "IPAddressDeny=10.0.0.0/8"):
            self.assertIn(line, o)
        self.assertNotIn("PrivateDevices", o)                     # would hide the GPU
        cfg["ollama"]["network"] = "local"
        self.assertIn("IPAddressDeny=any", self.units(cfg, [])["ollama.service.d/sah-agents.conf"])
        cfg["ollama"]["harden"] = False
        self.assertNotIn("ProtectSystem", self.units(cfg, [])["ollama.service.d/sah-agents.conf"])

    def test_network_levels(self):
        cfg = cfg_with(
            simon={"network": "lan", "allow": ["192.168.1.30"]},
            quiet={"network": "local", "allow": ["192.168.1.30"]},
            newsy={"network": "internet", "lane": "background", "memory": "2G", "cpu": "300%"})
        u = self.units(cfg, ["simon", "quiet", "newsy"])
        simon = u["sah-agent@simon.service.d/profile.conf"]
        self.assertIn("IPAddressAllow=localhost 192.168.1.20/32 192.168.1.30/32", simon)
        self.assertIn("IPAddressDeny=any", simon)
        self.assertIn("CPUWeight=200", simon)                      # simon's default profile
        quiet = u["sah-agent@quiet.service.d/profile.conf"]        # router only; allow ignored
        self.assertIn("IPAddressAllow=localhost 192.168.1.20/32\n", quiet)
        newsy = u["sah-agent@newsy.service.d/profile.conf"]
        self.assertIn("IPAddressDeny=10.0.0.0/8 172.16.0.0/12 192.168.0.0/16", newsy)
        self.assertIn("IPAddressAllow=localhost 192.168.1.20/32", newsy)
        self.assertIn("MemoryMax=2G", newsy)
        self.assertIn("CPUQuota=300%", newsy)
        self.assertNotIn("CPUQuota", simon)

    def test_config_accepts_new_connections_and_profiles(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.toml"
            config.set_value("db.connections.cal", "postgresql://cal@nidavellir/home", path)
            config.set_value("cal.db", "cal", path)
            config.set_value("agents.sam.network", "internet", path)
            config.edit_list("agents.sam.connect", "printer:9100", True, path)
            cfg = config.load(path)
            self.assertEqual(cfg["db"]["connections"]["cal"], "postgresql://cal@nidavellir/home")
            self.assertEqual(cfg["cal"]["db"], "cal")
            self.assertEqual(config.agent_profile(cfg, "sam")["network"], "internet")
            self.assertEqual(config.agent_profile(cfg, "sam")["connect"], ["printer:9100"])
            with self.assertRaises(KeyError):
                config.set_value("db.typo", "x", path)
            with self.assertRaises(KeyError):
                config.set_value("agents.sam.nonsense", "x", path)

    def test_release_phrase_from_name(self):
        cfg = config.defaults()
        self.assertEqual(config.release_phrase(cfg), "user out")
        cfg["user"]["name"] = "Dan"
        self.assertEqual(config.release_phrase(cfg), "Dan out")
        cfg["simon"]["release_phrase"] = "over and out"
        self.assertEqual(config.release_phrase(cfg), "over and out")

    def test_bad_profile_and_unresolvable_host(self):
        with self.assertRaises(ValueError):
            config.agent_profile(cfg_with(x={"network": "everywhere"}), "x")
        with self.assertRaisesRegex(RuntimeError, "cannot resolve"):
            self.units(cfg_with(simon={"network": "lan", "allow": ["no-such-host.invalid"]}),
                       ["simon"])


class SlowModel:
    def __init__(self):
        self.active = 0
        self.peak = 0
        self.lock = threading.Lock()

    def bind_tools(self, tools):
        return self

    def invoke(self, *_):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.3)
        with self.lock:
            self.active -= 1
        return "done"


class LaneTest(unittest.TestCase):
    store = "memory"

    def cfg(self):
        cfg = config.defaults()
        if self.store == "memory":
            cfg["db"]["store"] = "memory"
        else:
            cfg["db"]["connections"]["local"] = self.store
            cfg["db"]["store"] = "local"
        return cfg

    def run_two(self, lane_a, lane_b):
        cfg = self.cfg()
        model = SlowModel()
        a = llm.Gated(model, llm.lane_gate(cfg, lane_a)).bind_tools([])
        b = llm.Gated(model, llm.lane_gate(cfg, lane_b)).bind_tools([])
        threads = [threading.Thread(target=m.invoke, args=("x",)) for m in (a, b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return model.peak

    def test_background_calls_take_turns(self):
        self.assertEqual(self.run_two("background", "background"), 1)

    def test_interactive_never_waits(self):
        self.assertEqual(self.run_two("interactive", "background"), 2)
        self.assertEqual(self.run_two("interactive", "interactive"), 2)


@unittest.skipUnless(os.environ.get("SAH_AGENTS_TEST_PG"), "set SAH_AGENTS_TEST_PG to test Postgres")
class PostgresLaneTest(LaneTest):
    store = os.environ.get("SAH_AGENTS_TEST_PG", "")

    @classmethod
    def tearDownClass(cls):
        from sah_agents import db
        db.close_all()


if __name__ == "__main__":
    unittest.main()


class LlmAndEnabledAgentsTest(unittest.TestCase):
    def test_only_enabled_agents_get_units_and_rules(self):
        from sah_agents import firewall
        cfg = config.defaults()
        cfg["zenoh"]["connect"] = ["tcp/192.168.1.20:7447"]
        cfg["agents"]["simon"]["allow"] = ["192.168.1.20"]
        u = service.render(cfg)
        self.assertIn("sah-agent@simon.service.d/profile.conf", u)
        self.assertNotIn("sah-agent@cal.service.d/profile.conf", u)       # simon only by default
        self.assertNotIn("agent_cal", firewall.render(cfg))
        cfg["service"]["agents"] = ["simon", "cal"]
        cfg["agents"]["cal"]["allow"] = ["192.168.1.20"]
        self.assertIn("sah-agent@cal.service.d/profile.conf", service.render(cfg))
        cfg["service"]["agents"] = ["simon", "nobody"]
        with self.assertRaisesRegex(ValueError, "nobody"):
            service.render(cfg)

    def test_remote_llm_is_allowed_for_every_agent(self):
        from sah_agents import firewall, llm
        cfg = config.defaults()
        cfg["zenoh"]["connect"] = ["tcp/192.168.1.20:7447"]
        cfg["agents"]["simon"]["allow"] = ["192.168.1.20"]
        cfg["llm"].update(provider="openai", base_url="http://192.168.1.30:8080/v1", model="m")
        self.assertEqual(llm.endpoint(cfg), "http://192.168.1.30:8080/v1")
        simon = service.render(cfg)["sah-agent@simon.service.d/profile.conf"]
        self.assertIn("192.168.1.30/32", simon)
        rules = firewall.render(cfg)
        self.assertIn("ip daddr 192.168.1.30 tcp dport 8080 accept", rules)
        cfg["llm"]["base_url"] = "http://localhost:8080/v1"                 # local: nothing extra
        self.assertNotIn("8080", firewall.render(cfg))

    def test_openai_provider_model_and_check(self):
        import http.server
        import json as _json
        import tempfile
        import threading
        from sah_agents import llm

        seen = {}

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen["auth"] = self.headers.get("Authorization")
                body = _json.dumps({"data": [{"id": "my-model"}]}).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        with tempfile.NamedTemporaryFile("w", suffix=".key") as key:
            key.write("sk-test\n")
            key.flush()
            cfg = config.defaults()
            cfg["llm"].update(provider="openai", base_url=f"http://127.0.0.1:{srv.server_port}/v1",
                              model="my-model", api_key_file=key.name)
            self.assertEqual(llm.check(cfg), (True, f"my-model at http://127.0.0.1:{srv.server_port}/v1"))
            self.assertEqual(seen["auth"], "Bearer sk-test")
            cfg["llm"]["model"] = "other"
            self.assertFalse(llm.check(cfg)[0])
            model = llm.chat_model(cfg)
            self.assertEqual(type(model).__name__, "ChatOpenAI")
        srv.shutdown()
