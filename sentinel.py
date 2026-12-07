import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests

# Ensure stdout handles UTF-8 characters on all platforms/terminals
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

CATALOG_URL = "https://rewards.bing.com/redeem/in/shop"
CATALOG_URL_FALLBACK = "https://rewards.bing.com/redeem/in"
STATE_FILE = "state.json"

BASE_WATCHLIST = [
    "roblox", "robux",
    "amazon", "flipkart", "croma", "bookmyshow",
    "lifestyle", "myntra", "uber", "pantaloons", "zomato",
]

BASE_DIRECT_SKU_URLS = [
    "https://rewards.bing.com/redeem/sku/000885000034",  # Flipkart Gift Card
    "https://rewards.bing.com/redeem/sku/000885000031",  # Amazon Pay Gift Card India
]

BRAND_COLORS = {
    "flipkart": 0x2874F0,
    "amazon": 0xFF9900,
    "roblox": 0x00A2FF,
    "robux": 0x00A2FF,
    "croma": 0x00B5B8,
    "bookmyshow": 0xDC354B,
    "myntra": 0xFF3F6C,
    "zomato": 0xE23744,
    "uber": 0x1F1F1F,
}
DEFAULT_EMBED_COLOR = 0x5865F2

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-IN,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

_RSC_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[\s*\d+\s*,\s*"((?:[^"\\]|\\.)*)"\s*\]\)')
_ITEMS_KEY_RE = re.compile(r'"items"\s*:\s*\[')
_SKU_HREF_RE = re.compile(r'/redeem/sku/(\d+)')


def _get_watchlist():
    """Return active watchlist keywords, extended by WATCHLIST_EXTRA env var if set."""
    extra_raw = os.getenv("WATCHLIST_EXTRA", "")
    extras = [k.strip().lower() for k in extra_raw.split(",") if k.strip()]
    return list(dict.fromkeys(BASE_WATCHLIST + extras))


def _get_direct_sku_urls():
    """Return direct SKU URLs, extended by DIRECT_SKU_URLS_EXTRA env var if set."""
    extra_raw = os.getenv("DIRECT_SKU_URLS_EXTRA", "")
    urls = list(BASE_DIRECT_SKU_URLS)
    for entry in extra_raw.split(","):
        val = entry.strip()
        if not val:
            continue
        if val.startswith("http"):
            urls.append(val)
        elif val.startswith("/"):
            urls.append(f"https://rewards.bing.com{val}")
        else:
            urls.append(f"https://rewards.bing.com/redeem/sku/{val}")
    return list(dict.fromkeys(urls))


# Expose module-level defaults for backwards compatibility
WATCHLIST = _get_watchlist()
DIRECT_SKU_URLS = _get_direct_sku_urls()


def load_state(state_file=STATE_FILE):
    """Load previously saved restock state from state.json."""
    if os.path.exists(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception as e:
            print(f"[-] Warning: Failed to read {state_file}: {e}")
    return {}


def save_state(state, state_file=STATE_FILE):
    """Persist restock state atomically to state.json."""
    tmp_file = f"{state_file}.tmp"
    try:
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
        os.replace(tmp_file, state_file)
    except Exception as e:
        print(f"[-] Warning: Failed to save {state_file}: {e}")
        if os.path.exists(tmp_file):
            try:
                os.remove(tmp_file)
            except OSError:
                pass


def clean_text(text):
    """Sanitize text and repair UTF-8/latin1 mojibake if present."""
    if not text:
        return ""
    if any(seq in text for seq in ("â\x82¹", "â\x80\x94", "â¤¹", "Â")):
        try:
            text = text.encode("latin1").decode("utf-8")
        except Exception:
            pass
    return (
        text.replace("â\x82¹", "₹")
        .replace("â¤¹", "₹")
        .replace("Â¤¹", "₹")
        .replace("â\x80\x94", "—")
        .replace("â—", "—")
        .strip()
    )


def _decode_rsc_payload(raw):
    """Decode a Next.js self.__next_f.push string literal cleanly as JSON."""
    try:
        return json.loads(f'"{raw}"')
    except Exception:
        try:
            return raw.encode("utf-8").decode("unicode_escape")
        except Exception:
            return raw


def _is_meaningful(val):
    """Return True if a parsed RSC value is present and not a React sentinel."""
    return val is not None and val != "$undefined"


def _merge_item(existing, incoming):
    """Merge incoming item attributes into existing without overwriting useful data with $undefined."""
    merged = dict(existing)
    for k, v in incoming.items():
        if k == "isDisabled":
            if isinstance(v, bool) or k not in merged or not _is_meaningful(merged.get(k)):
                merged[k] = v
        elif _is_meaningful(v) and (not _is_meaningful(merged.get(k)) or k in ("price", "fullTitle")):
            merged[k] = v
    return merged


def _extract_jsx_sku_items(chunk):
    """Fallback extractor for RSC React tree cards containing /redeem/sku/<id> hrefs."""
    items = []
    decoder = json.JSONDecoder()
    for match in re.finditer(r'\{[^{}]*"href"\s*:\s*"/redeem/sku/\d+"', chunk):
        try:
            obj, _ = decoder.raw_decode(chunk[match.start():])
        except Exception:
            continue
        href = obj.get("href", "")
        sku_match = _SKU_HREF_RE.search(href)
        if not sku_match:
            continue
        sku_id = sku_match.group(1)
        items.append({
            "id": sku_id,
            "href": href,
            "title": obj.get("title"),
            "fullTitle": obj.get("fullTitle"),
            "price": obj.get("price"),
            "isDisabled": obj.get("isDisabled"),
            "imageUrl": obj.get("imageUrl"),
        })
    return items


def extract_items_from_html(html_text):
    """
    Extract Microsoft Rewards catalog and SKU items from Next.js RSC chunks.
    Decodes RSC string payloads as JSON so nested objects and UTF-8 symbols parse intact.
    """
    if not html_text:
        return []

    by_key = {}
    ordered_keys = []
    decoder = json.JSONDecoder()

    def _add_item(it):
        if not isinstance(it, dict):
            return
        if not (_is_meaningful(it.get("title")) or _is_meaningful(it.get("id")) or _is_meaningful(it.get("href"))):
            return
        key = it.get("id") or it.get("href") or it.get("title")
        if not key:
            return
        if key in by_key:
            by_key[key] = _merge_item(by_key[key], it)
        else:
            by_key[key] = dict(it)
            ordered_keys.append(key)

    for raw in _RSC_PUSH_RE.findall(html_text):
        chunk = _decode_rsc_payload(raw)
        found_in_array = False

        # Primary: parse every `"items": [...]` array directly (supports nested objects before "items")
        for match in _ITEMS_KEY_RE.finditer(chunk):
            arr_start = match.end() - 1
            try:
                items_list, _ = decoder.raw_decode(chunk[arr_start:])
            except Exception:
                continue
            if isinstance(items_list, list):
                for it in items_list:
                    _add_item(it)
                    found_in_array = True

        # Secondary: fallback to JSX props cards if no structured items array existed in this chunk
        if not found_in_array and "/redeem/sku/" in chunk:
            for it in _extract_jsx_sku_items(chunk):
                _add_item(it)

    return [by_key[k] for k in ordered_keys]


def _extract_user_country(html_text):
    """Extract userCountry from decoded RSC chunks if present."""
    for raw in _RSC_PUSH_RE.findall(html_text):
        chunk = _decode_rsc_payload(raw)
        m = re.search(r'"userCountry"\s*:\s*"([a-zA-Z]{2})"', chunk)
        if m:
            return m.group(1).lower()
    return None


def _is_login_redirect(response):
    """Return True if Bing redirected the request to an auth/login wall."""
    final_url = (getattr(response, "url", "") or "").lower()
    return "/auth/login" in final_url or "login.live.com" in final_url or "login.microsoftonline.com" in final_url


def verify_sku_stock(sku_href, session):
    """
    Fetch the direct SKU redemption page to verify whether any denomination is active.
    Returns (is_in_stock: bool, reason: str, verified_items: list).
    """
    if not sku_href:
        return False, "Missing SKU link", []

    sku_url = sku_href if sku_href.startswith("http") else f"https://rewards.bing.com{sku_href}"

    try:
        res = session.get(sku_url, headers=HEADERS, timeout=12)
        if res.status_code != 200:
            return False, f"SKU page returned HTTP {res.status_code}", []
        if _is_login_redirect(res):
            return False, "SKU page redirected to login wall", []

        sku_items = extract_items_from_html(res.text)
        if not sku_items:
            return False, "No active items or denominations on SKU page", []

        available = [it for it in sku_items if it.get("isDisabled") is not True]
        if available:
            return True, f"{len(available)} denomination(s) available", available
        return False, "All denominations on SKU page have isDisabled: True", []

    except Exception as e:
        print(f"[-] Warning: Failed to verify SKU page {sku_url}: {e}")
        return False, f"Network error checking SKU page: {e}", []


def is_item_in_stock(item, session):
    """
    Evaluate whether a catalog item is genuinely in stock.
    Always verifies the live SKU page when an href is available because the catalog grid can be CDN-cached.
    """
    href = item.get("href")
    if _is_meaningful(href):
        return verify_sku_stock(href, session)

    if item.get("isDisabled") is True:
        return False, "Catalog item isDisabled: True", []

    return True, "Catalog item enabled (no SKU link)", [item]


def _pick_brand_color(text):
    """Select an embed accent color from BRAND_COLORS."""
    lower = text.lower()
    for kw, color in BRAND_COLORS.items():
        if kw in lower:
            return color
    return DEFAULT_EMBED_COLOR


def _send_webhook_request(url, payload, banner_path=None):
    """Post a JSON or multipart Discord webhook request, handling one 429 retry if needed."""
    def _post():
        if banner_path:
            filename = os.path.basename(banner_path)
            mime = "image/png" if filename.lower().endswith(".png") else "image/jpeg"
            with open(banner_path, "rb") as f:
                files = {"files[0]": (filename, f, mime)}
                return requests.post(url, data={"payload_json": json.dumps(payload)}, files=files, timeout=12)
        return requests.post(url, json=payload, timeout=10)

    res = _post()
    if res.status_code == 429:
        try:
            delay = min(float(res.json().get("retry_after", 2)), 5.0)
        except Exception:
            delay = 2.0
        time.sleep(max(delay, 0.5))
        res = _post()
    return res


def post_alert(card_title, full_title, points, redeem_url, image_url, timestamp, verified_items=None):
    """
    Dispatch a Discord restock alert.
    Preserves the sleek visual Flipkart banner layout when a Flipkart local asset exists,
    and renders a clean card embed with denomination/points details for other rewards.
    """
    webhook_url = os.getenv("DISCORD_WEBHOOK_URL")
    if not webhook_url:
        print("[-] Warning: DISCORD_WEBHOOK_URL secret not set. Skipping webhook notification.")
        return False

    clean_full = clean_text(full_title)
    clean_card = clean_text(card_title)
    display_title = clean_full or clean_card or "Gift Card"
    direct_link = redeem_url or CATALOG_URL

    base_dir = os.path.dirname(os.path.abspath(__file__))
    banner_local_path = None
    if "flipkart" in display_title.lower():
        for candidate in ("flipkart_banner.png", "flipkart_banner.jpg"):
            path = os.path.join(base_dir, "assets", candidate)
            if os.path.exists(path):
                banner_local_path = path
                break

    embed = {
        "color": _pick_brand_color(display_title),
        "footer": {"text": f"Microsoft Rewards India • {timestamp}"},
    }

    if banner_local_path:
        # Keep the sleek banner-only layout for Flipkart (matches assets/flipkart_banner.png)
        embed["image"] = {"url": f"attachment://{os.path.basename(banner_local_path)}"}
    else:
        embed["title"] = display_title
        embed["url"] = direct_link
        lines = []
        if isinstance(points, (int, float)) and points > 0:
            lines.append(f"**Cost:** {int(points):,} pts")
        if verified_items and len(verified_items) > 1:
            labels = [
                clean_text(it.get("fullTitle") or it.get("title") or "")
                for it in verified_items[:5]
                if _is_meaningful(it.get("fullTitle") or it.get("title"))
            ]
            if labels:
                lines.append("**Options:** " + " • ".join(labels))
        if lines:
            embed["description"] = "\n".join(lines)
        if _is_meaningful(image_url):
            embed["image"] = {"url": image_url}

    payload = {
        "content": f"@everyone **{clean_card or display_title} Restocked!**",
        "embeds": [embed],
        "components": [
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 5,
                        "label": "Redemption site",
                        "url": direct_link,
                    }
                ],
            }
        ],
    }

    try:
        webhook_endpoint = webhook_url
        if "with_components" not in webhook_endpoint:
            delim = "&" if "?" in webhook_endpoint else "?"
            webhook_endpoint = f"{webhook_endpoint}{delim}with_components=true"

        res = _send_webhook_request(webhook_endpoint, payload, banner_local_path)
        if res.status_code in (200, 204):
            print(f"[+] Alert successfully sent to Discord for: {display_title}")
            return True

        print(f"[-] Discord returned HTTP {res.status_code}, retrying without components...")
        payload_fallback = {"content": payload["content"], "embeds": payload["embeds"]}
        res_fb = _send_webhook_request(webhook_url, payload_fallback, banner_local_path)
        if res_fb.status_code in (200, 204):
            print(f"[+] Fallback alert successfully sent to Discord for: {display_title}")
            return True

        print(f"[-] Discord error: HTTP {res_fb.status_code} - {res_fb.text}")
        return False
    except Exception as e:
        print(f"[-] Failed to deliver Discord webhook: {e}")
        return False


def _collect_catalog_items(session, direct_urls):
    """Fetch catalog grids and direct SKU pages, merging deduplicated items cleanly."""
    merged = {}
    order = []
    network_errors = 0

    def _absorb(items, fallback_href=None):
        for it in items:
            item = dict(it)
            if fallback_href and not _is_meaningful(item.get("href")):
                item["href"] = fallback_href
            key = item.get("id") or item.get("href") or item.get("title")
            if not key:
                continue
            if key in merged:
                merged[key] = _merge_item(merged[key], item)
            else:
                merged[key] = item
                order.append(key)

    for url in (CATALOG_URL, CATALOG_URL_FALLBACK):
        try:
            res = session.get(url, headers=HEADERS, timeout=15)
            if res.status_code == 200 and not _is_login_redirect(res):
                country = _extract_user_country(res.text)
                if country and country != "in":
                    print(f"[!] Warning: {url} returned userCountry={country!r} (expected 'in').")
                _absorb(extract_items_from_html(res.text))
            else:
                print(f"[-] Warning: {url} returned HTTP {res.status_code} ({res.url})")
        except requests.exceptions.RequestException as e:
            network_errors += 1
            print(f"[-] Network error checking {url}: {e}")

    for sku_url in direct_urls:
        try:
            res = session.get(sku_url, headers=HEADERS, timeout=12)
            if res.status_code == 200 and not _is_login_redirect(res):
                fallback_href = sku_url.replace("https://rewards.bing.com", "")
                _absorb(extract_items_from_html(res.text), fallback_href=fallback_href)
        except requests.exceptions.RequestException as e:
            network_errors += 1
            print(f"[-] Warning: Failed checking direct SKU {sku_url}: {e}")

    return [merged[k] for k in order], network_errors


def _pick_representative_item(matched_item, verified_items):
    """Choose the best item metadata (preferring live verified denomination info)."""
    if not verified_items:
        return matched_item
    # Prefer lowest positive point cost if multiple denominations are available
    priced = [it for it in verified_items if isinstance(it.get("price"), (int, float)) and it["price"] > 0]
    best = min(priced, key=lambda x: x["price"]) if priced else verified_items[0]
    return _merge_item(matched_item, best)


def run_once(session=None, dry_run=False, state_file=STATE_FILE):
    """Execute one full stock scan cycle and return a structured summary dict."""
    utc_now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[*] Starting restock scan at {utc_now}...")

    owns_session = session is None
    if owns_session:
        session = requests.Session()

    try:
        state = load_state(state_file)
        watchlist = _get_watchlist()
        direct_urls = _get_direct_sku_urls()

        catalog_items, network_errors = _collect_catalog_items(session, direct_urls)
        print(f"[*] Indexed {len(catalog_items)} total catalog/SKU items (watchlist={len(watchlist)} keywords).")

        matched = []
        for item in catalog_items:
            title = clean_text(item.get("title") or "").lower()
            full_title = clean_text(item.get("fullTitle") or "").lower()
            combined = f"{title} {full_title}"
            for kw in watchlist:
                if kw in combined:
                    matched.append((kw, item))
                    break

        if not matched:
            print("[+] Scan complete: No watchlist gift cards currently listed in catalog.")
            if not dry_run:
                save_state(state, state_file)
            return {
                "indexed": len(catalog_items),
                "matched": 0,
                "new_alerts": 0,
                "network_errors": network_errors,
            }

        new_alerts = 0
        for kw, item in matched:
            card_id = item.get("id") or kw
            title = clean_text(item.get("title")) or kw.upper()
            full_title = clean_text(item.get("fullTitle")) or title
            href = item.get("href")
            redeem_url = f"https://rewards.bing.com{href}" if _is_meaningful(href) else CATALOG_URL

            in_stock, reason, verified_items = is_item_in_stock(item, session)

            if in_stock:
                rep = _pick_representative_item(item, verified_items)
                rep_title = clean_text(rep.get("title")) or title
                rep_full = clean_text(rep.get("fullTitle")) or full_title
                rep_price = rep.get("price") if _is_meaningful(rep.get("price")) else item.get("price")
                rep_img = rep.get("imageUrl") if _is_meaningful(rep.get("imageUrl")) else item.get("imageUrl")

                print(f"[!] IN STOCK: {rep_title} ({rep_full}) - {reason}")
                last_status = state.get(card_id, {}).get("status")
                if last_status == "in_stock":
                    print(f"[i] Alert already sent previously for {rep_title} (skipping duplicate ping).")
                elif dry_run:
                    print(f"[dry-run] Would send Discord alert for: {rep_full}")
                else:
                    sent = post_alert(
                        card_title=rep_title,
                        full_title=rep_full,
                        points=rep_price,
                        redeem_url=redeem_url,
                        image_url=rep_img,
                        timestamp=utc_now,
                        verified_items=verified_items,
                    )
                    if sent:
                        new_alerts += 1
                        state[card_id] = {
                            "name": rep_title,
                            "full_title": rep_full,
                            "status": "in_stock",
                            "restocked_at": utc_now,
                            "checked_at": utc_now,
                        }
            else:
                print(f"[-] OUT OF STOCK: {title} ({full_title}) - {reason}")
                if state.get(card_id, {}).get("status") == "in_stock":
                    print(f"[*] Status transitioned: {title} is now OUT OF STOCK.")
                state[card_id] = {
                    "name": title,
                    "full_title": full_title,
                    "status": "out_of_stock",
                    "checked_at": utc_now,
                }

        if not dry_run:
            save_state(state, state_file)

        if new_alerts == 0:
            print("[+] Scan complete: 0 new in-stock restocks detected. No alerts needed.")
        else:
            print(f"[+] Scan complete: Sent alerts for {new_alerts} newly restocked item(s)!")

        return {
            "indexed": len(catalog_items),
            "matched": len(matched),
            "new_alerts": new_alerts,
            "network_errors": network_errors,
        }
    finally:
        if owns_session:
            session.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Microsoft Rewards India Restock Sentinel")
    parser.add_argument("--test", action="store_true", help="Send a test in-stock alert to Discord")
    parser.add_argument("--dry-run", action="store_true", help="Check live stock without sending Discord alerts or writing state.json")
    args = parser.parse_args(argv)

    if args.test:
        utc_now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        print("[*] TEST MODE: Dispatching test in-stock alert to Discord...")
        post_alert(
            card_title="Flipkart Gift Card",
            full_title="₹1,000 Flipkart Gift Card",
            points=19320,
            redeem_url="https://rewards.bing.com/redeem/sku/000885000034",
            image_url="https://bing.com/th?id=OMR.Redeem.Flipkart.jpg&pid=Rewards",
            timestamp=utc_now,
        )
        return

    run_once(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
