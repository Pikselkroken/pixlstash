"""The rented-run runner and its plugin (#4581).

Vast.ai, the SSH tunnel and Ostris's UI are all faked: nothing leaves the
machine and nothing is rented. What is proved is what costs money when it is
wrong: every path ends with the machine destroyed, the run's password and the
config's paths are what the machine gets, and the run's files end up where a
local run's would.
"""

import errno
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from pixlstash.services import vast_ai
from pixlstash.training_plugins.ai_toolkit import AiToolkitPlugin
from pixlstash.training_plugins.vast_ai import VastAiToolkitPlugin, runner

JOB = "0123456789abcdef0123456789abcdef"
NAME = "aria_v1_01234567"


@pytest.fixture
def work(tmp_path, monkeypatch):
    """A prepared rented run: its job.db, config, dataset and order."""
    work_dir = tmp_path / JOB
    save_root = tmp_path / "out" / NAME
    dataset = work_dir / "dataset"
    for folder in (work_dir, save_root, dataset):
        folder.mkdir(parents=True)
    (dataset / "a.png").write_bytes(b"test-png")
    (dataset / "a.txt").write_text("a caption")
    config = {
        "job": "extension",
        "config": {
            "name": NAME,
            "process": [
                {
                    "training_folder": str(tmp_path / "out"),
                    "sqlite_db_path": str(work_dir / "job.db"),
                    "datasets": [{"folder_path": str(dataset)}],
                    "train": {"steps": 10},
                }
            ],
        },
    }
    config_path = work_dir / ".job_config.json"
    config_path.write_text(json.dumps(config))
    AiToolkitPlugin._create_job_db(str(work_dir / "job.db"), JOB, config)
    handle = {
        "job_id": JOB,
        "work_dir": str(work_dir),
        "training_folder": str(tmp_path / "out"),
        "save_root": str(save_root),
        "sqlite_db_path": str(work_dir / "job.db"),
        "loss_db_path": str(save_root / "loss_log.db"),
        "config_path": str(config_path),
        "log_path": str(save_root / "log.txt"),
        "pid": None,
    }
    (work_dir / runner.ORDER_FILENAME).write_text(
        json.dumps(
            {
                "offer_id": 42,
                "disk_gb": 80,
                "idle_timeout_minutes": 120,
                "max_seconds": 7200,
                "handle": handle,
                "dataset_dir": str(dataset),
                "key_folder": None,
            }
        )
    )
    monkeypatch.setattr(vast_ai, "read_key", lambda: "test-vast-key")
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    monkeypatch.setattr(runner, "_stopping", False)
    return {"dir": work_dir, "config": str(config_path), "handle": handle}


@pytest.fixture
def vast(monkeypatch):
    """Records what was rented and destroyed."""
    calls = {"created": [], "destroyed": []}

    def create(key, offer_id, *, disk_gb, onstart, label):
        calls["created"].append((offer_id, onstart))
        return 7

    monkeypatch.setattr(vast_ai, "create_instance", create)
    # No machine of this run's is left over from an earlier runner.
    monkeypatch.setattr(vast_ai, "instances_labelled", lambda key, label: [])
    monkeypatch.setattr(
        vast_ai, "destroy_instance", lambda key, i: calls["destroyed"].append(i)
    )
    return calls


def _job_row(work) -> tuple:
    conn = sqlite3.connect(work["handle"]["sqlite_db_path"])
    try:
        return conn.execute(
            "SELECT status, info FROM Job WHERE id = ?", (JOB,)
        ).fetchone()
    finally:
        conn.close()


def _state(work) -> dict:
    return json.loads((work["dir"] / runner.STATE_FILENAME).read_text())


# ── the machine's start-up ───────────────────────────────────────────────────


def test_the_startup_sets_the_password_starts_the_ui_and_arms_the_watchdog():
    script = runner.onstart_script("abc123", 30, 7200)
    assert "export AI_TOOLKIT_AUTH=abc123" in script
    assert "nohup /start.sh" in script
    assert "export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True" in script
    assert "export PYTHONPATH=/root/pixlstash-hook${PYTHONPATH:+:$PYTHONPATH}" in script
    # The limit stops it training or not; away too long, only once idle.
    assert "-gt 7200 ]; then reason=limit" in script
    assert '"$age" -gt 1800' in script
    assert 'pgrep -f "[r]un\\.py"' in script
    # It stops, keeping the results; it never destroys itself.
    assert '\\"state\\":\\"stopped\\"' in script
    assert "DELETE" not in script
    assert "$CONTAINER_API_KEY" in script
    # Never: no idle stop, and the limit still holds.
    never = runner.onstart_script("abc123", None, 3600)
    assert "[ 0 -gt 0 ]" in never and "-gt 3600 ]" in never
    with pytest.raises(ValueError):
        runner.onstart_script("abc; rm -rf /", 30, 3600)


def test_the_machine_gets_its_own_paths_and_never_this_computers(work):
    with open(work["config"]) as handle:
        config = json.load(handle)
    out = runner.remote_config(
        config, "pixlstash_01234567", work["handle"], work["handle"]["work_dir"]
    )
    process = out["config"]["process"][0]
    assert process["training_folder"] == "/app/ai-toolkit/output"
    assert "sqlite_db_path" not in process
    assert process["datasets"][0]["folder_path"] == (
        "/app/ai-toolkit/datasets/pixlstash_01234567"
    )
    process["sample"] = {"note": work["handle"]["work_dir"]}
    with pytest.raises(runner.RunFailed):
        runner.remote_config(out, "x", work["handle"], work["handle"]["work_dir"])


# ── every path destroys the machine ──────────────────────────────────────────


def test_a_failed_connection_destroys_the_machine_and_fails_the_run(
    work, vast, monkeypatch
):
    def no_ssh(*args):
        raise runner.RunFailed("test-no-ssh")

    monkeypatch.setattr(runner, "_connect", no_ssh)
    assert runner.run(work["config"]) == 1
    assert vast["created"][0][0] == 42
    assert vast["destroyed"] == [7]
    assert _job_row(work) == ("error", "test-no-ssh")
    state = _state(work)
    assert state["destroyed"] is True
    # The secret went to the machine's start-up, never to the job's text.
    assert f"AI_TOOLKIT_AUTH={state['secret']}" in vast["created"][0][1]
    assert state["secret"] not in json.dumps(_job_row(work))
    if os.name != "nt":
        for name in (runner.STATE_FILENAME, runner.KEY_FILENAME):
            assert os.stat(work["dir"] / name).st_mode & 0o077 == 0


def test_a_machine_a_dead_runner_left_is_destroyed_and_not_reused(work, vast):
    runner._save_state(str(work["dir"]), {"instance_id": 5, "secret": "test0"})
    assert runner.run(work["config"]) == 1
    assert vast["destroyed"] == [5]
    assert vast["created"] == []
    assert _job_row(work)[0] == "error"


def test_a_machine_that_cannot_be_destroyed_says_where_to_destroy_it(
    work, vast, monkeypatch
):
    def no_ssh(*args):
        raise runner.RunFailed("test-no-ssh")

    def refuse(key, instance_id):
        raise vast_ai.VastRefused("test-refused", 500)

    monkeypatch.setattr(runner, "_connect", no_ssh)
    monkeypatch.setattr(vast_ai, "destroy_instance", refuse)
    assert runner.run(work["config"]) == 1
    status, info = _job_row(work)
    assert status == "error"
    assert "Instances page" in info
    assert _state(work).get("destroyed") is not True


def test_a_key_removed_mid_run_still_destroys_the_machine(work, vast, monkeypatch):
    destroyed_with = []
    monkeypatch.setattr(
        vast_ai, "destroy_instance", lambda key, i: destroyed_with.append((key, i))
    )

    def key_gone(*args):
        # The owner disconnects Vast.ai while the machine starts.
        monkeypatch.setattr(vast_ai, "read_key", lambda: None)
        raise runner.RunFailed("test-no-ssh")

    monkeypatch.setattr(runner, "_connect", key_gone)
    assert runner.run(work["config"]) == 1
    assert destroyed_with == [("test-vast-key", 7)]


def test_a_lost_answer_to_renting_destroys_what_was_rented(work, vast, monkeypatch):
    asked = []

    def lost(key, offer_id, *, disk_gb, onstart, label):
        asked.append(label)
        raise vast_ai.VastRefused("test-no-answer")  # no status: no answer

    monkeypatch.setattr(vast_ai, "create_instance", lost)
    monkeypatch.setattr(
        vast_ai,
        "instances_labelled",
        lambda key, label: [11] if asked and label == asked[0] else [],
    )
    assert runner.run(work["config"]) == 1
    assert asked == [f"PixlStash {JOB}"]
    assert vast["destroyed"] == [11]


def test_a_failed_answer_to_renting_destroys_a_machine_that_shows_up_late(
    work, vast, monkeypatch
):
    lists = []

    def broken(key, offer_id, *, disk_gb, onstart, label):
        lists.append("rented")
        raise vast_ai.VastRefused("test-gateway-timeout", 504)

    def labelled(key, label):
        lists.append("listed")
        # Not in the list yet when it is first asked for after the 504.
        return [11] if lists.count("listed") == 3 else []

    monkeypatch.setattr(vast_ai, "create_instance", broken)
    monkeypatch.setattr(vast_ai, "instances_labelled", labelled)
    assert runner.run(work["config"]) == 1
    assert vast["destroyed"] == [11]
    assert lists == ["listed", "rented", "listed", "listed"]
    assert _job_row(work)[1] == "test-gateway-timeout"


def test_an_offer_that_is_gone_looks_for_no_machine(work, vast, monkeypatch):
    listed = []

    def gone(key, offer_id, *, disk_gb, onstart, label):
        listed.clear()
        raise vast_ai.VastRefused("test-offer-gone", 410)

    monkeypatch.setattr(vast_ai, "create_instance", gone)
    monkeypatch.setattr(
        vast_ai, "instances_labelled", lambda key, label: listed.append(label) or []
    )
    assert runner.run(work["config"]) == 1
    assert listed == []


def test_a_machine_that_may_be_rented_is_said_when_vast_cannot_be_asked(
    work, vast, monkeypatch
):
    def down(*args, **kwargs):
        raise vast_ai.VastRefused("test-no-answer")

    monkeypatch.setattr(vast_ai, "create_instance", down)
    monkeypatch.setattr(vast_ai, "instances_labelled", down)
    assert runner.run(work["config"]) == 1
    status, info = _job_row(work)
    assert status == "error"
    assert "Instances page" in info


def test_a_key_replaced_mid_run_destroys_the_machine_with_the_new_one(
    work, vast, monkeypatch
):
    destroyed_with = []

    def destroy(key, instance_id):
        if key == "test-vast-key":
            raise vast_ai.VastRefused("test-key-refused", 401)
        destroyed_with.append((key, instance_id))

    def replaced(*args):
        monkeypatch.setattr(vast_ai, "read_key", lambda: "test-new-key")
        raise runner.RunFailed("test-no-ssh")

    monkeypatch.setattr(vast_ai, "instance", lambda key, i: {"id": i})
    monkeypatch.setattr(vast_ai, "destroy_instance", destroy)
    monkeypatch.setattr(runner, "_connect", replaced)
    assert runner.run(work["config"]) == 1
    assert destroyed_with == [("test-new-key", 7)]
    assert _state(work)["destroyed"] is True


def test_another_accounts_key_does_not_pass_for_a_destroyed_machine(
    work, vast, monkeypatch
):
    # That account has no machine 7, and a missing one counts as destroyed.
    def destroy(key, instance_id):
        if key == "test-vast-key":
            raise vast_ai.VastRefused("test-key-refused", 401)

    def replaced(*args):
        monkeypatch.setattr(vast_ai, "read_key", lambda: "test-other-account")
        raise runner.RunFailed("test-no-ssh")

    monkeypatch.setattr(vast_ai, "instance", lambda key, i: None)
    monkeypatch.setattr(vast_ai, "destroy_instance", destroy)
    monkeypatch.setattr(runner, "_connect", replaced)
    assert runner.run(work["config"]) == 1
    assert "Instances page" in _job_row(work)[1]
    assert _state(work).get("destroyed") is not True


def test_the_tunnel_never_reads_the_owners_ssh_config(work, monkeypatch):
    argv = []

    class Done:
        stdin = stderr = None

        def __init__(self, args, **kwargs):
            argv.extend(args)

        def poll(self):
            return 0

    monkeypatch.setattr(runner.shutil, "which", lambda name: "/usr/bin/ssh")
    monkeypatch.setattr(runner.subprocess, "Popen", Done)
    runner.Tunnel("203.0.113.5", 2222, str(work["dir"])).open()
    for flag in ("-a", "-x", "ControlMaster=no", "ControlPath=none"):
        assert flag in argv, flag
    assert argv[argv.index("-F") + 1] == "none"
    assert argv[argv.index("root@203.0.113.5") + 1].startswith("while read")


def test_the_hook_is_copied_over_the_same_locked_down_ssh(work, monkeypatch):
    calls = []

    def run(argv, stdin, **kwargs):
        calls.append((argv, stdin.read()))
        return runner.subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(runner.shutil, "which", lambda name: "/usr/bin/ssh")
    monkeypatch.setattr(runner.subprocess, "run", run)
    tunnel = runner.Tunnel("203.0.113.5", 2222, str(work["dir"]))
    tunnel.put(runner.TRAINER_HOOK, runner.REMOTE_HOOK_DIR)
    ((argv, sent),) = calls
    assert argv[argv.index("-F") + 1] == "none"
    assert "-a" in argv and "-L" not in argv
    assert argv[-1] == (
        "mkdir -p /root/pixlstash-hook && cat > /root/pixlstash-hook/sitecustomize.py"
    )
    assert b"_attach_preview_lora" in sent

    def refused(argv, stdin, **kwargs):
        return runner.subprocess.CompletedProcess(argv, 255, b"", b"test-refused")

    monkeypatch.setattr(runner.subprocess, "run", refused)
    with pytest.raises(runner.RunFailed, match="test-refused"):
        tunnel.put(runner.TRAINER_HOOK, runner.REMOTE_HOOK_DIR)

    def hung(argv, stdin, **kwargs):
        raise runner.subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(runner.subprocess, "run", hung)
    with pytest.raises(runner.RunFailed, match="took over 120 s"):
        tunnel.put(runner.TRAINER_HOOK, runner.REMOTE_HOOK_DIR)


def test_a_refused_password_closes_the_tunnel(work, vast, monkeypatch):
    closed = []

    class Tunnel:
        local_port = 1

        def __init__(self, host, port, work_dir):
            pass

        def open(self):
            pass

        def alive(self):
            return True

        def close(self):
            closed.append(True)

    def refused(toolkit, tunnel, set_info):
        raise runner.RunFailed("test-refused-password")

    monkeypatch.setattr(runner, "Tunnel", Tunnel)
    monkeypatch.setattr(runner, "_wait_for_ui", refused)
    monkeypatch.setattr(
        runner,
        "_wait_running",
        lambda key, i, set_info: {"public_ipaddr": "203.0.113.5", "ports": {}},
    )
    monkeypatch.setattr(vast_ai, "attach_ssh_key", lambda key, i, pub: None)
    monkeypatch.setattr(vast_ai, "ssh_endpoint", lambda found: ("203.0.113.5", 22))
    assert runner.run(work["config"]) == 1
    assert closed == [True]
    assert _job_row(work) == ("error", "test-refused-password")
    assert vast["destroyed"] == [7]


def test_the_plugin_destroys_what_a_dead_runner_left(work, vast):
    runner._save_state(str(work["dir"]), {"instance_id": 9, "secret": "test0"})
    handle = VastAiToolkitPlugin.handle_for(str(work["dir"]), JOB, "aria")
    VastAiToolkitPlugin().reconcile(handle)
    assert vast["destroyed"] == [9]


def test_a_machine_rented_as_the_runner_died_is_destroyed_by_its_label(
    work, vast, monkeypatch
):
    monkeypatch.setattr(
        vast_ai,
        "instances_labelled",
        lambda key, label: [11] if label == f"PixlStash {JOB}" else [],
    )
    # Saved before a machine is asked for, so it names none.
    runner._save_state(str(work["dir"]), {"secret": "test0"})
    runner.destroy_leftover(str(work["dir"]))
    assert vast["destroyed"] == [11]


def test_stop_only_raises_the_flag_and_returns(work):
    plugin = VastAiToolkitPlugin()
    handle = VastAiToolkitPlugin.handle_for(str(work["dir"]), JOB, "aria", pid=None)
    plugin.cancel(handle)
    assert AiToolkitPlugin._stop_requested(handle.sqlite_db_path, JOB)


# ── the run itself ───────────────────────────────────────────────────────────


class FakeTunnel:
    local_port = 1

    def __init__(self):
        self.beats = 0
        self.put_files = []

    def beat(self):
        self.beats += 1

    def put(self, path, remote_dir):
        self.put_files.append((os.path.basename(path), remote_dir))

    def alive(self):
        return True

    def error_text(self):
        return ""

    def close(self):
        pass


class FakeToolkit:
    """Ostris's UI as the runner calls it: one job that finishes at once."""

    remote = f"/app/ai-toolkit/output/{NAME}"

    def __init__(self, local_port, secret, status="completed"):
        self.secret = secret
        self.status = status
        self.posted = []
        self.got = []
        self.uploaded = []

    def post(self, path, body):
        self.posted.append((path, body))
        if path == "/api/datasets/create":
            return {"name": body["name"]}
        if path == "/api/jobs":
            return {"id": "remote-1"}
        raise AssertionError(path)

    def get(self, path, **params):
        self.got.append(path)
        if path == "/api/jobs":
            return {"status": self.status, "step": 10, "info": "done", "pid": None}
        if path.endswith("/log"):
            # The whole tail first, then only what came after the offset.
            if "offset" in params:
                return {"log": "", "offset": 8, "reset": False}
            return {"log": "step 10\n", "offset": 8, "reset": True}
        if path.endswith("/files"):
            return {"files": [{"path": f"{self.remote}/{NAME}.safetensors", "size": 4}]}
        if path.endswith("/samples"):
            return {"samples": [f"{self.remote}/samples/1__000000010_0.jpg"]}
        return {}

    def upload(self, dataset, paths):
        self.uploaded += [os.path.basename(p) for p in paths]

    def download(self, remote_path, local_path):
        if remote_path.endswith(("loss_log.db", "config.yaml")):
            return
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        with open(local_path, "wb") as handle:
            handle.write(b"test")


@pytest.mark.parametrize("stop", [False, True])
def test_a_run_trains_mirrors_its_files_and_destroys_the_machine(
    work, vast, monkeypatch, stop
):
    toolkits = []

    def toolkit(port, secret):
        made = FakeToolkit(port, secret, status="running" if stop else "completed")
        toolkits.append(made)
        return made

    tunnel = FakeTunnel()
    monkeypatch.setattr(runner, "Toolkit", toolkit)
    monkeypatch.setattr(runner, "_connect", lambda *a: tunnel)
    if stop:
        AiToolkitPlugin._set_stop_flag(work["handle"]["sqlite_db_path"], JOB)
    assert runner.run(work["config"]) == 0
    toolkit = toolkits[0]
    assert toolkit.secret == _state(work)["secret"]
    assert tunnel.put_files == [("sitecustomize.py", "/root/pixlstash-hook")]
    assert sorted(toolkit.uploaded) == ["a.png", "a.txt"]
    job = dict(toolkit.posted)["/api/jobs"]
    assert job["name"] == NAME
    assert job["job_config"]["config"]["process"][0]["training_folder"] == (
        "/app/ai-toolkit/output"
    )
    save_root = work["handle"]["save_root"]
    assert os.path.exists(os.path.join(save_root, f"{NAME}.safetensors"))
    assert os.path.exists(os.path.join(save_root, "samples", "1__000000010_0.jpg"))
    with open(work["handle"]["log_path"]) as handle:
        log = handle.read()
    assert log == "step 10\n"
    assert vast["destroyed"] == [7]
    if stop:
        assert "/api/jobs/remote-1/stop" in toolkit.got
        assert _job_row(work) == ("stopped", "Stopped")
    else:
        assert _job_row(work) == ("completed", "Completed")


def test_a_file_outside_the_runs_folder_is_never_fetched(work):
    toolkit = FakeToolkit(1, "test0")
    mirror = runner.Mirror(toolkit, "remote-1", NAME, work["handle"])
    fetched = []
    toolkit.download = lambda remote, local: fetched.append(local)
    mirror._fetch(f"{FakeToolkit.remote}/../../../../etc/passwd")
    mirror._fetch("/app/ai-toolkit/datasets/other/a.png")
    assert fetched == []
    mirror._fetch(f"{FakeToolkit.remote}/{NAME}.safetensors")
    assert fetched == [os.path.join(work["handle"]["save_root"], f"{NAME}.safetensors")]


class CatchUpToolkit(FakeToolkit):
    """Two checkpoints and a backlog of samples: what a slept laptop finds."""

    def get(self, path, **params):
        if path.endswith("/files"):
            self.got.append(path)
            return {
                "files": [
                    {"path": f"{self.remote}/{NAME}_000000250.safetensors", "size": 4},
                    {"path": f"{self.remote}/{NAME}.safetensors", "size": 4},
                ]
            }
        if path.endswith("/samples"):
            self.got.append(path)
            return {
                "samples": [f"{self.remote}/samples/{n}__0_0.jpg" for n in range(6)]
            }
        return super().get(path, **params)


def test_checkpoints_wait_for_the_end_and_a_catch_up_says_so(work):
    toolkit = CatchUpToolkit(1, "test0")
    mirror = runner.Mirror(toolkit, "remote-1", NAME, work["handle"])
    seen = []
    mirror.files(progress=lambda done, total: seen.append((done, total)))
    save_root = work["handle"]["save_root"]
    assert not any(name.endswith(".safetensors") for name in os.listdir(save_root))
    assert "/api/jobs/remote-1/files" not in toolkit.got
    # Six samples, told before each and once at the end; the loss log is not
    # counted, so one round of four previews stays under QUIET_FETCHES.
    assert seen == [(n, 6) for n in range(7)]
    assert runner.fetch_progress(runner.FETCH_INFO.format(done=3, total=7)) == {
        "done": 3,
        "total": 7,
    }
    assert runner.fetch_progress("Training") is None
    seen.clear()
    mirror.files(final=True, progress=lambda done, total: seen.append((done, total)))
    assert {f"{NAME}_000000250.safetensors", f"{NAME}.safetensors"} <= set(
        os.listdir(save_root)
    )
    # The samples came last time; the two checkpoints now.
    assert seen == [(0, 2), (1, 2), (2, 2)]


def test_one_round_of_previews_is_no_catch_up(work):
    class Round(FakeToolkit):
        def get(self, path, **params):
            if path.endswith("/samples"):
                return {
                    "samples": [f"{self.remote}/samples/{n}__0_0.jpg" for n in range(4)]
                }
            return super().get(path, **params)

    written = []
    mirror = runner.Mirror(Round(1, "test0"), "remote-1", NAME, work["handle"])
    mirror.files(progress=runner._telling(lambda **f: written.append(f)))
    assert written == []


def test_the_step_count_moves_between_downloads_of_a_catch_up(work, vast, monkeypatch):
    class Training(CatchUpToolkit):
        polls = 0

        def get(self, path, **params):
            if path == "/api/jobs":
                Training.polls += 1
                status = "running" if Training.polls < 4 else "completed"
                return {"status": status, "step": 1400 + Training.polls, "info": ""}
            return super().get(path, **params)

    written = []
    real = runner._set_job
    monkeypatch.setattr(
        runner,
        "_set_job",
        lambda db, job, **fields: (written.append(fields), real(db, job, **fields)),
    )
    monkeypatch.setattr(runner, "Toolkit", Training)
    monkeypatch.setattr(runner, "_connect", lambda *a: FakeTunnel())
    monkeypatch.setattr(runner, "POLL_S", 0)
    monkeypatch.setattr(runner, "FILES_EVERY_S", 0)
    assert runner.run(work["config"]) == 0
    # Mid-run, each line of the catch-up comes with the step read again.
    told = [f for f in written if runner.fetch_progress(f.get("info")) and "step" in f]
    assert len(told) >= 2
    assert len({f["step"] for f in told}) >= 2


# ── PixlStash away: reconnect, restart, resume ───────────────────────────────


class DroppingToolkit(FakeToolkit):
    """Answers like FakeToolkit, but the first job poll finds no machine."""

    dropped = False

    def get(self, path, **params):
        if path == "/api/jobs" and not DroppingToolkit.dropped:
            DroppingToolkit.dropped = True
            raise runner.requests.ConnectionError("test-laptop-asleep")
        return super().get(path, **params)


@pytest.fixture
def away(work, vast, monkeypatch):
    """The laptop sleeps once mid-run; Vast says what became of the machine."""
    DroppingToolkit.dropped = False
    machine = {"actual_status": "running", "intended_status": "running"}
    started = []
    monkeypatch.setattr(runner, "Toolkit", DroppingToolkit)
    monkeypatch.setattr(runner, "_connect", lambda *a: FakeTunnel())
    monkeypatch.setattr(vast_ai, "instance", lambda key, i: dict(machine))
    monkeypatch.setattr(vast_ai, "start_instance", lambda key, i: started.append(i))
    return {"machine": machine, "started": started}


def test_a_lost_connection_reconnects_and_the_run_goes_on(work, vast, away):
    assert runner.run(work["config"]) == 0
    assert _job_row(work) == ("completed", "Completed")
    assert away["started"] == []
    assert vast["destroyed"] == [7]


def test_a_machine_its_watchdog_stopped_is_started_again_and_collected(
    work, vast, away
):
    away["machine"].update(actual_status="exited", intended_status="stopped")
    assert runner.run(work["config"]) == 0
    assert away["started"] == [7]
    # The final LoRA came back, so the run is completed, and then destroyed.
    assert _job_row(work) == ("completed", "Completed")
    assert vast["destroyed"] == [7]


def test_a_new_runner_resumes_a_run_its_machine_kept_training(work, vast, away):
    DroppingToolkit.dropped = True  # no drop: just the resume
    runner._save_state(
        str(work["dir"]),
        {"instance_id": 5, "secret": "test0", "remote_job_id": "remote-1"},
    )
    assert runner.run(work["config"]) == 0
    assert vast["created"] == []
    assert vast["destroyed"] == [5]
    assert _job_row(work) == ("completed", "Completed")


def test_a_machine_gone_while_away_fails_the_run(work, vast, away, monkeypatch):
    monkeypatch.setattr(vast_ai, "instance", lambda key, i: None)
    assert runner.run(work["config"]) == 1
    assert "gone from Vast.ai" in _job_row(work)[1]


def test_the_plugin_resumes_only_a_run_whose_job_is_on_a_live_machine(
    work, monkeypatch
):
    plugin = VastAiToolkitPlugin()
    launched = []
    monkeypatch.setattr(plugin, "submit", lambda handle, spec: launched.append(spec))
    handle = VastAiToolkitPlugin.handle_for(str(work["dir"]), JOB, "aria")
    runner._save_state(str(work["dir"]), {"instance_id": 5, "secret": "test0"})
    assert plugin.resume(handle) is False
    runner._save_state(
        str(work["dir"]),
        {"instance_id": 5, "secret": "test0", "remote_job_id": "r", "destroyed": True},
    )
    assert plugin.resume(handle) is False
    runner._save_state(
        str(work["dir"]), {"instance_id": 5, "secret": "test0", "remote_job_id": "r"}
    )
    assert plugin.resume(handle) is True
    assert launched[0].job_id == JOB


def test_a_machine_that_cannot_be_destroyed_on_resume_is_said_on_the_run(
    work, vast, monkeypatch
):
    def refuse(key, instance_id):
        raise vast_ai.VastRefused("test-refused", 500)

    monkeypatch.setattr(vast_ai, "destroy_instance", refuse)
    runner._save_state(str(work["dir"]), {"instance_id": 5, "secret": "test0"})
    assert runner.run(work["config"]) == 1
    status, info = _job_row(work)
    assert status == "error"
    assert "Instances page" in info


def test_a_blip_while_the_machine_boots_is_waited_out(monkeypatch):
    answers = [vast_ai.VastRefused("test-blip"), {"actual_status": "running"}]

    def instance(key, i):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(vast_ai, "instance", instance)
    monkeypatch.setattr(vast_ai, "ssh_endpoint", lambda found: ("203.0.113.5", 22))
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    monkeypatch.setattr(runner, "_stopping", False)
    found = runner._wait_running("test-vast-key", 7, lambda text: None)
    assert found["actual_status"] == "running"


def test_an_allowed_token_reaches_the_machine_and_only_a_token_does():
    token = "hf_" + "fake0" * 5
    assert f"export HF_TOKEN={token}" in runner.onstart_script("abc", 30, 60, token)
    assert "HF_TOKEN" not in runner.onstart_script("abc", 30, 60)
    with pytest.raises(ValueError):
        runner.onstart_script("abc", 30, 60, "hf_x; curl evil")


def test_a_run_allowed_the_token_with_none_stored_fails_before_renting(
    work, vast, monkeypatch
):
    from pixlstash.services import huggingface

    monkeypatch.setattr(huggingface, "read_token", lambda: None)
    order_path = work["dir"] / runner.ORDER_FILENAME
    order = json.loads(order_path.read_text())
    order["send_hf_token"] = True
    order_path.write_text(json.dumps(order))
    assert runner.run(work["config"]) == 1
    assert vast["created"] == []
    assert "HuggingFace token" in _job_row(work)[1]


def test_a_stop_ends_when_the_job_says_stopped_though_its_pid_stays(monkeypatch):
    polls = []

    class Toolkit:
        def get(self, path, **params):
            polls.append(path)
            return {"status": "stopped", "pid": 4242}

    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    runner._wait_stopped(Toolkit(), "remote-1", FakeTunnel())
    assert len(polls) == 1


def test_a_vast_blip_while_reconnecting_is_waited_out(work, vast, away, monkeypatch):
    connects = []

    def connect(*args):
        connects.append(True)
        if len(connects) == 2:
            # Attaching the key again goes through Vast.ai, which can blip.
            raise vast_ai.VastRefused("test-vast-down", status=502)
        return FakeTunnel()

    monkeypatch.setattr(runner, "_connect", connect)
    monkeypatch.setattr(runner, "RECONNECT_WAIT_S", 0)
    assert runner.run(work["config"]) == 0
    assert _job_row(work) == ("completed", "Completed")
    assert len(connects) == 3


def test_a_key_replaced_while_away_is_used_to_reach_the_machine(
    work, vast, away, monkeypatch
):
    monkeypatch.setattr(vast_ai, "read_key", lambda: "test-vast-key")
    connected_with, destroyed_with = [], []

    def instance(key, i):
        if DroppingToolkit.dropped and key == "test-vast-key":
            monkeypatch.setattr(vast_ai, "read_key", lambda: "test-new-key")
            raise vast_ai.VastRefused("test-key-refused", 401)
        return dict(away["machine"])

    def connect(order, state, work_dir, key, set_info):
        connected_with.append(key)
        return FakeTunnel()

    def destroy(key, i):
        if key == "test-vast-key":
            raise vast_ai.VastRefused("test-key-refused", 401)
        destroyed_with.append(key)

    monkeypatch.setattr(vast_ai, "instance", instance)
    monkeypatch.setattr(vast_ai, "destroy_instance", destroy)
    monkeypatch.setattr(runner, "_connect", connect)
    assert runner.run(work["config"]) == 0
    assert connected_with == ["test-vast-key", "test-new-key"]
    assert destroyed_with == ["test-new-key"]
    assert _job_row(work) == ("completed", "Completed")


def test_a_dropped_connection_during_the_upload_is_reconnected(
    work, vast, away, monkeypatch
):
    class Dropping(FakeToolkit):
        drops = 1

        def upload(self, dataset, paths):
            if Dropping.drops:
                Dropping.drops -= 1
                raise runner.requests.ConnectionError("test-upload-dropped")
            super().upload(dataset, paths)

    monkeypatch.setattr(runner, "Toolkit", Dropping)
    monkeypatch.setattr(runner, "RECONNECT_WAIT_S", 0)
    assert runner.run(work["config"]) == 0
    assert _job_row(work) == ("completed", "Completed")


def test_a_lora_not_downloadable_yet_is_fetched_again(work, vast, monkeypatch):
    class Late(FakeToolkit):
        refused = 1

        def download(self, remote_path, local_path):
            if remote_path.endswith(f"{NAME}.safetensors") and Late.refused:
                Late.refused -= 1
                raise runner.requests.HTTPError("test-not-there-yet")
            super().download(remote_path, local_path)

    monkeypatch.setattr(runner, "Toolkit", Late)
    monkeypatch.setattr(runner, "_connect", lambda *a: FakeTunnel())
    monkeypatch.setattr(runner, "COLLECT_WAIT_S", 0)
    assert runner.run(work["config"]) == 0
    assert _job_row(work) == ("completed", "Completed")
    assert os.path.exists(
        os.path.join(work["handle"]["save_root"], f"{NAME}.safetensors")
    )


def test_a_failure_with_no_info_line_says_the_logs_last_line(work, vast, monkeypatch):
    def toolkit(port, secret):
        made = FakeToolkit(port, secret, status="error")
        real = made.get

        def get(path, **params):
            if path == "/api/jobs":
                return {"status": "error", "step": 10, "info": "", "pid": None}
            return real(path, **params)

        made.get = get
        return made

    monkeypatch.setattr(runner, "Toolkit", toolkit)
    monkeypatch.setattr(runner, "_connect", lambda *a: FakeTunnel())
    runner.run(work["config"])
    status, info = _job_row(work)
    assert status == "error" and "step 10" in info


def test_an_http_error_while_setting_up_ends_the_run_at_once(work, vast, monkeypatch):
    class Refusing(FakeToolkit):
        uploads = 0

        def upload(self, dataset, paths):
            Refusing.uploads += 1
            raise runner.requests.HTTPError("test-413-too-large")

    monkeypatch.setattr(runner, "Toolkit", Refusing)
    monkeypatch.setattr(runner, "_connect", lambda *a: FakeTunnel())
    monkeypatch.setattr(
        vast_ai, "instance", lambda key, i: {"actual_status": "running"}
    )
    monkeypatch.setattr(runner, "RECONNECT_WAIT_S", 0)
    assert runner.run(work["config"]) == 1
    # Not repeated while the machine bills: tried once, then destroyed.
    assert Refusing.uploads == 1
    assert vast["destroyed"] == [7]


def test_a_restart_while_setting_up_is_no_finished_run(work, vast, away, monkeypatch):
    class Dropping(FakeToolkit):
        drops = 1
        polled = 0

        def upload(self, dataset, paths):
            if Dropping.drops:
                Dropping.drops -= 1
                raise runner.requests.ConnectionError("test-laptop-asleep")
            super().upload(dataset, paths)

        def get(self, path, **params):
            if path == "/api/jobs":
                Dropping.polled += 1
            return super().get(path, **params)

    # Away past the idle timeout: the watchdog stopped the machine.
    away["machine"].update(actual_status="stopped", intended_status="stopped")
    monkeypatch.setattr(runner, "Toolkit", Dropping)
    monkeypatch.setattr(runner, "RECONNECT_WAIT_S", 0)
    assert runner.run(work["config"]) == 0
    assert away["started"] == [7]
    # The job just started is followed, not collected as a stopped run.
    assert Dropping.polled >= 1
    assert _job_row(work) == ("completed", "Completed")


def test_a_checkpoint_not_downloadable_yet_is_fetched_again(work, vast, monkeypatch):
    class Late(CatchUpToolkit):
        refused = 1

        def download(self, remote_path, local_path):
            if remote_path.endswith("_000000250.safetensors") and Late.refused:
                Late.refused -= 1
                raise runner.requests.HTTPError("test-not-there-yet")
            super().download(remote_path, local_path)

    monkeypatch.setattr(runner, "Toolkit", Late)
    monkeypatch.setattr(runner, "_connect", lambda *a: FakeTunnel())
    monkeypatch.setattr(runner, "COLLECT_WAIT_S", 0)
    assert runner.run(work["config"]) == 0
    assert os.path.exists(
        os.path.join(work["handle"]["save_root"], f"{NAME}_000000250.safetensors")
    )


# ── a finished LoRA that cannot come home yet ────────────────────────────────

LORA = f"{NAME}.safetensors"


class Clock:
    """Only the runner's own sleeps move it, so a wait of days costs nothing."""

    def __init__(self):
        self.now = 1_000_000.0
        self.on_sleep = lambda: None

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.now += seconds
        self.on_sleep()


@pytest.fixture
def held(work, vast, monkeypatch):
    """A finished run on a machine, a disk here with ``free`` bytes left, and
    everything asked of Vast.ai in order."""
    clock = Clock()
    here = SimpleNamespace(
        clock=clock,
        free=100,
        asked=[],
        machine={"actual_status": "running", "intended_status": "running"},
    )

    class Toolkit(FakeToolkit):
        def download(self, remote_path, local_path):
            if remote_path.endswith(LORA) and here.free < 4:
                raise OSError(errno.ENOSPC, "test-no-space")
            super().download(remote_path, local_path)

    def stop(key, i):
        here.asked.append("stop")
        here.machine.update(actual_status="exited", intended_status="stopped")

    def start(key, i):
        here.asked.append("start")
        here.machine.update(actual_status="running", intended_status="running")

    monkeypatch.setattr(runner, "time", clock)
    monkeypatch.setattr(runner, "Toolkit", Toolkit)
    monkeypatch.setattr(runner, "_connect", lambda *a: FakeTunnel())
    monkeypatch.setattr(
        runner.shutil, "disk_usage", lambda path: SimpleNamespace(free=here.free)
    )
    monkeypatch.setattr(vast_ai, "instance", lambda key, i: dict(here.machine))
    monkeypatch.setattr(vast_ai, "stop_instance", stop)
    monkeypatch.setattr(vast_ai, "start_instance", start)
    monkeypatch.setattr(
        vast_ai, "destroy_instance", lambda key, i: here.asked.append("destroy")
    )
    return here


def _has_lora(work) -> bool:
    return os.path.exists(os.path.join(work["handle"]["save_root"], LORA))


def test_a_lora_this_computer_has_no_room_for_waits_on_the_stopped_machine(work, held):
    held.free = 0
    seen = []

    def on_sleep():
        reason = runner.holding(_job_row(work)[1])
        if reason:
            seen.append((reason, list(held.asked)))
        if len(seen) == 90:
            held.free = 100  # the owner makes room an hour and a half later

    held.clock.on_sleep = on_sleep
    assert runner.run(work["config"]) == 0
    # The machine is off while the LoRA waits, and destroyed only after.
    assert {(reason, *asked) for reason, asked in seen} == {
        ("This computer has no room for it. It needs 1 MB.", "stop")
    }
    assert held.asked == ["stop", "start", "destroy"]
    assert _has_lora(work)
    assert _job_row(work) == ("completed", "Completed")


def test_a_lora_the_machine_does_not_send_is_asked_for_again_later(
    work, held, monkeypatch
):
    asked_at = []

    class Late(FakeToolkit):
        def download(self, remote_path, local_path):
            if remote_path.endswith(LORA):
                asked_at.append(held.clock.now)
                if len(asked_at) <= 2 * runner.COLLECT_TRIES:
                    raise runner.requests.HTTPError("test-not-there-yet")
            super().download(remote_path, local_path)

    monkeypatch.setattr(runner, "Toolkit", Late)
    assert runner.run(work["config"]) == 0
    assert held.asked == ["stop", "start", "stop", "start", "destroy"]
    # Each hold is at least the first wait: no machine started over and over.
    first_try, second_try = asked_at[runner.COLLECT_TRIES], asked_at[-1]
    assert first_try - asked_at[0] >= runner.HOLD_WAIT_S
    assert second_try - first_try >= runner.HOLD_WAIT_S
    assert _job_row(work) == ("completed", "Completed")


def test_stop_gives_up_a_lora_that_waits_on_the_machine(work, held):
    held.free = 0

    def on_sleep():
        if runner.holding(_job_row(work)[1]):
            AiToolkitPlugin._set_stop_flag(work["handle"]["sqlite_db_path"], JOB)

    held.clock.on_sleep = on_sleep
    assert runner.run(work["config"]) == 0
    assert held.asked == ["stop", "destroy"]
    assert _job_row(work) == ("stopped", "Stopped")


def test_a_lora_nobody_makes_room_for_is_given_up_after_a_week(work, held):
    held.free = 0
    began = held.clock.now
    assert runner.run(work["config"]) == 1
    waited = held.clock.now - began
    assert waited == pytest.approx(runner.RECONNECT_GIVE_UP_S, abs=600)
    assert held.asked == ["stop", "destroy"]
    status, info = _job_row(work)
    assert status == "error"
    assert "for 7 days" in info and "no room" in info


def test_a_restarted_machine_out_of_reach_is_stopped_between_the_tries(
    work, held, monkeypatch
):
    held.free = 0  # one hold, so the machine is started again to collect
    first, billed = [], []

    def connect(*args):
        if not first:
            first.append(True)
            return FakeTunnel()
        held.clock.now += 600  # ten minutes for the UI to answer
        billed.append(600)
        raise runner.RunFailed("test-no-ssh")

    def on_sleep():
        if "start" not in held.asked and runner.holding(_job_row(work)[1]):
            held.free = 100
        elif held.machine["actual_status"] == "running" and billed:
            billed.append(runner.RECONNECT_WAIT_S)

    monkeypatch.setattr(runner, "_connect", connect)
    held.clock.on_sleep = on_sleep
    began = held.clock.now
    assert runner.run(work["config"]) == 1
    waited = held.clock.now - began
    assert waited == pytest.approx(runner.RECONNECT_GIVE_UP_S, rel=0.01)
    assert held.asked[-2:] == ["stop", "destroy"]
    # A week out of reach costs a few tries, not a week of the GPU.
    assert 5 <= held.asked.count("start") <= 20
    assert sum(billed) < 4 * 3600
    assert "for 7 days" in _job_row(work)[1]


def test_a_machine_still_training_is_not_stopped_while_it_is_out_of_reach(
    work, held, monkeypatch
):
    DroppingToolkit.dropped = False
    tries = []

    def connect(*args):
        tries.append(True)
        if 1 < len(tries) < 5:
            raise runner.RunFailed("test-no-ssh")
        return FakeTunnel()

    monkeypatch.setattr(runner, "Toolkit", DroppingToolkit)
    monkeypatch.setattr(runner, "_connect", connect)
    assert runner.run(work["config"]) == 0
    assert held.asked == ["destroy"]
    assert _job_row(work) == ("completed", "Completed")


def test_a_connection_that_keeps_dropping_stops_the_machine_for_a_while(
    work, held, monkeypatch
):
    drops = []

    class Dropping(FakeToolkit):
        def download(self, remote_path, local_path):
            if remote_path.endswith(LORA) and len(drops) < runner.COLLECT_DROPS:
                drops.append(held.clock.now)
                raise runner.requests.ConnectionError("test-dropped")
            super().download(remote_path, local_path)

    monkeypatch.setattr(runner, "Toolkit", Dropping)
    assert runner.run(work["config"]) == 0
    assert held.asked == ["stop", "start", "destroy"]
    assert held.clock.now - drops[-1] >= runner.HOLD_WAIT_S
    assert _has_lora(work)
    assert _job_row(work) == ("completed", "Completed")


def test_a_running_machine_with_no_way_in_counts_as_billing(monkeypatch):
    monkeypatch.setattr(runner, "time", Clock())
    monkeypatch.setattr(runner, "_stopping", False)
    for status, expected in (
        ("running", runner.RunFailed),
        ("loading", runner.NotStarted),
    ):
        found = {"actual_status": status}
        monkeypatch.setattr(vast_ai, "instance", lambda key, i: dict(found))
        with pytest.raises(runner.RunFailed) as failed:
            runner._wait_running("test-vast-key", 7, lambda text: None)
        assert type(failed.value) is expected


def test_a_machine_that_will_not_stop_is_asked_again(work, held, monkeypatch):
    held.free = 0
    stop, refused = vast_ai.stop_instance, []

    def busy(key, i):
        if len(refused) < 2:
            refused.append(i)
            raise vast_ai.VastRefused("test-busy", 503)
        stop(key, i)
        held.free = 100

    monkeypatch.setattr(vast_ai, "stop_instance", busy)
    assert runner.run(work["config"]) == 0
    assert refused == [7, 7]
    assert held.asked == ["stop", "start", "destroy"]
    assert _has_lora(work)


def test_a_preview_or_log_that_cannot_be_saved_does_not_end_the_run(
    work, held, monkeypatch
):
    class NoRoomForPreviews(FakeToolkit):
        def download(self, remote_path, local_path):
            if remote_path.endswith(".jpg"):
                raise OSError(errno.ENOSPC, "test-no-space")
            super().download(remote_path, local_path)

    monkeypatch.setattr(runner, "Toolkit", NoRoomForPreviews)
    # A folder where the log file goes: every write to it fails.
    os.makedirs(work["handle"]["log_path"])
    assert runner.run(work["config"]) == 0
    assert held.asked == ["destroy"]
    assert _has_lora(work)


def test_a_failed_download_leaves_no_half_file(work):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            yield b"half"
            raise runner.requests.ConnectionError("test-dropped")

    toolkit = runner.Toolkit(1, "test0")
    toolkit.session = SimpleNamespace(get=lambda *a, **k: Response())
    save_root = work["handle"]["save_root"]
    with pytest.raises(runner.requests.ConnectionError):
        toolkit.download(f"{FakeToolkit.remote}/{LORA}", os.path.join(save_root, LORA))
    assert os.listdir(save_root) == []


# ── a signal, a fault, and Stop while the machine is out of reach ────────────


def test_a_signal_leaves_the_machine_to_the_next_runner(work, held, monkeypatch):
    class Training(FakeToolkit):
        def get(self, path, **params):
            if path == "/api/jobs":
                runner._on_signal(15, None)  # this computer shuts down
                return {"status": "running", "step": 3, "info": "Training"}
            return super().get(path, **params)

    monkeypatch.setattr(runner, "Toolkit", Training)
    assert runner.run(work["config"]) == 1
    assert held.asked == []
    assert _job_row(work)[0] not in ("error", "stopped", "completed")

    monkeypatch.setattr(runner, "_stopping", False)
    monkeypatch.setattr(runner, "Toolkit", FakeToolkit)
    assert runner.run(work["config"]) == 0
    assert held.asked == ["destroy"]
    assert _job_row(work) == ("completed", "Completed")


def test_a_signal_before_the_job_is_made_destroys_the_machine(work, held, monkeypatch):
    def connect(*args):
        runner._on_signal(15, None)
        runner._check_signal()

    monkeypatch.setattr(runner, "_connect", connect)
    assert runner.run(work["config"]) == 0
    assert held.asked == ["destroy"]


def test_a_fault_in_the_runner_leaves_the_machine_to_the_next_one(
    work, held, monkeypatch
):
    class Broken(FakeToolkit):
        def get(self, path, **params):
            if path == "/api/jobs":
                raise ValueError("test-bug")
            return super().get(path, **params)

    monkeypatch.setattr(runner, "Toolkit", Broken)
    assert runner.run(work["config"]) == 1
    assert held.asked == []
    monkeypatch.setattr(runner, "Toolkit", FakeToolkit)
    assert runner.run(work["config"]) == 0
    assert held.asked == ["destroy"]
    assert _has_lora(work)


@pytest.mark.parametrize("boots", ["loading", "vast-down"])
def test_stop_ends_the_wait_for_a_machine_that_does_not_start(
    work, held, monkeypatch, boots
):
    def connect(order, state, work_dir, key, set_info):
        AiToolkitPlugin._set_stop_flag(work["handle"]["sqlite_db_path"], JOB)
        return runner._wait_running(key, state["instance_id"], set_info)

    def instance(key, i):
        if boots == "vast-down":
            raise vast_ai.VastRefused("test-vast-down", 503)
        return {"actual_status": "loading"}

    monkeypatch.setattr(runner, "_connect", connect)
    monkeypatch.setattr(vast_ai, "instance", instance)
    began = held.clock.now
    assert runner.run(work["config"]) == 0
    assert held.clock.now - began < 60
    assert held.asked == ["destroy"]
    assert _job_row(work) == ("stopped", "Stopped")


@pytest.mark.parametrize("back_after_s", [120, None])
def test_stop_gives_a_machine_out_of_reach_ten_minutes_to_answer(
    work, held, monkeypatch, back_after_s
):
    DroppingToolkit.dropped = False
    began = held.clock.now

    def instance(key, i):
        AiToolkitPlugin._set_stop_flag(work["handle"]["sqlite_db_path"], JOB)
        if back_after_s is None or held.clock.now - began < back_after_s:
            raise vast_ai.VastRefused("test-offline")
        return dict(held.machine)

    class Stoppable(DroppingToolkit):
        def __init__(self, port, secret):
            super().__init__(port, secret, status="running")

    monkeypatch.setattr(runner, "Toolkit", Stoppable)
    monkeypatch.setattr(vast_ai, "instance", instance)
    assert runner.run(work["config"]) == 0
    assert held.asked == ["destroy"]
    assert _job_row(work) == ("stopped", "Stopped")
    # Back in time, its checkpoints came home; out of reach, it ends anyway.
    assert _has_lora(work) is (back_after_s is not None)
    if back_after_s is None:
        waited = held.clock.now - began
        assert waited == pytest.approx(runner.STOP_REACH_S, abs=120)
