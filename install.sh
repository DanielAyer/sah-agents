#!/usr/bin/env bash
# sah-agents installer.
#
#   ./install.sh               install or update (run again after every git pull)
#   ./install.sh --uninstall   remove the program and the `sah-agents` launcher (config is kept)
#   ./install.sh --service     also run the agents as systemd services in a resource pool (sudo):
#                              system user sah-agents, code in /opt/sah-agents, config in
#                              /etc/sah-agents/config.toml, units rendered from that config.
#                              Re-run after changing limits, profiles or network settings.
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

if [[ "${1:-}" == "--remove-service" ]]; then
  for unit in $(systemctl list-units --all --plain --no-legend 'sah-agent@*' | awk '{print $1}'); do
    sudo systemctl disable --now "$unit" || true
  done
  sudo systemctl disable --now sah-agents-firewall.service 2>/dev/null || true
  sudo nft delete table inet sah_agents 2>/dev/null || true
  sudo rm -f /etc/polkit-1/rules.d/50-sah-agents.rules
  sudo rm -rf "$UNITS"/sah-agent@*.service.d "$UNITS/sah-agent@.service" "$UNITS/sah-agents-firewall.service" \
              "$UNITS/agents.slice" "$UNITS/agents-llm.slice" "$UNITS/agents-work.slice" \
              "$UNITS/ollama.service.d/sah-agents.conf"
  sudo systemctl daemon-reload
  systemctl list-unit-files ollama.service >/dev/null 2>&1 && sudo systemctl restart ollama || true
  echo "Removed the services. Kept $SVC_APP, $SVC_ETC and /var/lib/sah-agents."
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
{
  echo '#!/bin/sh'
  echo '# sah-agents launcher (written by install.sh)'
  echo "export PYTHONPATH=\"$APP\${PYTHONPATH:+:\$PYTHONPATH}\""
  echo "exec \"$VPY\" -m sah_agents \"\$@\""
} > "$LAUNCHER"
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

# --- config: one shared file, editable by you, readable by the services ---------------------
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
sudo chown "$USER:$SVC_USER" "$SVC_ETC/config.toml"
sudo chmod 0640 "$SVC_ETC/config.toml"
sudo chmod 0755 "$SVC_ETC"
# The guide (morals > user guidelines > defaults): yours to edit, readable by the services.
sudo mkdir -p "$SVC_ETC/guide"
for f in morals.md user_guidelines.md defaults.md; do
  if [[ ! -f "$SVC_ETC/guide/$f" ]]; then
    sudo cp "$HERE/sah_agents/guide_templates/$f" "$SVC_ETC/guide/$f"
    echo "Added $SVC_ETC/guide/$f"
  fi
done
sudo chown -R "$USER:$SVC_USER" "$SVC_ETC/guide"
sudo chmod 0750 "$SVC_ETC/guide"
sudo chmod 0640 "$SVC_ETC/guide"/*.md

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

# --- PostgreSQL: role and database for the service user -------------------------------------
if command -v psql >/dev/null 2>&1 && systemctl is-active --quiet postgresql; then
  if [[ -z "$(sudo -u postgres psql -Atc "select 1 from pg_roles where rolname='$SVC_USER'")" ]]; then
    sudo -u postgres createuser "$SVC_USER"
    echo "Created Postgres role $SVC_USER"
  fi
  OWNER="$(sudo -u postgres psql -Atc "select pg_get_userbyid(datdba) from pg_database where datname='sah_agents'")"
  if [[ -z "$OWNER" ]]; then
    sudo -u postgres createdb -O "$SVC_USER" sah_agents
    echo "Created database sah_agents (owner $SVC_USER)"
  elif [[ "$OWNER" != "$SVC_USER" ]]; then
    echo
    echo "STOPPED: database sah_agents belongs to '$OWNER', so the service user can't run its"
    echo "migrations. Hand it over (keeps the data), then run ./install.sh --service again:"
    echo "  sudo -u postgres psql -d sah_agents -c 'REASSIGN OWNED BY \"$OWNER\" TO \"$SVC_USER\"'"
    echo "  sudo -u postgres psql -c 'ALTER DATABASE sah_agents OWNER TO \"$SVC_USER\"'"
    echo "(REASSIGN moves everything $OWNER owns in that database; nothing outside it.)"
    exit 1
  fi
else
  echo "PostgreSQL isn't running here: create role and database '$SVC_USER'/sah_agents yourself."
fi

# --- firewall (per-agent outbound rules) ---------------------------------------------------------
SVC_RUN() { SAH_AGENTS_CONFIG="$SVC_ETC/config.toml" PYTHONPATH="$SVC_APP:$SVC_APP/vendor" \
              "$SVC_APP/venv/bin/python" -m sah_agents "$@"; }
FIREWALL="$(SVC_RUN config get service.firewall)"
FW_FILE="$(SVC_RUN config get service.firewall_file | tr -d '"')"
if [[ "$FIREWALL" == "true" ]]; then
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
  FW_TMP="$(mktemp)"
  SVC_RUN firewall render "$FW_TMP"
  sudo nft -c -f "$FW_TMP" 2>/dev/null || {
    # The catch-all names agents.slice's cgroup; make sure the slice is up, then check again.
    sudo systemctl start agents.slice 2>/dev/null || true
    sudo nft -c -f "$FW_TMP" || { echo "STOPPED: the firewall rules didn't check out (above)."; exit 1; }
  }
  sudo install -m 0644 "$FW_TMP" "$FW_FILE"
  rm -f "$FW_TMP"
  echo "Wrote the agent firewall to $FW_FILE"
  for other in ufw firewalld; do
    if systemctl is-active --quiet "$other" 2>/dev/null; then
      echo "Note: $other is active. sah-agents uses its own nftables table and leaves $other's rules alone."
    fi
  done
fi

# --- units ------------------------------------------------------------------------------------
RENDER="$(mktemp -d)"
trap 'rm -rf "$RENDER"' EXIT
SAH_AGENTS_CONFIG="$SVC_ETC/config.toml" PYTHONPATH="$SVC_APP:$SVC_APP/vendor" \
  "$SVC_APP/venv/bin/python" -m sah_agents service render "$RENDER" >/dev/null
if ! systemctl list-unit-files ollama.service >/dev/null 2>&1; then
  echo "ollama.service not found: skipping its drop-in (install Ollama, then re-run this)."
  rm -rf "$RENDER/ollama.service.d"
fi
sudo cp -r "$RENDER"/. "$UNITS"/
sudo systemctl daemon-reload
echo "Wrote units to $UNITS:"
(cd "$RENDER" && find . -type f | sed 's|^\./|  |' | sort)

AUTOSTART="$(SVC_RUN config get service.autostart)"
if [[ "$AUTOSTART" == "true" ]]; then ENABLE=enable; else ENABLE=disable; fi
# Only restart what's already running (to load new code); on demand, nothing else starts.
running() { [[ "$AUTOSTART" == "true" ]] || systemctl is-active --quiet "$1"; }

# Let you start and stop exactly these units without sudo (sah-agents up/down/session).
if [[ -d /etc/polkit-1/rules.d ]]; then
  sudo tee /etc/polkit-1/rules.d/50-sah-agents.rules >/dev/null <<POLKIT
// Written by sah-agents install.sh --service: lets $USER start/stop the agents,
// Ollama and the agent firewall (sah-agents, sah-agents up/down) without sudo.
polkit.addRule(function(action, subject) {
  if (action.id == "org.freedesktop.systemd1.manage-units" && subject.user == "$USER") {
    var unit = action.lookup("unit"), verb = action.lookup("verb");
    if (unit && (/^sah-agent@[a-z0-9-]+\.service$/.test(unit) || unit == "ollama.service" ||
                 unit == "sah-agents-firewall.service") &&
        (verb == "start" || verb == "stop" || verb == "restart")) {
      return polkit.Result.YES;
    }
  }
});
POLKIT
  echo "Let $USER start and stop the agents without sudo (polkit rule)"
fi

if [[ -f "$RENDER/sah-agents-firewall.service" ]]; then
  sudo systemctl $ENABLE --quiet sah-agents-firewall.service
  if running sah-agents-firewall.service; then
    sudo systemctl restart sah-agents-firewall.service
    echo "Loaded the agent firewall (nftables table inet sah_agents)"
  fi
fi
if [[ -d "$RENDER/ollama.service.d" ]]; then
  # The hardened service can't load kernel modules, so load nvidia-uvm at boot (and now).
  if [[ ! -f /etc/modules-load.d/nvidia-uvm.conf ]]; then
    echo nvidia-uvm | sudo tee /etc/modules-load.d/nvidia-uvm.conf >/dev/null
    echo "Added nvidia-uvm to /etc/modules-load.d (loads at boot)"
  fi
  sudo modprobe nvidia-uvm 2>/dev/null || echo "Could not load nvidia-uvm now: is the NVIDIA driver installed?"
  sudo systemctl $ENABLE --quiet ollama.service
  if running ollama.service; then
    sudo systemctl restart ollama
    echo "Restarted ollama in agents-llm.slice"
  fi
fi
# Agents that were running but are no longer in service.agents: stop and remove them.
for unit in $(systemctl list-units --all --plain --no-legend 'sah-agent@*' | awk '{print $1}'); do
  name="${unit#sah-agent@}"; name="${name%.service}"
  if [[ ! -d "$RENDER/sah-agent@$name.service.d" ]]; then
    sudo systemctl disable --now "$unit" 2>/dev/null || true
    sudo rm -rf "$UNITS/sah-agent@$name.service.d"
    echo "Stopped sah-agent@$name (not in service.agents)"
  fi
done
for dropin in "$RENDER"/sah-agent@*.service.d; do
  name="$(basename "$dropin" .service.d)"; name="${name#sah-agent@}"
  sudo systemctl $ENABLE --quiet "sah-agent@$name.service"
  if running "sah-agent@$name.service"; then
    sudo systemctl restart "sah-agent@$name.service"
    echo "Started sah-agent@$name"
  fi
done

echo
if [[ "$AUTOSTART" != "true" ]]; then
  echo "On demand: nothing starts at boot. Run 'sah-agents' to start everything (Ctrl-C stops it),"
  echo "or 'sah-agents up' / 'sah-agents down'. (Start at boot: sah-agents config set service.autostart true)"
fi
echo "Done. Config: $SVC_ETC/config.toml (sah-agents config ... edits it; re-run --service after"
echo "changing limits or networks). Logs: journalctl -u 'sah-agent@*' -f"
echo "Pool usage: systemd-cgtop agents.slice"
echo "Pull models with: sah-agents ollama pull <model>   (Ollama is otherwise local-only)"
echo "Firewall drops: journalctl -k | grep 'sah-agents drop'"
echo "GPU check: ollama run ${OLLAMA_CHECK_MODEL:-qwen3:8b} hi >/dev/null && sah-agents check   (want: % on GPU)"
