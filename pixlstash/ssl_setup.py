"""Self-signed SSL certificate generation for the PixlStash server.

Extracted verbatim from ``pixlstash.server`` (Phase 2, §4.1 of the backend
refactor). ``SslSetupMixin`` generates a self-signed key/cert pair on demand for
the optional HTTPS listener. ``Server`` inherits the mixin so the original
``self._ensure_ssl_certificates()`` call site in ``__init__`` is unchanged.
"""

import os
import tempfile
import uuid

from pixlstash.listeners import _get_lan_ip
from pixlstash.pixl_logging import get_logger
from pixlstash.startup_checks import StartupCheckError
from pixlstash.startup_permissions import makedirs_private
from pixlstash.utils.atomic_write import replace_file

logger = get_logger(__name__)


def _ssl_pair_exists(keyfile: str, certfile: str) -> bool:
    """Return True when both files are there and False when neither is.

    Raises:
        StartupCheckError: One file is missing, or a link leads to a missing
            file. What is there belongs to the owner, so it is never replaced.
    """
    paths = {"ssl_keyfile": keyfile, "ssl_certfile": certfile}
    missing = [name for name, path in paths.items() if not os.path.exists(path)]
    if not missing:
        return True
    dead_links = [name for name in missing if os.path.islink(paths[name])]
    if len(missing) == 2 and not dead_links:
        return False

    failures = []
    for name in missing:
        note = " (a link to a missing file)" if name in dead_links else ""
        failures.append(
            f"HTTPS is on, but the file in {name} was not found{note}: {paths[name]}"
        )
    advice = (
        "PixlStash makes a key and a certificate only when neither file is there, "
        "so nothing was changed. Put the missing file back or correct the setting."
    )
    if len(missing) == 1 and not dead_links:
        (other,) = paths.keys() - missing
        advice += (
            f" If PixlStash made {paths[other]}, you can delete that file too and "
            "start again to get a new pair."
        )
    raise StartupCheckError([*failures, advice])


def _write_new_pair(
    key_pem: bytes, cert_pem: bytes, keyfile: str, certfile: str
) -> None:
    """Put a new key and its certificate in place, or neither of them.

    A cut file would count as present at the next start, so each is written
    beside its place first, and a failure removes all that was made here.
    """
    made = []
    try:
        # mkstemp makes it 0600: whoever reads the key can impersonate this server.
        key_fd, key_tmp = tempfile.mkstemp(dir=os.path.dirname(keyfile), suffix=".tmp")
        made.append(key_tmp)
        with os.fdopen(key_fd, "wb") as f:
            f.write(key_pem)
            f.flush()
            os.fsync(f.fileno())
        # Not mkstemp: the certificate is public and keeps a new file's mode.
        cert_tmp = f"{certfile}.{uuid.uuid4().hex}.tmp"
        made.append(cert_tmp)
        with open(cert_tmp, "xb") as f:
            f.write(cert_pem)
            f.flush()
            os.fsync(f.fileno())
        replace_file(key_tmp, keyfile)
        made.append(keyfile)
        replace_file(cert_tmp, certfile)
    except BaseException:
        for path in made:
            if not os.path.lexists(path):
                continue
            try:
                os.unlink(path)
            except OSError as exc:
                logger.warning(
                    "Could not remove %s after the HTTPS key and certificate were "
                    "not written: %s",
                    path,
                    exc,
                )
        raise


class SslSetupMixin:
    """On-demand self-signed certificate generation for ``Server``."""

    def _ensure_ssl_certificates(self):
        import datetime
        import ipaddress

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        keyfile = self._server_config.get("ssl_keyfile")
        certfile = self._server_config.get("ssl_certfile")
        if not _ssl_pair_exists(keyfile, certfile):
            makedirs_private(os.path.dirname(keyfile))
            os.makedirs(os.path.dirname(certfile), exist_ok=True)
            print(f"[SSL] Generating self-signed certificate: {certfile}, {keyfile}")
            try:
                private_key = rsa.generate_private_key(
                    public_exponent=65537,
                    key_size=2048,
                )
                subject = issuer = x509.Name(
                    [x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]
                )
                # The external listener binds 0.0.0.0 and is reached by LAN IP,
                # so cover localhost AND the loopback/LAN addresses in the SAN -
                # otherwise every remote HTTPS connection is a hostname *mismatch*
                # (worse than a plain untrusted-CA warning).
                san = [x509.DNSName("localhost")]
                for ip_text in ("127.0.0.1", _get_lan_ip()):
                    if not ip_text:
                        continue
                    try:
                        san.append(x509.IPAddress(ipaddress.ip_address(ip_text)))
                    except ValueError:
                        logger.debug("Skipping unparseable SAN address %r.", ip_text)
                now = datetime.datetime.now(datetime.timezone.utc)
                cert = (
                    x509.CertificateBuilder()
                    .subject_name(subject)
                    .issuer_name(issuer)
                    .public_key(private_key.public_key())
                    .serial_number(x509.random_serial_number())
                    .not_valid_before(now)
                    .not_valid_after(now + datetime.timedelta(days=365))
                    .add_extension(
                        x509.SubjectAlternativeName(san),
                        critical=False,
                    )
                    .sign(private_key, hashes.SHA256())
                )
                _write_new_pair(
                    private_key.private_bytes(
                        serialization.Encoding.PEM,
                        serialization.PrivateFormat.TraditionalOpenSSL,
                        serialization.NoEncryption(),
                    ),
                    cert.public_bytes(serialization.Encoding.PEM),
                    keyfile,
                    certfile,
                )
            except Exception as e:
                print(f"[SSL] Failed to generate self-signed certificate: {e}")
                raise
