"""Rewrite a prompt with the LLM a workflow already loads as its text encoder.

Image models such as Krea 2 (Qwen3-VL), Qwen-Image (Qwen2.5-VL) and Z-Image
(Qwen3) encode their prompt with a chat LLM. ComfyUI's core *Generate Text*
node (``TextGenerateV2``) runs that same encoder as an LLM, so a library with
such a workflow has an LLM without installing one: one loader node, the
generate node and a *Preview as Text* node are submitted to the owner's
ComfyUI, and the preview's text is the answer.
"""

from __future__ import annotations

import secrets
import threading
import time
from typing import Callable, Optional

import requests
from fastapi import HTTPException

from pixlstash.pixl_logging import get_logger
from pixlstash.services import comfy_cloud
from pixlstash.services.comfyui_service import (
    NO_PROXY,
    _extract_history_entry,
    _extract_history_status_and_error,
    _fetch_comfyui_history,
    _submit_comfyui_prompt,
)

logger = get_logger(__name__)

# The loaders whose CLIP a Generate Text node can run, and the inputs each may
# carry: the graph is the owner's ComfyUI's to run, but it is built here, so
# nothing else from the request reaches it.
LLM_LOADERS = {
    "CLIPLoader": {"clip_name", "type", "device"},
    "CLIPLoaderGGUF": {"clip_name", "type"},
}
# Encoders by loader type whose files stop before the layers that write:
# MiniMax H3's Qwen3-VL 32B ends at layer 50 with no final norm or output head,
# so it encodes a prompt and generates commas.
CANNOT_WRITE = {"minimax": "MiniMax H3's text encoder"}

EMBELLISH_INSTRUCTION = (
    "You rewrite prompts for a photorealistic image model. Rewrite the "
    "user's prompt as one richer paragraph of at most 150 words: keep every "
    "fact, every place, every count and every 'exactly one' it gives, and add "
    "concrete materials, textures, furnishings, layout and light that fit it. "
    "Add no people and no text on signs unless the prompt asks for them. "
    "Answer with the rewritten prompt only, no preamble, no quotes."
)
MAX_TOKENS = 400
WAIT_SECONDS = 600
POLL_SECONDS = 1.0


# The rewrites being asked for, by the caller's library and the id it named
# them with, so ``stop`` finds the prompt one of them waits on and never
# another library's.
_asks: dict[tuple[str, str], dict] = {}
_asks_lock = threading.Lock()


class PromptLlmUnavailable(ValueError):
    """The loader given cannot run as an LLM, or ComfyUI made no text."""


class PromptLlmStopped(PromptLlmUnavailable):
    """The owner stopped the rewrite before it answered."""


def generate_graph(loader: dict, prompt: str, instruction: str, seed: int) -> dict:
    """The three-node graph: the loader, Generate Text, Preview as Text."""
    class_type = loader.get("class_type")
    allowed = LLM_LOADERS.get(class_type)
    if allowed is None:
        raise PromptLlmUnavailable(f"{class_type} does not load an LLM text encoder.")
    inputs = {
        name: value
        for name, value in (loader.get("inputs") or {}).items()
        if name in allowed and isinstance(value, str)
    }
    if not inputs.get("clip_name"):
        raise PromptLlmUnavailable("The text encoder loader names no file.")
    if inputs.get("type") in CANNOT_WRITE:
        raise PromptLlmUnavailable(
            f"{CANNOT_WRITE[inputs['type']]} is cut short of the layers that "
            "write text, so it cannot rewrite a prompt."
        )
    return {
        "1": {"class_type": class_type, "inputs": inputs},
        "2": {
            "class_type": "TextGenerateV2",
            "inputs": {
                "clip": ["1", 0],
                "prompt": prompt,
                "max_length": MAX_TOKENS,
                "sampling_mode": "on",
                "sampling_mode.temperature": 0.7,
                "sampling_mode.top_k": 64,
                "sampling_mode.top_p": 0.95,
                "sampling_mode.min_p": 0.05,
                "sampling_mode.repetition_penalty": 1.05,
                "sampling_mode.presence_penalty": 0.0,
                "sampling_mode.seed": seed,
                "thinking": False,
                "use_default_template": True,
                "system_prompt": instruction,
            },
        },
        "3": {"class_type": "PreviewAny", "inputs": {"source": ["2", 0]}},
    }


def preview_text(entry: dict) -> str:
    """The text a finished prompt's *Preview as Text* node showed."""
    for output in (entry.get("outputs") or {}).values():
        text = (output or {}).get("text")
        if isinstance(text, list) and text and isinstance(text[0], str):
            return text[0].strip()
        if isinstance(text, str):
            return text.strip()
    return ""


def embellish(
    base_url: str,
    loader: dict,
    prompt: str,
    prepare: Optional[Callable[[dict], object]] = None,
    ask_id: Optional[str] = None,
    scope: str = "",
) -> str:
    """*prompt* rewritten richer by the LLM *loader* loads, on ComfyUI at
    *base_url*. *prepare* changes the graph in place before it is sent: a run
    loads a file this ComfyUI does not list off PixlStash's shelf, and so must
    this. *ask_id* names the rewrite for :func:`stop` within *scope*, the
    caller's library; one already being asked for is refused. Raises
    :class:`PromptLlmUnavailable` with the reason, :class:`PromptLlmStopped`
    when it was stopped."""
    if comfy_cloud.is_cloud(base_url):
        raise PromptLlmUnavailable(
            "Comfy Cloud hands back pictures, not the text this needs. Pick "
            "another ComfyUI under Run on to rewrite the prompt."
        )
    graph = generate_graph(
        loader, prompt, EMBELLISH_INSTRUCTION, secrets.randbelow(2**32)
    )
    if prepare is not None:
        prepare(graph)
    ask = {"base_url": base_url, "prompt_id": None, "stopped": False}
    key = (scope, ask_id)
    if ask_id:
        with _asks_lock:
            if key in _asks:
                # Taking its place would leave the first one unstoppable.
                raise PromptLlmUnavailable(
                    "A rewrite with this id is already being asked for."
                )
            _asks[key] = ask
    try:
        return _ask(base_url, graph, loader, ask)
    finally:
        if ask_id:
            with _asks_lock:
                if _asks.get(key) is ask:
                    del _asks[key]


def stop(ask_id: str, scope: str = "") -> bool:
    """Stop the rewrite *ask_id* names in *scope*: off ComfyUI's queue, or
    interrupted while it writes. False when no such rewrite is being asked
    for there."""
    with _asks_lock:
        ask = _asks.get((scope, ask_id))
        if ask is None:
            return False
        ask["stopped"] = True
        prompt_id = ask["prompt_id"]
    # Not sent yet: ``_ask`` sees the flag and takes it back itself.
    if prompt_id:
        _drop_prompt(ask["base_url"], prompt_id)
    return True


def _ask(base_url: str, graph: dict, loader: dict, ask: dict) -> str:
    """Submit *graph* and wait for its preview's text."""
    prompt_id = _submit_comfyui_prompt(base_url, graph).get("prompt_id")
    if not prompt_id:
        raise PromptLlmUnavailable("ComfyUI did not take the prompt.")
    with _asks_lock:
        ask["prompt_id"] = prompt_id
        stopped = ask["stopped"]
    if stopped:
        # Stopped while it was being sent: ``stop`` had no prompt to drop.
        _drop_prompt(base_url, prompt_id)
        raise PromptLlmStopped("Stopped.")
    # ponytail: polls history once a second while the request waits; the
    # dialog shows a spinner meanwhile. Follow it over the socket if a long
    # queue ever makes the wait a problem.
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        if ask["stopped"]:
            raise PromptLlmStopped("Stopped.")
        try:
            history = _fetch_comfyui_history(base_url, prompt_id)
        except HTTPException as exc:
            # A busy ComfyUI can drop or be slow on one answer while the run
            # goes on, so only the deadline ends the wait.
            logger.warning(
                "Could not check on embellish prompt %s at %s, asking again: %s",
                prompt_id,
                base_url,
                exc.detail,
            )
            time.sleep(POLL_SECONDS)
            continue
        status, error = _extract_history_status_and_error(history, prompt_id)
        if error or status in {"error", "interrupted"}:
            if ask["stopped"]:
                raise PromptLlmStopped("Stopped.")
            logger.warning(
                "Embellishing a prompt failed on %s: %s", loader.get("inputs"), error
            )
            raise PromptLlmUnavailable(error or "The text run stopped.")
        entry = _extract_history_entry(history, prompt_id)
        if status == "success" or entry.get("outputs"):
            text = preview_text(entry)
            if not text:
                raise PromptLlmUnavailable("The LLM wrote nothing.")
            return text
        time.sleep(POLL_SECONDS)
    raise PromptLlmUnavailable("The LLM took too long to answer.")


def _drop_prompt(base_url: str, prompt_id: str) -> None:
    """Take *prompt_id* off ComfyUI's queue, and interrupt it if it runs.

    Interrupted only when the queue lists it as running: a ComfyUI that
    predates per-prompt interrupts stops whatever runs, which may be someone
    else's picture.
    """
    calls = [("/queue", {"delete": [prompt_id]})]
    try:
        response = requests.get(
            f"{base_url}/queue", timeout=10, allow_redirects=False, proxies=NO_PROXY
        )
        response.raise_for_status()
        running = (response.json() or {}).get("queue_running") or []
        if any(
            isinstance(item, (list, tuple)) and len(item) > 1 and item[1] == prompt_id
            for item in running
        ):
            calls.insert(0, ("/interrupt", {"prompt_id": prompt_id}))
    except (requests.RequestException, ValueError, AttributeError) as exc:
        logger.warning(
            "ComfyUI's queue at %s could not be read, so the stopped rewrite "
            "%s is only taken off the queue and may still write: %s",
            base_url,
            prompt_id,
            exc,
        )
    for path, body in calls:
        try:
            response = requests.post(
                f"{base_url}{path}",
                json=body,
                timeout=10,
                allow_redirects=False,
                proxies=NO_PROXY,
            )
            if response.status_code >= 300:
                logger.warning(
                    "ComfyUI %s for the stopped rewrite %s returned %s: %s",
                    path,
                    prompt_id,
                    response.status_code,
                    (response.text or "").strip()[:200],
                )
        except requests.RequestException as exc:
            logger.warning(
                "ComfyUI %s for the stopped rewrite %s at %s failed: %s",
                path,
                prompt_id,
                base_url,
                exc,
            )
