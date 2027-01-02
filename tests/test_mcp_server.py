"""The MCP server: protocol shape, token scope through every tool, write gating.

The scope tests route the MCP tool layer through a TestClient against a real
Server, so what they prove is that the tools reach the library only through the
auth middleware and the authz gate. Every negative sits beside an in-scope
positive with the same token, and beside the same call made with an owner
token, so a refusal cannot pass because the credential was dead or the picture
missing.
"""

import http.server
import io
import json
from pathlib import Path
import datetime
import ipaddress
import re
import socket
import ssl
import tempfile
import threading
import urllib.error
import urllib.parse
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import select

from pixlstash import mcp_server
from pixlstash.db_models import Picture, Tag
from pixlstash.hub.workflow_group_writes import (
    create_manual_workflow,
    delete_manual_workflow,
)
from pixlstash.route_inventory import api_endpoint_set
from pixlstash.server import Server
from tests.utils import quiesce_background_work, upload_pictures_and_wait

API = "/api/v1"
PICTURE_TOOLS = ("get_picture", "view_picture", "get_recipe")


def _png(size: int, colour: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (size, size), color=colour).save(buf, format="PNG")
    return buf.getvalue()


def _fetch(client: TestClient, token: str) -> mcp_server.Fetch:
    def fetch(path, params, method="GET", body=None):
        r = client.request(
            method,
            f"{API}{path}",
            params=params,
            json=body,
            headers={"Authorization": f"Bearer {token}"},
        )
        return r.status_code, r.headers.get("content-type", ""), r.content

    return fetch


def _call(fetch, tool, allow_write=False, **arguments) -> dict:
    reply = mcp_server.handle_message(
        fetch,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        allow_write,
    )
    return reply["result"]


def _write(fetch, tool, **arguments) -> dict:
    return _call(fetch, tool, allow_write=True, **arguments)


def _picture_ids(result: dict) -> set[int]:
    assert result["isError"] is False, result
    return {row["id"] for row in json.loads(result["content"][0]["text"])}


@pytest.fixture(scope="module")
def env():
    with tempfile.TemporaryDirectory() as tmp:
        with Server(f"{tmp}/server-config.json") as server:
            client = TestClient(server.api, raise_server_exceptions=True)
            r = client.post(
                f"{API}/login",
                json={"username": "owner", "password": "example-owner-password"},
            )
            assert r.status_code == 200, r.text
            for name, size, colour in [
                ("a.png", 64, (200, 40, 40)),
                ("b.png", 48, (40, 40, 200)),
            ]:
                status = upload_pictures_and_wait(
                    client, [("file", (name, _png(size, colour), "image/png"))]
                )
                assert status["status"] == "completed", status
            ids = [p["id"] for p in client.get(f"{API}/pictures").json()]
            assert len(ids) == 2, ids
            # A sweep may rewrite the tags and the workflow a test gives a picture.
            quiesce_background_work(server)

            def mint(**body):
                r = client.post(
                    f"{API}/users/me/token", json={"description": "mcp", **body}
                )
                assert r.status_code == 200, r.text
                return r.json()["token"]

            # A client with no session cookie, so the token is the only credential.
            bare = TestClient(server.api, raise_server_exceptions=True)
            yield SimpleNamespace(
                server=server,
                api=server.api,
                pic_a=ids[0],
                pic_b=ids[1],
                scoped=_fetch(
                    bare,
                    # Scope is under test; a share link that removes generation
                    # data is refused the recipe (#3143).
                    mint(
                        scope="READ",
                        resource_type="picture",
                        resource_id=ids[0],
                        strip_metadata=False,
                    ),
                ),
                owner=_fetch(bare, mint(scope="ALL")),
                # What the read-only Connect dialog mints: unscoped READ.
                reader=_fetch(bare, mint(scope="READ")),
            )


def test_protocol_handshake_and_tool_list():
    stdin = io.StringIO(
        "\n".join(
            json.dumps(m)
            for m in [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05"},
                },
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
                {"jsonrpc": "2.0", "id": 4, "method": "initialize", "params": [1]},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": [1]},
                [{"jsonrpc": "2.0", "id": 6, "method": "ping"}],
                {"jsonrpc": "2.0", "id": 7, "result": {}},
                {"jsonrpc": "2.0", "id": 8, "method": "ping"},
            ]
        )
        + "\nnot json\n"
    )
    stdout = io.StringIO()
    mcp_server.serve(
        lambda path, params: pytest.fail("no tool was called"), stdin, stdout
    )
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]

    # Notifications and client responses are not answered; everything else
    # is, and a malformed message does not end the session.
    assert [r["id"] for r in replies] == [1, 2, 3, 4, 5, None, 7, 8, None]
    assert replies[0]["result"]["protocolVersion"] == "2024-11-05"
    assert replies[0]["result"]["capabilities"] == {"tools": {}}
    tools = replies[1]["result"]["tools"]
    assert {t["name"] for t in tools} == {
        "search_pictures",
        "list_pictures",
        "get_picture",
        "view_picture",
        "count_pictures",
        "list_tags",
        "list_sets",
        "list_characters",
        "list_projects",
        "list_picture_workflows",
        "get_recipe",
    }
    assert all(t["annotations"]["readOnlyHint"] is True for t in tools)
    # The handshake has to say what the server is for. Without `instructions`
    # a client sees six names and reaches for `ls` instead, which cannot see
    # tags, sets or recipes at all.
    instructions = replies[0]["result"]["instructions"]
    assert "PixlStash" in instructions
    for mentioned in ("list_sets", "search_pictures", "get_recipe"):
        assert mentioned in instructions
    # Naming the shortcut is the point. A general "prefer these tools" loses to
    # a sqlite3 call that looks authoritative, so the instructions have to say
    # which files not to open and give a reason that survives being argued with.
    assert "vault.db" in instructions and "sqlite3" in instructions
    assert "derived" in instructions
    assert replies[2]["error"]["code"] == -32601
    assert replies[3]["error"]["code"] == -32602
    assert replies[4]["error"]["code"] == -32602
    # A batch, and an id with no method, are both invalid requests.
    assert replies[5]["error"]["code"] == -32600
    assert replies[6]["error"]["code"] == -32600
    assert replies[7]["result"] == {}
    assert replies[8]["error"]["code"] == -32700


def test_an_unknown_protocol_version_gets_ours():
    reply = mcp_server.handle_message(
        None,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "1999-01-01"},
        },
    )
    assert reply["result"]["protocolVersion"] == mcp_server.PROTOCOL_VERSION


def test_https_is_taken_from_the_config_not_assumed(tmp_path, monkeypatch):
    """A TLS listener sent plain HTTP just hangs up, which reads as a crash.

    `require_ssl` decides the scheme. Getting it wrong is not a clean failure:
    the connection is accepted and closed with no reply, which surfaces as
    "Remote end closed connection without response".
    """
    config = tmp_path / "server-config.json"
    config.write_text(json.dumps({"port": 9537, "require_ssl": True}), encoding="utf-8")
    monkeypatch.setattr(mcp_server, "SERVER_CONFIG_PATH", str(config))
    monkeypatch.delenv("PIXLSTASH_URL", raising=False)

    assert mcp_server.configured_url() == "https://127.0.0.1:9537"
    # The positive control: the same file without the flag stays on http.
    config.write_text(json.dumps({"port": 9537}), encoding="utf-8")
    assert mcp_server.configured_url() == "http://127.0.0.1:9537"


def test_the_servers_own_certificate_is_trusted_and_still_verified(tmp_path):
    """PixlStash signs its own certificate, so the system store never has it.

    Pinning that one file keeps verification on, including the hostname check.
    Turning verification off instead would accept anything on the port.
    """
    assert mcp_server.ssl_context_for({}) is None
    assert mcp_server.ssl_context_for({"require_ssl": False}) is None

    missing = mcp_server.ssl_context_for(
        {"require_ssl": True, "ssl_certfile": str(tmp_path / "absent.pem")}
    )
    assert missing is not None and missing.verify_mode == ssl.CERT_REQUIRED

    # A real self-signed certificate, trusted by name rather than by giving up.
    certfile = tmp_path / "cert.pem"
    certfile.write_text(_self_signed_pem(), encoding="utf-8")
    context = mcp_server.ssl_context_for(
        {"require_ssl": True, "ssl_certfile": str(certfile)}
    )
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    # get_ca_certs() lists only CA-flagged certificates, and a self-signed
    # server certificate is not one; the store count is what says it loaded.
    assert context.cert_store_stats()["x509"] >= 1


def test_a_tls_listener_sent_plain_http_explains_itself():
    """The exact failure the desktop hit: https on the port, http in the client."""
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        def hang_up_on_plaintext():
            conn, _ = server.accept()
            # What a TLS listener does with a plaintext GET: no reply at all.
            conn.recv(1024)
            conn.close()

        thread = threading.Thread(target=hang_up_on_plaintext, daemon=True)
        thread.start()
        fetch = mcp_server.http_fetch(f"http://127.0.0.1:{port}", "example-token")
        result = _call(fetch, "list_tags")
        thread.join(timeout=5)

    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "closed it without answering" in text
    assert "https" in text and "--server-config" in text


def _self_signed_pem() -> str:
    """A throwaway self-signed certificate, shaped like PixlStash's own."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pixlstash-test")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.datetime(2020, 1, 1))
        .not_valid_after(datetime.datetime(2040, 1, 1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def test_the_default_url_is_the_configured_port_not_a_guess(tmp_path, monkeypatch):
    """The port the server is configured for, read from the file it reads.

    The desktop shell serves its window from an ephemeral loopback port that
    changes on every launch, so a URL taken from the browser is written into a
    client's config file and is dead by the next start-up. Only
    server-config.json is authoritative.
    """
    config = tmp_path / "server-config.json"
    config.write_text(json.dumps({"port": 12345}), encoding="utf-8")
    monkeypatch.setattr(mcp_server, "SERVER_CONFIG_PATH", str(config))
    monkeypatch.delenv("PIXLSTASH_URL", raising=False)

    assert mcp_server.configured_url() == "http://127.0.0.1:12345"

    # --url is resolved in main(), because it depends on --server-config, which
    # argparse has not read while the defaults are being built. Left unset it
    # is None and the config answers.
    assert mcp_server.build_parser().parse_args([]).url is None
    assert (
        mcp_server.build_parser().parse_args(["--url", "http://example.test"]).url
        == "http://example.test"
    )

    # And the config a caller names is the one read, which is the whole point:
    # the desktop app keeps its own, elsewhere.
    other = tmp_path / "desktop-server-config.json"
    other.write_text(json.dumps({"port": 9999, "require_ssl": True}), encoding="utf-8")
    assert (
        mcp_server.configured_url(mcp_server.read_server_config(str(other)))
        == "https://127.0.0.1:9999"
    )


@pytest.mark.parametrize(
    "contents", ["", "not json", json.dumps([]), json.dumps({"port": "nonsense"})]
)
def test_an_unreadable_config_falls_back_to_the_default_port(
    tmp_path, monkeypatch, contents
):
    """A broken or absent config must not stop the server starting."""
    config = tmp_path / "server-config.json"
    config.write_text(contents, encoding="utf-8")
    monkeypatch.setattr(mcp_server, "SERVER_CONFIG_PATH", str(config))

    assert mcp_server.configured_url() == f"http://127.0.0.1:{mcp_server.DEFAULT_PORT}"

    # And when the file is not there at all.
    monkeypatch.setattr(mcp_server, "SERVER_CONFIG_PATH", str(tmp_path / "absent.json"))
    assert mcp_server.configured_url() == f"http://127.0.0.1:{mcp_server.DEFAULT_PORT}"


def test_a_closed_port_says_why_rather_than_connection_refused():
    """ "Connection refused" alone sends the owner hunting for a crashed server.

    The message says what to do instead. It no longer sends the owner to turn
    on remote access, which opens the library to the network and is not needed
    now that the desktop app records its window address.
    """
    # Bind and drop a port, so nothing is listening on an address that exists.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]

    fetch = mcp_server.http_fetch(f"http://127.0.0.1:{dead_port}", "example-token")
    result = _call(fetch, "list_tags")
    text = result["content"][0]["text"]

    assert result["isError"] is True
    assert f"Nothing is listening on http://127.0.0.1:{dead_port}" in text
    assert "Start PixlStash, or the desktop app" in text
    assert "remote access" not in text
    assert "--url" in text
    # The probe reports the same thing, so start-up says it before any tool.
    assert mcp_server.warn_if_unreachable(fetch, "irrelevant") is False


def test_an_untrusted_certificate_says_so_and_names_the_config():
    """The TLS explanation has to live where the failure actually arrives.

    urllib wraps the handshake in URLError, so an `except ssl.SSLError` around
    the request never runs: reproduced against a local TLS listener, what comes
    out is a URLError carrying the SSLError. The message therefore belongs in
    `unreachable_message`, beside the refused-connection case.
    """
    message = mcp_server.unreachable_message(
        "https://127.0.0.1:9537",
        ssl.SSLCertVerificationError("certificate verify failed: self-signed"),
    )
    assert "secure connection" in message
    assert "--server-config" in message
    assert "self-signed" in message
    # Not mistaken for the port being closed.
    assert "Nothing is listening" not in message


def test_the_start_up_probe_sees_a_rejected_token(monkeypatch):
    """A 401 is an answer, and `fetch` returns it rather than raising.

    Probing through `fetch` therefore called a dead token healthy and left the
    owner to discover it at the first tool call. `_get` is what turns a
    non-200 into a ToolError.
    """
    calls = []

    def unauthorised(path, params):
        calls.append(path)
        return 401, "application/json", b'{"detail":"Invalid token"}'

    assert (
        mcp_server.warn_if_unreachable(unauthorised, "http://127.0.0.1:9537") is False
    )
    # And the cheap count route, not the tag GROUP BY, is what it asks for.
    assert calls == ["/pictures/count"]

    def healthy(path, params):
        return 200, "application/json", b'{"count": 3}'

    assert mcp_server.warn_if_unreachable(healthy, "http://127.0.0.1:9537") is True


def test_a_non_refusal_keeps_its_own_reason():
    """Only a refused connection gets the start-PixlStash explanation."""
    message = mcp_server.unreachable_message(
        "http://127.0.0.1:9537", OSError("name resolution went wrong")
    )
    assert "name resolution went wrong" in message
    assert "Start PixlStash" not in message


def _served_fetch(monkeypatch, argv):
    """Run main() up to serving, with nothing actually served.

    Returns the URLs handed to http_fetch so far and the fetch main() serves
    with.
    """
    used, served = [], []

    def http_fetch(url, *args):
        used.append(url)
        return lambda path, params, *a, **k: (200, "application/json", b"{}")

    monkeypatch.setenv("PIXLSTASH_TOKEN", "example-token")
    monkeypatch.setattr(mcp_server, "http_fetch", http_fetch)
    monkeypatch.setattr(mcp_server, "warn_if_unreachable", lambda fetch, url: False)
    monkeypatch.setattr(
        mcp_server, "serve", lambda fetch, allow_write=False: served.append(fetch)
    )
    monkeypatch.setattr(
        mcp_server.sys, "stdin", SimpleNamespace(reconfigure=lambda **k: None)
    )
    assert mcp_server.main(argv) == 0
    return used, served[0]


def _resolved_url(monkeypatch, argv):
    """The URL main()'s fetch first calls."""
    used, fetch = _served_fetch(monkeypatch, argv)
    fetch("/pictures/count", {})
    return used[-1]


def test_the_desktop_window_address_is_used_without_remote_access(
    tmp_path, monkeypatch
):
    """The desktop app serves its window on loopback whether or not remote
    access is on, and records that address beside its server-config.json.

    Without it, the shim reached for the configured port, which the desktop
    app binds only for remote access, and every tool answered "Nothing is
    listening".
    """
    monkeypatch.delenv("PIXLSTASH_URL", raising=False)
    config = tmp_path / "server-config.json"
    config.write_text(json.dumps({"port": 8000}), encoding="utf-8")
    argv = ["--server-config", str(config)]

    # The positive control: no recorded window, so the configured port.
    assert _resolved_url(monkeypatch, argv) == "http://127.0.0.1:8000"

    mcp_server.record_server_address(str(config), "http://127.0.0.1:62811")
    assert _resolved_url(monkeypatch, argv) == "http://127.0.0.1:62811"

    # An address the owner names still wins.
    monkeypatch.setenv("PIXLSTASH_URL", "http://example.test")
    assert _resolved_url(monkeypatch, argv) == "http://example.test"
    assert (
        _resolved_url(monkeypatch, [*argv, "--url", "http://other.test"])
        == "http://other.test"
    )


def test_the_desktop_window_is_followed_across_an_app_restart(tmp_path, monkeypatch):
    """An MCP client can keep this server running while the desktop app
    restarts, and the window port can change at that restart. Holding the
    first address sent every later call to a closed port."""
    monkeypatch.delenv("PIXLSTASH_URL", raising=False)
    config = tmp_path / "server-config.json"
    config.write_text(json.dumps({"port": 8000}), encoding="utf-8")
    argv = ["--server-config", str(config)]
    mcp_server.record_server_address(str(config), "http://127.0.0.1:62811")

    used, fetch = _served_fetch(monkeypatch, argv)
    fetch("/pictures/count", {})
    mcp_server.record_server_address(str(config), "http://127.0.0.1:62812")
    fetch("/pictures/count", {})
    fetch("/pictures/count", {})
    assert used == ["http://127.0.0.1:62811", "http://127.0.0.1:62812"]

    # An address the owner names is not swapped for the recorded one.
    monkeypatch.setenv("PIXLSTASH_URL", "http://example.test")
    used, fetch = _served_fetch(monkeypatch, argv)
    mcp_server.record_server_address(str(config), "http://127.0.0.1:62813")
    fetch("/pictures/count", {})
    assert used == ["http://example.test"]


@pytest.mark.parametrize("contents", ["", "not json", "[]", '{"url": 5}', "{}"])
def test_a_damaged_desktop_window_file_is_ignored_and_logged(
    tmp_path, monkeypatch, caplog, contents
):
    monkeypatch.delenv("PIXLSTASH_URL", raising=False)
    config = tmp_path / "server-config.json"
    config.write_text(json.dumps({"port": 8000}), encoding="utf-8")
    (tmp_path / mcp_server.SERVER_ADDRESS_FILE).write_text(contents, encoding="utf-8")

    with caplog.at_level("WARNING"):
        url = _resolved_url(monkeypatch, ["--server-config", str(config)])
    assert url == "http://127.0.0.1:8000"
    assert mcp_server.SERVER_ADDRESS_FILE in caplog.text


def test_membership_filters_reach_the_listing_as_query_params():
    seen = []

    def fetch(path, params):
        seen.append((path, dict(params)))
        return 200, "application/json", b"[]"

    _call(fetch, "list_pictures", set_id=7, character_id=3, project_id="UNASSIGNED")
    path, params = seen[0]
    assert path == "/pictures"
    assert params["set_id"] == "7"
    assert params["character_id"] == "3"
    assert params["project_id"] == "UNASSIGNED"

    # A filter that is not an id is refused rather than sent.
    assert _call(fetch, "list_pictures", set_id={"a": 1})["isError"] is True
    assert len(seen) == 1


WORKFLOW_ID = "auto:" + "a" * 64


def test_a_workflow_id_filters_the_listing_the_count_and_the_search():
    seen = []

    def fetch(path, params):
        seen.append((path, dict(params)))
        return 200, "application/json", b"[]"

    manual = "manual:" + "b" * 32
    _call(fetch, "list_pictures", workflow_id=WORKFLOW_ID)
    _call(fetch, "count_pictures", workflow_id=manual)
    _call(fetch, "search_pictures", query="cat", workflow_id=WORKFLOW_ID)
    assert [path for path, _ in seen] == [
        "/pictures",
        "/pictures/count",
        "/pictures/search",
    ]
    # `?workflow=` is the route's parameter (#1623); the card key is gone.
    assert [params.get("workflow") for _, params in seen] == [
        WORKFLOW_ID,
        manual,
        WORKFLOW_ID,
    ]
    assert not any("workflow_key" in params for _, params in seen)

    # A bare 32-hex id was a hand-made group's, gone since data step 6.
    for bad in (7, "k" * 64, "auto:xyz", "auto:" + "a" * 64 + "/x", "b" * 32):
        assert _call(fetch, "list_pictures", workflow_id=bad)["isError"] is True
    assert len(seen) == 3


def test_a_search_in_a_workflow_finds_only_its_pictures(env, monkeypatch):
    """Both pictures match the query and one is the workflow's, so a filter
    the tool drops or the route ignores finds one picture too many."""
    # No query embeddings: the tags alone decide what answers.
    vault, hub = env.server.vault, env.server.hub
    monkeypatch.setattr(vault, "generate_text_embedding", lambda query: None)
    monkeypatch.setattr(vault, "generate_clip_text_embedding", lambda query: None)

    def search(**filters):
        return _picture_ids(
            _call(env.owner, "search_pictures", query="lighthouse", **filters)
        )

    def prepare(session):
        for pid in (env.pic_a, env.pic_b):
            session.add(Tag(picture_id=pid, tag="lighthouse"))
        session.get(Picture, env.pic_a).run_workflow_id = workflow_id
        session.commit()

    def undo(session):
        for tag in session.exec(select(Tag).where(Tag.tag == "lighthouse")):
            session.delete(tag)
        session.get(Picture, env.pic_a).run_workflow_id = None
        session.commit()

    workflow_id = create_manual_workflow(hub, "Mine", {}, "import")
    try:
        vault.db.run_task(prepare)
        assert search() == {env.pic_a, env.pic_b}
        assert search(workflow_id=workflow_id) == {env.pic_a}
        # A workflow no picture has: nothing, not everything.
        assert search(workflow_id=WORKFLOW_ID) == set()
    finally:
        vault.db.run_task(undo)
        delete_manual_workflow(hub, workflow_id)


def test_a_rejected_token_says_to_reconnect():
    def fetch(path, params):
        return 401, "application/json", b'{"detail":"Not authenticated"}'

    result = _call(fetch, "list_tags")
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "rejected the API token" in text
    assert "PIXLSTASH_TOKEN" in text
    # Any other refusal keeps the plain form the owner probe reads.
    with pytest.raises(mcp_server.ToolError, match=r"^PixlStash answered 403: no$"):
        mcp_server._checked(403, "", b'{"detail":"no"}')


def test_a_recipe_links_to_its_workflow():
    def recipe(body):
        def fetch(path, params):
            return 200, "application/json", json.dumps(body).encode()

        result = _call(fetch, "get_recipe", picture_id=1)
        assert result["isError"] is False, result
        return json.loads(result["content"][0]["text"])

    workflow_id = "ab/c?d"
    answer = recipe({"workflow_id": workflow_id, "lora_slots": [{"node_id": "10"}]})
    assert answer["workflow_link"] == "/workflows?workflow=ab%2Fc%3Fd"
    assert answer["edit_loras_link"] == "/workflows?workflow=ab%2Fc%3Fd&edit=loras"

    # No LoRA to edit, no Edit LoRAs link; no workflow, no link at all.
    answer = recipe({"workflow_id": workflow_id, "lora_slots": []})
    assert "edit_loras_link" not in answer
    answer = recipe({"available": False, "workflow_id": None})
    assert "workflow_link" not in answer
    # A card key is not a workflow (#1623): it links to nothing.
    answer = recipe({"workflow_key": "k" * 64, "lora_slots": []})
    assert "workflow_link" not in answer


def test_no_tool_or_instruction_speaks_of_cards():
    """The owner sees workflows (#1623); a card is internal storage."""
    texts = [mcp_server.INSTRUCTIONS, mcp_server.WRITE_INSTRUCTIONS]
    for tool in mcp_server.tools_for(allow_write=True):
        texts.append(tool["description"])
        texts.append(json.dumps(tool["inputSchema"]))
    for text in texts:
        assert "card" not in text.lower(), text
        assert "workflow_key" not in text, text


@contextmanager
def _recording_server(status: int = 200, body: bytes = b"[]"):
    """A loopback HTTP server that records what actually reached it."""
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.path, self.headers.get("Authorization")))
            self.send_response(status)
            if status >= 300:
                self.send_header("Location", "/elsewhere")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return None

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1], hits
    finally:
        httpd.shutdown()
        thread.join(timeout=5)


def test_a_redirect_is_refused_rather_than_followed():
    with _recording_server(status=302) as (port, hits):
        fetch = mcp_server.http_fetch(f"http://127.0.0.1:{port}", "example-token")
        result = _call(fetch, "list_tags")
    assert result["isError"] is True
    assert "answered 302" in result["content"][0]["text"]
    # Positive control that the server was reached, and only once.
    assert hits == [("/api/v1/tags", "Bearer example-token")]


def test_a_proxy_in_the_environment_never_sees_the_token(monkeypatch):
    """The token goes to the named URL, whatever the shell's proxy vars say.

    urllib's default ProxyHandler reads these and does not bypass loopback, so
    without the empty ProxyHandler this request would carry the Authorization
    header to proxy.example.test instead.
    """
    for var in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(var, "http://proxy.example.test:3128")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    with _recording_server() as (port, hits):
        fetch = mcp_server.http_fetch(f"http://127.0.0.1:{port}", "example-token")
        result = _call(fetch, "list_tags")
    assert result["isError"] is False, result
    assert hits == [("/api/v1/tags", "Bearer example-token")]


def test_a_picture_id_cannot_reshape_the_request_path():
    requested = []

    def fetch(path, params):
        requested.append(path)
        return 200, "application/json", b"{}"

    for name in PICTURE_TOOLS:
        result = _call(fetch, name, picture_id="1/../../users/me/tokens")
        assert result["isError"] is True
    assert requested == []
    # Positive control: a well-formed id does reach the transport.
    assert _call(fetch, "get_picture", picture_id="7")["isError"] is False
    assert requested == ["/pictures/7/metadata"]


def test_a_broken_answer_is_a_tool_error_not_a_crash():
    def fetch(path, params):
        return 200, "text/html", b"<html>proxy login</html>"

    result = _call(fetch, "list_tags")
    assert result["isError"] is True


class _Response:
    status = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self, body: bytes = b"[]"):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


class _StalledBody(io.BytesIO):
    """An error answer's body that never comes: reading it times out."""

    def read(self, *args):
        raise TimeoutError("timed out")


def test_every_read_tool_request_is_a_get_through_http_fetch(monkeypatch):
    seen = []

    def urlopen(request, timeout):
        seen.append((request.get_method(), request.full_url, request.headers))
        return _Response()

    monkeypatch.setattr(
        mcp_server, "_build_opener", lambda context=None: SimpleNamespace(open=urlopen)
    )
    fetch = mcp_server.http_fetch("http://127.0.0.1:9537/", "example-token")
    _call(fetch, "list_pictures", tags=["cat", "dog"], limit=5000)
    method, url, headers = seen[0]
    assert method == "GET"
    assert url.startswith("http://127.0.0.1:9537/api/v1/pictures?")
    assert "tag=cat&tag=dog" in url and "limit=200" in url
    assert headers["Authorization"] == "Bearer example-token"

    # Search is checked here rather than against a live server: the first
    # search loads the text encoder, and doing that while the planner imports
    # the same libraries is a race of its own in a freshly booted test server.
    _call(fetch, "search_pictures", query="red square", tags=["cat"])
    method, url, _headers = seen[1]
    assert method == "GET"
    assert url.startswith("http://127.0.0.1:9537/api/v1/pictures/search?")
    assert "query=red+square" in url and "tag=cat" in url


def test_every_tool_path_resolves_to_a_mounted_route(env, tmp_path):
    """A renamed route must break the tool, not pass a string comparison.

    The READ-token middleware answers a nonexistent path with the same 403 a
    real refusal gets, so the scope tests below cannot tell a dead path from an
    enforced one. The (method, path) pairs here are the ones the tool code
    builds, for the write tools as well as the read ones.
    """
    requests = []

    def fetch(path, params, method="GET", body=None):
        requests.append((method, path))
        answer = {"workflow": {}} if path.endswith("/graph") else {}
        return 200, "application/json", json.dumps(answer).encode()

    _call(fetch, "search_pictures", query="anything")
    _call(fetch, "list_pictures")
    for tool in PICTURE_TOOLS:
        _call(fetch, tool, picture_id=env.pic_a)
    _call(fetch, "count_pictures")
    for tool in (
        "list_tags",
        "list_sets",
        "list_characters",
        "list_projects",
        "list_picture_workflows",
    ):
        _call(fetch, tool)
    _write(fetch, "list_workflows")
    _write(fetch, "get_workflow", workflow_id=WORKFLOW_ID)
    _write(
        fetch,
        "export_workflow_graph",
        workflow_id=WORKFLOW_ID,
        out_path=str(tmp_path / "g.json"),
    )
    _write(fetch, "import_workflow_graph", name="x.json", workflow={})
    _write(fetch, "preflight_workflow", workflow_id=WORKFLOW_ID)
    _write(fetch, "run_workflow", workflow_id=WORKFLOW_ID)
    _write(fetch, "get_workflow_run", prompt_id="prompt-1")
    # Every tool is exercised, so a new one cannot skip this check by
    # forgetting to be listed here.
    assert len(requests) == len(mcp_server.tools_for(allow_write=True))

    # Every route the server mounts, via the same inventory the authz
    # guardrails use (FastAPI's lazy routers hide them from app.routes). It
    # reflects over mounted routes, so the import route, which is left out of
    # the OpenAPI document, is still in it.
    mounted = api_endpoint_set(env.api)
    assert ("POST", f"{API}/comfyui/workflows/import") in mounted
    # The SPA catch-all matches every string, so it is excluded or this
    # assertion would pass on any typo.
    patterns = [
        (
            method,
            # Literal parts escaped, or the `.` in `/pictures/{id}.{ext}` would
            # make that template match almost any single-segment path.
            re.compile(
                "^"
                + "[^/]+".join(
                    re.escape(part) for part in re.split(r"\{[^}]+\}", template)
                )
                + "$"
            ),
        )
        for method, template in mounted
        if ":path" not in template
    ]
    assert patterns, "no routes found to match against"
    for method, path in requests:
        assert any(
            method == route_method and pattern.match(f"{API}{path}")
            for route_method, pattern in patterns
        ), f"no mounted route matches {method} {path}"


def test_listing_sees_only_what_the_token_reaches(env):
    assert _picture_ids(_call(env.owner, "list_pictures")) == {env.pic_a, env.pic_b}
    assert _picture_ids(_call(env.scoped, "list_pictures")) == {env.pic_a}


@pytest.mark.parametrize("tool", PICTURE_TOOLS)
def test_picture_tools_refuse_a_picture_outside_the_token(env, tool):
    # In scope, the same token reads.
    assert _call(env.scoped, tool, picture_id=env.pic_a)["isError"] is False
    # The picture exists and is readable with an owner token.
    assert _call(env.owner, tool, picture_id=env.pic_b)["isError"] is False

    refused = _call(env.scoped, tool, picture_id=env.pic_b)
    assert refused["isError"] is True
    assert "answered 403" in refused["content"][0]["text"]


def test_view_picture_returns_an_image(env):
    content = _call(env.scoped, "view_picture", picture_id=env.pic_a)["content"]
    assert content[0]["type"] == "image"
    assert content[0]["mimeType"] == "image/webp"
    assert content[0]["data"]


@pytest.mark.parametrize("tool", ["list_sets", "list_characters", "list_projects"])
def test_the_collection_tools_answer_the_owner_with_a_list(env, tool):
    """Each is wired to a route that exists and answers.

    The READ middleware refuses a path that does not exist with the same 403 a
    real refusal gets, so an owner token answering with a list is what tells a
    working tool from a typo.
    """
    result = _call(env.owner, tool)
    assert result["isError"] is False, result
    assert isinstance(json.loads(result["content"][0]["text"]), list)


def test_a_picture_scoped_token_sees_collections_only_where_its_scope_allows(env):
    """Scope is the route's, not the client's, and it is not uniform.

    A picture-scoped token still gets the set and character listings (narrowed
    by `SCOPED_LIST`), but `/projects` refuses a picture-scoped token outright
    by resource type. Pinned because the difference is the routes' decision and
    the tools must pass it through rather than paper over it.
    """
    for tool in ("list_sets", "list_characters"):
        result = _call(env.scoped, tool)
        assert result["isError"] is False, result
        assert isinstance(json.loads(result["content"][0]["text"]), list)

    refused = _call(env.scoped, "list_projects")
    assert refused["isError"] is True
    assert "answered 403" in refused["content"][0]["text"]


@pytest.mark.parametrize("token", ["owner", "reader", "scoped"])
def test_list_picture_workflows_answers_every_read_token(env, token):
    """The read-only token's workflow listing (#1616) is open to it.

    These pictures carry no workflow, so the list is empty; that the route
    filters by scope is asserted on real recipes in
    `tests/test_comfyui_recipe_route.py`. Here the point is the gate: the
    owner-only `/workflows` sibling refuses the same tokens.
    """
    result = _call(getattr(env, token), "list_picture_workflows")
    assert result["isError"] is False, result
    assert json.loads(result["content"][0]["text"]) == []
    if token != "owner":
        status, _type, _body = getattr(env, token)("/workflows", {})
        assert status == 403


def test_list_tags_answers_a_scoped_token(env):
    result = _call(env.scoped, "list_tags")
    assert result["isError"] is False, result
    assert isinstance(json.loads(result["content"][0]["text"]), list)


# --- --allow-write --------------------------------------------------------

WRITE_TOOL_NAMES = {
    "list_workflows",
    "get_workflow",
    "export_workflow_graph",
    "import_workflow_graph",
    "preflight_workflow",
    "run_workflow",
    "get_workflow_run",
}


def _list(allow_write):
    reply = mcp_server.handle_message(
        None, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, allow_write
    )
    return {t["name"]: t for t in reply["result"]["tools"]}


def _instructions(allow_write):
    reply = mcp_server.handle_message(
        None,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        allow_write,
    )
    return reply["result"]["instructions"]


def test_the_workflow_tools_exist_only_with_allow_write():
    read_only = _list(False)
    assert len(read_only) == 11
    assert not WRITE_TOOL_NAMES & set(read_only)

    full = _list(True)
    assert set(full) == set(read_only) | WRITE_TOOL_NAMES
    # A client auto-approves a read-only tool, so each hint is pinned: the
    # file writer and the workflow importer are not reads.
    hints = {
        name: (
            tool["annotations"]["readOnlyHint"],
            tool["annotations"].get("destructiveHint"),
        )
        for name, tool in full.items()
        if name in WRITE_TOOL_NAMES
    }
    assert hints == {
        "list_workflows": (True, None),
        "get_workflow": (True, None),
        "export_workflow_graph": (False, True),
        # Adds a workflow, or a version over one: a client should ask.
        "import_workflow_graph": (False, True),
        "preflight_workflow": (True, None),
        "run_workflow": (False, True),
        "get_workflow_run": (True, None),
    }

    # Not offered, and not callable either: it never reaches the transport.
    result = _call(
        lambda *a, **k: pytest.fail("reached the transport"),
        "import_workflow_graph",
        name="x.json",
        workflow={"1": {}},
    )
    assert result["isError"] is True
    assert "Unknown tool" in result["content"][0]["text"]

    # The read-only promise is made only by the read-only server.
    assert "Everything is read-only" in _instructions(False)
    write = _instructions(True)
    assert "Everything is read-only" not in write
    assert "validate" in write.lower() and "run_workflow" in write


def _run_fetch(endings: dict[str, list[dict]], prompts=None):
    """A PixlStash that queues *prompts* and answers each one's ending from
    *endings*, one answer per read and the last one from then on."""
    seen = []

    def fetch(path, params, method="GET", body=None, *, deadline=None):
        seen.append((method, path, body))
        if path == "/workflows/run":
            answer = {
                "status": "success",
                "prompts": prompts
                or [{"workflow_id": WORKFLOW_ID, "prompt_id": key} for key in endings],
            }
            return 200, "application/json", json.dumps(answer).encode()
        prompt_id = path.removeprefix("/workflows/runs/")
        if prompt_id not in endings:
            return 404, "application/json", b'{"detail": "not followed"}'
        answers = endings[prompt_id]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        return 200, "application/json", json.dumps(answer).encode()

    return fetch, seen


FAILED = {
    "status": "failed",
    "message": "Load Diffusion Model (UNETLoader) failed: KeyError 'asym_w4a8_int8'",
    "stopped": False,
    "picture_ids": [],
}
RUNNING = {"status": "running", "message": None, "stopped": False, "picture_ids": []}


def test_a_failed_run_answers_with_the_node_that_failed(monkeypatch):
    """The message the app shows is the tool's answer, as an error (#1839).

    It was "queued": the run route answers once ComfyUI has the prompt, and a
    node that raises two seconds later was never heard of.
    """
    monkeypatch.setattr(mcp_server, "RUN_POLL_SECONDS", 0)
    fetch, seen = _run_fetch({"p1": [dict(RUNNING), dict(FAILED)]})
    result = _write(fetch, "run_workflow", workflow_id=WORKFLOW_ID, wait_seconds=5)
    assert result["isError"] is True
    assert result["content"][0]["text"] == (
        "The run failed: Load Diffusion Model (UNETLoader) failed: "
        "KeyError 'asym_w4a8_int8'"
    )
    # `wait_seconds` is this tool's, not the route's.
    assert seen[0] == ("POST", "/workflows/run", {"workflow_id": WORKFLOW_ID})
    assert [path for _m, path, _b in seen[1:]] == ["/workflows/runs/p1"] * 2


def test_a_run_can_go_without_the_blank_picture(monkeypatch):
    """`blank_picture` is in the tool's schema as a boolean and reaches the run
    route as the caller set it: false takes the blank picture off, and left out,
    the route sees no field and runs the workflow as it is."""
    monkeypatch.setattr(mcp_server, "RUN_POLL_SECONDS", 0)
    tool = next(
        t for t in mcp_server.tools_for(allow_write=True) if t["name"] == "run_workflow"
    )
    assert tool["inputSchema"]["properties"]["blank_picture"]["type"] == "boolean"
    done = {"status": "completed", "message": None, "stopped": False, "picture_ids": []}
    fetch, seen = _run_fetch({"p1": [done]})
    _write(
        fetch,
        "run_workflow",
        workflow_id=WORKFLOW_ID,
        blank_picture=False,
        wait_seconds=5,
    )
    assert seen[0] == (
        "POST",
        "/workflows/run",
        {"workflow_id": WORKFLOW_ID, "blank_picture": False},
    )
    fetch, seen = _run_fetch({"p1": [done]})
    _write(fetch, "run_workflow", workflow_id=WORKFLOW_ID, wait_seconds=5)
    assert seen[0] == ("POST", "/workflows/run", {"workflow_id": WORKFLOW_ID})


def test_a_run_can_sample_with_euler(monkeypatch):
    """`sampler` is in the tool's schema as lcm or euler and reaches the run
    route as the caller set it; left out, the route sees no field."""
    monkeypatch.setattr(mcp_server, "RUN_POLL_SECONDS", 0)
    tool = next(
        t for t in mcp_server.tools_for(allow_write=True) if t["name"] == "run_workflow"
    )
    assert tool["inputSchema"]["properties"]["sampler"]["enum"] == ["lcm", "euler"]
    done = {"status": "completed", "message": None, "stopped": False, "picture_ids": []}
    fetch, seen = _run_fetch({"p1": [done]})
    _write(
        fetch,
        "run_workflow",
        workflow_id=WORKFLOW_ID,
        sampler="euler",
        wait_seconds=5,
    )
    assert seen[0] == (
        "POST",
        "/workflows/run",
        {"workflow_id": WORKFLOW_ID, "sampler": "euler"},
    )


def test_a_run_reports_each_prompts_ending(monkeypatch):
    monkeypatch.setattr(mcp_server, "RUN_POLL_SECONDS", 0)
    done = {"status": "completed", "message": None, "stopped": False}
    fetch, _seen = _run_fetch(
        {"p1": [{**done, "picture_ids": [41]}], "p2": [dict(FAILED)]}
    )
    result = _write(fetch, "run_workflow", workflow_id=WORKFLOW_ID)
    # One of two made its picture, so this is an answer, not an error.
    assert result["isError"] is False, result
    first, second = json.loads(result["content"][0]["text"])["prompts"]
    assert (first["status"], first["picture_ids"]) == ("completed", [41])
    assert (second["status"], second["message"]) == ("failed", FAILED["message"])


def test_a_run_still_going_when_the_wait_is_over_answers_running():
    fetch, seen = _run_fetch({"p1": [dict(RUNNING)]})
    result = _write(fetch, "run_workflow", workflow_id=WORKFLOW_ID, wait_seconds=0)
    assert result["isError"] is False, result
    (prompt,) = json.loads(result["content"][0]["text"])["prompts"]
    assert prompt["status"] == "running"
    # No wait is still one read: the run, then how it stands.
    assert len(seen) == 2, seen
    # And the ending is read later with the id the answer carries.
    fetch, _seen = _run_fetch({"p1": [dict(FAILED)]})
    result = _write(fetch, "get_workflow_run", prompt_id=prompt["prompt_id"])
    assert json.loads(result["content"][0]["text"])["message"] == FAILED["message"]


def test_a_wait_is_held_to_the_most_the_server_allows(monkeypatch):
    """The server answers one message at a time, so a wait holds every other
    call behind it: whatever is asked for, no longer than the cap."""
    monkeypatch.setattr(mcp_server, "RUN_POLL_SECONDS", 0)
    monkeypatch.setattr(mcp_server, "MAX_RUN_WAIT_SECONDS", 0)
    fetch, seen = _run_fetch({"p1": [dict(RUNNING)]})

    def counted(path, params, method="GET", body=None, *, deadline=None):
        # An uncapped hour of zero-length polls would never come back.
        assert len(seen) < 5, "waited past the cap"
        return fetch(path, params, method, body)

    result = _write(counted, "run_workflow", workflow_id=WORKFLOW_ID, wait_seconds=3600)
    assert result["isError"] is False, result
    (prompt,) = json.loads(result["content"][0]["text"])["prompts"]
    assert prompt["status"] == "running"
    assert len(seen) == 2, seen


def test_a_run_waiting_for_the_gpu_is_followed_by_its_run_id(monkeypatch):
    """A held run has no prompt id yet; "waiting" is not an ending."""
    monkeypatch.setattr(mcp_server, "RUN_POLL_SECONDS", 0)
    waiting = {
        "status": "waiting",
        "message": None,
        "stopped": False,
        "picture_ids": [],
    }
    done = {
        "status": "completed",
        "prompt_id": "p7",
        "message": None,
        "stopped": False,
        "picture_ids": [12],
    }
    fetch, seen = _run_fetch(
        {"run-1": [waiting, waiting, done]},
        prompts=[{"workflow_id": WORKFLOW_ID, "run_id": "run-1", "prompt_id": None}],
    )
    result = _write(fetch, "run_workflow", workflow_id=WORKFLOW_ID, wait_seconds=5)
    assert result["isError"] is False, result
    (prompt,) = json.loads(result["content"][0]["text"])["prompts"]
    assert (prompt["status"], prompt["prompt_id"]) == ("completed", "p7")
    assert prompt["picture_ids"] == [12]
    assert [path for _m, path, _b in seen[1:]] == ["/workflows/runs/run-1"] * 3


def test_one_bad_answer_does_not_stop_a_run_being_followed(monkeypatch):
    """A 500 while polling is a blip, not the run's ending: the run is asked
    about again, and its real ending is what the tool answers with."""
    monkeypatch.setattr(mcp_server, "RUN_POLL_SECONDS", 0)
    fetch, seen = _run_fetch({"p1": [dict(FAILED)]})
    blips = [(500, "application/json", b'{"detail": "busy"}')]

    def flaky(path, params, method="GET", body=None, *, deadline=None):
        if path.startswith("/workflows/runs/") and blips:
            seen.append((method, path, body))
            return blips.pop()
        return fetch(path, params, method, body)

    result = _write(flaky, "run_workflow", workflow_id=WORKFLOW_ID, wait_seconds=5)
    assert result["isError"] is True
    assert "UNETLoader" in result["content"][0]["text"]
    assert [path for _m, path, _b in seen[1:]] == ["/workflows/runs/p1"] * 2


def test_a_bad_answer_that_lasts_the_whole_wait_is_reported_unknown(monkeypatch):
    monkeypatch.setattr(mcp_server, "RUN_POLL_SECONDS", 0)
    seen = []

    def broken(path, params, method="GET", body=None, *, deadline=None):
        seen.append(path)
        if path == "/workflows/run":
            answer = {"status": "success", "prompts": [{"prompt_id": "p1"}]}
            return 200, "application/json", json.dumps(answer).encode()
        return 500, "application/json", b'{"detail": "busy"}'

    result = _write(broken, "run_workflow", workflow_id=WORKFLOW_ID, wait_seconds=0)
    assert result["isError"] is False, result
    (prompt,) = json.loads(result["content"][0]["text"])["prompts"]
    assert prompt["status"] == "unknown" and "500" in prompt["message"]
    assert seen == ["/workflows/run", "/workflows/runs/p1"]


def test_a_run_whose_ending_cannot_be_read_is_still_reported_queued(monkeypatch):
    """An older PixlStash without the route: the run is queued all the same."""
    monkeypatch.setattr(mcp_server, "RUN_POLL_SECONDS", 0)
    fetch, seen = _run_fetch({}, prompts=[{"prompt_id": "p9"}])
    result = _write(fetch, "run_workflow", workflow_id=WORKFLOW_ID, wait_seconds=1)
    assert result["isError"] is False, result
    (prompt,) = json.loads(result["content"][0]["text"])["prompts"]
    assert prompt["status"] == "unknown" and "404" in prompt["message"]
    # A 404 is an answer: the run is not asked about a second time.
    assert [path for _m, path, _b in seen[1:]] == ["/workflows/runs/p9"]


@pytest.mark.parametrize("wait", [-1, "soon", True, float("nan")])
def test_a_wait_that_is_not_a_time_is_refused_before_anything_runs(wait):
    result = _write(
        lambda *a, **k: pytest.fail("reached the transport"),
        "run_workflow",
        workflow_id=WORKFLOW_ID,
        wait_seconds=wait,
    )
    assert result["isError"] is True
    assert "wait_seconds" in result["content"][0]["text"]


@pytest.mark.parametrize(
    "wait, delays, statuses, cut",
    [
        # PixlStash does not answer at all: the read is cut when the wait is up.
        (10, [None], ["queued", "queued"], "read"),
        # The same, cut while connecting: urllib wraps that timeout in URLError.
        (10, [None], ["queued", "queued"], "connect"),
        # An error's headers come at once and its body never does.
        (10, [None], ["queued", "queued"], "error body"),
        # No wait is still one look at each run, held to the first look.
        (0, [None], ["queued", "queued"], "read"),
        # An answer that uses up the wait: the next run is not asked about.
        (10, [10], ["running", "queued"], "read"),
        # Only the first look outlasts a short wait; later reads end with it.
        (3, [0.25, 0.25, None], ["running", "running"], "read"),
    ],
)
def test_a_slow_pixlstash_does_not_hold_the_answer_past_the_wait(
    monkeypatch, wait, delays, statuses, cut
):
    """Each status read is given what is left of wait_seconds, not a full
    timeout per run, and a run not heard from keeps what it last showed."""
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(
        mcp_server,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock.now,
            sleep=lambda seconds: setattr(clock, "now", clock.now + seconds),
        ),
    )
    queued = [
        {"workflow_id": WORKFLOW_ID, "prompt_id": key, "status": "queued"}
        for key in ("p1", "p2")
    ]

    def open_(request, timeout):
        # A socket timeout of 0 or less is not a wait: a real socket would
        # not block, or would refuse it.
        assert timeout > 0, timeout
        if request.get_method() == "POST":
            answer = {"status": "success", "prompts": queued}
            return _Response(json.dumps(answer).encode())
        delay = delays.pop(0) if len(delays) > 1 else delays[0]
        if delay is None or delay > timeout:
            clock.now += timeout
            if cut == "connect":
                raise urllib.error.URLError(TimeoutError("timed out"))
            if cut == "error body":
                raise urllib.error.HTTPError(
                    request.full_url, 500, "busy", {}, _StalledBody()
                )
            raise TimeoutError("timed out")
        clock.now += delay
        return _Response(json.dumps(RUNNING).encode())

    monkeypatch.setattr(
        mcp_server, "_build_opener", lambda context=None: SimpleNamespace(open=open_)
    )
    fetch = mcp_server.http_fetch("http://127.0.0.1:9537", "example-token")
    start = clock.now
    result = _write(fetch, "run_workflow", workflow_id=WORKFLOW_ID, wait_seconds=wait)
    assert clock.now - start == (wait or mcp_server.RUN_FIRST_LOOK_SECONDS)
    assert result["isError"] is False, result
    prompts = json.loads(result["content"][0]["text"])["prompts"]
    assert [prompt["status"] for prompt in prompts] == statuses


@pytest.mark.parametrize(
    "wait, reason, kind, said",
    [
        # The wait set the timeout that ended the connect: the wait is over.
        (5, TimeoutError("timed out"), mcp_server.WaitOver, "The wait was over"),
        # The full timeout ended it: PixlStash did not answer.
        (None, TimeoutError("timed out"), mcp_server.ToolError, "Could not reach"),
        # Refused within the wait: an answer, not the wait running out.
        (5, ConnectionRefusedError(), mcp_server.ToolError, "Nothing is listening"),
    ],
)
def test_a_connect_ends_with_the_wait_only_when_the_wait_cut_it(
    monkeypatch, wait, reason, kind, said
):
    monkeypatch.setattr(mcp_server, "time", SimpleNamespace(monotonic=lambda: 1000.0))

    def open_(request, timeout):
        raise urllib.error.URLError(reason)

    monkeypatch.setattr(
        mcp_server, "_build_opener", lambda context=None: SimpleNamespace(open=open_)
    )
    fetch = mcp_server.http_fetch("http://127.0.0.1:9537", "example-token")
    deadline = None if wait is None else 1000.0 + wait
    with pytest.raises(mcp_server.ToolError) as caught:
        fetch("/workflows/runs/p1", {}, deadline=deadline)
    assert type(caught.value) is kind
    assert said in str(caught.value)


@pytest.mark.parametrize(
    "tool, arguments, warned",
    [
        ("run_workflow", {"workflow_id": WORKFLOW_ID}, True),
        # Changes nothing, so it is safe to send again.
        ("preflight_workflow", {"workflow_id": WORKFLOW_ID}, False),
        ("get_workflow_run", {"prompt_id": "p1"}, False),
    ],
)
def test_an_unanswered_write_says_it_may_have_gone_through(
    monkeypatch, tool, arguments, warned
):
    """A run whose answer is late may be queued: a blind retry runs it twice."""

    def open_(request, timeout):
        raise TimeoutError("timed out")

    monkeypatch.setattr(
        mcp_server, "_build_opener", lambda context=None: SimpleNamespace(open=open_)
    )
    fetch = mcp_server.http_fetch("http://127.0.0.1:9537", "example-token")
    result = _write(fetch, tool, **arguments)
    assert result["isError"] is True, result
    said = result["content"][0]["text"]
    assert "did not answer /workflows/run" in said
    assert ("may still have carried" in said) is warned


def test_import_posts_json_through_http_fetch(monkeypatch):
    seen = []

    def urlopen(request, timeout):
        seen.append(request)
        return _Response()

    monkeypatch.setattr(
        mcp_server, "_build_opener", lambda context=None: SimpleNamespace(open=urlopen)
    )
    fetch = mcp_server.http_fetch("http://127.0.0.1:9537/", "example-token")
    graph = {"1": {"class_type": "KSampler", "inputs": {}}}
    assert (
        _write(fetch, "import_workflow_graph", name="x.json", workflow=graph)["isError"]
        is False
    )
    (request,) = seen
    assert request.get_method() == "POST"
    assert request.full_url == "http://127.0.0.1:9537/api/v1/comfyui/workflows/import"
    assert request.headers["Content-type"] == "application/json"
    assert request.headers["Authorization"] == "Bearer example-token"
    assert json.loads(request.data) == {"name": "x.json", "workflow": graph}


def test_an_import_naming_a_workflow_saves_the_graph_over_it():
    """#1849: with a `workflow_id` the graph is that workflow's next version,
    through the whole-graph write; without one it is a new workflow, as before."""
    seen = []

    def fetch(path, params, method="GET", body=None):
        seen.append((method, path, body))
        return 200, "application/json", b'{"version": 3}'

    graph = {"1": {"class_type": "KSampler", "inputs": {}}}
    over = _write(
        fetch,
        "import_workflow_graph",
        workflow_id=WORKFLOW_ID,
        workflow=graph,
        read_version=2,
    )
    assert over["isError"] is False, over
    assert seen == [
        (
            "PUT",
            f"/workflows/{urllib.parse.quote(WORKFLOW_ID, safe='')}/graph",
            {"workflow": graph, "source": "mcp", "read_version": 2},
        )
    ]
    del seen[:]
    new = _write(fetch, "import_workflow_graph", name="x.json", workflow=graph)
    assert new["isError"] is False, new
    assert [(m, p) for m, p, _b in seen] == [("POST", "/comfyui/workflows/import")]
    # A new workflow has to be called something; saving over one does not.
    nameless = _write(
        lambda *a, **k: pytest.fail("reached the transport"),
        "import_workflow_graph",
        workflow=graph,
    )
    assert nameless["isError"] is True
    assert "name" in nameless["content"][0]["text"]


def test_a_created_answer_is_success_and_a_refusal_carries_its_detail():
    def answering(status, body):
        return lambda path, params, method="GET", body_=None: (
            status,
            "application/json",
            body,
        )

    ok = _write(
        answering(201, b'{"name": "x.json"}'),
        "import_workflow_graph",
        name="x.json",
        workflow={"1": {}},
    )
    assert ok["isError"] is False, ok
    refused = _write(
        answering(403, b'{"detail": "Owner only"}'),
        "import_workflow_graph",
        name="x.json",
        workflow={"1": {}},
    )
    assert refused["isError"] is True
    assert "answered 403: Owner only" in refused["content"][0]["text"]


def test_a_workflow_id_cannot_reshape_the_request_path():
    requested = []

    def fetch(path, params, method="GET", body=None):
        requested.append(path)
        return 200, "application/json", b"{}"

    # Not a workflow id, so it never reaches the transport at all.
    for bad in (
        "x/../../users/me/tokens",
        "auto:" + "a" * 64 + "/..",
        "auto:" + "a" * 64 + "\n",
        "manual:" + "c" * 32 + "\n",
        "c" * 32,
        ["abc"],
    ):
        assert _write(fetch, "get_workflow", workflow_id=bad)["isError"] is True
    assert requested == []
    # Positive control: a well-formed id is sent, its colon encoded.
    _write(fetch, "get_workflow", workflow_id=WORKFLOW_ID)
    assert requested == ["/workflows/auto%3A" + "a" * 64]
    _write(fetch, "get_workflow", workflow_id="manual:" + "c" * 32)
    assert requested[-1] == "/workflows/manual%3A" + "c" * 32


def test_the_graph_goes_through_a_file_in_both_directions(tmp_path):
    graph = {"3": {"class_type": "KSampler", "inputs": {"steps": 20}}}
    sent = []

    def fetch(path, params, method="GET", body=None):
        if method == "POST":
            sent.append(body)
            return 200, "application/json", b'{"matched": false}'
        answer = {"name": "Portrait", "workflow": graph, "source": "file"}
        return 200, "application/json", json.dumps(answer).encode()

    out = tmp_path / "nested" / "graph.json"
    result = _write(
        fetch, "export_workflow_graph", workflow_id=WORKFLOW_ID, out_path=str(out)
    )
    assert result["isError"] is False, result
    summary = json.loads(result["content"][0]["text"])
    assert summary["path"] == str(out)
    assert summary["nodes"] == 1
    # A path, not the graph: the agent reads the file only if it needs to.
    assert "KSampler" not in result["content"][0]["text"]
    assert json.loads(out.read_text()) == graph

    assert (
        _write(fetch, "import_workflow_graph", name="p.json", path=str(out))["isError"]
        is False
    )
    assert sent[0]["workflow"] == graph

    # The refusals say why, and none of them reaches the server.
    (tmp_path / "bad.json").write_text("{not json")
    (tmp_path / "list.json").write_text("[]")
    for path, reason in [
        (tmp_path / "absent.json", "Could not read"),
        (tmp_path / "bad.json", "not valid JSON"),
        (tmp_path / "list.json", "not a workflow object"),
    ]:
        refused = _write(fetch, "import_workflow_graph", name="p.json", path=str(path))
        assert refused["isError"] is True
        assert reason in refused["content"][0]["text"]
    both = _write(
        fetch, "import_workflow_graph", name="p.json", path=str(out), workflow=graph
    )
    assert both["isError"] is True
    assert len(sent) == 1

    # An answer without a graph is said plainly, not as a KeyError.
    def graphless(path, params, method="GET", body=None):
        return 200, "application/json", b'{"name": "x"}'

    empty = _write(graphless, "export_workflow_graph", workflow_id=WORKFLOW_ID)
    assert empty["isError"] is True
    assert "no workflow graph" in empty["content"][0]["text"]

    # A path that cannot be written is a tool error naming it, not a crash.
    blocked = tmp_path / "a-file"
    blocked.write_text("")
    refused = _write(
        fetch,
        "export_workflow_graph",
        workflow_id=WORKFLOW_ID,
        out_path=str(blocked / "graph.json"),
    )
    assert refused["isError"] is True
    assert "Could not write" in refused["content"][0]["text"]


def test_import_is_refused_to_a_read_token_and_reaches_the_route_for_the_owner(env):
    """Both directions against the live server, with nothing stored.

    The document is not a workflow, so the owner's call gets the route's own
    400 - which proves it passed the gate - and nothing is written into the
    workflow folder, which this test shares with the machine.
    """
    arguments = {"name": "mcp-probe.json", "workflow": {"not": "a workflow"}}
    owner = _write(env.owner, "import_workflow_graph", **arguments)
    assert owner["isError"] is True
    assert "answered 400" in owner["content"][0]["text"], owner

    for token in (env.reader, env.scoped):
        refused = _write(token, "import_workflow_graph", **arguments)
        assert refused["isError"] is True
        assert "answered 403" in refused["content"][0]["text"], refused


def test_the_start_up_probe_names_a_token_that_cannot_write(capsys):
    def read_only(path, params):
        assert path == "/recipes"
        return 403, "application/json", b'{"detail": "Owner only"}'

    assert mcp_server.warn_if_not_owner(read_only) is False
    assert "full-access token" in capsys.readouterr().err

    # Anything but a 403 is not a scope problem, so no token advice.
    def missing(path, params):
        return 404, "application/json", b'{"detail": "Not Found"}'

    assert mcp_server.warn_if_not_owner(missing) is False
    err = capsys.readouterr().err
    assert "answered 404" in err and "full-access" not in err

    assert (
        mcp_server.warn_if_not_owner(
            lambda path, params: (200, "application/json", b"[]")
        )
        is True
    )
    assert mcp_server.build_parser().parse_args([]).allow_write is False
    assert mcp_server.build_parser().parse_args(["--allow-write"]).allow_write is True


def test_the_default_export_goes_to_the_cache_under_a_safe_name(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_server, "_graph_dir", lambda: str(tmp_path / "graphs"))

    def fetch(path, params, method="GET", body=None):
        return 200, "application/json", b'{"workflow": {"1": {}}}'

    result = _write(fetch, "export_workflow_graph", workflow_id=WORKFLOW_ID)
    path = json.loads(result["content"][0]["text"])["path"]
    # The id's colon is not a file-name character everywhere.
    assert path == str(tmp_path / "graphs" / ("auto_" + "a" * 64 + ".json"))
    assert json.loads(Path(path).read_text()) == {"1": {}}


def test_main_probes_for_an_owner_token_only_with_allow_write(monkeypatch):
    probed = []
    monkeypatch.setenv("PIXLSTASH_TOKEN", "example-token")
    monkeypatch.setattr(mcp_server, "http_fetch", lambda *a: None)
    monkeypatch.setattr(mcp_server, "warn_if_unreachable", lambda fetch, url: True)
    monkeypatch.setattr(
        mcp_server, "warn_if_not_owner", lambda fetch: probed.append(True)
    )
    served = []
    monkeypatch.setattr(
        mcp_server, "serve", lambda fetch, allow_write=False: served.append(allow_write)
    )
    monkeypatch.setattr(
        mcp_server.sys, "stdin", SimpleNamespace(reconfigure=lambda **k: None)
    )

    assert mcp_server.main(["--url", "http://example.test"]) == 0
    assert (probed, served) == ([], [False])
    assert mcp_server.main(["--url", "http://example.test", "--allow-write"]) == 0
    assert (probed, served) == ([True], [False, True])
