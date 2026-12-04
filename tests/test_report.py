from pathlib import Path

from matplotlib.figure import Figure

from gmibench.report import write_charts


def test_metric_charts_distinguish_missing_values_from_zero(tmp_path, monkeypatch):
    charts = {}

    def record_chart(figure, path: Path, **kwargs):
        ax = figure.axes[0]
        charts[path.name] = (
            [tick.get_text() for tick in ax.get_xticklabels()],
            [bar.get_height() for bar in ax.patches],
            [label.get_text() for label in ax.texts],
        )

    monkeypatch.setattr(Figure, "savefig", record_chart)
    cards = [
        {"name": "missing", "overall": {"ttft_median_s": None, "consistency": None}},
        {"name": "zero", "overall": {"ttft_median_s": 0, "consistency": 0}},
        {"name": "measured", "overall": {"ttft_median_s": 0.8, "consistency": 75}},
    ]

    write_charts(cards, tmp_path)

    names = ["missing", "zero", "measured"]
    assert charts["ttft_by_model.png"] == (names, [0, 0.8], ["Not measured", "0.00", "0.80"])
    assert charts["consistency_by_model.png"] == (names, [0, 75], ["Not measured", "0", "75"])
