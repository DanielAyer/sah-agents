#!/usr/bin/env bash
# sah-agents installer.
#
#   ./install.sh               install or update (run again after every git pull)
#   ./install.sh --uninstall   remove the program and the `sah-agents` launcher (config is kept)
#   ./install.sh --service     also run the agents as systemd services in a resource pool (sudo):
#                              system user sah-agents runs the agents; admin user aah_user owns
#                              the config (/etc/sah-agents) and may start/stop/apply; code in
#                              /opt/sah-agents; the agents' own Postgres on port 5433.
#                              Re-run after updating the code; 'sah-agents apply' after config changes.
#   ./install.sh --remove-service   stop and remove the services and the firewall
#                                   (keeps /etc config and data)
#
# The first install asks for your name (the release phrase is "<name> out"). To skip
# the question: SAH_AGENTS_USER_NAME=Dan ./install.sh   Change it later with
#   sah-agents config set user.name <name>
#
# Installs into ~/.local/opt/sah-agents with its own venv and writes
# ~/.local/bin/sah-agents. switchboard-at-home's code is linked in read-only
# (agents use its protocol and TrunkApp); it is found, in order, at:
#   $SAH_PATH, the installed `sah` launcher, or ../switchboard-at-home next to this repo.
# Ollama and PostgreSQL are separate installs: see README.md.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP="${SAH_AGENTS_APP_DIR:-$HOME/.local/opt/sah-agents}"
BIN="${SAH_AGENTS_BIN_DIR:-$HOME/.local/bin}"
LAUNCHER="$BIN/sah-agents"

UNITS=/etc/systemd/system
SVC_USER=sah-agents
SVC_APP=/opt/sah-agents
SVC_ETC=/etc/sah-agents
ADMIN="${SAH_AGENTS_ADMIN:-aah_user}"        # owns the config; the only user polkit lets manage the agents
ADMIN_HOME=/var/lib/aah
AGENTS_PG_PORT="${SAH_AGENTS_PG_PORT:-5433}"
DIRECT=/opt/sah-agents/bin/sah-agents        # runs the CLI directly (as the admin user)

if [[ "${1:-}" == "--remove-service" ]]; then
  for unit in $(systemctl list-units --all --plain --no-legend 'sah-agent@*' | awk '{print $1}'); do
    sudo systemctl disable --now "$unit" || true
  done
  sudo systemctl disable --now sah-agents-firewall.service 2>/dev/null || true
  sudo nft delete table inet sah_agents 2>/dev/null || true
  sudo rm -f /etc/polkit-1/rules.d/50-sah-agents.rules /usr/local/sbin/sah-agents-apply \
             /usr/local/sbin/sah-agents-check /etc/sudoers.d/sah-agents
  sudo rm -rf "$UNITS"/sah-agent@*.service.d "$UNITS/sah-agent@.service" "$UNITS/sah-agents-firewall.service" \
              "$UNITS/agents.slice" "$UNITS/agents-llm.slice" "$UNITS/agents-work.slice" \
              "$UNITS/ollama.service.d/sah-agents.conf"
  sudo systemctl daemon-reload
  systemctl list-unit-files ollama.service >/dev/null 2>&1 && sudo systemctl restart ollama || true
  echo "Removed the services. Kept $SVC_APP, $SVC_ETC, /var/lib/sah-agents, the $ADMIN user and"
  echo "the agents' Postgres (remove it with: sudo pg_dropcluster --stop <version> agents)."
  exit 0
fi

if [[ "${1:-}" == "--uninstall" ]]; then
  rm -rf "$APP" "$LAUNCHER"
  echo "Removed $APP and $LAUNCHER. Config kept in ~/.config/sah-agents."
  exit 0
fi

# --- find switchboard-at-home -----------------------------------------------------------
SAH=""
for candidate in "${SAH_PATH:-}" \
    "$( [[ -x "$(command -v sah || true)" ]] && sed -n 's/^export PYTHONPATH="\([^$"]*\).*/\1/p' "$(command -v sah)" | head -1 )" \
    "$HERE/../switchboard-at-home"; do
  if [[ -n "$candidate" && -f "$candidate/switchboard_at_home/client.py" ]]; then
    SAH="$(cd "$candidate" && pwd)"; break
  fi
done
if [[ -z "$SAH" ]]; then
  echo "switchboard-at-home not found. Clone it next to this repo:"
  echo "  git clone https://github.com/DanielAyer/switchboard-at-home $HERE/../switchboard-at-home"
  echo "or point at it: SAH_PATH=/path/to/switchboard-at-home ./install.sh"
  exit 1
fi
echo "Using switchboard-at-home in $SAH"

# --- python ------------------------------------------------------------------------------
PY=""
for candidate in python3 python3.13 python3.12 python3.11; do
  if command -v "$candidate" >/dev/null 2>&1 &&
     "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    PY="$candidate"; break
  fi
done
[[ -z "$PY" ]] && { echo "Need Python 3.11 or newer (sudo apt install python3 python3-venv)"; exit 1; }

# --- program files and venv --------------------------------------------------------------
echo "Copying program files to $APP"
mkdir -p "$APP"
if [[ -n "$(find "$APP" -user root -print -quit 2>/dev/null)" ]]; then
  sudo chown -R "$(id -u):$(id -g)" "$APP"     # leftovers from a run as root
fi
rm -rf "$APP/sah_agents"
cp -r "$HERE/sah_agents" "$APP/"
find "$APP/sah_agents" -name __pycache__ -prune -exec rm -rf {} +
cp "$HERE/README.md" "$APP/" 2>/dev/null || true

if [[ ! -x "$APP/venv/bin/python" ]]; then
  echo "Creating venv"
  "$PY" -m venv "$APP/venv" || { echo "venv failed: sudo apt install python3-venv"; exit 1; }
fi
VPY="$APP/venv/bin/python"
echo "Installing dependencies (requirements.txt)"
"$VPY" -m pip install --quiet --upgrade pip
"$VPY" -m pip install --quiet --upgrade -r "$HERE/requirements.txt"

SITE="$("$VPY" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
echo "$SAH" > "$SITE/switchboard_at_home_link.pth"
echo "Linked switchboard-at-home into the venv"

# --- launcher ------------------------------------------------------------------------------
mkdir -p "$BIN"
write_launcher() {
  if [[ ! -x "$DIRECT" && -f "$SVC_ETC/config.toml" && ! -r "$SVC_ETC/config.toml" ]]; then
    # Services half-installed (the config already belongs to the admin user, the admin
    # command isn't there yet): edit the config as root until install.sh --service finishes.
    {
      echo '#!/bin/sh'
      echo '# sah-agents launcher (written by install.sh): temporary, until install.sh --service finishes.'
      # -B / PYTHONDONTWRITEBYTECODE: as root, don't leave root-owned files in your folder.
      echo "exec sudo env PYTHONDONTWRITEBYTECODE=1 SAH_AGENTS_CONFIG=\"$SVC_ETC/config.toml\" PYTHONPATH=\"$APP\" \"$VPY\" -B -m sah_agents \"\$@\""
    } > "$LAUNCHER"
  elif [[ -x "$DIRECT" ]]; then
    # Services installed: the config belongs to the admin user, so act as it (sudo).
    {
      echo '#!/bin/sh'
      echo "# sah-agents launcher (written by install.sh): runs as $ADMIN, who owns the config."
      echo "exec sudo -u $ADMIN $DIRECT \"\$@\""
    } > "$LAUNCHER"
  else
    {
      echo '#!/bin/sh'
      echo '# sah-agents launcher (written by install.sh)'
      echo "export PYTHONPATH=\"$APP\${PYTHONPATH:+:\$PYTHONPATH}\""
      echo "exec \"$VPY\" -m sah_agents \"\$@\""
    } > "$LAUNCHER"
  fi
}
write_launcher
chmod 755 "$LAUNCHER"
echo "Wrote $LAUNCHER"
case ":$PATH:" in *":$BIN:"*) ;; *) echo "Add $BIN to your PATH to run 'sah-agents'.";; esac

# --- your name (the release phrase is "<name> out") -------------------------------------
CURRENT_NAME="$("$LAUNCHER" config get user.name 2>/dev/null | tr -d '"' || true)"
if [[ -z "$CURRENT_NAME" ]]; then
  NAME="${SAH_AGENTS_USER_NAME:-}"
  if [[ -z "$NAME" && -t 0 ]]; then
    read -rp "Your name (you'll say '<name> out' to release an agent): " NAME
  fi
  if [[ -n "$NAME" ]]; then
    "$LAUNCHER" config set user.name "$NAME" >/dev/null
    echo "Release phrase: '$NAME out'"
  else
    echo "No name set: the release phrase is 'user out' (sah-agents config set user.name <name>)"
  fi
fi
if [[ "${1:-}" != "--service" ]]; then
  echo
  echo "Done. Next: sah-agents check   then   sah-agents run simon"
  exit 0
fi

# === --service ===========================================================================
echo
echo "Installing the services (needs sudo)"

# --- system user ---------------------------------------------------------------------------
if ! id "$SVC_USER" >/dev/null 2>&1; then
  sudo useradd --system --home-dir /var/lib/sah-agents --no-create-home \
       --shell /usr/sbin/nologin "$SVC_USER"
  echo "Created system user $SVC_USER"
fi

# --- admin user: owns the config, runs the web hub, may start/stop/apply ---------------------
if ! id "$ADMIN" >/dev/null 2>&1; then
  sudo useradd --system --create-home --home-dir "$ADMIN_HOME" --shell /usr/sbin/nologin "$ADMIN"
  echo "Created admin user $ADMIN (you act as it with sudo; the 'sah-agents' launcher does that)"
fi
getent group systemd-journal >/dev/null && sudo usermod -aG systemd-journal "$ADMIN"   # read the agents' logs

# --- config: one shared file, owned by the admin user, readable by the services --------------
if [[ ! -f "$SVC_ETC/config.toml" ]]; then
  sudo mkdir -p "$SVC_ETC"
  USER_CFG="${XDG_CONFIG_HOME:-$HOME/.config}/sah-agents/config.toml"
  if [[ -f "$USER_CFG" ]]; then
    sudo cp "$USER_CFG" "$SVC_ETC/config.toml"
    echo "Copied $USER_CFG to $SVC_ETC/config.toml (that file is now the one in use)"
  else
    echo "# sah-agents config: every key has a default; see 'sah-agents config show'" \
      | sudo tee "$SVC_ETC/config.toml" >/dev/null
  fi
fi
sudo chown "$ADMIN:$SVC_USER" "$SVC_ETC/config.toml"
sudo chmod 0640 "$SVC_ETC/config.toml"
sudo chmod 0755 "$SVC_ETC"
# The guide (morals > user guidelines > defaults): the admin user edits, the services read.
sudo mkdir -p "$SVC_ETC/guide"
for f in morals.md user_guidelines.md defaults.md; do
  if ! sudo test -f "$SVC_ETC/guide/$f"; then     # as root: the folder isn't yours to read
    sudo cp "$HERE/sah_agents/guide_templates/$f" "$SVC_ETC/guide/$f"
    echo "Added $SVC_ETC/guide/$f"
  fi
done
sudo chown -R "$ADMIN:$SVC_USER" "$SVC_ETC/guide"
sudo chmod 0750 "$SVC_ETC/guide"
sudo find "$SVC_ETC/guide" -maxdepth 1 -name '*.md' -exec chmod 0640 {} +

# --- code and venv in /opt (services can't see /home) ---------------------------------------
sudo mkdir -p "$SVC_APP/vendor"
sudo rm -rf "$SVC_APP/sah_agents" "$SVC_APP/vendor/switchboard_at_home"
sudo cp -r "$HERE/sah_agents" "$SVC_APP/"
sudo cp -r "$SAH/switchboard_at_home" "$SVC_APP/vendor/"
sudo find "$SVC_APP" -name __pycache__ -prune -exec rm -rf {} +
if [[ ! -x "$SVC_APP/venv/bin/python" ]]; then
  sudo "$PY" -m venv "$SVC_APP/venv"
fi
sudo "$SVC_APP/venv/bin/python" -m pip install --quiet --upgrade pip
sudo "$SVC_APP/venv/bin/python" -m pip install --quiet --upgrade -r "$HERE/requirements.txt"
sudo chmod -R a+rX "$SVC_APP"
echo "Installed code into $SVC_APP (switchboard-at-home copied from $SAH)"

# The CLI, run directly: the admin user's command (your launcher runs it with sudo -u $ADMIN).
sudo install -d -m 0755 "$SVC_APP/bin"
sudo tee "$DIRECT" >/dev/null <<LAUNCH
#!/bin/sh
# sah-agents, run directly from $SVC_APP (written by install.sh --service).
cd / || exit 1
exec env SAH_AGENTS_CONFIG="$SVC_ETC/config.toml" PYTHONPATH="$SVC_APP:$SVC_APP/vendor" \\
  "$SVC_APP/venv/bin/python" -m sah_agents "\$@"
LAUNCH
sudo chmod 0755 "$DIRECT"
SVC_RUN() { sudo -u "$ADMIN" "$DIRECT" "$@"; }
# 'sah-agents check' runs as the service user (its passwords, its firewall rules): a fixed
# helper the admin user may run as $SVC_USER without a password.
sudo tee /usr/local/sbin/sah-agents-check >/dev/null <<CHECK
#!/bin/sh
cd / || exit 1
exec env -i PATH=/usr/bin:/bin HOME=/var/lib/$SVC_USER SAH_AGENTS_CONFIG="$SVC_ETC/config.toml" \\
  PYTHONPATH="$SVC_APP:$SVC_APP/vendor" "$SVC_APP/venv/bin/python" -m sah_agents check --as-me
CHECK
sudo chmod 0755 /usr/local/sbin/sah-agents-check
SUDOERS_TMP="$(mktemp)"
echo "$ADMIN ALL=($SVC_USER) NOPASSWD: /usr/local/sbin/sah-agents-check" > "$SUDOERS_TMP"
sudo visudo -cqf "$SUDOERS_TMP" && sudo install -o root -g root -m 0440 "$SUDOERS_TMP" /etc/sudoers.d/sah-agents
rm -f "$SUDOERS_TMP"
write_launcher
echo "Your 'sah-agents' command now acts as $ADMIN (sudo)"

# --- the agents' own PostgreSQL (a separate cluster; your other databases stay apart) ---------
DB_UNIT=""
if ! command -v pg_createcluster >/dev/null 2>&1; then
  echo "PostgreSQL isn't installed here, so no agents' Postgres: set db.store to a connection"
  echo "elsewhere, or: sudo apt install postgresql, then run ./install.sh --service again."
else
  if ! pg_lsclusters -h | awk '{print $2}' | grep -qx agents; then
    PG_VER="$(find /usr/lib/postgresql -mindepth 1 -maxdepth 1 -printf '%f\n' | sort -V | tail -1)"
    sudo pg_createcluster --port "$AGENTS_PG_PORT" "$PG_VER" agents -- \
         --auth-local=peer --auth-host=scram-sha-256 >/dev/null
    echo "Created the agents' Postgres: cluster $PG_VER/agents on port $AGENTS_PG_PORT"
  fi
  PG_VER="$(pg_lsclusters -h | awk '$2 == "agents" {print $1}')"
  AGENTS_PG_PORT="$(pg_lsclusters -h | awk '$2 == "agents" {print $3}')"
  PG_ETC="/etc/postgresql/$PG_VER/agents"
  # Settings go in conf.d, quoted. (pg_conftool set writes listen_addresses unquoted, which
  # Postgres rejects; remove what earlier installs set that way.)
  sudo pg_conftool "$PG_VER" agents remove listen_addresses 2>/dev/null || true
  sudo pg_conftool "$PG_VER" agents remove password_encryption 2>/dev/null || true
  sudo install -d -o postgres -g postgres -m 0755 "$PG_ETC/conf.d"
  printf "%s\n" "# Written by sah-agents install.sh: the agents' own Postgres." \
    "listen_addresses = '127.0.0.1'" "password_encryption = 'scram-sha-256'" \
    | sudo tee "$PG_ETC/conf.d/agents-at-home.conf" >/dev/null
  sudo tee "$PG_ETC/pg_hba.conf" >/dev/null <<HBA
# Written by sah-agents install.sh: the agents' own Postgres. Agents log in over TCP on
# 127.0.0.1 with their own roles (members of "agents"); postgres administers it locally.
local  all  postgres              peer
host   all  +agents  127.0.0.1/32 scram-sha-256
HBA
  sudo chown postgres:postgres "$PG_ETC/pg_hba.conf"
  sudo chmod 0640 "$PG_ETC/pg_hba.conf"
  DB_UNIT="postgresql@$PG_VER-agents.service"
  sudo systemctl daemon-reload         # postgresql-common regenerates the cluster's unit settings
  sudo systemctl restart "$DB_UNIT"    # pick up the settings; apply stops it again if on demand
  SVC_RUN config set service.db_unit "$DB_UNIT" >/dev/null
  SVC_RUN config set db.connections.agents "host=127.0.0.1 port=$AGENTS_PG_PORT dbname=agents" >/dev/null
  echo "The agents' Postgres: $DB_UNIT, port $AGENTS_PG_PORT (roles are made by 'sah-agents apply')"
fi

# --- agent definitions and the inbox ---------------------------------------------------------
# Agents defined as role + tool packs (the web hub writes these): the admin user edits, agents read.
sudo mkdir -p "$SVC_ETC/agents.d"
sudo chown "$ADMIN:$SVC_USER" "$SVC_ETC/agents.d"
sudo chmod 0750 "$SVC_ETC/agents.d"
# Files you hand to agents (CSV data, schema files): the admin user writes (the hub's
# Inbox tab), agents read.
INBOX="$(SVC_RUN config get service.inbox | tr -d '"')"
sudo mkdir -p "$INBOX"
sudo chown "$ADMIN:$SVC_USER" "$INBOX"
sudo chmod 2750 "$INBOX"
echo "Inbox for agents: $INBOX"

# --- prerequisites for the firewall --------------------------------------------------------------
if [[ "$(SVC_RUN config get service.firewall)" == "true" ]]; then
  if ! command -v nft >/dev/null 2>&1; then
    echo
    echo "STOPPED: the agent firewall needs nftables:  sudo apt install nftables"
    echo "(or turn it off: sah-agents config set service.firewall false), then re-run."
    exit 1
  fi
  if [[ ! -f /sys/fs/cgroup/cgroup.controllers ]]; then
    echo
    echo "STOPPED: the agent firewall needs cgroup v2 (standard since Ubuntu 21.10)."
    exit 1
  fi
  for other in ufw firewalld; do
    if systemctl is-active --quiet "$other" 2>/dev/null; then
      echo "Note: $other is active. sah-agents uses its own nftables table and leaves $other's rules alone."
    fi
  done
fi
if systemctl list-unit-files ollama.service >/dev/null 2>&1 && \
   [[ "$(SVC_RUN config get ollama.harden)" == "true" ]]; then
  # The hardened service can't load kernel modules, so load nvidia-uvm at boot (and now).
  if [[ ! -f /etc/modules-load.d/nvidia-uvm.conf ]]; then
    echo nvidia-uvm | sudo tee /etc/modules-load.d/nvidia-uvm.conf >/dev/null
    echo "Added nvidia-uvm to /etc/modules-load.d (loads at boot)"
  fi
  sudo modprobe nvidia-uvm 2>/dev/null || echo "Could not load nvidia-uvm now: is the NVIDIA driver installed?"
fi

# --- the apply helper: units, firewall, enable/restart (root, no arguments) ----------------------
APPLY=/usr/local/sbin/sah-agents-apply
# Fill in the paths in a temporary file, then install that: some sudo versions don't pass a
# pipe through to the command as its standard input file.
APPLY_TMP="$(mktemp)"
sed -e "s|@SVC_ETC@|$SVC_ETC|g" -e "s|@SVC_APP@|$SVC_APP|g" "$HERE/scripts/sah-agents-apply" > "$APPLY_TMP"
sudo install -o root -g root -m 0755 "$APPLY_TMP" "$APPLY"
rm -f "$APPLY_TMP"

# Let the admin user start and stop exactly these units, and run the apply helper
# (sah-agents up/down/session/apply, through your launcher or the web hub).
if [[ -d /etc/polkit-1/rules.d ]]; then
  sudo tee /etc/polkit-1/rules.d/50-sah-agents.rules >/dev/null <<POLKIT
// Written by sah-agents install.sh --service: lets $ADMIN start/stop the agents, Ollama,
// the agents' Postgres, the agent firewall and at_home services, and run $APPLY, without a password.
polkit.addRule(function(action, subject) {
  if (subject.user != "$ADMIN") return polkit.Result.NOT_HANDLED;
  if (action.id == "org.freedesktop.systemd1.manage-units") {
    var unit = action.lookup("unit"), verb = action.lookup("verb");
    if (unit && (/^sah-agent@[a-z0-9-]+\.service\$/.test(unit) || /^at-home-[a-z0-9-]+\.service\$/.test(unit) ||
                 unit == "ollama.service" || unit == "sah-agents-firewall.service" ||
                 unit == "${DB_UNIT:-none}") &&
        (verb == "start" || verb == "stop" || verb == "restart")) {
      return polkit.Result.YES;
    }
  }
  if (action.id == "org.freedesktop.policykit.exec" && action.lookup("program") == "$APPLY") {
    return polkit.Result.YES;
  }
  return polkit.Result.NOT_HANDLED;
});
POLKIT
  echo "Let $ADMIN start and stop the agents and apply changes (polkit rule)"
fi

sudo "$APPLY"
AUTOSTART="$(SVC_RUN config get service.autostart)"

echo
if [[ "$AUTOSTART" != "true" ]]; then
  echo "On demand: nothing starts at boot. Run 'sah-agents' to start everything (Ctrl-C stops it),"
  echo "or 'sah-agents up' / 'sah-agents down'. (Start at boot: sah-agents config set service.autostart true)"
fi
echo "Done. Config: $SVC_ETC/config.toml (sah-agents config ... edits it; 'sah-agents apply' after"
echo "changing agents, limits or networks). Logs: journalctl -u 'sah-agent@*' -f"
echo "Pool usage: systemd-cgtop agents.slice"
echo "Pull models with: sah-agents ollama pull <model>   (Ollama is otherwise local-only)"
echo "Firewall drops: journalctl -k | grep 'sah-agents drop'"
echo "GPU check: ollama run ${OLLAMA_CHECK_MODEL:-qwen3:8b} hi >/dev/null && sah-agents check   (want: % on GPU)"
