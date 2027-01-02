"""Keeps an evaluation away from the person's own library.

An evaluation lives in one folder: its settings, its hub, its database and its
pictures. ``library.py`` makes that folder and leaves :data:`MARKER` in it. The
other tools open no other folder.
"""

import json
import os
from pathlib import Path

MARKER = "SEARCH_EVAL_LIBRARY"


def enter(home: Path) -> Path:
    """Point PixlStash at an evaluation folder and return its settings file.

    Call this before anything imports ``pixlstash``.

    Raises:
        SystemExit: The folder is not one of ours, or PixlStash would still
            read or write outside it.
    """
    home = home.resolve()
    if not (home / MARKER).is_file():
        raise SystemExit(f"{home} was not made by library.py, so it is left alone.")
    os.environ["XDG_CONFIG_HOME"] = str(home / "config")
    os.environ["XDG_DATA_HOME"] = str(home / "data")
    from platformdirs import user_config_dir, user_data_dir

    settings = Path(user_config_dir("pixlstash")) / "server-config.json"
    folders = [settings.parent, Path(user_data_dir("pixlstash"))]
    if settings.is_file():
        image_root = json.loads(settings.read_text()).get("image_root")
        folders += [Path(image_root)] if image_root else []
    for folder in folders:
        if not folder.resolve().is_relative_to(home):
            raise SystemExit(f"PixlStash would use {folder}, outside {home}.")
    return settings


def outside_git(path: Path) -> Path:
    """Return ``path``, or stop if a commit could pick it up.

    Queries, results and judgements say what is in a library.
    """
    path = path.resolve()
    for folder in (path, *path.parents):
        if (folder / ".git").exists():
            raise SystemExit(f"{path} is inside the Git checkout {folder}.")
    return path
