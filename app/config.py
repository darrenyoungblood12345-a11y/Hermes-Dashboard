"""Central settings and Hermes path/config access.

All paths point into the live Hermes home ($HERMES_HOME, else ~/.hermes; see
app.settings). Everything under it is READ-ONLY for this dashboard except
DASHBOARD_DATA_DIR and PROJECTS_DIR, which this project owns. REPO_SCANS_DIR is
Hermes's: its repo-bug-scan cron job writes it (deploy/REPO_SCAN.md) and the
Repos tab only reads it.

Importing this module makes nothing on disk: each writer makes the folder it
writes in.
"""
import errno
import os
import stat
from pathlib import Path

import yaml

from app import settings
from app.agent_context import path_for
from app.cache import mtime_cache

# The checkout the app runs from (the folder above app/): its pages and static
# files are found from here, whatever folder the dashboard is started in.
APP_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = APP_ROOT / "templates"
STATIC_DIR = APP_ROOT / "static"

HERMES_HOME = settings.hermes_home()
STATE_DB_PATH = HERMES_HOME / "state.db"
CONFIG_YAML_PATH = HERMES_HOME / "config.yaml"
MEMORIES_DIR = HERMES_HOME / "memories"
SKILLS_DIR = HERMES_HOME / "skills"
CRON_OUTPUT_DIR = HERMES_HOME / "cron" / "output"
PROJECTS_DIR = HERMES_HOME / "projects"
# <owner>/<repo>.json per GitHub repo Hermes has described and bug-scanned.
REPO_SCANS_DIR = HERMES_HOME / "repo-scans"
GITHUB_GRAPHQL_URL = "https://api.github.com/graphql"
# The dashboard's own store. HERMES_OS_DASHBOARD_DATA_DIR points a test copy
# (staging, see dev-harness/deploy_staging.sh) at its own folder, so it never
# writes to the store prod uses.
DASHBOARD_DATA_DIR = settings.data_dir()

# Hermes's own web UI, linked from the Hermes page ("": no link).
HERMES_WEB_UI_URL = settings.current().hermes.web_ui_url

# Hermes's own defaults (DEFAULT_CONFIG memory block, tools/memory_tool.py),
# which it uses when config.yaml doesn't set them.
DEFAULT_MEMORY_CHAR_LIMIT = 2200
DEFAULT_USER_CHAR_LIMIT = 1375


def listable_dir(path: Path) -> bool:
    """Whether `path` is a folder to list, False when there is none. Path.glob
    and rglob find nothing in a folder they can't read or search, so Skills
    and Projects showed an unreadable folder as empty: this raises
    PermissionError for one instead, and the section shows its error card."""
    try:
        mode = os.stat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    if not stat.S_ISDIR(mode):
        return False
    if not os.access(path, os.R_OK | os.X_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
    return True


def config_yaml_path() -> Path:
    """config.yaml of the agent being read (agent_context)."""
    return path_for(CONFIG_YAML_PATH, "config.yaml")


@mtime_cache(config_yaml_path)
def load_config_yaml() -> dict:
    """Parse ~/.hermes/config.yaml. Returns {} on any error (missing, malformed).

    Re-read whenever the file's mtime changes: `hermes config set`, `/model`
    in Discord etc. edit it outside the dashboard.
    """
    try:
        with open(config_yaml_path()) as f:
            data = yaml.safe_load(f)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _positive_int(value, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def get_memory_limits() -> tuple[int, int]:
    """(memory_char_limit, user_char_limit) from the config `memory` block."""
    memory_cfg = load_config_yaml().get("memory")
    if not isinstance(memory_cfg, dict):
        memory_cfg = {}
    return (
        _positive_int(memory_cfg.get("memory_char_limit"), DEFAULT_MEMORY_CHAR_LIMIT),
        _positive_int(memory_cfg.get("user_char_limit"), DEFAULT_USER_CHAR_LIMIT),
    )
