import argparse
import os
import random
import time

import requests

import sentinel

DEFAULT_INTERVAL = int(os.getenv("CHECK_INTERVAL", "120"))
MIN_INTERVAL = 30
MAX_BACKOFF = 600


def run_loop(interval=DEFAULT_INTERVAL, dry_run=False):
    """Run sentinel checks in a single process with jitter and network backoff."""
    interval = max(interval, MIN_INTERVAL)
    jitter = min(10.0, interval * 0.1)
    consecutive_errors = 0

    print(f"[*] Starting Local MS Rewards Sentinel (Interval: ~{interval}s, dry_run={dry_run})")
    print("[*] Press Ctrl+C at any time to stop.\n")

    with requests.Session() as session:
        while True:
            try:
                summary = sentinel.run_once(session=session, dry_run=dry_run)
                if summary.get("network_errors", 0) > 0 and summary.get("indexed", 0) == 0:
                    consecutive_errors += 1
                    sleep_for = min(interval * (2 ** consecutive_errors), MAX_BACKOFF)
                    print(f"[!] Network errors detected; backing off for {sleep_for:.0f}s...")
                else:
                    consecutive_errors = 0
                    sleep_for = max(MIN_INTERVAL, interval + random.uniform(-jitter, jitter))
            except KeyboardInterrupt:
                print("\n[*] Local sentinel stopped.")
                break
            except Exception as e:
                consecutive_errors += 1
                sleep_for = min(interval * (2 ** consecutive_errors), MAX_BACKOFF)
                print(f"[-] Execution error: {e} (retrying in {sleep_for:.0f}s)")

            try:
                time.sleep(sleep_for)
            except KeyboardInterrupt:
                print("\n[*] Local sentinel stopped.")
                break


def main():
    parser = argparse.ArgumentParser(description="Run MS Rewards Sentinel locally in a loop")
    parser.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_INTERVAL,
        help=f"Seconds between scans (minimum {MIN_INTERVAL}s, default {DEFAULT_INTERVAL}s)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Poll without sending Discord alerts or writing state.json")
    args = parser.parse_args()
    run_loop(interval=args.interval, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
