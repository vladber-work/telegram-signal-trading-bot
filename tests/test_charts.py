"""Tests for the equity curves. All numbers are made up."""
import sys
from datetime import datetime, timedelta

import pytest

import charts
import report

PNG = b"\x89PNG"


@pytest.mark.parametrize("results, expected", [
    ([], 0), ([1, 2, 3], 0), ([-1, -1], 2), ([3, -1, -1, 5, -4], 4), ([5, -2, 1, -3, 10], 4),
])
def test_max_drawdown(results, expected):
    assert charts.max_drawdown(results) == pytest.approx(expected)


def test_relative_results_hide_amounts():
    results = charts.relative_results([(90.0, 10.0), (-130.0, 30.0)])     # (after fees, fees)
    assert results["Before fees"] == pytest.approx([250.0, -250.0])
    assert results["After fees"] == pytest.approx([225.0, -325.0])
    scaled = charts.relative_results([(9.0, 1.0), (-13.0, 3.0)])          # a 10x smaller account
    assert scaled == {k: pytest.approx(v) for k, v in results.items()}


def test_picture_from_a_report_workbook(tmp_path, monkeypatch, capsys):
    start = datetime(2026, 1, 5)
    closings = [{"time": start + timedelta(hours=h), "symbol": f"S{h}", "qty": 1.0, "entry": 1.0, "exit": 1.0,
                 "pnl": pnl, "fees": 1.0, "kind": report.KIND_TP, "order_type": "Limit", "exec_type": "Trade"}
                for h, pnl in [(3, -4.0), (1, 2.0), (2, 1.0)]]
    workbook = tmp_path / "statistics.xlsx"
    report.build_workbook(closings, report.group_positions(closings), 30).save(workbook)
    assert charts.load_positions(str(workbook)) == [(2.0, 1.0), (1.0, 1.0), (-4.0, 1.0)]   # by time

    image = tmp_path / "docs" / "results.png"
    monkeypatch.setattr(sys, "argv", ["charts.py", str(workbook), str(image)])
    charts.main()
    assert image.read_bytes().startswith(PNG)
    assert "After fees: 3 positions, total -33%, max drawdown 133%" in capsys.readouterr().out


def test_too_many_lines_are_refused(tmp_path):
    with pytest.raises(ValueError):
        charts.equity_chart(str(tmp_path / "x.png"), {str(i): [1.0] for i in range(7)}, "t", "y", "x")
