import argparse
import json
import math
import os
import time
from datetime import datetime, timedelta, time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from openai import OpenAI

from alpaca.data.enums import DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.historical.news import NewsClient
from alpaca.data.requests import NewsRequest, StockBarsRequest, StockLatestQuoteRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderClass, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (
    GetOrdersRequest,
    MarketOrderRequest,
    StopLossRequest,
    TakeProfitRequest,
)
from report_manager import generate_all_reports

load_dotenv(override=True)

ET = ZoneInfo("America/New_York")
BASE_DIR = Path(__file__).resolve().parent
REPORTS_DIR = BASE_DIR / "reports"

DEFAULT_FALLBACK_TICKERS = ["QQQ", "SMH", "SPY"]

# Curated Index ETFs + Tech Leaders
MASTER_POOL = [
    "SPY", "QQQ", "SMH", "IWM",
    "NVDA", "TSLA", "AMD", "PLTR", "META", "AMZN", "AAPL", "MSFT",
]

MAX_ACTIVE_TICKERS = 3
MAX_OPEN_POSITIONS = 2
RISK_PER_TRADE = 0.01               # 1% of account equity per trade
DAILY_LOSS_LIMIT = -0.02            # -2% daily kill-switch
REWARD_MULTIPLE = 2.0               # 1:2 risk-to-reward target
MAX_SPREAD_PCT = 0.0015             # 0.15% max bid-ask spread
MAX_HOLD_MINUTES = 75               # 75-minute per-trade time stop
AUTO_SHUTDOWN_TIME = dt_time(16, 5) # 16:05 ET automatic off switch
DATA_FEED = DataFeed.IEX            # Free feed; switch to DataFeed.SIP if subscribed
MAX_RECORDED_ERRORS = 200           # Cap in-memory error log size


def get_clients(allow_live: bool = False):
    api_key = os.getenv("ALPACA_API_KEY", "").strip()
    secret_key = os.getenv("ALPACA_SECRET_KEY", "").strip()
    paper = os.getenv("ALPACA_PAPER", "true").strip().lower() == "true"

    if not api_key or not secret_key:
        raise ValueError("Missing ALPACA_API_KEY or ALPACA_SECRET_KEY in .env")

    if not paper and not allow_live:
        raise ValueError(
            "ALPACA_PAPER is false. Pass --allow-live only after explicit live-trading review."
        )

    trading_client = TradingClient(api_key, secret_key, paper=paper)
    data_client = StockHistoricalDataClient(api_key, secret_key)
    news_client = NewsClient(api_key, secret_key)
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    llm_client = OpenAI(api_key=openai_key) if openai_key else None
    return trading_client, data_client, news_client, llm_client


def calculate_intraday_vwap(df: pd.DataFrame) -> pd.Series:
    """Reset VWAP at each trading day's 09:30 ET session start."""
    typical_price = (df["high"] + df["low"] + df["close"]) / 3.0
    tp_vol = typical_price * df["volume"]
    session_date = df.index.tz_convert(ET).date
    cum_tp_vol = tp_vol.groupby(session_date).cumsum()
    cum_vol = df["volume"].groupby(session_date).cumsum().replace(0, np.nan)
    return cum_tp_vol / cum_vol


def fetch_recent_headlines(
    news_client: NewsClient,
    symbols: list[str],
    lookback_hours: int = 16,
    limit: int = 40,
) -> dict[str, list[str]]:
    """Fetch recent news headlines mapped by symbol from Alpaca News API."""
    now_et = datetime.now(ET)
    start_dt = now_et - timedelta(hours=lookback_hours)
    headlines_by_symbol: dict[str, list[str]] = {s: [] for s in symbols}

    try:
        news_set = news_client.get_news(
            NewsRequest(
                symbols=",".join(symbols),
                start=start_dt,
                end=now_et,
                limit=limit,
                sort="desc",
            )
        )
        articles = news_set.data.get("news", []) if hasattr(news_set, "data") else []
        for article in articles:
            headline = getattr(article, "headline", None) or (
                article.get("headline") if isinstance(article, dict) else None
            )
            art_symbols = getattr(article, "symbols", None) or (
                article.get("symbols", []) if isinstance(article, dict) else []
            )
            if not headline:
                continue
            for sym in art_symbols:
                if sym in headlines_by_symbol and len(headlines_by_symbol[sym]) < 4:
                    headlines_by_symbol[sym].append(headline)
    except Exception as exc:
        print(f"[NEWS FETCH WARNING] {exc}")

    return headlines_by_symbol


def screen_premarket_candidates(
    data_client: StockHistoricalDataClient,
    news_client: NewsClient,
    symbols: list[str],
) -> list[dict]:
    """Combine pre-market volume/move with overnight/morning news headlines."""
    now_et = datetime.now(ET)
    start_dt = now_et.replace(hour=4, minute=0, second=0, microsecond=0)

    req = StockBarsRequest(
        symbol_or_symbols=symbols,
        timeframe=TimeFrame(5, TimeFrameUnit.Minute),
        start=start_dt,
        end=now_et,
        feed=DATA_FEED,
    )
    bars = data_client.get_stock_bars(req).df
    headlines_map = fetch_recent_headlines(news_client, symbols, lookback_hours=16, limit=50)

    candidates = []
    for sym in symbols:
        pre_last = None
        pre_vol = 0
        pre_change_pct = 0.0

        if not bars.empty and sym in bars.index.get_level_values(0):
            sym_df = bars.loc[sym].sort_index()
            times = sym_df.index.tz_convert(ET).time
            pre_df = sym_df[(times >= dt_time(4, 0)) & (times < dt_time(9, 30))]
            if not pre_df.empty:
                pre_first = float(pre_df["open"].iloc[0])
                pre_last = float(pre_df["close"].iloc[-1])
                pre_vol = int(pre_df["volume"].sum())
                if pre_first > 0:
                    pre_change_pct = round(((pre_last - pre_first) / pre_first) * 100.0, 2)

        sym_news = headlines_map.get(sym, [])
        if pre_vol > 0 or sym_news:
            candidates.append({
                "symbol": sym,
                "premarket_price": round(pre_last, 2) if pre_last else None,
                "premarket_volume": pre_vol,
                "premarket_move_pct": pre_change_pct,
                "headlines": sym_news,
            })

    candidates.sort(key=lambda x: (len(x["headlines"]) > 0, x["premarket_volume"]), reverse=True)
    return candidates


def select_tickers_with_ai(
    llm_client: OpenAI | None,
    candidates: list[dict],
) -> tuple[dict[str, dict], bool]:
    """Pick up to 3 tickers using pre-market volume + news catalysts.

    Returns (ticker_plan, used_etf_fallback).
    """
    fallback = {
        sym: {"bias": "BOTH", "reason": "Default liquid ETF baseline"}
        for sym in DEFAULT_FALLBACK_TICKERS[:MAX_ACTIVE_TICKERS]
    }
    if not llm_client or not candidates:
        return fallback, True

    prompt = (
        "You are an intraday catalyst and risk filter for a 15-minute Opening Range Breakout (ORB) strategy. "
        "Review these pre-market volume stats and overnight/morning news headlines. "
        "Select up to 3 tickers with the cleanest catalyst or liquidity for the US market open. "
        "Prefer index ETFs (QQQ, SMH, SPY) when news is quiet or ambiguous. "
        "For each chosen ticker, set 'bias' to 'LONG' (strong positive catalyst), 'SHORT' (strong negative catalyst), "
        "or 'BOTH' (neutral/index momentum), plus a brief 'reason'.\n"
        "Return ONLY valid JSON in this exact format:\n"
        '{"selections": [{"symbol": "NVDA", "bias": "LONG", "reason": "Strong earnings guidance"}]}\n\n'
        f"Candidates: {json.dumps(candidates[:10])}"
    )

    try:
        resp = llm_client.responses.create(model="gpt-4o-mini", input=prompt)
        raw = resp.output_text.strip().removeprefix("```json").removesuffix("```").strip()
        parsed = json.loads(raw)
        selections = parsed.get("selections", [])

        result: dict[str, dict] = {}
        for item in selections:
            sym = str(item.get("symbol", "")).upper().strip()
            bias = str(item.get("bias", "BOTH")).upper().strip()
            reason = str(item.get("reason", "Catalyst/liquidity setup")).strip()
            if sym in MASTER_POOL and bias in {"LONG", "SHORT", "BOTH"}:
                result[sym] = {"bias": bias, "reason": reason}
            if len(result) >= MAX_ACTIVE_TICKERS:
                break

        if result:
            used_fallback = set(result.keys()).issubset(set(DEFAULT_FALLBACK_TICKERS)) and len(candidates) == 0
            return result, used_fallback
        return fallback, True
    except Exception as exc:
        print(f"[AI Filter Fallback] {exc}")
        return fallback, True


def check_breaking_news_risk(
    news_client: NewsClient,
    llm_client: OpenAI | None,
    open_positions: list,
) -> list[str]:
    """Return symbols of open positions hit by severe adverse breaking news in the last 15 mins."""
    if not llm_client or not open_positions:
        return []

    held = {p.symbol: ("LONG" if float(p.qty) > 0 else "SHORT") for p in open_positions}
    now_et = datetime.now(ET)
    start_dt = now_et - timedelta(minutes=15)

    try:
        news_set = news_client.get_news(
            NewsRequest(
                symbols=",".join(held.keys()),
                start=start_dt,
                end=now_et,
                limit=15,
                sort="desc",
            )
        )
        articles = news_set.data.get("news", []) if hasattr(news_set, "data") else []
        if not articles:
            return []

        recent_items = []
        for a in articles:
            hl = getattr(a, "headline", None) or (a.get("headline") if isinstance(a, dict) else "")
            syms = getattr(a, "symbols", None) or (a.get("symbols", []) if isinstance(a, dict) else [])
            if hl:
                recent_items.append({"symbols": syms, "headline": hl})

        if not recent_items:
            return []

        prompt = (
            "You are a risk guard for active intraday stock/ETF positions. "
            "Given current open positions and breaking headlines from the last 15 minutes, "
            "identify any symbol that suffered a severe adverse shock against its position direction "
            "(e.g., sudden halt, SEC probe, guidance cut, macro shock). "
            'Return ONLY valid JSON: {"exit_symbols": ["TICKER"]}.\n\n'
            f"Open Positions: {json.dumps(held)}\n"
            f"Breaking Headlines: {json.dumps(recent_items)}"
        )
        resp = llm_client.responses.create(model="gpt-4o-mini", input=prompt)
        raw = resp.output_text.strip().removeprefix("```json").removesuffix("```").strip()
        exit_syms = json.loads(raw).get("exit_symbols", [])
        return [s for s in exit_syms if s in held]
    except Exception as exc:
        print(f"[Breaking News Check Warning] {exc}")
        return []


def is_spread_acceptable(data_client: StockHistoricalDataClient, symbol: str) -> bool:
    quotes = data_client.get_stock_latest_quote(
        StockLatestQuoteRequest(symbol_or_symbols=[symbol], feed=DATA_FEED)
    )
    q = quotes.get(symbol)
    if not q or not q.bid_price or not q.ask_price or q.bid_price <= 0:
        return False
    spread_pct = (q.ask_price - q.bid_price) / q.bid_price
    return spread_pct <= MAX_SPREAD_PCT


def check_daily_kill_switch(trading_client: TradingClient) -> bool:
    """Return True if daily loss limit (-2%) has been breached."""
    acct = trading_client.get_account()
    equity = float(acct.equity)
    last_equity = float(acct.last_equity)
    if last_equity <= 0:
        return False
    daily_return = (equity - last_equity) / last_equity
    return daily_return <= DAILY_LOSS_LIMIT


def build_bracket_order(
    symbol: str,
    side: OrderSide,
    entry_price: float,
    range_high: float,
    range_low: float,
    account_equity: float,
) -> MarketOrderRequest | None:
    stop_price = round((range_high + range_low) / 2.0, 2)
    risk_per_share = abs(entry_price - stop_price)

    if risk_per_share < 0.05:
        return None
    if side == OrderSide.BUY and stop_price >= entry_price:
        return None
    if side == OrderSide.SELL and stop_price <= entry_price:
        return None

    max_risk_dollars = account_equity * RISK_PER_TRADE
    qty = math.floor(max_risk_dollars / risk_per_share)
    if qty < 1:
        return None

    if side == OrderSide.BUY:
        take_profit_price = round(entry_price + risk_per_share * REWARD_MULTIPLE, 2)
    else:
        take_profit_price = round(entry_price - risk_per_share * REWARD_MULTIPLE, 2)

    return MarketOrderRequest(
        symbol=symbol,
        qty=qty,
        side=side,
        order_class=OrderClass.BRACKET,
        time_in_force=TimeInForce.DAY,
        take_profit=TakeProfitRequest(limit_price=take_profit_price),
        stop_loss=StopLossRequest(stop_price=stop_price),
    )


def close_symbol_position(trading_client: TradingClient, symbol: str, reason: str):
    """Cancel open child bracket orders for symbol and close its position."""
    print(f"[EXIT {symbol}] {reason}")
    open_orders = trading_client.get_orders(
        GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol])
    )
    for o in open_orders:
        trading_client.cancel_order_by_id(o.id)
    trading_client.close_position(symbol)


def flatten_all(trading_client: TradingClient, reason: str):
    print(f"[FLATTEN] {reason}")
    trading_client.cancel_orders()
    trading_client.close_all_positions(cancel_orders=True)


def _record_error(errors_list: list[str], message: str):
    errors_list.append(message)
    if len(errors_list) > MAX_RECORDED_ERRORS:
        del errors_list[:-MAX_RECORDED_ERRORS]


def generate_daily_word_report(
    trading_client: TradingClient,
    ticker_plan: dict[str, dict],
    exit_reasons: dict[str, str],
    kill_switch_breached: bool,
    used_etf_fallback: bool = False,
    loop_errors: list[str] | None = None,
    orb_levels: dict[str, dict] | None = None,
    eod_completed: bool = True,
) -> Path:
    """Update trade history and generate reports via report_manager.py."""
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    now_et = datetime.now(ET)
    today_str = now_et.strftime("%Y-%m-%d")
    report_path = REPORTS_DIR / "daily" / f"Daily_Trade_Report_{today_str}.docx"

    acct = trading_client.get_account()
    end_equity = float(acct.equity)
    start_equity = float(acct.last_equity) if float(acct.last_equity) > 0 else end_equity
    net_pnl = end_equity - start_equity
    net_pnl_pct = (net_pnl / start_equity * 100.0) if start_equity > 0 else 0.0

    day_start = now_et.replace(hour=0, minute=0, second=0, microsecond=0)
    orders = trading_client.get_orders(
        GetOrdersRequest(
            status=QueryOrderStatus.CLOSED,
            after=day_start,
            limit=200,
            nested=True,
        )
    )

    filled_executions = []
    all_legs = []
    for o in orders:
        all_legs.append(o)
        if getattr(o, "legs", None):
            all_legs.extend(o.legs)

    seen_ids = set()
    for leg in all_legs:
        if leg.id in seen_ids:
            continue
        seen_ids.add(leg.id)
        filled_qty = float(leg.filled_qty) if leg.filled_qty else 0.0
        filled_price = float(leg.filled_avg_price) if leg.filled_avg_price else 0.0
        if str(leg.status).lower().endswith("filled") and filled_qty > 0 and filled_price > 0:
            filled_time = leg.filled_at.astimezone(ET).strftime("%H:%M:%S ET") if leg.filled_at else "N/A"
            side_str = "BUY" if "buy" in str(leg.side).lower() else "SELL"
            filled_executions.append({
                "time": filled_time,
                "symbol": leg.symbol,
                "side": side_str,
                "qty": int(filled_qty) if filled_qty.is_integer() else filled_qty,
                "price": filled_price,
                "notional": filled_qty * filled_price,
                "order_type": str(leg.order_type).split(".")[-1].upper(),
            })

    filled_executions.sort(key=lambda x: x["time"])

    completed_list = []
    open_lots: dict[str, list[dict]] = {}
    for ex in filled_executions:
        sym = ex["symbol"]
        open_lots.setdefault(sym, [])
        if not open_lots[sym] or open_lots[sym][0]["side"] == ex["side"]:
            open_lots[sym].append(ex)
        else:
            entry = open_lots[sym].pop(0)
            matched_qty = min(entry["qty"], ex["qty"])
            if entry["side"] == "BUY":
                pnl = (ex["price"] - entry["price"]) * matched_qty
                direction = "LONG"
            else:
                pnl = (entry["price"] - ex["price"]) * matched_qty
                direction = "SHORT"
            completed_list.append({
                "date": today_str,
                "symbol": sym,
                "direction": direction,
                "side": direction.lower(),
                "qty": matched_qty,
                "entry_time": entry["time"],
                "entry_price": float(entry["price"]),
                "entry": float(entry["price"]),
                "exit_time": ex["time"],
                "exit_price": float(ex["price"]),
                "exit": float(ex["price"]),
                "pnl": round(float(pnl), 2),
                "note": exit_reasons.get(sym, "Bracket TP/SL or EOD Flatten"),
                "exit_reason": exit_reasons.get(sym, "Bracket TP/SL or EOD Flatten"),
            })

    watchlist_rows = [
        {
            "symbol": sym,
            "bias": meta.get("bias", "BOTH"),
            "note": meta.get("reason", "Catalyst/liquidity setup"),
        }
        for sym, meta in (ticker_plan or {}).items()
    ]

    errors_list = list(loop_errors or [])
    session_record = {
        "date": today_str,
        "generated_at": now_et.strftime("%Y-%m-%d %I:%M %p ET"),
        "start_equity": round(float(start_equity), 2),
        "starting_equity": round(float(start_equity), 2),
        "end_equity": round(float(end_equity), 2),
        "ending_equity": round(float(end_equity), 2),
        "net_pnl": round(float(net_pnl), 2),
        "realized_pnl": round(float(net_pnl), 2),
        "net_pnl_pct": round(float(net_pnl_pct), 2),
        "kill_switch_breached": bool(kill_switch_breached),
        "eod_completed": bool(eod_completed),
        "filled_count": len(filled_executions),
        "filled_orders": filled_executions,
        "executions": filled_executions,
        "ticker_plan": ticker_plan or {},
        "watchlist": watchlist_rows,
        "orb_levels": orb_levels or {},
        "trades": completed_list,
        "completed_trades": completed_list,
        "exit_reasons": exit_reasons or {},
        "used_etf_fallback": bool(used_etf_fallback),
        "loop_errors": errors_list,
        "loop_error_count": len(errors_list),
        "run_succeeded": len(errors_list) == 0,
    }
    generate_all_reports(base_dir=BASE_DIR, session_record=session_record)
    return report_path


def run_test_report(allow_live: bool = False):
    """Test report generation immediately without waiting for 16:05 ET or kill-switch."""
    trading_client, _, _, _ = get_clients(allow_live=allow_live)
    sample_plan = {
        "QQQ": {"bias": "BOTH", "reason": "Test report sample entry"},
        "SMH": {"bias": "BOTH", "reason": "Test report sample entry"},
        "SPY": {"bias": "BOTH", "reason": "Test report sample entry"},
    }
    path = generate_daily_word_report(
        trading_client=trading_client,
        ticker_plan=sample_plan,
        exit_reasons={},
        kill_switch_breached=False,
        used_etf_fallback=True,
        loop_errors=[],
    )
    print(f"[TEST CHECK] Folder exists: {REPORTS_DIR.exists()} | File exists: {path.exists()} | Size: {path.stat().st_size if path.exists() else 0} bytes")


def run_bot(allow_live: bool = False):
    trading_client, data_client, news_client, llm_client = get_clients(allow_live=allow_live)
    traded_today: set[str] = set()
    entry_times: dict[str, datetime] = {}
    ticker_plan: dict[str, dict] = {}
    orb_levels: dict[str, dict] = {}
    exit_reasons: dict[str, str] = {}
    loop_errors: list[str] = []
    selected_for_day = False
    used_etf_fallback = False
    report_generated = False
    kill_switch_breached = False
    last_news_guard_check: datetime | None = None
    last_heartbeat: datetime | None = None

    print("ORB AI Bot (News + Auto-Off + Multi-Period Report) started. Checking schedule (ET)...")

    while True:
        open_positions = []
        try:
            now_et = datetime.now(ET)
            current_time = now_et.time()

            # 1. Weekend guard
            if now_et.weekday() >= 5:
                print(f"[{now_et.strftime('%H:%M ET')}] Market closed (weekend). Auto-shutting down.")
                break

            # 2. Hard end-of-day flat at 15:50 ET
            if current_time >= dt_time(15, 50):
                open_pos = trading_client.get_all_positions()
                if open_pos:
                    for p in open_pos:
                        exit_reasons.setdefault(p.symbol, "End-of-day flat at 15:50 ET")
                    flatten_all(trading_client, "End-of-day flat at 15:50 ET")
                    entry_times.clear()

            # 3. Daily -2% kill switch (generates report before exiting)
            if check_daily_kill_switch(trading_client):
                kill_switch_breached = True
                flatten_all(trading_client, "Daily -2% loss limit reached")
                if not report_generated:
                    generate_daily_word_report(
                        trading_client,
                        ticker_plan,
                        exit_reasons,
                        kill_switch_breached,
                        used_etf_fallback=used_etf_fallback,
                        loop_errors=loop_errors,
                        orb_levels=orb_levels,
                        eod_completed=False,
                    )
                    report_generated = True
                break

            # 4. Automatic OFF switch & Reports at 16:05 ET
            if current_time >= AUTO_SHUTDOWN_TIME:
                if not report_generated:
                    generate_daily_word_report(
                        trading_client,
                        ticker_plan,
                        exit_reasons,
                        kill_switch_breached,
                        used_etf_fallback=used_etf_fallback,
                        loop_errors=loop_errors,
                        orb_levels=orb_levels,
                        eod_completed=True,
                    )
                    report_generated = True
                print(f"[{now_et.strftime('%H:%M ET')}] Market closed. Auto-off switch triggered.")
                break

            # 5. 09:15 ET: Screen pre-market volume + news headlines
            if current_time >= dt_time(9, 15) and not selected_for_day:
                candidates = screen_premarket_candidates(data_client, news_client, MASTER_POOL)
                ticker_plan, used_etf_fallback = select_tickers_with_ai(llm_client, candidates)
                selected_for_day = True
                print(
                    f"[09:15 ET] Active watchlist & catalyst bias: {json.dumps(ticker_plan)} "
                    f"(fallback={used_etf_fallback})"
                )

            # 6. Active position management: 75-min time stop & breaking-news guard
            open_positions = trading_client.get_all_positions()
            open_symbols = {p.symbol for p in open_positions}

            for sym in list(entry_times.keys()):
                if sym not in open_symbols:
                    del entry_times[sym]

            for sym, opened_at in list(entry_times.items()):
                held_mins = (now_et - opened_at).total_seconds() / 60.0
                if held_mins >= MAX_HOLD_MINUTES:
                    reason = f"75-minute time stop reached ({held_mins:.1f}m)"
                    exit_reasons[sym] = reason
                    close_symbol_position(trading_client, sym, reason)
                    del entry_times[sym]

            if open_positions and (
                last_news_guard_check is None
                or (now_et - last_news_guard_check).total_seconds() >= 300
            ):
                last_news_guard_check = now_et
                shock_symbols = check_breaking_news_risk(news_client, llm_client, open_positions)
                for sym in shock_symbols:
                    reason = "Adverse breaking news detected"
                    exit_reasons[sym] = reason
                    close_symbol_position(trading_client, sym, reason)
                    entry_times.pop(sym, None)

            # 7. 09:45 ET - 11:00 ET: ORB breakout entries
            if dt_time(9, 45) <= current_time <= dt_time(11, 0) and ticker_plan:
                open_positions = trading_client.get_all_positions()
                if len(open_positions) < MAX_OPEN_POSITIONS:
                    acct = trading_client.get_account()
                    equity = float(acct.equity)
                    active_tickers = list(ticker_plan.keys())

                    session_start = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
                    bars_df = data_client.get_stock_bars(
                        StockBarsRequest(
                            symbol_or_symbols=active_tickers,
                            timeframe=TimeFrame(5, TimeFrameUnit.Minute),
                            start=session_start,
                            end=now_et,
                            feed=DATA_FEED,
                        )
                    ).df

                    if not bars_df.empty:
                        for sym in active_tickers:
                            if sym in traded_today or sym not in bars_df.index.get_level_values(0):
                                continue

                            df = bars_df.loc[sym].sort_index().copy()
                            df["vwap"] = calculate_intraday_vwap(df)

                            orb_bars = df[df.index.tz_convert(ET).time < dt_time(9, 45)]
                            post_bars = df[df.index.tz_convert(ET).time >= dt_time(9, 45)]

                            if len(orb_bars) < 3 or len(post_bars) < 1 or len(df) < 20:
                                continue

                            range_high = float(orb_bars["high"].max())
                            range_low = float(orb_bars["low"].min())
                            orb_levels[sym] = {
                                "high": round(range_high, 2),
                                "low": round(range_low, 2),
                            }

                            last_bar = post_bars.iloc[-1]
                            avg_vol = float(df["volume"].tail(21).iloc[:-1].mean())

                            close_price = float(last_bar["close"])
                            vwap_val = float(last_bar["vwap"])
                            vol_val = float(last_bar["volume"])
                            allowed_bias = ticker_plan[sym]["bias"]

                            side = None
                            if (
                                allowed_bias in {"LONG", "BOTH"}
                                and close_price > range_high
                                and close_price > vwap_val
                                and vol_val > avg_vol
                            ):
                                side = OrderSide.BUY
                            elif (
                                allowed_bias in {"SHORT", "BOTH"}
                                and close_price < range_low
                                and close_price < vwap_val
                                and vol_val > avg_vol
                            ):
                                side = OrderSide.SELL

                            if side and is_spread_acceptable(data_client, sym):
                                order_req = build_bracket_order(
                                    symbol=sym,
                                    side=side,
                                    entry_price=close_price,
                                    range_high=range_high,
                                    range_low=range_low,
                                    account_equity=equity,
                                )
                                if order_req:
                                    trading_client.submit_order(order_req)
                                    traded_today.add(sym)
                                    entry_times[sym] = now_et
                                    print(
                                        f"[ORDER] {side.value.upper()} {order_req.qty} {sym} "
                                        f"@ ~{close_price} | Bias={allowed_bias} | "
                                        f"SL={order_req.stop_loss.stop_price} | "
                                        f"TP={order_req.take_profit.limit_price}"
                                    )

            if last_heartbeat is None or (now_et - last_heartbeat).total_seconds() >= 900:
                last_heartbeat = now_et
                print(
                    f"[{now_et.strftime('%H:%M ET')}] Heartbeat OK | "
                    f"Open positions: {len(open_positions)} | Watchlist: {list(ticker_plan.keys())}"
                )

        except Exception as exc:
            err_msg = f"[{datetime.now(ET).strftime('%H:%M ET')}] {exc}"
            _record_error(loop_errors, err_msg)
            print(f"[LOOP ERROR] {exc}")

        time.sleep(30)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="ORB AI Trading Bot")
    parser.add_argument(
        "--test-report",
        action="store_true",
        help="Generate the daily Word report immediately and verify folder/file creation",
    )
    parser.add_argument(
        "--allow-live",
        action="store_true",
        help="Allow running when ALPACA_PAPER is set to false",
    )
    args = parser.parse_args()

    if args.test_report:
        run_test_report(allow_live=args.allow_live)
    else:
        run_bot(allow_live=args.allow_live)
