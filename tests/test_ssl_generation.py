"""Tests for automatic self-signed SSL certificate generation."""

import datetime
import errno
import os
import ssl
import stat
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import NameOID

from pixlstash import ssl_setup
from pixlstash.pixl_logging import get_logger
from pixlstash.server import Server
from pixlstash.startup_checks import (
    StartupCheckError,
    StartupCheckOutcome,
    StartupChecks,
)

logger = get_logger(__name__)
needs_links = pytest.mark.skipif(
    os.name == "nt", reason="links need a privilege on Windows"
)


def _make_ssl_config(tmpdir, keyfile_name="key.pem", certfile_name="cert.pem"):
    return {
        "require_ssl": True,
        "ssl_keyfile": os.path.join(tmpdir, keyfile_name),
        "ssl_certfile": os.path.join(tmpdir, certfile_name),
    }


def _call_ensure_ssl(server_config):
    """Invoke _ensure_ssl_certificates without constructing a full Server."""
    instance = object.__new__(Server)
    instance._server_config = server_config
    instance._ensure_ssl_certificates()


class TestEnsureSslCertificates:
    def test_generates_key_and_cert_files(self, tmp_path):
        config = _make_ssl_config(str(tmp_path))
        _call_ensure_ssl(config)

        assert os.path.exists(config["ssl_keyfile"]), "Key file was not created"
        assert os.path.exists(config["ssl_certfile"]), "Cert file was not created"

    def test_generated_cert_is_valid_pem(self, tmp_path):
        config = _make_ssl_config(str(tmp_path))
        _call_ensure_ssl(config)

        with open(config["ssl_certfile"], "rb") as f:
            cert_pem = f.read()

        cert = x509.load_pem_x509_certificate(cert_pem)
        assert cert is not None

    def test_generated_key_is_valid_pem(self, tmp_path):
        config = _make_ssl_config(str(tmp_path))
        _call_ensure_ssl(config)

        with open(config["ssl_keyfile"], "rb") as f:
            key_pem = f.read()

        key = serialization.load_pem_private_key(key_pem, password=None)
        assert key is not None

    def test_cert_common_name_is_localhost(self, tmp_path):
        config = _make_ssl_config(str(tmp_path))
        _call_ensure_ssl(config)

        with open(config["ssl_certfile"], "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())

        cn = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        assert len(cn) == 1
        assert cn[0].value == "localhost"

    def test_cert_has_localhost_san(self, tmp_path):
        config = _make_ssl_config(str(tmp_path))
        _call_ensure_ssl(config)

        with open(config["ssl_certfile"], "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())

        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        dns_names = san.value.get_values_for_type(x509.DNSName)
        assert "localhost" in dns_names

    def test_cert_validity_is_approximately_one_year(self, tmp_path):
        config = _make_ssl_config(str(tmp_path))
        _call_ensure_ssl(config)

        with open(config["ssl_certfile"], "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())

        validity = cert.not_valid_after_utc - cert.not_valid_before_utc
        assert datetime.timedelta(days=364) <= validity <= datetime.timedelta(days=366)

    def test_cert_is_not_yet_expired(self, tmp_path):
        config = _make_ssl_config(str(tmp_path))
        _call_ensure_ssl(config)

        with open(config["ssl_certfile"], "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())

        now = datetime.datetime.now(datetime.timezone.utc)
        assert cert.not_valid_before_utc <= now <= cert.not_valid_after_utc

    def test_does_not_overwrite_existing_files(self, tmp_path):
        config = _make_ssl_config(str(tmp_path))
        _call_ensure_ssl(config)

        keyfile_mtime = os.path.getmtime(config["ssl_keyfile"])
        certfile_mtime = os.path.getmtime(config["ssl_certfile"])

        _call_ensure_ssl(config)

        assert os.path.getmtime(config["ssl_keyfile"]) == keyfile_mtime
        assert os.path.getmtime(config["ssl_certfile"]) == certfile_mtime

    def test_creates_intermediate_directories(self, tmp_path):
        nested_dir = str(tmp_path / "a" / "b" / "c")
        config = _make_ssl_config(nested_dir)
        _call_ensure_ssl(config)

        assert os.path.exists(config["ssl_keyfile"])
        assert os.path.exists(config["ssl_certfile"])

    @pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
    def test_the_key_and_its_new_folder_are_private(self, tmp_path):
        config = _make_ssl_config(str(tmp_path / "ssl"))
        old_umask = os.umask(0o022)
        try:
            _call_ensure_ssl(config)
        finally:
            os.umask(old_umask)

        assert stat.S_IMODE(os.stat(config["ssl_keyfile"]).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(tmp_path / "ssl").st_mode) == 0o700

    @pytest.mark.parametrize(
        "there, link",
        [
            ("ssl_keyfile", False),
            pytest.param("ssl_keyfile", True, marks=needs_links),
            ("ssl_certfile", False),
        ],
    )
    def test_one_missing_file_stops_and_the_other_is_left_alone(
        self, tmp_path, there, link
    ):
        """The one that is there can be the owner's own key, and nobody can make
        that again."""
        config = _make_ssl_config(str(tmp_path), "k/key.pem", "c/cert.pem")
        (absent,) = {"ssl_keyfile", "ssl_certfile"} - {there}
        path = Path(config[there])
        path.parent.mkdir()
        own = tmp_path / "own.pem" if link else path
        own.write_bytes(b"the owner's file")
        own.chmod(0o640)
        if link:
            path.symlink_to(own)
        before = own.stat()

        with pytest.raises(StartupCheckError) as refused:
            _call_ensure_ssl(config)

        assert absent in str(refused.value) and config[absent] in str(refused.value)
        assert own.read_bytes() == b"the owner's file"
        assert own.stat().st_mode == before.st_mode
        assert path.is_symlink() == link
        assert not os.path.lexists(os.path.dirname(config[absent]))
        # The checks that run just before must not promise a new certificate.
        outcome = StartupCheckOutcome()
        StartupChecks(config, "", logger)._check_optional_dependencies(outcome)
        assert not [w for w in outcome.warnings if "self-signed" in w]

    @needs_links
    def test_a_link_to_a_missing_file_is_not_replaced(self, tmp_path):
        """certbot's files are links, and dead when its folder is not mounted."""
        config = _make_ssl_config(str(tmp_path))
        link = tmp_path / "key.pem"
        link.symlink_to(tmp_path / "archive" / "privkey1.pem")

        with pytest.raises(StartupCheckError, match="ssl_keyfile .*link"):
            _call_ensure_ssl(config)

        assert list(tmp_path.iterdir()) == [link] and link.is_symlink()

    @pytest.mark.parametrize(
        "full_at", ["key write", "certificate write", "certificate move"]
    )
    def test_a_full_disk_leaves_no_part_of_the_pair(
        self, tmp_path, monkeypatch, full_at
    ):
        """A cut file would count as present, so no later start could recover."""
        config = _make_ssl_config(str(tmp_path))
        full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

        def opening(real, step):
            def opens(*args, **kwargs):
                f = real(*args, **kwargs)
                if step == full_at:
                    write = f.write

                    def cut(data):
                        write(data[:20])
                        f.flush()
                        raise full

                    f.write = cut
                return f

            return opens

        def moving(src, dst, real=os.replace):
            if full_at == "certificate move" and dst == config["ssl_certfile"]:
                raise full
            real(src, dst)

        with monkeypatch.context() as disk:
            disk.setattr(os, "fdopen", opening(os.fdopen, "key write"))
            disk.setattr(
                ssl_setup, "open", opening(open, "certificate write"), raising=False
            )
            disk.setattr(os, "replace", moving)
            with pytest.raises(OSError) as refused:
                _call_ensure_ssl(config)

        assert refused.value is full
        assert list(tmp_path.iterdir()) == []
        _call_ensure_ssl(config)
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(
            config["ssl_certfile"], config["ssl_keyfile"]
        )

    def test_key_matches_cert_public_key(self, tmp_path):
        config = _make_ssl_config(str(tmp_path))
        _call_ensure_ssl(config)

        with open(config["ssl_keyfile"], "rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)
        with open(config["ssl_certfile"], "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())

        key_pub = key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        cert_pub = cert.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        assert key_pub == cert_pub


# ---------------------------------------------------------------------------
# init_server_config: SSL paths live in the config only when SSL is enabled.
# Regression guard for "startup keeps adding ssl_keyfile/ssl_certfile to my
# server-config even though require_ssl is off."
# ---------------------------------------------------------------------------


class TestSslConfigPersistence:
    def test_fresh_config_omits_ssl_paths_when_ssl_off(self, tmp_path):
        import json

        path = str(tmp_path / "server-config.json")
        cfg = Server.init_server_config(path)

        assert cfg.get("require_ssl") is False
        assert "ssl_keyfile" not in cfg
        assert "ssl_certfile" not in cfg
        # And nothing SSL-shaped was written to disk.
        with open(path) as f:
            on_disk = json.load(f)
        assert "ssl_keyfile" not in on_disk
        assert "ssl_certfile" not in on_disk

    def test_existing_ssl_paths_stripped_when_ssl_off(self, tmp_path):
        """A config polluted with ssl paths from an older build (require_ssl
        off) has them removed - they would never be read and just reappear."""
        import json

        path = str(tmp_path / "server-config.json")
        with open(path, "w") as f:
            json.dump(
                {
                    "require_ssl": False,
                    "ssl_keyfile": "/old/key.pem",
                    "ssl_certfile": "/old/cert.pem",
                },
                f,
            )

        cfg = Server.init_server_config(path)
        assert "ssl_keyfile" not in cfg
        assert "ssl_certfile" not in cfg

    def test_ssl_paths_injected_when_ssl_on_and_missing(self, tmp_path):
        import json

        path = str(tmp_path / "server-config.json")
        with open(path, "w") as f:
            json.dump({"require_ssl": True}, f)

        cfg = Server.init_server_config(path)
        assert cfg["ssl_keyfile"], "ssl_keyfile must be defaulted when SSL is on"
        assert cfg["ssl_certfile"], "ssl_certfile must be defaulted when SSL is on"
        assert os.path.isabs(cfg["ssl_keyfile"])
        assert os.path.isabs(cfg["ssl_certfile"])

    def test_custom_ssl_paths_preserved_when_ssl_on(self, tmp_path):
        import json

        path = str(tmp_path / "server-config.json")
        with open(path, "w") as f:
            json.dump(
                {
                    "require_ssl": True,
                    "ssl_keyfile": "/custom/k.pem",
                    "ssl_certfile": "/custom/c.pem",
                },
                f,
            )

        cfg = Server.init_server_config(path)
        assert cfg["ssl_keyfile"] == "/custom/k.pem"
        assert cfg["ssl_certfile"] == "/custom/c.pem"
