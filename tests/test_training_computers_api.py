"""The training-computer routes and the Vast.ai connection (#4581).

One server for the module. Vast.ai itself is faked at ``vast_ai._call``, so
nothing leaves the machine; the request shape is tested in test_vast_ai.
"""

import contextlib
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from pixlstash.routes import training_computers as routes
from pixlstash.server import Server
from pixlstash.services import (
    huggingface,
    training_computers,
    training_output,
    vast_ai,
)
from pixlstash.training import presets, rented_quote
from tests.authz_guard import no_spa_fallback  # noqa: F401
from tests.utils import (
    authz_enforcing,
    bearer_client,
    ensure_share_target,
    mint_read_token,
    remote_host_ops,
    write_adapter,
)

API = "/api/v1"
BASE = f"{API}/training/computers"
KEY = "test-vast-key-0123456789"
HF = f"{API}/training/huggingface/token"
OUT = f"{API}/training/output-folder"
# Built, so no literal in the tree has a real token's shape.
HF_TOKEN = "hf_" + "fake0" * 5

pytestmark = pytest.mark.usefixtures("no_spa_fallback")


def _offer(offer_id, gpu, dph, country="DE", **over):
    offer = {
        "id": offer_id,
        "gpu_name": gpu,
        "geolocation": f"Somewhere, {country}",
        "num_gpus": 1,
        "dph_total": dph,
        "gpu_ram": 24564,
        "cpu_ram": 64000,
        "reliability": 0.995,
        "inet_down": 800,
        "inet_up": 400,
        "inet_down_cost": 0.001,
        "inet_up_cost": 0.001,
        "storage_cost": 0.1,
        "duration": 30 * 86400,
    }
    offer.update(over)
    return offer


class FakeVast:
    """Answers ``vast_ai._call`` as Vast.ai would, and records what was asked."""

    def __init__(self):
        self.accept = True
        self.offers = []
        self.calls = []

    def __call__(self, method, path, key, body=None):
        self.calls.append((method, path, key, body))
        if not self.accept:
            raise vast_ai.VastRefused("Vast.ai did not accept this API key.", 401)
        if path == "/api/v0/users/current":
            return {"balance": 18.4, "id": 1}
        if path == "/api/v0/bundles/":
            return {"offers": list(self.offers)}
        raise AssertionError(f"unexpected Vast.ai call {method} {path}")


@pytest.fixture(scope="module")
def env():
    tmp = tempfile.TemporaryDirectory()
    cfg = os.path.join(tmp.name, "server-config.json")
    with open(cfg, "w") as fh:
        json.dump({"port": 8000, "trusted_proxies": ["testclient"]}, fh)
    server = Server(cfg)
    server.__enter__()
    try:
        owner = TestClient(server.api, raise_server_exceptions=True)
        r = owner.post(
            f"{API}/login",
            json={"username": "owner", "password": "example-owner-password"},
        )
        assert r.status_code == 200, r.text
        yield {"server": server, "owner": owner, "folder": tmp.name}
    finally:
        server.__exit__(None, None, None)
        tmp.cleanup()


@pytest.fixture(autouse=True)
def fresh(env, monkeypatch):
    """No key, default terms and a fresh fake for every test."""
    vast_ai.forget_key()
    path = os.path.join(env["folder"], training_computers.FILENAME)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    huggingface.forget_token()
    fake = FakeVast()
    monkeypatch.setattr(vast_ai, "_call", fake)
    vast_ai._balance_cache.update(at=0.0, key=None, usd=None)
    # Nothing reaches HuggingFace: every recipe is ungated, every token good.
    monkeypatch.setattr(huggingface, "gated", lambda repo: False)
    monkeypatch.setattr(huggingface, "whoami", lambda token: "test-user")
    yield fake
    vast_ai.forget_key()
    huggingface.forget_token()
    with env["server"].hub.transaction() as conn:
        ours = "SELECT id FROM model_folder WHERE kind IN ('source', 'user')"
        conn.execute(f"DELETE FROM model_file WHERE model_folder_id IN ({ours})")
        conn.execute("DELETE FROM model_folder WHERE kind IN ('source', 'user')")
    for own in Path(env["folder"]).glob("trained-loras*"):
        shutil.rmtree(own)


def _connect(owner):
    r = owner.post(f"{BASE}/vastai/key", json={"api_key": KEY})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_listing_starts_on_this_computer_with_vast_not_connected(env):
    body = env["owner"].get(BASE).json()
    assert body["default"] == "this"
    assert body["vast"]["connected"] is False
    assert body["vast"]["countries"] == []
    assert body["vast"]["limit_usd"] == 5.0
    assert body["vast"]["referral_url"].startswith("https://cloud.vast.ai/?ref_id=")
    assert body["vast"]["idle_timeout_minutes"] == 120
    assert body["huggingface"] == {
        "connected": False,
        "new_token_url": "https://huggingface.co/settings/tokens/new?tokenType=read",
    }


def test_connecting_checks_the_key_and_never_answers_it(env, fresh):
    body = _connect(env["owner"])
    assert body["vast"]["connected"] is True
    assert body["vast"]["balance_usd"] == 18.4
    assert KEY not in json.dumps(body)
    assert KEY not in env["owner"].get(BASE).text
    assert fresh.calls[0][:3] == ("GET", "/api/v0/users/current", KEY)
    assert vast_ai.read_key() == KEY


def test_a_refused_key_is_a_400_and_stores_nothing(env, fresh):
    fresh.accept = False
    r = env["owner"].post(f"{BASE}/vastai/key", json={"api_key": KEY})
    # 400 rather than 401: a 401 would sign the owner out of PixlStash.
    assert r.status_code == 400, r.text
    assert vast_ai.read_key() is None


def test_disconnecting_deletes_the_key_and_moves_back_here(env):
    owner = env["owner"]
    _connect(owner)
    assert (
        owner.put(f"{BASE}/default", json={"computer": "vastai"}).json()["default"]
        == "vastai"
    )
    body = owner.delete(f"{BASE}/vastai/key").json()
    assert body["vast"]["connected"] is False
    assert body["default"] == "this"
    assert vast_ai.read_key() is None


def test_a_failed_save_on_disconnect_keeps_the_key(env, monkeypatch):
    owner = env["owner"]
    _connect(owner)
    owner.put(f"{BASE}/default", json={"computer": "vastai"})

    def broken(change):
        raise OSError("test-disk-full")

    monkeypatch.setattr(training_computers, "update", broken)
    r = owner.delete(f"{BASE}/vastai/key")
    assert r.status_code == 500
    # Still whole: the default points at a key that is still there.
    assert vast_ai.read_key() == KEY


def test_the_credit_error_is_fixed_text_never_the_exception(env, fresh, monkeypatch):
    owner = env["owner"]
    _connect(owner)
    vast_ai._balance_cache.update(at=0.0, key=None, usd=None)
    fresh.accept = False
    vast = owner.get(BASE).json()["vast"]
    assert vast["connected"] is True
    assert vast["balance_error"] == routes.CREDIT_KEY_REFUSED

    def down(method, path, key, body=None):
        raise vast_ai.VastRefused("test-detail-from-the-call", 503)

    monkeypatch.setattr(vast_ai, "_call", down)
    vast_ai._balance_cache.update(at=0.0, key=None, usd=None)
    vast = owner.get(BASE).json()["vast"]
    assert vast["balance_error"] == routes.CREDIT_UNREADABLE
    assert "test-detail-from-the-call" not in json.dumps(vast)


def test_the_terms_are_saved_and_checked(env):
    owner = env["owner"]
    body = owner.patch(
        f"{BASE}/vastai/settings",
        json={"countries": ["de", "nl"], "preference": "fastest", "limit_usd": 7.5},
    ).json()
    assert body["vast"]["countries"] == ["DE", "NL"]
    assert body["vast"]["preference"] == "fastest"
    assert body["vast"]["limit_usd"] == 7.5
    # Anywhere is chosen with null; leaving the key out keeps the choice.
    body = owner.patch(f"{BASE}/vastai/settings", json={"countries": None}).json()
    assert body["vast"]["countries"] is None
    assert body["vast"]["limit_usd"] == 7.5
    bad = owner.patch(f"{BASE}/vastai/settings", json={"limit_usd": 0})
    assert bad.status_code == 400


def test_the_idle_timeout_is_one_of_the_offered_choices(env):
    owner = env["owner"]
    body = owner.patch(f"{BASE}/vastai/settings", json={"idle_timeout_minutes": 30})
    assert body.json()["vast"]["idle_timeout_minutes"] == 30
    # Leaving it out keeps it; null is never.
    body = owner.patch(f"{BASE}/vastai/settings", json={"limit_usd": 6}).json()
    assert body["vast"]["idle_timeout_minutes"] == 30
    body = owner.patch(f"{BASE}/vastai/settings", json={"idle_timeout_minutes": None})
    assert body.json()["vast"]["idle_timeout_minutes"] is None
    bad = owner.patch(f"{BASE}/vastai/settings", json={"idle_timeout_minutes": 45})
    assert bad.status_code == 422


def test_a_huggingface_token_is_checked_kept_and_never_answered(env, monkeypatch):
    owner = env["owner"]
    body = owner.post(HF, json={"token": HF_TOKEN}).json()
    assert body["huggingface"]["connected"] is True
    assert HF_TOKEN not in json.dumps(body)
    assert HF_TOKEN not in owner.get(BASE).text
    assert huggingface.read_token() == HF_TOKEN
    gone = owner.delete(HF).json()
    assert gone["huggingface"]["connected"] is False
    assert huggingface.read_token() is None
    # Not a token's shape, or one HuggingFace refuses: 400, nothing kept.
    assert owner.post(HF, json={"token": "test-not-a-token"}).status_code == 400

    def refuse(token):
        raise huggingface.HuggingFaceRefused("refused", status=401)

    monkeypatch.setattr(huggingface, "whoami", refuse)
    assert owner.post(HF, json={"token": HF_TOKEN}).status_code == 400
    assert huggingface.read_token() is None


def test_a_recipe_with_a_gated_model_is_not_quoted_for_a_rented_machine(
    env, fresh, monkeypatch
):
    owner = env["owner"]
    _connect(owner)
    owner.patch(f"{BASE}/vastai/settings", json={"countries": ["DE"]})
    fresh.offers = [_offer(1, "RTX 4090", 0.30)]
    fresh.calls.clear()
    monkeypatch.setattr(huggingface, "gated", lambda repo: True)
    body = owner.post(
        f"{BASE}/vastai/quote", json={"subject": "person", "picture_count": 30}
    ).json()
    assert body["recommendation"] is None
    assert "HuggingFace licence" in body["reason"]
    # Refused before Vast.ai was asked.
    assert fresh.calls == []


def test_trained_loras_go_to_pixlstashs_own_folder_until_one_is_chosen(env):
    owner = env["owner"]
    default = os.path.join(env["folder"], "trained-loras")
    body = owner.get(OUT).json()
    assert body == {
        "path": default,
        "chosen": False,
        "is_default": True,
        "default_path": default,
        "problem": None,
    }
    body = owner.put(OUT, json={"path": None}).json()
    assert body["chosen"] is True and body["is_default"] is True
    assert os.path.isdir(default)
    rows = env["server"].hub.fetchall(
        "SELECT path, kind FROM model_folder WHERE kind IN ('source', 'user')"
    )
    assert [(r["path"], r["kind"]) for r in rows] == [
        (os.path.realpath(default), "source")
    ]


def test_choosing_a_folder_keeps_the_old_one_on_the_shelf(env):
    owner = env["owner"]
    owner.put(OUT, json={"path": None})
    chosen = tempfile.mkdtemp(dir=env["folder"])
    body = owner.put(OUT, json={"path": chosen}).json()
    assert body["path"] == os.path.realpath(chosen)
    assert body["is_default"] is False
    kinds = {
        r["path"]: r["kind"]
        for r in env["server"].hub.fetchall(
            "SELECT path, kind FROM model_folder WHERE kind IN ('source', 'user')"
        )
    }
    assert kinds == {
        os.path.realpath(chosen): "source",
        os.path.realpath(os.path.join(env["folder"], "trained-loras")): "user",
    }
    # And back: the ordinary folder becomes the training folder again.
    body = owner.put(OUT, json={"path": None}).json()
    assert body["is_default"] is True


def _train_then_choose_another(env):
    """A LoRA lands in PixlStash's own folder, then the owner picks another.

    Answers both paths, once the shelf lists the LoRA where it is.
    """
    owner, hub = env["owner"], env["server"].hub
    own = os.path.realpath(owner.put(OUT, json={"path": None}).json()["path"])
    write_adapter(Path(own) / "someone.safetensors", name="someone")
    chosen = tempfile.mkdtemp(dir=env["folder"])
    assert owner.put(OUT, json={"path": chosen}).status_code == 200
    deadline = time.time() + 30
    while not _files_in(hub, own):
        assert time.time() < deadline, "the old folder was never catalogued"
        time.sleep(0.05)
    return own, os.path.realpath(chosen)


def _files_in(hub, folder):
    return [
        row["relpath"]
        for row in hub.fetchall(
            "SELECT relpath FROM model_file JOIN model_folder "
            "ON model_folder.id = model_file.model_folder_id "
            "WHERE model_folder.path = ?",
            (folder,),
        )
    ]


def test_pixlstashs_own_folder_can_be_used_again_once_it_holds_loras(env):
    owner, hub = env["owner"], env["server"].hub
    own, _ = _train_then_choose_another(env)

    r = owner.put(OUT, json={"path": None})
    assert r.status_code == 200, r.text
    body = r.json()
    # A training folder is not catalogued in place, so the one whose LoRAs the
    # shelf lists stays as it is, and runs go to a new one beside it.
    assert body["path"] == f"{own}-2"
    assert body["is_default"] is True and body["problem"] is None
    assert os.path.isdir(f"{own}-2")
    assert _files_in(hub, own) == ["someone.safetensors"]
    # Chosen again, it is the same one.
    assert owner.put(OUT, json={"path": None}).json()["path"] == f"{own}-2"


@pytest.mark.parametrize("trained_there", [False, True])
def test_a_run_finds_a_folder_after_the_chosen_one_is_forgotten(
    env, monkeypatch, trained_there
):
    owner, hub = env["owner"], env["server"].hub
    if trained_there:
        own, chosen = _train_then_choose_another(env)
    else:
        own = os.path.realpath(owner.put(OUT, json={"path": None}).json()["path"])
        chosen = os.path.realpath(tempfile.mkdtemp(dir=env["folder"]))
        assert owner.put(OUT, json={"path": chosen}).status_code == 200
    row = hub.fetchone("SELECT id FROM model_folder WHERE path = ?", (chosen,))
    r = owner.delete(f"{API}/model-folders/{row['id']}")
    assert r.status_code == 200, r.text

    said = owner.get(OUT).json()
    assert said["chosen"] is False and said["problem"] is None
    service = env["server"].vault.training_service
    monkeypatch.setattr(service, "owner_config", lambda _: {"repo_path": "/ai-toolkit"})
    folder, _ = service._run_folders({"uuid": "test-run"})
    # Empty, PixlStash's own folder takes runs again. Else one beside it does.
    assert folder == (f"{own}-2" if trained_there else own)
    assert os.path.realpath(said["path"]) == folder
    assert os.path.isdir(folder)


def test_a_folder_this_computer_cannot_use_is_refused_and_said(env):
    owner = env["owner"]
    for path in ("relative/folder", os.path.join(env["folder"], "missing"), "/usr"):
        r = owner.put(OUT, json={"path": path})
        assert r.status_code == 400, (path, r.text)
    assert (
        env["server"].hub.fetchone("SELECT 1 FROM model_folder WHERE kind = 'source'")
        is None
    )
    # One already on the shelf from another computer says why it can't be used.
    with env["server"].hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (path, kind, owner, movable, created_at) "
            "VALUES ('/usr/test-elsewhere', 'source', 'ai-toolkit', 'external', '')"
        )
    problem = owner.get(OUT).json()["problem"]
    assert problem and "can't be used on this computer" in problem


def test_a_folder_already_holding_models_or_marked_is_not_taken(env):
    owner = env["owner"]
    hub = env["server"].hub
    chosen = tempfile.mkdtemp(dir=env["folder"])
    with hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (path, kind, owner, movable, created_at, "
            "is_download_target) VALUES (?, 'user', NULL, 'per_item', '', 1)",
            (os.path.realpath(chosen),),
        )
    r = owner.put(OUT, json={"path": chosen})
    assert r.status_code == 400, r.text
    row = hub.fetchone(
        "SELECT kind FROM model_folder WHERE path = ?", (os.path.realpath(chosen),)
    )
    assert row["kind"] == "user"
    # An empty, unmarked one on the shelf becomes the training folder.
    with hub.transaction() as conn:
        conn.execute(
            "UPDATE model_folder SET is_download_target = 0 WHERE path = ?",
            (os.path.realpath(chosen),),
        )
    assert owner.put(OUT, json={"path": chosen}).status_code == 200


def test_the_folder_is_not_changed_while_a_run_is_going(env, monkeypatch):
    from pixlstash.hub import training_runs

    monkeypatch.setattr(training_runs, "unfinished_runs", lambda hub, lib: [{}])
    r = env["owner"].put(OUT, json={"path": None})
    assert r.status_code == 409
    assert "still going" in r.json()["detail"]


def test_in_docker_an_unchosen_folder_says_where_to_set_it(env, monkeypatch):
    monkeypatch.setattr(env["server"], "running_in_docker", lambda: True)
    problem = env["owner"].get(OUT).json()["problem"]
    assert problem and "Model folders" in problem


def test_a_quote_needs_a_key_and_chosen_places(env):
    owner = env["owner"]
    ask = {"subject": "person", "picture_count": 30}
    assert owner.post(f"{BASE}/vastai/quote", json=ask).status_code == 409
    _connect(owner)
    r = owner.post(f"{BASE}/vastai/quote", json=ask)
    assert r.status_code == 409
    assert "Choose where" in r.json()["detail"]


def test_the_quote_picks_one_machine_on_the_owners_terms(env, fresh):
    owner = env["owner"]
    _connect(owner)
    owner.patch(
        f"{BASE}/vastai/settings",
        json={"countries": ["DE"], "preference": "cheapest", "limit_usd": 5},
    )
    fresh.offers = [
        _offer(1, "RTX 4090", 0.60),
        _offer(2, "RTX 3090", 0.25),
        # Not chosen however cheap: outside the countries, interruptible, or a
        # card PixlStash cannot estimate.
        _offer(3, "RTX 3090", 0.01, country="US"),
        _offer(4, "RTX 3090", 0.01, is_bid=True),
        _offer(5, "Imaginary RTX 9999", 0.01),
    ]
    body = owner.post(
        f"{BASE}/vastai/quote", json={"subject": "person", "picture_count": 30}
    ).json()
    pick = body["recommendation"]
    assert pick is not None, body
    assert pick["offer_id"] == 2
    assert pick["country"] == "DE"
    assert pick["gpu_name"] == "RTX 3090"
    assert 0 < pick["cost_usd"] <= 5
    assert pick["basis"] == "rough"
    query = next(c[3] for c in fresh.calls if c[1] == "/api/v0/bundles/")
    assert query["geolocation"] == {"in": ["DE"]}
    assert query["datacenter"] == {"eq": True}
    assert KEY not in json.dumps(body)


def test_an_offer_the_recipe_cannot_resolve_is_skipped(env, fresh, monkeypatch):
    owner = env["owner"]
    _connect(owner)
    owner.patch(f"{BASE}/vastai/settings", json={"countries": ["DE"]})
    fresh.offers = [
        _offer(1, "RTX 4090", 0.30, gpu_ram=48000),
        _offer(2, "RTX 4090", 0.60),
    ]
    resolve = presets.resolve

    def odd(preset, **kw):
        if kw["vram_mb"] == rented_quote.usable_vram_mb(48000):
            raise ValueError("test-odd-offer")
        return resolve(preset, **kw)

    monkeypatch.setattr(presets, "resolve", odd)
    r = owner.post(
        f"{BASE}/vastai/quote", json={"subject": "person", "picture_count": 30}
    )
    assert r.status_code == 200, r.text
    assert r.json()["recommendation"]["offer_id"] == 2


def test_a_quote_over_the_limit_says_so_and_picks_nothing(env, fresh):
    owner = env["owner"]
    _connect(owner)
    owner.patch(f"{BASE}/vastai/settings", json={"countries": None, "limit_usd": 0.01})
    fresh.offers = [_offer(1, "RTX 4090", 0.60)]
    body = owner.post(
        f"{BASE}/vastai/quote", json={"subject": "person", "picture_count": 30}
    ).json()
    assert body["recommendation"] is None
    assert body["cheapest_usd"] > 0.01
    assert "over your $0.01 limit" in body["reason"]


def test_a_quote_with_no_offers_explains_and_rents_nothing(env, fresh):
    owner = env["owner"]
    _connect(owner)
    owner.patch(f"{BASE}/vastai/settings", json={"countries": ["DE"]})
    body = owner.post(
        f"{BASE}/vastai/quote", json={"subject": "person", "picture_count": 30}
    ).json()
    assert body["recommendation"] is None
    assert "No machine" in body["reason"]
    assert all(c[0] != "PUT" for c in fresh.calls)


def test_the_key_routes_refuse_a_remote_owner_and_admit_a_local_one(env):
    server, owner = env["server"], env["owner"]
    remote = {"X-Forwarded-For": "8.8.8.8"}
    with authz_enforcing(server), remote_host_ops(server, False):
        for method, path, body in (
            ("POST", f"{BASE}/vastai/key", {"api_key": KEY}),
            ("DELETE", f"{BASE}/vastai/key", None),
            ("PATCH", f"{BASE}/vastai/settings", {"limit_usd": 9}),
            ("POST", HF, {"token": HF_TOKEN}),
            ("DELETE", HF, None),
            ("GET", OUT, None),
            ("PUT", OUT, {"path": None}),
        ):
            r = owner.request(method, path, json=body, headers=remote)
            assert r.status_code == 403, (method, path, r.text)
        assert vast_ai.read_key() is None
        assert huggingface.read_token() is None
        # The same owner on this machine is admitted.
        assert (
            owner.post(f"{BASE}/vastai/key", json={"api_key": KEY}).status_code == 200
        )
        assert (
            owner.patch(f"{BASE}/vastai/settings", json={"limit_usd": 9}).status_code
            == 200
        )
        assert owner.get(OUT).status_code == 200
        # The owner-only reads still answer a remote owner.
        assert owner.get(BASE, headers=remote).status_code == 200


def test_nobody_signed_out_reads_or_connects(env):
    # The routes exist: a refusal below is the gate's, not a missing path's.
    assert env["owner"].get(BASE).status_code == 200
    stranger = TestClient(env["server"].api)
    with authz_enforcing(env["server"]):
        assert stranger.get(BASE).status_code in (401, 403)
        r = stranger.post(f"{BASE}/vastai/key", json={"api_key": KEY})
        assert r.status_code in (401, 403)
    assert vast_ai.read_key() is None


_EVERY_ROUTE = (
    ("GET", BASE, None),
    ("PUT", f"{BASE}/default", {"computer": "vastai"}),
    ("POST", f"{BASE}/vastai/key", {"api_key": KEY}),
    ("DELETE", f"{BASE}/vastai/key", None),
    ("PATCH", f"{BASE}/vastai/settings", {"limit_usd": 9}),
    ("POST", f"{BASE}/vastai/quote", {"subject": "person", "picture_count": 3}),
    ("POST", HF, {"token": HF_TOKEN}),
    ("DELETE", HF, None),
    ("GET", OUT, None),
    ("PUT", OUT, {"path": None}),
    ("POST", f"{API}/training/huggingface/licences", {"preset": "zimage-turbo"}),
)


def test_share_tokens_reach_none_of_the_routes_and_the_owner_reaches_them(env, fresh):
    server, owner = env["server"], env["owner"]
    ensure_share_target(server, "character", 1)
    tokens = {
        "read": mint_read_token(owner, "test-read"),
        "scoped": mint_read_token(
            owner, "test-scoped", resource_type="character", resource_id=1
        ),
    }
    _connect(owner)
    owner.patch(f"{BASE}/vastai/settings", json={"countries": ["DE"]})
    fresh.calls.clear()
    with authz_enforcing(server):
        for name, token in tokens.items():
            client = bearer_client(server, token)
            for method, path, body in _EVERY_ROUTE:
                r = client.request(method, path, json=body)
                assert r.status_code == 403, (name, method, path, r.status_code)
        # Nothing reached Vast.ai with the owner's key, and the key stayed.
        assert fresh.calls == []
        assert vast_ai.read_key() == KEY
        # The unscoped owner reaches every one of them, the key's delete last.
        for method, path, body in sorted(_EVERY_ROUTE, key=lambda r: r[0] == "DELETE"):
            r = owner.request(method, path, json=body)
            assert r.status_code == 200, (method, path, r.text)


def test_a_read_token_cannot_read_the_listing_even_with_the_gate_rolled_back(env):
    server, owner = env["server"], env["owner"]
    client = bearer_client(server, mint_read_token(owner, "test-read-belt"))
    prev = server.authz._enforcing
    server.authz._enforcing = False
    try:
        assert client.get(BASE).status_code == 403
        assert client.get(OUT).status_code == 403
    finally:
        server.authz._enforcing = prev


def test_one_bad_stored_term_drops_only_itself(tmp_path, monkeypatch):
    stored = tmp_path / training_computers.FILENAME
    stored.write_text(json.dumps({"vast": {"countries": ["DE"], "limit_usd": 0}}))
    monkeypatch.setattr(training_computers, "_path", str(stored))
    vast = training_computers.read()["vast"]
    assert vast["countries"] == ["DE"]
    assert vast["limit_usd"] == training_computers.DEFAULT_LIMIT_USD


def test_an_output_path_that_is_a_file_is_refused(tmp_path):
    taken = tmp_path / "test-file"
    taken.write_text("x")
    assert training_output.unusable_because(str(taken)) == (
        "This is a file, not a folder."
    )
    assert training_output.unusable_because(str(tmp_path / "test-new")) is None
