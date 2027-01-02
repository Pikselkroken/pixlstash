"""Make a library to measure on, apart from the person's own.

    library.py new HOME [--port N] [--from SNAPSHOT]
    library.py add HOME PHOTOS                       (with the server running)
    library.py grow HOME --to 36000 [--labels CSV]   (with the server stopped)
    library.py share HOME                            (with the server running)

``new`` starts empty or from a snapshot that PixlStash made. ``add`` uploads a
folder of pictures and keeps in photos.json which became which. ``grow`` adds
altered copies of the pictures, to measure speed at a size; never judge quality
on them. ``share`` makes sets of 0 to 100 % of the pictures and a link to each.
"""

import argparse
import csv
import json
import ntpath
import os
import random
import secrets
import socket
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1])]

import safety  # noqa: E402 - it lies beside this file

SHARES = (0, 1, 10, 50, 90, 99, 100)
PEOPLE = ("Anna Berg", "Tom Stone", "Red Baron", "Maria Lopez")


def new(home: Path, port: int, device: str, snapshot: Path | None) -> None:
    """Make the folder ``home``, with the pictures of ``snapshot`` if given."""
    home = safety.outside_git(home)
    if home.exists() and any(home.iterdir()):
        raise SystemExit(f"{home} is not empty.")
    if snapshot:
        _check_snapshot(snapshot)
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700)
    images = home / "config" / "pixlstash" / "images"
    images.mkdir(parents=True)
    (home / "data").mkdir()
    (home / safety.MARKER).write_text("Made by scripts/search_eval/library.py\n")
    settings = {
        "host": "127.0.0.1",
        "port": port,
        "image_root": str(images),
        "default_device": device,
        "daily_snapshots": False,
        "disable_rate_limit": True,
    }
    (images.parent / "server-config.json").write_text(json.dumps(settings, indent=2))
    if snapshot:
        safety.enter(home)
        from pixlstash.utils.snapshot_compression import materialize_snapshot

        materialize_snapshot(str(snapshot), str(images / "vault.db"))
        _move_paths(images / "vault.db", home / "folders")
    login = home / "login.json"
    login.touch(mode=0o600)
    login.write_text(
        json.dumps({"username": "evaluation", "password": secrets.token_urlsafe(16)})
    )


def _check_snapshot(path: Path) -> None:
    """Stop unless ``path`` is one whole file that nothing writes to."""
    beside = [path.with_name(path.name + end) for end in ("-wal", "-shm", "-journal")]
    if path.name == "vault.db" or any(other.exists() for other in beside):
        raise SystemExit(
            f"{path} looks like a library in use. A copy of it can miss the latest"
            " changes. Take a snapshot in PixlStash and give that file."
        )


def _move_paths(database: Path, folders: Path) -> None:
    """Point every folder and file outside the library at ``folders``.

    The copy still names the watched and referenced folders of the original.
    PixlStash imports from the first and may write or delete in the second.
    """

    def moved(path):
        if not isinstance(path, str) or not (os.path.isabs(path) or ntpath.isabs(path)):
            return path
        return str(folders / path.replace("\\", "/").replace(":", "").lstrip("/"))

    db = sqlite3.connect(database)
    try:
        db.create_function("moved", 1, moved)
        tables = "SELECT name FROM sqlite_master WHERE type = 'table' AND sql NOT LIKE"
        for (table,) in db.execute(f"{tables} 'CREATE VIRTUAL%'").fetchall():
            for _, column, kind, *_ in db.execute(f'PRAGMA table_info("{table}")'):
                named = any(word in column for word in ("path", "folder", "file"))
                if named and "CHAR" in kind.upper():
                    db.execute(
                        f'UPDATE "{table}" SET "{column}" = moved("{column}")'
                        f' WHERE "{column}" IS NOT moved("{column}")'
                    )
        db.commit()
    finally:
        db.close()


def grow(home: Path, size: int, labels: Path | None, seed: int) -> None:
    """Add altered copies until the library holds ``size`` pictures."""
    path = safety.enter(home)
    settings = json.loads(path.read_text())
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", settings["port"])) == 0:
            raise SystemExit("Stop the server first.")
    from pixlstash.database import VaultDatabase

    database = VaultDatabase(str(Path(settings["image_root"]) / "vault.db"))
    try:
        database.run_task(_grow, size, _frequencies(labels), seed)
    finally:
        database.close()


def _frequencies(labels: Path | None) -> tuple[list[str], list[int]]:
    """Return general labels and their use from lines "name,category,count,…"."""
    if labels is None:
        return [], []
    with labels.open(newline="") as file:
        rows = [row for row in csv.reader(file) if row[1] == "0"]
    return [row[0].replace("_", " ") for row in rows], [int(row[2]) for row in rows]


def _grow(session, size: int, labels: tuple[list[str], list[int]], seed: int) -> None:
    from sqlalchemy import func, insert, select

    from pixlstash.db_models import Character, Face, Picture, Tag

    rng, noise = random.Random(seed), np.random.default_rng(seed)
    table = Picture.__table__
    alone = {"stack_id", "stack_position", "source_picture_id"}
    sources = [
        dict(row)
        for row in session.execute(select(table).order_by(table.c.id)).mappings()
    ]
    if not sources:
        raise SystemExit("There are no pictures to copy. Import some first.")
    tags: dict[int, list[str]] = {}
    for picture, tag in session.execute(select(Tag.picture_id, Tag.tag)):
        tags.setdefault(picture, []).append(tag)
    people = [Character(name=name) for name in PEOPLE]
    session.add_all(people)
    session.flush()
    first = session.execute(select(func.max(table.c.id))).scalar_one() + 1
    wanted = range(first, first + size - len(sources))
    for start in range(0, len(wanted), 1000):
        pictures, words, faces = [], [], []
        for number in wanted[start : start + 1000]:
            source = rng.choice(sources)
            copy = {**source, **dict.fromkeys(alone), "id": number}
            for column in ("text_embedding", "image_embedding"):
                copy[column] = _nudged(copy[column], noise)
            kept = {t for t in tags.get(source["id"], ()) if rng.random() < 0.85}
            if labels[0]:
                kept.update(rng.choices(*labels, k=rng.choice((0, 2, 8, 20))))
            if copy["description"]:
                spoken = copy["description"].split(" ")
                copy["description"] = " ".join(w for w in spoken if rng.random() < 0.9)
            if rng.random() < 0.3:
                copy["comfyui_positive_prompt"] = ", ".join(sorted(kept))
            if rng.random() < 0.01:
                copy["ocr_text"] = f"(c) {rng.randint(1950, 2019)}"
            if rng.random() < 0.1:
                face = {"picture_id": number, "face_index": 0, "bbox": [0, 0, 5, 5]}
                faces.append({**face, "character_id": rng.choice(people).id})
            pictures.append(copy)
            words += ({"picture_id": number, "tag": tag} for tag in sorted(kept))
        for model, rows in ((table, pictures), (Tag, words), (Face, faces)):
            if rows:
                session.execute(insert(model), rows)
    session.commit()


def _nudged(blob: bytes | None, noise: np.random.Generator) -> bytes | None:
    """Return a vector near the one in ``blob``: cosine 0.9, length 1."""
    if not blob:
        return blob
    vector = np.frombuffer(blob, np.float32)
    step = noise.standard_normal(len(vector)).astype(np.float32)
    vector = vector / np.linalg.norm(vector) + 0.48 * step / np.linalg.norm(step)
    return (vector / np.linalg.norm(vector)).tobytes()


def _signed_in(home: Path):
    """Return the server's address and a function that sends it requests."""
    import requests

    settings = json.loads(safety.enter(home).read_text())
    url = f"http://127.0.0.1:{settings['port']}/api/v1"
    http = requests.Session()

    def ask(method: str, path: str, **options):
        answer = http.request(method, url + path, timeout=600, **options)
        answer.raise_for_status()
        return answer.json()

    ask("POST", "/login", json=json.loads((home / "login.json").read_text()))
    return url, ask


def add(home: Path, photos: Path) -> None:
    """Upload every file in ``photos`` that is not in the library yet."""
    _, ask = _signed_in(home)
    kept = home / "photos.json"
    ids = json.loads(kept.read_text()) if kept.exists() else {}
    files = [p for p in sorted(photos.iterdir()) if p.is_file() and p.name not in ids]
    for start in range(0, len(files), 100):
        batch = files[start : start + 100]
        sent = [("file", (file.name, file.read_bytes())) for file in batch]
        task = {"task_id": ask("POST", "/pictures/import", files=sent)["task_id"]}
        while True:
            state = ask("GET", "/pictures/import/status", params=task)
            if state["status"] == "completed":
                break
            if state["status"] == "failed":
                raise SystemExit(f"The server did not import {photos}: {state}")
            time.sleep(0.5)
        for file, result in zip(batch, state["results"], strict=True):
            ids[file.name] = result.get("picture_id")
        kept.write_text(json.dumps(ids))


def share(home: Path, seed: int) -> None:
    """Make the sets and the links, and write who may see what to actors.json."""
    url, ask = _signed_in(home)

    def token(name: str, scope: str, **of) -> dict:
        body = {"description": f"search_eval {name}", "scope": scope, **of}
        return {"token": ask("POST", "/users/me/token", json=body)["token"]}

    ids = sorted(row["id"] for row in ask("GET", "/pictures", params={"fields": "id"}))
    actors = {"owner": token("owner", "ALL")}
    random.Random(seed).shuffle(ids)
    for percent in SHARES:
        name = f"{percent} %"
        chosen = ids[: round(len(ids) * percent / 100)]
        made = ask("POST", "/picture_sets", json={"name": f"search_eval {name}"})
        number = made["picture_set"]["id"]
        ask("POST", f"/picture_sets/{number}/members", json={"picture_ids": chosen})
        of = {"resource_type": "picture_set", "resource_id": number}
        actors[name] = token(name, "READ", strip_metadata=False, **of)
        actors[name]["pictures"] = len(chosen)
        if percent == 50:
            actors["50 % without prompts"] = token(name, "READ", **of)
    file = home / "actors.json"
    file.touch(mode=0o600)
    file.write_text(json.dumps({"url": url, "actors": actors}, indent=2))


def main() -> None:
    """Run the command that is asked for."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--seed", type=int, default=1)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("new", "add", "grow", "share"):
        commands.add_parser(name).add_argument("home", type=Path)
    commands.choices["new"].add_argument("--port", type=int, default=18930)
    commands.choices["new"].add_argument("--from", type=Path, dest="snapshot")
    # The two round differently, so their scores differ in the third decimal.
    commands.choices["new"].add_argument("--device", default="cpu", help="or auto")
    commands.choices["add"].add_argument("photos", type=Path)
    commands.choices["grow"].add_argument("--to", type=int, required=True)
    commands.choices["grow"].add_argument("--labels", type=Path)
    options = parser.parse_args()
    if options.command == "new":
        new(options.home, options.port, options.device, options.snapshot)
    elif options.command == "add":
        add(options.home, options.photos)
    elif options.command == "grow":
        grow(options.home, options.to, options.labels, options.seed)
    else:
        share(options.home, options.seed)


if __name__ == "__main__":
    main()
