# TODO

## Guide
- [ ] **Secure a moral code** for `morals.md`. It's the top layer and overrides everything else. It starts with "Do not commit crime" and "Report violations of these morals committed by other agents"; more needs working out.
- [ ] Give agents a **reporting channel** for moral violations: who receives a report (you, through simon's mailbox?), and a tool to file one. Today an agent can only report what it sees in its own messages.
- [ ] Work out how to parse and structure `defaults.md` and `morals.md` beyond plain bullets: scopes, per-agent sections, and how to show that an action conforms.
- [ ] Write your own `user_guidelines.md`. It's the middle layer: overrides the defaults, never the morals.

## Agents
- [x] **cal**: scheduler. Calendar in `calendar.events` on nidavellir; add, list, find, update, and delete (with confirmation).
- [ ] cal: proactive reminders (through simon's mailbox, or straight to the phone).
- [ ] cal: a local copy or time window of the calendar, if the overhead of going to nidavellir every turn shows up.
- [ ] cal: personal-assistant tools, added as they're needed.

## Routing
- [ ] Revisit an "engaged conversation" check, which would ask before switching targets mid-conversation, if "sound-alike" misroutes show up in practice.

## Network
- [x] Agents can break in with a one-line question (interrupts), off by default per agent.
- [ ] **Zenoh access control** on nidavellir's router. Needed before approvals can be trusted: today any agent could pose as simon or the phone.
- [ ] **cerberus**: network gatekeeper, no LLM, `CAP_NET_ADMIN` only. Agents ask it for internet over a local socket (it checks their cgroup); it asks you as an interrupt ("allow" / "deny"); grants are nftables entries with kernel timeouts. Task grants default to 30 min, asking for more at 10% remaining.
- [ ] **Per-agent port firewall** (nftables, by cgroup): default deny; Zenoh, Ollama and DNS allowed; nidavellir Postgres only for agents that use it; extra `connect` entries per profile.
- [ ] **Ollama local only**, with `sah-agents ollama pull` opening 443 just for the pull.

## Installer
- [ ] **Interactive installer.** Every install-time choice is a config key; the installer asks and writes `config.toml`. Detect CPU layout (P-cores and E-cores) for the pool, VRAM for the model and slots, and the time zone. Ask for your name (done), the router address, database connections, and which agents to enable.
