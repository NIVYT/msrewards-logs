import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import sentinel


def _make_rsc_html(payload_str):
    encoded = json.dumps(payload_str)
    return f"<html><script>self.__next_f.push([1, {encoded}])</script></html>"


class SentinelTests(unittest.TestCase):
    def test_extract_items_handles_utf8_and_nested_objects(self):
        payload = (
            '68:{"meta":{"nested":{"x":1}},"userCountry":"in","items":['
            '{"id":"000885000034","title":"Flipkart Gift Card","fullTitle":"₹1000 Flipkart Gift Card","price":19320,"href":"/redeem/sku/000885000034","isDisabled":true},'
            '{"id":"000485000005","title":"Overwatch Coins","fullTitle":"Overwatch—1000 Coins","price":10000,"href":"/redeem/sku/000485000005","isDisabled":"$undefined"}'
            "]}"
        )
        items = sentinel.extract_items_from_html(_make_rsc_html(payload))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["fullTitle"], "₹1000 Flipkart Gift Card")
        self.assertEqual(items[1]["fullTitle"], "Overwatch—1000 Coins")
        self.assertTrue(items[0]["isDisabled"])

    def test_extract_items_jsx_fallback_when_no_items_array(self):
        payload = '10:["$","$L3c","0",{"href":"/redeem/sku/000885000099","title":"Roblox Digital Card","fullTitle":"Roblox Digital Card - 400 Robux","price":6750}]'
        items = sentinel.extract_items_from_html(_make_rsc_html(payload))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "000885000099")
        self.assertEqual(items[0]["title"], "Roblox Digital Card")

    def test_verify_sku_stock_ignores_i18n_restocking_string_when_empty(self):
        # i18n dictionary always includes "So popular we're restocking! Back soon!" even when delisted/empty
        i18n_html = _make_rsc_html('4b:{"messages":{"Redeem":{"SkuDetails":{"notAvailable":"So popular we\'re restocking! Back soon!"}}}}')
        mock_res = MagicMock(status_code=200, url="https://rewards.bing.com/redeem/sku/000885000031", text=i18n_html)
        session = MagicMock()
        session.get.return_value = mock_res

        in_stock, reason, verified = sentinel.verify_sku_stock("/redeem/sku/000885000031", session)
        self.assertFalse(in_stock)
        self.assertEqual(verified, [])
        self.assertIn("No active items", reason)

    def test_verify_sku_stock_rejects_login_redirect(self):
        mock_res = MagicMock(status_code=200, url="https://rewards.bing.com/auth/login?next=/redeem/sku/123", text="<html></html>")
        session = MagicMock()
        session.get.return_value = mock_res

        in_stock, reason, _ = sentinel.verify_sku_stock("/redeem/sku/123", session)
        self.assertFalse(in_stock)
        self.assertIn("login", reason.lower())

    def test_verify_sku_stock_detects_enabled_and_disabled(self):
        disabled_html = _make_rsc_html('65:{"items":[{"id":"1","title":"Flipkart","isDisabled":true}]}')
        enabled_html = _make_rsc_html('65:{"items":[{"id":"2","title":"Roblox","fullTitle":"Roblox 400 Robux","price":6750,"isDisabled":"$undefined"}]}')
        session = MagicMock()

        session.get.return_value = MagicMock(status_code=200, url="https://rewards.bing.com/redeem/sku/1", text=disabled_html)
        in_stock, _, _ = sentinel.verify_sku_stock("/redeem/sku/1", session)
        self.assertFalse(in_stock)

        session.get.return_value = MagicMock(status_code=200, url="https://rewards.bing.com/redeem/sku/2", text=enabled_html)
        in_stock, _, verified = sentinel.verify_sku_stock("/redeem/sku/2", session)
        self.assertTrue(in_stock)
        self.assertEqual(len(verified), 1)

    def test_run_once_roblox_alert_dedup_and_retry_on_webhook_failure(self):
        shop_html = _make_rsc_html(
            '68:{"userCountry":"in","items":[{"id":"000885000999","title":"Roblox Digital Card","fullTitle":"Roblox 400 Robux","price":6750,"href":"/redeem/sku/000885000999"}]}'
        )
        sku_html = _make_rsc_html(
            '65:{"userCountry":"in","items":[{"id":"000885000999","title":"Roblox Digital Card","fullTitle":"Roblox 400 Robux","price":6750,"isDisabled":"$undefined"}]}'
        )

        def fake_get(url, **kwargs):
            if "000885000999" in url:
                return MagicMock(status_code=200, url=url, text=sku_html)
            if url == sentinel.CATALOG_URL:
                return MagicMock(status_code=200, url=url, text=shop_html)
            return MagicMock(status_code=200, url=url, text="<html></html>")

        session = MagicMock()
        session.get.side_effect = fake_get

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "state.json")

            # Dry run must not write state or send alerts
            with patch.object(sentinel, "post_alert") as mock_alert:
                summary = sentinel.run_once(session=session, dry_run=True, state_file=state_path)
                self.assertEqual(summary["matched"], 1)
                self.assertEqual(summary["new_alerts"], 0)
                mock_alert.assert_not_called()
                self.assertFalse(os.path.exists(state_path))

            # If post_alert fails (False), status should not lock into in_stock
            with patch.object(sentinel, "post_alert", return_value=False) as mock_alert:
                summary = sentinel.run_once(session=session, state_file=state_path)
                self.assertEqual(summary["new_alerts"], 0)
                mock_alert.assert_called_once()
                saved = sentinel.load_state(state_path)
                self.assertNotIn("000885000999", saved)

            # Successful alert marks in_stock, next scan suppresses duplicate
            with patch.object(sentinel, "post_alert", return_value=True) as mock_alert:
                s1 = sentinel.run_once(session=session, state_file=state_path)
                s2 = sentinel.run_once(session=session, state_file=state_path)
                self.assertEqual(s1["new_alerts"], 1)
                self.assertEqual(s2["new_alerts"], 0)
                mock_alert.assert_called_once()

    def test_post_alert_flipkart_banner_and_non_flipkart_fallback(self):
        with patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/123/abc"}):
            # Flipkart uses local banner attachment and omits title
            with patch("sentinel.requests.post", return_value=MagicMock(status_code=204)) as mock_post:
                ok = sentinel.post_alert(
                    card_title="Flipkart Gift Card",
                    full_title="₹1000 Flipkart Gift Card",
                    points=19320,
                    redeem_url="https://rewards.bing.com/redeem/sku/000885000034",
                    image_url="",
                    timestamp="2026-12-07 15:00:00 UTC",
                )
                self.assertTrue(ok)
                _, kwargs = mock_post.call_args
                sent_payload = json.loads(kwargs["data"]["payload_json"])
                self.assertNotIn("title", sent_payload["embeds"][0])
                self.assertEqual(sent_payload["components"][0]["components"][0]["label"], "Redemption site")

            # Roblox (no local banner) falls back cleanly when components fail
            responses = [MagicMock(status_code=400, text="bad components"), MagicMock(status_code=204)]
            with patch("sentinel.requests.post", side_effect=responses) as mock_post:
                ok = sentinel.post_alert(
                    card_title="Roblox Digital Card",
                    full_title="Roblox 400 Robux",
                    points=6750,
                    redeem_url="https://rewards.bing.com/redeem/sku/000885000999",
                    image_url="https://example.com/roblox.jpg",
                    timestamp="2026-12-07 15:00:00 UTC",
                )
                self.assertTrue(ok)
                self.assertEqual(mock_post.call_count, 2)
                fallback_payload = mock_post.call_args_list[1].kwargs["json"]
                self.assertEqual(fallback_payload["embeds"][0]["title"], "Roblox 400 Robux")
                self.assertIn("6,750 pts", fallback_payload["embeds"][0]["description"])


if __name__ == "__main__":
    unittest.main()
