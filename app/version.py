"""Helper de versión de Palworld Server Manager (fuente única: CHANGELOG.md)."""

import re
from pathlib import Path
from typing import Optional

from app.config import BASE_DIR, get_app_version as _config_get_app_version

DEFAULT_VERSION = "2.0.0"


def find_changelog_path() -> Optional[Path]:
    for candidate in (BASE_DIR / "CHANGELOG.md", Path("/app/CHANGELOG.md"), Path("./CHANGELOG.md")):
        if candidate.is_file():
            return candidate
    return None


def get_app_version(fresh: bool = False) -> str:
    return _config_get_app_version(changelog_path=find_changelog_path() if fresh else None)


def get_latest_release_notes() -> str:
    changelog_file = find_changelog_path()
    if not changelog_file or not changelog_file.is_file():
        return "Initial release of Palworld Server Manager."
    try:
        content = changelog_file.read_text(encoding="utf-8")
        current_ver = get_app_version()
        pattern = rf"^##\s*\[v?{re.escape(current_ver)}\][^\n]*\n(.*?)(?=\n##\s*\[|\Z)"
        match = re.search(pattern, content, re.MULTILINE | re.DOTALL)
        if match:
            return match.group(1).strip()
    except Exception:
        pass
    return f"Release notes for Palworld Server Manager v{get_app_version()}."


__version__ = get_app_version()
