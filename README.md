# Microsoft Rewards India Restock Sentinel

Automated, 0-risk sentinel running via GitHub Actions on a 5-minute cron schedule (or locally via `run_local.py`).
Monitors the public Microsoft Rewards India catalog and direct SKU pages, then dispatches Discord alerts when watched gift cards (`roblox`, `robux`, `flipkart`, `amazon`, `croma`, `bookmyshow`, etc.) come back into stock.

## How it Works
- Runs serverless in the cloud using GitHub Actions.
- Zero credentials required: parses public Next.js RSC payloads without touching your Microsoft account, so there is zero account ban risk.
- Live-verifies direct SKU pages (`isDisabled` status) to avoid CDN-cached false alerts and deduplicates alerts using `state.json`.

## Setup
Add your Discord Webhook URL to GitHub Secrets:
1. Go to repository **Settings** -> **Secrets and variables** -> **Actions**.
2. Click **New repository secret**.
3. Name: `DISCORD_WEBHOOK_URL`
4. Value: `https://discord.com/api/webhooks/...`

Optional repository **Variables** (`Actions -> Variables`):
- `WATCHLIST_EXTRA`: comma-separated extra keywords to match (e.g. `valorant,steam`).
- `DIRECT_SKU_URLS_EXTRA`: comma-separated extra SKU IDs or full URLs to probe directly.

## Local Usage
```bash
python sentinel.py --dry-run   # Live check without alerts or saving state.json
python sentinel.py --test      # Send a test Discord alert
python run_local.py            # Continuous local monitor (default 120s with jitter)
python -m unittest discover -s tests -v
```
