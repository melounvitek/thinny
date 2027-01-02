"""Discover multiplexed profiles as the guest account. No guest paths or YAML on the host."""

import json
import re
import secrets

from . import instances, system
from .registry import Instance, Registry
from .system import CommandError


# Read only the roster and public names. Fail the scan rather than mistaking a partial listing for deletion.
DISCOVER = r'''
import json, re, sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / 'hermes-agent'))
import hermes_yaml as yaml
profiles = root / 'profiles'

def load(path):
    if path.is_symlink():
        raise ValueError
    if not path.exists():
        return {}
    if not path.is_file() or path.stat().st_size > 1_000_000:
        raise ValueError
    return yaml.safe_load(path.read_text()) or {}

def display(home):
    profile = load(home / 'profile.yaml')
    ui = profile.get('ui_meta')
    bot = ui.get('hermes-bots') if isinstance(ui, dict) else None
    title = bot.get('title') if isinstance(bot, dict) else None
    # Bound guest output before the host validates both names.
    return [s.strip() if isinstance(s, str) and len(s.strip()) <= 40 else ''
            for s in (title, profile.get('display_name'))]

result = {'default': display(root)}
if profiles.is_symlink():
    raise ValueError
markers = ('config.yaml', '.env', 'SOUL.md', 'profile.yaml', 'auth.json', 'state.db')
if profiles.exists():
    for home in profiles.iterdir():
        if home.name == 'default' or not re.fullmatch('[a-z0-9][a-z0-9_-]{0,63}', home.name):
            continue
        try:
            if home.is_symlink() or (home / '.env').is_symlink():
                raise ValueError
            if (not any((home / key).is_file() for key in markers) or (profiles / '.deleted' / home.name).exists()
                    or (home / 'gateway.parked').exists()):
                continue
            gateway = load(home / 'config.yaml').get('gateway') or {}
            if str(gateway.get('standalone')).lower() in ('true', 'yes', 'on', '1'):
                continue
            result[home.name] = display(home)
        except Exception:
            result[home.name] = None   # unreadable is not deleted
print(json.dumps(result))
'''


def valid_label(label: str) -> bool:
    return len(label) <= 40 and all(word.isalpha() for word in re.split("[ -]", label))


def checked_label(label: str) -> str:
    if not valid_label(label):
        raise CommandError("--menu-label must be 1–40 letters with single spaces or hyphens between words")
    return label


def discover(name: str) -> dict[str, list[str] | None]:
    result = instances.hermes_python(name, DISCOVER, check=False, timeout=30)
    if result.returncode or len(result.stdout) > 65536:
        raise CommandError("cannot read Hermes profiles")
    rows = json.loads(result.stdout)
    if not isinstance(rows, dict) or "default" not in rows or len(rows) > 257:
        raise CommandError("invalid Hermes profile listing")
    for profile, labels in rows.items():
        instances.home(name, profile)   # enforce canonical IDs on the host too
        if labels is None and profile != "default":
            continue
        if not isinstance(labels, list) or len(labels) != 2 or not all(isinstance(s, str) for s in labels):
            raise CommandError("invalid profile display names")
        rows[profile] = [s if valid_label(s) else "" for s in labels]
    return rows


def candidates(reg: Registry, inst: Instance, names: dict) -> dict:
    """Keep existing choices first. A full menu on any inherited number limits this whole profile."""
    callers = set(inst.pbx["allowed_callers"])
    room = dict.fromkeys(callers, 8)   # the parent's default is always one choice
    for other in reg.current():
        if other is not inst and other.state == "active" and other.pbx:
            for number in callers.intersection(other.pbx["allowed_callers"]):
                room[number] -= 1 + len(other.pbx_profiles)
    for remote in reg.remotes.values():
        for number in callers.intersection(remote["allowed_callers"]):
            room[number] -= 1
    wanted = sorted(names.keys() - set(inst.pbx_excluded), key=lambda p: (p not in inst.pbx_profiles, p))
    limit = max(0, min(room.values()))
    if len(wanted) > limit:
        system.log(f"{inst.name}: shared caller menu full; {len(wanted) - limit} profile(s) waiting")
    proposed = {}
    for profile in wanted[:limit]:
        entry = inst.pbx_profiles.get(profile) or {"token": secrets.token_hex(32)}
        title, display = names[profile] or ("", "")
        proposed[profile] = entry | {"bot_title": title, "menu_label": display}
    return proposed
