"""Model downloads: where they land, what is refused, and how they end."""

import copy
import gzip
import hashlib
import importlib.util
import json
import ntpath
import os
import sqlite3
import threading
import time
import urllib.error
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from pixlstash.hub.db import HubDatabase
from pixlstash.routes.model_moves import _finish_relocation, _register_or_reuse
from pixlstash.routes.workflows import RunGroup, _mark_live_downloads
from pixlstash.services import comfyui_templates, model_downloads
from pixlstash.services.model_downloads import (
    STATUS_CANCELLED,
    STATUS_DONE,
    STATUS_FAILED,
    DownloadRefused,
    cancel_download,
    digest_source,
    download_source,
    live_download_source,
    live_downloads,
    start_download,
    trusted_live_link,
)
from pixlstash.services.builtin_models import BUILTIN_MODEL_DIR_ENV
from pixlstash.services.managed_model_store import relocatable_identity
from pixlstash.services.model_folder_scanner import ModelFolderScanner
from pixlstash.services.model_mover import PARTIAL_SUFFIX, SHELF_IO_LOCK
from pixlstash.services import workflow_run_service
from pixlstash.services.workflow_run_service import (
    MISSING_MODELS,
    MODELS_DOWNLOADING,
    blocks_batch,
    bypass_missing_loras,
    judge,
    repair,
    missing_digest_models,
)
from pixlstash.utils import reference_folder_validator
from pixlstash.utils.path_utils import real_path, resolve_path_within
from tests.utils import insert_model_folder, serve_bytes, write_complete_adapter


@pytest.fixture(autouse=True)
def no_downloads_left():
    """The registry is the process's: start each test with it empty."""
    model_downloads._downloads.clear()
    yield
    model_downloads._downloads.clear()


@pytest.fixture
def linked(monkeypatch):
    """Point every file name at *url*, in the ComfyUI folder *directory*."""

    def link(url, directory="loras", sha256=None):
        monkeypatch.setattr(
            model_downloads,
            "download_source",
            lambda file: {"url": url, "directory": directory, "sha256": sha256},
        )

    return link


@pytest.fixture
def hub(tmp_path):
    database = HubDatabase(str(tmp_path / "hub.db"))
    yield database
    database.close()


@pytest.fixture
def target(hub, tmp_path):
    """A default folder and a marked download folder with a `loras` subfolder."""
    default = tmp_path / "default"
    chosen = tmp_path / "chosen"
    for path in (default, chosen, chosen / "loras"):
        path.mkdir()
    insert_model_folder(hub, default, "user", is_default=1)
    chosen_id = insert_model_folder(hub, chosen, "user")
    with hub.transaction() as conn:
        conn.execute(
            "UPDATE model_folder SET is_download_target = 1 WHERE id = ?",
            (chosen_id,),
        )
    return chosen, chosen_id


@pytest.fixture
def adapter_bytes(tmp_path):
    source = tmp_path / "src.safetensors"
    write_complete_adapter(source)
    return source.read_bytes()


def _wait(download_id, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        entry = next(d for d in live_downloads() if d["id"] == download_id)
        if entry["status"] != "running":
            return entry
        time.sleep(0.05)
    raise AssertionError(f"download {download_id} never ended")


def test_the_template_list_says_which_files_can_be_downloaded():
    # A file the committed list links, spelled as a loader might spell it.
    found = download_source("SDXL\\HUNYUAN_3D_V2.1.safetensors")
    assert found["url"].startswith("https://")
    assert found["directory"] == "checkpoints"
    assert download_source("my_own_merge_v3.safetensors") is None
    assert download_source("") is None


def test_a_download_lands_in_the_marked_folder_and_is_registered(
    hub, target, adapter_bytes, linked
):
    chosen, chosen_id = target
    arrived = []
    with serve_bytes(adapter_bytes) as url:
        linked(url)
        entry = start_download(
            hub, "SDXL\\Style.safetensors", on_arrived=arrived.append
        )
        done = _wait(entry["id"])
    # What a workflow row or a set slot offers it under while it is on its way.
    assert (entry["directory"], entry["slot"], entry["sha256"]) == (
        "loras",
        "lora",
        None,
    )
    # By its own name, never the loader's subfolder it was asked under: what
    # `running_download` and the client's `runningDownload` compare a name to.
    assert entry["file"] == done["file"] == "Style.safetensors"
    assert done["status"] == STATUS_DONE, done
    assert (done["received"], done["total"], done["percent"]) == (
        len(adapter_bytes),
        len(adapter_bytes),
        100.0,
    )
    path = chosen / "loras" / "SDXL" / "Style.safetensors"
    assert path.read_bytes() == adapter_bytes
    assert not os.path.exists(str(path) + PARTIAL_SUFFIX)
    row = hub.fetchone(
        "SELECT model_id FROM model_file WHERE model_folder_id = ? AND relpath = ?",
        (chosen_id, "loras/SDXL/Style.safetensors"),
    )
    assert row is not None and arrived == [row["model_id"]] == [done["model_id"]]


def test_a_symlink_planted_at_the_partial_name_is_not_written_through(
    hub, target, adapter_bytes, linked, tmp_path
):
    """Wrong if the outside file changes: the download must replace the link,
    never follow it."""
    chosen, _ = target
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"keep me")
    partial = chosen / "loras" / ("Planted.safetensors" + PARTIAL_SUFFIX)
    try:
        os.symlink(outside, partial)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a symlink here: {exc}")
    with serve_bytes(adapter_bytes) as url:
        linked(url)
        done = _wait(start_download(hub, "Planted.safetensors")["id"])
    assert outside.read_bytes() == b"keep me"
    assert done["status"] == STATUS_DONE, done
    assert (chosen / "loras" / "Planted.safetensors").read_bytes() == adapter_bytes


def test_a_subfolder_swapped_for_a_link_after_the_check_is_not_written_through(
    hub, target, adapter_bytes, linked, tmp_path, monkeypatch
):
    """Wrong if anything lands outside: the subfolder became a link between
    the containment check and the create, which O_NOFOLLOW does not cover."""
    chosen, _ = target
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        os.symlink(outside, tmp_path / "probe", target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a symlink here: {exc}")
    subfolder = chosen / "loras" / "SDXL"
    original_require_space = model_downloads.require_space

    def swap_then_check(path, total):
        os.rmdir(subfolder)
        os.symlink(outside, subfolder, target_is_directory=True)
        return original_require_space(path, total)

    monkeypatch.setattr(model_downloads, "require_space", swap_then_check)
    with serve_bytes(adapter_bytes) as url:
        linked(url)
        done = _wait(start_download(hub, "SDXL\\Swapped.safetensors")["id"])
    assert done["status"] == STATUS_FAILED, done
    assert "changed after the download was checked" in done["error"]
    assert list(outside.iterdir()) == []


def test_a_partial_file_left_by_a_killed_download_does_not_block_the_next(
    hub, target, adapter_bytes, linked
):
    chosen, _ = target
    leftover = chosen / "loras" / ("Leftover.safetensors" + PARTIAL_SUFFIX)
    leftover.write_bytes(b"half a file from before a restart")
    with serve_bytes(adapter_bytes) as url:
        linked(url)
        done = _wait(start_download(hub, "Leftover.safetensors")["id"])
    assert done["status"] == STATUS_DONE, done
    assert (chosen / "loras" / "Leftover.safetensors").read_bytes() == adapter_bytes
    assert not leftover.exists()


def test_a_download_that_is_not_the_listed_file_is_refused(
    hub, target, adapter_bytes, linked
):
    """Wrong if a body whose digest is not the one the list records lands on
    the shelf: a loader asking for the listed digest would stay missing."""
    chosen, chosen_id = target
    with serve_bytes(adapter_bytes) as url:
        linked(url, sha256="0" * 64)
        refused = _wait(start_download(hub, "other.safetensors")["id"])
        linked(url, sha256=hashlib.sha256(adapter_bytes).hexdigest())
        kept = _wait(start_download(hub, "listed.safetensors")["id"])
    assert refused["status"] == STATUS_FAILED, refused
    assert "not the file the template list names" in refused["error"]
    assert not (chosen / "loras" / "other.safetensors").exists()
    assert not (chosen / "loras" / ("other.safetensors" + PARTIAL_SUFFIX)).exists()
    assert kept["status"] == STATUS_DONE, kept
    assert (chosen / "loras" / "listed.safetensors").read_bytes() == adapter_bytes


def test_without_the_comfyui_subfolder_the_file_goes_at_the_top(
    hub, target, adapter_bytes, linked
):
    chosen, _ = target
    with serve_bytes(adapter_bytes) as url:
        linked(url, "checkpoints")
        done = _wait(start_download(hub, "flat.safetensors")["id"])
    assert done["status"] == STATUS_DONE, done
    assert (chosen / "flat.safetensors").is_file()


@pytest.mark.parametrize(
    "directory, subfolder",
    [("vae", "VAE"), ("text_encoders", "TextEncoders"), ("unet", "DiffusionModels")],
)
def test_a_launcher_spelled_subfolder_for_the_role_takes_the_file(
    hub, target, adapter_bytes, linked, directory, subfolder
):
    """Stability Matrix spells ComfyUI's folders its own way. The folder is
    what tells the shelf a VAE of a layout its tensors do not show, so the
    file goes into it rather than to the top of the download folder."""
    chosen, _ = target
    (chosen / "ApproxVAE").mkdir()
    (chosen / subfolder).mkdir()
    with serve_bytes(adapter_bytes) as url:
        linked(url, directory)
        done = _wait(start_download(hub, "component.safetensors")["id"])
        # A loader naming the folder itself goes there too, not into a new
        # folder of the list's spelling beside it.
        named = _wait(start_download(hub, f"{directory}/named.safetensors")["id"])
    assert done["status"] == STATUS_DONE, done
    assert named["status"] == STATUS_DONE, named
    assert (chosen / subfolder / "component.safetensors").is_file()
    assert (chosen / subfolder / "named.safetensors").is_file()
    assert not (chosen / directory).exists()


def test_with_no_marked_folder_the_default_folder_takes_it(
    hub, tmp_path, adapter_bytes, linked
):
    default = tmp_path / "default"
    default.mkdir()
    insert_model_folder(hub, default, "user", is_default=1)
    with serve_bytes(adapter_bytes) as url:
        linked(url)
        done = _wait(start_download(hub, "a.safetensors")["id"])
    assert done["status"] == STATUS_DONE, done
    assert (default / "a.safetensors").is_file()


def test_a_file_the_list_does_not_link_is_refused(hub, target):
    with pytest.raises(DownloadRefused) as caught:
        start_download(hub, "my_own_merge_v3.safetensors")
    assert caught.value.status_code == 404
    assert live_downloads() == []


@pytest.mark.parametrize(
    "file, status",
    [
        ("a.txt", 400),
        ("../../escape.safetensors", 400),
        ("taken.safetensors", 409),
    ],
)
def test_refused_before_a_byte_is_fetched(hub, target, linked, file, status):
    chosen, _ = target
    (chosen / "taken.safetensors").write_bytes(b"x")
    linked("https://example.com/never-fetched", None)
    with pytest.raises(DownloadRefused) as caught:
        start_download(hub, file)
    assert caught.value.status_code == status
    assert not any(d["file"] == os.path.basename(file) for d in live_downloads())


def test_a_download_folder_the_path_rules_now_refuse_is_not_written_to(
    hub, target, adapter_bytes, linked, monkeypatch
):
    """Its path was checked when it was saved, so a rule added since, or a link
    swapped in, would otherwise be written through; once the rules allow it
    the download goes ahead."""
    chosen, _ = target
    # On macOS tmp_path is under /private/var/folders, which the aliases allow.
    monkeypatch.setattr(reference_folder_validator, "_RESOLVED_ALIASES", frozenset())
    monkeypatch.setattr(
        reference_folder_validator,
        "_get_blocklist",
        lambda: frozenset({os.path.realpath(chosen)}),
    )
    with serve_bytes(adapter_bytes) as url:
        linked(url)
        with pytest.raises(DownloadRefused) as caught:
            start_download(hub, "Style.safetensors")
        assert caught.value.status_code == 409
        assert live_downloads() == []

        monkeypatch.setattr(reference_folder_validator, "_get_blocklist", frozenset)
        done = _wait(start_download(hub, "Style.safetensors")["id"])
    assert done["status"] == STATUS_DONE, done
    assert (chosen / "loras" / "Style.safetensors").read_bytes() == adapter_bytes


def test_the_same_file_twice_at_once_is_refused(hub, target, adapter_bytes, linked):
    gate = threading.Event()
    with serve_bytes(adapter_bytes, gate=gate) as url:
        linked(url)
        first = start_download(hub, "twice.safetensors")
        with pytest.raises(DownloadRefused) as caught:
            start_download(hub, "twice.safetensors")
        assert caught.value.status_code == 409
        gate.set()
        assert _wait(first["id"])["status"] == STATUS_DONE


_EXTENDED_PREFIX = "\\\\?\\"


@pytest.mark.skipif(os.name != "nt", reason="the race is in Windows' realpath")
def test_a_folder_made_mid_resolve_leaves_the_download_inside_its_folder(
    tmp_path, monkeypatch
):
    """CPython strips the prefix only if the plain path fails with the error
    its first try did. A parent made in between turns 3 (path not found) into
    2 (file not found) and the prefix stays: a download into a folder another
    download was creating read as outside its folder."""
    real_final_path = ntpath._getfinalpathname
    make_on_next_miss = []
    own_folder = ntpath.normcase(str(tmp_path))

    def final_path(path):
        try:
            return real_final_path(path)
        except OSError:
            # Only this test's own misses, so no other thread's can use it up.
            mine = ntpath.normcase(str(path)).startswith(own_folder)
            if make_on_next_miss and mine:
                os.mkdir(make_on_next_miss.pop())
            raise

    monkeypatch.setattr(ntpath, "_getfinalpathname", final_path)
    make_on_next_miss.append(tmp_path / "staged")
    raced = os.path.realpath(tmp_path / "staged" / "x.bin")
    assert raced.startswith(_EXTENDED_PREFIX), f"the race was not staged: {raced}"

    make_on_next_miss.append(tmp_path / "new")
    resolved = resolve_path_within(str(tmp_path), "new", "x.bin")
    assert not make_on_next_miss, "the folder was never made mid-resolve"
    assert resolved == os.path.join(real_path(tmp_path), "new", "x.bin")


def test_a_cancel_stops_it_and_leaves_nothing(hub, target, adapter_bytes, linked):
    chosen, chosen_id = target
    gate = threading.Event()
    with serve_bytes(adapter_bytes * 16384, gate=gate) as url:
        linked(url, None)
        entry = start_download(hub, "cancelled.safetensors")
        deadline = time.monotonic() + 5
        while not any(
            d["id"] == entry["id"] and d["received"] for d in live_downloads()
        ):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert cancel_download(entry["id"]) is True
        gate.set()
        done = _wait(entry["id"])
    assert done["status"] == STATUS_CANCELLED, done
    assert os.listdir(chosen) == ["loras"]
    assert (
        hub.fetchone("SELECT 1 FROM model_file WHERE model_folder_id = ?", (chosen_id,))
        is None
    )
    assert cancel_download(entry["id"]) is False


def test_a_body_cut_short_is_not_saved(hub, target, adapter_bytes, linked):
    chosen, _ = target
    with serve_bytes(adapter_bytes, length=len(adapter_bytes) + 100) as url:
        linked(url, None)
        done = _wait(start_download(hub, "short.safetensors")["id"])
    assert done["status"] == STATUS_FAILED, done
    assert os.listdir(chosen) == ["loras"]


@contextmanager
def _serve_dropping(body, asked, gives=(40, 40), **change):
    """Serve *body*, hanging up after *gives* bytes of each answer in turn.

    ``None`` in *gives* answers 503, and every answer after the last is whole.
    *asked* collects each request's ``Range``. *change* is what the answers
    after the first get wrong: ``status``, or a header by its name with ``_``
    for ``-``; ``ETag`` is every answer's.
    """
    etag = change.pop("ETag", '"one"')

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            wanted = self.headers.get("Range")
            asked.append(wanted)
            turn = len(asked) - 1
            give = gives[turn] if turn < len(gives) else len(body)
            if give is None:
                self.send_error(503)
                return
            start = int(wanted[6:-1]) if wanted else 0
            headers = {"ETag": etag, "Content-Length": len(body) - start}
            if wanted:
                headers["Content-Range"] = f"bytes {start}-{len(body) - 1}/{len(body)}"
                headers |= {
                    name.replace("_", "-"): value
                    for name, value in change.items()
                    if name != "status"
                }
            self.send_response(change.get("status", 206) if wanted else 200)
            for name, value in headers.items():
                self.send_header(name, str(value))
            self.end_headers()
            self.wfile.write(body[start : start + give])

        def log_message(self, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}/model.safetensors"
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def quick_drops(monkeypatch):
    """Small reads, and two attempts to carry on with no wait before them."""
    monkeypatch.setattr(model_downloads, "_CHUNK_BYTES", 16)
    monkeypatch.setattr(model_downloads, "_RESUME_WAITS", (0, 0))


@pytest.mark.parametrize(
    "gives, ranges",
    [
        # 40 bytes hold two whole reads of 16; the third is asked for again.
        ((40, 40), [None, "bytes=32-", "bytes=64-"]),
        # Nothing whole had arrived yet.
        ((8,), [None, "bytes=0-"]),
        # New bytes start the attempts over, so a bad line still gets there.
        ((40,) * 4, [None, "bytes=32-", "bytes=64-", "bytes=96-", "bytes=128-"]),
        # A server that is restarting hangs up, then answers 503.
        ((40, None), [None, "bytes=32-", "bytes=32-"]),
    ],
    ids=["twice", "at-once", "more-often-than-the-attempts", "server-restart"],
)
def test_a_dropped_connection_is_carried_on_where_it_stopped(
    hub, target, adapter_bytes, linked, quick_drops, gives, ranges
):
    chosen, _ = target
    asked = []
    with _serve_dropping(adapter_bytes, asked, gives) as url:
        linked(url, None, sha256=hashlib.sha256(adapter_bytes).hexdigest())
        done = _wait(start_download(hub, "dropped.safetensors")["id"])
    assert done["status"] == STATUS_DONE, done
    assert asked == ranges
    assert (chosen / "dropped.safetensors").read_bytes() == adapter_bytes
    assert (done["received"], done["percent"]) == (len(adapter_bytes), 100.0)


@pytest.mark.parametrize(
    "change, requests_made, reason",
    [
        ({"ETag": 'W/"one"'}, 1, "Connection broken"),
        ({"ETag": ""}, 1, "Connection broken"),
        ({"etag": '"two"', "ETag": '"one"'}, 2, "the same file"),
        ({"status": 200}, 2, "the same file"),
        ({"Content_Range": "bytes 0-9/10"}, 2, "the same file"),
        ({"Content_Encoding": "gzip"}, 2, "compressed"),
        ({"status": 404}, 2, "404 Client Error"),
    ],
    ids=[
        "weak-etag",
        "no-etag",
        "another-file",
        "whole-file-again",
        "other-bytes",
        "compressed",
        "gone",
    ],
)
def test_bytes_that_may_be_another_files_are_not_joined_on(
    hub, target, adapter_bytes, linked, quick_drops, change, requests_made, reason
):
    chosen, _ = target
    asked = []
    with _serve_dropping(adapter_bytes, asked, **change) as url:
        linked(url, None)
        done = _wait(start_download(hub, "other.safetensors")["id"])
    assert done["status"] == STATUS_FAILED, done
    assert reason in done["error"]
    assert len(asked) == requests_made
    assert os.listdir(chosen) == ["loras"]


def test_a_connection_that_stays_away_ends_the_download(
    hub, target, adapter_bytes, linked, quick_drops
):
    chosen, _ = target
    asked = []
    with _serve_dropping(adapter_bytes, asked, (40,) + (0,) * 9) as url:
        linked(url, None)
        done = _wait(start_download(hub, "away.safetensors")["id"])
    assert done["status"] == STATUS_FAILED, done
    assert "Connection broken" in done["error"]
    assert asked == [None, "bytes=32-", "bytes=32-"]
    assert os.listdir(chosen) == ["loras"]


def test_a_cancel_ends_the_wait_for_a_dropped_connection(
    hub, target, adapter_bytes, linked, quick_drops, monkeypatch
):
    chosen, _ = target
    monkeypatch.setattr(model_downloads, "_RESUME_WAITS", (60,))
    asked = []
    with _serve_dropping(adapter_bytes, asked) as url:
        linked(url, None)
        entry = start_download(hub, "waiting.safetensors")
        deadline = time.monotonic() + 5
        while not any(d["received"] == 32 for d in live_downloads()):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert cancel_download(entry["id"]) is True
        done = _wait(entry["id"])
    assert done["status"] == STATUS_CANCELLED, done
    assert asked == [None]
    assert os.listdir(chosen) == ["loras"]


def test_a_chunked_body_longer_than_its_size_is_not_saved(
    hub, target, adapter_bytes, linked
):
    """A chunked answer ignores its Content-Length, so the size the space check
    took holds only if the download stops at it."""
    chosen, _ = target
    chunked = b"%x\r\n%s\r\n0\r\n\r\n" % (len(adapter_bytes), adapter_bytes)
    with serve_bytes(
        chunked, length=100, headers={"Transfer-Encoding": "chunked"}
    ) as url:
        linked(url, None)
        done = _wait(start_download(hub, "long.safetensors")["id"])
    assert done["status"] == STATUS_FAILED, done
    assert os.listdir(chosen) == ["loras"]


def test_a_chunked_body_shorter_than_its_size_is_not_saved(
    hub, target, adapter_bytes, linked
):
    """urllib3 holds only an unchunked body to its Content-Length, so a chunked
    one that ends a byte early arrives as a complete read."""
    chosen, _ = target
    short = adapter_bytes[:-1]
    chunked = b"%x\r\n%s\r\n0\r\n\r\n" % (len(short), short)
    with serve_bytes(
        chunked, length=len(adapter_bytes), headers={"Transfer-Encoding": "chunked"}
    ) as url:
        linked(url, None)
        done = _wait(start_download(hub, "short.safetensors")["id"])
    assert done["status"] == STATUS_FAILED, done
    assert os.listdir(chosen) == ["loras"]


def test_a_web_page_is_not_saved_as_a_model(hub, target, linked):
    chosen, _ = target
    with serve_bytes(b"<html>sign in</html>", content_type="text/html") as url:
        linked(url, None)
        done = _wait(start_download(hub, "page.safetensors")["id"])
    assert done["status"] == STATUS_FAILED
    assert "web page" in done["error"]
    assert os.listdir(chosen) == ["loras"]


def test_a_gated_header_from_another_host_is_its_plain_error(hub, target, linked):
    """Only a Hugging Face link is said to be gated on Hugging Face. Wrong if
    this loopback host's ``X-Error-Code: GatedRepo`` reads as one, or offers
    a page."""
    chosen, _ = target
    with serve_bytes(
        b"Access to model a/b is restricted.",
        content_type="text/plain",
        status=401,
        headers={"X-Error-Code": "GatedRepo"},
    ) as url:
        linked(url, "loras")
        done = _wait(start_download(hub, "gated.safetensors")["id"])
    assert done["status"] == STATUS_FAILED
    assert done["error"].startswith("401 Client Error"), done["error"]
    assert done["page_url"] is None
    assert os.listdir(chosen) == ["loras"]


class _Answer:
    """A response with *status* and *headers*, for `_fetch` to read."""

    def __init__(self, status, headers):
        self.status_code = status
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise model_downloads.requests.HTTPError(f"{self.status_code} Error")


@pytest.mark.parametrize(
    "headers, page",
    [
        ({"X-Error-Code": "GatedRepo"}, "https://huggingface.co/org/repo"),
        # Any other 401 (a repository that is not there) is not a licence.
        ({}, None),
    ],
)
def test_a_gated_hugging_face_file_links_its_model_page(
    tmp_path, monkeypatch, headers, page
):
    """Wrong if a gated file's error is the bare 401, or does not name where
    the download would have put it, its ComfyUI subfolder included."""
    url = "https://huggingface.co/org/repo/resolve/main/x.safetensors"
    monkeypatch.setattr(model_downloads, "_open", lambda u, live: _Answer(401, headers))
    entry = {"_target": str(tmp_path / "loras" / "x"), "page_url": None}
    with pytest.raises(
        model_downloads.requests.HTTPError if page is None else ValueError
    ) as caught:
        model_downloads._fetch(url, str(tmp_path / "x.part"), entry, threading.Event())
    assert entry["page_url"] == page
    if page:
        assert str(caught.value).startswith("It is gated on Hugging Face.")
        assert f"into {tmp_path / 'loras'};" in str(caught.value)
    assert not (tmp_path / "x.part").exists()


@pytest.mark.parametrize(
    "url, page",
    [
        (
            "https://huggingface.co/black-forest-labs/FLUX.2-klein-base-9b-fp8/resolve/main/f.safetensors",
            "https://huggingface.co/black-forest-labs/FLUX.2-klein-base-9b-fp8",
        ),
        (
            "https://huggingface.co/org/repo/resolve/main/sub/f.safetensors",
            "https://huggingface.co/org/repo",
        ),
        ("https://huggingface.co/resolve/main/f.safetensors", None),
        ("https://huggingface.co/org/repo/blob/main/f.safetensors", None),
        ("http://huggingface.co/org/repo/resolve/main/f.safetensors", None),
        ("https://cdn.hf.co/org/repo/resolve/main/f.safetensors", None),
        ("https://example.com/org/repo/resolve/main/f.safetensors", None),
    ],
)
def test_the_model_page_is_only_ever_a_hugging_face_repository(url, page):
    assert model_downloads.model_page(url) == page


def test_a_compressed_body_is_asked_against_and_refused(
    hub, target, adapter_bytes, linked
):
    """Content-Length would be the compressed size while the decoded bytes are
    what lands, so the space check would not hold. Wrong if the request lets
    the server compress, or if a server that compresses anyway gets saved."""
    chosen, _ = target
    asked = []
    body = gzip.compress(adapter_bytes)
    with serve_bytes(body, encoding="gzip", asked=asked) as url:
        linked(url, None)
        done = _wait(start_download(hub, "packed.safetensors")["id"])
    assert asked[0]["Accept-Encoding"] == "identity"
    assert done["status"] == STATUS_FAILED
    assert "compressed" in done["error"]
    assert os.listdir(chosen) == ["loras"]


def test_bytes_that_are_not_a_model_are_removed_again(hub, target, linked):
    chosen, chosen_id = target
    with serve_bytes(b"not a safetensors header") as url:
        linked(url, None)
        done = _wait(start_download(hub, "junk.safetensors")["id"])
    assert done["status"] == STATUS_FAILED
    assert "does not read as a model" in done["error"]
    assert os.listdir(chosen) == ["loras"]


def test_an_ended_download_is_forgotten_after_a_while(
    hub, target, adapter_bytes, monkeypatch, linked
):
    with serve_bytes(adapter_bytes) as url:
        linked(url)
        entry = start_download(hub, "old.safetensors")
        _wait(entry["id"])
    monkeypatch.setattr(model_downloads, "FINISHED_KEEP_SECONDS", -1)
    assert all(d["id"] != entry["id"] for d in live_downloads())


def test_a_missing_model_the_list_links_is_marked_downloadable():
    graph = {
        "1": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": "hunyuan_3d_v2.1.safetensors"},
        },
        "2": {
            "class_type": "LoraLoader",
            "inputs": {"lora_name": "my_own_lora.safetensors"},
        },
        "3": {"class_type": "SaveImage", "inputs": {}},
    }
    object_info = {
        "CheckpointLoaderSimple": {
            "input": {"required": {"ckpt_name": [["other.safetensors"], {}]}}
        },
        "LoraLoader": {
            "input": {"required": {"lora_name": [["other.safetensors"], {}]}}
        },
        "SaveImage": {"input": {"required": {}}},
    }
    reasons, _ = judge(graph, object_info, None)
    missing = next(r for r in reasons if r.code == MISSING_MODELS).detail["models"]
    assert missing == [
        {
            "file": "hunyuan_3d_v2.1.safetensors",
            "folder": "checkpoints",
            "downloadable": True,
        },
        {"file": "my_own_lora.safetensors", "folder": "loras"},
    ]


# The Qwen VAE's digest, as the template list records it for its link.
_QWEN_VAE = "a70580f0213e67967ee9c95f05bb400e8fb08307e017a924bf3441223e023d1f"
_ON_SHELF = "b" * 64
_UNLISTED = "c" * 64


def test_a_model_a_digest_loader_names_and_the_shelf_lacks_is_missing():
    """By the listed name and offered, or by its digest when the list has none.

    Wrong if a digest the shelf holds is reported, if an emptied adapter row
    counts, if a missing one is not reported at all (it would only fail inside
    ComfyUI), or if a caller that gives no shelf check sees a change.
    """
    graph = {
        "1": {"class_type": "PixlStashVAELoader", "inputs": {"vae_sha256": _QWEN_VAE}},
        "2": {
            "class_type": "PixlStashCLIPLoader",
            "inputs": {"clip_sha256": _ON_SHELF, "type": "qwen_image"},
        },
        "3": {
            "class_type": "PixlStashMultiAdapterLoader",
            "inputs": {"adapter_sha256": _UNLISTED.upper(), "adapter_sha256_2": ""},
        },
        "4": {"class_type": "SaveImage", "inputs": {}},
    }
    object_info = {
        cls: {"input": {"required": {}}}
        for cls in (
            "PixlStashVAELoader",
            "PixlStashCLIPLoader",
            "PixlStashMultiAdapterLoader",
            "SaveImage",
        )
    }
    reasons, _ = judge(
        graph, object_info, None, digest_present=lambda d: d == _ON_SHELF
    )
    missing = next(r for r in reasons if r.code == MISSING_MODELS).detail["models"]
    assert missing == [
        {
            "file": "qwen_image_vae.safetensors",
            "folder": "vae",
            "sha256": _QWEN_VAE,
            "downloadable": True,
        },
        {"file": _UNLISTED, "folder": "loras", "sha256": _UNLISTED},
    ]
    reasons, _ = judge(graph, object_info, None)
    assert all(r.code != MISSING_MODELS for r in reasons)


def test_every_digest_a_built_in_names_can_be_downloaded():
    """Each model the shipped workflows load by digest is a file the template
    list links under that digest, so a machine without it is offered it."""
    folder = os.path.join(
        os.path.dirname(model_downloads.__file__),
        "..",
        "data",
        "comfyui-workflows",
        "built-in",
    )
    seen = 0
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".json"):
            continue  # a built-in's thumbnail
        with open(os.path.join(folder, name), encoding="utf-8") as handle:
            graph = json.load(handle)
        for model in missing_digest_models(graph, lambda _digest: False):
            seen += 1
            source = digest_source(model["sha256"])
            assert source is not None, (name, model)
            assert download_source(source["name"])["url"] == source["url"], name
    assert seen >= 5


def test_the_list_build_asks_every_link_and_keeps_a_digest_only_when_unreachable(
    monkeypatch,
):
    """Wrong if a link the old list holds is not asked again: a file
    re-uploaded under it would keep a digest every download is then refused
    against. Wrong too if one unreachable link loses its known digest."""
    spec = importlib.util.spec_from_file_location(
        "build_template_suggestions",
        os.path.join(
            os.path.dirname(__file__), "..", "scripts", "build_template_suggestions.py"
        ),
    )
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    hf = "https://huggingface.co/"
    asked = []

    def sha256_of(url):
        asked.append(url)
        if url.endswith("down"):
            raise urllib.error.URLError("offline")
        return {hf + "moved": "1" * 64}.get(url)

    monkeypatch.setattr(build, "_sha256_of", sha256_of)

    def files(*pairs):
        return {"templates": [{"files": [dict(url=u, **d) for u, d in pairs]}]}

    document = files(
        (hf + "moved", {}), (hf + "down", {}), (hf + "moved", {}), (hf + "gated", {})
    )
    old = files(
        (hf + "moved", {"sha256": "0" * 64}),
        (hf + "down", {"sha256": "2" * 64}),
        (hf + "gated", {"sha256": "3" * 64}),
    )
    build.add_digests(document, old)
    assert [f.get("sha256") for f in document["templates"][0]["files"]] == [
        "1" * 64,
        "2" * 64,
        "1" * 64,
        None,
    ]
    assert sorted(asked) == [hf + "down", hf + "gated", hf + "moved"]


def test_a_bypassed_lora_the_list_links_is_marked_downloadable():
    """A missing LoRA is left out of the run, not refused, but still offered."""
    graph = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {}},
        "2": {
            "class_type": "LoraLoader",
            "inputs": {
                "lora_name": "Wuli-Qwen-Image-2512-Turbo-LoRA-2steps-V1.0-bf16.safetensors",
                "model": ["1", 0],
            },
        },
        "3": {
            "class_type": "LoraLoader",
            "inputs": {"lora_name": "my_own_lora.safetensors", "model": ["2", 0]},
        },
        "4": {"class_type": "KSampler", "inputs": {"model": ["3", 0]}},
    }
    lora_spec = {
        "input": {
            "required": {
                "model": ["MODEL"],
                "lora_name": [["other.safetensors"], {}],
            }
        },
        "output": ["MODEL"],
    }
    object_info = {
        "CheckpointLoaderSimple": {"input": {"required": {}}, "output": ["MODEL"]},
        "LoraLoader": lora_spec,
        "KSampler": {"input": {"required": {"model": ["MODEL"]}}, "output": []},
    }
    bypassed = bypass_missing_loras(graph, object_info)
    assert {entry["file"]: entry.get("downloadable") for entry in bypassed} == {
        "Wuli-Qwen-Image-2512-Turbo-LoRA-2steps-V1.0-bf16.safetensors": True,
        "my_own_lora.safetensors": None,
    }
    assert graph["4"]["inputs"]["model"] == ["1", 0]


def _running(file, sha256=None, slot=None):
    """A download in flight, 43% in, as the registry holds one."""
    entry = {
        "id": f"dl-{file}",
        "file": file,
        "status": "running",
        "received": 43,
        "total": 100,
        "sha256": sha256,
        "slot": slot,
        "ended_at": None,
    }
    model_downloads._downloads[entry["id"]] = entry
    return entry


def test_a_model_still_downloading_refuses_the_run_until_it_lands():
    """Wrong if a model on its way is reported missing (and offered again for
    download), if a run naming it would go ahead, or if it stays refused once
    the download has ended. By name in any case, and by digest."""
    graph = {
        "1": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": "SDXL/Hunyuan_3D_v2.1.safetensors"},
        },
        "2": {"class_type": "PixlStashVAELoader", "inputs": {"vae_sha256": _QWEN_VAE}},
        "3": {
            "class_type": "LoraLoader",
            "inputs": {"lora_name": "my_own_lora.safetensors"},
        },
        "4": {"class_type": "SaveImage", "inputs": {}},
    }
    object_info = {
        "CheckpointLoaderSimple": {
            "input": {"required": {"ckpt_name": [["other.safetensors"], {}]}}
        },
        "LoraLoader": {
            "input": {"required": {"lora_name": [["other.safetensors"], {}]}}
        },
        "PixlStashVAELoader": {"input": {"required": {}}},
        "SaveImage": {"input": {"required": {}}},
    }
    _running("hunyuan_3D_V2.1.safetensors", slot="checkpoint")
    # By digest, though the list files it under another kind's slot.
    _running("renamed_vae.safetensors", sha256=_QWEN_VAE, slot="other")
    reasons, _ = judge(graph, object_info, None, digest_present=lambda d: False)
    by_code = {r.code: r.detail["models"] for r in reasons}
    assert by_code[MODELS_DOWNLOADING] == [
        {
            "file": "SDXL/Hunyuan_3D_v2.1.safetensors",
            "folder": "checkpoints",
            "percent": 43.0,
        },
        {
            "file": "qwen_image_vae.safetensors",
            "folder": "vae",
            "sha256": _QWEN_VAE,
            "percent": 43.0,
        },
    ]
    assert by_code[MISSING_MODELS] == [
        {"file": "my_own_lora.safetensors", "folder": "loras"}
    ]
    assert blocks_batch([r for r in reasons if r.code == MODELS_DOWNLOADING])

    for entry in model_downloads._downloads.values():
        entry["status"] = STATUS_DONE
    reasons, _ = judge(graph, object_info, None, digest_present=lambda d: False)
    assert MODELS_DOWNLOADING not in {r.code for r in reasons}
    assert (
        len(next(r for r in reasons if r.code == MISSING_MODELS).detail["models"]) == 3
    )


def test_a_lora_still_downloading_is_not_bypassed(monkeypatch):
    """Wrong if the run quietly goes without a LoRA the owner put in and is
    fetching: it keeps its loader, and the pre-flight refuses on it."""
    lora_spec = {
        "input": {
            "required": {"model": ["MODEL"], "lora_name": [["other.safetensors"], {}]}
        },
        "output": ["MODEL"],
    }
    object_info = {
        "CheckpointLoaderSimple": {"input": {"required": {}}, "output": ["MODEL"]},
        "LoraLoader": lora_spec,
        "KSampler": {"input": {"required": {"model": ["MODEL"]}}, "output": []},
    }
    graph = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {}},
        "2": {
            "class_type": "LoraLoader",
            "inputs": {"lora_name": "Coming.safetensors", "model": ["1", 0]},
        },
        "3": {
            "class_type": "LoraLoader",
            "inputs": {"lora_name": "gone.safetensors", "model": ["2", 0]},
        },
        "4": {"class_type": "KSampler", "inputs": {"model": ["3", 0]}},
    }
    _running("coming.safetensors", slot="lora")
    # On Comfy Cloud the download lands where the run cannot load it, so that
    # LoRA is left out like any other and nothing is waited for.
    on_cloud = copy.deepcopy(graph)
    reasons, _ = judge(on_cloud, object_info, None, downloads_help=False)
    assert MODELS_DOWNLOADING not in [r.code for r in reasons]
    repaired = repair(on_cloud, object_info, reasons, downloads_help=False)
    assert [entry["file"] for entry in repaired["bypassed_loras"]] == [
        "Coming.safetensors",
        "gone.safetensors",
    ]
    # One being uploaded there is waited for, beside one that is not.
    with monkeypatch.context() as patched:
        patched.setattr(
            workflow_run_service,
            "running_upload",
            lambda file: {"percent": 1} if file == "Coming.safetensors" else None,
        )
        bypassed = bypass_missing_loras(
            copy.deepcopy(graph), object_info, downloads_help=False
        )
    assert [entry["file"] for entry in bypassed] == ["gone.safetensors"]
    bypassed = bypass_missing_loras(graph, object_info)
    assert [entry["file"] for entry in bypassed] == ["gone.safetensors"]
    assert graph["4"]["inputs"]["model"] == ["2", 0]
    reasons, _ = judge(graph, object_info, None)
    assert [r.detail["models"] for r in reasons if r.code == MODELS_DOWNLOADING] == [
        [{"file": "Coming.safetensors", "folder": "loras", "percent": 43.0}]
    ]


def test_a_lora_named_like_a_checkpoint_on_its_way_is_not_on_its_way():
    """Wrong if a checkpoint download keeps a LoRA of the same file name from
    being bypassed, or refuses its run as downloading: nothing fetches it."""
    lora_spec = {
        "input": {
            "required": {"model": ["MODEL"], "lora_name": [["other.safetensors"], {}]}
        },
        "output": ["MODEL"],
    }
    object_info = {
        "CheckpointLoaderSimple": {"input": {"required": {}}, "output": ["MODEL"]},
        "LoraLoader": lora_spec,
        "KSampler": {"input": {"required": {"model": ["MODEL"]}}, "output": []},
    }
    graph = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {}},
        "2": {
            "class_type": "LoraLoader",
            "inputs": {"lora_name": "Shared.safetensors", "model": ["1", 0]},
        },
        "3": {"class_type": "KSampler", "inputs": {"model": ["2", 0]}},
    }
    _running("shared.safetensors", slot="checkpoint")
    assert [e["file"] for e in bypass_missing_loras(graph, object_info)] == [
        "Shared.safetensors"
    ]
    assert (
        model_downloads.running_download("Shared.safetensors", folder="loras") is None
    )
    # The kind it is: a diffusion model's folder is a checkpoint's slot too.
    assert model_downloads.running_download(
        "Shared.safetensors", folder="diffusion_models"
    )


def test_a_digest_another_download_shares_a_name_with_is_still_missing():
    """Wrong if a VAE asked for by one digest reads as on its way while a file
    of the same name but another digest downloads: that download will not
    satisfy the loader, so it must stay missing and offered."""
    _running("qwen_image_vae.safetensors", sha256="e" * 64, slot="vae")
    graph = {
        "1": {"class_type": "PixlStashVAELoader", "inputs": {"vae_sha256": _QWEN_VAE}},
        "2": {"class_type": "SaveImage", "inputs": {}},
    }
    object_info = {
        cls: {"input": {"required": {}}} for cls in ("PixlStashVAELoader", "SaveImage")
    }
    reasons, _ = judge(graph, object_info, None, digest_present=lambda d: False)
    assert MODELS_DOWNLOADING not in {r.code for r in reasons}
    assert [
        m["sha256"]
        for m in next(r for r in reasons if r.code == MISSING_MODELS).detail["models"]
    ] == [_QWEN_VAE]
    # A download with no listed digest still matches by its name.
    model_downloads._downloads.clear()
    _running("qwen_image_vae.safetensors", slot="vae")
    reasons, _ = judge(graph, object_info, None, digest_present=lambda d: False)
    assert MODELS_DOWNLOADING in {r.code for r in reasons}


def test_a_listed_digest_is_kept_lowercase(hub, target, adapter_bytes, linked):
    """Wrong if a digest the list spells in capitals is stored as spelled:
    every digest it is compared with (a loader's, a set member's) is lowercase."""
    with serve_bytes(adapter_bytes) as url:
        linked(url, sha256="AB" * 32)
        entry = start_download(hub, "upper.safetensors")
        assert entry["sha256"] == "ab" * 32
        _wait(entry["id"])


def test_a_body_of_unknown_length_is_refused(hub, target, adapter_bytes, linked):
    chosen, _ = target
    with serve_bytes(adapter_bytes, length=-1) as url:
        linked(url, None)
        done = _wait(start_download(hub, "unsized.safetensors")["id"])
    assert done["status"] == STATUS_FAILED
    assert "how large" in done["error"]
    assert os.listdir(chosen) == ["loras"]


def test_a_row_the_hub_refuses_takes_the_file_with_it(
    hub, target, adapter_bytes, linked, monkeypatch
):
    chosen, _ = target

    def refuse(*args, **kwargs):
        raise sqlite3.IntegrityError("FOREIGN KEY constraint failed")

    monkeypatch.setattr(ModelFolderScanner, "register_file", refuse)
    with serve_bytes(adapter_bytes) as url:
        linked(url, None)
        done = _wait(start_download(hub, "refused.safetensors")["id"])
    assert done["status"] == STATUS_FAILED
    # Nothing stranded at the real name, so a retry is not "already there".
    assert os.listdir(chosen) == ["loras"]


def test_a_cancel_while_waiting_for_the_shelf_wins(hub, target, adapter_bytes, linked):
    chosen, _ = target
    with serve_bytes(adapter_bytes) as url:
        linked(url, None)
        with SHELF_IO_LOCK:
            entry = start_download(hub, "waiting.safetensors")
            deadline = time.monotonic() + 5
            while next(d for d in live_downloads() if d["id"] == entry["id"])[
                "received"
            ] < len(adapter_bytes):
                assert time.monotonic() < deadline
                time.sleep(0.02)
            assert cancel_download(entry["id"]) is True
            done = _wait(entry["id"])
    assert done["status"] == STATUS_CANCELLED
    assert os.listdir(chosen) == ["loras"]


def test_a_cancel_after_the_commit_says_no_and_the_file_lands(
    hub, target, adapter_bytes, linked, monkeypatch
):
    chosen, _ = target
    committed, release = threading.Event(), threading.Event()
    real = model_downloads.publish_no_clobber

    def held(partial, final):
        committed.set()
        release.wait(5)
        real(partial, final)

    monkeypatch.setattr(model_downloads, "publish_no_clobber", held)
    with serve_bytes(adapter_bytes) as url:
        linked(url, None)
        entry = start_download(hub, "landing.safetensors")
        assert committed.wait(5)
        assert cancel_download(entry["id"]) is False
        release.set()
        done = _wait(entry["id"])
    assert done["status"] == STATUS_DONE
    assert (chosen / "landing.safetensors").is_file()


@pytest.fixture
def store(hub, tmp_path):
    """The managed store as the only folder, with a `loras` subfolder."""
    path = tmp_path / "store"
    (path / "loras").mkdir(parents=True)
    with hub.transaction() as conn:
        folder_id = conn.execute(
            "INSERT INTO model_folder (path, kind, owner, movable, created_at) "
            "VALUES (?, 'managed', 'pixlstash', 'root_only', "
            "'2026-10-14T00:00:00+00:00')",
            (str(path),),
        ).lastrowid
    return path, int(folder_id)


def _while_waiting(hub, adapter_bytes, file, move):
    """Download *file*, and run *move* while it waits to publish.

    *move* runs under ``SHELF_IO_LOCK``, as every move does, once every byte
    is in the partial file. Returns the ended download.
    """
    with SHELF_IO_LOCK:
        entry = start_download(hub, file)
        deadline = time.monotonic() + 5
        while next(d for d in live_downloads() if d["id"] == entry["id"])[
            "received"
        ] < len(adapter_bytes):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        move()
    return _wait(entry["id"])


def _relocate(hub, folder_id, old, new, carry=None):
    """End a relocation of *old* to *new* as the relocate route does.

    The files are left to *carry*, called with both paths; then the new path
    is registered, given the folder's role and the old row dropped.
    """
    (new / "loras").mkdir(parents=True, exist_ok=True)
    if carry is not None:
        carry(old, new)
    row = hub.fetchone("SELECT kind, path FROM model_folder WHERE id = ?", (folder_id,))
    identity = relocatable_identity(row)
    assert identity is not None
    new_id = _register_or_reuse(hub, str(new))
    _finish_relocation(hub, folder_id, new_id, identity)
    return new_id


def _carry_partial(name):
    def carry(old, new):
        os.replace(
            old / "loras" / f"{name}{PARTIAL_SUFFIX}",
            new / "loras" / f"{name}{PARTIAL_SUFFIX}",
        )

    return carry


def test_a_download_that_finishes_while_the_store_moves_lands_in_the_new_store(
    hub, store, adapter_bytes, linked, tmp_path
):
    """Wrong if it fails, or lands in the old folder no row names (#4490)."""
    old, store_id = store
    new = tmp_path / "new-store"
    moved = {}

    def move():
        moved["id"] = _relocate(hub, store_id, old, new)

    with serve_bytes(adapter_bytes) as url:
        linked(url)
        done = _while_waiting(hub, adapter_bytes, "follows.safetensors", move)
    assert done["status"] == STATUS_DONE, done
    assert done["folder_path"] == str(new)
    assert (new / "loras" / "follows.safetensors").read_bytes() == adapter_bytes
    row = hub.fetchone(
        "SELECT model_id FROM model_file WHERE model_folder_id = ? AND relpath = ?",
        (moved["id"], "loras/follows.safetensors"),
    )
    assert row is not None and row["model_id"] == done["model_id"]
    assert os.listdir(old / "loras") == []
    assert os.listdir(new / "loras") == ["follows.safetensors"]


def test_a_download_follows_the_store_to_another_drive(
    hub, store, adapter_bytes, linked, tmp_path, monkeypatch
):
    old, store_id = store
    new = tmp_path / "far-store"
    monkeypatch.setattr(model_downloads, "same_device", lambda *args: False)
    with serve_bytes(adapter_bytes) as url:
        linked(url)
        done = _while_waiting(
            hub,
            adapter_bytes,
            "far.safetensors",
            lambda: _relocate(hub, store_id, old, new),
        )
    assert done["status"] == STATUS_DONE, done
    assert (new / "loras" / "far.safetensors").read_bytes() == adapter_bytes
    assert os.listdir(old / "loras") == []


@pytest.fixture
def builtin_folder(hub, tmp_path, monkeypatch):
    """PixlStash's own download folder, marked to take model downloads."""
    path = tmp_path / "downloaded_models"
    (path / "loras").mkdir(parents=True)
    monkeypatch.setenv(BUILTIN_MODEL_DIR_ENV, str(path))
    with hub.transaction() as conn:
        folder_id = conn.execute(
            "INSERT INTO model_folder (path, kind, owner, movable, "
            "is_download_target, created_at) VALUES (?, 'foreign', 'pixlstash', "
            "'root_only', 1, '2026-10-14T00:00:00+00:00')",
            (str(path),),
        ).lastrowid
    return path, int(folder_id)


def test_a_download_the_move_carried_along_lands_where_it_was_carried(
    hub, builtin_folder, adapter_bytes, linked, tmp_path, monkeypatch
):
    """The download folder's move takes every file, the partial one included,
    and drops the download mark with the old row."""
    old, folder_id = builtin_folder
    new = tmp_path / "moved_models"

    def move():
        _relocate(hub, folder_id, old, new, _carry_partial("carried.safetensors"))
        monkeypatch.setenv(BUILTIN_MODEL_DIR_ENV, str(new))

    with serve_bytes(adapter_bytes) as url:
        linked(url)
        done = _while_waiting(hub, adapter_bytes, "carried.safetensors", move)
    assert done["status"] == STATUS_DONE, done
    assert os.listdir(new / "loras") == ["carried.safetensors"]


def test_a_download_carried_along_half_written_is_not_kept(
    hub, builtin_folder, adapter_bytes, linked, tmp_path, monkeypatch
):
    """Wrong if the cut copy is registered, or left in the new folder."""
    old, folder_id = builtin_folder
    new = tmp_path / "moved_models"

    def carry_half(old, new):
        partial = old / "loras" / f"cut.safetensors{PARTIAL_SUFFIX}"
        carried = new / "loras" / f"cut.safetensors{PARTIAL_SUFFIX}"
        carried.write_bytes(partial.read_bytes()[: len(adapter_bytes) // 2])
        partial.unlink()

    def move():
        _relocate(hub, folder_id, old, new, carry_half)
        monkeypatch.setenv(BUILTIN_MODEL_DIR_ENV, str(new))

    with serve_bytes(adapter_bytes) as url:
        linked(url)
        done = _while_waiting(hub, adapter_bytes, "cut.safetensors", move)
    assert done["status"] == STATUS_FAILED, done
    assert "before it had finished downloading" in done["error"]
    assert os.listdir(new / "loras") == []
    assert hub.fetchone("SELECT 1 FROM model_file") is None


def test_a_download_follows_its_folder_renamed_in_place(
    hub, target, adapter_bytes, linked, tmp_path
):
    chosen, chosen_id = target
    renamed = tmp_path / "renamed"

    def rename():
        os.rename(chosen, renamed)
        with hub.transaction() as conn:
            conn.execute(
                "UPDATE model_folder SET path = ? WHERE id = ?",
                (str(renamed), chosen_id),
            )

    with serve_bytes(adapter_bytes) as url:
        linked(url)
        done = _while_waiting(hub, adapter_bytes, "renamed.safetensors", rename)
    assert done["status"] == STATUS_DONE, done
    assert os.listdir(renamed / "loras") == ["renamed.safetensors"]
    assert hub.fetchone(
        "SELECT 1 FROM model_file WHERE model_folder_id = ? AND relpath = ?",
        (chosen_id, "loras/renamed.safetensors"),
    )


def test_a_download_whose_folder_was_forgotten_fails_and_goes_nowhere_else(
    hub, target, adapter_bytes, linked, tmp_path
):
    """Wrong if it lands in the default folder: only a moved folder is followed."""
    chosen, chosen_id = target

    def forget():
        with hub.transaction() as conn:
            conn.execute("DELETE FROM model_folder WHERE id = ?", (chosen_id,))

    with serve_bytes(adapter_bytes) as url:
        linked(url)
        done = _while_waiting(hub, adapter_bytes, "orphan.safetensors", forget)
    assert done["status"] == STATUS_FAILED, done
    assert "removed from the model folders" in done["error"]
    assert os.listdir(chosen / "loras") == []
    assert os.listdir(tmp_path / "default") == []


def test_a_followed_download_leaves_another_download_of_its_name_alone(
    hub, store, adapter_bytes, linked, tmp_path
):
    """Wrong if the other download's partial file is replaced or removed."""
    old, store_id = store
    new = tmp_path / "new-store"
    other = new / "loras" / f"twice.safetensors{PARTIAL_SUFFIX}"

    def move():
        _relocate(hub, store_id, old, new)
        other.write_bytes(b"the other download's bytes")
        model_downloads._downloads["other"] = {
            "id": "other",
            "file": "twice.safetensors",
            "_target": str(new / "loras" / "twice.safetensors"),
            "status": "running",
            "received": 0,
            "total": 0,
            "ended_at": None,
        }

    with serve_bytes(adapter_bytes) as url:
        linked(url)
        done = _while_waiting(hub, adapter_bytes, "twice.safetensors", move)
    model_downloads._downloads.pop("other")
    assert done["status"] == STATUS_FAILED, done
    assert "already being downloaded" in done["error"]
    assert other.read_bytes() == b"the other download's bytes"
    assert os.listdir(old / "loras") == []


def test_two_spellings_of_one_file_are_one_download(hub, target, adapter_bytes, linked):
    gate = threading.Event()
    with serve_bytes(adapter_bytes, gate=gate) as url:
        linked(url, None)
        first = start_download(hub, "Spelled.safetensors")
        with pytest.raises(DownloadRefused) as caught:
            start_download(hub, "spelled.SAFETENSORS")
        assert caught.value.status_code == 409
        gate.set()
        assert _wait(first["id"])["status"] == STATUS_DONE


@pytest.mark.parametrize("file", ["loras/style.safetensors", "Loras/style.safetensors"])
def test_a_name_already_under_its_folder_is_not_put_under_it_twice(
    hub, target, adapter_bytes, linked, file
):
    """Wrong if a workflow's own spelling of the folder nests it a second time."""
    chosen, _ = target
    with serve_bytes(adapter_bytes) as url:
        linked(url, "loras")
        done = _wait(start_download(hub, file)["id"])
    assert done["status"] == STATUS_DONE, done
    assert (chosen / "loras" / "style.safetensors").is_file()


@pytest.mark.parametrize(
    "hops, refused",
    [
        (["https://example.com/a"], False),
        (["https://example.com/a", "https://cdn.example.com/a"], False),
        (["https://example.com/a", "http://cdn.example.com/a"], True),
        (
            [
                "https://example.com/a",
                "http://example-hop.test/a",
                "https://cdn.example.com/a",
            ],
            True,
        ),
    ],
)
def test_no_hop_of_a_redirect_may_be_plain_http(hops, refused):
    """Wrong if a chain that passes through plain http and back is let in."""
    response = SimpleNamespace(
        url=hops[-1], history=[SimpleNamespace(url=hop) for hop in hops[:-1]]
    )
    assert model_downloads._left_https(hops[0], response) is refused


def test_a_thread_that_will_not_start_leaves_no_entry_behind(
    hub, target, linked, monkeypatch
):
    def refuse(self):
        raise RuntimeError("can't start new thread")

    linked("https://example.com/never-fetched", None)
    monkeypatch.setattr(threading.Thread, "start", refuse)
    with pytest.raises(DownloadRefused) as caught:
        start_download(hub, "unstarted.safetensors")
    assert caught.value.status_code == 503
    assert live_downloads() == []
    monkeypatch.undo()
    linked("https://example.com/never-fetched", None)
    # Not "already being downloaded": nothing was left registered.
    (target[0] / "unstarted.safetensors").write_bytes(b"x")
    with pytest.raises(DownloadRefused) as caught:
        start_download(hub, "unstarted.safetensors")
    assert "already in" in str(caught.value)


# A ComfyUI address for the live-template tests; nothing is ever asked there.
COMFYUI = "http://127.0.0.1:1"
HF_LINK = "https://huggingface.co/someone/repo/resolve/main/loras/{}"


@pytest.fixture
def live_listing(monkeypatch):
    """The owner's ComfyUI serves one template linking *files* ``{name: url}``."""

    def serve(files):
        listing = comfyui_templates.Listing(
            [
                comfyui_templates.Template(
                    module="default",
                    name="example_edit",
                    source="builtin",
                    title="Example edit",
                    files=[
                        comfyui_templates.TemplateFile(name, "loras", url)
                        for name, url in files.items()
                    ],
                )
            ],
            read_at=0.0,
        )
        monkeypatch.setattr(
            comfyui_templates, "read_listing", lambda url, object_info=None: listing
        )

    return serve


@pytest.mark.parametrize(
    "name, url, trusted",
    [
        ("a.safetensors", HF_LINK.format("a.safetensors"), True),
        ("a.gguf", HF_LINK.format("a.gguf"), True),
        ("a.safetensors", "http://huggingface.co/x/a.safetensors", False),
        ("a.safetensors", "https://example.com/x/a.safetensors", False),
        ("a.safetensors", "https://huggingface.co.example.com/a.safetensors", False),
        ("a.safetensors", "https://user@huggingface.co/a.safetensors", False),
        ("a.safetensors", "https://huggingface.co:8443/a.safetensors", False),
        # A pickle: loading it runs code, so a live link never fetches one.
        ("a.pth", HF_LINK.format("a.pth"), False),
        ("a.ckpt", HF_LINK.format("a.ckpt"), False),
        ("a.safetensors", None, False),
    ],
)
def test_a_live_template_link_is_taken_only_from_hugging_face(name, url, trusted):
    assert trusted_live_link(name, url) is trusted


def test_a_file_only_the_live_templates_link_is_found_there(live_listing):
    live_listing(
        {
            "Fresh_Edit_LoRA.safetensors": HF_LINK.format(
                "Fresh_Edit_LoRA.safetensors"
            ),
            "elsewhere.safetensors": "https://example.com/elsewhere.safetensors",
        }
    )
    assert download_source("fresh_edit_lora.safetensors") is None
    found = live_download_source("loras/fresh_edit_lora.safetensors", COMFYUI, {})
    assert found == {
        "url": HF_LINK.format("Fresh_Edit_LoRA.safetensors"),
        "directory": "loras",
        "sha256": None,
        "live": True,
    }
    assert live_download_source("elsewhere.safetensors", COMFYUI, {}) is None
    assert live_download_source("fresh_edit_lora.safetensors", None, {}) is None


def test_no_live_templates_is_no_live_link(monkeypatch):
    def unavailable(url, object_info=None):
        raise comfyui_templates.TemplatesUnavailable("nothing answers")

    monkeypatch.setattr(comfyui_templates, "read_listing", unavailable)
    assert live_download_source("fresh.safetensors", COMFYUI, {}) is None


def test_no_templates_are_asked_while_comfyui_is_down(monkeypatch):
    def never(url, object_info=None):
        raise AssertionError("asked a ComfyUI that is not answering")

    monkeypatch.setattr(comfyui_templates, "read_listing", never)
    assert live_download_source("fresh.safetensors", COMFYUI, None) is None


def test_a_download_falls_back_to_the_live_templates(hub, target, live_listing):
    chosen, _ = target
    live_listing({"fresh.safetensors": HF_LINK.format("fresh.safetensors")})
    # Already there: refused only after a link was found, so nothing is fetched.
    (chosen / "loras" / "fresh.safetensors").write_bytes(b"x")
    with pytest.raises(DownloadRefused) as caught:
        start_download(hub, "fresh.safetensors", comfyui_url=COMFYUI, object_info={})
    assert caught.value.status_code == 409
    with pytest.raises(DownloadRefused) as caught:
        start_download(hub, "fresh.safetensors")
    assert caught.value.status_code == 404
    assert live_downloads() == []


def test_the_preflight_marks_what_only_the_live_templates_link(live_listing):
    live_listing({"fresh.safetensors": HF_LINK.format("fresh.safetensors")})
    group = RunGroup(
        reasons=[
            {
                "code": MISSING_MODELS,
                "models": [
                    {"file": "fresh.safetensors", "folder": "loras"},
                    {"file": "own_merge.safetensors", "folder": "checkpoints"},
                    # Named by digest: a live template has none to match.
                    {"file": "fresh.safetensors", "sha256": "ab" * 32},
                ],
            }
        ],
        bypassed_loras=[
            {"file": "fresh.safetensors", "requested": False},
            {"file": "fresh.safetensors", "requested": True},
        ],
    )
    _mark_live_downloads([group], COMFYUI, object_info={})
    models = group.reasons[0]["models"]
    assert [model.get("downloadable") for model in models] == [True, None, None]
    assert [lora.get("downloadable") for lora in group.bypassed_loras] == [True, None]


def test_the_preflight_asks_no_templates_while_comfyui_is_down(monkeypatch):
    def never(url, object_info=None):
        raise AssertionError("asked a ComfyUI that is not answering")

    monkeypatch.setattr(comfyui_templates, "read_listing", never)
    group = RunGroup(bypassed_loras=[{"file": "fresh.safetensors"}])
    _mark_live_downloads([group], COMFYUI, object_info=None)
    assert "downloadable" not in group.bypassed_loras[0]


@pytest.mark.parametrize(
    "url, allowed",
    [
        ("https://huggingface.co/a/b/resolve/main/x.safetensors", True),
        ("https://us.aws.cdn.hf.co/xet-bridge-us/abc", True),
        ("https://cdn-lfs.huggingface.co/repos/abc", True),
        ("http://us.aws.cdn.hf.co/abc", False),
        ("https://example.com/abc", False),
        ("https://hf.co.example.com/abc", False),
        ("https://evilhf.co/abc", False),
        ("https://user@cdn.hf.co/abc", False),
        ("https://cdn.hf.co:8443/abc", False),
    ],
)
def test_a_live_link_may_only_hop_within_hugging_face(url, allowed):
    assert model_downloads._live_hop(url) is allowed


class _Hop:
    """A response that redirects to *location*, or ends with *location* None."""

    def __init__(self, location=None):
        self.is_redirect = location is not None
        self.headers = {"Location": location} if location else {}

    def close(self):
        pass


def test_a_live_link_redirected_off_hugging_face_is_never_asked(monkeypatch):
    asked = []
    hops = {
        "https://huggingface.co/a/resolve/main/x.safetensors": "/b/resolve/main/x.safetensors",
        "https://huggingface.co/b/resolve/main/x.safetensors": "https://example.com/x",
    }

    def get(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        asked.append(url)
        return _Hop(hops.get(url))

    monkeypatch.setattr(model_downloads.requests, "get", get)
    with pytest.raises(ValueError, match="example.com"):
        model_downloads._open(
            "https://huggingface.co/a/resolve/main/x.safetensors", live=True
        )
    assert asked == list(hops)


def test_a_live_link_redirected_to_the_hugging_face_cdn_is_followed(monkeypatch):
    asked = []
    hops = {
        "https://huggingface.co/a/resolve/main/x.safetensors": "https://us.aws.cdn.hf.co/x",
    }

    def get(url, **kwargs):
        asked.append(url)
        return _Hop(hops.get(url))

    monkeypatch.setattr(model_downloads.requests, "get", get)
    final = model_downloads._open(
        "https://huggingface.co/a/resolve/main/x.safetensors", live=True
    )
    assert not final.is_redirect
    assert asked == [*hops, "https://us.aws.cdn.hf.co/x"]


def test_a_live_source_reaches_the_fetch_as_live(
    hub, target, live_listing, monkeypatch
):
    live_listing({"fresh.safetensors": HF_LINK.format("fresh.safetensors")})
    seen = threading.Event()
    calls = []

    def fetch(url, partial, entry, cancel, live=False):
        calls.append((url, live))
        seen.set()
        raise ValueError("not fetched in a test")

    monkeypatch.setattr(model_downloads, "_fetch", fetch)
    entry = start_download(
        hub, "fresh.safetensors", comfyui_url=COMFYUI, object_info={}
    )
    assert seen.wait(5)
    _wait(entry["id"])
    assert calls == [(HF_LINK.format("fresh.safetensors"), True)]
