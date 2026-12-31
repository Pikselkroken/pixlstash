"""Comfy Cloud as a ComfyUI to run on, against a stand-in Cloud and storage.

Two real HTTP servers, so what is proven is what goes over the wire: which
requests carry the key, that a picture's bytes are fetched without it, and that
a run is followed to its end. The routes are in ``test_workflows_api.py``.
"""

import contextlib
import hashlib
import io
import json
import os
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from PIL import Image

from pixlstash.resources import comfyui_tenant
from pixlstash.services import (
    comfy_cloud,
    comfy_cloud_uploads,
    comfyui_connections,
    comfyui_recipe_service,
    comfyui_service,
    comfyui_templates,
    prompt_llm,
)
from pixlstash.studio_figures import shoot

KEY = "test-comfy-cloud-key"
PICTURE = b"\x89PNG stand-in"
GRAPH = {
    "1": {"class_type": "LoadImage", "inputs": {"image": "input.png"}},
    "9": {"class_type": "SaveImage", "inputs": {"images": ["1", 0]}},
}


class _Server:
    """A server that answers from a table and keeps what it was asked."""

    def __init__(self, answers: dict) -> None:
        self.answers = answers
        self.asked: list[SimpleNamespace] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                size = int(self.headers.get("Content-Length") or 0)
                asked = SimpleNamespace(
                    method=self.command,
                    path=self.path,
                    headers={k.lower(): v for k, v in self.headers.items()},
                    body=self.rfile.read(size),
                )
                outer.asked.append(asked)
                answer = outer.answers.get((self.command, self.path), (404, {}))
                if isinstance(answer, list):
                    # One answer per ask, the last one from then on.
                    answer = answer.pop(0) if len(answer) > 1 else answer[0]
                if answer is None:
                    return  # The connection closes without a word.
                status, body = answer[:2]
                headers = answer[2] if len(answer) > 2 else {}
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = _answer

            def log_message(self, *_args):
                """Quiet."""

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self._httpd.server_port}"
        threading.Thread(
            target=self._httpd.serve_forever, args=(0.01,), daemon=True
        ).start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    """A connected Comfy Cloud, and its storage host beside it."""
    storage = _Server({("GET", "/signed?sig=1"): (200, PICTURE)})
    server = _Server({("GET", "/api/user"): (200, {"id": "u"})})
    monkeypatch.setattr(comfy_cloud, "ORIGIN", server.origin)
    monkeypatch.setattr(comfy_cloud, "URL", f"{server.origin}/")
    monkeypatch.setattr(comfy_cloud, "POLL_S", 0.01)
    monkeypatch.setattr(comfy_cloud, "_unknown_states", {})
    monkeypatch.setattr(comfy_cloud, "_stop_asked", set())
    monkeypatch.setattr(comfy_cloud, "_own_models_by_key", {})
    monkeypatch.setattr(comfy_cloud, "_key_path", None)
    comfy_cloud.keep_key_in(str(tmp_path))
    comfy_cloud.store_key(KEY)
    server.storage = storage
    yield server
    server.close()
    storage.close()


def _job(status, **fields):
    return (200, {"id": "job-1", "status": status, "outputs": [], **fields})


def _output(asset="asset-1", node="9", kind="image", name="ComfyUI_1_.png"):
    return {"node_id": node, "name": name, "type": kind, "id": asset}


# ── The address ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://cloud.comfy.org", True),
        ("https://cloud.comfy.org/", True),
        ("HTTPS://Cloud.Comfy.Org:443/", True),
        ("http://cloud.comfy.org/", False),
        ("https://cloud.comfy.org:8443/", False),
        ("https://cloud.comfy.org.example.com/", False),
        ("https://user@cloud.comfy.org/", False),
        ("https://cloud.comfy.org/elsewhere", False),
        ("https://example.com/cloud.comfy.org", False),
        ("https://cloud.comfy.org:port/", False),
        ("http://127.0.0.1:8188/", False),
        ("", False),
        (None, False),
    ],
)
def test_only_comfy_clouds_own_address_is_comfy_cloud(url, expected):
    assert comfy_cloud.is_cloud(url) is expected


# ── The key ──────────────────────────────────────────────────────────────────


def test_the_key_is_kept_for_this_account_only_and_goes_when_forgotten(cloud, tmp_path):
    path = tmp_path / comfy_cloud.KEY_FILENAME
    assert comfy_cloud.read_key() == KEY
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    comfy_cloud.store_key("test-another-key")
    assert comfy_cloud.read_key() == "test-another-key"
    assert [p.name for p in tmp_path.iterdir()] == [comfy_cloud.KEY_FILENAME]
    comfy_cloud.forget_key()
    assert comfy_cloud.read_key() is None
    assert not path.exists()
    comfy_cloud.forget_key()


def test_a_store_that_fails_keeps_the_old_key_and_leaves_no_new_one(
    cloud, tmp_path, monkeypatch
):
    def in_use(*_args):
        raise PermissionError(13, "in use")

    with monkeypatch.context() as patched:
        patched.setattr(comfy_cloud.os, "replace", in_use)
        with pytest.raises(PermissionError):
            comfy_cloud.store_key("test-another-key")
    assert [p.name for p in tmp_path.iterdir()] == [comfy_cloud.KEY_FILENAME]
    assert comfy_cloud.read_key() == KEY
    # One a killed process left behind goes with the key.
    (tmp_path / f"{comfy_cloud.KEY_FILENAME}.new").write_text("test-half-a-key")
    comfy_cloud.forget_key()
    assert list(tmp_path.iterdir()) == []


def test_a_key_file_that_holds_no_key_is_not_sent(cloud, tmp_path):
    (tmp_path / comfy_cloud.KEY_FILENAME).write_text("test-key\nX-Other: 1")
    assert comfy_cloud.read_key() is None


@pytest.mark.parametrize(
    "connections, kept",
    [
        ('[{"id": "a", "name": "PC", "url": "http://127.0.0.1:8188/"}]', False),
        ('[{"id": "c", "name": "Comfy Cloud", "url": "%s"}]', True),
        # Not known to be gone, so its key is left alone.
        ("not json", True),
        (None, False),
    ],
)
def test_start_up_deletes_a_key_no_connection_stands_for(cloud, connections, kept):
    listed = connections.replace("%s", comfy_cloud.URL) if connections else None
    user = SimpleNamespace(comfyui_url=None, comfyui_connections=listed)
    comfyui_connections.forget_unlisted_cloud_key(user)
    assert (comfy_cloud.read_key() == KEY) is kept


@pytest.mark.parametrize("status", [400, 401, 403, 500])
def test_an_answer_that_repeats_the_key_is_not_quoted(cloud, caplog, status):
    cloud.answers[("GET", "/api/user")] = (status, {"message": f"invalid key {KEY}"})
    with pytest.raises(comfy_cloud.CloudRefused) as refused:
        comfy_cloud.check_key(KEY)
    assert KEY not in str(refused.value) + caplog.text


def test_a_key_spelled_with_escapes_is_not_quoted(cloud, caplog):
    body = json.dumps({"message": f"invalid key {KEY}"}).replace("comfy", "c\\u006fmfy")
    assert KEY not in body
    cloud.answers[("GET", "/api/user")] = (401, body.encode())
    with pytest.raises(comfy_cloud.CloudRefused) as refused:
        comfy_cloud.check_key(KEY)
    assert KEY not in str(refused.value) + caplog.text


@pytest.mark.parametrize("field", ["message", "class_type", "node_id"])
def test_a_failed_runs_reason_never_repeats_the_key(cloud, field):
    error = {"message": "auth", "class_type": "KSampler", "node_id": "3"}
    cloud.answers[("GET", "/api/v2/jobs/job-1")] = _job(
        "failed", error={**error, field: f"auth {KEY}"}
    )
    history, _ = comfy_cloud.history("job-1")
    assert history["job-1"]["status"]["status_str"] == "error"
    assert KEY not in json.dumps(history)


def test_a_malformed_storage_address_is_a_502(cloud):
    cloud.answers[("GET", "/api/v2/assets/asset-1/content")] = (
        302,
        {},
        {"Location": "http://[bad"},
    )
    with pytest.raises(HTTPException) as refused:
        comfy_cloud.download("asset-1")
    assert refused.value.status_code == 502
    assert len(cloud.asked) == 1


def test_without_a_key_nothing_is_sent(cloud):
    comfy_cloud.forget_key()
    with pytest.raises(HTTPException) as refused:
        comfyui_service._submit_comfyui_prompt(cloud.origin, GRAPH)
    assert "not connected" in refused.value.detail
    assert cloud.asked == []


@pytest.mark.parametrize("key", ["", "short", "two words here", "line\nbreak-key"])
def test_what_cannot_be_a_key_is_not_sent(cloud, key):
    with pytest.raises(ValueError):
        comfy_cloud.check_key(key)
    assert cloud.asked == []


def test_a_refused_key_says_so_and_never_repeats_it(cloud, caplog):
    cloud.answers[("GET", "/api/user")] = (401, {"message": "bad credentials"})
    with pytest.raises(comfy_cloud.CloudRefused) as refused:
        comfy_cloud.check_key("test-wrong-key")
    assert refused.value.status == 401
    assert "did not accept the API key" in str(refused.value)
    assert "test-wrong-key" not in str(refused.value) + caplog.text


def test_a_redirect_from_cloud_is_not_followed_with_the_key(cloud):
    cloud.answers[("GET", "/api/user")] = (
        302,
        {},
        {"Location": f"{cloud.storage.origin}/signed?sig=1"},
    )
    with pytest.raises(comfy_cloud.CloudRefused):
        comfy_cloud.check_key(KEY)
    assert cloud.storage.asked == []


# ── A run ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "job_id", [None, "", "../jobs", "a b", f"{KEY} ", KEY, f"job-{KEY}"]
)
def test_a_run_or_picture_without_a_usable_id_is_refused(
    cloud, tmp_path, caplog, job_id
):
    """The run is billed, so it must not look as if it never started."""
    source = tmp_path / "me.png"
    source.write_bytes(PICTURE)
    cloud.answers[("POST", "/api/v2/assets")] = (201, {"id": job_id})
    cloud.answers[("POST", "/api/v2/jobs")] = (201, {"id": job_id})

    with pytest.raises(HTTPException) as picture:
        comfyui_service._upload_image_to_comfyui(cloud.origin, str(source))
    with pytest.raises(HTTPException) as run:
        comfyui_service._submit_comfyui_prompt(cloud.origin, GRAPH)

    assert picture.value.status_code == run.value.status_code == 502
    assert "started the run but did not name it" in run.value.detail
    assert "unusable id" in caplog.text
    assert KEY not in caplog.text + run.value.detail + picture.value.detail


def test_a_run_in_a_state_not_known_here_is_still_waited_for(cloud):
    """A newer Cloud's state is not an ending: the run is billed and goes on."""
    cloud.answers[("GET", "/api/v2/jobs/job-1")] = [
        *[_job("paused")] * 6,
        _job("succeeded", outputs=[_output("asset-1")]),
    ]
    images, _ = comfyui_service._wait_for_comfyui_outputs(
        cloud.origin, "job-1", ["9"], timeout_s=0.0, poll_s=0.01
    )
    assert [image["subfolder"] for image in images] == ["asset-1"]


# What Cloud, or the way to it, answers for a while and then no more.
PASSING = [None, (503, {}), (429, {}), (200, b"<html>")]


@pytest.mark.parametrize("answer", PASSING)
def test_a_run_is_followed_through_an_outage(cloud, monkeypatch, answer):
    """It is paid for and goes on there, so it outlasts a ComfyUI's limit."""
    # Room for one of the two outages, so an answer in between must renew it.
    # Each is waited for three times (0.07 s): the queue check takes the first
    # answer of all and the first of the second outage.
    monkeypatch.setattr(comfy_cloud, "UNANSWERED_LIMIT_S", 0.08)
    cloud.answers[("GET", "/api/v2/jobs/job-1")] = [
        _job("running"),
        *[answer] * 3,
        _job("running"),
        *[answer] * 4,
        _job("succeeded", outputs=[_output("asset-1")]),
    ]
    images, _ = comfyui_service._wait_for_comfyui_outputs(
        cloud.origin, "job-1", ["9"], timeout_s=0.0, poll_s=0.01
    )
    assert [image["subfolder"] for image in images] == ["asset-1"]


def test_a_run_is_followed_when_cloud_refuses_every_second_question(cloud, monkeypatch):
    """Once it has refused one, the job is asked for once a pass, not twice."""
    monkeypatch.setattr(comfy_cloud, "UNANSWERED_LIMIT_S", 0.05)
    cloud.answers[("GET", "/api/v2/jobs/job-1")] = [
        *[_job("running"), (429, {}, {"Retry-After": "0"})] * 6,
        _job("succeeded", outputs=[_output("asset-1")]),
    ]
    images, _ = comfyui_service._wait_for_comfyui_outputs(
        cloud.origin, "job-1", ["9"], timeout_s=0.0, poll_s=0.01
    )
    assert [image["subfolder"] for image in images] == ["asset-1"]


@pytest.mark.parametrize(
    "answer, asks, said",
    [
        # 0.01 + 0.02 + 0.04 is past the limit, so the fourth is the last.
        ((503, {}), 4, "HTTP 503"),
        ((401, {}), 1, "did not accept the API key"),
    ],
)
def test_an_outage_without_an_end_is_given_up(cloud, monkeypatch, answer, asks, said):
    monkeypatch.setattr(comfy_cloud, "UNANSWERED_LIMIT_S", 0.05)
    monkeypatch.setattr(comfyui_service, "_comfyui_prompt_queued", lambda *_a: True)
    cloud.answers[("GET", "/api/v2/jobs/job-1")] = answer
    with pytest.raises(RuntimeError, match=f"{said}.*no longer says") as ended:
        comfyui_service._wait_for_comfyui_outputs(
            cloud.origin, "job-1", ["9"], timeout_s=0.0, poll_s=0.01
        )
    assert not isinstance(ended.value, comfyui_service.ComfyUIRunStopped)
    assert len(cloud.asked) == asks


def test_abort_ends_the_wait_in_an_outage(live):
    live.answers[("GET", "/api/v2/jobs/job-1")] = (503, {})
    live.answers[("POST", "/api/v2/jobs/job-1/cancel")] = (503, {})
    asked = threading.Timer(0.1, comfyui_service.cancel_runs, [["job-1"]])
    asked.start()
    with pytest.raises(comfyui_service.ComfyUIRunStopped, match="no longer says"):
        comfyui_service._wait_for_comfyui_outputs(
            live.origin, "job-1", ["9"], timeout_s=0.0, poll_s=0.01
        )
    asked.join()


def test_abort_ends_the_asking_for_a_picture(live, monkeypatch):
    """The owner stops it at the first pause: one more try, and it is stopped."""
    live.answers[("GET", "/api/v2/jobs/job-1")] = _job(
        "succeeded", outputs=[_output("asset-1")]
    )
    live.answers[("GET", "/api/v2/assets/asset-1/content")] = (503, {})
    live.answers[("POST", "/api/v2/jobs/job-1/cancel")] = (409, {})
    monkeypatch.setattr(comfy_cloud, "UNANSWERED_LIMIT_S", 0.05)
    monkeypatch.setattr(
        comfy_cloud,
        "time",
        SimpleNamespace(sleep=lambda _s: comfyui_service.cancel_runs(["job-1"])),
    )
    told = []
    server = SimpleNamespace(
        vault=SimpleNamespace(notify=lambda _event, payload: told.append(payload))
    )
    comfyui_service._process_comfyui_outputs(
        server, live.origin, "job-1", None, None, None
    )
    assert [payload["stopped"] for payload in told] == [True]
    assert comfyui_service.run_outcome("job-1")["stopped"]
    assert len([a for a in live.asked if a.path.endswith("/content")]) == 2


@pytest.mark.parametrize("asked_to_wait, pause", [("45", 45.0), ("900", 60.0)])
def test_cloud_is_left_alone_for_as_long_as_it_asks(
    cloud, monkeypatch, asked_to_wait, pause
):
    slept = []
    monkeypatch.setattr(comfy_cloud, "time", SimpleNamespace(sleep=slept.append))
    cloud.answers[("GET", "/api/v2/assets/asset-1/content")] = [
        (503, {}),
        (429, {}, {"Retry-After": asked_to_wait}),
        (503, {}, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}),
        (200, PICTURE),
    ]
    assert comfy_cloud.download("asset-1") == PICTURE
    assert slept == [0.01, pause, 0.04]


@pytest.mark.parametrize("status", ["timed_out", "", None, [], {"a": 1}])
def test_an_ending_not_known_here_is_not_waited_for_for_ever(
    cloud, monkeypatch, caplog, status
):
    monkeypatch.setattr(comfy_cloud, "UNKNOWN_STATE_LIMIT_S", 0.2)
    cloud.answers[("GET", "/api/v2/jobs/job-1")] = _job(status)
    with pytest.raises(RuntimeError, match="no longer says") as ended:
        comfyui_service._wait_for_comfyui_outputs(
            cloud.origin, "job-1", ["9"], timeout_s=0.0, poll_s=0.01
        )
    assert not isinstance(ended.value, comfyui_service.ComfyUIRunStopped)
    assert len(cloud.asked) > 4
    assert caplog.text.count("unknown state") == 1


@pytest.mark.parametrize("answer", [(200, {}), (409, {})])
def test_abort_ends_the_wait_for_a_run_in_a_state_not_known_here(
    live, monkeypatch, answer
):
    """And only for the run it names: the other one is still followed."""
    for job in ("job-1", "job-2"):
        live.answers[("GET", f"/api/v2/jobs/{job}")] = _job("paused")
    live.answers[("POST", "/api/v2/jobs/job-1/cancel")] = answer
    assert comfy_cloud.going("job-1")
    asked = threading.Timer(0.2, comfyui_service.cancel_runs, [["job-1"]])
    asked.start()
    with pytest.raises(comfyui_service.ComfyUIRunStopped):
        comfyui_service._wait_for_comfyui_outputs(
            live.origin, "job-1", ["9"], timeout_s=60.0, poll_s=0.01
        )
    asked.join()
    assert comfy_cloud.going("job-2")


@pytest.mark.parametrize("stopped", [False, True])
def test_a_job_cloud_no_longer_knows_ends_the_wait(live, stopped):
    live.answers[("GET", "/api/v2/jobs/job-1")] = (404, {})
    live.answers[("POST", "/api/v2/jobs/job-1/cancel")] = (404, {})
    if stopped:
        comfyui_service.cancel_runs(["job-1"])
    with pytest.raises(RuntimeError, match="no longer says") as ended:
        comfyui_service._wait_for_comfyui_outputs(
            live.origin, "job-1", ["9"], timeout_s=0.1, poll_s=0.01
        )
    assert isinstance(ended.value, comfyui_service.ComfyUIRunStopped) is stopped


def _hurry(monkeypatch):
    """A clock for the wait that its own pauses move."""
    now = [0.0]
    monkeypatch.setattr(
        comfyui_service,
        "time",
        SimpleNamespace(
            time=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)
        ),
    )


@pytest.mark.parametrize("answer", [(404, {}), _job("timed_out")])
def test_a_figure_shoot_gives_up_on_a_run_cloud_has_lost(cloud, monkeypatch, answer):
    monkeypatch.setattr(comfy_cloud, "UNKNOWN_STATE_LIMIT_S", 0.0)
    _hurry(monkeypatch)
    cloud.answers[("POST", "/api/v2/jobs")] = _job("queued")
    cloud.answers[("GET", "/api/v2/jobs/job-1")] = answer
    with pytest.raises(RuntimeError, match="no longer says"):
        shoot._run_graph(cloud.origin, GRAPH, "render")


def test_a_figure_shoot_is_followed_through_an_outage(cloud, monkeypatch):
    _hurry(monkeypatch)
    cloud.answers[("POST", "/api/v2/jobs")] = _job("queued")
    cloud.answers[("GET", "/api/v2/jobs/job-1")] = [
        _job("running"),
        *[(503, {})] * 4,
        _job("succeeded", outputs=[_output("asset-1")]),
    ]
    png = io.BytesIO()
    Image.new("RGB", (4, 3)).save(png, format="PNG")
    cloud.answers[("GET", "/api/v2/assets/asset-1/content")] = (200, png.getvalue())
    assert shoot._run_graph(cloud.origin, GRAPH, "render").size == (4, 3)


@pytest.mark.parametrize("status", sorted(comfy_cloud._JOB_ENDED))
def test_an_ended_job_is_not_going(cloud, status):
    cloud.answers[("GET", "/api/v2/jobs/job-1")] = _job(status)
    assert comfy_cloud.going("job-1") is False


def test_a_file_or_a_state_with_the_key_in_it_is_not_repeated(cloud, caplog):
    cloud.answers[("GET", "/api/v2/jobs/job-1")] = _job(f"new-{KEY}")
    assert comfy_cloud.history("job-1")[0] == {}
    assert "unknown state" in caplog.text
    asked = len(cloud.asked)
    with pytest.raises(HTTPException) as refused:
        comfy_cloud.download(f"asset-{KEY}")
    assert refused.value.status_code == 404
    assert len(cloud.asked) == asked
    assert KEY not in caplog.text


def test_a_run_uploads_submits_waits_and_collects(cloud, tmp_path):
    source = tmp_path / "me.png"
    source.write_bytes(PICTURE)
    cloud.answers.update(
        {
            ("POST", "/api/v2/assets"): (201, {"id": "input-1"}),
            ("POST", "/api/v2/jobs"): _job("queued"),
            ("GET", "/api/v2/jobs/job-1"): [
                _job("queued"),
                # Half way: a file is there already, and is not all of them.
                _job("running", progress={"value": 0.5}, outputs=[_output("early")]),
                _job(
                    "succeeded",
                    outputs=[
                        _output("asset-1"),
                        _output("notes", kind="text", name="notes.txt"),
                    ],
                ),
            ],
            ("GET", "/api/v2/assets/asset-1/content"): (
                302,
                {},
                {"Location": f"{cloud.storage.origin}/signed?sig=1"},
            ),
        }
    )

    name = comfyui_service._upload_image_to_comfyui(cloud.origin, str(source))
    graph = json.loads(json.dumps(GRAPH))
    graph["1"]["inputs"]["image"] = name
    submitted = comfyui_service._submit_comfyui_prompt(
        cloud.origin, {**graph, "pixlstash_output_nodes": ["9"]}
    )
    assert submitted == {"prompt_id": "job-1"}
    images, own = comfyui_service._wait_for_comfyui_outputs(
        cloud.origin, "job-1", ["9"], poll_s=0.01
    )
    assert own is None
    assert [i["subfolder"] for i in images] == ["asset-1"]
    assert comfyui_service._download_comfyui_image(cloud.origin, images[0]) == (
        PICTURE,
        ".png",
    )

    upload = next(a for a in cloud.asked if a.path == "/api/v2/assets")
    # Cloud reads nothing after the file.
    assert (
        upload.body.index(b'name="content_type"')
        < upload.body.index(b'name="file_path"')
        < upload.body.index(b'name="file"')
    )
    sent = next(a for a in cloud.asked if a.path == "/api/v2/jobs")
    assert json.loads(sent.body) == {
        "workflow": {
            "1": {
                "class_type": "LoadImage",
                "inputs": {
                    "image": {"__type": "core/ASSET", "info": {"id": "input-1"}}
                },
            },
            "9": GRAPH["9"],
        }
    }
    assert all(a.headers["authorization"] == f"Bearer {KEY}" for a in cloud.asked)
    assert all(KEY not in a.path for a in cloud.asked)
    # The storage host is somebody else's: it is never handed the key.
    [fetched] = cloud.storage.asked
    assert KEY not in json.dumps(fetched.headers)
    assert "authorization" not in fetched.headers


def test_a_netrc_entry_takes_the_keys_place_nowhere(cloud, tmp_path, monkeypatch):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login me password dummy-password\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    cloud.answers[("GET", "/api/v2/jobs/job-1")] = _job("running")
    assert comfy_cloud.going("job-1")
    assert cloud.asked[-1].headers["authorization"] == f"Bearer {KEY}"
    cloud.answers[("GET", "/api/v2/assets/asset-1/content")] = (
        302,
        {},
        {"Location": f"{cloud.storage.origin}/signed?sig=1"},
    )
    comfy_cloud.download("asset-1")
    assert "authorization" not in cloud.storage.asked[-1].headers


@pytest.mark.parametrize(
    "job, stopped, said",
    [
        (_job("canceled"), True, ""),
        (
            _job(
                "failed",
                error={"message": "Out of memory", "class_type": "KSampler"},
            ),
            False,
            "Out of memory",
        ),
        (_job("expired"), False, "gave the run up"),
    ],
)
def test_a_run_that_ends_badly_says_how(cloud, job, stopped, said):
    cloud.answers[("GET", "/api/v2/jobs/job-1")] = job
    with pytest.raises(RuntimeError) as ended:
        comfyui_service._wait_for_comfyui_outputs(
            cloud.origin, "job-1", ["9"], poll_s=0.01
        )
    assert isinstance(ended.value, comfyui_service.ComfyUIRunStopped) is stopped
    assert said in str(ended.value)


def test_no_credits_is_said_in_words(cloud):
    cloud.answers[("POST", "/api/v2/jobs")] = (
        402,
        {"error": {"code": "insufficient_credits", "message": "Top up"}},
    )
    with pytest.raises(HTTPException) as refused:
        comfyui_service._submit_comfyui_prompt(cloud.origin, GRAPH)
    assert refused.value.detail == (
        "The Comfy Cloud account has no credits left: Top up"
    )


@pytest.fixture
def live(cloud):
    """A run in flight on Cloud and one on a ComfyUI of the owner's."""
    comfyui_service.follow_run("job-1", cloud.origin, label="Mine")
    assert cloud.origin not in comfyui_service._listening, "it opened a socket"
    with comfyui_service._run_outcomes_lock:
        comfyui_service._live_runs["elsewhere"] = {
            **comfyui_service._live_runs["job-1"],
            "prompt_id": "elsewhere",
            "base_url": "http://127.0.0.1:1",
        }
    yield cloud
    with comfyui_service._run_outcomes_lock:
        comfyui_service._live_runs.pop("job-1", None)
        comfyui_service._live_runs.pop("elsewhere", None)
        comfyui_service._run_outcomes.pop("job-1", None)


def test_a_poll_says_how_far_the_run_is(live):
    live.answers[("GET", "/api/v2/jobs/job-1")] = _job(
        "running", progress={"value": 0.42}
    )
    assert comfyui_service._fetch_comfyui_history(live.origin, "job-1") == {}
    [run] = [r for r in comfyui_service.live_runs(None) if r["prompt_id"] == "job-1"]
    assert (run["status"], run["percent"]) == ("running", 42.0)


def test_abort_stops_pixlstashs_own_jobs_there_and_nothing_else(live):
    live.answers[("POST", "/api/v2/jobs/job-1/cancel")] = _job("canceling")
    answer = comfyui_service._comfyui_abort(live.origin)
    assert answer["interrupted"] is True
    # Never `/api/interrupt`, which stops all the account runs.
    assert [a.path for a in live.asked] == ["/api/v2/jobs/job-1/cancel"]


@pytest.mark.parametrize("ended", ["completed", "failed", "running"])
def test_abort_counts_only_a_run_that_finished_meanwhile(live, monkeypatch, ended):
    """A failed one may only have been given up on, and still cost credits."""

    def cancel(prompt_id):
        comfyui_service.record_run_outcome(prompt_id, ended)
        return False

    monkeypatch.setattr(comfy_cloud, "cancel", cancel)
    answer = comfyui_service._comfyui_abort(live.origin)
    assert answer["interrupted"] is (ended == "completed")


def test_a_cancel_cloud_refuses_is_not_counted(live):
    live.answers[("POST", "/api/v2/jobs/job-1/cancel")] = (500, {})
    assert comfyui_service.cancel_runs(["job-1"]) == 0


@pytest.mark.parametrize("asset", ["", "../user", "a/b", "a?b"])
def test_only_an_asset_id_is_fetched(cloud, asset):
    with pytest.raises(HTTPException) as refused:
        comfy_cloud.download(asset)
    assert refused.value.status_code == 404
    assert cloud.asked == []


def _signed(cloud, sig):
    return (302, {}, {"Location": f"{cloud.storage.origin}/signed?sig={sig}"})


@pytest.mark.parametrize("answer", [None, (503, {}), (429, {})])
def test_a_picture_not_handed_over_is_asked_for_again(cloud, answer):
    content = ("GET", "/api/v2/assets/asset-1/content")
    # Cloud fails first, then its storage: a new address is asked for.
    cloud.answers[content] = [answer, _signed(cloud, "old"), _signed(cloud, "1")]
    cloud.storage.answers[("GET", "/signed?sig=old")] = answer
    assert comfy_cloud.download("asset-1") == PICTURE
    assert len(cloud.asked) == 3
    assert [asked.path for asked in cloud.storage.asked] == [
        "/signed?sig=old",
        "/signed?sig=1",
    ]


@pytest.mark.parametrize("answer", [(404, {}), (403, {}), (503, {})])
def test_a_picture_cloud_will_not_hand_over_is_given_up(cloud, monkeypatch, answer):
    monkeypatch.setattr(comfy_cloud, "UNANSWERED_LIMIT_S", 0.05)
    cloud.answers[("GET", "/api/v2/assets/asset-1/content")] = answer
    entry = {"filename": "a.png", "subfolder": "asset-1", "type": "output"}
    with pytest.raises(HTTPException, match="run itself is finished"):
        comfyui_service._download_comfyui_image(cloud.origin, entry)
    assert len(cloud.asked) == (4 if answer[0] == 503 else 1)

    cloud.asked.clear()
    with pytest.raises(HTTPException):
        comfyui_service._download_comfyui_image(cloud.origin, entry, timeout_s=0)
    assert len(cloud.asked) == 1


@pytest.mark.parametrize(
    "answer, may_have_started",
    [
        (None, True),
        ((502, {}), True),
        ((200, b"<html>"), True),
        ((402, {}), False),
        ((429, {}), False),
        ("unreachable", False),
    ],
)
def test_a_run_cloud_did_not_confirm_may_have_started(cloud, answer, may_have_started):
    """It is never sent again: it would be paid for twice."""
    cloud.answers[("POST", "/api/v2/jobs")] = answer
    if answer == "unreachable":
        cloud.close()
    with pytest.raises(HTTPException) as refused:
        comfyui_service._submit_comfyui_prompt(cloud.origin, GRAPH)
    assert ("may have started" in refused.value.detail) is may_have_started
    assert len(cloud.asked) == (0 if answer == "unreachable" else 1)


def test_a_picture_is_not_fetched_from_an_address_that_is_not_https(cloud, monkeypatch):
    monkeypatch.setattr(comfy_cloud, "ORIGIN", "https://cloud.comfy.org")
    monkeypatch.setattr(
        comfy_cloud,
        "_call",
        lambda *_a, **_k: SimpleNamespace(
            status_code=302,
            headers={"Location": f"{cloud.storage.origin}/signed?sig=1"},
        ),
    )
    with pytest.raises(HTTPException) as refused:
        comfy_cloud.download("asset-1")
    assert refused.value.status_code == 502
    assert cloud.storage.asked == []


# ── What else asks a ComfyUI ─────────────────────────────────────────────────


def test_the_other_readers_know_comfy_cloud(cloud):
    cloud.answers[("GET", "/api/object_info")] = (200, {"KSampler": {}})
    assert comfyui_recipe_service.fetch_object_info(cloud.origin) == {"KSampler": {}}
    assert cloud.asked[-1].headers["x-api-key"] == KEY
    assert comfyui_service.probe_comfyui(cloud.origin)["reachable"] is True
    cloud.asked.clear()

    assert comfyui_service.comfyui_can_open_workflows(cloud.origin) is False
    assert comfyui_service.comfyui_shelf_loader_current(cloud.origin) is False
    with pytest.raises(prompt_llm.PromptLlmUnavailable):
        prompt_llm.embellish(cloud.origin, {}, "a cat")
    # Nothing of Cloud's is on a card here, so no memory is asked about.
    watched = comfyui_tenant.probe("test-client", "http://127.0.0.1:1")
    assert comfyui_tenant.probe("test-client", cloud.origin) is watched
    assert watched.base_url is None
    assert watched.device() is None
    assert cloud.asked == []


def test_clouds_own_templates_are_listed_without_the_key(cloud, monkeypatch):
    """It serves them to anyone, those for a ComfyUI of one's own among them."""
    comfyui_templates.forget_listings()
    entry = {"title": "T", "mediaType": "image", "mediaSubtype": "webp"}
    cloud.answers[("GET", "/templates/index.json")] = (
        200,
        [
            {
                "moduleName": "default",
                "title": "Image",
                "templates": [
                    entry | {"name": "both"},
                    entry | {"name": "here", "includeOnDistributions": ["local"]},
                    entry | {"name": "there", "includeOnDistributions": ["cloud"]},
                    entry | {"name": "odd", "includeOnDistributions": 5},
                ],
            }
        ],
    )
    listing = comfyui_templates.read_listing(cloud.origin)
    assert [t.name for t in listing.templates] == ["both", "there", "odd"]
    assert not any("x-api-key" in asked.headers for asked in cloud.asked)
    comfyui_templates.forget_listings()


@pytest.mark.parametrize("status", [200, 500])
def test_requests_at_once_share_one_read_of_the_templates(cloud, status):
    """The tab asks for the list and each picture together."""
    comfyui_templates.forget_listings()
    path = "/templates/index.json"
    cloud.answers[("GET", path)] = (status, [])
    read = comfyui_templates._read_listing
    started = threading.Barrier(6)

    def slow(*args):
        time.sleep(0.2)
        return read(*args)

    def ask(_):
        started.wait()
        try:
            return comfyui_templates.read_listing(cloud.origin, refresh=True)
        except comfyui_templates.TemplatesUnavailable as exc:
            return str(exc)

    with pytest.MonkeyPatch.context() as patch, ThreadPoolExecutor(6) as pool:
        patch.setattr(comfyui_templates, "_read_listing", slow)
        answers = list(pool.map(ask, range(6)))
    assert len([asked for asked in cloud.asked if asked.path == path]) == 1
    assert len({id(a) if status == 200 else a for a in answers}) == 1
    # A later refresh reads again.
    with contextlib.suppress(comfyui_templates.TemplatesUnavailable):
        comfyui_templates.read_listing(cloud.origin, refresh=True)
    assert len([asked for asked in cloud.asked if asked.path == path]) == 2
    comfyui_templates.forget_listings()


def test_a_workflow_is_saved_on_the_account_and_read_back(cloud):
    path = "/api/userdata/workflows%2FPixlStash-1%2FMy%20flow.json"
    cloud.answers[("POST", f"{path}?overwrite=true")] = (200, {"path": "x"})
    cloud.answers[("GET", path)] = (200, {"nodes": []})
    comfy_cloud.save_workflow("PixlStash-1", "My flow", {"nodes": []})
    assert json.loads(cloud.asked[-1].body) == {"nodes": []}
    assert cloud.asked[-1].headers["x-api-key"] == KEY
    assert comfy_cloud.read_workflow("PixlStash-1", "My flow") == {"nodes": []}
    assert comfy_cloud.read_workflow("PixlStash-1", "Gone") is None


class _Closing:
    def __init__(self, raw):
        self.raw = raw

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None


def test_a_workflow_too_large_is_not_read_back(cloud, monkeypatch):
    monkeypatch.setattr(comfy_cloud, "MAX_WORKFLOW_BYTES", 5)
    path = "/api/userdata/workflows%2Ff%2Fbig.json"
    cloud.answers[("GET", path)] = (200, {"nodes": []})
    with pytest.raises(comfy_cloud.CloudRefused, match="too large"):
        comfy_cloud.read_workflow("f", "big")
    asked = len(cloud.asked)
    with pytest.raises(comfy_cloud.CloudRefused, match="too large"):
        comfy_cloud.save_workflow("f", "big", {"nodes": []})
    assert len(cloud.asked) == asked


def test_a_workflow_with_the_key_in_it_is_not_read_back(cloud, caplog):
    path = "/api/userdata/workflows%2Ff%2Fx.json"
    escaped = f"\\u{ord(KEY[0]):04x}{KEY[1:]}"
    spelled = json.dumps({"nodes": [{"type": KEY}]}).replace(KEY, escaped)
    assert KEY not in spelled
    for body in ({"nodes": [{"type": KEY}]}, spelled.encode()):
        cloud.answers[("GET", path)] = (200, body)
        with pytest.raises(comfy_cloud.WorkflowRefused) as refused:
            comfy_cloud.read_workflow("f", "x")
        assert KEY not in str(refused.value) + caplog.text


@pytest.mark.parametrize("body", [b"no json", b"[" * 200_000])
def test_a_workflow_that_is_no_document_is_there_all_the_same(cloud, body):
    """Refused as one that still opens, not as a Cloud that does not answer."""
    path = "/api/userdata/workflows%2Ff%2Fx.json"
    cloud.answers[("GET", path)] = (200, body)
    with pytest.raises(comfy_cloud.WorkflowRefused):
        comfy_cloud.read_workflow("f", "x")


def test_a_workflow_sent_too_slowly_is_given_up(cloud, monkeypatch):
    """However long it says it is, and with bytes still trickling in."""
    pieces = iter([b"{"] * 100)

    class Raw:
        def read1(self, *_args, **_kwargs):
            time.sleep(0.02)
            return next(pieces)

    monkeypatch.setattr(comfy_cloud, "READ_WORKFLOW_S", 0.1)
    monkeypatch.setattr(comfy_cloud, "_call", lambda *_a, **_k: _Closing(Raw()))
    with pytest.raises(comfy_cloud.CloudRefused, match="too slow"):
        comfy_cloud.read_workflow("f", "x")
    assert len(list(pieces)) > 50


@pytest.mark.parametrize("tier", [["pro"], {"a": 1}, 5, None])
def test_an_odd_plan_is_a_plan_not_known(cloud, tier):
    cloud.answers[("GET", "/api/billing/status")] = (200, {"subscription_tier": tier})
    assert comfy_cloud.own_models_allowed() is None


# ── The connection list ──────────────────────────────────────────────────────


def _owner(url="http://127.0.0.1:8188/"):
    return SimpleNamespace(comfyui_url=url, comfyui_connections=None)


def test_connecting_lists_cloud_once_and_runs_go_there():
    user = _owner()
    first = comfyui_connections.add_cloud(user)
    assert comfyui_connections.add_cloud(user)["id"] == first["id"]
    assert [e["name"] for e in comfyui_connections.read(user)] == [
        "This PC",
        "Comfy Cloud",
    ]
    assert comfyui_connections.current_id(user) == first["id"]


def test_cloud_is_never_moved_to_another_address_nor_another_to_it():
    user = _owner()
    entry = comfyui_connections.add_cloud(user)
    with pytest.raises(ValueError):
        comfyui_connections.set_address(user, entry["id"], "http://192.0.2.20:8188/")
    with pytest.raises(ValueError):
        comfyui_connections.set_address(user, "saved", "https://cloud.comfy.org:443/")
    comfyui_connections.set_url(user, "http://192.0.2.20:8188/")
    assert [e["url"] for e in comfyui_connections.read(user)] == [
        "http://127.0.0.1:8188/",
        comfy_cloud.URL,
        "http://192.0.2.20:8188/",
    ]


def test_cloud_is_not_added_without_its_key():
    user = _owner()
    with pytest.raises(ValueError):
        comfyui_connections.set_url(user, comfy_cloud.URL)
    assert user.comfyui_url == "http://127.0.0.1:8188/"


# ── The owner's own models ───────────────────────────────────────────────────

_OWN = (
    "/api/assets?include_tags=models&workspace_library=true&include_public=false"
    f"&limit={comfy_cloud.MODELS_PER_PAGE}&offset="
)
LORA = b"stand-in safetensors " * 5000
LORA_SHA = hashlib.sha256(LORA).hexdigest()


def test_the_accounts_own_models_count_as_there(cloud):
    """Cloud's node list never names them. Both ways a loader lists files, more
    than one page, and each model only in the loaders of its folder."""
    cloud.answers[("GET", "/api/object_info")] = (
        200,
        {
            "LoraLoader": {"input": {"required": {"lora_name": [["a.safetensors"]]}}},
            "CheckpointLoaderSimple": {
                "input": {"required": {"ckpt_name": ["COMBO", {"options": ["c"]}]}}
            },
        },
    )
    cloud.answers[("GET", f"{_OWN}0")] = (
        200,
        {
            "assets": [{"name": "mine.safetensors", "tags": ["models", "loras"]}],
            "has_more": True,
        },
    )
    cloud.answers[("GET", f"{_OWN}1")] = (
        200,
        {
            "assets": [
                {
                    "name": "x",
                    "loader_path": "sub/ckpt.safetensors",
                    "tags": ["models", "checkpoints"],
                }
            ]
        },
    )
    info = comfyui_recipe_service.fetch_object_info(cloud.origin)
    assert info["LoraLoader"]["input"]["required"]["lora_name"] == [
        ["a.safetensors", "mine.safetensors"]
    ]
    assert info["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][1] == {
        "options": ["c", "sub/ckpt.safetensors"]
    }


def test_a_cloud_that_cannot_list_the_owners_models_is_not_read_as_none(cloud):
    cloud.answers[("GET", "/api/object_info")] = (200, {"KSampler": {}})
    cloud.answers[("GET", f"{_OWN}0")] = (500, {})
    with pytest.raises(RuntimeError):
        comfyui_recipe_service.fetch_object_info(cloud.origin)


@pytest.fixture
def lora(cloud, tmp_path, monkeypatch):
    """A shelf LoRA, and a Cloud that takes it in on the second ask."""
    path = tmp_path / "mine.safetensors"
    path.write_bytes(LORA)
    monkeypatch.setattr(
        comfy_cloud_uploads, "_shelf_file", lambda _hub, _sha: (str(path), path.name)
    )
    monkeypatch.setattr(comfy_cloud_uploads, "_uploads", {})
    cloud.answers[("POST", "/api/assets/uploads")] = (
        200,
        {
            "upload_id": "up-1",
            "upload_url": f"{cloud.storage.origin}/put?sig=1",
            "method": "PUT",
            "headers": {"X-Goog-Test": "yes"},
        },
    )
    cloud.storage.answers[("PUT", "/put?sig=1")] = (200, {})
    cloud.answers[("POST", "/api/assets/uploads/up-1/complete")] = (
        202,
        {"task_id": "t-1"},
    )
    cloud.answers[("GET", "/api/tasks/t-1")] = [
        (200, {"status": "running"}),
        (503, {}),
        (200, {"status": "completed", "result": {"success": True}}),
    ]
    return path


def _ended(upload):
    """The entry once its thread is through, which a cancel does not wait for."""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        now = next(
            u for u in comfy_cloud_uploads.live_uploads() if u["id"] == upload["id"]
        )
        if now["status"] != "running" and not any(
            t.name.endswith(upload["id"][:8]) for t in threading.enumerate()
        ):
            return now
        time.sleep(0.01)
    raise AssertionError(f"still running: {now}")


def _asked(server, path):
    return [a for a in server.asked if a.path == path]


def test_a_shelf_lora_is_sent_to_the_owners_cloud_models(cloud, lora):
    arrived = []
    upload = comfy_cloud_uploads.start_upload(
        None, LORA_SHA.upper(), on_arrived=lambda: arrived.append(1)
    )
    ended = _ended(upload)
    assert ended["status"] == "done", ended
    assert ended["percent"] == 100
    assert arrived == [1]
    # Neither the path on this computer nor anything kept for the thread.
    assert str(lora.parent) not in json.dumps(ended)

    [start] = _asked(cloud, "/api/assets/uploads")
    assert start.headers["x-api-key"] == KEY
    assert json.loads(start.body) == {
        "filename": "mine.safetensors",
        "size_bytes": len(LORA),
        "tags": ["models", "loras"],
        "resumable": False,
    }
    [put] = _asked(cloud.storage, "/put?sig=1")
    assert put.body == LORA
    assert put.headers["x-goog-test"] == "yes"
    # The storage host never sees the key.
    assert KEY not in json.dumps(put.headers)
    assert _asked(cloud, "/api/assets/uploads/up-1/complete")


def test_a_file_that_is_not_the_shelfs_any_more_is_not_added(cloud, lora):
    """None of it leaves the computer."""
    lora.write_bytes(LORA[:-1] + b"!")
    ended = _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))
    assert ended["status"] == "failed"
    assert "changed" in ended["error"]
    # Only which plan it has was asked.
    assert [a.path for a in cloud.asked] == ["/api/billing/status"]
    assert not cloud.storage.asked


def test_a_file_written_to_as_it_is_sent_is_not_added(cloud, lora, monkeypatch):
    real = comfy_cloud.send_model

    def rewritten(*args):
        lora.write_bytes(b"!" * len(LORA))
        return real(*args)

    monkeypatch.setattr(comfy_cloud, "send_model", rewritten)
    ended = _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))
    assert ended["status"] == "failed" and "changed" in ended["error"]
    assert not _asked(cloud, "/api/assets/uploads/up-1/complete")


def test_a_file_that_cannot_be_opened_is_told_without_its_path(cloud, lora):
    lora.unlink()
    lora.mkdir()
    ended = _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))
    assert ended["status"] == "failed" and ended["error"]
    assert str(lora.parent) not in ended["error"]


@pytest.mark.parametrize(
    "relpath, sent", [("a.safetensors", 1), ("../b.safetensors", 0)]
)
def test_only_a_file_inside_its_model_folder_is_the_shelfs(
    tmp_path, monkeypatch, relpath, sent
):
    folder = tmp_path / "models"
    folder.mkdir()
    (folder / relpath).write_bytes(LORA)
    row = {"id": 1, "file_kind": "adapter", "filename": "a.safetensors"}
    row["file_size"] = len(LORA)
    copy = {"folder_path": str(folder), "relpath": relpath, "state": "present"}
    monkeypatch.setattr(comfy_cloud_uploads, "fetch_model_by_hash", lambda *_a: row)
    monkeypatch.setattr(comfy_cloud_uploads, "fetch_locations", lambda *_a: {1: [copy]})
    if sent:
        assert comfy_cloud_uploads._shelf_file(None, LORA_SHA)[1] == "a.safetensors"
    else:
        with pytest.raises(comfy_cloud_uploads.UploadRefused, match="outside"):
            comfy_cloud_uploads._shelf_file(None, LORA_SHA)
    # Nor one the shelf has not told is a LoRA.
    row["file_kind"] = "unknown"
    with pytest.raises(comfy_cloud_uploads.UploadRefused, match="not recognised"):
        comfy_cloud_uploads._shelf_file(None, LORA_SHA)


@pytest.mark.parametrize("after", ["send_model", "take_in_model"])
@pytest.mark.parametrize("now", [None, "test-another-account"])
def test_an_upload_ends_with_the_key_it_started_with(
    cloud, lora, monkeypatch, after, now
):
    """Disconnected or another account, before the bytes go or once they went."""
    real = getattr(comfy_cloud, after)

    def changed(*args):
        comfy_cloud.store_key(now) if now else comfy_cloud.forget_key()
        with comfy_cloud.changing:
            comfy_cloud_uploads.stop_uploads(now)
        # At once, whatever its thread waits for.
        [upload] = comfy_cloud_uploads.live_uploads()
        assert upload["status"] == "failed" and "disconnected" in upload["error"]
        return real(*args)

    monkeypatch.setattr(comfy_cloud, after, changed)
    ended = _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))
    assert ended["status"] == "failed" and "disconnected" in ended["error"]
    if after == "send_model":
        assert not any(a.body for a in cloud.storage.asked)
    else:
        # The whole file is there: Cloud is not told to add it.
        assert "may still" in ended["error"]
        assert not _asked(cloud, "/api/assets/uploads/up-1/complete")
    # No request went out with the other account's key.
    assert {a.headers["x-api-key"] for a in cloud.asked} <= {KEY}


def test_a_file_gone_before_the_upload_starts_is_refused(cloud, lora, monkeypatch):
    gone = str(lora) + ".gone"
    monkeypatch.setattr(
        comfy_cloud_uploads, "_shelf_file", lambda *_args: (gone, "x.safetensors")
    )
    with pytest.raises(comfy_cloud_uploads.UploadRefused, match="cannot open") as why:
        comfy_cloud_uploads.start_upload(None, LORA_SHA)
    assert why.value.status_code == 409
    assert comfy_cloud_uploads.live_uploads() == []


def test_an_upload_goes_on_when_the_same_key_is_stored_again(cloud, lora, monkeypatch):
    real = comfy_cloud.send_model
    monkeypatch.setattr(
        comfy_cloud,
        "send_model",
        lambda *args: comfy_cloud_uploads.stop_uploads(KEY) or real(*args),
    )
    assert _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))["status"] == "done"


def test_a_file_cloud_never_adds_is_not_waited_for_for_ever(cloud, lora, monkeypatch):
    cloud.answers[("GET", "/api/tasks/t-1")] = (200, {"status": "running"})
    monkeypatch.setattr(comfy_cloud, "TASK_LIMIT_S", 0.2)
    ended = _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))
    assert ended["status"] == "failed" and "may still" in ended["error"]


def test_a_cancel_while_cloud_adds_the_file_says_it_may_still(cloud, lora, monkeypatch):
    real = comfy_cloud.take_in_model

    def cancelled(*args):
        [running] = comfy_cloud_uploads.live_uploads()
        assert comfy_cloud_uploads.cancel_upload(running["id"])
        return real(*args)

    monkeypatch.setattr(comfy_cloud, "take_in_model", cancelled)
    ended = _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))
    assert ended["status"] == "failed" and "may still" in ended["error"]


@pytest.mark.parametrize("limit", [("MAX_MODEL_PAGES", 3), ("OWN_MODELS_S", -1)])
def test_a_list_of_models_without_an_end_is_refused(cloud, monkeypatch, limit):
    monkeypatch.setattr(comfy_cloud, *limit)
    page = {"assets": [{"name": "a", "tags": ["models"]}], "has_more": True}
    for offset in range(5):
        cloud.answers[("GET", f"{_OWN}{offset}")] = (200, page)
    with pytest.raises(RuntimeError, match="no end"):
        comfy_cloud.own_models()
    assert len(cloud.asked) <= 3


def test_storage_gets_only_the_headers_a_signed_address_asks_for(cloud, lora):
    answer = cloud.answers[("POST", "/api/assets/uploads")][1]
    answer["headers"] = {
        "x-goog-test": "yes",
        "Content-Type": "application/octet-stream",
        "Host": "internal",
        "Transfer-Encoding": "chunked",
        "X-API-Key": "test-planted",
    }
    assert _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))["status"] == "done"
    [put] = cloud.storage.asked
    assert put.headers["x-goog-test"] == "yes"
    assert put.headers["content-type"] == "application/octet-stream"
    assert put.headers["host"] != "internal"
    assert "transfer-encoding" not in put.headers
    assert "x-api-key" not in put.headers


def test_an_id_with_the_key_in_it_is_not_used(cloud, lora, caplog):
    cloud.answers[("POST", "/api/assets/uploads")][1]["upload_id"] = KEY
    assert (
        _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))["status"] == "failed"
    )
    assert not cloud.storage.asked
    assert KEY not in caplog.text


def test_a_reason_is_shown_without_an_address_or_a_broken_character(cloud, lora):
    cloud.answers[("GET", "/api/tasks/t-1")] = (
        200,
        {
            "status": "failed",
            "error_message": "no \ud800 at https://example.com/x?sig=placeholder-1 now",
        },
    )
    ended = _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))
    assert "at (address) now" in ended["error"], ended
    ended["error"].encode("utf-8")


def test_a_cancelled_upload_is_not_added(cloud, lora, monkeypatch):
    """Cancelled as its bytes go out: the send stops and Cloud is told nothing."""
    real = comfy_cloud.send_model

    def cancelled(*args):
        [running] = comfy_cloud_uploads.live_uploads()
        assert comfy_cloud_uploads.running_upload("sub/MINE.safetensors")
        assert comfy_cloud_uploads.cancel_upload(running["id"])
        return real(*args)

    monkeypatch.setattr(comfy_cloud, "send_model", cancelled)
    upload = comfy_cloud_uploads.start_upload(None, LORA_SHA)
    ended = _ended(upload)
    assert (ended["status"], ended["sent"]) == ("cancelled", 0)
    assert not _asked(cloud, "/api/assets/uploads/up-1/complete")
    assert not comfy_cloud_uploads.cancel_upload(upload["id"])
    assert comfy_cloud_uploads.running_upload("mine.safetensors") is None


def test_an_upload_cancelled_after_its_last_byte_is_not_added(cloud, lora, monkeypatch):
    real = comfy_cloud.send_model

    def cancelled(*args):
        upload_id = real(*args)
        [running] = comfy_cloud_uploads.live_uploads()
        assert comfy_cloud_uploads.cancel_upload(running["id"])
        return upload_id

    monkeypatch.setattr(comfy_cloud, "send_model", cancelled)
    ended = _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))
    assert ended["status"] == "cancelled"
    assert not _asked(cloud, "/api/assets/uploads/up-1/complete")


def test_one_lora_is_uploaded_once_at_a_time(cloud, lora, monkeypatch):
    go = threading.Event()
    monkeypatch.setattr(comfy_cloud, "send_model", lambda *_a: go.wait(20) and "up-1")
    upload = comfy_cloud_uploads.start_upload(None, LORA_SHA)
    with pytest.raises(comfy_cloud_uploads.UploadRefused) as refused:
        comfy_cloud_uploads.start_upload(None, LORA_SHA)
    assert refused.value.status_code == 409
    go.set()
    _ended(upload)


def test_no_upload_starts_without_a_connection(cloud, lora):
    comfy_cloud.forget_key()
    with pytest.raises(comfy_cloud_uploads.UploadRefused) as refused:
        comfy_cloud_uploads.start_upload(None, LORA_SHA)
    assert refused.value.status_code == 409
    assert not cloud.asked


_PLAN = "/api/billing/status"


@pytest.mark.parametrize(
    "answer, expected",
    [
        ((200, {"subscription_tier": "STANDARD"}), False),
        ((200, {"subscription_tier": "FREE"}), False),
        ((200, {"subscription_tier": "CREATOR"}), True),
        ((200, {"subscription_tier": "PRO"}), True),
        # Not known, so nothing is held back: Cloud's own refusal says.
        ((200, {"subscription_tier": "TEAM"}), None),
        ((200, {}), None),
        ((403, {"error": {"type": "auth_type_not_allowed"}}), None),
    ],
)
def test_the_plan_says_whether_own_models_can_be_used(cloud, answer, expected):
    cloud.answers[("GET", _PLAN)] = answer
    assert comfy_cloud.own_models_allowed() is expected
    # Remembered: a pre-flight asks on every edit.
    assert comfy_cloud.own_models_allowed() is expected
    assert len(_asked(cloud, _PLAN)) == 1


def test_a_plan_without_own_models_sends_no_lora(cloud, lora):
    cloud.answers[("GET", _PLAN)] = (200, {"subscription_tier": "STANDARD"})
    assert comfy_cloud_uploads.why_not(None, LORA_SHA) == comfy_cloud.NO_OWN_MODELS
    with pytest.raises(comfy_cloud_uploads.UploadRefused) as refused:
        comfy_cloud_uploads.start_upload(None, LORA_SHA)
    assert refused.value.status_code == 403
    assert "Comfy Cloud's rule, not PixlStash's" in str(refused.value)
    assert not _asked(cloud, "/api/assets/uploads")


def test_clouds_own_refusal_of_own_models_is_said_and_remembered(cloud, lora):
    cloud.answers[("POST", "/api/assets/uploads")] = (
        403,
        {"code": "PRIVATE_MODELS_DISABLED", "message": "Plan has no private models"},
    )
    assert comfy_cloud.own_models_allowed() is None
    upload = _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))
    assert (upload["status"], upload["error"]) == ("failed", comfy_cloud.NO_OWN_MODELS)
    assert comfy_cloud.own_models_allowed() is False
    assert comfy_cloud_uploads.why_not(None, LORA_SHA) == comfy_cloud.NO_OWN_MODELS


@pytest.mark.parametrize(
    "start",
    [
        {"upload_url": "ftp://example.com/x", "headers": {}, "upload_id": "up-1"},
        {"upload_url": None, "headers": {}, "upload_id": "up-1"},
        {"upload_url": "SAME", "headers": {"a": 1}, "upload_id": "up-1"},
        {"upload_url": "SAME", "headers": {}, "upload_id": ""},
    ],
)
def test_an_unusable_storage_address_gets_no_file(cloud, lora, start):
    if start["upload_url"] == "SAME":
        start = {**start, "upload_url": f"{cloud.storage.origin}/put?sig=1"}
    cloud.answers[("POST", "/api/assets/uploads")] = (200, start)
    ended = _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))
    assert ended["status"] == "failed"
    assert "no safe address" in ended["error"]
    assert not cloud.storage.asked


def test_storage_that_sends_the_file_on_is_not_followed(cloud, lora):
    cloud.storage.answers[("PUT", "/put?sig=1")] = (
        307,
        {},
        {"Location": f"{cloud.storage.origin}/elsewhere"},
    )
    ended = _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))
    assert ended["status"] == "failed"
    assert not _asked(cloud.storage, "/elsewhere")
    # The signed address is a key to the file: it is not repeated.
    assert "sig=1" not in ended["error"]


@pytest.mark.parametrize(
    "said, shown", [("model storage is full", True), (f"auth {KEY}", False)]
)
def test_why_cloud_would_not_add_it_is_said_but_never_the_key(cloud, lora, said, shown):
    cloud.answers[("GET", "/api/tasks/t-1")] = (
        200,
        {"status": "failed", "error_message": said},
    )
    ended = _ended(comfy_cloud_uploads.start_upload(None, LORA_SHA))
    assert ended["status"] == "failed"
    assert (said in ended["error"]) is shown
    assert KEY not in ended["error"]


def test_the_wait_for_a_file_asks_as_the_account_that_sent_it(cloud, lora):
    comfy_cloud.store_key("test-another-account")
    comfy_cloud.take_in_model("up-1", "a.safetensors", "loras", KEY, lambda: False)
    assert len(cloud.asked) == 4
    assert {a.headers["x-api-key"] for a in cloud.asked} == {KEY}


def test_a_long_reason_is_cut_before_it_is_searched():
    """Searched whole, a megabyte of letters held every request for minutes."""
    began = time.monotonic()
    said = comfy_cloud._quoted("a" * 1_000_000, KEY)
    assert time.monotonic() - began < 1
    assert said == "a" * comfy_cloud.MAX_ERROR_CHARS
    began = time.monotonic()
    comfy_cloud._quoted("?" * 60_000, KEY)
    assert time.monotonic() - began < 1
    # The key is looked for in all of it.
    assert comfy_cloud._quoted("a " * 50_000 + KEY, KEY) is None
    began = time.monotonic()
    comfy_cloud._ADDRESS_RE.sub("", "a" * 200_000)
    assert time.monotonic() - began < 1


def test_a_signed_address_in_a_reason_opens_nothing(cloud):
    """As Python's own HTTP library words a failed fetch, without https://; for
    an upload and for a run."""
    said = (
        "HTTPSConnectionPool(host='storage.example', port=443): Max retries "
        "exceeded with url: /b/x?X-Goog-Signature=placeholder-signed&b=1 \ud800"
    )
    shown = comfy_cloud._quoted(said, KEY)
    assert "Max retries" in shown and "placeholder-signed" not in shown
    failure = comfy_cloud._failure(
        {"status": "failed", "error": {"message": said, "node_id": 7}}
    )
    told = failure[1][0][1]
    assert "placeholder-signed" not in told["exception_message"]
    told["exception_message"].encode("utf-8")
    assert (told["node_id"], told["node_type"]) == ("7", None)


def test_a_model_name_no_answer_can_hold_is_left_out(cloud):
    cloud.answers[("GET", f"{_OWN}0")] = (
        200,
        {"assets": [{"name": n, "tags": ["loras"]} for n in ("a\ud800", "b\u00e9")]},
    )
    assert comfy_cloud.own_models() == [("loras", "b\u00e9")]


_USAGE = "/api/billing/usage/timeseries?months=1&group_by=product"


@pytest.mark.parametrize(
    "balance, expected",
    [
        ({"amount_micros": 1000}, 2110),
        # Rounded towards zero, owed credits too.
        ({"amount_micros": 1}, 2),
        ({"amount_micros": -1}, -2),
        # A total of 0 beside a part that is not is not an empty account.
        ({"amount_micros": 0, "prepaid_balance_micros": 100}, 211),
        ({"amount_micros": 0, "cloud_credit_balance_micros": 0}, 0),
        # What is no amount is not known, and never 0.
        ({}, None),
        (None, None),
        ({"amount_micros": True}, None),
        ({"amount_micros": "5"}, None),
        ({"amount_micros": float("nan")}, None),
        ({"amount_micros": float("inf")}, None),
    ],
)
def test_the_credits_left_are_read_off_the_balance(cloud, balance, expected):
    cloud.answers[("GET", _USAGE)] = (200, {"summary": {"balance": balance}})
    assert comfy_cloud.credits_left() == expected


@pytest.mark.parametrize("answer", [(500, {}), (200, b"[" * 200_000)])
def test_a_cloud_that_does_not_say_the_credits_is_refused_not_zero(cloud, answer):
    cloud.answers[("GET", _USAGE)] = answer
    with pytest.raises(comfy_cloud.CloudRefused):
        comfy_cloud.credits_left()


def test_why_a_lora_cannot_be_uploaded_is_said(cloud, monkeypatch):
    row = {"id": 1, "file_kind": "unknown", "filename": "mine.safetensors"}
    monkeypatch.setattr(
        comfy_cloud_uploads, "fetch_model_by_hash", lambda _hub, _sha: row
    )
    monkeypatch.setattr(comfy_cloud_uploads, "fetch_locations", lambda _hub, _id: {})
    why = comfy_cloud_uploads.why_not
    assert "not recognised this file as a LoRA" in why(None, "a" * 64)
    row["file_kind"] = "adapter"
    assert "records no file" in why(None, "a" * 64)
    row["filename"] = "mine.pt"
    assert "is not a .safetensors file" in why(None, "a" * 64)


@pytest.mark.parametrize("state", ["present", "missing", "unreachable"])
def test_the_shelf_says_where_a_lora_is(cloud, tmp_path, monkeypatch, caplog, state):
    """Each place it records is looked in, whatever the last scan made of it."""
    row = {"id": 1, "file_kind": "adapter", "filename": "a.safetensors"}
    row["file_size"] = len(LORA)
    copies = [
        {"folder_path": str(tmp_path / f), "relpath": "a.safetensors", "state": state}
        for f in ("away", "here")
    ]
    monkeypatch.setattr(comfy_cloud_uploads, "fetch_model_by_hash", lambda *_a: row)
    monkeypatch.setattr(comfy_cloud_uploads, "fetch_locations", lambda *_a: {1: copies})
    why = comfy_cloud_uploads.why_not(None, LORA_SHA)
    for folder in ("away", "here"):
        assert str(tmp_path / folder / "a.safetensors") in why
        assert str(tmp_path / folder / "a.safetensors") in caplog.text
    (tmp_path / "here").mkdir()
    (tmp_path / "here" / "a.safetensors").write_bytes(LORA)
    assert comfy_cloud_uploads.why_not(None, LORA_SHA) is None
    # Another file at one of them is not the one to send.
    (tmp_path / "away").mkdir()
    (tmp_path / "away" / "a.safetensors").write_bytes(LORA + b"changed")
    path, _name = comfy_cloud_uploads._shelf_file(None, LORA_SHA)
    assert path == str(tmp_path / "here" / "a.safetensors")
    (tmp_path / "away" / "a.safetensors").unlink()
    # One the owner deleted is not looked for.
    copies[1]["state"] = "removed"
    assert str(tmp_path / "here") not in comfy_cloud_uploads.why_not(None, LORA_SHA)


def test_a_lora_that_can_be_uploaded_has_nothing_against_it(cloud, lora):
    assert comfy_cloud_uploads.why_not(None, "a" * 64) is None


def test_a_plan_cloud_does_not_say_is_logged(cloud, caplog):
    cloud.answers[("GET", "/api/billing/status")] = (200, [])
    assert comfy_cloud.own_models_allowed() is None
    assert "not a JSON object" in caplog.text
    assert KEY not in caplog.text


def test_a_plan_just_signed_up_for_is_soon_known(cloud, monkeypatch):
    path = ("GET", "/api/billing/status")
    cloud.answers[path] = (200, {"subscription_tier": "STANDARD"})
    monkeypatch.setattr(comfy_cloud, "PLAN_REFUSED_KEEP_S", 0.0)
    assert comfy_cloud.own_models_allowed() is False
    cloud.answers[path] = (200, {"subscription_tier": "CREATOR"})
    assert comfy_cloud.own_models_allowed() is True
    cloud.answers[path] = (500, {})
    assert comfy_cloud.own_models_allowed() is True
