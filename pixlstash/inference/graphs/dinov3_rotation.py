"""Rotations folded into the PixlStash tagger's weights, for int8 multiplies.

Classic int8 gives an activation one scale for the whole tensor. The tagger's
activations have a few channels far larger than the rest, so one scale costs
every other channel its precision. Multiplying a layer's input by an
orthogonal matrix ``Q``, and its weight by ``Q``'s transpose, leaves the result
unchanged but spreads those channels' size over all channels. Then one scale
fits.

The rotations are folded into the weights, so they cost nothing per picture:

- The residual stream is rotated once, by ``Q``. Every weight that writes into
  it (the patch embedding, the CLS and register tokens, each attention output
  and MLP down projection, with their layer scales) writes ``Q``-rotated
  values. Every weight that reads a layer norm of it (query, key, value and
  MLP up) takes ``Q``'s transpose, with the layer norm's scale and shift
  folded in. ``Q`` keeps the all-ones vector fixed, so a rotated stream keeps
  its mean and a plain layer norm still normalises it exactly.
- Each head's values are rotated by a matrix of their own, folded into the
  value projection's rows and the attention output's columns.
- One multiply by ``Q``'s transpose before the final layer norm brings the
  stream back, so the ``tokens`` output and Grad-CAM are unchanged.

The rotated model gives the original's logits to within float32 rounding.
:func:`~pixlstash.inference.graphs.dinov3.build_int8_tagger` then quantizes
it. No calibration pictures are needed: the rotations are random, from a fixed
seed.
"""

from __future__ import annotations

import numpy as np

#: The seed for the rotations. Any seed works; a fixed one makes the prepared
#: graph the same on every load.
ROTATION_SEED = 0

#: The projections that read a layer norm of the residual stream, by norm.
_READERS = {"norm1": ("q_proj", "k_proj", "v_proj"), "norm2": ("up_proj",)}


def orthogonal_keeping_ones(size: int, rng: np.random.Generator) -> np.ndarray:
    """A random orthogonal ``(size, size)`` matrix ``Q`` with ``Q @ 1 == 1``.

    Then the all-ones row vector is fixed too, so ``x @ Q`` has the same mean
    as ``x`` and ``(x - mean) @ Q == x @ Q - mean``: a layer norm of ``x @ Q``
    is the layer norm of ``x``, rotated.
    """
    q, r = np.linalg.qr(rng.standard_normal((size, size)))
    q = q * np.sign(np.diag(r))
    ones = np.full(size, 1.0 / np.sqrt(size))
    # A reflection that takes q's image of the ones vector back to it.
    moved = q @ ones
    v = moved - ones
    norm = np.linalg.norm(v)
    if norm > 1e-12:
        v = v / norm
        q = q - 2.0 * np.outer(v, v @ q)
    return q


def rotated_weights(
    config: dict, tensors: dict[str, np.ndarray], seed: int = ROTATION_SEED
) -> tuple[dict[str, np.ndarray], np.ndarray]:
    """The tagger's weights with the rotations folded in.

    Args:
        config: The checkpoint's config.
        tensors: Its ``state_dict``; not changed.
        seed: Seed for the rotations.

    Returns:
        The new weights, which ``build_dinov3_tagger`` builds as usual, and
        ``Q``, which it needs as ``stream_rotation``.
    """
    hidden = int(config["hidden_size"])
    heads = int(config["num_attention_heads"])
    head_dim = hidden // heads
    rng = np.random.default_rng(seed)
    q = orthogonal_keeping_ones(hidden, rng)
    # Each weight is changed in float64 and stored back as float32 at once,
    # so the copy costs the tagger's size once, not twice over.
    w = dict(tensors)

    def get(name: str, default_rows: int | None = None) -> np.ndarray:
        if name not in w and default_rows is not None:
            return np.zeros(default_rows)
        return np.asarray(w[name], np.float64)

    def put(name: str, value: np.ndarray) -> None:
        w[name] = value.astype(np.float32)

    embed = "features.embeddings"
    put(
        f"{embed}.patch_embeddings.weight",
        np.einsum("i...,ij->j...", get(f"{embed}.patch_embeddings.weight"), q),
    )
    for name in ("patch_embeddings.bias", "cls_token", "register_tokens"):
        put(f"{embed}.{name}", get(f"{embed}.{name}") @ q)

    for layer in range(int(config["num_hidden_layers"])):
        block = f"features.model.layer.{layer}"
        attn = f"{block}.attention"
        mlp = f"{block}.mlp"
        for norm, readers in _READERS.items():
            gamma = get(f"{block}.{norm}.weight")
            beta = get(f"{block}.{norm}.bias")
            for reader in readers:
                stem = f"{attn}.{reader}" if norm == "norm1" else f"{mlp}.{reader}"
                weight = get(f"{stem}.weight")
                put(f"{stem}.bias", get(f"{stem}.bias", len(weight)) + weight @ beta)
                put(f"{stem}.weight", (weight * gamma[None, :]) @ q)
            put(f"{block}.{norm}.weight", np.ones(hidden))
            put(f"{block}.{norm}.bias", np.zeros(hidden))

        # Each head's values, rotated by its own matrix.
        per_head = np.zeros((hidden, hidden))
        for head in range(heads):
            part = slice(head * head_dim, (head + 1) * head_dim)
            per_head[part, part], _ = np.linalg.qr(
                rng.standard_normal((head_dim, head_dim))
            )
        put(f"{attn}.v_proj.weight", per_head.T @ get(f"{attn}.v_proj.weight"))
        put(f"{attn}.v_proj.bias", get(f"{attn}.v_proj.bias", hidden) @ per_head)
        o_proj = get(f"{attn}.o_proj.weight") @ per_head

        for stem, weight, scale in (
            (f"{attn}.o_proj", o_proj, f"{block}.layer_scale1.lambda1"),
            (
                f"{mlp}.down_proj",
                get(f"{mlp}.down_proj.weight"),
                f"{block}.layer_scale2.lambda1",
            ),
        ):
            lam = get(scale)
            bias = get(f"{stem}.bias", len(weight))
            put(f"{stem}.weight", q.T @ (lam[:, None] * weight))
            put(f"{stem}.bias", (lam * bias) @ q)
            put(scale, np.ones(hidden))

    return w, q.astype(np.float32)
