"""Sampling: the protocol's fixed temperature, or each model's `sampling` from models.yaml."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import bench
from conftest import make_rec
from gmibench.config import ModelSpec, check_sampling, load_models
from gmibench.report import sampling_line, scorecard_md
from gmibench.runner import ResultStore, RunSettings, pending_jobs, run_single, same_sampling, stream_once
from gmibench.scoring import load_raw, score_all
from gmibench.standard import load_standard
from gmibench.suites import discover

CARD = {"temperature": 1.0, "top_p": 0.95, "source": "https://example.org/card"}
V1 = load_standard("1.0")


def _model(sampling=None) -> ModelSpec:
    return ModelSpec(name="m", id="lab/m", sampling=sampling)


def _chunks():
    return iter([SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="ok", tool_calls=None),
                                                          finish_reason="stop")], usage=None)])


class _RecordingClient:
    """Keeps the requests it was given and streams one chunk. `reject_seed`: a 400 for any request with a seed."""

    def __init__(self, reject_seed: bool = False):
        self.calls = []
        self.reject_seed = reject_seed
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        if self.reject_seed and "seed" in kw:
            exc = Exception("Unsupported parameter: seed")
            exc.status_code = 400
            raise exc
        return _chunks()


def _cards(results_dir, settings=None, runs=2):
    suites = [discover()[n] for n in V1.ordered(list(discover()))]
    cards = score_all(load_models(warn=False), results_dir, suites, runs, V1.scoring_dict(), settings)
    return {c["name"]: c for c in cards}


# --------------------------------------------------------------------------- models.yaml


def test_sampling_entry_is_checked():
    check_sampling("m", None)
    check_sampling("m", CARD)
    check_sampling("m", {"temperature": 0.6, "source": "card"})
    for bad in ("1.0", {"temperature": 1.0}, {"source": "card"}, {"temperature": 3, "source": "card"},
                {"top_p": 1.5, "source": "card"}, {"temperature": True, "source": "card"},
                {"temperature": 1.0, "top_k": 20, "source": "card"}):
        with pytest.raises(ValueError):
            check_sampling("m", bad)


def test_cohort_sampling_entries_load():
    by_name = {m.name: m for m in load_models(warn=False)}
    assert by_name["deepseek-v4-flash"].sampling_params() == {"temperature": 1.0, "top_p": 1.0}
    assert by_name["glm-5.3-flash"].sampling_params() == {}


# --------------------------------------------------------------------------- settings


def test_v1_protocol_is_one_temperature_and_one_seed_for_every_run():
    settings = RunSettings.from_config(V1.protocol)
    assert settings.sampling == "fixed" and settings.for_model(_model(CARD)) is settings
    assert [settings.sampling_for_run(r) for r in range(3)] == [
        {"temperature": 0, "top_p": None, "seed": 1234, "source": "protocol"}] * 3
    assert settings.sampling_plan()["seed_per_run"] is False


def test_model_mode_uses_the_card_with_a_seed_per_run():
    settings = RunSettings.from_config({"temperature": 0, "seed": 1234, "sampling": "model"})
    with_card = settings.for_model(_model(CARD))
    assert with_card.sampling_plan() == {"temperature": 1.0, "top_p": 0.95, "seed": 1234, "seed_per_run": True,
                                         "source": "model"}
    assert [with_card.sampling_for_run(r)["seed"] for r in range(3)] == [1234, 1235, 1236]
    # No card values: the protocol's temperature, where a seed does nothing and stays the same.
    without = settings.for_model(_model())
    assert without.sampling_plan()["source"] == "protocol"
    assert [without.sampling_for_run(r)["seed"] for r in range(3)] == [1234, 1234, 1234]
    only_temperature = settings.for_model(_model({"temperature": 0.6, "source": "card"}))
    assert (only_temperature.temperature, only_temperature.top_p) == (0.6, None)
    assert RunSettings(temperature=1.0, seed=None).sampling_for_run(2)["seed"] is None


def test_mode_comes_from_the_protocol_or_the_cli_only():
    assert RunSettings.from_config({"sampling": "model"}, sampling="fixed").sampling == "fixed"
    assert RunSettings.from_config({"sampling": "model"}, sampling=None).sampling == "model"
    assert RunSettings.from_config({}, {"sampling_source": "model"}).sampling_source == "protocol"
    with pytest.raises(SystemExit):
        RunSettings.from_config({}, sampling="greedy")


# --------------------------------------------------------------------------- requests and records


def test_request_carries_the_sampling():
    fixed, card = _RecordingClient(), _RecordingClient()
    stream_once(fixed, "lab/m", [], 10, RunSettings(), None, {})
    assert fixed.calls[0]["temperature"] == 0.0 and "top_p" not in fixed.calls[0] and fixed.calls[0]["seed"] == 1234
    stream_once(card, "lab/m", [], 10, RunSettings(sampling="model").for_model(_model(CARD)), None, {})
    assert (card.calls[0]["temperature"], card.calls[0]["top_p"]) == (1.0, 0.95)


def test_run_sends_its_own_seed_and_records_it():
    suite = discover()["coding"]
    task = suite.load_tasks()[0]
    settings = RunSettings(sampling="model", backoff_base_s=0.0).for_model(_model(CARD))
    client = _RecordingClient()
    rec = run_single(client, _model(CARD), "lab/m", suite, task, 2, settings, {})
    assert client.calls[0]["seed"] == 1236
    assert rec["sampling"] == {"temperature": 1.0, "top_p": 0.95, "seed": 1236, "source": "model", "seed_sent": True}


def test_record_says_when_the_server_rejected_the_seed():
    suite = discover()["coding"]
    task = suite.load_tasks()[0]
    client, quirks = _RecordingClient(reject_seed=True), {}
    rec = run_single(client, _model(), "lab/m", suite, task, 0, RunSettings(backoff_base_s=0.0), quirks)
    assert "seed" in client.calls[0] and "seed" not in client.calls[1] and rec["error"] is None
    assert rec["sampling"]["seed"] == 1234 and rec["sampling"]["seed_sent"] is False


def test_a_record_counts_only_for_the_sampling_it_was_run_with():
    protocol = {"temperature": 0, "top_p": None, "seed": 1234}
    card = {"temperature": 1.0, "top_p": 0.95, "seed": 1235}
    old = make_rec("t1", 0, True)                                      # made before records stored sampling
    assert same_sampling(old, protocol) and not same_sampling(old, card)
    assert same_sampling(dict(old, sampling=dict(card, source="model", seed_sent=True)), card)
    assert not same_sampling(dict(old, sampling=dict(card, seed=1234)), card)
    assert not same_sampling(dict(old, sampling=protocol), dict(protocol, top_p=0.9))


def test_store_skips_other_sampling_and_keeps_the_record_it_would_have_hidden(tmp_path, model):
    store = ResultStore(tmp_path)
    at_zero = RunSettings().sampling_for_run
    at_card = RunSettings(sampling="model").for_model(_model(CARD)).sampling_for_run
    store.append(model, "coding", dict(make_rec("t1", 0, True), sampling=at_zero(0)))
    store.append(model, "coding", dict(make_rec("t1", 0, False), sampling=at_card(0)))   # a later experiment
    assert store.load(model, "coding", at_zero)[("t1", 0)]["passed"] is True
    assert store.load(model, "coding", at_card)[("t1", 0)]["passed"] is False
    assert pending_jobs([{"id": "t1"}], store.load(model, "coding", at_card), 2, False) == [({"id": "t1"}, 1)]


# --------------------------------------------------------------------------- runs, scores, reports


def _run(tmp_path, *extra):
    rc = bench.main(["run", "--dry-run", "--results-dir", str(tmp_path), "--models",
                     "deepseek-v4-flash,glm-5.3-flash", "--suites", "coding", "--runs", "2", *extra])
    assert rc == 0
    manifests = sorted((tmp_path / "manifests").glob("*.json"), key=lambda p: p.stat().st_mtime)
    return json.loads(manifests[-1].read_text())


def test_both_samplings_share_a_folder_without_replacing_each_other(tmp_path):
    first = _run(tmp_path)
    assert {n: c["done"] for n, c in first["summary"].items()} == {"deepseek-v4-flash": 40, "glm-5.3-flash": 40}

    # The card's sampling: deepseek-v4-flash runs again; glm-5.3-flash has no card values, so its records stand.
    second = _run(tmp_path, "--sampling", "model")
    assert {n: c["done"] for n, c in second["summary"].items()} == {"deepseek-v4-flash": 40, "glm-5.3-flash": 0}
    assert {m["name"]: m["sampling"]["source"] for m in second["models"]} == {"deepseek-v4-flash": "model",
                                                                             "glm-5.3-flash": "protocol"}
    assert second["settings"]["sampling"] == "model"
    lines = (tmp_path / "raw" / "deepseek-v4-flash" / "coding.jsonl").read_text().splitlines()
    assert len(lines) == 80
    assert sorted({json.loads(x)["sampling"]["seed"] for x in lines[40:]}) == [1234, 1235]

    # Nothing is left to run either way: the later records did not hide the earlier ones.
    assert bench.main(["run", "--dry-run", "--results-dir", str(tmp_path), "--models", "deepseek-v4-flash",
                       "--suites", "coding", "--runs", "2"]) == 0
    assert bench.main(["run", "--dry-run", "--results-dir", str(tmp_path), "--models", "deepseek-v4-flash",
                       "--suites", "coding", "--runs", "2", "--sampling", "model"]) == 0
    assert len((tmp_path / "raw" / "deepseek-v4-flash" / "coding.jsonl").read_text().splitlines()) == 80

    standard = _cards(tmp_path)["deepseek-v4-flash"]
    assert standard["sampling"]["standard"] and standard["sampling"]["temperature"] == 0
    assert standard["sets"]["coding"]["runs"] == 40
    assert "Sampling: temperature 0, seed 1234 (the standard's protocol)." in scorecard_md(standard, V1.scoring_dict())

    by_card = _cards(tmp_path, RunSettings.from_config(V1.protocol, sampling="model"))
    experiment = by_card["deepseek-v4-flash"]
    assert not experiment["sampling"]["standard"] and experiment["sets"]["coding"]["runs"] == 40
    text = scorecard_md(experiment, V1.scoring_dict())
    assert "**Sampling: temperature 1.0, top_p 1.0 from the model card" in text
    assert "seed 1234 + run number. This is not the protocol of this standard (temperature 0, seed 1234)" in text
    assert by_card["glm-5.3-flash"]["sampling"]["standard"]


def test_experiment_scores_go_to_their_own_folder(tmp_path):
    _run(tmp_path)
    _run(tmp_path, "--sampling", "model")
    assert bench.main(["score", "--dry-run", "--results-dir", str(tmp_path), "--runs", "2"]) == 0
    standard = (tmp_path / "scores.json").read_text()
    assert bench.main(["score", "--dry-run", "--results-dir", str(tmp_path), "--runs", "2", "--sampling", "model"]) == 0
    assert (tmp_path / "scores.json").read_text() == standard
    cards = json.loads((tmp_path / "experiment-sampling-model" / "scores.json").read_text())["cards"]
    assert {c["name"]: c["sampling"]["standard"] for c in cards} == {"deepseek-v4-flash": False,
                                                                    "glm-5.3-flash": True}


def test_a_standard_that_follows_the_card_does_not_count_older_records(tmp_path, model):
    """Under `sampling: model`, records run at the old protocol are not current for a model with card values."""
    with_card = ModelSpec(name="m-small", id="lab/m-small", sampling=CARD)
    store = ResultStore(tmp_path)
    store.append(with_card, "coding", make_rec("t1", 0, True))        # no `sampling`: run at v1.0's protocol
    tasks = {"coding": [{"id": "t1"}]}
    by_card = RunSettings.from_config(dict(V1.protocol, sampling="model"))
    assert load_raw(tmp_path, with_card, tasks, by_card.for_model(with_card).sampling_for_run) == {}
    assert len(load_raw(tmp_path, model, tasks, by_card.for_model(model).sampling_for_run)["coding"]) == 1
    assert len(load_raw(tmp_path, with_card, tasks, RunSettings.from_config(V1.protocol).sampling_for_run)["coding"]) == 1


def test_scorecard_line():
    plan = {"temperature": 0.7, "top_p": 0.9, "seed": 7, "seed_per_run": True, "source": "protocol"}
    info = dict(plan, runs=60, seed_not_sent_runs=0, standard=True, standard_plan=plan)
    assert sampling_line({"sampling": info}) == (
        "Sampling: temperature 0.7, top_p 0.9, seed 7 + run number (the standard's protocol).")
    info["seed_not_sent_runs"] = 60
    assert sampling_line({"sampling": info}).endswith(
        "The server rejected `seed` in 60 of 60 runs; they ran without one.")
    assert sampling_line({"name": "x"}) is None
