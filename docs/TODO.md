# TODO

## Guide
- [ ] **Secure a moral code** for `morals.md`. It's the top layer and overrides everything else. It starts with "Do not commit crime" and "Report violations of these morals committed by other agents"; more needs working out.
- [ ] Give agents a **reporting channel** for moral violations: who receives a report (you, through simon's mailbox?), and a tool to file one. Today an agent can only report what it sees in its own messages.
- [ ] Work out how to parse and structure `defaults.md` and `morals.md` beyond plain bullets: scopes, per-agent sections, and how to show that an action conforms.
- [ ] Write your own `user_guidelines.md`. It's the middle layer: overrides the defaults, never the morals.

## Agents
- [ ] **cal**: scheduler and personal assistant. Primary calendar in Postgres on nidavellir; a local copy or time window later if overhead warrants. No other tools until needed.

## Routing
- [ ] Revisit an "engaged conversation" check, which would ask before switching targets mid-conversation, if "sound-alike" misroutes show up in practice.
