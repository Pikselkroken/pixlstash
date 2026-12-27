"""Open with: the OS app listing and the edit-copy session, without a Server.

Nothing here launches a real app: the listing tools are fed canned output and
the edit-copy check runs on files in a temp folder. The routes and the import
are in ``tests/test_share_copies.py``, which already has a Server.
"""

import json
import os
import threading
import time
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from pixlstash.services import edit_copies
from pixlstash.services.edit_copies import (
    SESSION_FILE,
    EditCopyWatcher,
    changed_file,
    create_session,
    read_session,
)
from pixlstash.utils import host_open, open_with
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.open_with import OpenWithApp


def _resolver(image_root):
    # A stand-in for Vault.library_picture_path: lexical, under the test's folder.
    return lambda stored: ImageUtils.resolve_picture_path(image_root, stored)


GIO_OUTPUT = """Default application for "image/png": xviewer.desktop
Registered applications:
\torg.gimp.GIMP.desktop
\tfirefox.desktop
\tkrita_png.desktop
\txviewer.desktop
Recommended applications:
\torg.gimp.GIMP.desktop
\tfirefox.desktop
\txviewer.desktop
"""


def _png(colour=(10, 20, 30)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (8, 8), colour).save(buf, format="PNG")
    return buf.getvalue()


def _jpeg() -> bytes:
    buf = BytesIO()
    Image.effect_noise((64, 64), 50).convert("RGB").save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _empty_cache():
    open_with._cache.clear()
    yield
    open_with._cache.clear()


# ---- Linux ------------------------------------------------------------------


def test_gio_mime_takes_both_blocks_recommended_first_with_the_default():
    default, ids = open_with.parse_gio_mime(GIO_OUTPUT)
    assert default == "xviewer.desktop"
    # krita_png is only Registered; Recommended not being empty must not hide it.
    assert ids == [
        "org.gimp.GIMP.desktop",
        "firefox.desktop",
        "xviewer.desktop",
        "krita_png.desktop",
    ]


def test_gio_mime_without_recommended_uses_registered_and_adds_the_default():
    output = (
        'Default application for "image/png": other.desktop\n'
        "Registered applications:\n\tgimp.desktop\n"
        "No recommended applications\n"
    )
    assert open_with.parse_gio_mime(output) == (
        "other.desktop",
        ["gimp.desktop", "other.desktop"],
    )
    assert open_with.parse_gio_mime("No default applications\n") == (None, [])


def _desktop(directory, name, body):
    os.makedirs(os.path.join(directory, "applications"), exist_ok=True)
    with open(os.path.join(directory, "applications", name), "w") as fh:
        fh.write(body)


def test_linux_listing_reads_names_and_puts_viewers_and_browsers_last(
    tmp_path, monkeypatch
):
    home, system = str(tmp_path / "home"), str(tmp_path / "sys")
    monkeypatch.setenv("XDG_DATA_HOME", home)
    monkeypatch.setenv("XDG_DATA_DIRS", system)
    _desktop(
        system,
        "org.gimp.GIMP.desktop",
        "[Desktop Entry]\nName=GNU Image Manipulation Program\n"
        "Categories=Graphics;RasterGraphics;\n[Desktop Action new]\nName=New\n",
    )
    # The home copy wins over the system one.
    _desktop(system, "firefox.desktop", "[Desktop Entry]\nName=Old\n")
    _desktop(
        home,
        "firefox.desktop",
        "[Desktop Entry]\nName=Firefox\nCategories=Network;WebBrowser;\n",
    )
    _desktop(
        system,
        "xviewer.desktop",
        "[Desktop Entry]\nName=Image Viewer\nCategories=Utility;Viewer;\n",
    )
    # NoDisplay is "not in the menu", which Krita's per-format entry is.
    _desktop(
        system,
        "krita_png.desktop",
        "[Desktop Entry]\nName=Krita\nCategories=Office;Graphics;\nNoDisplay=true\n",
    )
    calls = []

    def fake_tool(argv, env=None):
        calls.append((argv, env))
        return GIO_OUTPUT

    monkeypatch.setattr(open_with, "_run_tool", fake_tool)
    apps = open_with.editors_first(open_with._list_linux("/home/me/sunset.png"))

    assert calls == [(["gio", "mime", "image/png"], {"LC_ALL": "C"})]
    assert [(a.name, a.default, a.editor) for a in apps] == [
        ("GNU Image Manipulation Program", False, True),
        ("Krita", False, True),
        ("Firefox", False, False),
        ("Image Viewer", True, False),
    ]
    assert apps[2].launch == os.path.join(home, "applications", "firefox.desktop")
    assert "launch" not in apps[0].public()


def test_a_hidden_desktop_entry_and_an_id_with_a_path_are_dropped(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "none"))
    _desktop(str(tmp_path), "gone.desktop", "[Desktop Entry]\nName=G\nHidden=true\n")
    assert (
        open_with.read_desktop_entry(open_with.find_desktop_file("gone.desktop"))
        is None
    )
    assert open_with.find_desktop_file("../gone.desktop") is None


def test_a_failing_tool_is_an_empty_list_and_asked_again_next_time(monkeypatch):
    monkeypatch.setattr(open_with.sys, "platform", "linux")
    monkeypatch.setattr(open_with, "_run_tool", lambda argv, env=None: None)
    assert open_with.list_apps("/home/me/a.png") == []
    # The tool recovers: the empty answer was not cached for the TTL.
    gimp = OpenWithApp(id="gimp.desktop", name="GIMP")
    monkeypatch.setattr(open_with, "_list_linux", lambda path: [gimp])
    assert open_with.list_apps("/home/me/a.png") == [gimp]


# ---- macOS and Windows: canned helper output ---------------------------------


def test_macos_json_marks_viewers_and_browsers():
    output = json.dumps(
        [
            {
                "id": "/Applications/Preview.app",
                "name": "Preview",
                "default": True,
                "role": "Viewer",
                "browser": False,
            },
            {
                "id": "/Applications/Pixelmator Pro.app",
                "name": "Pixelmator Pro",
                "default": False,
                "role": "Editor",
                "browser": False,
            },
            {
                "id": "/Applications/Safari.app",
                "name": "Safari",
                "default": False,
                "role": "",
                "browser": True,
            },
        ]
    )
    apps = open_with.editors_first(open_with.parse_macos_apps(output))
    assert [(a.name, a.default, a.editor) for a in apps] == [
        ("Pixelmator Pro", False, True),
        ("Preview", True, False),
        ("Safari", False, False),
    ]
    assert open_with.parse_macos_apps("not json") == []


def test_windows_lines_keep_only_browsers_apart():
    output = (
        "C:\\Windows\\system32\\mspaint.exe\tPaint\t0\t0\n"
        "Microsoft.Windows.Photos_8wekyb3d8bbwe!App\tPhotos\t1\t0\n"
        "C:\\Program Files\\Edge\\msedge.exe\tMicrosoft Edge\t0\t1\n"
        "malformed line\n"
    )
    apps = open_with.parse_windows_apps(output)
    assert [(a.id, a.name, a.default, a.editor) for a in apps] == [
        ("C:\\Windows\\system32\\mspaint.exe", "Paint", False, True),
        ("Microsoft.Windows.Photos_8wekyb3d8bbwe!App", "Photos", True, True),
        ("C:\\Program Files\\Edge\\msedge.exe", "Microsoft Edge", False, False),
    ]


def test_one_row_per_name_and_the_default_keeps_its_name():
    apps = [
        OpenWithApp(id="chromium_a.desktop", name="Chromium", editor=False),
        OpenWithApp(
            id="chromium_b.desktop", name="Chromium", default=True, editor=False
        ),
        OpenWithApp(id="gimp.desktop", name="GIMP"),
    ]
    assert [a.id for a in open_with.editors_first(apps)] == [
        "gimp.desktop",
        "chromium_b.desktop",
    ]


# ---- the app-id invariant ------------------------------------------------------


def test_only_a_listed_id_resolves_to_an_app(monkeypatch):
    listed = OpenWithApp(id="gimp.desktop", name="GIMP", launch="/usr/share/x.desktop")
    monkeypatch.setattr(open_with, "list_apps", lambda path: [listed])
    assert open_with.find_app("/home/me/a.png", "gimp.desktop") is listed
    for unlisted in ("", "/usr/bin/sh", "gimp", "GIMP"):
        assert open_with.find_app("/home/me/a.png", unlisted) is None


def test_launch_puts_the_file_in_argv_and_detaches(monkeypatch):
    calls = []
    monkeypatch.setattr(
        open_with.subprocess, "Popen", lambda argv, **kw: calls.append((argv, kw))
    )
    monkeypatch.setattr(open_with.sys, "platform", "linux")
    app = OpenWithApp(id="gimp.desktop", name="GIMP", launch="/usr/share/g.desktop")
    open_with.launch(app, "/home/me/a b; rm -rf x.png")
    ((argv, kwargs),) = calls
    assert argv == [
        "gio",
        "launch",
        "/usr/share/g.desktop",
        "/home/me/a b; rm -rf x.png",
    ]
    assert kwargs["start_new_session"] is True
    assert "shell" not in kwargs


def test_windows_launch_waits_for_the_helper_and_reports_its_failure(monkeypatch):
    """#3316: detached, the helper never started the app and nobody knew.

    Waited for, its exit status (Invoke's HRESULT) decides: a failure raises,
    which the route turns into a refusal instead of "Opened in ...".
    """
    runs = []
    monkeypatch.setattr(
        open_with.subprocess,
        "Popen",
        lambda *a, **kw: pytest.fail("the Windows helper must not be detached"),
    )
    monkeypatch.setattr(open_with.sys, "platform", "win32")
    app = OpenWithApp(id="C:\\Apps\\paint.exe", name="Paint")

    monkeypatch.setattr(
        open_with, "_run_tool", lambda argv, env=None: runs.append(env) or ""
    )
    open_with.launch(app, "C:\\pics\\a, b.png")
    assert runs[0]["PIXL_MODE"] == "open"
    assert runs[0]["PIXL_FILE"] == "C:\\pics\\a, b.png"
    assert runs[0]["PIXL_HANDLER"] == "C:\\Apps\\paint.exe"

    monkeypatch.setattr(open_with, "_run_tool", lambda argv, env=None: None)
    with pytest.raises(OSError, match="Paint"):
        open_with.launch(app, "C:\\pics\\a, b.png")


_APP = OpenWithApp(id="app-id", name="App", launch="/usr/share/app.desktop")


@pytest.mark.parametrize(
    ("platform", "start"),
    [
        ("linux", lambda path: open_with.launch(_APP, path)),
        ("win32", lambda path: open_with.launch(_APP, path)),
        ("linux", host_open.open_in_file_manager),
        ("darwin", host_open.show_in_file_manager),
    ],
    ids=["spawned", "windows-helper", "file-manager", "finder-selection"],
)
def test_an_opened_program_does_not_get_the_backends_own_environment(
    tmp_path, monkeypatch, platform, start
):
    """A Python-based editor would load the desktop app's GPU packages."""
    picture = tmp_path / "a.png"
    picture.write_bytes(b"x")
    environments = []

    def record(argv, **kwargs):
        environments.append(kwargs.get("env", os.environ))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(open_with.subprocess, "Popen", record)
    monkeypatch.setattr(open_with.subprocess, "run", record)
    monkeypatch.setattr(open_with.sys, "platform", platform)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "overlay"))
    monkeypatch.setenv("PIXLSTASH_DESKTOP_SESSION", "test-session")
    monkeypatch.setenv("DISPLAY", ":7")

    start(str(picture))

    (env,) = environments
    assert "PYTHONPATH" not in env
    assert "PIXLSTASH_DESKTOP_SESSION" not in env
    assert env["DISPLAY"] == ":7"


# ---- edit-copy sessions ----------------------------------------------------------


def _picture(tmp_path, data=None):
    images = tmp_path / "images"
    images.mkdir(exist_ok=True)
    (images / "sunset.png").write_bytes(data or _png())
    return {
        "id": 7,
        "file_path": "sunset.png",
        "original_file_name": "sunset.png",
        "created_at": None,
    }, str(images)


def test_a_session_is_a_byte_identical_copy_and_a_readable_session_file(tmp_path):
    original = _png()
    picture, image_root = _picture(tmp_path, original)
    root = str(tmp_path / "edit-copies")
    made = create_session(
        picture,
        image_root,
        root,
        library_uuid="lib",
        app_name="GIMP",
        resolve_source=_resolver(image_root),
    )

    assert os.path.basename(made["path"]) == "sunset.png"
    with open(made["path"], "rb") as fh:
        assert fh.read() == original
    session = read_session(os.path.dirname(made["path"]))
    assert session == {
        "picture_id": 7,
        "library_uuid": "lib",
        "file": "sunset.png",
        "seen": {"sunset.png": ImageUtils.calculate_hash_from_bytes(original)},
        "app": "GIMP",
    }
    assert os.path.basename(os.path.dirname(made["path"])) == made["session"]


def test_an_unreadable_session_file_is_none(tmp_path):
    (tmp_path / SESSION_FILE).write_text("{not json")
    assert read_session(str(tmp_path)) is None
    (tmp_path / SESSION_FILE).write_text(json.dumps({"picture_id": "7", "seen": {}}))
    assert read_session(str(tmp_path)) is None


def test_which_files_count_as_a_saved_edit(tmp_path):
    original, edited = _png(), _png((200, 0, 0))
    seen = ImageUtils.calculate_hash_from_bytes(original)
    for name, data in (
        ("same.png", original),
        (".hidden.png", edited),
        ("backup.png~", edited),
        ("notes.txt", edited),
        ("half.png", edited[: len(edited) // 2]),
        # A JPEG cut off mid-write still passes Image.verify().
        ("half.jpg", _jpeg()[: len(_jpeg()) * 2 // 3]),
    ):
        (tmp_path / name).write_bytes(data)
        assert changed_file(str(tmp_path / name), seen) is None, name
    (tmp_path / "a-dir.png").mkdir()
    assert changed_file(str(tmp_path / "a-dir.png"), None) is None

    # The extension follows the decoded format, not the name.
    (tmp_path / "edited.jpg").write_bytes(edited)
    data, ext, sha = changed_file(str(tmp_path / "edited.jpg"), seen)
    assert (data, ext, sha) == (
        edited,
        ".png",
        ImageUtils.calculate_hash_from_bytes(edited),
    )


def test_the_sweep_keeps_a_session_an_import_or_a_save_touched(tmp_path):
    picture, image_root = _picture(tmp_path)
    root = str(tmp_path / "edit-copies")
    made = [
        create_session(
            picture,
            image_root,
            root,
            library_uuid=None,
            app_name=None,
            resolve_source=_resolver(image_root),
        )
        for _ in range(3)
    ]
    day_ago = time.time() - edit_copies.EDIT_COPY_MAX_AGE_SECONDS - 60
    for session in made:
        folder = os.path.dirname(session["path"])
        for path in [folder, *(os.path.join(folder, n) for n in os.listdir(folder))]:
            os.utime(path, (day_ago, day_ago))
    stale, imported, saved = made
    imported_dir = os.path.dirname(imported["path"])
    edit_copies.write_session(imported_dir, read_session(imported_dir))
    # Saved over in place while nothing imported it: the folder stays old.
    with open(saved["path"], "wb") as fh:
        fh.write(_png((1, 2, 3)))
    os.utime(os.path.dirname(saved["path"]), (day_ago, day_ago))

    assert edit_copies.sweep_edit_sessions(root) == 1
    assert sorted(os.listdir(root)) == sorted([imported["session"], saved["session"]])


def test_the_sweep_keeps_an_old_edit_until_its_library_is_active_again(tmp_path):
    picture, image_root = _picture(tmp_path)
    root = str(tmp_path / "edit-copies")
    made = create_session(
        picture,
        image_root,
        root,
        library_uuid="first",
        app_name=None,
        resolve_source=_resolver(image_root),
    )
    folder = os.path.dirname(made["path"])
    with open(made["path"], "wb") as fh:
        fh.write(_png((1, 2, 3)))
    day_ago = time.time() - edit_copies.EDIT_COPY_MAX_AGE_SECONDS - 60

    def age():
        for path in [folder, *(os.path.join(folder, n) for n in os.listdir(folder))]:
            os.utime(path, (day_ago, day_ago))

    # The other library is open, so the edit cannot be imported yet.
    other = SimpleNamespace(vault=SimpleNamespace(library_uuid="second"))
    assert edit_copies.process_session(other, folder) == []
    age()
    assert edit_copies.sweep_edit_sessions(root) == 0
    assert os.path.isfile(made["path"])

    # Once the edit is imported, its old session goes as before.
    session = read_session(folder)
    with open(made["path"], "rb") as fh:
        session["seen"]["sunset.png"] = ImageUtils.calculate_full_hash_from_bytes(
            fh.read()
        )
    edit_copies.write_session(folder, session)
    age()
    assert edit_copies.sweep_edit_sessions(root) == 1


def test_the_sweep_removes_an_old_session_whose_file_is_not_a_record(tmp_path):
    folder = tmp_path / ("c" * 32)
    folder.mkdir()
    (folder / SESSION_FILE).write_text("[]")
    day_ago = time.time() - edit_copies.EDIT_COPY_MAX_AGE_SECONDS - 60
    for path in (folder / SESSION_FILE, folder):
        os.utime(path, (day_ago, day_ago))

    assert edit_copies.sweep_edit_sessions(str(tmp_path)) == 1


def _aged_session(tmp_path, *, files=None):
    """A session older than the sweep's age, with *files* saved beside the copy."""
    picture, image_root = _picture(tmp_path)
    root = str(tmp_path / "edit-copies")
    made = create_session(
        picture,
        image_root,
        root,
        library_uuid=None,
        app_name=None,
        resolve_source=_resolver(image_root),
    )
    folder = os.path.dirname(made["path"])
    for name, data in (files or {}).items():
        path = os.path.join(folder, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
    _age(folder)
    return root, folder


def _age(folder):
    day_ago = time.time() - edit_copies.EDIT_COPY_MAX_AGE_SECONDS - 60
    for where, _dirs, names in os.walk(folder, topdown=False):
        for path in [*(os.path.join(where, name) for name in names), where]:
            os.utime(path, (day_ago, day_ago))


@pytest.mark.parametrize(
    "name",
    [
        # An editor's own project file, which its Save dialog puts beside the copy.
        "sunset.xcf",
        os.path.join("versions", "sunset.png"),
        ".sunset.kra-autosave.kra",
        "sunset.png.xmp",
        # Under the copy's own name, but nothing PixlStash can read or import.
        "sunset.png",
        "sunset.png~",
    ],
)
def test_the_sweep_keeps_an_old_session_with_a_file_pixlstash_did_not_make(
    tmp_path, name
):
    root, folder = _aged_session(tmp_path, files={name: b"hours of work"})

    assert edit_copies.sweep_edit_sessions(root) == 0
    with open(os.path.join(folder, name), "rb") as fh:
        assert fh.read() == b"hours of work"


def test_the_sweep_keeps_a_saved_file_whose_session_record_is_damaged(tmp_path):
    root, folder = _aged_session(tmp_path, files={"sunset.xcf": b"hours of work"})
    with open(os.path.join(folder, SESSION_FILE), "w") as fh:
        fh.write("[]")
    _age(folder)

    assert edit_copies.sweep_edit_sessions(root) == 0
    assert os.path.isfile(os.path.join(folder, "sunset.xcf"))


def test_the_sweep_removes_an_old_session_holding_only_nobodys_files(tmp_path):
    root, folder = _aged_session(
        tmp_path,
        files={
            ".DS_Store": b"view settings",
            "Thumbs.db": b"thumbnails",
            "Desktop.ini": b"view settings",
            ".~lock.sunset.png#": b"who has it open",
            # A write of the record that a stopped server did not finish.
            "tmpab_c1234.tmp": b"{",
            # An editor's backup of the copy as PixlStash made it.
            "sunset.png~": _png(),
        },
    )

    assert edit_copies.sweep_edit_sessions(root) == 1
    assert not os.path.exists(folder)


def test_the_sweep_knows_an_editors_backup_of_an_imported_save(tmp_path, monkeypatch):
    root, folder = _aged_session(tmp_path)
    monkeypatch.setattr(edit_copies, "_import_edit", lambda *args: [1])
    server = SimpleNamespace(vault=SimpleNamespace(library_uuid=None))
    copy = os.path.join(folder, "sunset.png")
    for colour in ((1, 2, 3), (4, 5, 6)):
        os.replace(copy, copy + "~")
        with open(copy, "wb") as fh:
            fh.write(_png(colour))
        assert edit_copies.process_session(server, folder) == [1]
    _age(folder)

    # The backup is the first save, imported and since replaced in the record.
    with open(copy + "~", "rb") as fh:
        assert fh.read() == _png((1, 2, 3))
    assert edit_copies.sweep_edit_sessions(root) == 1


def test_the_sweep_knows_the_copy_in_a_session_from_an_older_build(tmp_path):
    root, folder = _aged_session(tmp_path)
    copy = os.path.join(folder, "sunset.png")
    noise = BytesIO()
    Image.effect_noise((900, 900), 50).convert("RGB").save(noise, format="BMP")
    with open(copy, "wb") as fh:
        fh.write(noise.getvalue())
    # Older builds recorded the sampled hash, which a large file tells apart.
    sampled = ImageUtils.calculate_hash_from_bytes(noise.getvalue())
    assert sampled != ImageUtils.calculate_full_hash_from_bytes(noise.getvalue())
    session = read_session(folder)
    session["seen"]["sunset.png"] = sampled
    edit_copies.write_session(folder, session)
    _age(folder)

    assert edit_copies.sweep_edit_sessions(root) == 1


def test_the_sweep_keeps_a_session_with_a_folder_it_cannot_list(tmp_path, monkeypatch):
    root, folder = _aged_session(tmp_path, files={"versions/a.xcf": b"hours of work"})
    real = os.scandir

    def scandir(path):
        if str(path).endswith("versions"):
            raise PermissionError(13, "denied", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    assert edit_copies.sweep_edit_sessions(root) == 0
    assert os.path.isfile(os.path.join(folder, "sunset.png"))


def test_a_kept_session_is_logged_once_over_many_sweeps(tmp_path, caplog):
    # A readable record, so the copy is known and the editor's file is the only
    # one to name, whatever order the folder lists in.
    root, folder = _aged_session(tmp_path, files={"sunset.xcf": b"hours of work"})

    with caplog.at_level("INFO"):
        for _ in range(3):
            assert edit_copies.sweep_edit_sessions(root) == 0
    logged = [r.getMessage() for r in caplog.records if folder in r.getMessage()]
    assert len(logged) == 1
    assert "sunset.xcf" in logged[0]


def test_a_session_that_could_not_be_recorded_leaves_no_folder(tmp_path, monkeypatch):
    def full(path, value):
        raise OSError(28, "No space left on device", path)

    monkeypatch.setattr(edit_copies, "write_json_atomic", full)
    with pytest.raises(OSError, match="No space left"):
        _aged_session(tmp_path)
    assert os.listdir(tmp_path / "edit-copies") == []


def test_a_sweep_that_cannot_read_a_session_logs_and_carries_on(tmp_path, monkeypatch):
    class Unreadable:
        name = "d" * 32
        path = str(tmp_path / name)

        def is_symlink(self):
            raise PermissionError("denied")

    monkeypatch.setattr(edit_copies.os, "scandir", lambda root: iter([Unreadable()]))
    assert edit_copies.sweep_edit_sessions(str(tmp_path)) == 0


def test_reconcile_skips_a_session_it_cannot_read_and_runs_the_rest(
    tmp_path, monkeypatch
):
    good, bad = tmp_path / ("e" * 32), tmp_path / ("f" * 32)
    good.mkdir()
    bad.mkdir()
    seen = []

    def process(server, path):
        if path == str(bad):
            raise PermissionError("denied")
        seen.append(path)
        return [1]

    monkeypatch.setattr(edit_copies, "process_session", process)
    assert edit_copies.reconcile_all(object(), str(tmp_path)) == 1
    assert seen == [str(good)]


def test_stop_waits_for_an_import_in_flight_and_runs_none_after(tmp_path):
    session = tmp_path / ("c" * 32)
    session.mkdir()
    started, release = threading.Event(), threading.Event()
    calls = []

    def on_settled(path):
        calls.append(path)
        started.set()
        release.wait(5)

    watcher = EditCopyWatcher(str(tmp_path), on_settled, debounce_s=0)
    watcher._schedule(session.name)
    assert started.wait(5)
    stopper = threading.Thread(target=watcher.stop)
    stopper.start()
    stopper.join(0.2)
    assert stopper.is_alive(), "stop() returned while an import was running"
    release.set()
    stopper.join(5)
    assert not stopper.is_alive()
    watcher._run(session.name)
    assert len(calls) == 1


def test_the_watcher_debounces_per_session_and_survives_a_raising_callback(tmp_path):
    root = str(tmp_path)
    session_a, session_b = "a" * 32, "b" * 32
    for name in (session_a, session_b):
        (tmp_path / name).mkdir()
    settled = []
    done = threading.Event()

    def on_settled(path):
        settled.append(path)
        if path.endswith(session_a):
            raise RuntimeError("boom")
        done.set()

    watcher = EditCopyWatcher(root, on_settled, debounce_s=0.01)
    handler = edit_copies._Handler(root, watcher._schedule)
    event = SimpleNamespace(event_type="modified", is_directory=False)
    for path in (
        os.path.join(root, session_a, "x.png"),
        os.path.join(root, session_a, "x.png"),
        os.path.join(root, "not-a-session", "x.png"),
    ):
        handler.on_any_event(
            SimpleNamespace(**vars(event), src_path=path, dest_path="")
        )
    handler.on_any_event(
        SimpleNamespace(
            event_type="opened",
            is_directory=False,
            src_path=os.path.join(root, session_b, "x.png"),
            dest_path="",
        )
    )
    # A move from another drive (Windows: no relative path) is skipped, not
    # raised into watchdog's thread.
    real_relpath = os.path.relpath

    def cross_drive(path, start=None):
        if str(path).startswith("D:"):
            raise ValueError("path is on mount 'D:', start on mount 'C:'")
        return real_relpath(path, start)

    edit_copies.os.path.relpath = cross_drive
    try:
        handler.on_any_event(
            SimpleNamespace(**vars(event), src_path="D:\\elsewhere\\t", dest_path="")
        )
    finally:
        edit_copies.os.path.relpath = real_relpath
    # A rename into the folder counts by its destination.
    handler.on_any_event(
        SimpleNamespace(
            **vars(event),
            src_path="/elsewhere/t",
            dest_path=os.path.join(root, session_b, "x.png"),
        )
    )
    assert done.wait(5)
    deadline = time.time() + 5
    while len(settled) < 2 and time.time() < deadline:
        time.sleep(0.01)
    assert sorted(settled) == sorted(
        [os.path.join(root, session_a), os.path.join(root, session_b)]
    )
    watcher.stop()


class _TimerThatCannotStart(threading.Timer):
    """A debounce timer that cannot start its thread, as when none are left."""

    def start(self):
        raise RuntimeError("can't start new thread")


def test_a_timer_that_cannot_start_leaves_the_pending_settle_check(tmp_path):
    session = tmp_path / ("d" * 32)
    session.mkdir()
    settled = threading.Event()
    watcher = EditCopyWatcher(str(tmp_path), lambda path: settled.set(), debounce_s=0.2)
    watcher._schedule(session.name)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(threading, "Timer", _TimerThatCannotStart)
        with pytest.raises(RuntimeError):
            watcher._schedule(session.name)
    assert settled.wait(timeout=5), "the pending settle check was cancelled"
