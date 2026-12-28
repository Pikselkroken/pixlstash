import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types

import pytest

from pixlstash.utils import system_utils, vram_utils


@pytest.fixture(autouse=True)
def a_card_host(monkeypatch):
    """Simulate a non-Apple host for every test in this module.

    These tests describe the **card** path, and they say so by patching
    ``nvidia-smi``. That was enough while "has a GPU" meant "has CUDA"; it is
    not enough now that ``query_total_vram_mb`` and ``default_max_vram_gb``
    both branch on the memory model first, because on an Apple machine they
    answer from Metal and never reach the mocked ``nvidia-smi`` at all. The
    tests then passed on CI's Linux runners and failed on a developer's Mac -
    a test whose result depends on the machine running it, which is the thing
    the simulated-host discipline in ``test_mps_memory_and_providers.py``
    exists to avoid. The unified-memory answers are asserted there.
    """
    monkeypatch.setattr(vram_utils, "is_apple_silicon", lambda: False)
    monkeypatch.setattr(system_utils, "is_apple_silicon", lambda: False)


@pytest.mark.parametrize(
    "total_mb, expected_gb",
    [("32768", 16.0), ("12288", 6.0), ("8192", 4.0)],
)
def test_default_max_vram_gb_is_card_aware(monkeypatch, total_mb, expected_gb):
    monkeypatch.setattr(
        subprocess, "check_output", lambda *args, **kwargs: f"{total_mb}\n"
    )
    assert system_utils.default_max_vram_gb() == expected_gb


def test_default_max_vram_gb_falls_back_to_6_without_nvidia_smi(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("nvidia-smi")

    monkeypatch.setattr(subprocess, "check_output", missing)
    assert system_utils.default_max_vram_gb() == 6.0


def test_default_max_vram_gb_falls_back_to_6_when_total_is_zero(monkeypatch):
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: "0\n")
    assert system_utils.default_max_vram_gb() == 6.0


@pytest.mark.parametrize(
    "total_mb, expected_gb",
    [("32768", 32.0), ("12288", 12.0), ("8192", 8.0)],
)
def test_the_settable_ceiling_is_the_card(monkeypatch, total_mb, expected_gb):
    """The default must always be settable: 16 GB on a 32 GB card was not."""
    monkeypatch.setattr(
        subprocess, "check_output", lambda *args, **kwargs: f"{total_mb}\n"
    )
    assert system_utils.max_vram_budget_gb() == expected_gb
    assert system_utils.default_max_vram_gb() <= system_utils.max_vram_budget_gb()


def test_the_settable_ceiling_falls_back_without_a_card(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("nvidia-smi")

    monkeypatch.setattr(subprocess, "check_output", missing)
    assert system_utils.max_vram_budget_gb() == system_utils.MAX_VRAM_BUDGET_GB


def test_a_windows_volume_label_that_fills_its_buffer_is_read(monkeypatch):
    """GetVolumeInformationW takes the label buffer's size in characters and
    may fill that many, so the size passed must fit the buffer."""

    def get_volume_information(root, buffer, size, *rest):
        buffer.value = "L" * (size - 1)
        return 1

    api = types.SimpleNamespace(GetVolumeInformationW=get_volume_information)
    monkeypatch.setattr(system_utils, "win32", lambda: api)
    monkeypatch.setattr(sys, "platform", "win32")

    assert system_utils.volume_label("D:") == "L" * 260


def test_a_windows_drive_type_is_read_through_the_shared_binding(monkeypatch):
    """GetDriveTypeW goes through the one ctypes binding, asked about the
    drive's root."""
    asked = []

    def get_drive_type(root):
        asked.append(root)
        return 2

    api = types.SimpleNamespace(GetDriveTypeW=get_drive_type)
    monkeypatch.setattr(system_utils, "win32", lambda: api)
    monkeypatch.setattr(sys, "platform", "win32")

    assert system_utils.device_kind("E:") == system_utils.DEVICE_KIND_REMOVABLE
    assert asked == ["E:\\"]


_LEFTOVER_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"


def _make_old(path):
    past = time.time() - system_utils.TEMP_LEFTOVER_MAX_AGE_SECONDS - 60
    os.utime(path, (past, past))


def _export_folder(root, name):
    folder = root / name
    folder.mkdir()
    (folder / "export.zip").write_bytes(b"test-zip")
    return folder


def test_the_temporary_folder_keeps_what_pixlstash_did_not_write(tmp_path, monkeypatch):
    """A person's folder can share a writer's prefix, and even have eight
    characters after it. Only a name with the writer's uuid goes."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    ours = _export_folder(tmp_path, f"pixlstash_export_{_LEFTOVER_ID}_ab12_xyz")
    theirs = [
        _export_folder(tmp_path, name)
        for name in (
            "pixlstash_backup_20261228",
            "pixlstash_export_holidays",
            f"pixlstash_export_{_LEFTOVER_ID}",
            f"pixlstash_export_{_LEFTOVER_ID}_ab12_xyz-mine",
            f"my_pixlstash_export_{_LEFTOVER_ID}_ab12_xyz",
            f"pixlstash_other_{_LEFTOVER_ID}_ab12_xyz",
        )
    ]
    for folder in (ours, *theirs):
        _make_old(folder)

    system_utils.sweep_temp_leftovers()

    assert not ours.exists()
    assert [f.name for f in theirs if not (f / "export.zip").exists()] == []


def test_the_temporary_folder_keeps_an_export_another_server_may_be_using(
    tmp_path, monkeypatch
):
    """Two servers can share a temporary folder, so an entry younger than the
    age limit stays."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    running = _export_folder(tmp_path, f"pixlstash_export_{_LEFTOVER_ID}_running1")
    almost = time.time() - system_utils.TEMP_LEFTOVER_MAX_AGE_SECONDS + 3600
    os.utime(running, (almost, almost))

    system_utils.sweep_temp_leftovers()

    assert (running / "export.zip").exists()


@pytest.mark.skipif(
    os.utime not in os.supports_follow_symlinks, reason="cannot set the age of a link"
)
def test_the_temporary_folder_sweep_follows_no_link(tmp_path, monkeypatch, caplog):
    """A link with a writer's name stays, and so does what it points at. rmtree
    refuses a link as well and the sweep logs that, so the empty log is what
    shows the link was left alone."""
    root = tmp_path / "temp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    elsewhere = _export_folder(tmp_path, "elsewhere")
    link = root / f"pixlstash_export_{_LEFTOVER_ID}_symlink1"
    link.symlink_to(elsewhere, target_is_directory=True)
    past = time.time() - system_utils.TEMP_LEFTOVER_MAX_AGE_SECONDS - 60
    os.utime(link, (past, past), follow_symlinks=False)

    with caplog.at_level(logging.WARNING, logger=system_utils.__name__):
        system_utils.sweep_temp_leftovers()

    assert not caplog.records
    assert link.is_symlink()
    assert (elsewhere / "export.zip").exists()


def test_the_temporary_folder_sweep_goes_on_past_an_entry_it_cannot_remove(
    tmp_path, monkeypatch, caplog
):
    """A file another program holds open cannot be removed on Windows, nor can
    another account's folder. The sweep runs while the server starts, so it logs
    that one and still removes the rest."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    folders = [
        _export_folder(tmp_path, f"pixlstash_export_{_LEFTOVER_ID}_leftove{number}")
        for number in (1, 2)
    ]
    for folder in folders:
        _make_old(folder)
    rmtree = shutil.rmtree
    refused = []

    def _refuse_the_first(path, *args, **kwargs):
        if not refused:
            refused.append(str(path))
            raise PermissionError(13, "Permission denied", str(path))
        rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _refuse_the_first)

    with caplog.at_level(logging.WARNING, logger=system_utils.__name__):
        system_utils.sweep_temp_leftovers()

    assert [str(folder) for folder in folders if folder.exists()] == refused
    assert refused[0] in caplog.text


def test_a_temporary_folder_that_cannot_be_listed_is_logged(
    tmp_path, monkeypatch, caplog
):
    """The sweep runs while the server starts, so neither a folder it cannot
    list nor a system with no usable temporary folder stops it."""
    missing = str(tmp_path / "missing")
    monkeypatch.setattr(tempfile, "tempdir", missing)

    def _no_usable_folder():
        raise FileNotFoundError(2, "No usable temporary directory found")

    with caplog.at_level(logging.WARNING, logger=system_utils.__name__):
        system_utils.sweep_temp_leftovers()
        monkeypatch.setattr(tempfile, "gettempdir", _no_usable_folder)
        system_utils.sweep_temp_leftovers()

    assert missing in caplog.text
    assert "No usable temporary directory found" in caplog.text
