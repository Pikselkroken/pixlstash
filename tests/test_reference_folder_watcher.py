"""The reference-folder watcher must never hold its own lock while calling
into watchdog.

watchdog dispatches filesystem events to handlers while holding the observer's
lock, and the handler (`_schedule_rescan`) takes the watcher's lock from inside
that dispatch. If `watch_folder` scheduled a watch under the watcher's lock, a
file event landing at that moment deadlocked both threads - which is exactly
what a library switch did when a watched folder changed during `Vault.start`.
The observer here is a fake with watchdog's lock discipline; the test hangs
with the old code and finishes with the new.
"""

from __future__ import annotations

import logging
import sys
import threading
import time

import pytest

from pixlstash.utils import reference_folder_watcher as module
from pixlstash.utils.reference_folder_watcher import ReferenceFolderWatcher


class _LockedObserver:
    """The parts of watchdog's observer the watcher touches, with its lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.scheduled: list[tuple[int, str]] = []
        self.unscheduled: list[object] = []
        self.handlers: list = []
        self.emitters: set = set()
        self.dispatching = threading.Event()
        self.release = threading.Event()

    def schedule(self, handler, path, recursive=False):
        with self._lock:
            self.scheduled.append((handler._folder_id, path))
            self.handlers.append(handler)
            return object()

    def unschedule(self, watch):
        with self._lock:
            self.unscheduled.append(watch)

    def dispatch_like_watchdog(self, folder_id: int) -> None:
        """Hold the observer lock, call the handler, and wait to be released."""
        with self._lock:
            self.dispatching.set()
            self.release.wait(timeout=5)
            handler = _handler_for(self, folder_id)
            handler._callback(folder_id, "changed.png")

    def start(self):
        return None

    def stop(self):
        return None

    def join(self):
        return None


def _handler_for(observer: _LockedObserver, folder_id: int):
    return next(h for h in observer.handlers if h._folder_id == folder_id)


def _watcher_with(observer: _LockedObserver) -> ReferenceFolderWatcher:
    watcher = ReferenceFolderWatcher(on_folder_changed=lambda folder_id, paths: None)
    # The real observer thread was never started; it is simply replaced.
    watcher._observer = observer
    return watcher


def test_a_file_event_during_watch_scheduling_does_not_deadlock(tmp_path):
    observer = _LockedObserver()
    watcher = _watcher_with(observer)
    watcher.watch_folder(1, str(tmp_path))

    # A dispatch thread holds the observer lock and is about to call our
    # handler, which takes the watcher lock...
    dispatcher = threading.Thread(
        target=observer.dispatch_like_watchdog, args=(1,), daemon=True
    )
    # ...while the main thread schedules another watch, which used to take the
    # watcher lock first and then wait for the observer lock: the ABBA pair.
    scheduler = threading.Thread(
        target=watcher.watch_folder, args=(2, str(tmp_path)), daemon=True
    )
    dispatcher.start()
    try:
        try:
            assert observer.dispatching.wait(timeout=5)
            scheduler.start()
        finally:
            # Inside the try, so an assertion that fires still releases and
            # joins the dispatch instead of leaving it parked on
            # release.wait(5) holding the observer lock.
            observer.release.set()
            if scheduler.ident is not None:  # unstarted if the dispatch failed
                scheduler.join(timeout=5)
            dispatcher.join(timeout=5)
        assert not scheduler.is_alive(), "watch_folder deadlocked against the dispatch"
        assert not dispatcher.is_alive(), "the dispatch deadlocked against watch_folder"
        assert [f for f, _ in observer.scheduled] == [1, 2]
    finally:
        for timer in list(watcher._timers.values()):
            timer.cancel()


def test_unwatch_releases_the_lock_before_calling_the_observer(tmp_path):
    observer = _LockedObserver()
    watcher = _watcher_with(observer)
    watcher.watch_folder(3, str(tmp_path))

    dispatcher = threading.Thread(
        target=observer.dispatch_like_watchdog, args=(3,), daemon=True
    )
    unwatcher = threading.Thread(target=watcher.unwatch_folder, args=(3,), daemon=True)
    dispatcher.start()
    try:
        assert observer.dispatching.wait(timeout=5)
        unwatcher.start()
    finally:
        # Inside the try, so an assertion that fires still releases and joins
        # the dispatch instead of leaving it parked on release.wait(5) holding
        # the observer lock.
        observer.release.set()
        if unwatcher.ident is not None:  # unstarted if the dispatch failed
            unwatcher.join(timeout=5)
        dispatcher.join(timeout=5)

    assert not unwatcher.is_alive()
    assert not dispatcher.is_alive()
    assert len(observer.unscheduled) == 1
    assert module is not None


def test_the_root_watch_ignores_what_pixlstash_writes_itself(tmp_path):
    """Every thumbnail lands under ``.pixlstash-thumbnails`` inside the library
    root, and the set/face caches under ``tmp``; a face pass would otherwise
    wake a root rescan every couple of seconds. The picture route caches its
    renders beside the pictures. A reference-folder watch has no such files and
    keeps reporting everything."""
    from types import SimpleNamespace

    seen: list = []
    root_handler = module._ChangeHandler(
        None, lambda folder_id, path: seen.append(folder_id), root=str(tmp_path)
    )
    for relative in (
        ".pixlstash-thumbnails/a_0123_thumb.webp",
        ".staging/b.png",
        "snapshots/2026/c.png",
        "tmp/set_thumbnails/d.webp",
        "projects/3/attachments/0a1b.png",
        "training/0123456789abcdef0123456789abcdef/probe/samples/s.png",
        "Mira/e_watermarked-v3.png",
        "Mira/.thumb-0a1b2c.png",  # an atomic write's temp file, before its rename
    ):
        root_handler.dispatch(
            SimpleNamespace(is_directory=False, src_path=str(tmp_path / relative))
        )
    assert seen == [], "PixlStash's own files must not wake the root scan"

    root_handler.dispatch(
        SimpleNamespace(is_directory=False, src_path=str(tmp_path / "Mira" / "e.png"))
    )
    assert seen == [None], "the owner's folders still do"

    ref_handler = module._ChangeHandler(
        7, lambda folder_id, path: seen.append(folder_id)
    )
    ref_handler.dispatch(
        SimpleNamespace(
            is_directory=False, src_path=str(tmp_path / ".hidden" / "f.png")
        )
    )
    assert seen == [None, 7], "a reference folder has no internal folders to skip"

    seen.clear()
    mira = tmp_path / "Mira"
    root_handler.dispatch(
        SimpleNamespace(
            is_directory=False,
            src_path=str(mira / ".thumb-0a1b2c.png"),
            dest_path=str(mira / "e_oriented-v2.png"),
        )
    )
    assert seen == [], "an atomic write's rename is PixlStash's own"
    root_handler.dispatch(
        SimpleNamespace(
            is_directory=False,
            src_path=str(mira / "e.png"),
            dest_path=str(mira / ".e.png"),
        )
    )
    assert seen == [None], "a picture moved to a hidden name has left the library"


def test_reading_a_file_is_not_a_change_and_the_suffixes_are_the_callers(tmp_path):
    """watchdog reports opens and unwritten closes too. A scan reads every file
    it walks and ComfyUI reads every LoRA it loads, so counting those would make
    each scan wake the next one. The model shelf watches model suffixes, not
    pictures."""
    from types import SimpleNamespace

    from watchdog.events import (
        EVENT_TYPE_CLOSED,
        EVENT_TYPE_CLOSED_NO_WRITE,
        EVENT_TYPE_CREATED,
        EVENT_TYPE_OPENED,
    )

    seen: list = []
    handler = module._ChangeHandler(
        3,
        lambda folder_id, path: seen.append(folder_id),
        extensions=frozenset({".safetensors"}),
    )
    model = str(tmp_path / "a.safetensors")

    def event(event_type, path=model):
        return SimpleNamespace(is_directory=False, src_path=path, event_type=event_type)

    handler.dispatch(event(EVENT_TYPE_OPENED))
    handler.dispatch(event(EVENT_TYPE_CLOSED_NO_WRITE))
    handler.dispatch(event(EVENT_TYPE_CREATED, str(tmp_path / "b.png")))
    assert seen == []

    handler.dispatch(event(EVENT_TYPE_CREATED))
    handler.dispatch(event(EVENT_TYPE_CLOSED))
    assert seen == [3, 3]


def test_a_change_that_cannot_be_handled_leaves_the_folder_watched(tmp_path, caplog):
    """watchdog runs every handler on the observer's one dispatch thread, and an
    exception ends that thread: every folder the watcher holds would then go
    unwatched for the session. The first change fails the way a debounce timer
    that cannot start a thread does; the next one must still arrive."""
    changed = threading.Event()
    watcher = ReferenceFolderWatcher(
        on_folder_changed=lambda folder_id, paths: changed.set(), debounce_s=0.05
    )
    schedule = watcher._schedule_rescan
    calls: list = []

    def fail_once(folder_id, path):
        calls.append(folder_id)
        if len(calls) == 1:
            raise RuntimeError("can't start new thread")
        schedule(folder_id, path)

    watcher._schedule_rescan = fail_once
    watcher.start()
    try:
        watcher.watch_folder(5, str(tmp_path))
        with caplog.at_level(logging.ERROR, logger=module.logger.name):
            (tmp_path / "first.png").write_bytes(b"x")
            deadline = time.monotonic() + 5
            while not calls and time.monotonic() < deadline:
                time.sleep(0.02)
            (tmp_path / "second.png").write_bytes(b"x")
            assert changed.wait(timeout=5), "one failed change ended the watch"
    finally:
        watcher.stop()
    (record,) = [r for r in caplog.records if r.exc_info]
    assert "first.png" in record.getMessage()
    assert record.exc_info[0] is RuntimeError


class _TimerThatCannotStart(threading.Timer):
    """A debounce timer that cannot start its thread, as when none are left."""

    def start(self):
        raise RuntimeError("can't start new thread")


def test_a_timer_that_cannot_start_leaves_the_pending_rescan():
    changed = threading.Event()
    watcher = ReferenceFolderWatcher(
        on_folder_changed=lambda folder_id, paths: changed.set(), debounce_s=0.2
    )
    watcher._schedule_rescan(5, "a.png")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(threading, "Timer", _TimerThatCannotStart)
        with pytest.raises(RuntimeError):
            watcher._schedule_rescan(5, "b.png")
    assert changed.wait(timeout=5), "the pending rescan was cancelled"


def test_the_rescan_is_told_every_file_that_changed():
    """The scan hashes the indexed files that changed again, so the one call
    after a burst names every file reported in it."""
    calls: list = []
    called = threading.Event()

    def on_folder_changed(folder_id, paths):
        calls.append((folder_id, paths))
        called.set()

    watcher = ReferenceFolderWatcher(
        on_folder_changed=on_folder_changed, debounce_s=0.5
    )
    watcher._schedule_rescan(5, "/refs/a.png")
    watcher._schedule_rescan(5, "/refs/b.png")
    assert called.wait(timeout=5)
    assert calls == [(5, {"/refs/a.png", "/refs/b.png"})]


def test_a_renewed_watch_still_reports_what_the_old_one_saw(tmp_path):
    """A folder whose drive is back gets a new watch. A picture edited just
    before that is hashed again only if its change is still reported."""
    calls: list = []
    called = threading.Event()

    def on_folder_changed(folder_id, paths):
        calls.append((folder_id, paths))
        called.set()

    watcher = ReferenceFolderWatcher(
        on_folder_changed=on_folder_changed, debounce_s=0.5
    )
    watcher._observer = _LockedObserver()
    watcher.watch_folder(5, str(tmp_path))
    watcher._schedule_rescan(5, "/refs/a.png")

    watcher.unwatch_folder(5, keep_pending=True)
    watcher.watch_folder(5, str(tmp_path))

    assert len(watcher._observer.unscheduled) == 1
    assert watcher.watched_ids() == {5}
    assert called.wait(timeout=5), "the change went with the old watch"
    assert calls == [(5, {"/refs/a.png"})]


def _delete_folder(watcher, folder):
    folder.rmdir()


def _unmount_drive(watcher, folder):
    """What an unmount leaves on Linux: the kernel drops the watches and says
    only that. watchdog's own thread for the folder waits on, as if watching."""
    from watchdog.observers import inotify_c

    (emitter,) = watcher._observer.emitters
    inotify = emitter._inotify._inotify
    for wd in list(inotify._wd_for_path.values()):
        inotify_c.inotify_rm_watch(inotify._inotify_fd, wd)


@pytest.mark.parametrize(
    "end_watch",
    [
        _delete_folder,
        pytest.param(
            _unmount_drive,
            marks=pytest.mark.skipif(
                sys.platform != "linux", reason="inotify is Linux only"
            ),
        ),
    ],
)
def test_a_watch_the_system_ended_is_set_up_again(tmp_path, end_watch):
    """A drive unplugged and plugged in again between two scans: nothing saw it
    missing, and its folder was not watched again until a restart."""
    folder = tmp_path / "photos"
    folder.mkdir()
    calls: list = []
    called = threading.Event()

    def on_folder_changed(folder_id, paths):
        calls.append((folder_id, paths))
        called.set()

    watcher = ReferenceFolderWatcher(
        on_folder_changed=on_folder_changed, debounce_s=0.1
    )
    watcher.start()
    try:
        watcher.watch_folder(5, str(folder))
        assert watcher.watched_ids() == {5}

        end_watch(watcher, folder)
        deadline = time.monotonic() + 5
        while watcher.watched_ids() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert watcher.watched_ids() == set()

        folder.mkdir(exist_ok=True)
        watcher.watch_folder(5, str(folder))
        assert watcher.watched_ids() == {5}
        (folder / "new.png").write_bytes(b"a picture")
        assert called.wait(timeout=5), "the folder's changes are still not seen"
        assert calls == [(5, {str(folder / "new.png")})]
    finally:
        watcher.stop()
