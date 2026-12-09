"""Sampling: the protocol's fixed temperature, or each model's `sampling` from models.yaml."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import bench
from conftest import make_rec
from gmibench.config import ModelSpec, check_sampling, load_models
from gmibench.report import sampling_line, scorecard_md
from gmibench.runner import RunSettings, stream_once
from gmibench.scoring import sampling_summary, score_all
from gmibench.standard import load_standard
from gmibench.suites import discover

CARD = {"temperature": 1.0, "top_p": 0.95, "source": "https://example.org/card"}


def _model(sampling=None) -> ModelSpec:
    return ModelSpec(name="m", id="lab/m", sampling=sampling)


class _RecordingClient:
    """Keeps the request it was given and streams one chunk."""

    def __init__(self):
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        return iter([SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="ok", tool_calls=None),
                                                              finish_reason="stop")], usage=None)])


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


# --------------------------------------------------------------------------- settings and requests


def test_fixed_is_the_default_and_ignores_the_model_card():
    settings = RunSettings.from_config(load_standard("1.0").protocol)
    assert settings.sampling == "fixed" and settings.for_model(_model(CARD)) is settings
    assert settings.sampling_sent() == {"temperature": 0, "top_p": None, "seed": 1234, "source": "protocol"}


def test_model_mode_uses_the_card_and_falls_back_to_the_protocol():
    settings = RunSettings.from_config({"temperature": 0, "seed": 1234, "sampling": "model"})
    with_card = settings.for_model(_model(CARD))
    assert with_card.sampling_sent() == {"temperature": 1.0, "top_p": 0.95, "seed": 1234, "source": "model"}
    assert settings.for_model(_model()).sampling_sent()["source"] == "protocol"
    only_temperature = settings.for_model(_model({"temperature": 0.6, "source": "card"}))
    assert (only_temperature.temperature, only_temperature.top_p) == (0.6, None)


def test_cli_value_overrides_the_protocol_and_bad_modes_stop():
    assert RunSettings.from_config({"sampling": "model"}, sampling="fixed").sampling == "fixed"
    assert RunSettings.from_config({"sampling": "model"}, sampling=None).sampling == "model"
    with pytest.raises(SystemExit):
        RunSettings.from_config({}, sampling="greedy")


def test_request_carries_the_sampling():
    fixed, card = _RecordingClient(), _RecordingClient()
    settings = RunSettings()
    stream_once(fixed, "lab/m", [], 10, settings, None, {})
    assert fixed.calls[0]["temperature"] == 0.0 and "top_p" not in fixed.calls[0] and fixed.calls[0]["seed"] == 1234
    stream_once(card, "lab/m", [], 10, RunSettings(sampling="model").for_model(_model(CARD)), None, {})
    assert (card.calls[0]["temperature"], card.calls[0]["top_p"], card.calls[0]["seed"]) == (1.0, 0.95, 1234)


# --------------------------------------------------------------------------- runs, manifests, reports


def test_off_protocol_run_needs_its_own_results_folder():
    with pytest.raises(SystemExit) as exc:
        bench.main(["run", "--models", "deepseek-v4-flash", "--suites", "coding", "--runs", "1",
                    "--sampling", "model", "--yes"])
    assert "--results-dir" in str(exc.value)


def test_dry_run_records_and_reports_the_sampling(tmp_path):
    rc = bench.main(["run", "--dry-run", "--results-dir", str(tmp_path), "--models",
                     "deepseek-v4-flash,glm-5.3-flash", "--suites", "coding", "--runs", "1", "--sampling", "model"])
    assert rc == 0

    def records(name):
        return [json.loads(x) for x in (tmp_path / "raw" / name / "coding.jsonl").read_text().splitlines()]

    card = {"temperature": 1.0, "top_p": 1.0, "seed": 1234, "source": "model"}
    protocol = {"temperature": 0, "top_p": None, "seed": 1234, "source": "protocol"}
    assert all(r["sampling"] == card for r in records("deepseek-v4-flash"))
    assert all(r["sampling"] == protocol for r in records("glm-5.3-flash"))
    manifest = json.loads(next((tmp_path / "manifests").glob("*.json")).read_text())
    assert {m["name"]: m["sampling"] for m in manifest["models"]} == {"deepseek-v4-flash": card,
                                                                     "glm-5.3-flash": protocol}
    assert manifest["settings"]["sampling"] == "model"

    # Scored under v1.0, whose protocol is one temperature for every model: the card runs are flagged.
    std = load_standard("1.0")
    suites = [discover()[n] for n in std.ordered(list(discover()))]
    cards = {c["name"]: c for c in score_all(load_models(warn=False), tmp_path, suites, 1, std.scoring_dict())}
    assert cards["deepseek-v4-flash"]["sampling"]["off_protocol_runs"] == 20
    assert cards["glm-5.3-flash"]["sampling"]["off_protocol_runs"] == 0
    flagged = scorecard_md(cards["deepseek-v4-flash"], std.scoring_dict())
    assert "20 of 20 runs did not use this standard's protocol" in flagged
    assert "temperature 1, top_p 1 from the model card" in flagged
    assert "Sampling: temperature 0, seed 1234 (the standard's protocol)." in scorecard_md(
        cards["glm-5.3-flash"], std.scoring_dict())


def test_summary_counts_runs_against_the_standard_protocol(model, thresholds):
    old = [make_rec("t1", 0, True)]                                    # made before records stored sampling
    at_zero = [dict(make_rec("t2", 0, True), sampling={"temperature": 0, "top_p": None, "source": "protocol"})]
    at_card = [dict(make_rec("t3", 0, True), sampling={"temperature": 1.0, "top_p": 0.95, "source": "model"})]
    fixed = dict(thresholds["protocol"])
    summary = sampling_summary(model, {"coding": old + at_zero + at_card}, fixed)
    assert (summary["runs"], summary["off_protocol_runs"]) == (3, 1)
    assert summary["groups"][0] == {"source": "protocol", "temperature": 0, "top_p": None, "runs": 2}

    # A standard whose protocol is `sampling: model`: the card's values are the protocol for a model that has them.
    by_card = dict(fixed, sampling="model")
    with_card = ModelSpec(name="m", id="lab/m", sampling=CARD)
    assert sampling_summary(with_card, {"coding": at_card}, by_card)["off_protocol_runs"] == 0
    assert sampling_summary(with_card, {"coding": at_zero}, by_card)["off_protocol_runs"] == 1
    assert sampling_summary(model, {"coding": at_zero}, by_card)["off_protocol_runs"] == 0


def test_card_without_sampling_info_has_no_line():
    assert sampling_line({"name": "x"}) is None
