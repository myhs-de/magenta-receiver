"""Optional private channel list and station logos, stored outside the integration.

Expected in /config/magenta_one_private/: favorites.json and logos/<number>.png.
Nothing personal ships with the integration, and updates never touch this folder.
"""
import json
import logging
from pathlib import Path

PRIVATE_DIR = Path(__file__).resolve().parents[2] / "magenta_one_private"
LOGO_DIR = PRIVATE_DIR / "logos"
HAS_LOGOS = LOGO_DIR.is_dir()


def _load(path):
    """Return names and qualities; the numbers must run from 1 without gaps."""
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))["channels"]
        names = tuple(row["name"] for row in rows)
        if [row["number"] for row in rows] != list(range(1, len(rows) + 1)):
            raise ValueError("channel numbers must run from 1 without gaps")
        if not all(isinstance(name, str) and name.strip() for name in names):
            raise ValueError("invalid channel name")
        return names, {row["number"]: row["quality"] for row in rows if row.get("quality")}
    except FileNotFoundError:
        return (), {}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logging.getLogger(__name__).warning("Ignoring %s: %s", path, exc)
        return (), {}


WEB_FAVORITES, WEB_QUALITIES = _load(PRIVATE_DIR / "favorites.json")
