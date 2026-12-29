"""Have a person judge the answers to their own searches, without telling them
which search gave which answer.

    pilot.py plan QUERIES.csv FOLDER [--tuning 0.5]   (sends nothing)
    collect.py HOME FOLDER/held-out.jsonl ANSWERS --keep 1000 [...]
    pilot.py pool HOME FOLDER/held-out.jsonl ANSWERS POOL
    pilot.py judge HOME POOL GRADES

``plan`` checks the filled-in sampling plan and says what is missing.
``pool`` puts together the pictures to judge: the first ones of every search,
those that one search finds and another drops, those known to be right, and
some that nobody found. ``judge`` opens a page on this computer that shows them
in random order. It appends each grade to a file, so it can stop at any time.
"""

import argparse
import csv
import json
import random
import secrets
import time
from collections import Counter, defaultdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests
import safety

PAGE = Path(__file__).with_name("judge.html")
COLUMNS = (
    "case_id category scope_type selection_guide query family_id scope_alias"
    " expected_answerable"
).split()
# How many searches of each kind the plan asks for.
CATEGORIES = {
    "absent": 10,
    "binding": 10,
    "deleted": 4,
    "long_scene": 12,
    "multiword_tag": 12,
    "number_or_name": 8,
    "ocr": 6,
    "operators": 6,
    "share": 6,
    "single_tag": 10,
    "spelling": 8,
    "visual_only": 8,
}
ANSWERABLE = {"yes": True, "no": False}


def read_plan(file: Path) -> tuple[list[dict], list[str]]:
    """Return the searches of a sampling plan and what is wrong with it.

    A line without a query is a free place, not a mistake.
    """
    with file.open(newline="", encoding="utf-8-sig") as lines:
        reader = csv.DictReader(lines)
        if reader.fieldnames != COLUMNS:
            return [], [f"The columns have to be {','.join(COLUMNS)}."]
        rows = [{name: (row[name] or "").strip() for name in COLUMNS} for row in reader]
    queries, wrong = [], []
    twice = [name for name, n in Counter(r["case_id"] for r in rows).items() if n > 1]
    wrong += [f"{name}: this case_id is used more than once." for name in twice]
    for row in rows:
        if not row["query"]:
            continue
        name, category = row["case_id"], row["category"]
        scope, actor = row["scope_type"], row["scope_alias"] or "owner"
        answerable = ANSWERABLE.get(row["expected_answerable"].lower())
        if category not in CATEGORIES:
            wrong.append(f"{name}: there is no category {category!r}.")
        if scope not in ("active", "only_deleted", "restricted"):
            wrong.append(f"{name}: there is no scope_type {scope!r}.")
        if (scope == "restricted") == (actor == "owner"):
            wrong.append(f"{name}: scope_alias names the link of a restricted search.")
        if not row["family_id"]:
            wrong.append(f"{name}: family_id is empty.")
        if answerable is None or (category == "absent" and answerable):
            wrong.append(f"{name}: expected_answerable has to be yes or no.")
        params = {"only_deleted": "true"} if scope == "only_deleted" else {}
        queries.append(
            {"id": name, "category": category, "family": row["family_id"]}
            | {"query": row["query"], "actor": actor, "params": params}
            | {"answerable": answerable, "complete": False}
        )
    return queries, wrong


def split(queries: list[dict], tuning: float, seed: int) -> dict[str, list[dict]]:
    """Divide the searches; those of one family stay together."""
    families = sorted({query["family"] for query in queries})
    random.Random(seed).shuffle(families)
    for_tuning = set(families[: round(len(families) * tuning)])
    parts = {"tuning": [], "held-out": []}
    for query in queries:
        part = "tuning" if query["family"] in for_tuning else "held-out"
        parts[part].append(query)
    return parts


def plan(file: Path, folder: Path, tuning: float, seed: int) -> None:
    """Say how full the plan is, and write its searches if nothing is wrong."""
    queries, wrong = read_plan(file)
    filled = Counter(query["category"] for query in queries)
    for category, wanted in CATEGORIES.items():
        print(f"{category:15} {filled[category]:3} of {wanted}")
    print(f"{'together':15} {len(queries):3} of {sum(CATEGORIES.values())}")
    if wrong:
        raise SystemExit("\n".join(wrong))
    if not queries:
        raise SystemExit("No query is filled in, so nothing is written.")
    folder = safety.outside_git(folder)
    folder.mkdir(exist_ok=True, mode=0o700)
    for name, part in split(queries, tuning, seed).items():
        lines = "".join(json.dumps(query) + "\n" for query in part)
        (folder / f"{name}.jsonl").write_text(lines)
        print(f"{folder / name}.jsonl: {len(part)} searches")


def pool(
    query: dict,
    answers: list[dict],
    visible: dict[int, str],
    known: list[int],
    *,
    depth: int,
    dropped: int,
    outside: int,
    seed: int,
) -> list[dict]:
    """Return the pictures to judge for one search, in the order to show them.

    Args:
        query: The search.
        answers: What each arm gave: ``ids`` and ``size``.
        visible: The pictures its actor may see, with their file formats.
        known: Pictures known to be right.
        depth: How many of the first pictures of each answer to take.
        dropped: How many to take that one arm finds and another does not.
        outside: How many to take that no arm found.
        seed: Decides the draws and the order.

    Raises:
        SystemExit: An arm gave a picture that the actor may not see.
    """
    draw = random.Random(f"{seed} {query['actor']} {query['query']}")
    why = defaultdict(list)
    for answer in answers:
        for picture in answer["ids"][:depth]:
            why[picture] = ["first"]
    for picture in known:
        why[picture].append("known")
    found = {picture for answer in answers for picture in answer["ids"]}
    if hidden := found.union(known) - visible.keys():
        raise SystemExit(f"{query['id']}: {query['actor']} may not see {hidden}.")
    whole = [set(a["ids"]) for a in answers if len(a["ids"]) == a["size"]]
    lost = {p for p in found if any(p not in answer for answer in whole)}
    for name, some, most in (
        ("dropped", lost, dropped),
        ("outside", visible.keys() - found, outside),
    ):
        left = sorted(some - why.keys())
        for picture in draw.sample(left, min(most, len(left))):
            why[picture].append(name)
    pictures = draw.sample(sorted(why), len(why))
    return [
        {name: query[name] for name in ("query", "actor", "params")}
        | {"picture": picture, "format": visible[picture], "why": why[picture]}
        for picture in pictures
    ]


def make_pool(options: argparse.Namespace) -> None:
    """Write the pictures to judge for every search that was collected."""
    actors = json.loads((options.home / "actors.json").read_text())
    answers = defaultdict(dict)
    for line in map(json.loads, options.answers.open()):
        if line.get("status") == 200:
            if len(line["ids"]) < min(options.depth, line["size"]):
                raise SystemExit(f"Collect again with --keep {options.depth} or more.")
            answers[line["query"], line["actor"]][line["arm"]] = line
    known = defaultdict(list)
    if options.known:
        for line in map(json.loads, options.known.open()):
            known[line["query"]] += line["pictures"]
    visible, asked, lines = {}, set(), []
    for query in map(json.loads, options.queries.open()):
        query = {"actor": "owner", "params": {}, **query}
        text = search_of(query)
        given = answers.get((query["id"], query["actor"]))
        if not given or text in asked:
            continue  # Two cases with the same search get the same grades.
        asked.add(text)
        if text[1:] not in visible:
            token = actors["actors"][query["actor"]]["token"]
            rows = requests.get(
                f"{actors['url']}/pictures",
                params={"fields": "id,format", **query["params"]},
                headers={"Authorization": f"Bearer {token}"},
                timeout=600,
            )
            rows.raise_for_status()
            visible[text[1:]] = {row["id"]: row["format"] for row in rows.json()}
        amounts = {n: getattr(options, n) for n in ("depth", "dropped", "outside")}
        lines += pool(
            query,
            list(given.values()),
            visible[text[1:]],
            known[query["id"]],
            **amounts,
            seed=options.seed,
        )
    out = safety.outside_git(options.out)
    out.touch(mode=0o600)
    out.write_text("".join(json.dumps(line) + "\n" for line in lines))
    print(f"{out}: {len(lines)} pictures for {len(asked)} searches")


class Judging:
    """The pictures to judge and the grades so far.

    Args:
        lines: What :func:`pool` returned.
        grades: The file that gets a line for every grade.
    """

    def __init__(self, lines: list[dict], grades: Path):
        self.lines = lines
        self._file = grades
        grades.touch(mode=0o600)
        self.grades = read_grades(grades)

    def next(self) -> dict | None:
        """Return the first search with pictures to judge, or None.

        It tells the pictures' places in the pool and nothing about how they
        got there.
        """
        left = [
            n
            for n, line in enumerate(self.lines)
            if line["picture"] not in self.grades[search_of(line)]
        ]
        if not left:
            return None
        search = search_of(self.lines[left[0]])
        return {
            "query": search[0],
            "pictures": [n for n in left if search_of(self.lines[n]) == search],
            "left": len(left),
            "all": len(self.lines),
        }

    def grade(self, number: int, grade: int, contradicts: bool) -> None:
        """Keep one grade. A later grade for the same picture replaces it."""
        if grade not in range(4) or (contradicts and grade):
            raise ValueError(f"No such grade: {grade}, {contradicts}")
        judged = ("query", "actor", "params", "picture")
        line = {name: self.lines[number][name] for name in judged}
        line |= {"grade": grade, "contradicts": contradicts, "at": time.time()}
        with self._file.open("a") as file:
            file.write(json.dumps(line) + "\n")
        self.grades[search_of(line)][line["picture"]] = line


def search_of(line: dict) -> tuple[str, str, str]:
    """Return what makes two searches the same: the text, who asks, and where."""
    params = json.dumps(line.get("params", {}), sort_keys=True)
    return line["query"], line.get("actor", "owner"), params


def read_grades(file: Path) -> dict[tuple[str, str, str], dict[int, dict]]:
    """Return the last grade of each picture for each search."""
    grades = defaultdict(dict)
    for line in map(json.loads, file.open()):
        grades[search_of(line)][line["picture"]] = line
    return grades


def page(judging: Judging, actors: dict, port: int) -> tuple[ThreadingHTTPServer, str]:
    """Return a server for the judging page, and its address.

    Only this computer reaches it, and only with the word in the address.
    """
    word = secrets.token_urlsafe(16)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            _, given, what, *rest = [*self.path.split("/"), ""]
            if given != word:
                self._send(HTTPStatus.NOT_FOUND)
            elif what == "":
                self._send(HTTPStatus.OK, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif what == "next":
                self._send(HTTPStatus.OK, json.dumps(judging.next()).encode())
            elif what in ("small", "large") and rest[0].isdecimal():
                self._picture(int(rest[0]), what)
            else:
                self._send(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.path != f"/{word}/grade":
                self._send(HTTPStatus.NOT_FOUND)
                return
            judging.grade(**json.loads(body))
            self._send(HTTPStatus.NO_CONTENT)

        def _picture(self, number: int, size: str) -> None:
            line = judging.lines[number]
            name = f"{line['picture']}.{line['format'].lower()}"
            if size == "small":
                name = f"thumbnails/{line['picture']}.webp"
            token = actors["actors"][line["actor"]]["token"]
            answer = requests.get(
                f"{actors['url']}/pictures/{name}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=60,
            )
            kind = answer.headers["content-type"]
            self._send(HTTPStatus(answer.status_code), answer.content, kind)

        def _send(self, status, body=b"", kind="application/json") -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_) -> None:
            """Say nothing: the address holds the word."""

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    return server, f"http://127.0.0.1:{server.server_port}/{word}/"


def judge(options: argparse.Namespace) -> None:
    """Show the page until Ctrl+C."""
    lines = [json.loads(line) for line in options.pool.open()]
    judging = Judging(lines, safety.outside_git(options.grades))
    actors = json.loads((options.home / "actors.json").read_text())
    server, address = page(judging, actors, options.port)
    print(f"Open {address} and press Ctrl+C when you are done.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        grades = sum(map(len, judging.grades.values()))
        print(f"{grades} grades are in {options.grades}.")


def main() -> None:
    """Run the command that is asked for."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--seed", type=int, default=1)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("plan")
    command.add_argument("file", type=Path)
    command.add_argument("folder", type=Path)
    command.add_argument("--tuning", type=float, default=0, help="part to tune on")
    command = commands.add_parser("pool")
    for name in ("home", "queries", "answers", "out"):
        command.add_argument(name, type=Path)
    command.add_argument("--known", type=Path, help='lines {"query": id, "pictures"}')
    command.add_argument("--depth", type=int, default=10, help="of each answer")
    command.add_argument("--dropped", type=int, default=5, help="found by some only")
    command.add_argument("--outside", type=int, default=5, help="found by none")
    command = commands.add_parser("judge")
    for name in ("home", "pool", "grades"):
        command.add_argument(name, type=Path)
    command.add_argument("--port", type=int, default=0)
    options = parser.parse_args()
    if options.command == "plan":
        plan(options.file, options.folder, options.tuning, options.seed)
        return
    safety.enter(options.home)
    make_pool(options) if options.command == "pool" else judge(options)


if __name__ == "__main__":
    main()
