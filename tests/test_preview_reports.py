import json
import shlex

import bench


def test_development_report_keeps_released_artifacts_intact(tmp_path, capsys):
    results = tmp_path / "benchmark results"
    args = ["--dry-run", "--results-dir", str(results), "--standard", "dev", "--runs", "1"]
    assert bench.main(["run", *args, "--models", "gemma-4-26b-a4b", "--suites", "tool_use"]) == 0
    capsys.readouterr()

    released = ["scores.json", "summary.md", "charts/ttft_by_model.png"]
    for name in released:
        path = results / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"released artifact")

    assert bench.main(["score", *args]) == 0
    stdout = capsys.readouterr().out
    assert bench.main(["report", *args]) == 0

    for name in released:
        assert (results / name).read_bytes() == b"released artifact"
        assert (results / "dev" / name).is_file()
    scores = json.loads((results / "dev" / "scores.json").read_text())
    assert scores["standard"] == "dev"
    assert scores["cards"][0]["name"] == "gemma-4-26b-a4b"
    assert shlex.split(stdout.rsplit("Next: ", 1)[1]) == ["python", "bench.py", "report", *args]
