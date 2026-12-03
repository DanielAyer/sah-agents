"""The shared guide: one system prompt prefix for every agent.

Three layers, highest first. A layer only speaks to what it covers; anything it
leaves out passes through to the layer below:

    morals.md            every action must conform to these first
    user_guidelines.md   your own rules
    defaults.md          formatting, response length, basic conduct

The files live in the guide directory: <config dir>/guide (so
/etc/sah-agents/guide once the services are installed, ~/.config/sah-agents/guide
otherwise), or [guide].dir. A file missing there falls back to the bundled
template in sah_agents/guide_templates. HTML comments are stripped, and a file
with nothing left is skipped, so empty layers cost no tokens.

    sah-agents guide init          copy the templates into the guide directory
    sah-agents guide show simon    print the prompt simon gets
"""

from __future__ import annotations

import re
import shutil
from datetime import datetime
from pathlib import Path

from . import config as config_mod

LAYERS = [  # (file, heading), highest precedence first
    ("morals.md", "Morals"),
    ("user_guidelines.md", "User guidelines"),
    ("defaults.md", "Defaults"),
]
TEMPLATES = Path(__file__).parent / "guide_templates"
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_cache: dict[Path, tuple[float, str]] = {}


def guide_dir(cfg: dict) -> Path:
    if cfg["guide"]["dir"]:
        return Path(cfg["guide"]["dir"])
    return config_mod.config_path().parent / "guide"


def _read(path: Path) -> str:
    """File text without comments, re-read only when the file changes."""
    mtime = path.stat().st_mtime
    hit = _cache.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    text = _COMMENT.sub("", path.read_text()).strip()
    _cache[path] = (mtime, text)
    return text


def layer(cfg: dict, filename: str) -> str:
    own = guide_dir(cfg) / filename
    return _read(own if own.exists() else TEMPLATES / filename)


def system_prompt(cfg: dict, name: str, role: str, now: datetime | None = None) -> str:
    """Identity and role, the current time, then the layers in precedence order."""
    tz = cfg["guide"]["timezone"]
    if now is None:
        if tz:
            from zoneinfo import ZoneInfo
            now = datetime.now(ZoneInfo(tz))
        else:
            now = datetime.now().astimezone()
    parts = [
        f"You are {name}, one of several agents in a voice-first assistant system. {role}".strip(),
        f"Current date and time: {now.strftime('%A %B %-d, %Y, %-I:%M %p %Z').strip()}.",
    ]
    present = [(head, text) for f, head in LAYERS if (text := layer(cfg, f))]
    if len(present) == 1:
        parts.append("Follow these guidelines.")
    elif present:
        order = ", then ".join(h for h, _ in present)
        parts.append(f"Follow these guidelines. When they conflict, the earlier section wins: "
                     f"{order}. A section that says nothing about something leaves it to the "
                     f"next one.")
    parts += [f"## {head}\n{text}" for head, text in present]
    return "\n\n".join(parts)


def init(cfg: dict) -> list[str]:
    """Copy any missing templates into the guide directory; never overwrites."""
    d = guide_dir(cfg)
    d.mkdir(parents=True, exist_ok=True)
    made = []
    for f, _ in LAYERS:
        if not (d / f).exists():
            shutil.copy(TEMPLATES / f, d / f)
            made.append(str(d / f))
    return made
