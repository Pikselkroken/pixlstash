"""Vast.ai's key, terms, offer search and machine choice, and the rented-run
estimate (#4581). No server: the routes are in test_training_computers_api."""

import json
import os
import stat

import pytest

from pixlstash.services import huggingface, training_computers, vast_ai
from pixlstash.training import rented_quote


@pytest.fixture(autouse=True)
def _keep_module_paths():
    """Put back the key and settings paths a test repoints at its tmp_path,
    so no later test in the process writes there."""
    key_path, settings_path = vast_ai._key_path, training_computers._path
    token_path = huggingface._token_path
    yield
    vast_ai._key_path, training_computers._path = key_path, settings_path
    huggingface._token_path = token_path
    vast_ai._balance_cache.update(at=0.0, key=None, usd=None, error=None)


def _est(cost, minutes, reliability=0.995, name=None):
    return {
        "cost_usd": cost,
        "seconds": minutes * 60,
        "reliability": reliability,
        "name": name or f"{cost}-{minutes}",
    }


# ── choose ───────────────────────────────────────────────────────────────────


def test_cheapest_takes_the_lowest_total():
    picks = [_est(1.20, 40, name="fast"), _est(0.80, 90, name="cheap")]
    assert vast_ai.choose(picks, "cheapest", 5.0)["name"] == "cheap"


def test_fastest_takes_the_shortest_time_within_the_limit():
    picks = [
        _est(9.00, 20, name="over"),
        _est(1.20, 40, name="fast"),
        _est(0.80, 90, name="cheap"),
    ]
    assert vast_ai.choose(picks, "fastest", 5.0)["name"] == "fast"


def test_balanced_takes_the_faster_one_within_ten_percent_saving_enough():
    # 1.08 is within 10% of 1.00 and 60 min saves 33% of 90.
    picks = [_est(1.00, 90, name="cheap"), _est(1.08, 60, name="quick")]
    assert vast_ai.choose(picks, "balanced", 5.0)["name"] == "quick"


def test_balanced_keeps_the_cheapest_when_the_faster_costs_too_much_more():
    # 1.11 is more than 10% over 1.00, however much time it saves.
    picks = [_est(1.00, 90, name="cheap"), _est(1.11, 30, name="quick")]
    assert vast_ai.choose(picks, "balanced", 5.0)["name"] == "cheap"


def test_balanced_keeps_the_cheapest_when_the_saving_is_small():
    # 80 min saves 11% of 90, under the 15% bar.
    picks = [_est(1.00, 90, name="cheap"), _est(1.05, 80, name="quick")]
    assert vast_ai.choose(picks, "balanced", 5.0)["name"] == "cheap"


def test_a_tie_goes_to_the_more_reliable_machine():
    picks = [
        _est(1.001, 60, reliability=0.991, name="shaky"),
        _est(1.004, 60, reliability=0.999, name="steady"),
    ]
    for preference in vast_ai.PREFERENCES:
        assert vast_ai.choose(picks, preference, 5.0)["name"] == "steady"


def test_nothing_is_chosen_over_the_limit():
    assert vast_ai.choose([_est(6.0, 30), _est(5.01, 90)], "cheapest", 5.0) is None


def test_an_unknown_preference_is_refused():
    with pytest.raises(ValueError):
        vast_ai.choose([_est(1.0, 30)], "random", 5.0)


# ── offers ───────────────────────────────────────────────────────────────────


def _offer(**over):
    offer = {
        "id": 101,
        "gpu_name": "RTX_4090",
        "geolocation": "Frankfurt, DE",
        "num_gpus": 1,
        "dph_total": 0.5,
        "gpu_ram": 24564,
        "cpu_ram": 64000,
        "reliability": 0.995,
        "inet_down": 800,
        "inet_up": 400,
        "inet_down_cost": 0.002,
        "inet_up_cost": 0.003,
        "storage_cost": 0.15,
        "duration": 30 * 86400,
    }
    offer.update(over)
    return offer


def test_clean_offer_reads_the_numbers_and_the_country():
    offer = vast_ai.clean_offer(_offer())
    assert offer["country"] == "DE"
    assert offer["gpu_name"] == "RTX 4090"
    assert offer["dph_total"] == 0.5


@pytest.mark.parametrize(
    "bad",
    [
        {"is_bid": True},
        {"num_gpus": 2},
        {"reliability": 0.98},
        {"dph_total": None},
        {"dph_total": 0},
        {"dph_total": float("nan")},
        {"gpu_ram": "lots"},
        {"id": "101"},
        {"id": True},
    ],
)
def test_clean_offer_drops_an_offer_that_breaks_a_term(bad):
    assert vast_ai.clean_offer(_offer(**bad)) is None


def test_country_of_needs_a_two_letter_code():
    assert vast_ai.country_of("Ontario, CA") == "CA"
    assert vast_ai.country_of("Somewhere") is None
    assert vast_ai.country_of(None) is None


def test_the_query_carries_every_trust_term():
    query = vast_ai.offer_query(
        countries=["DE", "NL"],
        min_vram_mb=12000,
        min_ram_mb=16000,
        disk_gb=80,
        min_duration_s=7 * 86400,
    )
    assert query["verified"] == {"eq": True}
    assert query["datacenter"] == {"eq": True}
    assert query["num_gpus"] == {"eq": 1}
    assert query["reliability"] == {"gte": 0.99}
    assert query["type"] == "on-demand"
    assert query["geolocation"] == {"in": ["DE", "NL"]}
    assert query["gpu_ram"] == {"gte": 12000}
    assert query["cpu_ram"] == {"gte": 16000}


def test_anywhere_sends_no_country_filter():
    query = vast_ai.offer_query(
        countries=None, min_vram_mb=1, min_ram_mb=None, disk_gb=1, min_duration_s=1
    )
    assert "geolocation" not in query
    assert "cpu_ram" not in query


def test_an_offer_outside_the_countries_is_dropped_even_if_vast_sends_it(
    monkeypatch,
):
    sent = [_offer(id=1), _offer(id=2, geolocation="Texas, US")]
    monkeypatch.setattr(vast_ai, "_call", lambda *a, **k: {"offers": sent})
    found = vast_ai.search_offers("test-key-123", {}, ["DE"])
    assert [o["id"] for o in found] == [1]


# ── the key ──────────────────────────────────────────────────────────────────


def test_the_key_is_stored_for_this_account_only_and_forgotten(tmp_path):
    vast_ai.keep_key_in(str(tmp_path))
    try:
        assert vast_ai.read_key() is None
        vast_ai.store_key("test-vast-key-abc")
        path = tmp_path / vast_ai.KEY_FILENAME
        assert vast_ai.read_key() == "test-vast-key-abc"
        if os.name != "nt":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        vast_ai.store_key("test-vast-key-def")
        assert vast_ai.read_key() == "test-vast-key-def"
        vast_ai.forget_key()
        assert not path.exists()
        assert vast_ai.read_key() is None
    finally:
        vast_ai.keep_key_in(str(tmp_path))
        vast_ai.forget_key()


def test_a_failed_key_cleanup_keeps_the_writes_own_error(tmp_path, monkeypatch):
    vast_ai.keep_key_in(str(tmp_path))
    unlink = os.unlink

    def no_replace(src, dst):
        raise OSError("test-replace-failed")

    def held(path):
        # The first delete clears an old staged file; the cleanup one fails.
        if os.path.exists(path):
            raise PermissionError("test-file-held")
        unlink(path)

    monkeypatch.setattr(vast_ai.os, "replace", no_replace)
    monkeypatch.setattr(vast_ai.os, "unlink", held)
    with pytest.raises(OSError, match="test-replace-failed"):
        vast_ai.store_key("test-vast-key-abc")


def test_a_key_with_spaces_is_not_a_key():
    assert not vast_ai.is_key("two words here")
    assert not vast_ai.is_key("short")
    assert vast_ai.is_key("test-abcdef0123")


def test_a_refused_key_is_never_quoted(monkeypatch):
    class Refused:
        status_code = 401
        ok = False

    monkeypatch.setattr(vast_ai.requests, "request", lambda *a, **k: Refused())
    with pytest.raises(vast_ai.VastRefused) as caught:
        vast_ai.balance("test-secret-key-xyz", fresh=True)
    assert caught.value.status == 401
    assert "test-secret-key-xyz" not in str(caught.value)


# ── the terms ────────────────────────────────────────────────────────────────


def test_terms_start_with_no_places_chosen(tmp_path):
    training_computers.keep_in(str(tmp_path))
    settings = training_computers.read()
    assert settings["default"] == "this"
    assert settings["vast"] == {
        "countries": [],
        "preference": "balanced",
        "limit_usd": 5.0,
        "idle_timeout_minutes": 120,
        "limit_kind": "cost",
        "max_run_hours": 8,
        "send_hf_token": False,
    }


def test_terms_round_trip_and_bad_values_fall_back(tmp_path):
    training_computers.keep_in(str(tmp_path))
    settings = training_computers.read()
    settings["default"] = "vastai"
    settings["vast"].update(
        training_computers.check_vast({"countries": ["nl", "de", "DE"]})
    )
    training_computers.write(settings)
    again = training_computers.read()
    assert again["default"] == "vastai"
    assert again["vast"]["countries"] == ["DE", "NL"]
    (tmp_path / training_computers.FILENAME).write_text(
        json.dumps({"default": "moon", "vast": {"limit_usd": -1}})
    )
    fallback = training_computers.read()
    assert fallback["default"] == "this"
    assert fallback["vast"]["limit_usd"] == 5.0


def test_a_failed_cleanup_keeps_the_writes_own_error(tmp_path, monkeypatch):
    training_computers.keep_in(str(tmp_path))
    settings = training_computers.read()

    def no_replace(src, dst):
        raise OSError("test-replace-failed")

    def no_unlink(path):
        raise PermissionError("test-file-held")

    monkeypatch.setattr(training_computers.os, "replace", no_replace)
    monkeypatch.setattr(training_computers.os, "unlink", no_unlink)
    with pytest.raises(OSError, match="test-replace-failed"):
        training_computers.write(settings)


@pytest.mark.parametrize(
    "patch",
    [
        {"countries": ["Germany"]},
        {"countries": "DE"},
        {"preference": "slow"},
        {"limit_usd": 0},
        {"limit_usd": 0.004},
        {"limit_usd": 5000},
        {"limit_usd": True},
    ],
)
def test_bad_terms_are_refused(patch):
    with pytest.raises(ValueError):
        training_computers.check_vast(patch)


def test_anywhere_is_null_not_empty():
    assert training_computers.check_vast({"countries": None}) == {"countries": None}


# ── the estimate ─────────────────────────────────────────────────────────────


def test_card_names_match_across_nvml_and_vast():
    assert rented_quote.card_name("NVIDIA GeForce RTX 4090") == "RTX 4090"
    assert rented_quote.card_name("RTX_4090") == "RTX 4090"
    assert rented_quote.speed_of("NVIDIA GeForce RTX 3090") == 1.0
    assert rented_quote.speed_of("Imaginary RTX 9999") is None


def _resolution(steps=2000, vram_mb=16000):
    return {
        "preset": "example@1",
        "profile": "q8",
        "vram_mb": vram_mb,
        "values": {"train.steps": {"value": steps}},
    }


def test_with_no_measurement_the_estimate_is_rough():
    ref = rented_quote.reference(None, _resolution())
    assert ref["basis"] == "rough"
    assert ref["seconds_per_update"] == pytest.approx(3.0)


def test_a_measurement_on_a_known_card_is_scaled_to_a_3090():
    class Hub:
        def fetchall(self, sql, params):
            assert params == ("example@1", "q8")
            return [
                ("Imaginary Card", 0.1, 10.0, 1.0),
                ("NVIDIA GeForce RTX 4090", 1.0, 100.0, 5.0),
            ]

    ref = rented_quote.reference(Hub(), _resolution())
    assert ref["basis"] == "measured"
    assert ref["card"] == "RTX 4090"
    # A 4090 is 1.9x a 3090, so a 3090 takes 1.9 s per update.
    assert ref["seconds_per_update"] == pytest.approx(1.9)


def test_the_estimate_costs_the_whole_run():
    offer = vast_ai.clean_offer(_offer())
    ref = {
        "seconds_per_update": 1.9,
        "setup_seconds": 190.0,
        "seconds_per_preview": 19.0,
        "basis": "measured",
    }
    out = rented_quote.estimate(
        offer, _resolution(), ref, previews=10, picture_count=30
    )
    # On a 4090 (1.9x): 100 s setup, 2000 s updates, 100 s previews.
    assert out["parts"]["train"] == 2200
    assert out["parts"]["start"] == rented_quote.WORKER_START_S
    seconds = sum(out["parts"].values())
    gpu = 0.5 * seconds / 3600
    assert out["cost_usd"] > gpu  # bandwidth on top of the GPU hours
    assert out["cost_usd"] == pytest.approx(
        gpu + (40.09 * 0.002) + (1.5 * 0.003), abs=0.01
    )
    assert out["storage_usd_per_day"] == pytest.approx(0.15 * 80 / 30)
    assert out["retrieval_days"] == 7
    assert out["country"] == "DE"


def test_an_unknown_card_gets_no_estimate():
    offer = vast_ai.clean_offer(_offer(gpu_name="Imaginary RTX 9999"))
    ref = rented_quote.reference(None, _resolution())
    assert (
        rented_quote.estimate(offer, _resolution(), ref, previews=0, picture_count=1)
        is None
    )


def test_a_host_leaving_before_the_run_and_a_day_gets_no_estimate():
    ref = rented_quote.reference(None, _resolution())
    leaving = vast_ai.clean_offer(_offer(duration=6 * 3600))
    assert (
        rented_quote.estimate(leaving, _resolution(), ref, previews=0, picture_count=1)
        is None
    )
    staying = vast_ai.clean_offer(_offer(duration=3 * 86400))
    out = rented_quote.estimate(
        staying, _resolution(), ref, previews=0, picture_count=1
    )
    assert out["retrieval_days"] in (1, 2)


def test_speeds_are_read_as_megabits():
    # 800 Mbit/s is 100 MB/s: 40 GB of model and 0.003 GB of dataset take ~400 s.
    offer = vast_ai.clean_offer(_offer(inet_down=800))
    ref = rented_quote.reference(None, _resolution())
    out = rented_quote.estimate(offer, _resolution(), ref, previews=0, picture_count=1)
    assert out["parts"]["download"] == 400


def test_the_credit_is_read_before_the_balance_and_a_refusal_is_kept(monkeypatch):
    answers = [{"credit": 12.5, "balance": -3.0}]
    calls = []

    def fake(method, path, key, body=None):
        calls.append(path)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(vast_ai, "_call", fake)
    assert vast_ai.balance("test-key-credit", fresh=True) == 12.5
    answers.append(vast_ai.VastRefused("down", 503))
    with pytest.raises(vast_ai.VastRefused):
        vast_ai.balance("test-key-credit", fresh=True)
    # Within the minute the refusal is answered again without asking Vast.ai.
    with pytest.raises(vast_ai.VastRefused):
        vast_ai.balance("test-key-credit")
    assert len(calls) == 2


def test_a_huggingface_token_is_kept_for_this_account_only_and_only_its_shape(
    tmp_path,
):
    token = "hf_" + "fake0" * 5
    huggingface.keep_token_in(str(tmp_path))
    try:
        with pytest.raises(ValueError):
            huggingface.store_token("test-not-a-token")
        assert huggingface.read_token() is None
        huggingface.store_token(token)
        assert huggingface.read_token() == token
        if os.name != "nt":
            path = tmp_path / huggingface.TOKEN_FILENAME
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        huggingface.forget_token()
        assert huggingface.read_token() is None
    finally:
        huggingface.forget_token()


def test_a_time_limit_picks_only_machines_that_finish_in_it():
    slow = _est(1.00, 300, name="slow")
    quick = _est(3.00, 60, name="quick")
    assert vast_ai.choose([slow, quick], "cheapest", 10.0)["name"] == "slow"
    picked = vast_ai.choose([slow, quick], "cheapest", float("inf"), 2 * 3600)
    assert picked["name"] == "quick"
    assert vast_ai.choose([slow, quick], "cheapest", float("inf"), 1800) is None


def test_either_limit_is_also_a_firm_stop_on_the_machine():
    # $5 at $0.50 an hour buys 10 hours; by time, the hours given.
    by_cost = {"limit_kind": "cost", "limit_usd": 5.0, "max_run_hours": 8}
    assert rented_quote.hard_stop_seconds(by_cost, 0.50) == 10 * 3600
    by_time = {**by_cost, "limit_kind": "time"}
    assert rented_quote.hard_stop_seconds(by_time, 0.50) == 8 * 3600


@pytest.mark.parametrize(
    "patch", [{"limit_kind": "money"}, {"max_run_hours": 3}, {"max_run_hours": True}]
)
def test_bad_limits_are_refused(patch):
    with pytest.raises(ValueError):
        training_computers.check_vast(patch)


def test_a_malformed_vast_key_is_never_stored(tmp_path):
    vast_ai.keep_key_in(str(tmp_path))
    try:
        with pytest.raises(ValueError):
            vast_ai.store_key("test key with spaces")
        assert not (tmp_path / vast_ai.KEY_FILENAME).exists()
    finally:
        vast_ai.forget_key()


def test_a_model_on_disk_is_never_asked_about_as_a_gated_repo(monkeypatch):
    def ask(repo):
        raise AssertionError(f"asked HuggingFace about {repo}")

    monkeypatch.setattr(huggingface, "gated", ask)
    for path in ("/models/flux-dev", "./checkpoints/mine", "C:\\models\\x"):
        assert rented_quote.gated_models({"locked": {"model.name_or_path": path}}) == []


class _Head:
    def __init__(self, status_code):
        self.status_code = status_code


@pytest.mark.parametrize(
    "gated, token, status, expected",
    [
        (False, None, None, "open"),
        (True, None, None, "no_token"),
        (True, "hf_" + "fake0" * 5, 403, "needs_licence"),
        (True, "hf_" + "fake0" * 5, 302, "accepted"),
        (True, "hf_" + "fake0" * 5, 500, "unknown"),
    ],
)
def test_licence_access_is_asked_of_a_guarded_file(
    monkeypatch, gated, token, status, expected
):
    asked = []
    monkeypatch.setattr(huggingface, "gated", lambda repo: gated)
    monkeypatch.setattr(
        huggingface,
        "_get",
        lambda path, tok: {
            "siblings": [{"rfilename": "README.md"}, {"rfilename": "model.safetensors"}]
        },
    )

    def head(url, **kwargs):
        asked.append((url, kwargs["headers"]["Authorization"]))
        return _Head(status)

    monkeypatch.setattr(huggingface.requests, "head", head)
    assert huggingface.access("test/model", token) == expected
    if status is not None:
        # The licence guards the weights, not the card.
        assert asked[0][0].endswith("/test/model/resolve/main/model.safetensors")


def _gated_terms(**over):
    return {
        "countries": ["DE"],
        "preference": "cheapest",
        "limit_usd": 5.0,
        "limit_kind": "cost",
        "max_run_hours": 8,
        "send_hf_token": False,
        **over,
    }


def test_a_gated_recipe_is_quoted_only_with_the_token_allowed_and_accepted(
    monkeypatch,
):
    preset = {"id": "x", "label": "Gated", "locked": {"model.name_or_path": "a/b"}}
    monkeypatch.setattr(rented_quote, "_ssh_problem", lambda: None)
    monkeypatch.setattr(huggingface, "gated", lambda repo: True)
    answer, _ = rented_quote.quote_run(
        None,
        "test-key",
        _gated_terms(),
        preset,
        subject="person",
        effort="standard",
        picture_count=10,
        pins={},
    )
    assert "Allow that in Vast.ai settings" in answer["reason"]
    monkeypatch.setattr(huggingface, "read_token", lambda: "hf_" + "fake0" * 5)
    monkeypatch.setattr(huggingface, "access", lambda repo, tok: "needs_licence")
    answer, _ = rented_quote.quote_run(
        None,
        "test-key",
        _gated_terms(send_hf_token=True),
        preset,
        subject="person",
        effort="standard",
        picture_count=10,
        pins={},
    )
    assert "Accept the licence for a/b" in answer["reason"]


@pytest.mark.parametrize(
    ("ssh", "ended", "told"),
    [
        (None, None, "has no ssh program"),
        # A container started with --user, whose id has no account.
        ("ssh", (255, "No user exists for uid 1234\n"), "No user exists for uid 1234"),
        ("ssh", OSError("test-broken"), "test-broken"),
        ("ssh", (0, "OpenSSH_test\n"), None),
    ],
)
def test_no_machine_is_offered_when_ssh_cannot_reach_it(monkeypatch, ssh, ended, told):
    def run(argv, **kwargs):
        assert argv == [ssh, "-V"]
        if isinstance(ended, OSError):
            raise ended
        return rented_quote.subprocess.CompletedProcess(argv, ended[0], "", ended[1])

    searched = []
    monkeypatch.setattr(rented_quote.shutil, "which", lambda name: ssh)
    monkeypatch.setattr(rented_quote.subprocess, "run", run)
    monkeypatch.setattr(
        vast_ai, "search_offers", lambda *args: searched.append(args) or []
    )
    answer, resolution = rented_quote.quote_run(
        None,
        "test-key",
        _gated_terms(),
        {
            "id": "x",
            "label": "X",
            "locked": {},
            "hardware_profiles": {"a": {"vram_mb": 1}},
        },
        subject="person",
        effort="standard",
        picture_count=10,
        pins={},
    )
    assert answer["recommendation"] is None and resolution is None
    assert bool(searched) is (told is None)
    if told:
        assert told in answer["reason"]


def test_a_string_that_is_not_a_repo_id_is_never_asked_with_the_token(monkeypatch):
    def head(*args, **kwargs):
        raise AssertionError("the token went out")

    monkeypatch.setattr(huggingface.requests, "head", head)
    for repo in ("evil.example/x?y", "a/../../b", "../x"):
        assert huggingface.access(repo, "hf_" + "fake0" * 5) == "unknown"


def test_machines_are_found_by_label_across_the_v1_pages(monkeypatch):
    asked = []
    pages = [
        {"instances": [{"id": 1, "label": "other"}], "next_token": "t1"},
        {"instances": [{"id": 2, "label": "PixlStash run"}], "next_token": None},
    ]

    def call(method, path, key, body=None, timeout=None):
        asked.append(path)
        return pages[len(asked) - 1]

    monkeypatch.setattr(vast_ai, "_call", call)
    assert vast_ai.instances_labelled("test-key", "PixlStash run") == [2]
    assert all(p.startswith("/api/v1/instances/?") for p in asked)
    assert "after_token=%22t1%22" in asked[1]


def test_a_rented_card_is_sized_to_the_memory_a_run_can_use():
    # An L4 is listed as 23034 MB; CUDA sees 22.06 GiB, less its own context.
    usable = rented_quote.usable_vram_mb(23034)
    assert usable < 22800  # Krea 2's whole-card profile no longer fits it
    assert usable > 20400  # its low-VRAM one still does


def test_a_rent_answered_without_a_real_id_is_refused(monkeypatch):
    # bool is an int in Python: "new_contract": true is no instance.
    monkeypatch.setattr(
        vast_ai, "_call", lambda *a, **k: {"success": True, "new_contract": True}
    )
    with pytest.raises(vast_ai.VastRefused):
        vast_ai.create_instance(
            "test-key", 1, disk_gb=80, onstart="echo", label="test-label"
        )
