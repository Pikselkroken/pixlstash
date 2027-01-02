"""Link a local owner's ComfyUI to PixlStash: one ComfyUI-only token, written in.

The ComfyUI-PixlStash nodes call back into PixlStash with a URL, a token and a
certificate choice they read from ComfyUI's own persisted settings
(``user/default/comfy.settings.json``, keys ``PixlStash.*``). ComfyUI's
``POST /settings`` merges a JSON object into that file, so linking is three
settings written over ComfyUI's HTTP API; the pack needs no route of its own.

Owner decisions (2026-10-06), which this module implements and nothing more:

* The token carries the ComfyUI scope (#1811, ``auth.COMFYUI_SCOPE``): the
  routes the ComfyUI-PixlStash nodes call and nothing else, so it cannot
  delete, change settings or make tokens.
* It covers the library that is open when ComfyUI is linked. The owner can
  set it to cover every library afterwards
  (``AuthService.set_token_libraries``); the owner's own session linking the
  same ComfyUI again keeps that.
* The token works only from ComfyUI's own address (#1810). ComfyUI serves its
  settings, token included, to anyone who can reach it, so the token is bound
  to the source address PixlStash sees on the link's round-trip check, and
  refused from anywhere else (see ``auth.TOKEN_BIND_PENDING``).
* Linking is only for a ComfyUI on this computer (over PixlStash's configured
  port, or the desktop window's loopback listener only when PixlStash does not
  serve that port), or on the Docker host when PixlStash runs in Docker. A
  ComfyUI on another computer is refused (#5396): ComfyUI has no password, so
  anyone on the network could read the key from its settings. A link to one
  made by an older build is revoked at start-up (:func:`retire_other_computers`).

Each ComfyUI connection (``services/comfyui_connections.py``) is linked with
its own key and stays linked when the owner switches between them (#2194).
The record of each live link (which token, which URL) is kept in the server
config under :data:`LINKS_CONFIG_KEY`, keyed by connection id, so removing a
connection can revoke exactly its token, and each session re-sends the URL
ComfyUI should call (:func:`reannounce`). :func:`adopt_single_record` moves the one record older
builds kept (:data:`LINK_CONFIG_KEY`) onto its connection.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import threading
import time
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlsplit

import requests
from cryptography import x509
from fastapi import HTTPException, Request
from sqlmodel import select

from pixlstash.auth import (
    COMFYUI_SCOPE,
    TOKEN_BIND_PENDING,
    is_local_ip,
    token_follows_active_library,
)
from pixlstash.database import DBPriority
from pixlstash.db_models import UserToken
from pixlstash.listeners import listen_address
from pixlstash.pixl_logging import get_logger
from pixlstash.server_config_io import persist_server_config
from pixlstash.services import comfy_cloud, comfyui_connections
from pixlstash.services.comfyui_service import (
    NO_PROXY,
    OTHER_COMPUTER,
    OTHER_COMPUTER_DETAIL,
    comfyui_can_open_workflows,
    comfyui_place,
    normalize_comfyui_url,
    on_another_computer,
    probe_comfyui,
)

logger = get_logger(__name__)

# Before #2194: the one link record, moved into the map at start-up.
LINK_CONFIG_KEY = "comfyui_link"
# ``{connection_id: record}``, one record per linked connection.
LINKS_CONFIG_KEY = "comfyui_links"
TOKEN_DESCRIPTION = "ComfyUI (linked)"

# The pack's ComfyUI settings ids (ComfyUI-PixlStash connection.py).
SETTING_URL = "PixlStash.ServerURL"
SETTING_TOKEN = "PixlStash.APIToken"
SETTING_SSL = "PixlStash.VerifySSL"
SETTING_CA = "PixlStash.CACertificate"

STEP_IDS = ("reach", "nodes", "link", "check")

# One link or unlink at a time: two concurrent links would each mint a token and
# the second record would orphan the first.
# ponytail: one lock for every connection; per-connection locks if links are
# ever automated.
_LINK_LOCK = threading.Lock()

# ``(connection_id, token_public_id, url)`` per ComfyUI told this session.
_told_this_session: set[tuple] = set()
REANNOUNCE_RETRY_SECONDS = 30.0


class LinkRefused(Exception):
    """The link step cannot go ahead; ``reason`` is the API's code for why."""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason


def _step(state: str, detail: Optional[str] = None, reason: Optional[str] = None):
    return {"state": state, "detail": detail, "reason": reason}


def _addresses(host: str) -> list:
    """Every address *host* resolves to, IPv4-mapped IPv6 unwrapped."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        logger.info("Could not resolve ComfyUI host %r: %s", host, exc)
        return []
    found = []
    for info in infos:
        try:
            address = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        except ValueError:
            continue
        if address.version == 6 and address.ipv4_mapped:
            address = address.ipv4_mapped
        found.append(address)
    return found


def locate(comfyui_url: str) -> tuple[Optional[str], Optional[str]]:
    """Where ComfyUI is, and the URL that reaches exactly that place.

    ``("this_computer" | "docker_host", pinned_url)``, or ``(None, None)``
    for anywhere else (see ``comfyui_service.comfyui_place``). **Every**
    address the host resolves to must qualify, because the HTTP client tries
    each in turn: loopback for this computer, and loopback or private for the
    Docker host, which Docker names on its own network. The pinned URL names
    the vetted address as an IP literal, so a request carrying the token cannot
    be steered by a second lookup (DNS rebinding) to a host that was not
    checked.

    Raises:
        ValueError: *comfyui_url* is not a plain http(s) address.
    """
    base = normalize_comfyui_url(comfyui_url)
    where = comfyui_place(base)
    if where is None:
        return None, None
    parts = urlsplit(base)
    addresses = _addresses(parts.hostname or "")
    if not addresses or any(a.is_unspecified or a.is_multicast for a in addresses):
        return None, None
    if not all(
        a.is_loopback or (where == "docker_host" and is_local_ip(str(a)))
        for a in addresses
    ):
        return None, None
    chosen = sorted(addresses, key=lambda a: (a.version, int(a)))[0]
    host = f"[{chosen}]" if chosen.version == 6 else str(chosen)
    netloc = f"{host}:{parts.port}" if parts.port else host
    return where, f"{parts.scheme}://{netloc}{parts.path}"


def unresolved_detail(comfyui_url: str) -> Optional[str]:
    """Why :func:`locate` found no place, when the name is on this computer
    but did not resolve just now: a lookup to try again, not another
    computer. None otherwise."""
    base = normalize_comfyui_url(comfyui_url)
    host = urlsplit(base).hostname or ""
    if comfyui_place(base) is None or _addresses(host):
        return None
    return (
        f"PixlStash could not look up {host} just now. Check that ComfyUI is "
        "running, then try again."
    )


def _cert_covers(cert_pem: bytes, ip: str) -> bool:
    """Whether the PEM certificate names *ip*; False for one that will not
    parse (DER, a key, a corrupt file), which the pack could not verify by."""
    try:
        cert = x509.load_pem_x509_certificate(cert_pem)
    except ValueError as exc:
        logger.warning("PixlStash's HTTPS certificate does not parse: %s", exc)
        return False
    try:
        names = cert.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value
    except x509.ExtensionNotFound:
        return False
    return ipaddress.ip_address(ip) in names.get_values_for_type(x509.IPAddress)


def _read_cert(server) -> bytes:
    """PixlStash's HTTPS certificate, which the pack verifies against.

    Raises:
        LinkRefused: HTTPS is on but the certificate is not configured or
            cannot be read.
    """
    certfile = server._server_config.get("ssl_certfile")
    if not certfile:
        raise LinkRefused(
            "certificate_missing",
            "HTTPS is on, but PixlStash has no certificate configured to hand "
            "ComfyUI. Restart PixlStash to make one.",
        )
    try:
        with open(certfile, "rb") as handle:
            return handle.read()
    except OSError as exc:
        logger.warning("Could not read the HTTPS certificate %s: %s", certfile, exc)
        raise LinkRefused(
            "certificate_missing",
            f"PixlStash could not read its HTTPS certificate at {certfile}: {exc}",
        ) from exc


def _is_desktop() -> bool:
    return os.environ.get("PIXLSTASH_INSTALL_TYPE", "").strip().lower() == "electron"


def _loopback_port(server) -> int:
    return listen_address(server._server_config)[1]


def reached_on_the_windows_port(server, request) -> bool:
    """Whether *request* came in on the desktop window's own port.

    That port is this install's and can change, so nothing a person follows or
    keeps may name it: only the configured port may be linked to.
    """
    port = (request.scope.get("server") or (None, None))[1]
    return _is_desktop() and port != int(server._server_config.get("port", 9537))


def _external_listener_up(server) -> bool:
    """Whether the desktop serves its configured port: the rule
    ``_build_electron_configs`` binds the external listener by, and that its
    port could be opened when PixlStash started. Another program may have held
    it then, and must not be sent the key. One that takes 127.0.0.1 on the same
    port later is not noticed here.
    """
    return (
        bool(server._server_config.get("external_server_enabled", False))
        and server._external_listener_error is None
        and bool(server._external_listener_password_ready())
    )


def _cert_for_loopback(server) -> Optional[str]:
    """PixlStash's certificate, if it names 127.0.0.1; else ``None``, logged.

    One the owner supplied may name only the machine's network address, and
    the pack verifying against it would then refuse every call to 127.0.0.1.
    """
    try:
        cert = _read_cert(server)
    except LinkRefused as refused:
        logger.warning(
            "A ComfyUI on this computer is linked through the window's "
            "listener instead of port %s: %s",
            server._server_config.get("port", 9537),
            refused,
        )
        return None
    if not _cert_covers(cert, "127.0.0.1"):
        logger.warning(
            "A ComfyUI on this computer is linked through the window's "
            "listener instead of port %s: PixlStash's HTTPS certificate does "
            "not name 127.0.0.1.",
            server._server_config.get("port", 9537),
        )
        return None
    return cert.decode()


def link_target(server, where: str, pinned_url: str) -> tuple[str, Optional[str]]:
    """The PixlStash URL ComfyUI should call, and the certificate to trust.

    *where* is :func:`locate`'s. A ComfyUI on the Docker host calls the port
    PixlStash's container listens on through the host's own loopback, which
    reaches it where Docker publishes that port on the same number.

    Raises:
        LinkRefused: HTTPS is on but the certificate cannot be read, or does
            not name 127.0.0.1 where ComfyUI must call it there.
    """
    config = server._server_config
    https = bool(config.get("require_ssl", False))
    if not _is_desktop() or where == "docker_host":
        scheme = "https" if https else "http"
        url = f"{scheme}://127.0.0.1:{_loopback_port(server)}"
        if not https:
            return url, None
        cert = _read_cert(server)
        if not _cert_covers(cert, "127.0.0.1"):
            raise LinkRefused(
                "certificate_mismatch",
                "PixlStash's HTTPS certificate does not name 127.0.0.1, the "
                "address ComfyUI calls it on. Add 127.0.0.1 to the certificate.",
            )
        return url, cert.decode()
    if _external_listener_up(server):
        # The configured port, never the window's: the loopback port is
        # this install's own (`stableLoopbackPort`), so another install or
        # a test run on this computer has another, and moves ComfyUI off
        # ours. The external listener binds 0.0.0.0, so 127.0.0.1 reaches
        # it, over HTTPS only with a certificate that names 127.0.0.1.
        port = int(config.get("port", 9537))
        if not https:
            return f"http://127.0.0.1:{port}", None
        cert = _cert_for_loopback(server)
        if cert is not None:
            return f"https://127.0.0.1:{port}", cert
    # Nothing ComfyUI can use serves the configured port: the window's own
    # listener, always plain HTTP, re-sent each session (`reannounce`).
    return f"http://127.0.0.1:{_loopback_port(server)}", None


def _records(server) -> dict:
    """``{connection_id: record}`` for every linked connection."""
    return server._server_config.get(LINKS_CONFIG_KEY) or {}


def link_record(server, connection_id: Optional[str]) -> dict:
    """The connection's link record, or ``{}`` when it is not linked."""
    return _records(server).get(connection_id) or {} if connection_id else {}


def link_status(server, connection_id: Optional[str]) -> dict:
    """The connection's live link. ``bound_address`` is where its token works from;
    ``refused_from`` the last other address it was used from since start-up
    (ComfyUI's address changed, or somebody else has the key); ``exposure``
    whether other computers can reach the linked ComfyUI (see :func:`exposure`);
    ``token_id`` and ``all_libraries`` the key's row and whether it covers
    every library, which ``PUT /users/me/token/{token_id}/libraries`` changes.
    """
    record = link_record(server, connection_id)
    public_id = record.get("token_public_id")
    token = _token(server, public_id) if public_id else None
    return {
        "linked": bool(public_id),
        "comfyui_url": record.get("comfyui_url"),
        "pixlstash_url": record.get("pixlstash_url"),
        "where": record.get("where"),
        "linked_at": record.get("linked_at"),
        "bound_address": record.get("bound_address"),
        "refused_from": (
            server.auth.bound_token_refusals.get(public_id) if public_id else None
        ),
        "exposure": record.get("exposure"),
        "token_id": token.id if token else None,
        "all_libraries": bool(token and token_follows_active_library(token)),
    }


def exposure(where: Optional[str], probe: dict) -> Optional[str]:
    """Whether computers other than ComfyUI's own can reach it, and so can use
    PixlStash through the pack's routes: ``"listening"`` (started with
    ``--listen``), or None (this computer only, or not known). *where* is
    unused since a ComfyUI on another computer is no longer linked (#5396)."""
    if probe.get("listens_on_network"):
        return "listening"
    return None


def _token(server, public_id: str) -> Optional[UserToken]:
    """The link's token row, or None when it is gone."""

    def find(session):
        return session.exec(
            select(UserToken).where(UserToken.public_id == public_id)
        ).first()

    return server.auth._db.run_task(find, priority=DBPriority.IMMEDIATE)


def _save_record(server, connection_id: str, record: Optional[dict]) -> None:
    records = dict(_records(server))
    if record is None:
        records.pop(connection_id, None)
    else:
        records[connection_id] = record
    server._server_config[LINKS_CONFIG_KEY] = records
    _persist(server)


def _persist(server) -> None:
    config_path = getattr(server, "_server_config_path", None)
    if config_path:
        persist_server_config(config_path, server._server_config)


def _write_settings(pinned_url: str, settings: dict) -> None:
    """Merge *settings* into ComfyUI's persisted settings. Raises on refusal.

    Never follows a redirect: ``requests`` re-sends the body, token included,
    to whatever ``Location`` names, and that host was never checked. Only a
    200 is success.
    """
    response = requests.post(
        f"{pinned_url}settings",
        json=settings,
        timeout=10,
        allow_redirects=False,
        proxies=NO_PROXY,
    )
    if response.status_code != 200:
        raise requests.HTTPError(
            f"ComfyUI answered HTTP {response.status_code} to the settings write"
        )


def _revoke(server, request: Request, public_id: str) -> None:
    """Revoke by ``public_id``, never by row id: SQLite reuses row ids, so a
    stored integer can come to name an unrelated token."""
    token = _token(server, public_id)
    if token is None:
        logger.info("ComfyUI link token %s was already gone.", public_id)
        return
    try:
        server.auth.delete_token(request, token.id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        logger.info("ComfyUI link token %s was already gone.", public_id)


def _check_round_trip(pinned_url: str, token: str) -> Optional[str]:
    """``None`` when ComfyUI reached PixlStash with *token*, else why not.

    The pack's proxy takes the token from the caller and the URL and
    certificate from ComfyUI's settings, so a 200 proves the settings just
    written reach PixlStash and PixlStash accepts the token.
    """
    try:
        response = requests.get(
            f"{pinned_url}pixlstash/sort_mechanisms",
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
            allow_redirects=False,
            proxies=NO_PROXY,
        )
    except requests.RequestException as exc:
        logger.warning("ComfyUI link check at %s failed: %s", pinned_url, exc)
        return f"ComfyUI did not answer the check: {exc}"
    if response.status_code == 200:
        return None
    try:
        said = response.json().get("error")
    except (ValueError, AttributeError):
        said = None
    logger.warning(
        "ComfyUI link check at %s: HTTP %s (%s)",
        pinned_url,
        response.status_code,
        said,
    )
    return said or f"ComfyUI answered the check with HTTP {response.status_code}."


def link(server, request: Request, connection: Optional[dict]) -> dict:
    """Link *connection* (an entry of ``comfyui_connections.read``) at its own
    address, current or not. Run the four steps; the reply's ``steps`` say how
    far it got and why. Only this connection's earlier key is replaced."""
    with _LINK_LOCK:
        return _link(server, request, connection)


def _link(server, request: Request, connection: Optional[dict]) -> dict:
    steps = {step: _step("not_run") for step in STEP_IDS}

    exposed = None

    def reply(linked: bool = False) -> dict:
        return {
            "linked": linked,
            "link": link_status(server, connection_id),
            "steps": [{"id": step, **steps[step]} for step in STEP_IDS],
            "exposure": exposed,
        }

    connection_id = (connection or {}).get("id")
    saved_url = (connection or {}).get("url")
    if not saved_url:
        steps["reach"] = _step("failed", "No ComfyUI address is saved.")
        return reply()
    # Read again under the lock: a remove or move that held it first would
    # otherwise leave this link's key recorded for a connection that is gone.
    if not _still_listed(server, connection):
        steps["reach"] = _step(
            "failed",
            "This connection was removed or moved while the link waited. Try again.",
            "connection_changed",
        )
        return reply()
    try:
        where, pinned = locate(saved_url)
        # Nothing is asked of a ComfyUI on another computer (#5396), and the
        # probe asks the vetted address, so a second lookup cannot steer it.
        probe = probe_comfyui(pinned) if where else None
    except ValueError as exc:
        steps["reach"] = _step("failed", str(exc))
        return reply()
    if where is None:
        lookup = unresolved_detail(saved_url)
        steps["reach"] = (
            _step("failed", lookup)
            if lookup
            else _step("failed", OTHER_COMPUTER_DETAIL, OTHER_COMPUTER)
        )
        return reply()
    if not probe["reachable"]:
        steps["reach"] = _step("failed", probe["detail"])
        return reply()
    # The address as saved: what the record, the key's label and a later
    # link of the same ComfyUI go by.
    comfyui_url = normalize_comfyui_url(saved_url)
    exposed = exposure(where, probe)
    place = {
        "this_computer": "on this computer",
        "docker_host": "on the computer Docker runs on",
    }[where]
    steps["reach"] = _step("done", f"{urlsplit(comfyui_url).netloc} · {place}")

    has_pack = comfyui_can_open_workflows(pinned.rstrip("/"))
    if has_pack is None:
        steps["nodes"] = _step("failed", "ComfyUI did not list its extensions.")
        return reply()
    if not has_pack:
        steps["nodes"] = _step(
            "needs_you",
            "The PixlStash nodes are not installed in this ComfyUI, or are too old.",
            "pack_missing",
        )
        return reply()
    steps["nodes"] = _step("done", "Installed")

    # ComfyUI keeps one PixlStash key, so a second connection to the same
    # ComfyUI (localhost and 127.0.0.1) would overwrite the first one's key.
    twin = next(
        (
            other_id
            for other_id, other in _records(server).items()
            if other_id != connection_id and _pinned(other) == pinned
        ),
        None,
    )
    if twin is not None:
        steps["link"] = _step(
            "needs_you",
            "Another connection is already linked to this same ComfyUI, which "
            "holds one key. Remove one of the two connections.",
            "already_linked",
        )
        return reply()
    try:
        pixlstash_url, cert = link_target(server, where, pinned)
    except LinkRefused as refused:
        steps["link"] = _step("needs_you", str(refused), refused.reason)
        return reply()

    minted = server.auth.create_token(
        request,
        # Several keys can be live at once; the address tells them apart under
        # Account > API Tokens.
        f"{TOKEN_DESCRIPTION} · {urlsplit(comfyui_url).netloc}",
        scope=COMFYUI_SCOPE,
        bound_address=TOKEN_BIND_PENDING,
    )
    public_id = minted["public_id"]
    previous = link_record(server, connection_id)
    replaced = previous.get("token_public_id")
    old_key = _token(server, replaced) if replaced else None
    if (
        old_key is not None
        and token_follows_active_library(old_key)
        and previous.get("comfyui_url") == comfyui_url
    ):
        # Linking the same ComfyUI again must not quietly undo "Use in every
        # library". Through the owner's own operation, so a token that links
        # again gets a key for the open library only, as on a first link.
        try:
            server.auth.set_token_libraries(request, minted["token_id"], True)
        except HTTPException as refused:
            if refused.status_code != 403:
                _revoke(server, request, public_id)
                raise
            logger.info(
                "ComfyUI link token %s replaces one that covered every "
                "library, but covers only the open one: %s",
                public_id,
                refused.detail,
            )
        except Exception:
            logger.exception(
                "Could not carry every-library reach over to ComfyUI link "
                "token %s; revoking it.",
                public_id,
            )
            _revoke(server, request, public_id)
            raise
    try:
        _write_settings(
            pinned,
            {
                SETTING_URL: pixlstash_url,
                SETTING_TOKEN: minted["token"],
                SETTING_SSL: True,
                SETTING_CA: cert or "",
            },
        )
    except requests.RequestException as exc:
        logger.warning("Writing PixlStash settings into ComfyUI failed: %s", exc)
        _revoke(server, request, public_id)
        steps["link"] = _step(
            "failed", f"ComfyUI refused the settings: {exc}", "write_failed"
        )
        return reply()
    old_record = _records(server).get(connection_id)
    old_token = (old_record or {}).get("token_public_id")
    record = {
        "token_public_id": public_id,
        "comfyui_url": comfyui_url,
        "pixlstash_url": pixlstash_url,
        "where": where,
        "linked_at": datetime.now(timezone.utc).isoformat(),
        "exposure": exposed,
    }
    try:
        _save_record(server, connection_id, record)
    except Exception:
        # ComfyUI holds the token but no record does, so nothing could ever
        # revoke it: revoke it now, and take it back from ComfyUI.
        logger.exception("Recording the ComfyUI link failed; revoking its token.")
        records = dict(_records(server))
        if old_record is None:
            records.pop(connection_id, None)
        else:
            records[connection_id] = old_record
        server._server_config[LINKS_CONFIG_KEY] = records
        _revoke(server, request, public_id)
        _clear_comfyui_key(pinned, comfyui_url)
        raise
    leftover = ""
    if old_token and old_token != public_id:
        try:
            _revoke(server, request, old_token)
        except Exception:
            # The new link is recorded and works; failing the request now would
            # report a link that exists as broken. The replaced token is still
            # a live key, so say so here and in the reply.
            logger.exception(
                "ComfyUI is linked with token %s, but revoking the token it "
                "replaced (public id %s) failed: that token is STILL LIVE. "
                "Delete it under Account > API Tokens.",
                public_id,
                old_token,
            )
            leftover = (
                "The key it replaced could not be revoked and still works: "
                "delete the older one under Account › API Tokens."
            )
    logger.info(
        "ComfyUI at %s linked to %s with a ComfyUI-only key (token %s; replaced %s).",
        comfyui_url,
        pixlstash_url,
        minted["token_id"],
        (old_record or {}).get("comfyui_url") or "no earlier link",
    )
    steps["link"] = _step(
        "done",
        " ".join(
            filter(
                None,
                [
                    f"A key for the PixlStash nodes only, through {pixlstash_url}.",
                    leftover,
                ],
            )
        ),
    )

    problem = _check_round_trip(pinned, minted["token"])
    token = None if problem else _token(server, public_id)
    bound = token.bound_address if token else None
    if not problem and bound in (None, TOKEN_BIND_PENDING):
        # A 200 that did not come through PixlStash with this token: nothing
        # bound it, so it is not ComfyUI's.
        logger.warning(
            "ComfyUI link check at %s answered 200 but token %s was never "
            "used; undoing the link.",
            pinned,
            public_id,
        )
        problem = "ComfyUI answered the check without using its new key."
    if problem:
        # ComfyUI holds a token that does not work from there.
        # Undo the link entirely, so no live token is left that the link
        # record says nothing useful about, and the status agrees with the
        # reply.
        _unlink(server, request, connection_id)
        steps["link"] = _step(
            "failed",
            " ".join(
                filter(None, ["Undone: ComfyUI could not use the key.", leftover])
            ),
        )
        steps["check"] = _step("failed", problem, "check_failed")
        return reply()
    _save_record(server, connection_id, {**record, "bound_address": bound})
    logger.info("ComfyUI link token %s is bound to %s.", public_id, bound)
    steps["check"] = _step(
        "done",
        f"ComfyUI reached PixlStash with its new key, which now works only "
        f"from {bound}.",
    )
    return reply(linked=True)


def unlink(server, request: Request, connection_id: Optional[str], then=None):
    """Revoke the connection's key and clear ComfyUI's copy, best effort.

    A revoke that fails raises and leaves the record, so a connection is never
    removed while its key still works. *then*, when given, runs under the same
    hold of the link lock and its result is returned: a remove or move that
    changes the list there cannot interleave with a link of that connection.
    """
    with _LINK_LOCK:
        result = _unlink(server, request, connection_id)
        return then() if then is not None else result


def _still_listed(server, connection: dict) -> bool:
    """Whether *connection* is still listed, at the same address."""
    return any(
        entry["id"] == connection["id"] and entry["url"] == connection["url"]
        for entry in comfyui_connections.read(server.auth.get_user())
    )


def _pinned(record: dict) -> Optional[str]:
    """The recorded ComfyUI, re-vetted: only ever a local address."""
    try:
        where, pinned = locate(record.get("comfyui_url") or "")
    except ValueError as exc:
        logger.warning("The recorded ComfyUI address is not usable: %s", exc)
        return None
    return pinned if where else None


def _unlink(server, request: Request, connection_id: Optional[str]) -> dict:
    record = link_record(server, connection_id)
    if not record:
        return {"linked": False}
    if record.get("token_public_id"):
        _revoke(server, request, record["token_public_id"])
    # No record is no link: Disconnect asks whenever it cannot tell.
    pinned = _pinned(record) if record.get("comfyui_url") else None
    if pinned:
        _clear_comfyui_key(pinned, record["comfyui_url"])
    _save_record(server, connection_id, None)
    return {"linked": False}


def _clear_comfyui_key(pinned: str, comfyui_url: str) -> None:
    """Best effort: blank the key in ComfyUI's settings (it is revoked here)."""
    try:
        _write_settings(pinned, {SETTING_TOKEN: "", SETTING_CA: ""})
    except requests.RequestException as exc:
        logger.warning(
            "Could not clear the PixlStash key from ComfyUI at %s (it is "
            "revoked here, so it no longer works): %s",
            comfyui_url,
            exc,
        )


def adopt_single_record(server) -> None:
    """Give every link record a connection, once at start-up (#2194).

    Builds before #2194 kept one record under :data:`LINK_CONFIG_KEY`. It moves
    onto the connection with its address, or onto one added for it, so a live
    key never loses its owner. Then any record whose connection is gone has its
    key revoked: nothing could ever reach it to revoke it otherwise.
    """
    try:
        _adopt_single_record(server)
    except Exception:
        # Start-up goes on; the records stay as they were and are tried again
        # at the next start.
        logger.exception(
            "Could not give every ComfyUI link record a connection; Settings may "
            "show a linked ComfyUI as unlinked until the next start."
        )


def _adopt_single_record(server) -> None:
    config = server._server_config
    single = config.get(LINK_CONFIG_KEY)
    records = dict(_records(server))
    if not single and not records:
        return
    if getattr(server, "hub_engine", None) is None:
        logger.warning("No hub is attached; ComfyUI link records are left as they are.")
        return
    owner = server.auth.get_user()
    if owner is None:
        logger.warning("No owner row; ComfyUI link records are left as they are.")
        return
    if single and single.get("token_public_id"):
        url = single.get("comfyui_url")
        if url:
            adopted = {}

            def adopt(user) -> bool:
                before = user.comfyui_connections
                adopted.update(comfyui_connections.add(user, None, url))
                return user.comfyui_connections != before

            comfyui_connections.save(server, owner.id, adopt)
            displaced = records.get(adopted["id"])
            if displaced and displaced.get("token_public_id"):
                _delete_key(server, displaced["token_public_id"])
            records[adopted["id"]] = single
            logger.info(
                "Moved the ComfyUI link record for %s (token %s) onto connection %s.",
                url,
                single["token_public_id"],
                adopted["id"],
            )
        else:
            logger.info(
                "The ComfyUI link record names no address; revoking its token %s.",
                single["token_public_id"],
            )
            _delete_key(server, single["token_public_id"])
    user = server.auth.get_user()
    if not comfyui_connections.is_readable(user):
        # read() falls back to the saved address alone, which would make every
        # other connection's live key look orphaned. Keep them all.
        logger.error(
            "The ComfyUI connection list cannot be read; no link key is revoked "
            "at this start. %d link record(s) are kept as they are.",
            len(records),
        )
        listed = set(records)
    else:
        listed = {e["id"] for e in comfyui_connections.read(user)}
    for connection_id in [cid for cid in records if cid not in listed]:
        public_id = records.pop(connection_id).get("token_public_id")
        logger.info(
            "ComfyUI connection %s is gone; revoking its link token %s.",
            connection_id,
            public_id,
        )
        if public_id:
            _delete_key(server, public_id)
    config[LINKS_CONFIG_KEY] = records
    config.pop(LINK_CONFIG_KEY, None)
    _persist(server)


def retire_other_computers(server) -> None:
    """:func:`_retire_other_computers`, logged when it fails; tried again at
    the next start, since the records it did not reach are kept."""
    try:
        _retire_other_computers(server)
    except Exception:
        logger.exception(
            "Could not revoke every link key of a ComfyUI on another computer; "
            "such a key may STILL WORK. Remove that connection in Settings › "
            "ComfyUI, or delete its key under Account > API Tokens."
        )


def _retire_other_computers(server) -> None:
    """Revoke the key of every link to a ComfyUI on another computer, once at
    start-up (#5396).

    Older builds linked a ComfyUI on the local network, whose settings hand its
    key to anyone who can reach it. Each such key is revoked and its record
    dropped, whatever the connection list says: the record names its own
    address. The connection stays listed, reads as no longer supported, and
    runs on it are refused. When runs went to it, they move to the first
    connection on this computer, if there is one. Nothing is removed from the
    other computer, and its copy of the key is not cleared: it no longer works.

    Fails closed: a key that could not be revoked keeps its record, so the
    next start tries again, and one failure does not stop the others.
    """
    for connection_id, record in list(_records(server).items()):
        # An older build's own word counts too, whatever the address reads as.
        if record.get("where") != "local_network" and not on_another_computer(
            record.get("comfyui_url")
        ):
            continue
        public_id = record.get("token_public_id")
        logger.warning(
            "ComfyUI connection %s is linked to a ComfyUI on another computer, "
            "which PixlStash no longer works with; revoking its link token %s.",
            connection_id,
            public_id,
        )
        try:
            if public_id and not _delete_key(server, public_id):
                continue
            _save_record(server, connection_id, None)
        except Exception:
            logger.exception(
                "Could not finish retiring ComfyUI connection %s (token %s); "
                "its record is kept and the revoke is tried again at the next "
                "start.",
                connection_id,
                public_id,
            )
    if getattr(server, "hub_engine", None) is None:
        return
    owner = server.auth.get_user()
    if owner is None or not comfyui_connections.is_readable(owner):
        return

    def move_off(user) -> bool:
        current = getattr(user, "comfyui_url", None)
        # No address is ComfyUI turned off, not one on another computer.
        if not current or not on_another_computer(current):
            return False
        here = next(
            (
                e["url"]
                for e in comfyui_connections.read(user)
                if not on_another_computer(e["url"])
                and not comfy_cloud.is_cloud(e["url"])
            ),
            None,
        )
        if here is None:
            return False
        logger.info(
            "Runs went to a ComfyUI on another computer; they go to one on "
            "this computer from now on."
        )
        comfyui_connections.set_url(user, here)
        return True

    comfyui_connections.save(server, owner.id, move_off)


def _delete_key(server, public_id: str) -> bool:
    """Revoke a link key with no request to revoke it through (start-up).

    By ``public_id``, never by row id: SQLite reuses row ids.

    Returns:
        Whether the key is gone: False when the revoke failed, logged.
    """

    def delete(session) -> bool:
        token = session.exec(
            select(UserToken).where(UserToken.public_id == public_id)
        ).first()
        if token is None:
            return False
        session.delete(token)
        session.commit()
        return True

    try:
        deleted = server.auth._db.run_task(delete, priority=DBPriority.IMMEDIATE)
    except Exception:
        logger.exception(
            "Could not revoke ComfyUI link token %s; it is STILL LIVE. Delete it "
            "under Account > API Tokens.",
            public_id,
        )
        return False
    server.auth.end_tokens((public_id,))
    if not deleted:
        logger.info("ComfyUI link token %s was already gone.", public_id)
    return True


def narrow_recorded_key(server) -> None:
    """Hold every recorded link's key to the ComfyUI scope (#1811).

    A link made before the scope has an ``ALL`` key. The hub narrows the ones
    bound to an address when it opens; this narrows the recorded ones whatever
    their binding, which is the only way to tell a key from before #1810 (no
    ``bound_address``) from the owner's own tokens. Run once at start-up.
    """
    for record in _records(server).values():
        if record.get("token_public_id"):
            _narrow(server, record["token_public_id"])


def _narrow(server, public_id: str) -> None:
    def narrow(session) -> bool:
        token = session.exec(
            select(UserToken).where(UserToken.public_id == public_id)
        ).first()
        if token is None or token.scope != "ALL":
            return False
        token.scope = COMFYUI_SCOPE
        session.add(token)
        session.commit()
        return True

    try:
        narrowed = server.auth._db.run_task(narrow, priority=DBPriority.IMMEDIATE)
    except Exception:
        # Start-up goes on, but the key in ComfyUI is still full access.
        logger.exception(
            "Could not narrow ComfyUI link token %s to the ComfyUI scope; it "
            "still has FULL ACCESS. Link ComfyUI again from Settings.",
            public_id,
        )
        return
    if narrowed:
        # What the full-access key opened (a session, a socket) had that reach.
        server.auth.end_tokens((public_id,))
        logger.info(
            "ComfyUI link token %s had full access; it now reaches only what "
            "the PixlStash nodes call.",
            public_id,
        )


def reannounce(server, quiet: bool = False) -> bool:
    """Tell every linked ComfyUI on this computer where PixlStash is, once a
    session.

    Written on the first contact whatever the record says: another PixlStash on
    this computer (a second install, a test run) linking or re-announcing to the
    same ComfyUI leaves it calling that one's port, which no record here can
    see. The token is unchanged, so only the URL and its certificate are
    written. A ComfyUI that cannot be reached is tried again
    (:func:`reannounce_until_told`).

    Returns:
        False while a ComfyUI that should be told has not been.
    """
    if not _is_desktop():
        return True
    told_all = True
    for connection_id, record in list(_records(server).items()):
        if record.get("where") != "this_computer":
            continue
        pinned = _pinned(record)
        if pinned is None:
            logger.warning(
                "The linked ComfyUI at %s is no longer on this computer; not "
                "telling it where PixlStash is.",
                record.get("comfyui_url"),
            )
            continue
        try:
            current, cert = link_target(server, "this_computer", pinned)
        except LinkRefused as refused:
            logger.warning(
                "Not telling the linked ComfyUI at %s where PixlStash is: %s",
                record.get("comfyui_url"),
                refused,
            )
            continue
        told = (connection_id, record.get("token_public_id"), current)
        if told in _told_this_session:
            continue
        try:
            _write_settings(
                pinned,
                {SETTING_URL: current, SETTING_SSL: True, SETTING_CA: cert or ""},
            )
        except requests.RequestException as exc:
            told_all = False
            (logger.debug if quiet else logger.info)(
                "Could not tell the linked ComfyUI at %s that PixlStash is at "
                "%s yet (%s); trying again until it answers.",
                record.get("comfyui_url"),
                current,
                exc,
            )
            continue
        _told_this_session.add(told)
        if record.get("pixlstash_url") != current:
            with _LINK_LOCK:
                # A link or unlink while ComfyUI was being told owns the record.
                fresh = _records(server).get(connection_id)
                if fresh and fresh["token_public_id"] == record["token_public_id"]:
                    _save_record(
                        server, connection_id, {**fresh, "pixlstash_url": current}
                    )
        logger.info(
            "Told the linked ComfyUI at %s that PixlStash is at %s.",
            record.get("comfyui_url"),
            current,
        )
    return told_all


def reannounce_until_told(server, interval: float = REANNOUNCE_RETRY_SECONDS) -> None:
    """:func:`reannounce`, again every *interval* seconds until every linked
    ComfyUI here has been told: ComfyUI is often started after PixlStash."""
    quiet = False
    traced = False
    while True:
        try:
            if reannounce(server, quiet=quiet):
                return
            traced = False
        except Exception as exc:
            # The session's only teller: if it ended, a linked ComfyUI would
            # call an old address until the next start. A run of failed passes
            # gives its traceback once, then a line per pass.
            logger.error(
                "Could not tell the linked ComfyUIs on this computer where "
                "PixlStash is; trying again in %s s: %s",
                interval,
                exc,
                exc_info=not traced,
            )
            traced = True
        quiet = True
        time.sleep(interval)
