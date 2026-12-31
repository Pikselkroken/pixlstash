import base64
import json
import re
from datetime import date, datetime
from typing import Any

from sqlmodel import SQLModel

# Add import for SQLAlchemy CollectionAdapter
try:
    from sqlalchemy.orm.collections import CollectionAdapter
except ImportError:
    CollectionAdapter = None

# An escaped UTF-16 surrogate, which may or may not have its other half beside it.
_ESCAPED_SURROGATE_RE = re.compile(r"\\u[dD][89a-fA-F]")


def storable(document: Any) -> Any:
    """*document* with each half of a cut character replaced by U+FFFD.

    A JSON escape can spell half of a surrogate pair, which is what a cut emoji
    or a file name that is not UTF-8 leaves, and ``json.loads`` keeps it. SQLite,
    a hash and a JSON answer all refuse a string that holds one. JavaScript's
    ``toWellFormed`` replaces them the same way.

    Args:
        document: What ``json.loads`` returned. Returned as it is when no
            string in it is cut.

    Raises:
        RecursionError: It nests too deeply to write.
    """
    plain = json.dumps(document, ensure_ascii=False)
    try:
        plain.encode("utf-8")
    except UnicodeEncodeError:
        # UTF-16 joins two halves that belong together, so a whole emoji stays.
        whole = plain.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        return json.loads(whole)
    return document


def loads_storable(text: str) -> Any:
    """``json.loads`` for a file somebody else wrote: see :func:`storable`.

    Args:
        text: The JSON, itself decoded from valid UTF-8, so only an escape can
            spell half a character.

    Raises:
        ValueError: The text is not JSON.
        RecursionError: It nests too deeply to read.
    """
    document = json.loads(text)
    return storable(document) if _ESCAPED_SURROGATE_RE.search(text) else document


def safe_model_dict(obj) -> dict:
    """Recursively create a safe, serializable dict from any SQLModel instance, dict, or SQLAlchemy adapter.

    Args:
        obj: An SQLModel instance, dict, list, or any primitive value to serialize.

    Returns:
        A JSON-safe dict (or list/primitive) representation of obj.
        - bytes fields are encoded as base64 strings.
        - Fields ending with '_' are treated as JSON/text and their key has the trailing '_' stripped.
        - Recurses into SQLModel relationships, lists, dicts, and SQLAlchemy collection adapters.
    """
    if CollectionAdapter and isinstance(obj, CollectionAdapter):
        return [safe_model_dict(v) for v in list(obj)]
    if isinstance(obj, dict):
        result = {}
        for k, v in obj.items():
            result[k] = safe_model_dict(v)
        return result
    if isinstance(obj, list):
        return [safe_model_dict(v) for v in obj]
    if isinstance(obj, (int, float, str, bool)) or obj is None:
        return obj
    if isinstance(obj, (datetime, date)):
        return obj
    result = {}
    for field, value in obj.__dict__.items():
        if field.startswith("_sa"):
            continue
        if isinstance(value, bytes):
            result[field] = base64.b64encode(value).decode("utf-8")
        elif field.endswith("_") and isinstance(value, str):
            try:
                result[field[:-1]] = json.loads(value)
            except Exception:
                result[field[:-1]] = value
        elif CollectionAdapter and isinstance(value, CollectionAdapter):
            result[field] = [safe_model_dict(v) for v in list(value)]
        elif isinstance(value, SQLModel):
            result[field] = safe_model_dict(value)
        elif isinstance(value, list):
            result[field] = [safe_model_dict(v) for v in value]
        elif isinstance(value, dict):
            result[field] = safe_model_dict(value)
        else:
            result[field] = value
    return result
