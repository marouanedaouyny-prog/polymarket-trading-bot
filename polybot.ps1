$env:FASTAPI_API_KEY = "dev-key"
$env:DRY_RUN = "true"
$env:TRADING_MODE = "paper"
$env:ENABLE_LIVE_TRADING = "false"
$env:POLYMARKET_ALLOW_REAL_ORDERS = "false"
python scripts/tools/cli_dashboard.py --engine --bankroll 40 --interval 5
