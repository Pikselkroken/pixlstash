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
3. **Train**: copy PixlStash's trainer hook over SSH, upload the dataset,
   create the job from the config PixlStash rendered, start it, and mirror
   its status, log, loss log, checkpoints and samples into the run's local
   files.
4. **Destroy** the machine, always: on success, failure, Stop, a signal, or a
   run far past its estimate. A stopped machine still bills storage, so it is
   never only stopped.

The runner's own log goes to its stdout (``trainer_output.log``). The secret,
the private key, the Vast key and the HuggingFace token never reach it.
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
import re  # noqa: E402
import secrets  # noqa: E402
import shutil  # noqa: E402
import signal  # noqa: E402
import socket  # noqa: E402
import sqlite3  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from urllib.parse import quote  # noqa: E402

import requests  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)

from pixlstash.services import huggingface, vast_ai  # noqa: E402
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
# PixlStash's trainer hook, as a local run gets it: without it a recipe's
# preview LoRA (Krea 2 Raw's Turbo) fails the first preview in stock ai-toolkit.
TRAINER_HOOK = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "ai_toolkit",
    "trainer_hook",
    "sitecustomize.py",
)
REMOTE_HOOK_DIR = "/root/pixlstash-hook"
PUT_TIMEOUT_S = 120

POLL_S = 15.0
FILES_EVERY_S = 60.0
# What SQLite writes anew each time it starts a WAL file over.
WAL_HEADER_BYTES = 32
# Reads of the loss log in one poll, if the trainer starts its WAL over meanwhile.
LOSS_LOG_TRIES = 3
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
# How long to keep trying to reach a machine (a laptop asleep, Vast down)
# before the run is given up: the window results wait on a stopped machine.
RECONNECT_GIVE_UP_S = 7 * 86400
RECONNECT_WAIT_S = 60.0
DESTROY_TRIES = 20
# Final collection passes, and the wait between them, for a result listed
# before it can be downloaded.
COLLECT_TRIES = 3
COLLECT_WAIT_S = 10.0
# Reconnects while the dataset goes up before the run is given up.
SETUP_TRIES = 5
# One preview round's worth of files: more than this in one pass is a catch-up
# (after this computer slept, or at the end) worth telling the owner about.
QUIET_FETCHES = 4
# The info line while files come back; :func:`fetch_progress` reads it.
FETCH_INFO = "Bringing back files from the rented machine: {done} of {total}"
_FETCH_RE = re.compile(r"^Bringing back files from the rented machine: (\d+) of (\d+)$")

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


def load_state(work_dir: str) -> dict:
    """The run's saved state on this computer; {} before the first."""
    return _load_state(work_dir)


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


def fetch_progress(info: str | None) -> dict | None:
    """``{"done": k, "total": n}`` while files come back from the machine."""
    match = _FETCH_RE.match((info or "").strip())
    if match is None:
        return None
    return {"done": int(match.group(1)), "total": int(match.group(2))}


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


def onstart_script(
    secret: str,
    idle_timeout_minutes: int | None,
    max_seconds: int,
    hf_token: str | None = None,
) -> str:
    """What Vast runs in place of the image's start command (SSH mode).

    It sets the UI's password, starts Ostris's ``/start.sh`` (the UI and its
    job worker), and the watchdog. The watchdog never touches a machine that
    is training, so a run goes on with PixlStash away. It STOPS the machine
    (its disk, and so the results, kept) when:

    - the run's limit is reached (*max_seconds* since the machine started),
      training or not; or
    - nothing is training and PixlStash has not been heard from for
      *idle_timeout_minutes* (never with None).

    PixlStash starts a stopped machine again to collect, then destroys it.

    *hf_token*, when the owner allowed it, is exported as ``HF_TOKEN`` so the
    trainer can download a model whose licence they accepted.

    ``PYTHONPATH`` names :data:`REMOTE_HOOK_DIR`, where the runner puts the
    trainer hook before it starts the job.
    """
    if not secret.isalnum():
        raise ValueError("the secret must be letters and digits only")
    if hf_token is not None and not huggingface.is_token(hf_token):
        raise ValueError("not a HuggingFace token")
    idle_s = int(idle_timeout_minutes) * 60 if idle_timeout_minutes else 0
    limit_s = int(max_seconds)
    # [r]un.py, so pgrep never matches this loop's own command line.
    watchdog = (
        "start=$(date +%s); while sleep 60; do "
        "now=$(date +%s); "
        f"age=$(( now - $(stat -c %Y {HEARTBEAT_FILE}) )); "
        "reason=; "
        f"if [ $(( now - start )) -gt {limit_s} ]; then reason=limit; "
        f'elif [ {idle_s} -gt 0 ] && [ "$age" -gt {idle_s} ] '
        '&& ! pgrep -f "[r]un\\.py" > /dev/null; then reason=idle; fi; '
        'if [ -n "$reason" ]; then echo "stopping: $reason"; '
        'curl -s -o /dev/null -w "stop answered %{http_code}\\n" -X PUT '
        '-H "Authorization: Bearer $CONTAINER_API_KEY" '
        '-H "Content-Type: application/json" -d "{\\"state\\":\\"stopped\\"}" '
        '"https://console.vast.ai/api/v0/instances/$CONTAINER_ID/"; '
        "sleep 600; fi; done"
    )
    lines = [
        "#!/bin/bash",
        f"export {AUTH_ENV}={secret}",
        # As a local run gets it (the ai-toolkit plugin): without it a large
        # allocation fails beside memory reserved but split.
        "export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True",
        *([f"export HF_TOKEN={hf_token}"] if hf_token else []),
        f"export PYTHONPATH={REMOTE_HOOK_DIR}${{PYTHONPATH:+:$PYTHONPATH}}",
        f"touch {HEARTBEAT_FILE}",
        "nohup /start.sh > /var/log/aitoolkit.log 2>&1 &",
        f"nohup bash -c '{watchdog}' > /var/log/pixlstash-watchdog.log 2>&1 &",
    ]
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


def _destroy_labelled(key: str, label: str, tries: int = 3) -> None:
    """Destroy any machine of this run that a lost answer left unrecorded."""
    for attempt in range(tries):
        try:
            for instance_id in vast_ai.instances_labelled(key, label):
                logger.warning("Destroying machine %s, rented unanswered.", instance_id)
                vast_ai.destroy_instance(key, instance_id)
            return
        except vast_ai.VastRefused as exc:
            logger.warning("Looking for machines labelled %r failed: %s", label, exc)
            if attempt + 1 < tries:
                time.sleep(15 * (attempt + 1))
    logger.error(
        "A machine labelled %r may be rented; check Vast.ai's Instances page.", label
    )


def _hf_token(order: dict) -> str | None:
    """The owner's HuggingFace token, when they allowed rented machines it.

    Raises:
        RunFailed: allowed, but none is stored.
    """
    if not order.get("send_hf_token"):
        return None
    if order.get("key_folder"):
        huggingface.keep_token_in(order["key_folder"])
    token = huggingface.read_token()
    if token is None:
        raise RunFailed(
            "This model needs your HuggingFace token, and none is stored. Add it "
            "in Settings › Training."
        )
    return token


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
    for attempt in range(DESTROY_TRIES):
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
            # Longer each time: a laptop that slept has no network for a while.
            time.sleep(min(30 * (attempt + 1), 600))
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
        try:
            found = vast_ai.instance(key, instance_id)
        except vast_ai.VastRefused as exc:
            if exc.status in (401, 403):
                raise
            # A blip in a boot that can take half an hour is not the end.
            logger.info("Vast.ai did not answer about machine %s: %s", instance_id, exc)
            time.sleep(POLL_S)
            continue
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
        argv = [
            *self._ssh(),
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=4",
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

    def put(self, path: str, remote_dir: str) -> None:
        """Copy the file at *path* into *remote_dir* on the machine."""
        name = os.path.basename(path)
        try:
            with open(path, "rb") as source:
                done = subprocess.run(  # noqa: S603 - argv list, never shell
                    [
                        *self._ssh(),
                        f"root@{self.host}",
                        f"mkdir -p {remote_dir} && cat > {remote_dir}/{name}",
                    ],
                    stdin=source,
                    capture_output=True,
                    timeout=PUT_TIMEOUT_S,
                )
        except subprocess.TimeoutExpired as exc:
            raise RunFailed(
                f"Copying {name} to the rented machine took over {PUT_TIMEOUT_S} s."
            ) from exc
        if done.returncode != 0:
            raise RunFailed(
                f"PixlStash could not copy {name} to the rented machine: "
                f"{done.stderr.decode('utf-8', 'replace').strip()[-500:]}"
            )

    def _ssh(self) -> list[str]:
        """ssh and the options every connection to the machine uses."""
        ssh = shutil.which("ssh")
        if ssh is None:
            raise RunFailed(
                "This computer has no ssh program, which PixlStash needs to reach "
                "the rented machine safely."
            )
        return [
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
            "ConnectTimeout=20",
        ]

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

    def start_of(self, remote_path: str, size: int | None = None) -> bytes:
        """The first *size* bytes of a file still being written (None: all it
        holds now); empty when there is no such file or nothing in it."""
        last = "" if size is None else size - 1
        with self.session.get(
            f"{self.base}/api/files/{quote(remote_path, safe='')}",
            headers={"Range": f"bytes=0-{last}"},
            timeout=HTTP_TIMEOUT_S,
        ) as response:
            if response.status_code in (404, 416):
                return b""
            response.raise_for_status()
            return response.content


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


class Link:
    """The tunnel and the UI client to the run's machine, reopened on loss.

    A lost connection is not a failed run: the machine trains on without
    PixlStash. :meth:`reconnect` waits for the network and Vast, starts the
    machine again if its watchdog stopped it, and reopens the tunnel.
    """

    def __init__(self, order: dict, state: dict, work_dir: str, key: str, set_job):
        self.order = order
        self.state = state
        self.work_dir = work_dir
        self.key = key
        self.set_job = set_job
        self.tunnel: Tunnel | None = None
        self.toolkit: Toolkit | None = None

    def connect(self) -> None:
        self.tunnel = _connect(
            self.order,
            self.state,
            self.work_dir,
            self.key,
            lambda text: self.set_job(info=text),
        )
        self.toolkit = Toolkit(self.tunnel.local_port, self.state["secret"])

    def close(self) -> None:
        if self.tunnel is not None:
            self.tunnel.close()
            self.tunnel = None

    def reconnect(self) -> None:
        """Reach the machine again, however long that takes.

        Raises:
            RunFailed: the machine is gone, the key was refused, or it stayed
                out of reach for :data:`RECONNECT_GIVE_UP_S`.
        """
        self.close()
        instance_id = self.state["instance_id"]
        logger.info("Lost the connection to machine %s; reconnecting.", instance_id)
        self.set_job(info="Reconnecting to the rented machine…")
        deadline = time.time() + RECONNECT_GIVE_UP_S
        while time.time() < deadline:
            _check_signal()
            try:
                found = vast_ai.instance(self.key, instance_id)
            except vast_ai.VastRefused as exc:
                if exc.status in (401, 403):
                    raise RunFailed(str(exc)) from exc
                logger.info("Vast.ai is out of reach (%s); waiting.", exc)
                time.sleep(RECONNECT_WAIT_S)
                continue
            if found is None:
                raise RunFailed(
                    "The rented machine is gone from Vast.ai, so nothing more can "
                    "be collected from it."
                )
            stopped = found.get("intended_status") == "stopped" or found.get(
                "actual_status"
            ) in ("exited", "stopped")
            if stopped:
                logger.info("Machine %s was stopped; starting it again.", instance_id)
                self.set_job(info="Starting the rented machine again to collect…")
                try:
                    vast_ai.start_instance(self.key, instance_id)
                except vast_ai.VastRefused as exc:
                    logger.warning("Starting machine %s failed: %s", instance_id, exc)
                    time.sleep(RECONNECT_WAIT_S)
                    continue
                self.state["restarted"] = True
                _save_state(self.work_dir, self.state)
                # A restarted machine may come back with new host keys.
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(os.path.join(self.work_dir, KNOWN_HOSTS_FILENAME))
            try:
                self.connect()
                return
            except vast_ai.VastRefused as exc:
                # Attaching the key again goes through Vast.ai too: a blip
                # there is waited out like any other.
                if exc.status in (401, 403):
                    raise RunFailed(str(exc)) from exc
                logger.info("Vast.ai is out of reach (%s); waiting.", exc)
                time.sleep(RECONNECT_WAIT_S)
            except RunFailed as exc:
                logger.info("Machine %s not reachable yet: %s", instance_id, exc)
                time.sleep(RECONNECT_WAIT_S)
        raise RunFailed(
            "PixlStash could not reach the rented machine for 7 days, so it gave "
            "the run up."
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
        self.fetched: dict[str, int] = {}
        # Checkpoints the last pass could not download.
        self.missed: list[str] = []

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

    def files(self, final: bool = False, progress=None) -> None:
        """Fetch new samples and the loss log; *final* also every checkpoint
        and the config.

        Checkpoints wait for the end: each is hundreds of MB, and fetched
        mid-run they held up the step count and the previews. *progress*
        is called as ``progress(done, total)`` before each sample or
        checkpoint and once after the last; the loss log and config are not
        counted, so one preview round is its prompts.
        """
        # (path, required, what to remember it by once fetched; None: refetch)
        todo: list[tuple[str, bool, int | None]] = []
        if final:
            for entry in self.toolkit.get(f"/api/jobs/{self.job_id}/files").get(
                "files", []
            ):
                path = entry["path"]
                size = int(entry.get("size") or 0)
                if path.endswith(".safetensors") and self.fetched.get(path) != size:
                    # Not required: one not downloadable yet is tried again
                    # (_collect), never the end of the collection.
                    todo.append((path, False, size))
        samples = self.toolkit.get(f"/api/jobs/{self.job_id}/samples")
        # A sample can be listed a moment before it can be downloaded: not
        # required, so it is tried again on the next poll.
        todo += [
            (path, False, 0)
            for path in samples.get("samples", [])
            if path not in self.fetched
        ]
        todo += [
            (f"{self.remote_dir}/{extra}", False, None)
            for extra in (("config.yaml",) if final else ())
        ]
        counted = sum(mark is not None for _, _, mark in todo)
        done = 0
        self.missed = []
        for path, required, mark in todo:
            if progress is not None and mark is not None:
                progress(done, counted)
                done += 1
            if self._fetch(path, required=required):
                if mark is not None:
                    self.fetched[path] = mark
            elif path.endswith(".safetensors"):
                logger.warning("Checkpoint %s did not come back yet.", path)
                self.missed.append(path)
        if progress is not None:
            progress(counted, counted)
        self._loss_log()

    def _loss_log(self) -> None:
        """Bring the loss log level with the machine's, its newest steps too.

        ai-toolkit keeps it open in WAL mode, so its newest steps (of a new
        run, all of them) are only in ``loss_log.db-wal``. The WAL completes
        the database, as after a crash, if it was not started over since
        before the database was read: its header is then the same. Otherwise
        both are read again, a few times; then the log stays as it was until
        the next poll.
        """
        remote = f"{self.remote_dir}/loss_log.db"
        local = os.path.join(self.save_root, "loss_log.db")
        try:
            with tempfile.TemporaryDirectory() as scratch:
                staged = os.path.join(scratch, "loss_log.db")
                for _ in range(LOSS_LOG_TRIES):
                    header = self.toolkit.start_of(f"{remote}-wal", WAL_HEADER_BYTES)
                    self.toolkit.download(remote, staged)
                    wal = self.toolkit.start_of(f"{remote}-wal")
                    if wal[:WAL_HEADER_BYTES] == header:
                        break
                else:
                    return
                with open(f"{staged}-wal", "wb") as handle:
                    handle.write(wal)
                with (
                    contextlib.closing(sqlite3.connect(staged)) as source,
                    contextlib.closing(sqlite3.connect(local)) as kept,
                ):
                    source.backup(kept)
        except requests.HTTPError as exc:
            logger.debug("%s is not there yet: %s", remote, exc)
        except (requests.RequestException, ConnectionError):
            # OSErrors too, but the connection's: _train reconnects.
            raise
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Could not bring %s up to date: %s", local, exc)

    def _fetch(self, remote_path: str, required: bool = True) -> bool:
        """Download one file of the run's folder; answer whether it came."""
        if not remote_path.startswith(f"{self.remote_dir}/"):
            logger.warning("Not fetching %s, outside the run's folder.", remote_path)
            return False
        relative = remote_path[len(self.remote_dir) + 1 :]
        local = os.path.normpath(os.path.join(self.save_root, relative))
        if not local.startswith(os.path.normpath(self.save_root) + os.sep):
            logger.warning("Not fetching %s, outside the run's folder.", remote_path)
            return False
        try:
            self.toolkit.download(remote_path, local)
        except requests.HTTPError as exc:
            if required:
                raise
            logger.debug("%s is not there yet: %s", remote_path, exc)
            return False
        return True


def _train(order: dict, state: dict, work_dir: str, link: Link, set_job) -> str:
    """Run the job on the machine and collect it; answer its last status.

    A lost connection is reopened (:meth:`Link.reconnect`), so the run goes
    on while this computer sleeps. When the machine had to be started again,
    its watchdog stopped it, so training has ended: the results are collected
    and the run is completed if its final LoRA is among them.
    """
    handle = order["handle"]
    config = _read_json(handle["config_path"])
    name = config["config"]["name"]
    if not state.get("remote_job_id"):
        # A dropped connection during the long upload is reconnected and the
        # upload made again (the same names overwrite), a few times. An HTTP
        # error is no dropped connection: it ends the run, which destroys the
        # machine, rather than repeat while it bills.
        for attempt in range(SETUP_TRIES):
            # Stop between reconnects; a first pass goes on to the job, which
            # the loop below stops cleanly.
            if attempt and _stop_requested(handle["sqlite_db_path"], handle["job_id"]):
                raise RunFailed("Stopped.")
            try:
                link.tunnel.put(TRAINER_HOOK, REMOTE_HOOK_DIR)
                dataset = _upload(
                    link.toolkit,
                    order["dataset_dir"],
                    f"pixlstash_{handle['job_id'][:8]}",
                    lambda text: set_job(info=text),
                )
                job = link.toolkit.post(
                    "/api/jobs",
                    {
                        "name": name,
                        "gpu_ids": "0",
                        "job_config": remote_config(
                            config, dataset, handle, order["dataset_dir"]
                        ),
                    },
                )
                break
            except (
                requests.ConnectionError,
                requests.Timeout,
                ConnectionError,
            ) as exc:
                if attempt + 1 == SETUP_TRIES:
                    raise RunFailed(
                        "The connection to the rented machine kept dropping "
                        "while the dataset went up."
                    ) from exc
                logger.warning("The connection dropped while setting up: %s", exc)
                link.reconnect()
        # A restart while setting up came before training: it is no sign that
        # the watchdog stopped a run.
        state.pop("restarted", None)
        state["remote_job_id"] = job["id"]
        state["train_started_at"] = time.time()
        _save_state(work_dir, state)
        link.toolkit.get(f"/api/jobs/{job['id']}/start")
        link.toolkit.get("/api/queue/0/start")
        logger.info("Remote job %s started.", job["id"])
    job_id = state["remote_job_id"]
    mirror = Mirror(link.toolkit, job_id, name, handle)
    # Wall clock, kept with the run: a sleeping laptop's monotonic clock stops.
    started = float(state.get("train_started_at") or time.time())
    files_at = 0.0

    def keep_up(info: str | None = None) -> dict:
        """The job's status, step and log, mirrored; *info* in place of its own."""
        if not link.tunnel.alive():
            raise ConnectionError(link.tunnel.error_text()[-200:])
        link.tunnel.beat()
        row = link.toolkit.get("/api/jobs", id=job_id) or {}
        set_job(
            status="running",
            info=info if info is not None else row.get("info") or "",
            step=int(row.get("step") or 0),
            speed_string=row.get("speed_string") or "",
        )
        mirror.log()
        return row

    def told(done: int, total: int) -> None:
        """Between downloads: the step count moves, and a catch-up says so
        until the next poll gives the trainer's own line back."""
        if total > QUIET_FETCHES and done < total:
            keep_up(FETCH_INFO.format(done=done, total=total))

    while True:
        try:
            if state.get("restarted"):
                return _collect_after_restart(link, mirror, name, handle, set_job)
            row = keep_up()
            status = row.get("status") or "queued"
            if status in ("completed", "error", "stopped"):
                set_job(info="Collecting the results from the rented machine…")
                got_lora = _collect(
                    mirror, name, handle, set_job, expect_lora=status == "completed"
                )
                if status == "error":
                    return f"error:{row.get('info') or _last_line(handle['log_path'])}"
                if status == "completed" and not got_lora:
                    return (
                        "error:The run finished, but its LoRA could not be "
                        "brought back from the rented machine."
                    )
                return status
            if time.monotonic() - files_at >= FILES_EVERY_S:
                mirror.files(progress=told)
                files_at = time.monotonic()
            overdue = time.time() - started > float(order["max_seconds"])
            if (
                overdue
                or _stopping
                or _stop_requested(handle["sqlite_db_path"], handle["job_id"])
            ):
                set_job(info="Stopping: the rented machine is saving what it has…")
                link.toolkit.get(f"/api/jobs/{job_id}/stop")
                _wait_stopped(link.toolkit, job_id, link.tunnel)
                set_job(info="Collecting the results from the rented machine…")
                _collect(mirror, name, handle, set_job, expect_lora=False)
                if overdue:
                    return (
                        "error:The run reached its limit, so PixlStash stopped it. "
                        "What it had saved is collected."
                    )
                return "stopped"
        except (requests.RequestException, ConnectionError) as exc:
            logger.warning("The rented machine stopped answering: %s", exc)
            link.reconnect()
            mirror.toolkit = link.toolkit
            continue
        time.sleep(POLL_S)


def _collect_after_restart(link: Link, mirror, name: str, handle: dict, set_job) -> str:
    """Collect from a machine its watchdog stopped; answer the outcome."""
    set_job(info="Collecting the results from the rented machine…")
    if _collect(mirror, name, handle, set_job):
        return "completed"
    return (
        "error:The rented machine stopped before the run finished: it reached "
        "the run's limit, or waited too long without PixlStash. What it had "
        "saved is collected."
    )


def _collect(mirror, name: str, handle: dict, set_job, expect_lora=True) -> bool:
    """Bring every result back; answer whether the final LoRA came.

    A checkpoint listed a moment before it can be downloaded is tried again a
    few times, and so is the final LoRA when *expect_lora* (a run that
    finished; a stopped one may have saved none).
    """
    final = os.path.join(handle["save_root"], f"{name}.safetensors")
    for attempt in range(COLLECT_TRIES):
        mirror.files(final=True, progress=_telling(set_job))
        if not mirror.missed and (os.path.exists(final) or not expect_lora):
            break
        if attempt + 1 < COLLECT_TRIES:
            time.sleep(COLLECT_WAIT_S)
    mirror.log()
    return os.path.exists(final)


def _last_line(log_path: str) -> str:
    """The trainer log's last line, for a failure that left no info line."""
    try:
        with open(log_path, "rb") as log:
            log.seek(0, os.SEEK_END)
            log.seek(max(log.tell() - 4000, 0))
            tail = log.read().decode("utf-8", "replace")
    except OSError as exc:
        logger.warning("The trainer log %s could not be read: %s", log_path, exc)
        return ""
    lines = [line.strip() for line in re.split(r"[\r\n]", tail) if line.strip()]
    # The exception over a progress bar printed after it.
    errors = [line for line in lines if "error" in line.lower()]
    return (errors or lines or [""])[-1][:300]


def _telling(set_job):
    """Progress for the final collection: training is over, so only the line."""

    def progress(done: int, total: int) -> None:
        if total <= QUIET_FETCHES:
            return
        if done < total:
            set_job(info=FETCH_INFO.format(done=done, total=total))
        else:
            set_job(info="Collected the results; closing the rented machine…")

    return progress


def _wait_stopped(toolkit: Toolkit, job_id: str, tunnel: Tunnel) -> None:
    """Wait for the trainer to exit; ai-toolkit saves on SIGINT."""
    deadline = time.monotonic() + STOP_TIMEOUT_S
    while time.monotonic() < deadline:
        tunnel.beat()
        row = toolkit.get("/api/jobs", id=job_id) or {}
        # ai-toolkit leaves the pid on a stopped job's row, so its status says
        # it has ended too.
        if not row.get("pid") or row.get("status") in ("stopped", "error", "completed"):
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
    resuming = bool(state.get("instance_id") and not state.get("destroyed"))
    if resuming and not state.get("remote_job_id"):
        # A runner before this one died before the job was made: start over.
        info = "The run was interrupted; start it again."
        try:
            _destroy(order, state, work_dir)
        except RunFailed as exc:
            logger.error("Machine %s left behind: %s", state.get("instance_id"), exc)
            info = str(exc)
        set_job(status="error", info=info)
        return 1
    link: Link | None = None
    key: str | None = None
    try:
        key = _vast_key(order)
        if resuming:
            # A runner before this one stopped (a restart, a reboot): the
            # machine trained on, so pick the run up where it is.
            logger.info("Resuming the run on machine %s.", state["instance_id"])
            link = Link(order, state, work_dir, key, set_job)
            link.reconnect()
            outcome = _train(order, state, work_dir, link, set_job)
            return _finish(order, state, work_dir, key, link, outcome, set_job)
        state = {"secret": secrets.token_hex(24), "public_key": _new_ssh_key(work_dir)}
        _save_state(work_dir, state)
        set_job(info="Renting a machine on Vast.ai…")
        label = f"PixlStash {handle['job_id']}"
        # One a runner rented and died before recording is this run's too.
        # Asked once: the run is not held up by a slow list.
        _destroy_labelled(key, label, tries=1)
        try:
            state["instance_id"] = vast_ai.create_instance(
                key,
                int(order["offer_id"]),
                disk_gb=int(order["disk_gb"]),
                onstart=onstart_script(
                    state["secret"],
                    order.get("idle_timeout_minutes"),
                    int(order["max_seconds"]),
                    _hf_token(order),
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
        link = Link(order, state, work_dir, key, set_job)
        link.connect()
        outcome = _train(order, state, work_dir, link, set_job)
    except RunFailed as exc:
        outcome = "stopped" if _stopping else f"error:{exc}"
    except vast_ai.VastRefused as exc:
        outcome = f"error:{exc}"
    except Exception as exc:
        logger.exception("The rented run failed.")
        outcome = f"error:The rented run failed ({type(exc).__name__})."
    return _finish(order, state, work_dir, key, link, outcome, set_job)


def _finish(order, state, work_dir, key, link, outcome: str, set_job) -> int:
    """Close the tunnel, destroy the machine, write the run's end."""
    if link is not None:
        link.close()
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
