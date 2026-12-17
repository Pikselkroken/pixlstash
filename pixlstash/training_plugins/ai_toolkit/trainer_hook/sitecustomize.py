"""The trainer's CUDA allocator peaks, and its preview LoRA, for PixlStash.

PixlStash polls what a trainer holds every second or more, and a preview's VAE
decode holds gigabytes for less than that before ai-toolkit empties its cache,
so a poll misses the moment a run is most likely to run out of memory. The
trainer is started with this directory on ``PYTHONPATH``, so Python imports
this file at start-up. Once the process has a CUDA context, a thread appends a
line a few times a second to ``<TRAINER_PEAKS_DIR>/<pid>.log``: the most
the allocator reserved since the last line, then what it reserves now, in MB.
The allocator's own peak cannot miss a spike between two lines.

No peaks are written without ``TRAINER_PEAKS_DIR``; the preview-LoRA patch
below is installed in every trainer. A ``sitecustomize`` this one
shadows (the interpreter's own) is imported after it, as it would have been.
Reading resets torch's peak memory counters, which ai-toolkit's training code
does not read.

It also loads a recipe's ``model.inference_lora_path`` where ai-toolkit's model
class does not: a LoRA switched on only while previews are drawn, such as the
Turbo LoRA that makes Krea 2 Raw's previews look like Krea 2 Turbo, which is
what a Raw LoRA is run on. ai-toolkit's ``BaseModel.generate_images`` turns
that LoRA on and off around every preview, but only some model classes load it
(not Krea 2, as of 0.13.44), and without it the first preview raises on None.
The patch acts only in that state, so a model class that loads the LoRA itself
is left alone.
"""

import functools
import importlib.machinery
import importlib.util
import os
import sys
import threading
import time

_TICK_S = 0.25
# The ai-toolkit module whose BaseModel.generate_images draws every preview.
_BASE_MODEL = "toolkit.models.base_model"


def _write_peaks(path: str) -> None:
    while True:
        time.sleep(_TICK_S)
        torch = sys.modules.get("torch")
        try:
            if torch is None or not torch.cuda.is_initialized():
                continue
            peak = torch.cuda.max_memory_reserved()
            torch.cuda.reset_peak_memory_stats()
            now = torch.cuda.memory_reserved()
        except AttributeError:
            continue  # torch is still being imported
        except Exception as exc:  # never take the trainer down over a reading
            print(f"PixlStash stopped reading memory peaks: {exc}", file=sys.stderr)
            return
        try:
            with open(path, "a", encoding="ascii") as out:
                out.write(f"{peak >> 20} {now >> 20}\n")
        except OSError as exc:
            print(f"PixlStash cannot write {path}: {exc}", file=sys.stderr)
            return


def _attach_preview_lora(model) -> None:
    """Load *model*'s ``inference_lora_path`` as an inactive LoRA on its transformer.

    The LoRA is applied over the quantised, offloaded transformer, as the LoRA
    being trained is, and ``generate_images`` switches it on for previews only.
    A local file or a Hugging Face ``owner/repo/file`` path, as ai-toolkit
    reads its adapters. A weight for a bare parameter rather than a layer
    (Krea 2's final modulation, which Turbo moves by 0.1%) cannot be a LoRA
    layer and is left out, by name. If the LoRA cannot be loaded, or another
    weight matches no layer, the previews are drawn without it and the
    trainer's output says why. Imported here: this file runs at every
    interpreter start-up, before ai-toolkit is importable.
    """
    path = model.model_config.inference_lora_path
    try:
        import torch
        from huggingface_hub import hf_hub_download
        from safetensors.torch import load_file
        from toolkit.config_modules import NetworkConfig
        from toolkit.lora_special import LoRASpecialNetwork

        local = path
        if not os.path.exists(local):
            owner, repo, filename = path.split("/", 2)
            local = hf_hub_download(f"{owner}/{repo}", filename)
        # ComfyUI's key prefix to diffusers', which ai-toolkit's loader reads.
        state = {
            key.replace("diffusion_model.", "transformer.", 1): value
            for key, value in load_file(local).items()
        }
        bare = sorted(
            {
                key.rsplit(".lora_", 1)[0]
                for key in state
                if _is_bare_parameter(model.model, key.rsplit(".lora_", 1)[0], torch)
            }
        )
        state = {k: v for k, v in state.items() if k.rsplit(".lora_", 1)[0] not in bare}
        # The largest rank: ai-toolkit pads a smaller layer with zeros, which
        # keeps it exact, but cuts a larger one down to the network's rank.
        rank = max(
            (v.shape[0] for k, v in state.items() if k.endswith("lora_A.weight")),
            default=None,
        )
        if rank is None:
            raise ValueError("it holds no lora_A weights")
        extra = {}
        if hasattr(model, "target_lora_modules"):
            extra["target_lin_modules"] = model.target_lora_modules
        network = LoRASpecialNetwork(
            text_encoder=None,
            unet=model.model,
            lora_dim=rank,
            multiplier=1.0,
            alpha=rank,
            train_unet=True,
            train_text_encoder=False,
            network_config=NetworkConfig(
                type="lora", linear=rank, linear_alpha=rank, transformer_only=False
            ),
            network_type="lora",
            # Every layer the file holds: a Turbo extract also changes the
            # timestep, text and in/out layers outside the blocks.
            transformer_only=False,
            is_transformer=model.is_transformer,
            **extra,
        )
        # apply_to registers the layers load_weights fills. Checked on the CPU
        # before it reaches the GPU; any failure from here unhooks every layer,
        # so nothing of it stays on the transformer or holds memory.
        network.apply_to(None, model.model, apply_text_encoder=False, apply_unet=True)
        ready = False
        try:
            unmatched = network.load_weights(state)
            if unmatched:
                raise ValueError(f"{len(unmatched)} of its weights match no layer")
            network.force_to(model.device_torch, dtype=model.torch_dtype)
            network._update_torch_multiplier()
            network.eval()
            ready = True
        finally:
            if not ready:
                for layer in network.get_all_modules():
                    layer.org_module[0].forward = layer.org_forward
    except Exception as exc:  # a preview without the LoRA beats a failed run
        print(
            f"PixlStash draws previews without the preview LoRA {path}: {exc}",
            file=sys.stderr,
        )
        # generate_images only touches the LoRA while this is set.
        model.model_config.inference_lora_path = None
        return
    model.assistant_lora = network
    left_out = f", without {', '.join(bare)}" if bare else ""
    print(f"PixlStash loaded the preview LoRA {path}{left_out}", file=sys.stderr)


def _is_bare_parameter(root, name: str, torch) -> bool:
    """Whether *name* (``transformer.a.b``) is a parameter of *root*, not a layer."""
    owner, _, attr = name.partition(".")[2].rpartition(".")
    try:
        return isinstance(getattr(root.get_submodule(owner), attr), torch.nn.Parameter)
    except AttributeError:
        return False


def _patch_generate_images(module) -> None:
    """Load a missing preview LoRA before ``BaseModel.generate_images`` needs it."""
    base = getattr(module, "BaseModel", None)
    draw = getattr(base, "generate_images", None)
    if draw is None:
        print(
            "PixlStash cannot load preview LoRAs: ai-toolkit has no "
            "BaseModel.generate_images",
            file=sys.stderr,
        )
        return

    @functools.wraps(draw)
    def generate_images(self, *args, **kwargs):
        if (
            self.model_config.inference_lora_path is not None
            and getattr(self, "assistant_lora", None) is None
        ):
            _attach_preview_lora(self)
        return draw(self, *args, **kwargs)

    base.generate_images = generate_images


class _BaseModelFinder:
    """Patches ai-toolkit's ``BaseModel`` right after its module first runs."""

    @staticmethod
    def find_spec(name, path, target=None):
        if name != _BASE_MODEL:
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path, target)
        if spec is None or spec.loader is None:
            return None
        run = spec.loader.exec_module

        def exec_module(module):
            run(module)
            _patch_generate_images(module)

        spec.loader.exec_module = exec_module
        return spec


def _start() -> None:
    sys.meta_path.insert(0, _BaseModelFinder())
    folder = os.environ.get("TRAINER_PEAKS_DIR")
    if folder:
        path = os.path.join(folder, f"{os.getpid()}.log")
        threading.Thread(
            target=_write_peaks, args=(path,), name="pixlstash-peaks", daemon=True
        ).start()
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.curdir) != here]
    del sys.modules[__name__]
    if importlib.util.find_spec("sitecustomize") is not None:
        importlib.import_module("sitecustomize")


_start()
