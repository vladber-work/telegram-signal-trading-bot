"""
Equity curves as PNG images. Needs matplotlib (requirements-dev.txt); the bot itself does not.

As a script it draws the README picture from the Excel file made by report.py:

    python charts.py statistics.xlsx docs/results.png

The picture contains no amounts of money: everything is shown relative to the fees paid.
"""
import argparse
import os
from itertools import accumulate

# Distinguishable with color blindness, in this fixed order.
COLORS = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17")
INK, MUTED, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"


def max_drawdown(results: list[float]) -> float:
    """Largest drop of the running total from its highest point (which is at least 0, the start)."""
    peak = worst = 0.0
    for total in accumulate(results):
        peak = max(peak, total)
        worst = max(worst, peak - total)
    return worst


def equity_chart(path: str, results: dict[str, list[float]], title: str, ylabel: str, xlabel: str,
                 end_format: str = "{:+.1f}") -> None:
    """One line per entry of `results`: the running total of its values."""
    if len(results) > len(COLORS):
        raise ValueError(f"at most {len(COLORS)} lines fit into one chart")
    from matplotlib.figure import Figure  # not pyplot: no window system is needed

    fig = Figure(figsize=(9, 4.6), dpi=150, facecolor="white", layout="constrained")
    ax = fig.subplots()
    for color, (label, values) in zip(COLORS, results.items(), strict=False):
        curve = [0.0, *accumulate(values)]
        ax.plot(range(len(curve)), curve, color=color, linewidth=2, label=label)
        ax.plot(len(curve) - 1, curve[-1], "o", color=color, markersize=6)
        if len(results) <= 2:  # more end labels would overlap
            ax.annotate(end_format.format(curve[-1]), (len(curve) - 1, curve[-1]), xytext=(8, 0),
                        textcoords="offset points", va="center", color=INK, fontsize=10)

    ax.axhline(0, color=AXIS, linewidth=1, zorder=0)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(AXIS)
    ax.tick_params(colors=MUTED, length=0)
    ax.set_xlabel(xlabel, color=MUTED)
    ax.set_ylabel(ylabel, color=MUTED)
    ax.set_title(title, loc="left", color=INK, fontsize=12, fontweight="bold", pad=12)
    if len(results) <= 2:
        ax.legend(frameon=False, labelcolor=INK, loc="best")
        ax.margins(x=0.07)
    else:  # a long legend would cover the lines
        ax.legend(frameon=False, labelcolor=INK, loc="upper left", bbox_to_anchor=(1, 1))

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fig.savefig(path, metadata={"Software": None})


def load_positions(workbook_path: str) -> list[tuple[float, float]]:
    """(result after fees, fees) of every position in the report, by time of the last close."""
    from openpyxl import load_workbook
    workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        # Sheet 2 is "Positions": last close in column 3, result in 7, fees in 8.
        rows = [r for r in workbook.worksheets[1].iter_rows(min_row=5, values_only=True)
                if isinstance(r[6], (int, float))]
    finally:
        workbook.close()
    rows.sort(key=lambda r: r[2])
    return [(r[6], r[7]) for r in rows]


def relative_results(positions: list[tuple[float, float]]) -> dict[str, list[float]]:
    """Results before and after fees, in % of all fees paid. Bybit's Closed P&L already
    includes the fees, so they are added back for the "before" curve."""
    total_fees = sum(fees for _, fees in positions)
    return {
        "Before fees": [(result + fees) / total_fees * 100 for result, fees in positions],
        "After fees": [result / total_fees * 100 for result, _ in positions],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Equity curve before and after fees, without amounts")
    parser.add_argument("workbook", help="Excel file made by report.py")
    parser.add_argument("image", help="PNG file to write")
    args = parser.parse_args()
    results = relative_results(load_positions(args.workbook))
    equity_chart(args.image, results, "Live trading: close to zero before fees, a loss after them",
                 "Running total, % of all fees paid", "Closed positions", "{:+.0f}%")
    for label, values in results.items():
        print(f"{label}: {len(values)} positions, total {sum(values):+.0f}%, "
              f"max drawdown {max_drawdown(values):.0f}% of all fees paid")


if __name__ == "__main__":
    main()
