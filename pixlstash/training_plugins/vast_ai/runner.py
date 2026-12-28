"""One rented run, end to end: rent, train, collect, destroy (#4581).

Launched by :class:`~pixlstash.training_plugins.vast_ai.VastAiToolkitPlugin`
in place of ai-toolkit's ``run.py``, with the same argv
(``runner.py <config> --log <log>``), in its own process group so it outlives
a PixlStash restart.

1. **Rent** the quoted offer with Ostris's ai-toolkit image. Its start-up
   script sets the UI's password (:data:`AUTH_ENV`), a fresh secret for this
   run, starts the UI, and arms the idle watchdog: when PixlStash has not been
   heard from for the owner's timeout, the machine destroys itself with the
   per-instance key Vast gives it, never the owner's.
2. **Connect** through an SSH tunnel to the UI's port, with a key pair made
   for this run and attached to this machine only. The UI's port is never
   opened to the internet. The tunnel's remote command is the heartbeat: it
   touches :data:`HEARTBEAT_FILE` for each line the runner sends, and ends
   when the runner does.
3. **Train**: upload the dataset, create the job from the config PixlStash
   rendered, start it, and mirror its status, log, loss log, checkpoints and
   samples into the run's local files.
4. **Destroy** the machine, always: on success, failure, Stop, a signal, or a
   run far past its estimate. A stopped machine still bills storage, so it is
   never only stopped.

The runner's own log goes to its stdout (``trainer_output.log``). The secret,
the private key and the Vast key never reach it.
"""

from __future__ import annotations

import os
import sys

if __name__ == "__main__" and not __package__:
    # Run as a script, so the package root is put on the path before anything
    # of PixlStash is imported (the trainer's environment carries no
    # PYTHONPATH).
    sys.path.insert(
        0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
    )

import argparse  # noqa: E402
import contextlib  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import secrets  # noqa: E402
import shutil  # noqa: E402
import signal  # noqa: E402
import socket  # noqa: E402
import sqlite3  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from urllib.parse import quote  # noqa: E402

import requests  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)

from pixlstash.services import vast_ai  # noqa: E402
from pixlstash.trusted_sqlite import create_private_file  # noqa: E402

logger = logging.getLogger("pixlstash.vast_runner")

ORDER_FILENAME = "vast-order.json"
STATE_FILENAME = "vast-state.json"
KEY_FILENAME = "vast-ssh-key"
KNOWN_HOSTS_FILENAME = "vast-known-hosts"
SSH_LOG_FILENAME = "vast-ssh.log"

AUTH_ENV = "AI_TOOLKIT_AUTH"
HEARTBEAT_FILE = "/root/.pixlstash-alive"
REMOTE_ROOT = "/app/ai-toolkit"
REMOTE_OUTPUT = f"{REMOTE_ROOT}/output"
REMOTE_DATASETS = f"{REMOTE_ROOT}/datasets"

POLL_S = 15.0
FILES_EVERY_S = 60.0
# Pulling the 6.6 GB image and booting can take a while on a slow host.
BOOT_TIMEOUT_S = 30 * 60
SSH_TIMEOUT_S = 10 * 60
UI_TIMEOUT_S = 15 * 60
STOP_TIMEOUT_S = 180
UPLOAD_BATCH = 20
HTTP_TIMEOUT_S = 60
# The remote loop ends when no heartbeat line comes for this long, so a hung
# runner drops the tunnel rather than keep the machine alive.
HEARTBEAT_READ_S = 300
BEAT_EVERY_S = 30.0

_stopping = False


class RunFailed(Exception):
    """The run cannot go on; the text is the run's error for the owner."""


# ── Files in the work dir ────────────────────────────────────────────────────


def _read_json(path: str) -> dict:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _write_private_json(path: str, data: dict) -> None:
    """Write *data* readable by this account only (it holds the secret)."""
    staged = f"{path}.new"
    try:
        os.unlink(staged)
    except FileNotFoundError:
        logger.debug("No unfinished %s to remove.", staged)
    with os.fdopen(create_private_file(staged, strict=True), "w") as handle:
        json.dump(data, handle)
    os.replace(staged, path)


def _load_state(work_dir: str) -> dict:
    try:
        return _read_json(os.path.join(work_dir, STATE_FILENAME))
    except FileNotFoundError:
        return {}


def _save_state(work_dir: str, state: dict) -> None:
    _write_private_json(os.path.join(work_dir, STATE_FILENAME), state)


def _set_job(sqlite_db_path: str, job_id: str, **fields) -> None:
    """Write the local ``Job`` row the run's progress is read from."""
    if not fields:
        return
    columns = ", ".join(f"{name} = ?" for name in fields)
    try:
        conn = sqlite3.connect(sqlite_db_path, timeout=30.0)
        try:
            conn.execute(
                f"UPDATE Job SET {columns} WHERE id = ?", (*fields.values(), job_id)
            )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("Could not write %s to job %s: %s", sorted(fields), job_id, exc)


def _stop_requested(sqlite_db_path: str, job_id: str) -> bool:
    try:
        conn = sqlite3.connect(sqlite_db_path, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT stop FROM Job WHERE id = ?", (job_id,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("Could not read the stop flag of job %s: %s", job_id, exc)
        return False
    return bool(row and row[0])


def _new_ssh_key(work_dir: str) -> str:
    """Make this run's key pair; the private half stays in the work dir."""
    private = Ed25519PrivateKey.generate()
    path = os.path.join(work_dir, KEY_FILENAME)
    with os.fdopen(create_private_file(path, strict=True), "wb") as handle:
        handle.write(
            private.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.OpenSSH,
                serialization.NoEncryption(),
            )
        )
    public = private.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    return public.decode("ascii") + " pixlstash-run"


# ── The machine ──────────────────────────────────────────────────────────────


def onstart_script(secret: str, idle_timeout_minutes: int | None) -> str:
    """What Vast runs in place of the image's start command (SSH mode).

    It sets the UI's password, starts Ostris's ``/start.sh`` (the UI and its
    job worker), and, with a timeout, the watchdog.
    """
    if not secret.isalnum():
        raise ValueError("the secret must be letters and digits only")
    lines = [
        "#!/bin/bash",
        f"export {AUTH_ENV}={secret}",
        f"touch {HEARTBEAT_FILE}",
        "nohup /start.sh > /var/log/aitoolkit.log 2>&1 &",
    ]
    if idle_timeout_minutes:
        limit_s = int(idle_timeout_minutes) * 60
        lines.append(
            "nohup bash -c 'while sleep 60; do "
            f"age=$(( $(date +%s) - $(stat -c %Y {HEARTBEAT_FILE}) )); "
            f'if [ "$age" -gt {limit_s} ]; then '
            'curl -s -o /dev/null -w "destroy answered %{http_code}\\n" -X DELETE '
            '-H "Authorization: Bearer $CONTAINER_API_KEY" '
            '-H "Content-Type: application/json" -d "{}" '
            '"https://console.vast.ai/api/v0/instances/$CONTAINER_ID/"; '
            "fi; done' > /var/log/pixlstash-watchdog.log 2>&1 &"
        )
    return "\n".join(lines) + "\n"


def destroy_leftover(work_dir: str) -> None:
    """Destroy the machine a run's state names, if it was never destroyed.

    For a runner that died without its own cleanup. Logged, never raised.
    """
    state = _load_state(work_dir)
    if not state.get("instance_id") or state.get("destroyed"):
        return
    try:
        order = _read_json(os.path.join(work_dir, ORDER_FILENAME))
        _destroy(order, state, work_dir)
    except Exception:
        logging.getLogger(__name__).exception(
            "The Vast.ai machine %s of %s could not be destroyed; destroy it on "
            "Vast.ai's Instances page.",
            state.get("instance_id"),
            work_dir,
        )


def _destroy_labelled(key: str, label: str) -> None:
    """Destroy any machine of this run that a lost answer left unrecorded."""
    for attempt in range(3):
        try:
            for instance_id in vast_ai.instances_labelled(key, label):
                logger.warning("Destroying machine %s, rented unanswered.", instance_id)
                vast_ai.destroy_instance(key, instance_id)
            return
        except vast_ai.VastRefused as exc:
            logger.warning("Looking for machines labelled %r failed: %s", label, exc)
            time.sleep(15 * (attempt + 1))
    logger.error(
        "A machine labelled %r may be rented; check Vast.ai's Instances page.", label
    )


def _vast_key(order: dict) -> str:
    if order.get("key_folder"):
        vast_ai.keep_key_in(order["key_folder"])
    key = vast_ai.read_key()
    if key is None:
        raise RunFailed("Vast.ai is not connected, so nothing can be rented.")
    return key


def _destroy(order: dict, state: dict, work_dir: str, key: str | None = None) -> None:
    """Destroy the run's machine with *key*, the one it was rented with.

    The stored key is read only when none is given (a leftover from a dead
    runner): one deleted or replaced since must not keep a machine alive.
    """
    instance_id = state.get("instance_id")
    if not instance_id or state.get("destroyed"):
        return
    key = key or _vast_key(order)
    for attempt in range(5):
        try:
            vast_ai.destroy_instance(key, instance_id)
            break
        except vast_ai.VastRefused as exc:
            logger.warning(
                "Destroying machine %s failed (try %d): %s",
                instance_id,
                attempt + 1,
                exc,
            )
            time.sleep(10 * (attempt + 1))
    else:
        raise RunFailed(
            f"The rented machine ({instance_id}) could not be destroyed. Destroy it "
            "on Vast.ai's Instances page, or it keeps billing."
        )
    state["destroyed"] = True
    _save_state(work_dir, state)
    logger.info("Machine %s destroyed.", instance_id)


def _wait_running(key: str, instance_id: int, set_info) -> dict:
    deadline = time.monotonic() + BOOT_TIMEOUT_S
    while time.monotonic() < deadline:
        _check_signal()
        found = vast_ai.instance(key, instance_id)
        if found is None:
            raise RunFailed("The rented machine disappeared while it started.")
        status = found.get("actual_status")
        if status == "running" and vast_ai.ssh_endpoint(found):
            return found
        if status in ("exited", "offline"):
            raise RunFailed(f"The rented machine stopped while it started ({status}).")
        set_info(f"Starting the machine on Vast.ai ({status or 'waiting'})…")
        time.sleep(POLL_S)
    raise RunFailed("The rented machine did not start within 30 minutes.")


# ── The tunnel ───────────────────────────────────────────────────────────────


class Tunnel:
    """``ssh -L`` to the UI's port; its remote command is the heartbeat."""

    def __init__(self, host: str, port: int, work_dir: str) -> None:
        self.host = host
        self.port = port
        self.work_dir = work_dir
        self.local_port = _free_port()
        self.process: subprocess.Popen | None = None
        self._beat_lock = threading.Lock()

    def open(self) -> None:
        ssh = shutil.which("ssh")
        if ssh is None:
            raise RunFailed(
                "This computer has no ssh program, which PixlStash needs to reach "
                "the rented machine safely."
            )
        argv = [
            ssh,
            # Never the owner's ~/.ssh/config: no agent or X forwarding to a
            # stranger's machine, no shared connection that outlives the run.
            "-F",
            "none",
            "-a",
            "-x",
            "-o",
            "ControlMaster=no",
            "-o",
            "ControlPath=none",
            "-i",
            os.path.join(self.work_dir, KEY_FILENAME),
            "-p",
            str(self.port),
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            # Vast publishes no host keys: the first key is kept for the run.
            "StrictHostKeyChecking=accept-new",
            "-o",
            f"UserKnownHostsFile={os.path.join(self.work_dir, KNOWN_HOSTS_FILENAME)}",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=4",
            "-o",
            "ConnectTimeout=20",
            "-L",
            f"127.0.0.1:{self.local_port}:127.0.0.1:{vast_ai.UI_PORT}",
            f"root@{self.host}",
            f"while read -t {HEARTBEAT_READ_S} _; do touch {HEARTBEAT_FILE}; done",
        ]
        # A file, not a pipe: ssh's warnings over hours of training would fill
        # a pipe nobody reads until it exits, and then block ssh.
        self.log_path = os.path.join(self.work_dir, SSH_LOG_FILENAME)
        with open(self.log_path, "wb") as log:
            self.process = subprocess.Popen(  # noqa: S603 - argv list, never shell
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=log,
            )
        # Beats on its own, so a long upload or download never lets the
        # remote loop time out.
        threading.Thread(target=self._keep_beating, daemon=True).start()

    def _keep_beating(self) -> None:
        while self.alive():
            self.beat()
            time.sleep(BEAT_EVERY_S)

    def alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def beat(self) -> None:
        """One heartbeat; the remote loop touches the file for it."""
        if not self.alive():
            return
        try:
            with self._beat_lock:
                self.process.stdin.write(b"\n")
                self.process.stdin.flush()
        except (OSError, ValueError) as exc:
            logger.warning("The heartbeat could not be sent: %s", exc)

    def error_text(self) -> str:
        """The end of what ssh wrote, once it has exited."""
        if self.process is None or self.process.poll() is None:
            return ""
        try:
            with open(self.log_path, "rb") as log:
                return log.read()[-2000:].decode("utf-8", "replace").strip()
        except OSError as exc:
            logger.warning("ssh's output could not be read: %s", exc)
            return ""

    def close(self) -> None:
        if self.process is None:
            return
        try:
            with self._beat_lock:
                self.process.stdin.close()
        except OSError as exc:
            logger.debug("Closing the tunnel's input failed: %s", exc)
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ── Ostris's ai-toolkit UI ───────────────────────────────────────────────────


class Toolkit:
    """The UI's API through the tunnel, with the run's password."""

    def __init__(self, local_port: int, secret: str) -> None:
        self.base = f"http://127.0.0.1:{local_port}"
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {secret}"

    def get(self, path: str, **params):
        response = self.session.get(
            f"{self.base}{path}", params=params or None, timeout=HTTP_TIMEOUT_S
        )
        response.raise_for_status()
        return response.json()

    def post(self, path: str, body: dict):
        response = self.session.post(
            f"{self.base}{path}", json=body, timeout=HTTP_TIMEOUT_S
        )
        response.raise_for_status()
        return response.json()

    def upload(self, dataset: str, paths: list[str]) -> None:
        with contextlib.ExitStack() as stack:
            files = [
                (
                    "files",
                    (os.path.basename(path), stack.enter_context(open(path, "rb"))),
                )
                for path in paths
            ]
            response = self.session.post(
                f"{self.base}/api/datasets/upload",
                data={"datasetName": dataset},
                files=files,
                timeout=HTTP_TIMEOUT_S * 10,
            )
            response.raise_for_status()

    def download(self, remote_path: str, local_path: str) -> None:
        """Fetch one file under the UI's roots, written beside and moved over."""
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        staged = f"{local_path}.part"
        with self.session.get(
            f"{self.base}/api/files/{quote(remote_path, safe='')}",
            stream=True,
            timeout=HTTP_TIMEOUT_S,
        ) as response:
            response.raise_for_status()
            with open(staged, "wb") as handle:
                for chunk in response.iter_content(1 << 20):
                    handle.write(chunk)
        os.replace(staged, local_path)


def _wait_for_ui(toolkit: Toolkit, tunnel: Tunnel, set_info) -> None:
    deadline = time.monotonic() + UI_TIMEOUT_S
    while time.monotonic() < deadline:
        _check_signal()
        if not tunnel.alive():
            raise ConnectionError(tunnel.error_text() or "the tunnel closed")
        try:
            toolkit.get("/api/datasets/list")
            return
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 401:
                raise RunFailed(
                    "The trainer on the rented machine did not accept this run's "
                    "password, so PixlStash stopped."
                ) from exc
            logger.info("The trainer's UI answered %s; waiting.", exc)
        except requests.RequestException as exc:
            logger.debug("The trainer's UI is not up yet: %s", type(exc).__name__)
        set_info("Starting ai-toolkit on the rented machine…")
        tunnel.beat()
        time.sleep(POLL_S)
    raise RunFailed("ai-toolkit did not start on the rented machine within 15 minutes.")


def _connect(order: dict, state: dict, work_dir: str, key: str, set_info) -> Tunnel:
    """Attach the key and open the tunnel, retrying while sshd comes up."""
    found = _wait_running(key, state["instance_id"], set_info)
    if not state.get("key_attached"):
        vast_ai.attach_ssh_key(key, state["instance_id"], state["public_key"])
        state["key_attached"] = True
        _save_state(work_dir, state)
    host, port = vast_ai.ssh_endpoint(found)
    deadline = time.monotonic() + SSH_TIMEOUT_S
    last_error = ""
    while time.monotonic() < deadline:
        _check_signal()
        tunnel = Tunnel(host, port, work_dir)
        tunnel.open()
        time.sleep(5)
        if tunnel.alive():
            toolkit = Toolkit(tunnel.local_port, state["secret"])
            try:
                _wait_for_ui(toolkit, tunnel, set_info)
                return tunnel
            except ConnectionError as exc:
                last_error = str(exc)
            except BaseException:
                tunnel.close()
                raise
        else:
            last_error = tunnel.error_text()
        tunnel.close()
        logger.info("SSH to the machine is not ready yet: %s", last_error[-300:])
        set_info("Connecting to the rented machine…")
        time.sleep(POLL_S)
    raise RunFailed(
        f"PixlStash could not reach the rented machine over SSH: {last_error[-200:]}"
    )


# ── The run ──────────────────────────────────────────────────────────────────


def remote_config(config: dict, dataset: str, handle: dict, dataset_dir: str) -> dict:
    """The rendered config with this machine's paths in place of this one's.

    Raises:
        RunFailed: a path of this computer is still in it.
    """
    config = json.loads(json.dumps(config))
    for process in config["config"]["process"]:
        process["training_folder"] = REMOTE_OUTPUT
        process.pop("sqlite_db_path", None)
        for entry in process.get("datasets") or []:
            entry["folder_path"] = f"{REMOTE_DATASETS}/{dataset}"
    text = json.dumps(config)
    for local in (handle["work_dir"], handle["training_folder"], dataset_dir):
        if local and local in text:
            raise RunFailed(
                "The run's config still names a folder on this computer, so it "
                "cannot train on a rented machine."
            )
    return config


def _upload(toolkit: Toolkit, dataset_dir: str, name: str, set_info) -> str:
    dataset = toolkit.post("/api/datasets/create", {"name": name}).get("name") or name
    paths = sorted(
        os.path.join(dataset_dir, entry)
        for entry in os.listdir(dataset_dir)
        if os.path.isfile(os.path.join(dataset_dir, entry))
    )
    if not paths:
        raise RunFailed("The training dataset is empty.")
    for start in range(0, len(paths), UPLOAD_BATCH):
        _check_signal()
        set_info(f"Uploading the dataset ({start} of {len(paths)} files)…")
        toolkit.upload(dataset, paths[start : start + UPLOAD_BATCH])
    logger.info("Uploaded %d files to dataset %s.", len(paths), dataset)
    return dataset


class Mirror:
    """Keeps the run's local files level with the remote job."""

    def __init__(self, toolkit: Toolkit, job_id: str, name: str, handle: dict) -> None:
        self.toolkit = toolkit
        self.job_id = job_id
        self.remote_dir = f"{REMOTE_OUTPUT}/{name}"
        self.save_root = handle["save_root"]
        self.log_path = handle["log_path"]
        self.log_offset: int | None = None
        self.sizes: dict[str, int] = {}
        self.fetched: dict[str, int] = {}

    def log(self) -> None:
        params = {} if self.log_offset is None else {"offset": self.log_offset}
        answer = self.toolkit.get(f"/api/jobs/{self.job_id}/log", **params)
        text = answer.get("log") or ""
        mode = "w" if answer.get("reset") else "a"
        if text or mode == "w":
            os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
            with open(self.log_path, mode, encoding="utf-8") as handle:
                handle.write(text)
        self.log_offset = answer.get("offset")

    def files(self, final: bool = False) -> None:
        """Fetch new checkpoints and samples once their size stops changing;
        *final* fetches every one, and the loss log and config."""
        sizes: dict[str, int] = {}
        for entry in self.toolkit.get(f"/api/jobs/{self.job_id}/files").get(
            "files", []
        ):
            if entry["path"].endswith(".safetensors"):
                sizes[entry["path"]] = int(entry.get("size") or 0)
        for path, size in sizes.items():
            # A checkpoint still being written grows between two polls.
            steady = final or self.sizes.get(path) == size
            if steady and self.fetched.get(path) != size:
                self._fetch(path)
                self.fetched[path] = size
        self.sizes = sizes
        samples = self.toolkit.get(f"/api/jobs/{self.job_id}/samples")
        for path in samples.get("samples", []):
            if path not in self.fetched:
                self._fetch(path)
                self.fetched[path] = 0
        for extra in ("loss_log.db",) + (("config.yaml",) if final else ()):
            self._fetch(f"{self.remote_dir}/{extra}", required=False)

    def _fetch(self, remote_path: str, required: bool = True) -> None:
        if not remote_path.startswith(f"{self.remote_dir}/"):
            logger.warning("Not fetching %s, outside the run's folder.", remote_path)
            return
        relative = remote_path[len(self.remote_dir) + 1 :]
        local = os.path.normpath(os.path.join(self.save_root, relative))
        if not local.startswith(os.path.normpath(self.save_root) + os.sep):
            logger.warning("Not fetching %s, outside the run's folder.", remote_path)
            return
        try:
            self.toolkit.download(remote_path, local)
        except requests.HTTPError as exc:
            if required:
                raise
            logger.debug("%s is not there yet: %s", remote_path, exc)


def _train(order: dict, state: dict, work_dir: str, tunnel: Tunnel, set_job) -> str:
    """Run the job on the machine; answer its last status."""
    handle = order["handle"]
    toolkit = Toolkit(tunnel.local_port, state["secret"])
    config = _read_json(handle["config_path"])
    name = config["config"]["name"]
    if not state.get("remote_job_id"):
        dataset = _upload(
            toolkit,
            order["dataset_dir"],
            f"pixlstash_{handle['job_id'][:8]}",
            lambda text: set_job(info=text),
        )
        job = toolkit.post(
            "/api/jobs",
            {
                "name": name,
                "gpu_ids": "0",
                "job_config": remote_config(
                    config, dataset, handle, order["dataset_dir"]
                ),
            },
        )
        state["remote_job_id"] = job["id"]
        _save_state(work_dir, state)
        toolkit.get(f"/api/jobs/{job['id']}/start")
        toolkit.get("/api/queue/0/start")
        logger.info("Remote job %s started.", job["id"])
    job_id = state["remote_job_id"]
    mirror = Mirror(toolkit, job_id, name, handle)
    started = time.monotonic()
    files_at = 0.0
    while True:
        tunnel.beat()
        if not tunnel.alive():
            raise RunFailed(
                "The connection to the rented machine was lost: "
                f"{tunnel.error_text()[-200:]}"
            )
        row = toolkit.get("/api/jobs", id=job_id) or {}
        status = row.get("status") or "queued"
        set_job(
            status="running",
            info=row.get("info") or "",
            step=int(row.get("step") or 0),
            speed_string=row.get("speed_string") or "",
        )
        mirror.log()
        if status in ("completed", "error", "stopped"):
            set_job(info="Collecting the results from the rented machine…")
            mirror.files(final=True)
            mirror.log()
            return status if status != "error" else f"error:{row.get('info') or ''}"
        if time.monotonic() - files_at >= FILES_EVERY_S:
            mirror.files()
            files_at = time.monotonic()
        overdue = time.monotonic() - started > float(order["max_seconds"])
        if (
            overdue
            or _stopping
            or _stop_requested(handle["sqlite_db_path"], handle["job_id"])
        ):
            toolkit.get(f"/api/jobs/{job_id}/stop")
            _wait_stopped(toolkit, job_id, tunnel)
            set_job(info="Collecting the results from the rented machine…")
            mirror.files(final=True)
            mirror.log()
            if overdue:
                return (
                    "error:The run went far past its estimate, so PixlStash stopped "
                    "it to keep the cost down."
                )
            return "stopped"
        time.sleep(POLL_S)


def _wait_stopped(toolkit: Toolkit, job_id: str, tunnel: Tunnel) -> None:
    """Wait for the trainer to exit; ai-toolkit saves on SIGINT."""
    deadline = time.monotonic() + STOP_TIMEOUT_S
    while time.monotonic() < deadline:
        tunnel.beat()
        row = toolkit.get("/api/jobs", id=job_id) or {}
        if not row.get("pid"):
            return
        time.sleep(5)
    logger.warning("Remote job %s did not exit within %ss.", job_id, STOP_TIMEOUT_S)


def _check_signal() -> None:
    if _stopping:
        raise RunFailed("Stopped.")


def _on_signal(signum, frame) -> None:
    global _stopping
    logger.info("Signal %s: stopping the run.", signum)
    _stopping = True


def run(config_path: str) -> int:
    """The whole rented run; the process's exit code."""
    work_dir = os.path.dirname(os.path.abspath(config_path))
    order = _read_json(os.path.join(work_dir, ORDER_FILENAME))
    handle = order["handle"]

    def set_job(**fields) -> None:
        _set_job(handle["sqlite_db_path"], handle["job_id"], **fields)

    state = _load_state(work_dir)
    if state.get("instance_id") and not state.get("destroyed"):
        # A runner before this one died mid-run: its machine is not trusted.
        _destroy(order, state, work_dir)
        set_job(status="error", info="The run was interrupted; start it again.")
        return 1
    tunnel: Tunnel | None = None
    key: str | None = None
    try:
        key = _vast_key(order)
        state = {"secret": secrets.token_hex(24), "public_key": _new_ssh_key(work_dir)}
        _save_state(work_dir, state)
        set_job(info="Renting a machine on Vast.ai…")
        label = f"PixlStash {handle['job_id']}"
        try:
            state["instance_id"] = vast_ai.create_instance(
                key,
                int(order["offer_id"]),
                disk_gb=int(order["disk_gb"]),
                onstart=onstart_script(
                    state["secret"], order.get("idle_timeout_minutes")
                ),
                label=label,
            )
        except vast_ai.VastRefused as exc:
            if exc.status is None:
                # No answer: Vast may have rented it anyway.
                _destroy_labelled(key, label)
            raise
        _save_state(work_dir, state)
        logger.info(
            "Rented offer %s as machine %s.", order["offer_id"], state["instance_id"]
        )
        tunnel = _connect(order, state, work_dir, key, lambda t: set_job(info=t))
        outcome = _train(order, state, work_dir, tunnel, set_job)
    except RunFailed as exc:
        outcome = "stopped" if _stopping else f"error:{exc}"
    except vast_ai.VastRefused as exc:
        outcome = f"error:{exc}"
    except Exception as exc:
        logger.exception("The rented run failed.")
        outcome = f"error:The rented run failed ({type(exc).__name__})."
    finally:
        if tunnel is not None:
            tunnel.close()
        try:
            _destroy(order, state, work_dir, key)
        except RunFailed as exc:
            outcome = f"error:{exc}"
        except Exception:
            logger.exception("Destroying the machine failed.")
            outcome = (
                "error:The rented machine could not be destroyed. Destroy it on "
                "Vast.ai's Instances page, or it keeps billing."
            )
    if outcome.startswith("error:"):
        set_job(status="error", info=outcome[len("error:") :] or "The run failed.")
        return 1
    set_job(status=outcome, info="Completed" if outcome == "completed" else "Stopped")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One PixlStash run on Vast.ai.")
    parser.add_argument("config")
    parser.add_argument("--log", default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    return run(args.config)


if __name__ == "__main__":
    sys.exit(main())
