"""Send the same searches to every arm and keep what comes back.

    python scripts/search_eval/collect.py HOME QUERIES OUT [--arms a,b] [...]

QUERIES has one JSON object per line: ``id`` and ``query``, and if wanted
``params``, the filters the app's own page would send, and ``actor``, who asks
it instead of the ``--actors``. OUT gets one line per answer. A run that was
stopped goes on where it was: start it again.

One client gets the arms of a query right after each other, in random order,
so that a busy moment hits them alike. With more clients, or with writes going
on, one arm runs at a time, since arms would slow each other down.
"""

import argparse
import hashlib
import json
import multiprocessing
import random
import time
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import requests
import safety

# What tells two lines of a file apart.
KEY = "arm query actor phase clients writes limit trial".split()
PHASES = {
    "unseen": "the text is encoded in every request",
    "repeat": "the text was searched a moment ago",
    "cold": "nothing is sent before; restart the server first",
}
# What the background writes add to a picture and take away again.
TAG = "search_eval write"
_http = requests.Session()


def key(line: dict) -> tuple:
    """Return what is measured by a line, without the outcome."""
    return tuple(line[name] for name in KEY)


def ask(url: str, token: str, task: dict, text: str, params: dict, keep: int) -> dict:
    """Send one search and return its line. The clock stops at the last byte."""
    headers = {"Authorization": f"Bearer {token}", "X-Search-Arm": task["arm"]}
    if task["phase"] != "repeat":
        headers["X-Search-Unseen"] = "1"
    if task["limit"]:
        params = {**params, "limit": task["limit"]}
    params = {"query": text, **params}
    at, started = time.time(), time.perf_counter()
    answer = _http.get(
        f"{url}/pictures/search", params=params, headers=headers, timeout=600
    )
    body = answer.content
    ms = 1000 * (time.perf_counter() - started)
    line = {**task, "at": at, "ms": ms, "status": answer.status_code}
    if not answer.ok:
        return {**line, "error": body[:300].decode(errors="replace")}
    rows = json.loads(body)
    ids = [row["id"] for row in rows]
    scores = [row["likeness_score"] for row in rows]
    return {
        **line,
        "server": json.loads(answer.headers.get("X-Search-Timing", "null")),
        "bytes": len(body),
        "size": len(ids),
        # Two answers with the same digest hold the same pictures, order and scores.
        "digest": hashlib.sha1(json.dumps([ids, scores]).encode()).hexdigest(),
        "ids": ids[:keep],
        "scores": scores[:keep],
    }


def visible(url: str, token: str) -> list[int]:
    """Return the ids of all pictures a link shows, as the app lists them."""
    headers = {"Authorization": f"Bearer {token}"}
    answer = _http.get(f"{url}/pictures", params={"fields": "id"}, headers=headers)
    answer.raise_for_status()
    return [row["id"] for row in answer.json()]


def write(url: str, token: str, a_second: float, seed: str, stop) -> list[float]:
    """Tag and untag random pictures until told to stop; return the times."""
    draw, headers = random.Random(seed), {"Authorization": f"Bearer {token}"}
    ids = visible(url, token)
    times, due = [], time.perf_counter()
    while not stop.is_set():
        tags = f"{url}/pictures/{draw.choice(ids)}/tags"
        for method in ("POST", "DELETE"):
            due += 1 / a_second
            time.sleep(max(0.0, due - time.perf_counter()))
            started = time.perf_counter()
            if method == "POST":
                answer = _http.post(tags, json={"tag": TAG}, headers=headers)
            else:
                number = next(t["id"] for t in answer.json()["tags"] if t["tag"] == TAG)
                answer = _http.delete(f"{tags}/{number}", headers=headers)
            answer.raise_for_status()
            times.append(1000 * (time.perf_counter() - started))
    return times


def plan(options: argparse.Namespace, queries: list[dict]) -> Iterator[list[dict]]:
    """Give the requests in groups; the requests of a group may overlap."""
    draw = random.Random(options.seed)
    shared = {
        name: getattr(options, name) for name in ("phase", "clients", "writes", "limit")
    }
    alone = options.clients == 1 and not options.writes
    for trial in range(options.first_trial, options.first_trial + options.trials):
        pairs = [
            (query["id"], actor)
            for query in queries
            for actor in ([query["actor"]] if "actor" in query else options.actors)
        ]
        blocks = [
            [
                {"arm": arm, "query": query, "actor": actor, "trial": trial, **shared}
                for arm in draw.sample(options.arms, len(options.arms))
            ]
            for query, actor in draw.sample(pairs, len(pairs))
        ]
        if alone:
            yield from blocks
        else:
            for arm in draw.sample(options.arms, len(options.arms)):
                yield [t for block in blocks for t in block if t["arm"] == arm]


def wait_until_ready(url: str) -> dict | None:
    """Wait for the models and return what the server says it is."""
    for _ in range(600):
        answer = requests.get(url.removesuffix("/api/v1") + "/search-eval", timeout=60)
        if not answer.ok or "json" not in answer.headers["content-type"]:
            return None  # Not started by serve.py: no arms and no stages.
        if (info := answer.json())["models"]:
            return info
        time.sleep(0.5)
    raise SystemExit("The server has not loaded its models after five minutes.")


def main() -> None:
    """Collect the answers that are not in the file yet."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("home", type=Path)
    parser.add_argument("queries", type=Path)
    parser.add_argument("out", type=Path)
    split = {"type": lambda text: text.split(",")}
    parser.add_argument("--arms", **split, default=["head", "neither", "both"])
    parser.add_argument("--actors", **split, default=["owner"], help="see actors.json")
    parser.add_argument("--phase", choices=PHASES, default="unseen", help=str(PHASES))
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--first-trial", type=int, default=0)
    parser.add_argument("--clients", type=int, default=1)
    parser.add_argument("--writes", type=float, default=0, help="per second")
    parser.add_argument("--limit", type=int, default=0, help="0: all, as the grid asks")
    parser.add_argument("--keep", type=int, default=50, help="ids kept per answer")
    parser.add_argument("--seed", type=int, default=1)
    options = parser.parse_args()
    if options.phase == "repeat" and (options.clients > 1 or options.writes):
        # One arm sends every text before the first counts again. The server
        # keeps only the latest texts, so a long list would be encoded anew.
        parser.error("--phase repeat needs one client and no writes")
    safety.enter(options.home)
    actors = json.loads((options.home / "actors.json").read_text())
    url, actors = actors["url"], actors["actors"]
    queries = [json.loads(li) for li in options.queries.read_text().splitlines() if li]
    asked = {query["id"]: query for query in queries}

    out = safety.outside_git(options.out)
    out.touch(mode=0o600)
    done = {key(li) for li in map(json.loads, out.open()) if "arm" in li}
    server = wait_until_ready(url)
    owner, spawn = actors["owner"]["token"], multiprocessing.get_context("spawn")
    counts = Counter()
    with (
        out.open("a") as file,
        ProcessPoolExecutor(options.clients + 1, mp_context=spawn) as clients,
        spawn.Manager() as manager,
    ):

        def send(task: dict):
            query = asked[task["query"]]
            token, params = actors[task["actor"]]["token"], query.get("params", {})
            text = query["query"]
            return clients.submit(ask, url, token, task, text, params, options.keep)

        def record(line: dict) -> None:
            file.write(json.dumps(line, default=str) + "\n")
            file.flush()

        record({"run": vars(options), "server": server, "at": time.time()})
        for actor in {q.get("actor") for q in queries}.union(options.actors):
            if actor and actor != "owner":
                shown = visible(url, actors[actor]["token"])
                record({"actor": actor, "visible": shown})
        for group in plan(options, queries):
            group = [task for task in group if key(task) not in done]
            if not group:
                continue
            if options.phase == "repeat":
                for task in group:  # Not every arm keeps the vectors of a text.
                    send(task).result()
            if options.writes:
                stop, seed = manager.Event(), f"{options.seed} {group[0]['trial']}"
                writing = url, owner, options.writes, seed, stop
                writer = clients.submit(write, *writing)
            if options.clients == 1:
                lines = (send(task).result() for task in group)
            else:
                lines = (sent.result() for sent in [send(task) for task in group])
            for line in lines:
                counts[line["arm"], line["status"]] += 1
                record(line)
            if options.writes:
                stop.set()
                beside = {name: group[0][name] for name in KEY if name != "arm"}
                record({**beside, "beside": group[0]["arm"], "ms": writer.result()})
    print(f"{out}: " + ", ".join(f"{n} × {arm} {s}" for (arm, s), n in counts.items()))


if __name__ == "__main__":
    main()
