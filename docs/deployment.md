# Deployment strategy

**Develop** on RavensNest's everyday OS, with systemd hardening as the sandbox.
**Deploy** to a dedicated boot: a separate OS install on the same laptop that runs only the agent stack.

The hardening stays on in the dedicated OS too. The dedicated boot adds isolation from your personal files and desktop; the hardening still keeps agents apart from each other and from Ollama. The two layers stack.

| | Development (everyday OS) | Deployment (dedicated boot) |
|---|---|---|
| Purpose | build and test while you use the laptop | run the agents as an appliance |
| Isolation | systemd sandbox, shares the OS with your desktop | separate OS; your files aren't even mounted, plus the same sandbox |
| Pool | CPUs 6–19, 10 cores, 24 GB (CPUs 0–5 and the rest stay yours) | widen it: there's no desktop to protect |
| Runs when | the laptop is on that OS | only when booted into it |

## Rules that keep the move cheap

Follow these while developing so deploying stays a fresh install plus a data copy:

1. **State lives in four known places, never under `/home`.**
   | What | Where | Moves by |
   |---|---|---|
   | config | `/etc/sah-agents/config.toml` | copy |
   | agent state | `/var/lib/sah-agents` (incl. `.pgpass`) | copy |
   | conversations, mailbox, store | Postgres database `sah_agents` | `pg_dump` / `pg_restore` |
   | models | `/usr/share/ollama/.ollama` | copy, or `ollama pull` again |
2. **No dependence on the desktop session.** Services start at boot as system users. Nothing reads `~`, a GUI, a keyring, or anything that needs you logged in.
3. **Machine-specific facts belong in config, not code.** CPU ranges, pool sizes, model choice, hostnames. The new OS gets the same code and a different config.
4. **Everything installs from the repo.** `install.sh --service` builds the whole stack: user, code, units, Postgres role, Ollama drop-in. Anything set up by hand gets added to the installer or written down here.
5. **Network rules are rendered per machine.** Hostnames resolve to IPs when the units are written, so run `install.sh --service` on the new OS rather than copying unit files over.
6. **nidavellir doesn't change.** SaH, the Zenoh router and nidavellir's Postgres stay where they are. The dedicated boot is just another client of them.

## The dedicated boot, when you're ready

1. **Partition:** shrink the everyday OS partition and create a new one, about 60–100 GB (OS, Postgres, a few models).
   - Optional: a small shared data partition for models, mounted in both systems, saves downloading them twice. Point `ollama.home` at it.
2. **Install a minimal OS:** Ubuntu Server, no desktop, on the new partition. GRUB then offers both at boot.
3. **Base stack:** NVIDIA driver, PostgreSQL, Ollama, git, python3-venv.
4. **Repos:** clone `switchboard-at-home` and `sah-agents` side by side, then run `./install.sh --service`.
5. **Widen the pool** in `/etc/sah-agents/config.toml`, for example `service.pool_cpus = "0-19"` and a larger `pool_memory_max`. Then run `install.sh --service` again.
6. **Bring data across** from the everyday OS (mounted read-only or copied):
   ```bash
   pg_dump -Fc sah_agents > sah_agents.dump        # on the dev OS
   pg_restore -d sah_agents --clean sah_agents.dump  # on the dedicated OS
   ```
   Then copy `/var/lib/sah-agents` and the config, keeping the new pool settings.
7. **Check:** `sah-agents check`, `ollama ps` (should show 100% GPU), and talk to simon from the phone.

## Open decisions for deployment

- **Disk encryption** (LUKS) for the dedicated partition.
- **Headless boot:** default to the agent OS, or pick it by hand at each boot.
- **Model size:** with no desktop using the GPU, all 16 GB is free. qwen3:14b, or the two-model setup (option B), becomes an option.
- **Zenoh access control** on nidavellir. Not needed for the move, but it's the next layer of containment.
