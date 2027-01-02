"""Run PixlStash so that every request can choose its search and is timed.

    python scripts/search_eval/serve.py HOME [--trials DIR] [--models DIR] [--work]

``X-Search-Arm`` names the search (see :mod:`arms`). ``X-Search-Unseen`` makes
it encode its text even when the vectors are kept from an earlier request. The
answer says in ``X-Search-Timing`` how many milliseconds each stage took, and
``GET /search-eval`` says what is running. All else is the app as it is.
"""

import argparse
import functools
import json
import os
import platform
import sqlite3
import subprocess
import sys
import time
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import parse_qs

ARM, UNSEEN = b"x-search-arm", b"x-search-unseen"
TIMING, INFO = b"x-search-timing", "/search-eval"
# The clocks of the calls around the one that runs now.
INSIDE: ContextVar[tuple] = ContextVar("inside", default=())


def staged(stage: str, function):
    """Return ``function``, timed as ``stage`` without the stages it calls."""
    from arms import CALL

    @functools.wraps(function)
    def timed(*args, **kwargs):
        call = CALL.get()
        if call is None:
            return function(*args, **kwargs)
        outer, inner = INSIDE.get(), [0.0]
        token = INSIDE.set((*outer, inner))
        started = time.perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            took = 1000 * (time.perf_counter() - started)
            INSIDE.reset(token)
            call.ms[stage] += took - inner[0]
            if outer:
                outer[-1][0] += took

    return timed


def counted(function):
    """Return ``function``, noting how many vectors of the query it gave."""
    from arms import CALL

    @functools.wraps(function)
    def noted(*args, **kwargs):
        made = function(*args, **kwargs)
        if (call := CALL.get()) is not None:
            made_now = made if isinstance(made, tuple) else (made,)
            call.vectors += sum(vector is not None for vector in made_now)
        return made

    return noted


def forget_when_unseen(query_vectors):
    """Return ``query_vectors``, first dropping what is kept if asked to."""
    from arms import CALL

    @functools.wraps(query_vectors)
    def asked(vault, *args, **kwargs):
        call, engine = CALL.get(), vault._engine
        if call is not None and call.unseen and engine is not None:
            with engine.query_services():
                engine.text_embedding_workflow._query_vectors.clear()
        return query_vectors(vault, *args, **kwargs)

    return asked


def keep_only_the_index() -> None:
    """Start no background work but the one that keeps the text index.

    All other work would rewrite the library while it is measured.
    """
    from pixlstash import vault
    from pixlstash.tasks import TaskType

    class OnlyTheIndex(vault.WorkPlanner):
        def __init__(self, task_runner, task_finders) -> None:
            kept = {TaskType.TEXT_INDEX: task_finders[TaskType.TEXT_INDEX]}
            super().__init__(task_runner=task_runner, task_finders=kept)

    vault.WorkPlanner = OnlyTheIndex


def time_stages() -> None:
    """Time what a search does, from the query text to the rows."""
    from comparators import Copies, Reranker

    from pixlstash.database import VaultDatabase
    from pixlstash.db_models import Picture
    from pixlstash.routes.pictures import _search
    from pixlstash.search import engine, text_index
    from pixlstash.vault import Vault

    read = VaultDatabase.run_immediate_read_task

    def run_immediate_read_task(self, function, *args, **kwargs):
        return read(self, staged("other reads", function), *args, **kwargs)

    VaultDatabase.run_immediate_read_task = staged("wait", run_immediate_read_task)
    for owner, name, stage in (
        (Vault, "query_vectors", "encode"),
        (_search, "text_search_arguments", "encode"),
        (engine, "rank", "rank"),
        (engine.TagScorer, "evidence", "tags"),
        (engine.TagScorer, "counting", "tags"),
        (engine, "_with_texts", "texts"),
        (text_index, "look_up", "texts"),
        (engine, "_scan_embeddings", "vectors"),
        (engine, "_load_pictures", "load"),
        (Reranker, "logits", "model"),
        (Copies, "of", "copy"),
    ):
        setattr(owner, name, staged(stage, getattr(owner, name)))
    for name in (
        "query_vectors",
        "generate_text_embedding",
        "generate_clip_text_embedding",
    ):
        setattr(Vault, name, counted(getattr(Vault, name)))
    Vault.query_vectors = forget_when_unseen(Vault.query_vectors)
    for name, stage in (
        ("semantic_search", "rank"),
        ("serialize_with_likeness", "serialize"),
    ):
        # Both may be static or class methods: wrap what the class hands out.
        setattr(Picture, name, staticmethod(staged(stage, getattr(Picture, name))))


class ChooseSearch:
    """The outermost layer of the app: picks the arm and reports the timing."""

    def __init__(self, app, arms, info, vault) -> None:
        self._app, self._arms, self._info, self._vault = app, arms, info, vault

    async def __call__(self, scope, receive, send) -> None:
        from arms import CALL, Call

        if scope["type"] != "http":
            return await self._app(scope, receive, send)
        if scope["path"] == INFO:
            models = self._vault._engine is not None
            return await self._answer(send, 200, {**self._info, "models": models})
        headers = dict(scope["headers"])
        name = headers.get(ARM, b"").decode()
        if not name:
            return await self._app(scope, receive, send)
        if name not in self._arms:
            return await self._answer(send, 400, {"detail": f"No arm {name!r}"})
        text = parse_qs(scope["query_string"].decode()).get("query", [""])[0]
        call = Call(self._arms[name], text, UNSEEN in headers)
        CALL.set(call)
        started = time.perf_counter()

        async def reply(message) -> None:
            if message["type"] == "http.response.start":
                total = 1000 * (time.perf_counter() - started)
                value = json.dumps(
                    {
                        "total": round(total, 3),
                        "query_vectors": call.vectors,
                        "why": call.why,
                        "stages": {k: round(v, 3) for k, v in call.ms.items()},
                    }
                )
                headers = [*message["headers"], (TIMING, value.encode())]
                message = {**message, "headers": headers}
            await send(message)

        await self._app(scope, receive, reply)

    @staticmethod
    async def _answer(send, status: int, content) -> None:
        kind = (b"content-type", b"application/json")
        await send({"type": "http.response.start", "status": status, "headers": [kind]})
        await send({"type": "http.response.body", "body": json.dumps(content).encode()})


def environment() -> dict:
    """Return what a result depends on besides the query."""
    import numpy
    import torch

    import pixlstash

    package = Path(pixlstash.__file__).resolve().parent

    def git(*command: str) -> str:
        return subprocess.run(
            ["git", "-C", str(package), *command], capture_output=True, text=True
        ).stdout.strip()

    cpu = Path("/proc/cpuinfo")
    lines = cpu.read_text().splitlines() if cpu.exists() else []
    facts = {k.strip(): v.strip() for k, _, v in (li.partition(":") for li in lines)}
    return {
        "package": str(package),
        "commit": git("rev-parse", "HEAD"),
        "changed": git("status", "--porcelain", "--", str(package)).splitlines(),
        "python": platform.python_version(),
        "numpy": numpy.__version__,
        "torch": torch.__version__,
        "sqlite": sqlite3.sqlite_version,
        "system": platform.platform(),
        "cpu": facts.get("model name", platform.processor()),
        "cpu_features": [f for f in facts.get("flags", "").split() if "avx" in f],
        "cpus": os.cpu_count(),
        "torch_threads": torch.get_num_threads(),
        "gpu": torch.cuda.get_device_name() if torch.cuda.is_available() else None,
    }


def main() -> int:
    """Start the app of this checkout on an evaluation library."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("home", type=Path, help="a folder made by library.py")
    parser.add_argument("--trials", type=Path, help="folder with the first scorers")
    parser.add_argument("--models", type=Path, help="folder with reranker models")
    parser.add_argument(
        "--work", action="store_true", help="also tag and describe new pictures"
    )
    options = parser.parse_args()
    here = Path(__file__).resolve().parent
    sys.path[:0] = [str(here), str(here.parents[1])]

    import safety

    settings = safety.enter(options.home)
    login = json.loads((options.home / "login.json").read_text())
    os.environ |= {
        # So that the text index is kept, whatever a request asks for.
        "PIXLSTASH_SEARCH_V2": "1",
        "PIXLSTASH_SEARCH_V2_INDEX": "indexed",
        # For the first start only.
        "PIXLSTASH_INITIAL_USERNAME": login["username"],
        "PIXLSTASH_INITIAL_PASSWORD": login["password"],
    }

    import arms
    import comparators

    from pixlstash import app
    from pixlstash.server import Server

    chosen = arms.app_arms() | comparators.comparators(options.trials, options.models)
    info = {
        **environment(),
        "device": json.loads(settings.read_text()).get("default_device", "auto"),
        "arms": {name: vars(arm.settings) for name, arm in chosen.items()},
    }
    if not Path(info["package"]).is_relative_to(here.parents[1]):
        raise SystemExit(f"This would test {info['package']}, not this checkout.")
    if not options.work:
        keep_only_the_index()
    arms.install()
    time_stages()
    run = Server.run

    def run_with_arms(self) -> None:
        self.api.add_middleware(ChooseSearch, arms=chosen, info=info, vault=self.vault)
        run(self)

    Server.run = run_with_arms
    sys.argv = [sys.argv[0], "--server-config", str(settings)]
    return app.main() or 0


if __name__ == "__main__":
    sys.exit(main())
