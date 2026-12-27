---
component: sah-agents
contract: 2
needs: switchboard-at-home@1, aah_mobile@1
updated: 2026-12-27
---
# sah-agents: development context

**Start here.** Clone `at_home` from github.com/DanielAyer, then the other repos listed in its `dev/system.md`, all side by side. Run `python3 at_home/dev/devctx.py load sah-agents` and read its output. It includes this file and the working rules.

## 1. Now

- **State:** simon and cal work. Agents can also be defined as a role plus tool packs; the web hub has a ready-made eitri.
- **In progress:** nothing.
- **Next** (from `docs/TODO.md`):
  1. Confirm cal's to-do lists by voice. If cal still says it can't, clear its old conversation (see Inside).
  2. cal asks other agents, from an allowed list.
  3. Better error handling.
  4. Better agent switching by voice. This spans components: see the system context.
- **To fix in passing:** `docs/deployment.md` still names the old database `sah_agents` for backups. The store is now the `agents` database on port 5433.

## 2. Contract

### Agents on the trunk

Each agent registers under its lowercase name, format `text`, kind `agent`. It handles one message at a time and answers `reply_to`, or the sender of plain text. LLM agents stream their answers sentence by sentence.

| Agent | Does |
| --- | --- |
| `simon` | routes speech to agents; holds messages and memos for the user. Enabled by default |
| `cal` | calendar and to-do lists |
| defined agents | whatever their role and packs allow |

<!-- check: sah_agents/agents/__init__.py :: "simon": "sah_agents\.agents\.simon:Simon" -->
<!-- check: sah_agents/agents/__init__.py :: "cal": "sah_agents\.agents\.cal:Cal" -->

### How simon routes

- **Nothing sticky:** the first word must be an agent's name (close matches count). The rest goes to that agent, which becomes sticky.
- **Something sticky:** everything goes to that agent, other names included.
- **Release:** "\<name\> out" anywhere in the turn, 5 minutes without use, or the agent going offline. The phone hears a chirp on a spoken release.
- **"sic"** before the release phrase, or as the first word, makes what follows plain text.
- **Stems:** `pause` clears the sticky target; `resume` restores the one that was parked.
- Times come from simon's clock when a message arrives, never from the sender.
<!-- check: sah_agents/config.py :: "sticky_timeout_s": 300 -->
<!-- check: sah_agents/config.py :: "match_threshold": 0\.85 -->

### Envelope (one agent passing work to another)

A JSON text payload:

```json
{"envelope": "sah-agents/1", "reply_to": "<who hears the answer>", "via": "<forwarder>", "text": "<the task>"}
```

With `"kind": "claim"`, sent to simon, it instead asks him to give that user's next turn to the sender, once. simon honours claims only from agents whose profile has `interrupt = true`, for 120 s.
<!-- check: sah_agents/envelope.py :: ^TAG = "sah-agents/1"$ -->
<!-- check: sah_agents/config.py :: "interrupt_timeout_s": 120 -->

### Leaving the user a message

- Put `{"from", "text", "urgent"}` or plain text on the Zenoh key `sah-agents/simon/mailbox`, or run `sah-agents message --from <who> "<text>"`.
- An agent's plain text sent to simon is also a message for the user.
- A reply to a phone that's offline goes there by itself. simon keeps one mailbox for one user: the `for` field agents add is not read yet.
<!-- check: sah_agents/config.py :: "mailbox_key": "sah-agents/simon/mailbox" -->

### Memos and greeting

- simon keeps any turn marked `spool: true`. It doesn't act on it, and doesn't recognise repeats.
- When a `user` app connects after 5 minutes or more away, simon says hello, sums up messages and memos, and asks what to act on. It is then sticky.
<!-- check: sah_agents/config.py :: "greet_after_s": 300 -->
<!-- check: sah_agents/agents/simon.py :: msg\.meta\.get\("spool"\) -->

### Command line

What other programs may call. Commands exit non-zero on failure and print the reason.

| Command | Result |
| --- | --- |
| `up`, `down`, `apply` | start, stop, or rewrite the services. `SAH_AGENTS_KEEP="<unit> …"` leaves units out |
| `status --json` | `{"<unit>": "<state>"}` |
| `list --json` | `[{"name", "enabled", "builtin", "description", "role", "definition", "profile"}]` |
| `packs` | JSON: `{"<pack>": {"description", "settings": {"<key>": {"type", "help"}}}}` |
| `config show`, `config get KEY` | JSON |
| `config set KEY VALUE` | text value; lists as `a, b`; booleans as `true`/`false` |
| `config add\|remove KEY ITEM`, `config path`, `guide path` | |
| `agent define` (JSON on stdin), `agent delete NAME` | writes or removes `agents.d/<name>.toml` |
| `check` | one line per dependency, `ok` or `FAIL` |
| `ollama pull MODEL` | opens the firewall just for the pull |

<!-- check: sah_agents/lifecycle.py :: SAH_AGENTS_KEEP -->
<!-- check: sah_agents/__main__.py :: "definition": defs\.get\(name\) -->
Changes to agents, limits, networks or connections take effect only after `apply`. Guide edits take effect on the agent's next turn.

### Install

- `./install.sh` updates the command. `./install.sh --service` installs the services, accounts, Postgres and firewall, and applies the config.
- Environment: `SAH_PATH` (a switchboard-at-home checkout), `SAH_AGENTS_USER_NAME`.
- Config keys an installer sets: `user.name`, `zenoh.connect`, `service.{agents, autostart, pool_cpus, llm_cpus, agent_cpus, pool_cpu_quota, pool_memory_max, extra_units}`, `llm.{provider, base_url, model, api_key_file}`, `ollama.{model, num_parallel, base_url}`, `db.store`, `db.connections.<name>`.
<!-- check: install.sh :: SAH_AGENTS_USER_NAME:- -->
<!-- check: sah_agents/config.py :: "extra_units": \[\] -->

### Units, accounts and places

| What | Value |
| --- | --- |
| Units, in start order | `sah-agents-firewall`, `ollama`, `postgresql@<version>-agents`, `sah-agent@<name>`, then `service.extra_units` |
| Start | on demand. Nothing at boot unless `service.autostart` is on |
| Admin account | `aah_user`: owns the config, guide, definitions and inbox. May start and stop these units and any `at-home-*.service`, and run `apply` |
| Service account | `sah-agents`: runs every agent; reads the config; writes only `/var/lib/sah-agents` |
| Direct command | `/opt/sah-agents/bin/sah-agents`, for programs already running as `aah_user` |
| Config, guide, definitions | `/etc/sah-agents/config.toml`, `guide/`, `agents.d/` |
| Inbox | `/srv/agents-at-home/inbox` |
| Ports, on 127.0.0.1 | Ollama 11434; the agents' Postgres 5433, database `agents` |

<!-- check: install.sh :: SAH_AGENTS_ADMIN:-aah_user -->
<!-- check: install.sh :: ^DIRECT=/opt/sah-agents/bin/sah-agents -->
<!-- check: install.sh :: \^at-home-\[a-z0-9-\]\+ -->
<!-- check: sah_agents/config.py :: "inbox": "/srv/agents-at-home/inbox" -->
<!-- check: sah_agents/config.py :: "agents": "host=127\.0\.0\.1 port=5433 dbname=agents" -->

### Data others may read

cal's tables, on the connection named by `[cal].db`: `<schema>.events` (`id, title, starts_at, ends_at, all_day, location, notes, …`) and `<schema>.tasks` (`id, list, title, notes, due_at, due_all_day, position, done_at, …`). The schema is `calendar` by default, and a task is open while `done_at` is null. `docs/cal.sql` can create them by hand.
<!-- check: sah_agents/config.py :: "schema": "calendar" -->

### Changes

- **2** (2026-12-27): `aah_user` may manage `at-home-*.service` instead of `aah-*.service`. Consumers: name such units `at-home-…`. aah_mobile is not affected.
- **1** (2026-12-27): first written contract.

## 3. Depends on

| Component | What is used | Where |
| --- | --- | --- |
| switchboard-at-home | `TrunkApp`, `directory`, `open_session`, `protocol.meta`, `AUDIO_IN_RATE` | `runner.py`, `__main__.py` |
| switchboard-at-home | stem signals; first in, first out delivery (a notice plays before the reply it precedes) | `simon.on_stem`, `simon` forward step |
| switchboard-at-home | streamed text replies; audio passed through (the chirp) | `runner.ReplyStream`, `send_audio` |
| switchboard-at-home | the `sah` launcher's `PYTHONPATH` line, to find the code | `install.sh` |
| aah_mobile | kind `user`; memo metadata; the mic reopening when a message ends | `simon.handle`, `simon.check_presence` |

The services run a **copy** of switchboard-at-home's code in `/opt/sah-agents/vendor`, taken at install. After its protocol or client changes, run `./install.sh --service` again. The installer looks for that code in `SAH_PATH`, then the installed `sah`, then `../switchboard-at-home`, so an old installed `sah` wins over a new checkout.

Outside: LangGraph, Ollama or an OpenAI-compatible server, PostgreSQL, nftables, systemd, cgroup v2.

## 4. Asks

None.

## 5. Inside

| Path | Role |
| --- | --- |
| `sah_agents/runner.py` | puts an agent on the trunk; `AgentContext`, everything an agent may use (listed in its docstring) |
| `agents/base.py` | `LLMAgent`: the think, tools, reply loop with streaming |
| `agents/simon.py`, `agents/cal.py` | the built-in agents |
| `agents/packed.py`, `packs/` | agents from a role plus packs; `dbbuilder` is the only pack |
| `envelope.py`, `mailbox.py`, `guide.py`, `llm.py`, `db.py` | wire format; stored messages; shared prompt; model and lanes; databases |
| `config.py` | every setting, with its reason |
| `service.py`, `firewall.py`, `pgroles.py`, `validate.py` | render units, nftables rules and Postgres roles; check every value first |
| `lifecycle.py`, `scripts/sah-agents-apply` | start and stop; the root helper |

- **To add an agent:** a role plus packs needs no code. Otherwise subclass `LLMAgent`, set `name`, `description` and `ROLE`, return tools from `tools()`, and list it in `BUILTIN`. simon finds it in the directory.
- **An agent never touches Zenoh or opens its own database connection.** It uses `ctx`. A new database has to be reported through `connections()`, or the firewall blocks it.
- **Anything rendered into a unit or firewall rule must go through `validate.py`.** Those files are written as root.
- **Agents never run as `aah_user`:** one that could edit the config could open its own firewall.
- **Tools that delete or change much take `confirmed=false` first** and act only after the user's yes.
- **Old refusals stick.** An agent sees its last messages again (16 for cal, 12 for simon), so after gaining a tool it may still say it can't. Clear its threads:
  ```bash
  sudo -u postgres psql -p 5433 -d agents -c "delete from checkpoint_writes where thread_id like 'cal:%'; delete from checkpoint_blobs where thread_id like 'cal:%'; delete from checkpoints where thread_id like 'cal:%';"
  ```
- **Lanes:** a background agent's model calls run one at a time across all agents, which keeps a slot free for you.

## 6. Build, test, deliver

```bash
SAH_PATH=../switchboard-at-home python3 -m unittest discover -s tests
SAH_AGENTS_TEST_PG=postgresql:///sah_agents_test python3 -m unittest discover -s tests     # also the Postgres tests
```

2026-12-27, without Postgres: 105 tests, all passing, 34 skipped. **The skipped ones include cal, dbbuilder and the database roles**, so run the second line before changing those.

On the agents' machine: `./install.sh`, `./install.sh --service`, then `sah-agents check`.

## 7. Decisions

- **An agent is a context on one shared model,** not a model of its own: qwen3:8b with two slots, so a short task doesn't wait behind a long one.
- **simon stays simple.** Routing is by rule, not by the LLM. Speech has no reliable punctuation, so routing doesn't use any.
- **The sticky target takes everything,** because "call bagels" sounds like "cal, bagels".
- **The agents have their own Postgres,** one role each, open to one another for now, and apart from the machine's other databases.
- **Nothing starts at boot** on an everyday machine.
- **Guide order:** morals, then the user's guidelines, then defaults. Each layer speaks only to what it covers.
- **Develop on the everyday OS, deploy to a dedicated boot later.** So: no state under `/home`, no machine facts in code.

## 8. Backlog

`docs/TODO.md` is the list; keep items there. The ones that would change this contract:

- [ ] cal asks other agents and gets the answer back itself (envelope).
- [ ] nott, the scheduler (fu).
- [ ] cerberus, which would grant network access for a limited time.
- [ ] Restricted databases, and one OS user per agent (fu).
- [ ] Recognise a memo that arrives twice, by its `memo` id. simon doesn't store the id today.
- [ ] Compare the trunk's `version` at registration.
- [ ] Read `for` in held messages, once there is more than one user.
