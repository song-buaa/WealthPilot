"""Private portfolio-bound report workflow configuration shared by Backend and MCP."""
from contextlib import closing
from datetime import date
import json
import os
import re
from pathlib import Path

from .archive import ReportFiles
from pocs.chatgpt_skills.position_store import StoreError

CONFIG_NAME = "report-workflow.json"


class ConfigFile(ReportFiles):
    NAME_PATTERN = r"report-workflow\.json"


def read_config(folder, portfolio_id):
    """Validate the existing private configuration, including the optional cutover date."""
    folder = Path(folder)
    config = folder / CONFIG_NAME
    if not config.is_absolute() or not os.path.lexists(config):
        return None
    try:
        with closing(ConfigFile(folder, 8192)) as files:
            data = json.loads(files.bounded_read(CONFIG_NAME, 8192))
        expected_root = folder.parent / "data/report-workflow"
        required = {"root", "portfolio_id", "enable_writes"}
        if (not isinstance(data, dict) or not required <= set(data) <= required | {"activation_cutoff", "auto_daily_html_first_cutoff", "private_html_download"}
                or type(data["portfolio_id"]) is not int or data["portfolio_id"] != portfolio_id
                or type(data["enable_writes"]) is not bool or data["root"] != str(expected_root)
                or expected_root.resolve(strict=True) != expected_root):
            raise ValueError
        cutoff = data.get("activation_cutoff")
        if cutoff is not None:
            if not isinstance(cutoff, str) or date.fromisoformat(cutoff).isoformat() != cutoff:
                raise ValueError
        auto_cutoff = data.get("auto_daily_html_first_cutoff")
        if auto_cutoff is not None and (not isinstance(auto_cutoff, str)
                or date.fromisoformat(auto_cutoff).isoformat() != auto_cutoff
                or cutoff is None or auto_cutoff < cutoff):
            raise ValueError
        download = data.get("private_html_download")
        if download is not None and (not isinstance(download, dict)
                or set(download) != {"base_url", "owner_login"}
                or not isinstance(download["base_url"], str)
                or not re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net", download["base_url"])
                or not isinstance(download["owner_login"], str)
                or not download["owner_login"] or len(download["owner_login"]) > 256
                or any(ord(ch) < 33 or ord(ch) > 126 for ch in download["owner_login"])):
            raise ValueError
        return {**data, "activation_cutoff": cutoff}
    except (StoreError, OSError, ValueError, RuntimeError):
        raise ValueError("REPORT_WORKFLOW_CONFIG_INVALID") from None

