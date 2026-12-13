"""Per-agent outbound firewall (nftables), rendered from config.

    sah-agents firewall show          print the ruleset
    sah-agents ollama pull MODEL      open 443 for Ollama just for the pull

One table, inet sah_agents, separate from ufw/firewalld (it never touches their
rules). Everything is matched by cgroup, i.e. by which service opened the socket:

  - Each agent has a set (agent_<name>). Its unit adds its own cgroup to that set
    in ExecStartPre (as root), so the rule follows the service across restarts.
  - Each agent's chain allows: replies on connections it opened; DNS and Ollama on
    localhost; the Zenoh router; the store database if it's on TCP; databases the
    agent uses ([<agent>].db); its profile's `connect` entries; and, for
    network = "internet", ports 80/443 to public addresses. Everything else drops.
  - Ollama (set llm) may use loopback DNS, its own port, and the ephemeral port
    range where its model runners listen; not other local services (they listen
    on fixed, lower ports). `sah-agents ollama pull` puts 443 in
    the pull_window set with a timeout, so the kernel closes it again even if the
    pull is interrupted.
  - Anything else in agents.slice that isn't in a set is dropped: unknown or
    misconfigured services fail closed.

The systemd IPAddressAllow/Deny lists stay on as a second layer.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

from . import config as config_mod
from .service import PRIVATE, _host_of_dsn, _host_of_endpoint, resolve

TABLE = "sah_agents"
NFT = "/usr/sbin/nft"
LEVEL = 3                                   # agents.slice/<sub>.slice/<unit>
PRIVATE4 = [p for p in PRIVATE if ":" not in p]
PRIVATE6 = [p for p in PRIVATE if ":" in p]


def set_name(agent: str) -> str:
    return "agent_" + agent.replace("-", "_")


def cgroup_path(agent: str | None = None) -> str:
    if agent is None:
        return "agents.slice/agents-llm.slice/ollama.service"
    return f"agents.slice/agents-work.slice/sah-agent@{agent}.service"


def add_element_cmd(agent: str | None) -> str:
    """The ExecStartPre= line that puts a service's cgroup in its set."""
    name = "llm" if agent is None else set_name(agent)
    return f"+{NFT} add element inet {TABLE} {name} '{{ \"{cgroup_path(agent)}\" }}'"


def _endpoint(host: str, port: int, proto: str = "tcp") -> tuple[str, int, str]:
    return host, int(port), proto


def _parse_connect(entry: str) -> tuple[str, int, str]:
    """'printer:9100' or 'printer:161/udp' -> (host, port, proto)."""
    proto = "tcp"
    if entry.endswith(("/udp", "/tcp")):
        entry, proto = entry[:-4], entry[-3:]
    host, _, port = entry.rpartition(":")
    if not host or not port.isdigit():
        raise ValueError(f"connect entries look like host:port or host:port/udp, not {entry!r}")
    return host.strip("[]"), int(port), proto


def _dsn_endpoint(dsn: str) -> tuple[str, int, str] | None:
    from .service import dsn_host_port
    host, port = dsn_host_port(dsn)
    if not host:
        return None                                    # Unix socket: not network traffic
    return _endpoint(host, port)


def endpoints(cfg: dict, agent: str) -> list[tuple[str, int, str]]:
    """Every (host, port, proto) this agent may open, besides DNS/Ollama/internet."""
    out = []
    for e in cfg["zenoh"]["connect"]:
        host = _host_of_endpoint(e)
        port = int(e.rsplit(":", 1)[1]) if ":" in e.split("/", 1)[-1] else 7447
        out.append(_endpoint(host, port, "udp" if e.startswith("udp/") else "tcp"))
    conns = cfg["db"]["connections"]
    store = cfg["db"]["store"]
    if store in conns and conns[store]:
        ep = _dsn_endpoint(conns[store])
        if ep:
            out.append(ep)
    from .agents import connections
    for name in connections(cfg, agent):            # databases this agent uses
        if conns.get(name):
            ep = _dsn_endpoint(conns[name])
            if ep:
                out.append(ep)
    from . import llm
    from .service import llm_host
    if llm_host(cfg):                                   # a model server elsewhere
        u = urlparse(llm.endpoint(cfg))
        out.append(_endpoint(u.hostname, u.port or (443 if u.scheme == "https" else 80)))
    for entry in config_mod.agent_profile(cfg, agent).get("connect", []):
        out.append(_parse_connect(entry))
    return out


def _rules_for(eps: list[tuple[str, int, str]]) -> list[str]:
    lines = []
    for host, port, proto in eps:
        if host in ("localhost", "127.0.0.1", "::1"):
            lines.append(f'oif "lo" ip daddr 127.0.0.1 {proto} dport {port} accept')
            continue
        for ip in resolve(host):
            fam = "ip6" if ":" in ip else "ip"
            ip = str(ipaddress.ip_network(ip, strict=False).network_address) if "/" in ip else ip
            lines.append(f"{fam} daddr {ip} {proto} dport {port} accept")
    return list(dict.fromkeys(lines))                  # de-duplicate, keep order


def ephemeral_range(path: str = "/proc/sys/net/ipv4/ip_local_port_range") -> str:
    """The kernel's range for random ports ('32768-60999'): where Ollama's runners listen."""
    try:
        lo, hi = (int(x) for x in open(path).read().split())
        if 1024 <= lo < hi <= 65535:
            return f"{lo}-{hi}"
    except (OSError, ValueError):
        pass
    return "32768-60999"


def render(cfg: dict, agents: list[str] | None = None) -> str:
    from .validate import validate
    validate(cfg)
    from .service import enabled_agents
    names = agents if agents is not None else enabled_agents(cfg)
    ollama_port = urlparse(cfg["ollama"]["base_url"]).port or 11434
    out = [
        "# sah-agents outbound firewall. Written by install.sh --service from the config;",
        "# edit the config and re-run instead of editing this file.",
        f"table inet {TABLE}",
        f"delete table inet {TABLE}",
        f"table inet {TABLE} {{",
        f"  set private4 {{ type ipv4_addr; flags interval; elements = {{ {', '.join(PRIVATE4)} }}; }}",
        f"  set private6 {{ type ipv6_addr; flags interval; elements = {{ {', '.join(PRIVATE6)} }}; }}",
        "  set llm { type cgroupsv2; }",
        "  set pull_window { type inet_service; flags timeout; }",
    ]
    out += [f"  set {set_name(a)} {{ type cgroupsv2; }}" for a in names]
    out += ["",
            "  chain output {",
            "    type filter hook output priority filter; policy accept;"]
    out += [f"    socket cgroupv2 level {LEVEL} @{set_name(a)} jump {set_name(a)}" for a in names]
    out += [f"    socket cgroupv2 level {LEVEL} @llm jump llm",
            '    socket cgroupv2 level 1 "agents.slice" counter drop    # anything else in the pool',
            "  }",
            "",
            "  chain common {",
            "    ct state established,related accept",
            '    oif "lo" udp dport 53 accept',
            '    oif "lo" tcp dport 53 accept',
            f'    oif "lo" ip daddr 127.0.0.1 tcp dport {ollama_port} accept',
            "  }",
            "",
            "  chain llm {",
            "    ct state established,related accept",
            '    oif "lo" udp dport 53 accept',
            '    oif "lo" tcp dport 53 accept',
            f'    oif "lo" ip daddr 127.0.0.1 tcp dport {{ {ollama_port}, {ephemeral_range()} }} accept'
            '    # itself and its runners',
            "    ip daddr != @private4 tcp dport @pull_window accept",
            "    ip6 daddr != @private6 tcp dport @pull_window accept",
            '    limit rate 6/minute log prefix "sah-agents drop ollama: " level info',
            "    counter drop",
            "  }"]
    for a in names:
        p = config_mod.agent_profile(cfg, a)
        rules = _rules_for(endpoints(cfg, a))
        if p["network"] == "internet":
            ports = ", ".join(str(x) for x in p.get("internet_ports", [80, 443]))
            rules += [f"ip daddr != @private4 tcp dport {{ {ports} }} accept",
                      f"ip6 daddr != @private6 tcp dport {{ {ports} }} accept"]
        out += ["",
                f"  chain {set_name(a)} {{    # network = {p['network']}",
                "    jump common"]
        out += [f"    {r}" for r in rules]
        out += [f'    limit rate 6/minute log prefix "sah-agents drop {a}: " level info',
                "    counter drop",
                "  }"]
    out.append("}")
    return "\n".join(out) + "\n"


def unit(cfg: dict) -> str:
    path = cfg["service"]["firewall_file"]
    return f"""# Written by sah-agents install.sh --service; edit the config and re-run it instead.
[Unit]
Description=sah-agents outbound firewall (nftables table inet {TABLE})
Wants=network-pre.target
Before=network-pre.target
# The catch-all rule names agents.slice's cgroup, which must exist when the rules load.
Requires=agents.slice
After=agents.slice

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={NFT} -f {path}
ExecStop={NFT} delete table inet {TABLE}

[Install]
WantedBy=multi-user.target
"""


def ollama_pull(cfg: dict, model: str, minutes: int = 30) -> int:
    """Open 443 for Ollama (kernel timeout), pull, close it again."""
    import subprocess
    import time

    add = ["sudo", NFT, "add", "element", "inet", TABLE, "pull_window", f"{{ 443 timeout {minutes}m }}"]
    drop = ["sudo", NFT, "delete", "element", "inet", TABLE, "pull_window", "{ 443 }"]
    have = subprocess.run(["sudo", NFT, "list", "set", "inet", TABLE, "pull_window"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    from . import lifecycle
    started = lifecycle.active([lifecycle.OLLAMA])[lifecycle.OLLAMA] != "active"
    if started:                                    # on demand: run Ollama just for the pull
        lifecycle._ctl("start", [lifecycle.OLLAMA])
        time.sleep(2)
    try:
        if not have:
            print("The agent firewall isn't loaded: pulling without it")
            return subprocess.run(["ollama", "pull", model]).returncode
        subprocess.run(add, check=True)
        print(f"Ollama may reach the internet on 443 for up to {minutes} min while pulling {model}")
        try:
            return subprocess.run(["ollama", "pull", model]).returncode
        finally:
            subprocess.run(drop, stderr=subprocess.DEVNULL)
            print("Closed Ollama's internet access again")
    finally:
        if started:
            lifecycle._ctl("stop", [lifecycle.OLLAMA])
