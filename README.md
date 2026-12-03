# sah-agents

Local AI agents on the [switchboard-at-home](https://github.com/DanielAyer/switchboard-at-home) (SaH) trunk. Each agent is a [LangGraph](https://langchain-ai.github.io/langgraph/) graph running on a model served by [Ollama](https://ollama.com), wrapped in a small Zenoh runner that registers it with SaH as a text app.

```
phone ──audio──> SaH (stt-tts) ──text──> simon ──"geneveve, …"──> geneveve
  ^                                                                  │
  └──────────────speech<── SaH <──text── reply to the phone ─────────┘
```

All agents share one Ollama model and differ only in their prompts and tools. That keeps a single model in the 16 GB of VRAM, and each agent's context stays small.

## Agents

| Name | What it does |
| --- | --- |
| `simon` | Router. Speak `<agent>, <task>` and simon forwards the task to that agent, which answers you directly. Also keeps a mailbox of messages left for you. |

Names are lowercase by convention; SaH only allows `a-z`, `0-9` and `-`.

### simon

Set the phone's destination to **simon** once, then:

| You say | What happens |
| --- | --- |
| "geneveve, add milk to my list" | forwarded to geneveve; geneveve answers you directly |
| "and eggs" | still goes to geneveve (sticky) until you name someone else |
| "simon, who's online?" | simon answers himself and drops the sticky destination |
| "good morning simon, any messages" (nothing sticky) | a phrase from `simon.unresolved_replies`, e.g. "I'm not sure who that's for." You restate. |
| "helio, …" while helio is off | "helio isn't online right now." |

- **Matching.** Only the first word is checked, and the match is fuzzy: "genevieve" finds geneveve. The threshold is `simon.match_threshold`, 0.85 by default. A name later in the sentence counts as a mention, not as an address.
- **Sticky destination.** It ends when you say another name, when the agent goes offline, or after `simon.sticky_timeout_s` of silence. Routing state is checkpointed per user, so it survives restarts.
- **Strict structure:** `<agent> <command>`, name first. With no name and nothing sticky, simon picks a reply from `simon.unresolved_replies` (never the same one twice in a row) and forwards nothing. Edit the list with `sah-agents config add|remove simon.unresolved_replies "Who's that for?"`.
- **Talking to simon himself** ("simon, …") uses the LLM. His tools can list who's online, read your messages, and clear the ones you've already heard.

**Messages for you.** Any agent or script can leave you a message in either of two ways:

1. Put on the Zenoh key `sah-agents/simon/mailbox`: JSON `{"from": "printer", "text": "Print done.", "urgent": false}`, or plain text. From the shell: `sah-agents message --from printer "Print done."`
2. An agent sends simon a plain text message on the trunk.

simon stores each message and tells you about it according to `notify_policy()` in `sah_agents/agents/simon.py`. That function is where your notification rules go. The defaults:

- `simon.notify = "next_turn"`: you're told at the start of your next turn through simon ("You have 2 new messages, from printer and geneveve."). If that turn is going to another agent, the notice plays first.
- `urgent: true`, or `simon.notify = "immediate"`: simon also pings you right away if your app is online. The phone only plays the ping while a session is open, so you still get the notice on your next turn.
- Say "simon, read my messages" to hear them.

## Install (laptop)

**1. Ollama and a model**
```bash
curl -fsSL https://ollama.com/install.sh | sh
ollama pull qwen3:14b          # fits the 16 GB GPU; change with: sah-agents config set ollama.model ...
```

**2. Local PostgreSQL**
```bash
sudo apt install postgresql
sudo -u postgres createuser "$USER"
sudo -u postgres createdb -O "$USER" sah_agents
```
The default connection, `postgresql:///sah_agents`, uses the local socket as your user. LangGraph creates its tables on the first run.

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

## Data: shared and siloed

| Where | What | Namespace / key |
| --- | --- | --- |
| checkpointer | each agent's conversation threads | thread id, e.g. `simon:phone` |
| store, silo | one agent's own data | `ctx.own("notes")` → `("agent", "simon", "notes")` |
| store, shared | data every agent can read and write | `ctx.shared("calendar")` → `("shared", "calendar")` |
| named connections | your own tables | `ctx.db("local")`, `ctx.db("nidavellir")` |

The store and checkpointer live on `db.store`, which is `local` by default. The silo boundary is a convention: an agent only touches the namespaces its code asks for.

## Adding an agent

1. Write `sah_agents/agents/<name>.py` with a subclass of `runner.Agent`. Set `name` and `description`, and implement `handle(msg) -> reply text`. `msg.text` is the task and `msg.reply_to` is who hears the reply. The runner sends the reply for you.
2. Add it to `AGENTS` in `sah_agents/agents/__init__.py`.
3. Start it with `sah-agents run <name>`. simon picks it up from SaH's directory.

To build the graph, copy simon's `think` → `tools` loop and compile it with `checkpointer=ctx.checkpointer`.

## How it fits together

- **Runner** (`runner.py`) is the Zenoh wrapper. It registers with SaH (`kind: agent`, `format: text`), holds the liveliness token, and handles one whole message at a time. If SaH restarts and forgets the agent, the runner registers again.
- **Envelope** (`envelope.py`) is needed because SaH only carries `from` and `to`. When simon forwards a task, the payload is `{"envelope": "sah-agents/1", "reply_to": "phone", "via": "simon", "text": ...}`, so the worker agent can reply to you directly. A plain text payload is answered back to whoever sent it.
- **Ordering.** SaH delivers turns first in, first out, so a notice simon sends before a forwarded task always plays before that task's reply.

## Known gaps

- Only one address per utterance for now. "geneveve, …, helio, …" goes entirely to geneveve.
- Closing the session on the phone doesn't reach simon. The sticky destination ends on its timeout or when you say another name.
- Nothing is secured yet, same as SaH: keep the router on the LAN.

## Development

```bash
python3 -m unittest discover -s tests                     # private Zenoh router + SaH hub (stub backend), fake LLM
SAH_AGENTS_TEST_PG=postgresql:///sah_agents_test python3 -m unittest discover -s tests   # also on Postgres
```
The tests need `eclipse-zenoh`, `langgraph` and SaH next to this repo (or `SAH_PATH`). They need no router, Ollama or speech engines.
