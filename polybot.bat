@echo off
set FASTAPI_API_KEY=dev-key
set DRY_RUN=true
set TRADING_MODE=paper
set ENABLE_LIVE_TRADING=false
set POLYMARKET_ALLOW_REAL_ORDERS=false
python scripts/tools/cli_dashboard.py --engine --bankroll 40 --interval 5
