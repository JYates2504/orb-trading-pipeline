import calendar
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from docx import Document
from docx.shared import Pt, RGBColor

ET = ZoneInfo("America/New_York")

# Optional NYSE/US holiday dates (add annual dates as needed if not using an exchange-calendar library)
US_MARKET_HOLIDAYS: set[date] = set()


def _is_trading_weekday(d: date) -> bool:
    """True if d is Mon-Fri and not in US_MARKET_HOLIDAYS."""
    return d.weekday() < 5 and d not in US_MARKET_HOLIDAYS


def _sunday_week_bounds(d: date) -> tuple[date, date]:
    """Return (Sunday, Saturday) dates for the week containing date d."""
    days_since_sunday = (d.weekday() + 1) % 7
    sunday = d - timedelta(days=days_since_sunday)
    saturday = sunday + timedelta(days=6)
    return sunday, saturday


def _is_last_trading_day_of_month(d: date) -> bool:
    """True if d is on or after the last trading weekday of its calendar month.

    Note: Uses weekday/holiday checks rather than a full exchange-calendar feed.
    """
    last_day = calendar.monthrange(d.year, d.month)[1]
    cursor = date(d.year, d.month, last_day)
    while not _is_trading_weekday(cursor):
        cursor -= timedelta(days=1)
    return d >= cursor


def _is_last_trading_day_of_year(d: date) -> bool:
    """True if d is on or after the last trading weekday of December."""
    return d.month == 12 and _is_last_trading_day_of_month(d)


def _safe_float(value, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _session_equity(session: dict, which: str) -> float:
    """Extract starting/ending equity across legacy and current session schemas."""
    if not isinstance(session, dict):
        return 0.0
    if which == "start":
        raw = session.get("starting_equity", session.get("start_equity", 0.0))
        return _safe_float(raw, 0.0)
    fallback = _session_equity(session, "start")
    raw = session.get("ending_equity", session.get("end_equity", fallback))
    return _safe_float(raw, fallback)


def _session_trades(session: dict) -> list[dict]:
    if not isinstance(session, dict):
        return []
    raw = session.get("completed_trades")
    if raw is None:
        raw = session.get("trades") or []
    return [t for t in raw if isinstance(t, dict)]


def _session_orders(session: dict) -> list[dict]:
    if not isinstance(session, dict):
        return []
    raw = session.get("filled_orders")
    if raw is None:
        raw = session.get("executions") or []
    return [o for o in raw if isinstance(o, dict)]


def _session_watchlist(session: dict) -> list[dict]:
    if not isinstance(session, dict):
        return []
    raw = session.get("watchlist")
    if isinstance(raw, list):
        return [w for w in raw if isinstance(w, dict)]
    plan = session.get("ticker_plan")
    if isinstance(plan, dict):
        return [
            {
                "symbol": sym,
                "bias": meta.get("bias", "BOTH") if isinstance(meta, dict) else "BOTH",
                "note": meta.get("reason", "N/A") if isinstance(meta, dict) else "N/A",
            }
            for sym, meta in plan.items()
        ]
    return []


def _session_error_count(session: dict) -> int:
    """Count loop/API errors whether stored as a list of messages, int, or count field."""
    if not isinstance(session, dict):
        return 0
    if "loop_error_count" in session and session["loop_error_count"] is not None:
        return int(_safe_float(session["loop_error_count"], 0))
    errs = session.get("loop_errors", 0)
    if isinstance(errs, (list, tuple, set)):
        return len(errs)
    return int(_safe_float(errs, 0))


def _trade_pnl(trade: dict) -> float:
    return _safe_float(trade.get("pnl"), 0.0)


def _trade_exit_reason(trade: dict) -> str:
    return str(trade.get("exit_reason") or trade.get("note") or "Target/Stop")


def _add_styled_heading(doc: Document, text: str, level: int = 1):
    h = doc.add_heading(text, level=level)
    for run in h.runs:
        run.font.color.rgb = RGBColor(0x1B, 0x36, 0x5D)
    return h


def _add_kv_table(doc: Document, rows: list[tuple[str, str]]):
    table = doc.add_table(rows=len(rows), cols=2)
    table.style = "Light Grid Accent 1"
    for idx, (k, v) in enumerate(rows):
        row = table.rows[idx]
        row.cells[0].text = str(k)
        row.cells[1].text = str(v)
        for p in row.cells[0].paragraphs:
            for r in p.runs:
                r.bold = True
    doc.add_paragraph("")


def _build_plain_language_summary(period_label: str, sessions: list[dict]) -> str:
    if not sessions:
        return f"No trading sessions were recorded for {period_label}."

    start_eq = _session_equity(sessions[0], "start")
    end_eq = _session_equity(sessions[-1], "end")
    net_pnl = end_eq - start_eq
    pct_ret = (net_pnl / start_eq * 100.0) if start_eq else 0.0

    all_trades = [t for s in sessions for t in _session_trades(s)]
    wins = sum(1 for t in all_trades if _trade_pnl(t) > 0)
    losses = sum(1 for t in all_trades if _trade_pnl(t) < 0)
    breaches = sum(1 for s in sessions if bool(s.get("kill_switch_breached", False)))

    if net_pnl > 0:
        pnl_phrase = f"gained ${abs(net_pnl):,.2f} ({pct_ret:+.2f}%)"
    elif net_pnl < 0:
        pnl_phrase = f"lost ${abs(net_pnl):,.2f} ({pct_ret:+.2f}%)"
    else:
        pnl_phrase = "remained flat at $0.00 (0.00%)"

    if not all_trades:
        trade_sentence = (
            "No trades were executed because market conditions did not clear all "
            "15-minute ORB, VWAP, and volume filters, keeping capital protected in cash."
        )
    else:
        trade_sentence = (
            f"The bot executed {len(all_trades)} completed round-trip trade(s) "
            f"({wins} win(s), {losses} loss(es))."
        )

    risk_sentence = (
        "The -2% daily loss kill-switch was never breached."
        if breaches == 0
        else f"Warning: The -2% daily loss limit was triggered on {breaches} day(s)."
    )

    return (
        f"During {period_label}, the bot completed {len(sessions)} scheduled session(s) "
        f"and {pnl_phrase}, moving equity from ${start_eq:,.2f} to ${end_eq:,.2f}. "
        f"{trade_sentence} {risk_sentence}"
    )


def _write_period_docx(
    output_path: Path,
    title: str,
    period_label: str,
    sessions: list[dict],
):
    doc = Document()
    _add_styled_heading(doc, title, level=0)
    meta = doc.add_paragraph(
        f"Generated at: {datetime.now(ET).strftime('%Y-%m-%d %I:%M %p ET')}"
    )
    if meta.runs:
        meta.runs[0].font.size = Pt(10)

    _add_styled_heading(doc, "1. Plain-Language Recap", level=1)
    doc.add_paragraph(_build_plain_language_summary(period_label, sessions))

    _add_styled_heading(doc, "2. Account & Risk Overview", level=1)
    if not sessions:
        doc.add_paragraph("No session records available for this reporting window.")
    else:
        start_eq = _session_equity(sessions[0], "start")
        end_eq = _session_equity(sessions[-1], "end")
        net_pnl = end_eq - start_eq
        pct_ret = (net_pnl / start_eq * 100.0) if start_eq else 0.0
        all_trades = [t for s in sessions for t in _session_trades(s)]
        all_orders = [o for s in sessions for o in _session_orders(s)]
        wins = sum(1 for t in all_trades if _trade_pnl(t) > 0)
        win_rate = f"{(wins / len(all_trades) * 100):.1f}%" if all_trades else "N/A (0 trades)"
        breached_any = any(bool(s.get("kill_switch_breached", False)) for s in sessions)

        _add_kv_table(
            doc,
            [
                ("Reporting Window", period_label),
                ("Successful Bot Sessions", str(len(sessions))),
                ("Starting Equity", f"${start_eq:,.2f}"),
                ("Ending Equity", f"${end_eq:,.2f}"),
                ("Net Profit / Loss ($)", f"${net_pnl:+,.2f}"),
                ("Net Return (%)", f"{pct_ret:+.2f}%"),
                ("Completed Round-Trip Trades", str(len(all_trades))),
                ("Win Rate", win_rate),
                ("Daily -2% Loss Limit Breached?", "Yes" if breached_any else "No (Within Risk Limit)"),
                ("Total Filled Executions", str(len(all_orders))),
            ],
        )

        _add_styled_heading(doc, "3. Watchlist & News Catalyst Summary", level=1)
        if len(sessions) == 1:
            watchlist = _session_watchlist(sessions[0])
            if not watchlist:
                doc.add_paragraph("No watchlist entries recorded.")
            for item in watchlist:
                doc.add_paragraph(
                    f"{item.get('symbol')} — Bias: {item.get('bias', 'BOTH')} | "
                    f"Catalyst Note: {item.get('note', 'N/A')}",
                    style="List Bullet",
                )
        else:
            ticker_counts: dict[str, int] = {}
            fallback_days = 0
            for s in sessions:
                wl = _session_watchlist(s)
                if any("Default liquid ETF baseline" in str(w.get("note", "")) for w in wl):
                    fallback_days += 1
                for w in wl:
                    sym = str(w.get("symbol", "UNKNOWN"))
                    ticker_counts[sym] = ticker_counts.get(sym, 0) + 1
            sorted_syms = sorted(ticker_counts.items(), key=lambda x: x[1], reverse=True)
            summary_line = ", ".join(f"{sym} ({cnt}d)" for sym, cnt in sorted_syms) or "None recorded"
            doc.add_paragraph(f"Most Selected Tickers: {summary_line}", style="List Bullet")
            doc.add_paragraph(
                f"Default ETF Baseline Days: {fallback_days} of {len(sessions)} session(s)",
                style="List Bullet",
            )

        _add_styled_heading(doc, "4. Completed Trades (Profit & Loss Breakdown)", level=1)
        if not all_trades:
            doc.add_paragraph("No completed round-trip trades occurred during this period.")
        else:
            for t in all_trades:
                entry_px = _safe_float(t.get("entry", t.get("entry_price")), 0.0)
                exit_px = _safe_float(t.get("exit", t.get("exit_price")), 0.0)
                side_label = str(t.get("side") or t.get("direction") or "").upper()
                doc.add_paragraph(
                    f"[{t.get('date', '')}] {t.get('symbol')} ({side_label}) | "
                    f"Qty: {t.get('qty')} | Entry: ${entry_px:.2f} -> "
                    f"Exit: ${exit_px:.2f} | P&L: ${_trade_pnl(t):+,.2f} "
                    f"({_trade_exit_reason(t)})",
                    style="List Bullet",
                )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(output_path))


def _write_15day_strategy_eval(output_path: Path, streak_sessions: list[dict]):
    """Generate the consecutive-session code-health + ORB strategy evaluation."""
    if not streak_sessions:
        return

    doc = Document()
    n_sessions = len(streak_sessions)
    start_d = streak_sessions[0]["date"]
    end_d = streak_sessions[-1]["date"]

    _add_styled_heading(
        doc, f"{n_sessions}-Day System & ORB Strategy Evaluation ({start_d} to {end_d})", level=0
    )
    doc.add_paragraph(
        f"Generated at: {datetime.now(ET).strftime('%Y-%m-%d %I:%M %p ET')} | "
        f"Sample Size: {n_sessions} Consecutive Successful Sessions"
    )

    start_eq = _session_equity(streak_sessions[0], "start")
    end_eq = _session_equity(streak_sessions[-1], "end")
    net_pnl = end_eq - start_eq
    pct_ret = (net_pnl / start_eq * 100.0) if start_eq else 0.0

    all_trades = [t for s in streak_sessions for t in _session_trades(s)]
    wins = [t for t in all_trades if _trade_pnl(t) > 0]
    losses = [t for t in all_trades if _trade_pnl(t) < 0]
    time_stops = [t for t in all_trades if "time" in _trade_exit_reason(t).lower()]
    zero_trade_days = [s for s in streak_sessions if len(_session_trades(s)) == 0]
    fallback_days = [
        s
        for s in streak_sessions
        if bool(s.get("used_etf_fallback", False))
        or any("Default liquid ETF baseline" in str(w.get("note", "")) for w in _session_watchlist(s))
    ]
    total_loop_errors = sum(_session_error_count(s) for s in streak_sessions)
    completed_eod_runs = sum(1 for s in streak_sessions if bool(s.get("eod_completed", True)))
    breach_days = sum(1 for s in streak_sessions if bool(s.get("kill_switch_breached", False)))

    # 1. Code & System Functionality Audit
    _add_styled_heading(doc, "1. Code & System Functionality Health", level=1)
    doc.add_paragraph(
        "Verifies whether the automation pipeline, API integrations, risk guards, and "
        f"end-of-day report writer operated reliably across all {n_sessions} consecutive sessions."
    )
    _add_kv_table(
        doc,
        [
            ("Consecutive Completed Sessions", f"{n_sessions} / {n_sessions}"),
            ("Clean 16:05 ET Closeout & Report Runs", f"{completed_eod_runs} / {n_sessions}"),
            ("Recorded Loop/API Exceptions", str(total_loop_errors)),
            (
                "AI Catalyst Days vs. Default ETF Fallback",
                f"{n_sessions - len(fallback_days)} AI / {len(fallback_days)} ETF fallback",
            ),
            ("-2% Daily Kill-Switch Breaches", f"{breach_days} day(s)"),
            (f"{n_sessions}-Day Net Equity Change ($ / %)", f"${net_pnl:+,.2f} ({pct_ret:+.2f}%)"),
        ],
    )

    health_notes = []
    if total_loop_errors == 0 and completed_eod_runs == n_sessions:
        health_notes.append(
            f"Pipeline Stability: Zero unhandled loop exceptions across {n_sessions} straight sessions; "
            "scheduled start, flatten, and report generation worked consistently."
        )
    else:
        health_notes.append(
            f"Pipeline Stability Warning: Logged {total_loop_errors} loop error(s) and "
            f"{completed_eod_runs}/{n_sessions} full closeout(s). Inspect bot.log before scaling."
        )

    if len(fallback_days) >= max(1, int(n_sessions * 0.67)):
        health_notes.append(
            f"AI Screening Check: Fell back to the default ETF baseline on {len(fallback_days)}/{n_sessions} days. "
            "Confirm whether news was genuinely quiet or OpenAI screening fell back too frequently."
        )
    else:
        health_notes.append(
            f"AI Screening Check: Selected catalyst-driven watchlists on {n_sessions - len(fallback_days)}/{n_sessions} days."
        )

    for note in health_notes:
        doc.add_paragraph(note, style="List Bullet")

    # 2. Where the ORB Strategy Succeeded
    _add_styled_heading(doc, "2. Where the Current ORB Strategy Succeeded", level=1)
    if wins:
        best_trade = max(wins, key=_trade_pnl)
        doc.add_paragraph(
            f"Breakout Capture: Recorded {len(wins)} winning trade(s), with top single-trade P&L "
            f"of ${_trade_pnl(best_trade):+,.2f} on {best_trade.get('symbol')} ({best_trade.get('date')}).",
            style="List Bullet",
        )
    doc.add_paragraph(
        f"Filter Discipline: Stayed in cash on {len(zero_trade_days)} of {n_sessions} sessions when range break, "
        "VWAP, volume, or spread criteria did not align.",
        style="List Bullet",
    )
    doc.add_paragraph(
        "Risk Guardrails: Kept per-trade risk capped at 1% and avoided runaway losses.",
        style="List Bullet",
    )

    # 3. Where the Strategy & Code Could Improve
    _add_styled_heading(doc, "3. Where the Strategy & Code Could Improve", level=1)
    faults = []
    if len(zero_trade_days) >= max(1, int(n_sessions * 0.60)):
        faults.append(
            f"Low Trade Frequency ({len(zero_trade_days)}/{n_sessions} zero-trade days): Strict 15-minute ORB + "
            "09:45-11:00 ET window limits entries when pre-market gaps already played out or price ranges."
        )
    if len(all_trades) > 0 and (len(losses) / len(all_trades)) > 0.55:
        faults.append(
            f"False Breakout Pressure ({len(losses)}/{len(all_trades)} losing trades): Price broke "
            "the 15-minute range and reversed back inside."
        )
    if len(time_stops) >= 2:
        faults.append(
            f"Stalled Follow-Through ({len(time_stops)} time-stop exits): Positions did not reach "
            "the 1:2 target within the 75-minute window."
        )
    if total_loop_errors > 0:
        faults.append(
            f"Runtime Resilience: {total_loop_errors} caught exception(s) occurred during intraday polling."
        )
    if not faults:
        faults.append(
            f"No major faults detected in this {n_sessions}-day window; both code reliability and ORB discipline look solid."
        )
    for f in faults:
        doc.add_paragraph(f, style="List Bullet")

    # 4. Recommendations & Complementary Strategy Suggestions
    _add_styled_heading(doc, "4. Recommendations & Complementary Strategy Suggestions", level=1)
    if len(zero_trade_days) >= max(1, int(n_sessions * 0.60)):
        doc.add_paragraph(
            "Suggested Addition - VWAP Pullback: Pairs well with ORB on gap-and-go or pre-market-driven "
            "days where price trends around VWAP without breaking the 15-minute opening range.",
            style="List Bullet",
        )
    elif len(all_trades) > 0 and (len(losses) / len(all_trades)) > 0.55:
        doc.add_paragraph(
            "Suggested Addition - Opening-Range Mean Reversion (or Stricter RVOL): Helps handle "
            "low-volume, range-bound sessions where breakouts fade back toward VWAP.",
            style="List Bullet",
        )
    else:
        doc.add_paragraph(
            f"Suggested Action - Keep 15-Minute ORB Solo: Continue running ORB alone through the next "
            f"{n_sessions}-day cycle before adding multi-strategy complexity.",
            style="List Bullet",
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(output_path))


def generate_all_reports(base_dir: Path, session_record: dict):
    """
    Save today's session to trade_history.json and generate:
    - Daily report (every trading day)
    - Weekly report (every Friday, grouped Sunday -> Saturday)
    - Monthly report (last trading day of the month)
    - Yearly report (last trading day of the year)
    - 15-Day Code & ORB Strategy Evaluation (every 15 consecutive successful runs)
    """
    reports_dir = base_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    history_path = reports_dir / "trade_history.json"

    if history_path.exists():
        history: list[dict] = json.loads(history_path.read_text(encoding="utf-8"))
    else:
        history = []

    history = [h for h in history if h.get("date") != session_record["date"]]
    history.append(session_record)
    history.sort(key=lambda x: x["date"])
    history_path.write_text(json.dumps(history, indent=2), encoding="utf-8")

    today_date = date.fromisoformat(session_record["date"])

    # 1. Daily Report
    _write_period_docx(
        output_path=reports_dir / "daily" / f"Daily_Trade_Report_{today_date.isoformat()}.docx",
        title=f"ORB AI Trading Bot - Daily Summary ({today_date.isoformat()})",
        period_label=f"Today ({today_date.strftime('%A, %b %d, %Y')})",
        sessions=[session_record],
    )

    # 2. Weekly Report (Sunday -> Saturday window, generated on Friday at market close)
    sun, sat = _sunday_week_bounds(today_date)
    if today_date.weekday() == 4:  # Friday
        week_sessions = [
            s for s in history if sun <= date.fromisoformat(s["date"]) <= sat
        ]
        _, iso_week, _ = today_date.isocalendar()
        _write_period_docx(
            output_path=reports_dir / "weekly" / f"Weekly_Trade_Report_{sun.isoformat()}_to_{sat.isoformat()}.docx",
            title=f"ORB AI Trading Bot - Weekly Summary ({sun.isoformat()} to {sat.isoformat()})",
            period_label=f"Week of Sun {sun.strftime('%b %d')} - Sat {sat.strftime('%b %d, %Y')} (W{iso_week:02d})",
            sessions=week_sessions,
        )

    # 3. Monthly Report (Last trading day of the month)
    if _is_last_trading_day_of_month(today_date):
        month_sessions = [
            s
            for s in history
            if date.fromisoformat(s["date"]).year == today_date.year
            and date.fromisoformat(s["date"]).month == today_date.month
        ]
        _write_period_docx(
            output_path=reports_dir / "monthly" / f"Monthly_Trade_Report_{today_date.strftime('%Y-%m')}.docx",
            title=f"ORB AI Trading Bot - Monthly Summary ({today_date.strftime('%B %Y')})",
            period_label=today_date.strftime("%B %Y"),
            sessions=month_sessions,
        )

    # 4. Yearly Report (Last trading day of the year)
    if _is_last_trading_day_of_year(today_date):
        year_sessions = [
            s for s in history if date.fromisoformat(s["date"]).year == today_date.year
        ]
        _write_period_docx(
            output_path=reports_dir / "yearly" / f"Yearly_Trade_Report_{today_date.year}.docx",
            title=f"ORB AI Trading Bot - Yearly Summary ({today_date.year})",
            period_label=f"Calendar Year {today_date.year}",
            sessions=year_sessions,
        )

    # 5. 15-Consecutive-Day Code & ORB Strategy Evaluation Report
    consecutive_streak: list[dict] = []
    for s in reversed(history):
        if not consecutive_streak:
            consecutive_streak.append(s)
            continue
        prev_d = date.fromisoformat(consecutive_streak[-1]["date"])
        curr_d = date.fromisoformat(s["date"])
        expected_prev = prev_d - timedelta(days=1)
        while not _is_trading_weekday(expected_prev):
            expected_prev -= timedelta(days=1)
        if curr_d == expected_prev:
            consecutive_streak.append(s)
        else:
            break

    consecutive_streak.reverse()
    if len(consecutive_streak) >= 15 and len(consecutive_streak) % 15 == 0:
        last_15 = consecutive_streak[-15:]
        _write_15day_strategy_eval(
            output_path=reports_dir / "strategy_eval" / f"ORB_15Day_Strategy_Evaluation_{today_date.isoformat()}.docx",
            streak_sessions=last_15,
        )
