"""Raw result files written by the runner may hold literal Unicode line separators.

`json.dumps(..., ensure_ascii=False)` keeps U+0085, U+2028 and U+2029 literal inside JSON
strings. That is valid JSON and valid JSONL, so existing raw files must resume, score, spend
and recheck as one record per LF-terminated line.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import bench
from gmibench.config import ModelSpec, load_models
from gmibench.runner import ResultStore
from gmibench.suites import Suite

SEPARATORS: list[str] = ["\u0085", "\u2028", "\u2029"]
CASES: list[tuple[str, str]] = [("\u0085", "\n"), ("\u2028", "\r\n"), ("\u2029", "\n"), ("café 中文", "\r\n")]


def _gemma() -> ModelSpec:
    return next(m for m in load_models(warn=False) if m.name == "gemma-4-26b-a4b")


def _record(model: ModelSpec, task: dict[str, Any], run: int, text: str, error: str | None = None
            ) -> dict[str, Any]:
    return {
        "model": model.name, "task_set": "tool_use", "task_id": task["id"], "run": run,
        "task_hash": task["hash"], "response": task["reference_answer"] + text,
        "tool_calls": [{"name": c["name"], "arguments": json.dumps(c["args"])} for c in task["reference_calls"]],
        "passed": error is None, "error": error, "check": {"tool_calls_correct": error is None},
        "prompt_tokens": 1000, "completion_tokens": 500, "price_in_per_m": 0.1, "price_out_per_m": 0.4,
        "ttft_s": 0.5, "gen_time_s": 5.0, "retries": 0, "finish_reason": "stop", "streamed": True,
    }


def _write_existing(path: Path, records: list[dict[str, Any]], terminator: str) -> None:
    """Write raw JSONL the way current main's writer does, independent of the code under test."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(r, ensure_ascii=False) + terminator for r in records)
    path.write_bytes(body.encode("utf-8"))


def _lf_records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line]


def _existing_suite(tmp_path: Path, suites: dict[str, Suite], text: str, terminator: str
                    ) -> tuple[ModelSpec, Path, list[dict[str, Any]]]:
    """All 20 tool_use tasks recorded once, plus an earlier API-error attempt and a blank line."""
    model = _gemma()
    tasks = suites["tool_use"].load_tasks()
    final = [_record(model, t, 0, text) for t in tasks]
    retried = _record(model, tasks[0], 0, text, error="API error: " + text)
    path = ResultStore(tmp_path).path(model, "tool_use")
    _write_existing(path, [retried, *final], terminator)
    with path.open("ab") as fh:
        fh.write(terminator.encode())
    return model, path, final


@pytest.mark.parametrize("text,terminator", CASES)
def test_existing_records_resume_without_duplicate_work(
    tmp_path: Path, suites: dict[str, Suite], text: str, terminator: str,
) -> None:
    model, path, final = _existing_suite(tmp_path, suites, text, terminator)
    loaded = ResultStore(tmp_path).load(model, "tool_use")
    assert loaded == {(r["task_id"], 0): r for r in final}
    before = path.read_bytes()
    assert bench.main(["run", "--dry-run", "--results-dir", str(tmp_path), "--runs", "1",
                       "--models", model.name, "--suites", "tool_use"]) == 0
    assert path.read_bytes() == before


@pytest.mark.parametrize("text,terminator", CASES)
def test_existing_records_score_with_platform_notes(
    tmp_path: Path, suites: dict[str, Suite], text: str, terminator: str,
) -> None:
    _existing_suite(tmp_path, suites, text, terminator)
    assert bench.main(["score", "--results-dir", str(tmp_path), "--runs", "1"]) == 0
    card, = json.loads((tmp_path / "scores.json").read_text())["cards"]
    assert card["sets"]["tool_use"]["runs"] == 20
    assert card["sets"]["tool_use"]["passed_runs"] == 20
    assert card["sets"]["tool_use"]["status"] == "ok"
    assert card["platform"]["retried_api_errors"] == 1


@pytest.mark.parametrize("text,terminator", CASES)
def test_existing_records_count_in_spend(
    tmp_path: Path, suites: dict[str, Suite], capsys: pytest.CaptureFixture[str], text: str, terminator: str,
) -> None:
    _existing_suite(tmp_path, suites, text, terminator)
    assert bench.main(["spend", "--results-dir", str(tmp_path)]) == 0
    # 21 attempts x (1000 in at $0.1/M + 500 out at $0.4/M)
    rows = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert ["gemma-4-26b-a4b", "21", "runs", "$0.0063"] in rows


@pytest.mark.parametrize("text,terminator", CASES)
def test_repeated_recheck_keeps_existing_records(
    tmp_path: Path, model: ModelSpec, suites: dict[str, Suite], capsys: pytest.CaptureFixture[str],
    text: str, terminator: str,
) -> None:
    task = suites["tool_use"].load_tasks()[0]
    superseded = dict(_record(model, task, 0, text), passed=False)
    newest = dict(superseded)
    error = _record(model, task, 1, text, error="API error: " + text)
    path = ResultStore(tmp_path).path(model, "tool_use")
    _write_existing(path, [superseded, newest, error], terminator)
    for _ in range(2):
        assert bench.main(["recheck", "--results-dir", str(tmp_path)]) == 0
        assert "Rechecked 2 runs" in capsys.readouterr().out
        rewritten = _lf_records(path)
        assert len(rewritten) == 3
        assert [r["passed"] for r in rewritten[:2]] == [True, True]
        assert [r["response"] for r in rewritten[:2]] == [task["reference_answer"] + text] * 2
        assert rewritten[2] == error
        assert ResultStore(tmp_path).load(model, "tool_use") == {(task["id"], 0): rewritten[1],
                                                                 (task["id"], 1): error}


@pytest.mark.parametrize("text", SEPARATORS)
def test_crash_tail_after_existing_unicode_record(
    tmp_path: Path, model: ModelSpec, suites: dict[str, Suite], text: str,
) -> None:
    tasks = suites["tool_use"].load_tasks()
    first = _record(model, tasks[0], 0, text)
    store = ResultStore(tmp_path)
    path = store.path(model, "tool_use")
    _write_existing(path, [first], "\n")
    with path.open("ab") as fh:
        fh.write(json.dumps(_record(model, tasks[1], 0, text), ensure_ascii=False)[:40].encode())
    assert store.load(model, "tool_use") == {(tasks[0]["id"], 0): first}
    second = _record(model, tasks[1], 0, text)
    store.append(model, "tool_use", second)
    assert store.load(model, "tool_use") == {(tasks[0]["id"], 0): first, (tasks[1]["id"], 0): second}
