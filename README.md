# ORB Trading Bot — Automated Market Pipeline

**Status:** Completed (Paper Trading)
**Tech Stack:** Python, Alpaca Paper-Trading & News APIs, OpenAI API (`gpt-4o-mini`), pandas/NumPy, JSON, Windows Task Scheduler

## Overview

An automated 15-minute Opening Range Breakout (ORB) paper-trading bot built in Python. Designed for unattended daily execution with intraday VWAP and volume confirmation, optional AI-assisted news/catalyst screening, modular reporting, and strict separation between application logic and API credentials.

## Key Engineering Highlights

* **AI Catalyst & Risk Filtering (`orb_bot.py`):** Uses OpenAI (`gpt-4o-mini`) with Alpaca News headlines to screen pre-market candidates for directional bias (`LONG`/`SHORT`/`BOTH`) and monitor open positions for adverse breaking news, with a liquid ETF fallback (`QQQ`, `SMH`, `SPY`).
* **ORB + VWAP Entry Logic:** Combines 15-minute opening range breakouts with session-reset intraday VWAP, volume filtering, bid-ask spread checks, 1:2 bracket orders, a 75-minute time stop, and a -2% daily kill-switch.
* **Modular Reporting (`report_manager.py`):** Generates structured daily, weekly, monthly, yearly, and 15-day strategy evaluation Word reports from `trade_history.json`.
* **Unattended Scheduling:** Automated start/stop execution and log tracking via Windows Task Scheduler.
* **Credential Hygiene:** Secrets are loaded via environment variables rather than hardcoded in source files (see `.env.example`), and `ALPACA_PAPER` defaults to `true`.

## Disclaimer

This project runs strictly on Alpaca's **paper-trading** environment for educational, engineering, and automation practice—not live financial advice.
