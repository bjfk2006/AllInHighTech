import unittest
from urllib.parse import parse_qs, urlsplit

from binance_trader.client import BinanceAPIError, BinanceClient, encode_params, sign


SPOT_SECRET = "NhqPtmdSJYdKjVHjA7PZj4Mge3R5YNiP1e3UZjInClVN65XAbvqqM6A7H5fATj0j"
SPOT_PAYLOAD = "symbol=LTCBTC&side=BUY&type=LIMIT&timeInForce=GTC&quantity=1&price=0.1&recvWindow=5000&timestamp=1499827319559"
SPOT_SIGNATURE = "c8db56825ae71d6d79447849e617115f4a920fa2acdcab2b053c4b2838bd6b71"

UM_SECRET = "2b5eb11e18796d12d88f13dc27dbbd02c2cc51ff7059765ed9821957d82bb4d9"
UM_PAYLOAD = "symbol=BTCUSDT&side=BUY&type=LIMIT&quantity=1&price=9000&timeInForce=GTC&recvWindow=5000&timestamp=1591702613943"
UM_SIGNATURE = "3c661234138461fcc7a7d8746c6558c9842d4e10870d2ecbedf7777cad694af9"


class SignTests(unittest.TestCase):
    def test_spot_hmac_vector(self):
        self.assertEqual(sign(SPOT_SECRET, SPOT_PAYLOAD), SPOT_SIGNATURE)

    def test_um_hmac_vector(self):
        self.assertEqual(sign(UM_SECRET, UM_PAYLOAD), UM_SIGNATURE)

    def test_percent_encodes_non_ascii_symbol(self):
        self.assertEqual(
            encode_params({"symbol": "１２３４５６"}),
            "symbol=%EF%BC%91%EF%BC%92%EF%BC%93%EF%BC%94%EF%BC%95%EF%BC%96",
        )

    def test_signed_request_appends_official_spot_signature(self):
        captured = {}

        def transport(method, url, headers, timeout):
            captured["method"] = method
            captured["url"] = url
            captured["headers"] = headers
            return 200, "{}", {}

        client = BinanceClient(
            "vmPUZE6mv9SD5VNHk4HlWFsOr6aKE2zvsw0MuIgwCIPy6utIco14y7Ju91duEh8A",
            SPOT_SECRET,
            "https://api.binance.com",
            recv_window=5000,
            time_path="/api/v3/time",
            transport=transport,
        )
        client.timestamp_ms = lambda: 1499827319559
        client.request(
            "POST",
            "/api/v3/order",
            {
                "symbol": "LTCBTC",
                "side": "BUY",
                "type": "LIMIT",
                "timeInForce": "GTC",
                "quantity": "1",
                "price": "0.1",
            },
            signed=True,
        )
        query = parse_qs(urlsplit(captured["url"]).query, keep_blank_values=True)
        self.assertEqual(query["signature"][0], SPOT_SIGNATURE)
        self.assertEqual(captured["headers"]["X-MBX-APIKEY"].startswith("vmPUZE6"), True)
        self.assertNotIn(SPOT_SECRET, captured["url"])
        self.assertEqual(captured["method"], "POST")


class ClientBehaviorTests(unittest.TestCase):
    def _client(self, transport, **kwargs):
        return BinanceClient(
            "key",
            "secret",
            "https://api.binance.com",
            time_path="/api/v3/time",
            transport=transport,
            sleep=lambda seconds: None,
            **kwargs,
        )

    def test_retries_429_once(self):
        calls = {"n": 0}

        def transport(method, url, headers, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                return 429, "{}", {"Retry-After": "0"}
            return 200, '{"serverTime": 1}', {}

        data = self._client(transport).request("GET", "/api/v3/time")
        self.assertEqual(data["serverTime"], 1)
        self.assertEqual(calls["n"], 2)

    def test_418_does_not_retry(self):
        calls = {"n": 0}

        def transport(method, url, headers, timeout):
            calls["n"] += 1
            return 418, '{"code": -1003, "msg": "banned"}', {"Retry-After": "120"}

        with self.assertRaises(BinanceAPIError) as caught:
            self._client(transport).request("GET", "/api/v3/time")
        self.assertEqual(calls["n"], 1)
        self.assertIn("120", str(caught.exception))

    def test_timeout_is_not_retried(self):
        calls = {"n": 0}

        def transport(method, url, headers, timeout):
            calls["n"] += 1
            raise TimeoutError("timed out")

        with self.assertRaises(BinanceAPIError) as caught:
            self._client(transport).request("POST", "/api/v3/order", {"symbol": "BTCUSDT"}, signed=True)
        self.assertEqual(calls["n"], 1)
        self.assertIn("查单", str(caught.exception))

    def test_timestamp_error_resigns_once(self):
        calls = []

        def transport(method, url, headers, timeout):
            calls.append(url)
            if "/api/v3/time" in url:
                return 200, '{"serverTime": 1499827319559}', {}
            if sum("/api/v3/order" in item for item in calls) == 1:
                return 400, '{"code": -1021, "msg": "Timestamp for this request is outside of the recvWindow."}', {}
            return 200, "{}", {}

        self._client(transport).request("POST", "/api/v3/order/test", {"symbol": "BTCUSDT"}, signed=True)
        self.assertEqual(sum("/api/v3/order" in item for item in calls), 2)
        self.assertTrue(any("/api/v3/time" in item for item in calls))

    def test_missing_key_does_not_send(self):
        def transport(method, url, headers, timeout):
            raise AssertionError("should not send")

        client = BinanceClient("", "", "https://api.binance.com", time_path="/api/v3/time", transport=transport)
        with self.assertRaises(BinanceAPIError) as caught:
            client.request("GET", "/api/v3/account", signed=True)
        self.assertIn("BINANCE_API_KEY", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
