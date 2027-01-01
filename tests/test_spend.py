"""Regression tests for spend reporting with synthetic raw records."""

import json

import bench


def _write_records(tmp_path, model, suite, *records):
    path = tmp_path / "raw" / model / f"{suite}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n")


def test_spend_marks_partial_costs_and_counts_all_records(tmp_path, capsys):
    priced = {"task_id": "t", "run": 0, "prompt_tokens": 1000, "completion_tokens": 1000,
              "price_in_per_m": 1.0, "price_out_per_m": 2.0}
    unknown = {**priced, "price_in_per_m": None}
    zero = {**priced, "price_in_per_m": 0, "price_out_per_m": 0}
    # Include a superseded attempt, a genuine zero, and an unpriced record.
    _write_records(tmp_path, "fixture-mixed", "coding", priced, unknown, zero)
    _write_records(tmp_path, "fixture-unknown", "coding", unknown)
    _write_records(tmp_path, "fixture-known", "coding", priced)
    _write_records(tmp_path, "fixture-known", "documents", priced)
    assert bench.main(["spend", "--results-dir", str(tmp_path)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        f"{'fixture-known':<26}{2:>6} runs  $0.0060",
        f"{'fixture-mixed':<26}{3:>6} runs  known subtotal $0.0030 (1 unpriced; incomplete)",
        f"{'fixture-unknown':<26}{1:>6} runs  known subtotal $0.0000 (1 unpriced; incomplete)",
        f"{'TOTAL':<26}{'':>6}       known subtotal $0.0090 (2 unpriced; incomplete)",
    ]


def test_spend_keeps_all_priced_output_including_zero_and_fallback(tmp_path, capsys, monkeypatch, model):
    monkeypatch.setattr(bench, "load_models", lambda warn: [model])
    measured = {"prompt_tokens": 1000, "completion_tokens": 1000}
    _write_records(tmp_path, model.slug, "coding", measured)
    free = {**measured, "price_in_per_m": 0, "price_out_per_m": 0}
    _write_records(tmp_path, "fixture-zero", "coding", free)
    assert bench.main(["spend", "--results-dir", str(tmp_path)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{'fixture-zero':<26}{1:>6} runs  $0.0000",
        f"{model.slug:<26}{1:>6} runs  $0.0030",
        f"{'TOTAL':<26}{'':>6}       $0.0030",
    ]


def test_spend_empty_directory_is_known_zero(tmp_path, capsys):
    assert bench.main(["spend", "--results-dir", str(tmp_path)]) == 0
    assert capsys.readouterr().out.splitlines() == [f"{'TOTAL':<26}{'':>6}       $0.0000"]
