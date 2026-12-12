"""
Profit and loss statistics in Excel, based on the exchange's own data (Bybit, Closed P&L).

A standalone script: it does not control trading, places no orders, is not connected to the bot and
can run at the same time (in another terminal window). The data comes from
the exchange, not from channel messages, so it includes liquidations, stop-loss
closes and positions closed manually.

Usage:
    python report.py                 # export the last 30 days once
    python report.py --days 90       # the last 90 days
    python report.py --since "2026-10-06 21:25"   # only trades after this moment
                                     # (e.g. since the bot was started; local time)
    python report.py --watch 15      # refresh the file every 15 minutes (Ctrl+C to stop)

Output: statistics.xlsx next to the script. If the file is open in Excel, Windows does not allow
overwriting it: in --watch mode the script simply skips that cycle, in normal mode it
saves a copy with a timestamp in its name.

The API key needs the same permissions as the bot (Contract: Positions gives read access to Closed P&L).
"""
import argparse
import logging
import os
import sys
import time
from collections import defaultdict
from datetime import datetime

import ccxt
from dotenv import load_dotenv
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from config import ConfigError, get_bool

logger = logging.getLogger("report")

WINDOW_MS = 7 * 24 * 3600 * 1000  # Bybit returns Closed P&L in windows of at most 7 days

KIND_TP = "Take-profit (limit)"
KIND_MARKET = "Market (stop / opposite signal)"
KIND_LIQ = "Liquidation"

# ------------------------------------------------------------------ exchange data


def make_exchange(api_key: str, api_secret: str, testnet: bool):
    exchange = ccxt.bybit({
        "apiKey": api_key,
        "secret": api_secret,
        "options": {"defaultType": "swap", "adjustForTimeDifference": True, "recvWindow": 10000},
    })
    if testnet:
        exchange.set_sandbox_mode(True)
    exchange.load_time_difference()
    return exchange


def _closed_pnl_request(exchange, params: dict) -> dict:
    """GET /v5/position/closed-pnl. First the "native" ccxt method name; if this version does
    not have it, a generic request to the endpoint path."""
    method = getattr(exchange, "private_get_v5_position_closed_pnl", None)
    if method is not None:
        return method(params)
    return exchange.request("v5/position/closed-pnl", "private", "GET", params)


def fetch_closed_pnl(exchange, days: int) -> list[dict]:
    """All Closed P&L records for the last `days` days (7-day windows, pages of 100)."""
    now_ms = int(time.time() * 1000)
    start_all = now_ms - days * 86400 * 1000
    rows: list[dict] = []
    seen = set()
    end = now_ms
    while end > start_all:
        start = max(start_all, end - WINDOW_MS + 1)
        cursor = None
        while True:
            params = {"category": "linear", "limit": 100, "startTime": start, "endTime": end}
            if cursor:
                params["cursor"] = cursor
            result = (_closed_pnl_request(exchange, params) or {}).get("result") or {}
            for raw in result.get("list") or []:
                key = (raw.get("orderId"), raw.get("updatedTime"), raw.get("closedSize"))
                if key not in seen:
                    seen.add(key)
                    rows.append(raw)
            cursor = result.get("nextPageCursor")
            if not cursor:
                break
        end = start - 1
    return rows


# ------------------------------------------------------------------ data processing


def _f(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def parse_closings(raw_rows: list[dict]) -> list[dict]:
    """One Bybit record = one close (partial or full), sorted by time."""
    closings = []
    for raw in raw_rows:
        ts_ms = int(_f(raw.get("updatedTime") or raw.get("createdTime")))
        when = datetime.fromtimestamp(ts_ms / 1000)
        if raw.get("execType") == "BustTrade":
            kind = KIND_LIQ
        elif raw.get("orderType") == "Limit":
            kind = KIND_TP
        else:
            kind = KIND_MARKET
        closings.append({
            "time": when,
            "symbol": raw.get("symbol", ""),
            "qty": _f(raw.get("closedSize") or raw.get("qty")),
            "entry": _f(raw.get("avgEntryPrice")),
            "exit": _f(raw.get("avgExitPrice")),
            "pnl": _f(raw.get("closedPnl")),
            "fees": _f(raw.get("openFee")) + _f(raw.get("closeFee")),
            "kind": kind,
            "order_type": raw.get("orderType", ""),
            "exec_type": raw.get("execType", ""),
        })
    closings.sort(key=lambda c: c["time"])
    return closings


def group_positions(closings: list[dict]) -> list[dict]:
    """Merges partial closes of one position (coin + entry price) into one row."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for c in closings:
        groups[(c["symbol"], round(c["entry"], 10))].append(c)

    positions = []
    for (symbol, entry), items in groups.items():
        items.sort(key=lambda c: c["time"])
        tp_n = 0
        path = []
        for c in items:
            if c["kind"] == KIND_TP:
                tp_n += 1
                path.append(f"TP{tp_n}")
            elif c["kind"] == KIND_LIQ:
                path.append("Liquidation")
            else:
                path.append("Market")
        positions.append({
            "symbol": symbol,
            "first": items[0]["time"],
            "last": items[-1]["time"],
            "n": len(items),
            "entry": entry,
            "qty": sum(c["qty"] for c in items),
            "pnl": sum(c["pnl"] for c in items),
            "fees": sum(c["fees"] for c in items),
            "path": " > ".join(path),
        })
    positions.sort(key=lambda p: p["last"])
    return positions


# ------------------------------------------------------------------ Excel

FONT = "Arial"
f_base = Font(name=FONT, size=10)
f_bold = Font(name=FONT, size=10, bold=True)
f_title = Font(name=FONT, size=13, bold=True)
f_head = Font(name=FONT, size=10, bold=True, color="FFFFFF")
f_note = Font(name=FONT, size=9, italic=True, color="555555")
fill_head = PatternFill("solid", fgColor="1F3864")
fill_sec = PatternFill("solid", fgColor="D9E1F2")
thin = Side(style="thin", color="BFBFBF")
border = Border(left=thin, right=thin, top=thin, bottom=thin)
wrap = Alignment(wrap_text=True, vertical="top")
center = Alignment(horizontal="center", vertical="top", wrap_text=True)
PNL_FMT = "#,##0.00;[Red]-#,##0.00;0.00"
DT_FMT = "yyyy-mm-dd hh:mm"


def _header(ws, row, labels):
    for i, text in enumerate(labels, start=1):
        c = ws.cell(row=row, column=i, value=text)
        c.font, c.fill, c.alignment, c.border = f_head, fill_head, center, border


def _put(ws, row, col, value, fmt=None, bold=False, align=None):
    c = ws.cell(row=row, column=col, value=value)
    c.font = f_bold if bold else f_base
    c.border = border
    if fmt:
        c.number_format = fmt
    c.alignment = align or Alignment(vertical="top", wrap_text=True)
    return c


def build_workbook(closings: list[dict], positions: list[dict], days: int,
                   since: datetime | None = None) -> Workbook:
    wb = Workbook()
    ws_sum = wb.active
    ws_sum.title = "Summary"
    ws_pos = wb.create_sheet("Positions")
    ws_cl = wb.create_sheet("Closes")

    # ---------------- Positions
    ws_pos["A1"] = "Closed positions (partial closes of one position are merged)"
    ws_pos["A1"].font = f_title
    ws_pos["A2"] = ("Position = one coin and one entry price. Result = Closed P&L from Bybit, "
                    "summed over all closes of the position.")
    ws_pos["A2"].font = f_note
    _header(ws_pos, 4, ["Coin", "First close", "Last close", "Closes",
                        "Entry price", "Size closed", "Result, USDT", "Fees, USDT",
                        "Outcome", "How it closed"])
    r = 5
    for p in positions:
        _put(ws_pos, r, 1, p["symbol"])
        _put(ws_pos, r, 2, p["first"], DT_FMT)
        _put(ws_pos, r, 3, p["last"], DT_FMT)
        _put(ws_pos, r, 4, p["n"], "0")
        _put(ws_pos, r, 5, p["entry"], "0.########")
        _put(ws_pos, r, 6, p["qty"], "0.########")
        _put(ws_pos, r, 7, p["pnl"], PNL_FMT)
        _put(ws_pos, r, 8, p["fees"], "#,##0.0000")
        _put(ws_pos, r, 9, f'=IF(G{r}>0,"Profit",IF(G{r}<0,"Loss","Zero"))')
        _put(ws_pos, r, 10, p["path"])
        r += 1
    pos_last = max(5, r - 1)
    for col, w in zip("ABCDEFGHIJ", (14, 17, 17, 10, 14, 14, 16, 15, 11, 38), strict=True):
        ws_pos.column_dimensions[col].width = w
    ws_pos.freeze_panes = "A5"

    # ---------------- Closes
    ws_cl["A1"] = "All closes (one row = one closing order)"
    ws_cl["A1"].font = f_title
    _header(ws_cl, 4, ["Time", "Coin", "Size", "Entry price", "Exit price",
                       "Result, USDT", "Fees, USDT", "Close type",
                       "Order type (Bybit)", "execType (Bybit)", "Date"])
    r = 5
    for c in closings:
        _put(ws_cl, r, 1, c["time"], DT_FMT)
        _put(ws_cl, r, 2, c["symbol"])
        _put(ws_cl, r, 3, c["qty"], "0.########")
        _put(ws_cl, r, 4, c["entry"], "0.########")
        _put(ws_cl, r, 5, c["exit"], "0.########")
        _put(ws_cl, r, 6, c["pnl"], PNL_FMT)
        _put(ws_cl, r, 7, c["fees"], "#,##0.0000")
        _put(ws_cl, r, 8, c["kind"])
        _put(ws_cl, r, 9, c["order_type"])
        _put(ws_cl, r, 10, c["exec_type"])
        _put(ws_cl, r, 11, c["time"].date(), "yyyy-mm-dd")
        r += 1
    cl_last = max(5, r - 1)
    for col, w in zip("ABCDEFGHIJK", (17, 14, 14, 14, 14, 16, 15, 32, 17, 16, 12), strict=True):
        ws_cl.column_dimensions[col].width = w
    ws_cl.freeze_panes = "A5"

    # ---------------- Summary
    G = f"'Positions'!$G$5:$G${pos_last}"
    H = f"'Positions'!$H$5:$H${pos_last}"
    A = f"'Positions'!$A$5:$A${pos_last}"

    ws_sum["A1"] = "Profit and loss statistics"
    ws_sum["A1"].font = f_title
    period = (f"only closes since {since:%Y-%m-%d %H:%M}" if since
              else f"last {days} days (everything on the account, including trades not made by the bot)")
    ws_sum["A2"] = f"Updated: {datetime.now():%Y-%m-%d %H:%M}. Period: {period}."
    ws_sum["A2"].font = f_note

    _header(ws_sum, 4, ["Metric", "Value", "Note"])
    metrics = [
        ("Positions closed", f"=COUNT({G})", "0", "Positions with at least one close"),
        ("Profitable", f'=COUNTIF({G},">0")', "0", ""),
        ("Losing", f'=COUNTIF({G},"<0")', "0", ""),
        ("Win rate", "=IFERROR(B6/B5,0)", "0.0%", "Profitable / all closed positions"),
        ("Total result, USDT", f"=SUM({G})", PNL_FMT, "Closed P&L from Bybit"),
        ("Fees, USDT", f"=SUM({H})", "#,##0.00", "Open + close, as reported by Bybit"),
        ("Average profit, USDT", f'=IFERROR(AVERAGEIF({G},">0"),0)', PNL_FMT, "Over profitable positions"),
        ("Average loss, USDT", f'=IFERROR(AVERAGEIF({G},"<0"),0)', PNL_FMT, "Over losing positions"),
        ("Profit factor (gross profit / gross loss)",
         f'=IFERROR(SUMIF({G},">0")/ABS(SUMIF({G},"<0")),"no losses")', "0.00",
         "Above 1 means profits exceed losses"),
        ("Best position, USDT", f"=IFERROR(MAX({G}),0)", PNL_FMT, ""),
        ("Worst position, USDT", f"=IFERROR(MIN({G}),0)", PNL_FMT, ""),
    ]
    r = 5
    for label, formula, fmt, note in metrics:
        _put(ws_sum, r, 1, label, bold=True)
        _put(ws_sum, r, 2, formula, fmt, align=Alignment(horizontal="right", vertical="top"))
        n = _put(ws_sum, r, 3, note)
        n.font = f_note
        r += 1

    # by close type
    r += 1
    ws_sum.cell(row=r, column=1, value="By close type").font = f_bold
    r += 1
    _header(ws_sum, r, ["Close type", "Closes", "Result, USDT"])
    r += 1
    K = f"'Closes'!$H$5:$H${cl_last}"
    F = f"'Closes'!$F$5:$F${cl_last}"
    for kind in (KIND_TP, KIND_MARKET, KIND_LIQ):
        _put(ws_sum, r, 1, kind)
        _put(ws_sum, r, 2, f'=COUNTIF({K},A{r})', "0")
        _put(ws_sum, r, 3, f'=SUMIF({K},A{r},{F})', PNL_FMT)
        r += 1

    # by coin
    r += 1
    ws_sum.cell(row=r, column=1, value="By coin").font = f_bold
    r += 1
    _header(ws_sum, r, ["Coin", "Positions", "Result, USDT"])
    r += 1
    by_coin: dict[str, float] = defaultdict(float)
    for p in positions:
        by_coin[p["symbol"]] += p["pnl"]
    for sym, _ in sorted(by_coin.items(), key=lambda kv: kv[1], reverse=True):
        _put(ws_sum, r, 1, sym)
        _put(ws_sum, r, 2, f'=COUNTIF({A},A{r})', "0")
        _put(ws_sum, r, 3, f'=SUMIF({A},A{r},{G})', PNL_FMT)
        r += 1

    # by day
    r += 1
    ws_sum.cell(row=r, column=1, value="By day (by close date)").font = f_bold
    r += 1
    _header(ws_sum, r, ["Date", "Closes", "Result, USDT"])
    r += 1
    D = f"'Closes'!$K$5:$K${cl_last}"
    days_seen = sorted({c["time"].date() for c in closings})
    for d in days_seen:
        _put(ws_sum, r, 1, d, "yyyy-mm-dd", align=Alignment(horizontal="left", vertical="top"))
        _put(ws_sum, r, 2, f'=COUNTIF({D},A{r})', "0")
        _put(ws_sum, r, 3, f'=SUMIF({D},A{r},{F})', PNL_FMT)
        r += 1

    # notes
    r += 1
    notes = [
        "Data source: the exchange's own Closed P&L (Bybit), not channel messages.",
        "Not included: unrealized result of positions that are still open.",
        "The close type is derived from Bybit data: a limit order counts as a take-profit, "
        "a market order as a stop or the bot's opposite-signal close (they cannot be told apart from this data).",
        "Check on the first run: compare a few rows with the Closed P&L section in the Bybit app "
        "to see whether fees are included in the final figure.",
        "The file is recreated on every export, do not edit it by hand: edits will be lost.",
    ]
    for text in notes:
        c = ws_sum.cell(row=r, column=1, value=text)
        c.font = f_note
        c.alignment = wrap
        ws_sum.merge_cells(start_row=r, start_column=1, end_row=r, end_column=3)
        ws_sum.row_dimensions[r].height = 28
        r += 1

    for col, w in zip("ABC", (38, 18, 48), strict=True):
        ws_sum.column_dimensions[col].width = w

    for sheet in wb.worksheets:
        sheet.sheet_view.showGridLines = False
    return wb


def save_workbook(wb: Workbook, path: str, allow_copy: bool) -> str | None:
    """Saves the file. If it is open in Excel (Windows locks it for writing):
    in normal mode writes a timestamped copy, in --watch mode skips the cycle."""
    try:
        wb.save(path)
        return path
    except PermissionError:
        if not allow_copy:
            logger.warning("File %s is open in Excel: skipping this update, will retry next time. "
                           "Close it if you want fresh data.", path)
            return None
        base, ext = os.path.splitext(path)
        alt = f"{base}_{datetime.now():%Y%m%d_%H%M%S}{ext}"
        wb.save(alt)
        logger.warning("File %s is open in Excel: saved a copy: %s", path, alt)
        return alt


def filter_since(closings: list[dict], since: datetime | None) -> list[dict]:
    """Keeps only closes not earlier than `since` (local time)."""
    if since is None:
        return closings
    return [c for c in closings if c["time"] >= since]


def run_once(exchange, days: int, out: str, allow_copy: bool, since: datetime | None = None) -> None:
    raw = fetch_closed_pnl(exchange, days)
    closings = filter_since(parse_closings(raw), since)
    positions = group_positions(closings)
    wb = build_workbook(closings, positions, days, since)
    saved = save_workbook(wb, out, allow_copy)
    total = sum(p["pnl"] for p in positions)
    if saved:
        logger.info("Done: %d closes, %d positions, total result %.2f USDT. File: %s",
                    len(closings), len(positions), total, os.path.abspath(saved))


def main() -> None:
    parser = argparse.ArgumentParser(description="Profit/loss statistics from Bybit Closed P&L to Excel")
    parser.add_argument("--days", type=int, default=30, help="how many recent days (default 30)")
    parser.add_argument("--since", default=None, metavar="DATE",
                        help='only count closes after this moment, e.g. "2026-10-06 21:25" '
                             "(local computer time); useful to cut off trades made before the bot was started")
    parser.add_argument("--out", default="statistics.xlsx", help="output file name")
    parser.add_argument("--watch", type=int, default=0, metavar="MINUTES",
                        help="refresh the file every N minutes (0 = export once)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    since = None
    if args.since:
        try:
            since = datetime.fromisoformat(args.since)
        except ValueError:
            sys.exit('Could not parse the --since date. Format: "2026-10-06 21:25" or "2026-10-06".')

    load_dotenv()
    key, secret = os.getenv("BYBIT_API_KEY", ""), os.getenv("BYBIT_API_SECRET", "")
    try:
        testnet = get_bool("BYBIT_TESTNET", True)
    except ConfigError as e:
        sys.exit(f"Configuration error: {e}")
    if not key or not secret:
        sys.exit("BYBIT_API_KEY / BYBIT_API_SECRET are not set in .env.")

    logger.info("Exchange: %s, period: %d days%s", "TESTNET" if testnet else "MAINNET", args.days,
                f", only after {since:%Y-%m-%d %H:%M}" if since else "")
    exchange = make_exchange(key, secret, testnet)

    if args.watch <= 0:
        run_once(exchange, args.days, args.out, allow_copy=True, since=since)
        return

    logger.info("Watch mode: refreshing every %d min. Press Ctrl+C to stop.", args.watch)
    while True:
        try:
            run_once(exchange, args.days, args.out, allow_copy=False, since=since)
        except ccxt.BaseError as e:
            logger.warning("Could not get data from the exchange: %s. Will retry next time.", e)
        time.sleep(args.watch * 60)


if __name__ == "__main__":
    main()
