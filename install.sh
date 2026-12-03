#!/usr/bin/env bash
# sah-agents installer.
#
#   ./install.sh               install or update (run again after every git pull)
#   ./install.sh --uninstall   remove the program and the `sah-agents` launcher (config is kept)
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
echo
echo "Done. Next: sah-agents check   then   sah-agents run simon"
