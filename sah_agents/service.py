"""systemd units for running the agents as services, rendered from config.

    sah-agents service render DIR     write the units into DIR (install.sh --service does this)
    sah-agents service show           print them

Layout (all limits come from [service], [agent_defaults] and [agents.<name>]):

    agents.slice                 the pool: CPUs 6-19, 10 cores of time, 24 GB
    ├─ agents-llm.slice          Ollama, on P-cores 6-11
    │    ollama.service          + drop-in: bound to 127.0.0.1, 2 slots, 1 model;
    │                              hardened: only its home dir + the GPU devices
    └─ agents-work.slice         the agents, on E-cores 12-19
         sah-agent@simon.service + drop-in: memory, CPU ceiling/weight, network

Each agent runs as the sah-agents system user with a read-only system, no
access to /home, and one writable directory (/var/lib/sah-agents). Its network
is an IP allow-list resolved here, at render time.
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

from . import config as config_mod

PRIVATE = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
           "100.64.0.0/10", "fc00::/7", "fe80::/10"]


def _host_of_endpoint(endpoint: str) -> str:
    # Zenoh endpoints look like tcp/host:port or tls/host:port
    rest = endpoint.split("/", 1)[-1]
    host = rest.rsplit(":", 1)[0]
    return host.strip("[]")


def dsn_host_port(dsn: str) -> tuple[str, int]:
    """(host, port) of a libpq connection string, URI or key=value; host '' for a Unix socket."""
    if not dsn:
        return "", 5432
    from psycopg.conninfo import conninfo_to_dict
    d = conninfo_to_dict(dsn)
    host = str(d.get("host") or d.get("hostaddr") or "")
    if host.startswith("/"):
        host = ""                                   # a socket directory
    return host, int(d.get("port") or 5432)


def _host_of_dsn(dsn: str) -> str:
    return dsn_host_port(dsn)[0]          # empty for the local Unix socket


def resolve(host: str) -> list[str]:
    """IPs for a hostname or literal IP/CIDR; [] for localhost (always allowed)."""
    if not host or host in ("localhost",):
        return []
    try:
        net = ipaddress.ip_network(host, strict=False)
        return [] if net.is_loopback else [str(net)]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise RuntimeError(f"cannot resolve '{host}' for the network allow-list: {exc}") from exc
    ips = sorted({i[4][0] for i in infos})
    return [ip for ip in ips if not ipaddress.ip_address(ip).is_loopback]


def router_hosts(cfg: dict) -> list[str]:
    return [h for h in (_host_of_endpoint(e) for e in cfg["zenoh"]["connect"]) if h]


def llm_host(cfg: dict) -> str:
    """The model server's host, if agents must reach it over the network."""
    from . import llm
    host = urlparse(llm.endpoint(cfg)).hostname or ""
    return "" if host in ("", "localhost", "127.0.0.1", "::1") else host


def db_hosts(cfg: dict, agent: str) -> list[str]:
    from .agents import connections
    conns = cfg["db"]["connections"]
    return [h for h in (_host_of_dsn(conns.get(c, "")) for c in connections(cfg, agent)) if h]


def enabled_agents(cfg: dict) -> list[str]:
    from .agents import names
    known = names(cfg)
    unknown = [a for a in cfg["service"]["agents"] if a not in known]
    if unknown:
        raise ValueError(f"service.agents names unknown agents: {', '.join(unknown)}")
    return sorted(set(cfg["service"]["agents"]))


def network_lines(cfg: dict, profile: dict) -> list[str]:
    hosts = list(router_hosts(cfg))
    if llm_host(cfg):
        hosts.append(llm_host(cfg))            # every agent talks to the model
    if profile["network"] in ("lan", "internet"):
        hosts += list(profile["allow"])
    hosts += profile.get("_db_hosts", [])             # databases this agent uses
    allow = ["localhost"]
    for h in hosts:
        for ip in resolve(h):
            if ip not in allow:
                allow.append(ip)
    deny = ["any"] if profile["network"] in ("local", "lan") else PRIVATE
    # systemd: an address matching IPAddressAllow= is let through even if it also
    # matches IPAddressDeny=, so the allow-list carves holes in the deny-list.
    return [f"IPAddressAllow={' '.join(allow)}", f"IPAddressDeny={' '.join(deny)}"]


def nvidia_devices() -> list[str]:
    """The GPU device nodes Ollama needs (found on this machine at render time)."""
    import glob

    numbered = sorted(glob.glob("/dev/nvidia[0-9]*")) or ["/dev/nvidia0"]
    return ["/dev/nvidiactl", *numbered, "/dev/nvidia-uvm", "/dev/nvidia-uvm-tools",
            "/dev/nvidia-modeset"]


def ollama_hardening(o: dict) -> str:
    """Confine ollama.service to its home directory and the NVIDIA devices.

    Not PrivateDevices=yes: that hides /dev/nvidia* and Ollama quietly falls back
    to the CPU. DevicePolicy=closed + DeviceAllow lets through only the GPU.
    ProtectKernelModules means it can't load nvidia-uvm itself, so install.sh
    loads that module at boot (/etc/modules-load.d/nvidia-uvm.conf).
    """
    lines = [
        "",
        "# --- hardening (ollama.harden) ---",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        f"ReadWritePaths={o['home']}",
        "PrivateTmp=yes",
        "NoNewPrivileges=yes",
        "RestrictSUIDSGID=yes",
        "LockPersonality=yes",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectControlGroups=yes",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK",
        "DevicePolicy=closed",
        *[f"DeviceAllow={d} rw" for d in nvidia_devices()],
        "IPAddressAllow=localhost",
        "IPAddressDeny=any" if o["network"] == "local" else f"IPAddressDeny={' '.join(PRIVATE)}",
    ]
    if o["network"] not in ("local", "internet"):
        raise ValueError("ollama.network must be local or internet")
    return "\n".join(lines) + "\n"


def render(cfg: dict, agents: list[str] | None = None) -> dict[str, str]:
    """{relative path under /etc/systemd/system: file content}"""
    from . import firewall
    from .validate import validate
    validate(cfg)

    s = cfg["service"]
    o = cfg["ollama"]
    app = s["app_dir"]
    out: dict[str, str] = {}
    head = "# Written by sah-agents install.sh --service; edit the config and re-run it instead.\n"
    fw = s["firewall"]
    fw_deps = ("Requires=sah-agents-firewall.service\nPartOf=sah-agents-firewall.service\n"
               "After=sah-agents-firewall.service\n") if fw else ""

    out["agents.slice"] = head + f"""[Unit]
Description=sah-agents pool (Ollama + agents)

[Slice]
AllowedCPUs={s['pool_cpus']}
CPUQuota={s['pool_cpu_quota']}
MemoryMax={s['pool_memory_max']}
"""
    out["agents-llm.slice"] = head + f"""[Unit]
Description=sah-agents pool: Ollama

[Slice]
AllowedCPUs={s['llm_cpus']}
CPUWeight={s['llm_weight']}
"""
    out["agents-work.slice"] = head + f"""[Unit]
Description=sah-agents pool: agents

[Slice]
AllowedCPUs={s['agent_cpus']}
CPUWeight={s['agent_weight']}
"""
    port = urlparse(o["base_url"]).port or 11434
    out["ollama.service.d/sah-agents.conf"] = head + (f"""[Unit]
{fw_deps}
""" if fw else "") + f"""[Service]
Slice=agents-llm.slice
Environment=OLLAMA_HOST=127.0.0.1:{port}
Environment=OLLAMA_NUM_PARALLEL={o['num_parallel']}
Environment=OLLAMA_MAX_LOADED_MODELS={o['max_loaded_models']}
Environment=OLLAMA_KEEP_ALIVE={o['keep_alive']}
""" + (f"ExecStartPre={firewall.add_element_cmd(None)}\n" if fw else "") + (
        ollama_hardening(o) if o["harden"] else "")
    out["sah-agent@.service"] = head + f"""[Unit]
Description=sah-agents agent %i
Wants=network-online.target
After=network-online.target ollama.service postgresql.service{(" " + s["db_unit"]) if s.get("db_unit") else ""}
{fw_deps}
[Service]
Type=simple
User={s['user']}
Group={s['user']}
Slice=agents-work.slice
Environment=SAH_AGENTS_CONFIG={s['config']}
Environment=PYTHONPATH={app}:{app}/vendor
Environment=PYTHONUNBUFFERED=1
Environment=HOME=/var/lib/sah-agents
# Database logins without a user name log in as the agent (its own role, password in .pgpass).
Environment=PGUSER=%i
ExecStart={app}/venv/bin/python -m sah_agents run %i
Restart=on-failure
RestartSec=5
# Back off on repeated failures: 5 s, growing to 5 min between tries.
RestartSteps=6
RestartMaxDelaySec=300
KillSignal=SIGTERM
TimeoutStopSec=15

StateDirectory=sah-agents
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
# The machine's main Postgres (your other components' databases) is out of reach over
# its socket; the agents' own Postgres is reached over TCP.
InaccessiblePaths=-/run/postgresql
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6

[Install]
WantedBy=multi-user.target
"""
    for name in agents if agents is not None else enabled_agents(cfg):
        p = config_mod.agent_profile(cfg, name)
        p["_db_hosts"] = db_hosts(cfg, name)
        lines = [f"# profile: network={p['network']} lane={p['lane']}", "[Service]",
                 f"MemoryMax={p['memory']}", f"CPUWeight={p['weight']}"]
        if fw:
            lines.append(f"ExecStartPre={firewall.add_element_cmd(name)}")
        if p["cpu"]:
            lines.append(f"CPUQuota={p['cpu']}")
        lines += network_lines(cfg, p)
        out[f"sah-agent@{name}.service.d/profile.conf"] = head + "\n".join(lines) + "\n"
    if fw:
        out["sah-agents-firewall.service"] = firewall.unit(cfg)
    return out


def write(cfg: dict, directory: str) -> list[str]:
    from pathlib import Path

    written = []
    for rel, content in render(cfg).items():
        path = Path(directory) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        written.append(rel)
    return written
