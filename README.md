# ORB Trading Bot — Automated Market Pipeline

**Status:** Completed (Paper Trading)  
**Tech Stack:** Python, Alpaca Paper-Trading API, JSON, Windows Task Scheduler

## Overview
An automated 15-minute Opening Range Breakout (ORB) paper-trading bot built in Python. Designed for unattended daily execution with modular reporting, structured trade history logging, and strict separation between application logic and API credentials.

## Key Engineering Highlights
* **Modular Reporting (`report_manager.py`):** Generates structured daily summaries from JSON trade history logs for easy review and auditing.
* **Unattended Scheduling:** Automated start/stop execution and log tracking via Windows Task Scheduler.
* **Credential Hygiene:** Secrets are loaded via environment variables rather than hardcoded in source files (see `.env.example`).

## Disclaimer
This project runs strictly on Alpaca's **paper-trading** environment for educational, engineering, and automation practice—not live financial advice.
