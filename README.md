# sah-agents

Local AI agents on the [switchboard-at-home](https://github.com/DanielAyer/switchboard-at-home) (SaH) trunk. Each agent is a [LangGraph](https://langchain-ai.github.io/langgraph/) graph running on a model served by [Ollama](https://ollama.com), wrapped in a small Zenoh runner that registers it with SaH as a text app.

```
phone ──audio──> SaH (stt-tts) ──text──> simon ──"cal, …"──> cal
  ^                                                                  │
  └──────────────speech<── SaH <──text── reply to the phone ─────────┘
```

All agents share one Ollama model (qwen3:8b) and differ only in their prompts and tools. Ollama serves two requests at a time, so a short task never waits behind a long one. The model plus two contexts takes about 9 GB of the 16 GB GPU.

## Agents

| Name | What it does |
| --- | --- |
| `simon` | Router. Speak `<agent>, <task>` and simon forwards the task to that agent, which answers you directly. Also keeps a mailbox of messages left for you. |
| `cal` | Scheduler and personal assistant. Keeps your calendar and to-do lists in Postgres on nidavellir. |

Names are lowercase by convention; SaH only allows `a-z`, `0-9` and `-`.

### simon

Set the phone's destination to **simon** once, then:

| You say | What happens |
| --- | --- |
| "cal, add milk to my list" | forwarded to cal, who answers you directly; cal is now **sticky** |
| "and eggs" | cal |
| "call bagels" / "simon, …" | still cal: while a target is sticky, *everything* goes to it, names included |
| "thanks, that's all. Dan out." | "thanks, that's all." goes to cal, then the target is released and a chirp plays |
| "cal, add eggs. Dan out." | a one-shot: forwarded, then released at once |
| "Dan out. simon, any messages?" | release, then the rest is routed fresh: simon answers (and is now sticky) |
| "put in the memo sic Dan out for vacation" | cal gets "put in the memo Dan out for vacation"; nothing is released |
| "good morning simon…" (nothing sticky) | a phrase from `simon.unresolved_replies`; you restate |
| "helio, …" while helio is off | "helio isn't online right now." |

- **Starting:** with nothing sticky, the first word must name an agent: `<agent> <command>`. The match is fuzzy (`simon.match_threshold`, 0.85), so small STT misspellings still route.
- **Release:** "<your name> out" (the installer asks your name; or set `simon.release_phrase`) anywhere in an utterance. Capitals and punctuation are ignored, so "Dan, out." works. Text before it goes to the current target, and text after it is routed fresh. simon then sends a chirp (`simon.release_sound`: `"chirp"`, the bundled `sah_agents/assets/chirp.wav`; or `"sweep"`, a path to a 16 kHz mono WAV, or `""`). SaH passes the chirp to the phone as audio.
- **Timeout:** the sticky target is also released after `simon.sticky_timeout_s` of silence (300 s), or when the target goes offline. Times come from simon's clock when a message arrives, never from the sender.
- **Literal:** a word from `simon.literal_words` (`"sic"`) right before the release phrase, or as the first word, turns what follows into plain text. The "sic" itself is dropped. STT may write it as "sick", so test that before adding "sick" to the list.
- **Interrupts:** an agent whose profile has `interrupt = true` can break in with a one-line question through `ctx.interrupt(user, question)`. Your **next utterance goes to that agent, once**, then routing returns to your sticky target, which never changed. Interrupts queue in order and lapse after `simon.interrupt_timeout_s` (120 s). If the question needs more than a one-line answer, say your release phrase and address the agent.
- **No name and nothing sticky:** simon picks a reply from `simon.unresolved_replies`, never the same one twice in a row, and forwards nothing. Edit the list with `sah-agents config add|remove simon.unresolved_replies "…"`.
- **Talking to simon himself** ("simon, …") uses the LLM. His tools can list who's online, read your messages, and clear the ones you've already heard.
- Routing state is checkpointed per user, so a sticky target survives restarts until it times out.

### cal

| You say | What happens |
| --- | --- |
| "cal, lunch with Sam next Tuesday at noon" | adds the event |
| "what's on Friday?" | lists that day's events |
| "move the dentist to 4" | finds the event and moves it, keeping its length |
| "cancel lunch" | reads the event back and asks; deletes only after you say yes |
| "add milk to my groceries list" | adds a task; the list is made if it's new |
| "what's on my to-do list?" / "what lists do I have?" | reads the open tasks, in order / the lists with counts |
| "done with milk" / "actually, not done" | marks it done / reopens it |
| "put taxes at the top" / "move taxes to the work list, no due date" | reorders / changes a task |
| "delete eggs" | reads it back and asks first, like events |

- **Where it all lives:** `<schema>.events` and `<schema>.tasks` (default `calendar.events` and `calendar.tasks`) on the `[cal].db` connection, which is nidavellir by default. cal creates the tables on start. Tasks have a list name (default "to-do"), an order, an optional due date or time, notes, and a done time. If its database role can't create tables there, run `docs/cal.sql` on that database yourself.
- **Dates:** each turn cal is shown the next 14 dates with their weekdays (`cal.strip_days`), so "next Tuesday" resolves to the right day even on a small model. If the day or time is unclear, it asks.
- **Time zone:** times are stored with their zone and spoken in `guide.timezone`, or the system's if that's empty.
- **Not yet:** proactive reminders, and asking other agents.
- Before cal can start, set the connection: `sah-agents config set db.connections.nidavellir postgresql://dan@nidavellir/dan`.

**Messages for you.** Any agent or script can leave you a message in either of two ways:

1. Put on the Zenoh key `sah-agents/simon/mailbox`: JSON `{"from": "printer", "text": "Print done.", "urgent": false}`, or plain text. From the shell: `sah-agents message --from printer "Print done."`
2. An agent sends simon a plain text message on the trunk.

simon stores each message and tells you about it according to `notify_policy()` in `sah_agents/agents/simon.py`. That function is where your notification rules go. The defaults:

- `simon.notify = "next_turn"`: you're told at the start of your next turn through simon ("You have 2 new messages, from printer and cal."). If that turn is going to another agent, the notice plays first.
- `urgent: true`, or `simon.notify = "immediate"`: simon also pings you right away if your app is online. The phone only plays the ping while a session is open, so you still get the notice on your next turn.
- Say "simon, read my messages" to hear them.

## Speed: ending turns and streamed replies

- **A 2-second pause sends your turn.** SaH (on nidavellir) transcribes while you talk and sends the turn once the transcript stops changing for 2 s.
- **"computer pause" / "computer resume".** Pause parks what you've said and opens a new context (talk to anyone; simon starts with nothing sticky); resume sends the current context and continues the paused one, to the agent it was going to. Contexts nest; unknown commands pause and ask; paused contexts drop after 30 min. "sic computer" is just the word. Details in switchboard-at-home's README.
- **Replies stream.** LLM agents send their final answer sentence by sentence as the model writes it, and SaH speaks each sentence as it arrives, so you hear the first sentence while the rest is still being written. Tool steps are never spoken. This is on by default; to turn it off for an agent, set `stream_replies = false` in its profile.

Both need the matching switchboard-at-home version on nidavellir. With an older SaH, replies still work but play only once complete.

## The shared guide

Every agent's system prompt starts the same way: its name and role, the current date and time, then three guideline layers, highest first:

| Layer | File | What it holds |
|---|---|---|
| 1 | `morals.md` | every action must conform to these first (still being worked out: see `docs/TODO.md`) |
| 2 | `user_guidelines.md` | your own rules |
| 3 | `defaults.md` | response style (curt and spoken), honesty, confirm before deleting, the internet as a read-only source, nothing altered outside the LAN |

A layer only covers what it says; anything it leaves out passes through to the next layer. The files are in `/etc/sah-agents/guide/` once the services are installed, and in `~/.config/sah-agents/guide/` before that. `sah-agents guide init` copies in the templates. Edits take effect on the agent's next turn. HTML comments are stripped, and a layer with no other text is skipped. `sah-agents guide show <agent>` prints the full prompt.

## Install (laptop)

**1. Ollama and a model**
```bash
curl -fsSL https://ollama.com/install.sh | sh
ollama pull qwen3:8b           # change with: sah-agents config set ollama.model ...
```

**2. PostgreSQL**
```bash
sudo apt install postgresql
```
`install.sh --service` makes the agents' own cluster from it (see "Data" below). Your other databases stay on the main cluster, out of the agents' reach.

**3. sah-agents, with switchboard-at-home next to it**
```bash
cd ~/projects
git clone https://github.com/DanielAyer/switchboard-at-home     # if it isn't here already
git clone https://github.com/DanielAyer/sah-agents
cd sah-agents && ./install.sh                                    # run again after every git pull
```
`install.sh` installs into `~/.local/opt/sah-agents` with its own venv and writes the `~/.local/bin/sah-agents` launcher. It links SaH's code in read-only, finding it at `$SAH_PATH`, then the `sah` launcher, then `../switchboard-at-home`.

**4. Point it at your router, then check**
```bash
sah-agents config set zenoh.connect tcp/nidavellir:7447     # the default
sah-agents check
sah-agents run simon
```

### The Postgres on nidavellir

Agents can also use nidavellir's database through `ctx.db("nidavellir")`.
```bash
sah-agents config set db.connections.nidavellir "postgresql://dan@nidavellir/dan"
```
nidavellir has to accept the connection. In `postgresql.conf`, set `listen_addresses` to include its LAN address. In `pg_hba.conf`, add a line for the laptop, for example `host all dan 192.168.1.0/24 scram-sha-256`. Then restart Postgres and put the password in `~/.pgpass` on the laptop. `sah-agents check` tests every connection.

## Starting and stopping (on demand)

By default nothing starts at boot (`service.autostart = false`). You decide when the agents run:

```bash
sah-agents            # start the firewall, Ollama and the agents; follow their logs;
                      # Ctrl-C (or closing the terminal) stops it all
sah-agents up         # start everything and return
sah-agents down       # stop everything
sah-agents status     # what's running
```

No sudo needed: the installer adds a polkit rule that lets your user start and stop exactly these units, and nothing else. `sah-agents ollama pull` starts Ollama for the pull when it's down, then stops it again. To run at boot instead (a dedicated machine), set `sah-agents config set service.autostart true` and re-run `./install.sh --service`.

## Run as services (resource pool)

**Strategy:** develop on your everyday OS with this systemd sandbox. Deploy later to a dedicated boot that runs only the agent stack. [docs/deployment.md](docs/deployment.md) has the plan and the rules that keep that move cheap.

```bash
./install.sh --service          # sudo; once, and after updating the code
sah-agents apply                # after changing agents, limits, profiles or networks (no sudo)
journalctl -u 'sah-agent@*' -f  # logs
systemd-cgtop agents.slice      # live pool usage
./install.sh --remove-service   # take the services out again
```

This creates a `sah-agents` system user and installs the code to `/opt/sah-agents`, with a copy of switchboard-at-home under `vendor/`. The config moves to `/etc/sah-agents/config.toml`, which you own and the services read. The `sah-agents config …` commands use that file from then on. The installer renders the systemd units from the config and starts one `sah-agent@<name>` per agent.

**The pool**, set in `[service]`:
```
agents.slice          CPUs 6-19, 10 cores of time, 24 GB    (CPUs 0-5 stay yours)
├─ agents-llm.slice   Ollama on P-cores 6-11
└─ agents-work.slice  agents on E-cores 12-19
```
Agents draw from the pool as they need it. Ollama also gets a drop-in that binds it to `127.0.0.1`, runs 2 requests at once (`ollama.num_parallel`) and keeps 1 model loaded.

**Ollama's sandbox.** Ollama already runs as its own `ollama` user. With `ollama.harden` on, which is the default, the drop-in also confines it:
- The system is read-only and `/home` is hidden. Its only writable place is its own home, `ollama.home`, which defaults to `/usr/share/ollama`.
- The only devices it can open are the NVIDIA GPU's.
- With `ollama.network = "internet"` (the default) it can reach localhost and public addresses but not your LAN, which is needed to pull models. With `"local"` it can reach localhost only.

The sandbox uses `DevicePolicy=closed` plus `DeviceAllow`, never `PrivateDevices=yes`. `PrivateDevices` hides the GPU and Ollama quietly falls back to the CPU. Because the sandboxed service can't load kernel modules, the installer also loads `nvidia-uvm` at boot. `sah-agents check` fails if the model is loaded but running on the CPU. To shrink the pool for a while, say during a print: `sudo systemctl set-property --runtime agents.slice CPUQuota=400%`.

**Per-agent profiles.** Any key you leave out comes from `[agent_defaults]`.
```toml
[agents.simon]
network = "lan"            # "local" | "lan" | "internet"
allow   = ["nidavellir"]   # LAN hosts it may reach
memory  = "1G"             # hard cap
cpu     = ""               # ceiling, e.g. "200%"; empty = up to the whole agent pool
weight  = 200              # priority when agents compete for CPU (default 100)
lane    = "interactive"    # or "background"
```
| Network | Can reach |
|---|---|
| `local` | localhost (Ollama, local Postgres) and the Zenoh router(s) in `zenoh.connect`, which every agent needs |
| `lan` | `local` plus the hosts in `allow` |
| `internet` | `lan` plus public addresses. The rest of your LAN stays blocked. |

Hostnames are turned into IPs when the units are rendered, so re-run `--service` if an address changes.

**Lanes.** Agents in the `background` lane take turns: at most one background LLM call runs at a time across all agents, using a Postgres advisory lock. That keeps one of Ollama's two slots free, so `interactive` agents never queue behind a long job. Write long jobs as many short calls (one per article, say), because the lock is released between calls. Use `ctx.chat_model()` in an agent to get the model with its lane applied.

**Firewall (per agent, by port).** `install.sh --service` also loads an nftables table, `inet sah_agents`. Its rules match each connection to the service that opened it (by cgroup), and everything not allowed is dropped:

| Who | May connect to |
|---|---|
| every agent | DNS and Ollama on localhost; the Zenoh router's port; the store database (the agents' Postgres, 127.0.0.1:5433) |
| agents that use a database (cal → nidavellir) | that database's host and port, and no other agent gets it |
| `network = "internet"` agents | additionally `internet_ports` (80, 443) on public addresses only |
| any agent, if listed | its profile's `connect` entries, e.g. `connect = ["printer:9100"]` |
| Ollama | DNS, its own port and its model runners' ports (the kernel's random-port range, 32768-60999); not your other local services. `sah-agents ollama pull <model>` opens 443 just for the pull, with a kernel timeout (30 min by default) as a backstop |
| anything else in the pool | nothing (fails closed) |

Each service adds its own cgroup to its set as it starts, so the rules follow it across restarts. The table is separate from ufw and firewalld and never touches their rules. Dropped connections are logged: `journalctl -k | grep 'sah-agents drop'`. `sah-agents firewall show` prints the rules. To turn the firewall off, set `service.firewall false` and re-run. It needs nftables and cgroup v2, which are standard on current Ubuntu.

**Limits of the filtering**
- The firewall works by host and port, not by website. An `internet` agent can reach any public host on 80 and 443. Restricting it to specific sites would need a proxy.
- DNS goes through systemd-resolved on `127.0.0.53`, which counts as localhost. If your laptop sends DNS queries directly to the router instead, add the router's IP to `allow`.

**PostgreSQL.** The installer creates the agents' own cluster; `sah-agents apply` creates a role per enabled agent. Earlier installs kept the store in a `sah_agents` database on the main cluster: it's no longer used (conversation history starts fresh) and can be dropped.

## Accounts

| Account | Runs | Can |
| --- | --- | --- |
| `aah_user` (admin) | the at_home web hub; the CLI when you manage the agents | own the config, guide, `agents.d` and inbox; start/stop the agents and run the apply helper (polkit); run `check` as the service user (sudoers, one fixed helper) |
| `sah-agents` (service) | every agent | read the config, guide and inbox; its own state in `/var/lib/sah-agents` |
| you | nothing of the agents' | act as `aah_user` with sudo: your `sah-agents` command does that (`sudo -u aah_user /opt/sah-agents/bin/sah-agents ...`) |

Your other programs keep running as you and can't change the agents: the config isn't yours, and polkit only answers `aah_user`. Agents never run as `aah_user`: an agent that could edit its own config could open its own firewall.

## Data: the agents' own Postgres

`install.sh --service` makes a separate Postgres cluster for the agents (`<version>/agents`, port 5433, 127.0.0.1 only), so your other databases on 5432 stay apart. The agents can't reach 5432 at all: the firewall doesn't open it, and the main cluster's socket directory is hidden from them.

- **One role per agent**, named after it, made by `sah-agents apply` with a random password in `/var/lib/sah-agents/.pgpass`. Each unit sets `PGUSER=<agent>`, so a connection with no user (like `agents`) logs in as the agent itself.
- **Open by default.** Every agent role is in the group role `agents` and switches to it on login, so everything an agent makes (tables, databases) belongs to `agents` and every agent can use it. The `session_user` still says which agent connected.
- **Disabled agents** lose their login; their roles and data stay.
- **On demand:** the cluster starts with `sah-agents up` and stops with `down` (`service.db_unit`), or at boot with `service.autostart`.
- Restricted databases (granted to named agents only) are an fu.

| Where | What | Namespace / key |
| --- | --- | --- |
| checkpointer | each agent's conversation threads | thread id, e.g. `simon:phone` |
| store, silo | one agent's own data | `ctx.own("notes")` → `("agent", "simon", "notes")` |
| store, shared | data every agent can read and write | `ctx.shared("calendar")` → `("shared", "calendar")` |
| named connections | databases | `ctx.db("agents")`, `ctx.db("nidavellir")` |

The store and checkpointer live on `db.store`, which is `agents` by default.

## Memos, held messages and simon's greeting

- **Memos.** The phone records voice memos (offline too) and sends them to simon when connected. simon keeps them instead of routing them.
- **Held messages.** A reply for your phone while it's offline goes to simon's mailbox instead of being lost (`AgentContext.send`).
- **Greeting.** When your phone connects after `simon.greet_after_s` (5 min) away, simon says "Hello Dan." and, if anything's waiting, sums it up: your messages, then your memos by their first words ("You recorded 2 memos: 1, "buy milk"; 2, "cal, add the dentist…""), and asks "What should I act on first?". Your answer goes to simon itself. Its tools: `list_memos`, `send_memo` (to the agent the memo starts with, or one you name; the agent answers you), `delete_memo`, plus reading and clearing messages. Memos that arrive while you're connected get the same summary, without the hello.

## Adding an agent

**Without code: a role plus tool packs.** Define it in the at_home web hub (Agents tab), or by hand as `/etc/sah-agents/agents.d/<name>.toml`:

```toml
name = "eitri"
description = "Builder: makes databases and tables, imports CSV files from the inbox."
role = "Your role: builder. ..."
packs = ["dbbuilder"]

[pack.dbbuilder]
targets = ["agents", "eitri_nid"]          # names from [db.connections]
```

Then `sah-agents config add service.agents eitri` and `sah-agents apply`. `sah-agents list` shows every agent; `sah-agents packs` lists the packs and their settings. A definition is checked when it's loaded: unknown packs or settings, or a bad name, are errors.

**Packs** are reviewed bundles of tools; an agent gets only the tools of its packs. The firewall and network allow-lists open the databases a pack's settings name, and nothing else.

| Pack | Tools | Settings |
| --- | --- | --- |
| `dbbuilder` | list_targets, list_databases, create_database, list_inbox, preview_file, create_tables (from a schema file), import_csv, describe | `targets`: connections it may build on |

dbbuilder asks before every change: each changing tool returns a plan first and acts only when called again with `confirmed=true` after your yes. Schema files may only create things (tables, indexes, schemas, types, sequences, comments, `ALTER TABLE ... ADD`); nothing is dropped. On the agents' Postgres (`agents`) that's already so. For another server, give its connection a role with `CREATEDB` and nothing more (not superuser).

**Building on another server (e.g. nidavellir).** Give Eitri a role there that can create databases and nothing more, and take away the default that lets every role connect to every database (`CONNECT` for `PUBLIC`), so Eitri can't open `home` or your other databases:
```bash
sudo -u postgres psql -c "CREATE ROLE eitri LOGIN CREATEDB"
sudo -u postgres psql -c "\password eitri"
sudo -u postgres psql -c "REVOKE CONNECT ON DATABASE home FROM PUBLIC" -c "GRANT CONNECT ON DATABASE home TO cal"
# Databases any role may still connect to (decide for each: revoke from PUBLIC, grant to its users):
sudo -u postgres psql -Atc "SELECT datname FROM pg_database WHERE NOT datistemplate AND has_database_privilege('public', datname, 'CONNECT')"
```
Owners and superusers keep their access. Add `host all eitri 192.168.20.14/32 scram-sha-256` to `pg_hba.conf` there, its password to `/var/lib/sah-agents/.pgpass` here, and a connection such as `eitri_nid = "host=nidavellir dbname=postgres user=eitri"`.

**The inbox** (`service.inbox`, default `/srv/agents-at-home/inbox`) is where you hand agents files: you write, agents read. Upload in the hub, or copy files in.

**With code:** write `sah_agents/agents/<name>.py` with a subclass of `runner.Agent` (or `agents.base.LLMAgent`). Set `name` and `description`, and implement `handle(msg) -> reply text`, or for an `LLMAgent` set `ROLE` and return tools from `tools()`. Add it to `BUILTIN` in `sah_agents/agents/__init__.py`. simon picks it up from SaH's directory once it runs.

## Applying changes (root helper)

Units and the firewall are written as root. `install.sh --service` installs a fixed helper, `/usr/local/sbin/sah-agents-apply` (no arguments), and a polkit rule that lets your user run it without a password. `sah-agents apply` (and the hub's Apply button) checks the config, then runs it: it renders the units and firewall, writes them, enables or disables them for `service.autostart`, stops agents no longer listed, and restarts what's running.

Everything written into a unit is checked against a narrow pattern first (`sah_agents/validate.py`): names, paths, CPU lists, sizes, hosts. A value with a newline or a stray character stops the apply before anything is written, so editing the config can't smuggle a directive into a root-run unit.

## How it fits together

- **Runner** (`runner.py`) is the Zenoh wrapper. It registers with SaH (`kind: agent`, `format: text`), holds the liveliness token, and handles one whole message at a time. If SaH restarts and forgets the agent, the runner registers again.
- **Envelope** (`envelope.py`) is needed because SaH only carries `from` and `to`. When simon forwards a task, the payload is `{"envelope": "sah-agents/1", "reply_to": "phone", "via": "simon", "text": ...}`, so the worker agent can reply to you directly. A plain text payload is answered back to whoever sent it.
- **Ordering.** SaH delivers turns first in, first out, so a notice simon sends before a forwarded task always plays before that task's reply.

## Known gaps

- Closing the session on the phone doesn't reach simon. Say the release phrase, or wait out the timeout.
- Nothing is secured yet, same as SaH: keep the router on the LAN.

## Development

```bash
python3 -m unittest discover -s tests                     # private Zenoh router + SaH hub (stub backend), fake LLM, rendered units, lanes
SAH_AGENTS_TEST_PG=postgresql:///sah_agents_test python3 -m unittest discover -s tests   # also on Postgres
```
The tests need `eclipse-zenoh`, `langgraph` and SaH next to this repo (or `SAH_PATH`). They need no router, Ollama or speech engines.
