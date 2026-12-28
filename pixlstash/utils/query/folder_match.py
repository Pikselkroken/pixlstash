"""The one spelling of "this path is under that folder", in SQL and in Python.

The duplicate queue's folder scope, the sidebar stats' folder filter and the
insights widening check all ask it, and they have to agree: a widening check
that approves ``/library/photos`` while the queue also takes
``/library/Photos`` hands the owner a scope that holds more than it says.

Both halves compare **case-sensitively** and accept **either separator** after
the folder, so ``/a/b`` takes ``/a/b/x`` and ``/a/b\\x`` but not ``/a/bc`` or
``/a/B/x``. SQLite's ``LIKE`` folds ASCII case, which is why the SQL half is a
``GLOB``, which is case-sensitive.
"""

from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import ColumnElement, UnaryExpression

_SEPARATORS = ("/", "\\")
# GLOB's wildcards, each made literal by wrapping it in a one-character class.
# A backslash is not special to GLOB, and a lone "]" is literal.
_GLOB_LITERAL = str.maketrans({"*": "[*]", "?": "[?]", "[": "[[]"})


def _folder(folder: str) -> str:
    """*folder* without trailing separators; a root becomes ``""``."""
    return str(folder).rstrip("/\\")


def path_under_folder(path: str, folder: str) -> bool:
    """Whether *path* lies somewhere below *folder* (not *folder* itself)."""
    base = _folder(folder)
    return path.startswith(tuple(base + sep for sep in _SEPARATORS))


def under_folder_clause(column, folder: str) -> ColumnElement:
    """SQL twin of :func:`path_under_folder` for *column*."""
    pattern = _folder(folder).translate(_GLOB_LITERAL) + "[/\\]*"
    # The unary "+" keeps SQLite from serving this from an index on *column*. A
    # folder view shows one page in date or score order, read from that order's
    # own index. In a database that holds ANALYZE statistics SQLite would take
    # the path index instead, and collect and sort the whole folder per page.
    unindexed = UnaryExpression(column, operator=operators.custom_op("+"))
    return unindexed.op("GLOB")(pattern)


def directly_in_folder_clause(column, folder: str) -> ColumnElement:
    """*column* is below *folder* with no further separator: its own files."""
    nested = _folder(folder).translate(_GLOB_LITERAL) + "[/\\]*[/\\]*"
    return under_folder_clause(column, folder) & ~column.op("GLOB")(nested)
