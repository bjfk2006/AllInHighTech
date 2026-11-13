from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlsplit

USER_AGENT = "binance-trader/0.1"
CLIENT_ORDER_ID = r"^[\.A-Z:/a-z0-9_-]{1,36}$"


class BinanceAPIError(Exception):
    def __init__(self, message: str, *, code: int | None = None, http_status: int | None = None, retry_after: str | None = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.retry_after = retry_after


def sign(secret: str, payload: str) -> str:
    """HMAC-SHA256 hex of the exact payload string. HMAC signatures are case-insensitive."""
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def encode_params(params: dict) -> str:
    parts: list[str] = []
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            text = "true" if value else "false"
        else:
            text = str(value)
        parts.append(f"{quote(str(key), safe='')}={quote(text, safe='')}")
    return "&".join(parts)


def decimal_param(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError("数量或价格格式不正确")
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            raise ValueError("数量或价格为空")
        try:
            Decimal(text)
        except InvalidOperation as exc:
            raise ValueError("数量或价格格式不正确") from exc
        return text
    try:
        text = format(Decimal(str(value)), "f")
    except InvalidOperation as exc:
        raise ValueError("数量或价格格式不正确") from exc
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def validate_client_order_id(value: str) -> str:
    import re

    if not re.fullmatch(CLIENT_ORDER_ID, value):
        raise ValueError("newClientOrderId 必须是 1 到 36 位，且只含字母、数字和 . : / _ -")
    return value


def _error_code(data) -> int | None:
    if not isinstance(data, dict) or "code" not in data or "msg" not in data:
        return None
    try:
        code = int(data["code"])
    except (TypeError, ValueError):
        return None
    if code < 0:
        return code
    return None


def urllib_transport(method: str, url: str, headers: dict, timeout: float):
    request = urllib.request.Request(url, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
            header_map = {key.lower(): value for key, value in response.headers.items()}
            return response.status, body, header_map
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        header_map = {key.lower(): value for key, value in exc.headers.items()}
        return exc.code, body, header_map
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise TimeoutError(str(exc.reason)) from exc
        raise BinanceAPIError(f"网络错误：{exc.reason}") from exc


class KeepAliveTransport:
    """每个域名一条 HTTPS 长连接。空闲太久先重连；写请求在读回包时断开按超时处理，交给调用方查单。"""

    def __init__(self, idle_seconds: float = 20):
        self.idle_seconds = idle_seconds
        self._lock = threading.Lock()
        self._conns: dict[str, tuple[http.client.HTTPSConnection, float]] = {}

    def __call__(self, method: str, url: str, headers: dict, timeout: float):
        parts = urlsplit(url)
        target = parts.path + ("?" + parts.query if parts.query else "")
        with self._lock:
            return self._request(parts.netloc, method, target, headers, timeout, retry=True)

    def _request(self, host, method, target, headers, timeout, retry):
        conn = self._connection(host, timeout)
        try:
            conn.request(method, target, headers={**headers, "Connection": "keep-alive"})
        except (OSError, http.client.HTTPException) as exc:
            self._drop(host)
            if retry:
                return self._request(host, method, target, headers, timeout, retry=False)
            raise BinanceAPIError(f"网络错误：{exc}") from exc
        try:
            response = conn.getresponse()
            body = response.read().decode("utf-8")
        except socket.timeout as exc:
            self._drop(host)
            raise TimeoutError(str(exc)) from exc
        except (OSError, http.client.HTTPException) as exc:
            self._drop(host)
            if method == "GET" and retry:
                return self._request(host, method, target, headers, timeout, retry=False)
            raise TimeoutError(str(exc)) from exc
        header_map = {key.lower(): value for key, value in response.getheaders()}
        if (header_map.get("connection") or "").lower() == "close":
            self._drop(host)
        else:
            self._conns[host] = (conn, time.monotonic())
        return response.status, body, header_map

    def _connection(self, host, timeout):
        found = self._conns.get(host)
        if found is not None:
            conn, used = found
            if time.monotonic() - used < self.idle_seconds:
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
                return conn
            self._drop(host)
        conn = http.client.HTTPSConnection(host, timeout=timeout, context=ssl.create_default_context())
        self._conns[host] = (conn, time.monotonic())
        return conn

    def _drop(self, host):
        found = self._conns.pop(host, None)
        if found is not None:
            try:
                found[0].close()
            except OSError:
                pass


class BinanceClient:
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str,
        *,
        recv_window: int = 5000,
        time_path: str,
        timeout: float = 10,
        transport=urllib_transport,
        sleep=time.sleep,
        time_source: "BinanceClient | None" = None,
    ):
        if not 0 < int(recv_window) <= 60000:
            raise ValueError("recvWindow 必须在 1 到 60000 毫秒之间")
        self.api_key = api_key or ""
        self.api_secret = api_secret or ""
        self.base_url = base_url.rstrip("/")
        self.recv_window = int(recv_window)
        self.time_path = time_path
        self.timeout = timeout
        self.transport = transport
        self.sleep = sleep
        self.time_source = time_source
        self.offset_ms = 0

    def timestamp_ms(self) -> int:
        return int(time.time() * 1000) + self.offset_ms

    def sync_time(self) -> int:
        if self.time_source is not None:
            self.offset_ms = self.time_source.sync_time()
            return self.offset_ms
        data = self.request("GET", self.time_path, signed=False)
        server = int(data["serverTime"])
        local = int(time.time() * 1000)
        self.offset_ms = server - local
        print(f"服务器时间偏移 {self.offset_ms} ms", file=sys.stderr)
        return self.offset_ms

    def request(self, method: str, path: str, params: dict | None = None, *, signed: bool = False, _time_retry: bool = True):
        user_params = {key: value for key, value in dict(params or {}).items() if value is not None}
        headers = {"User-Agent": USER_AGENT}
        if signed:
            if not self.api_key or not self.api_secret:
                raise BinanceAPIError("缺少 BINANCE_API_KEY 或 BINANCE_API_SECRET，签名接口不会发送请求")
            user_params.pop("timestamp", None)
            user_params.pop("signature", None)
            payload_params = dict(user_params)
            payload_params["recvWindow"] = self.recv_window
            payload_params["timestamp"] = self.timestamp_ms()
            payload = encode_params(payload_params)
            query = payload + "&signature=" + sign(self.api_secret, payload)
            headers["X-MBX-APIKEY"] = self.api_key
        else:
            query = encode_params(user_params)
        try:
            data = self._send(method, path, query, headers)
        except BinanceAPIError as exc:
            if signed and exc.code == -1021 and _time_retry:
                self.sync_time()
                return self.request(method, path, user_params, signed=True, _time_retry=False)
            raise
        return data

    def _send(self, method: str, path: str, query: str, headers: dict, *, allow_429_retry: bool = True):
        url = self.base_url + path
        if query:
            url = url + "?" + query
        try:
            status, body, response_headers = self.transport(method, url, headers, self.timeout)
        except TimeoutError as exc:
            raise BinanceAPIError("请求超时，请先查单确认是否已成交，不要自动重试") from exc
        header_map = {str(key).lower(): value for key, value in dict(response_headers or {}).items()}
        if status == 429 and allow_429_retry:
            wait = _retry_after_seconds(header_map)
            print(f"触发限频，等待 {wait} 秒后重试一次", file=sys.stderr)
            self.sleep(wait)
            return self._send(method, path, query, headers, allow_429_retry=False)
        if status == 418:
            wait = header_map.get("retry-after", "")
            raise BinanceAPIError(
                f"IP 被封禁，Retry-After {wait} 秒，本次不重试",
                http_status=418,
                retry_after=str(wait),
            )
        data = _decode_body(body)
        code = _error_code(data)
        if code is not None:
            message = data.get("msg", "")
            raise BinanceAPIError(f"{code} {message}".strip(), code=code, http_status=status)
        if status >= 400:
            raise BinanceAPIError(f"HTTP {status} {body}", http_status=status)
        return data


def _retry_after_seconds(headers: dict) -> int:
    raw = headers.get("retry-after", "1")
    try:
        wait = int(float(raw))
    except (TypeError, ValueError):
        wait = 1
    return max(wait, 0)


def _decode_body(body: str):
    if body is None or body.strip() == "":
        return {}
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise BinanceAPIError("交易所返回的内容不是 JSON") from exc
