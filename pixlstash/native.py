"""libpixlstash, PixlStash's own Rust module for decoding and preparing pictures.

The module is required. It decodes and prepares pictures without holding
Python's GIL, and nothing in PixlStash falls back to Pillow when it is
missing (``docs/libpixlstash-plan.md``, rule 6). Import it from here, so a
missing module says what to do about it.
"""

try:
    import libpixlstash
except ImportError as exc:
    raise ImportError(
        f"PixlStash needs the libpixlstash module, which could not be imported "
        f"({exc}). Install it with: pip install libpixlstash"
    ) from exc

__all__ = ["libpixlstash"]
