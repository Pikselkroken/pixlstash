"""Keeps smart picture sets (#2148) up to date as the library changes.

A smart set's rule is a ``GET /pictures`` query string, so it is evaluated by
the listing itself (`select_pictures_for_listing`) on a request built from that
string: the set holds what the grid showed for the same filter, by the same
code. The refresher runs it when library events say pictures may have changed,
at most once per :data:`REFRESH_WINDOW_S`, and writes the members through
`services/smart_sets.py`.
"""

import sys
import threading
from typing import Iterable

from fastapi import HTTPException
from starlette.requests import Request

from pixlstash.database import DBPriority
from pixlstash.event_types import EventType
from pixlstash.pixl_logging import get_logger
from pixlstash.services.set_lock_service import set_change_lock
from pixlstash.services.smart_sets import (
    SmartFilterError,
    apply_members_in_session,
    member_changes_in_session,
    normalise_filter,
    reads_members,
    smart_sets_to_refresh_in_session,
)

logger = get_logger(__name__)

# The events after which a picture may match a rule it did not before.
REFRESH_EVENTS = frozenset(
    {
        EventType.CHANGED_PICTURES,
        EventType.PICTURE_IMPORTED,
        EventType.CHANGED_TAGS,
        EventType.CLEARED_TAGS,
        EventType.CHANGED_CHARACTERS,
        EventType.CHANGED_FACES,
        EventType.CHANGED_DESCRIPTIONS,
        EventType.QUALITY_UPDATED,
        EventType.RESTORE_COMPLETED,
        EventType.LIBRARY_SWITCHED,
    }
)

# The `source` of the change event a refresh sends. A refresh does not wake
# another one for its own change.
SMART_SET_SOURCE = "smart_set"

# How long a burst of events (an import, a tagging pass) is gathered before one
# refresh runs. Fixed, not trailing: steady background work still refreshes.
REFRESH_WINDOW_S = 2.0

# How many times one refresh re-runs while a pass still changes something: a
# smart set whose rule names another smart set sees that set's new members.
MAX_PASSES = 3

# How many pictures may join and how many may leave in one write. A write holds
# up every other save until it commits, and a new filter can change most of the
# library.
WRITE_PORTION = 500

# The rule the listing last refused and why, by library and set id, logged
# once: a stored rule holding a value the listing has since refused fails every
# refresh the same way. Set ids start again in each library. A refresh that
# succeeds forgets it.
_refused: dict[tuple[str | None, int], tuple[str, str]] = {}

# Serialises :func:`refresh_smart_sets`.
_refresh_lock = threading.Lock()


def rule_picture_ids(server, query: str, project_ids: Iterable[int]) -> set[int]:
    """The pictures a rule matches, as the owner's grid would list them.

    A set in projects matches only pictures in one of them: its projects scope
    its rule, so a smart set never pulls a picture into a project by itself.
    """
    # Imported here, not at the top: the listing imports the routes package,
    # which imports the server's routers, and this module is imported by the
    # server.
    from pixlstash.routes.pictures import select_pictures_for_listing

    scopes = [str(pid) for pid in project_ids] or [None]
    # The request is the owner's, as a cookie session's is: only the owner
    # saves a rule (`POST /picture_sets` is owner-only), and `face_cluster`
    # refuses a request without an unscoped owner.
    owner = server.auth.get_user()
    found: set[int] = set()
    for project_id in scopes:
        request = Request(
            {
                "type": "http",
                "query_string": query.encode(),
                "headers": [],
                "state": {"auth_user_id": owner.id if owner else None},
            }
        )
        found.update(
            select_pictures_for_listing(
                server=server,
                request=request,
                sort=None,
                descending=True,
                offset=0,
                limit=sys.maxsize,
                # An empty list loads every column.
                metadata_fields=["id"],
                return_ids_only=True,
                project_id=project_id,
            )
        )
    return found


def refusal_reason(library_uuid: str | None, set_id: int, query: str) -> str | None:
    """Why this set's rule is refused; None if it is not.

    The last refresh's reason, while the set still holds ``query``: it also
    catches what only the listing refuses. Before this process has refreshed
    the set, the rule is checked as a save would check it, so a rule saved
    before a check was added is reported from the first read after a start.
    """
    refused = _refused.get((library_uuid, set_id))
    if refused and refused[0] == query:
        return refused[1]
    try:
        normalise_filter(query)
    except SmartFilterError as exc:
        return str(exc)
    return None


def refresh_smart_sets(
    server,
    set_ids: Iterable[int] | None = None,
    origin_client_id: str | None = None,
) -> list[int]:
    """Bring smart sets' members up to date now; returns the ids that changed.

    Every unlocked smart set, or only ``set_ids`` (and then every set, if they
    changed, for the rules that name them). One set's failure is logged and
    leaves the others to run. Waits for a refresh already running.

    ``origin_client_id`` is the tab whose request ran this refresh. Its change
    events carry it, so that tab knows the new members are its own change.
    """
    # One refresh at a time, whoever calls it: the background refresher, or a
    # route right after it creates or edits a set. Two beside each other repeat
    # the same listing, and the one that read first can write last. Routes are
    # sync, so a route's refresh waits in its worker thread, not on the event
    # loop. The vault is read inside, after the wait.
    if set_ids is not None:
        set_ids = list(set_ids)
        # A route refreshes after every set edit; an ordinary or locked set
        # needs nothing, so it does not wait behind a background pass. A set
        # is smart from creation or never, so this read cannot go stale.
        if not server.vault.db.run_immediate_read_task(
            smart_sets_to_refresh_in_session, set_ids
        ):
            return []
    with _refresh_lock:
        return _refresh_smart_sets_locked(server, set_ids, origin_client_id)


def _refresh_smart_sets_locked(
    server, set_ids: Iterable[int] | None, origin_client_id: str | None
) -> list[int]:
    """:func:`refresh_smart_sets` itself; the caller holds ``_refresh_lock``."""
    vault = server.vault
    changed: list[int] = []
    # A rule may name another smart set (`set_id`), and the refresher ignores
    # its own change events, so a pass that changed something runs again here.
    # ponytail: a fixed pass count, so sets naming each other cannot loop; a
    # chain deeper than this catches up on the next library event.
    targets = list(set_ids) if set_ids is not None else None
    up_to_date: set[int] = set()
    for _ in range(MAX_PASSES):
        rows = vault.db.run_immediate_read_task(
            smart_sets_to_refresh_in_session, targets
        )
        changed_this_pass: list[int] = []
        for set_id, query, project_ids in rows:
            # Only members change during a refresh, and with them which pictures
            # are in a set's projects. Any other rule matches what it matched.
            if set_id in up_to_date and not project_ids and not reads_members(query):
                continue
            refusal_key = (vault.library_uuid, set_id)
            try:
                ids = rule_picture_ids(server, query, project_ids)
                # Compared in a read: a write holds up every other save, and
                # most refreshes change nothing. The write gets only the
                # difference, and decides that much again.
                portions = vault.db.run_immediate_read_task(
                    member_changes_in_session, set_id, ids, project_ids, WRITE_PORTION
                )
                written: set[int] = set()
                with set_change_lock(set_id):
                    for join, leave, as_range in portions:
                        # A stack is written whole, also with its pictures of the
                        # next portion.
                        done = vault.db.run_task(
                            apply_members_in_session,
                            set_id,
                            [pid for pid in join if pid not in written],
                            [pid for pid in leave if pid not in written],
                            ids,
                            project_ids,
                            as_range,
                            priority=DBPriority.IMMEDIATE,
                        )
                        changed_this_pass += done
                        written.update(done)
                up_to_date.add(set_id)
                _refused.pop(refusal_key, None)
            except HTTPException as exc:
                # Logged once for this rule: the save check's reason alone
                # does not count, so the first refusal of a stored rule logs.
                if _refused.get(refusal_key, (None,))[0] != query:
                    _refused[refusal_key] = (query, str(exc.detail))
                    logger.warning(
                        "Smart set %s is not refreshed in library %s: the "
                        "listing refuses its filter %r: %s",
                        set_id,
                        vault.library_uuid,
                        query,
                        exc.detail,
                    )
            except Exception as exc:
                logger.warning(
                    "Smart set %s was not refreshed in library %s (filter %r): %s",
                    set_id,
                    vault.library_uuid,
                    query,
                    exc,
                    exc_info=True,
                )
        changed += changed_this_pass
        if not changed_this_pass:
            break
        # The sets that name a changed set may be any of them.
        targets = None
    if changed:
        vault.notify(
            EventType.CHANGED_PICTURES,
            {
                "picture_ids": sorted(set(changed)),
                "source": SMART_SET_SOURCE,
                "origin_client_id": origin_client_id,
                "change_kind": "updated",
            },
        )
        # The cards' set tabs read the listing-only `set_ids`.
        vault.notify(
            EventType.CHANGED_PICTURES,
            {
                "picture_ids": sorted(set(changed)),
                "source": SMART_SET_SOURCE,
                "origin_client_id": origin_client_id,
                "change_kind": "updated",
                "fields": ["set_ids"],
            },
        )
    return changed


class SmartSetRefresher:
    """Runs :func:`refresh_smart_sets` after library events, gathered.

    Attributes:
        server: The server whose current vault is refreshed.
    """

    def __init__(self, server):
        self.server = server
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        # One refresh at a time: two beside each other repeat the same listing,
        # and the one that read first can write last. An event during a refresh
        # sets ``_rerun`` and gets one more refresh after it.
        self._running = False
        self._rerun = False
        self._closed = False

    def on_event(self, event_type: EventType, data=None) -> None:
        """A vault event: schedule a refresh if pictures may have changed."""
        if event_type not in REFRESH_EVENTS:
            return
        if isinstance(data, dict) and data.get("source") == SMART_SET_SOURCE:
            return
        with self._lock:
            if self._closed:
                return
            if self._running:
                self._rerun = True
            elif self._timer is None:
                self._schedule()

    def close(self) -> None:
        """Stop: a pending refresh is dropped and none is scheduled again."""
        with self._lock:
            self._closed = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def _schedule(self) -> None:
        """Start the gathering window; the caller holds ``_lock``."""
        self._timer = threading.Timer(REFRESH_WINDOW_S, self._run)
        self._timer.daemon = True
        self._timer.start()

    def _run(self) -> None:
        with self._lock:
            self._timer = None
            if self._closed:
                return
            self._running = True
        try:
            refresh_smart_sets(self.server)
        except Exception as exc:
            logger.warning("Smart set refresh failed: %s", exc, exc_info=True)
        finally:
            with self._lock:
                self._running = False
                if self._rerun and not self._closed:
                    self._rerun = False
                    self._schedule()
