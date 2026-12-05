"""토스증권 Open API 비공식 파이썬 클라이언트. 토큰, 호출 간격, 재시도, 오류 해석을 한곳에서 처리한다.

토큰과 client_secret은 화면·로그·기록에 남기지 않는다.
"""
import json
import time
from pathlib import Path

import requests

BASE_URL = "https://openapi.tossinvest.com"
TOKEN_PATH = Path.home() / ".cache" / "tossinvest-client" / "token.json"  # 접근 토큰 저장 위치

# 경로별 최소 호출 간격(초). 토스 문서의 그룹별 초당 한도 기준, 최장 접두어로 찾는다.
INTERVALS = {
    "/oauth2/token": 1 / 5,
    "/api/v1/candles": 1 / 20,
    "/api/v1/stocks/all": 1.0,
    "/api/v1/stocks": 1 / 5,
    "/api/v1/accounts": 1.0,
    "/api/v1/holdings": 1 / 5,
    "/api/v1/prices": 1 / 15,
    "/api/v1/buying-power": 1 / 3,
    "/api/v1/orders": 1 / 10,
    "/api/v1/exchange-rate": 1 / 3,
}
DEFAULT_INTERVAL = 1 / 5
REISSUE_CODES = {"invalid-token", "token-revoked", "token-expired"}
CHUNK = 200  # prices, stocks 한 번에 넘길 수 있는 종목 수


class TossError(Exception):
    def __init__(self, status: int, code: str, message: str = "", data: dict | None = None):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message, self.data = status, code, message, data or {}


def _error(resp) -> TossError:
    try:
        body = resp.json() or {}
    except ValueError:
        body = {}
    err = body.get("error")
    data = None
    if isinstance(err, dict):
        code, message = err.get("code", "http-error"), err.get("message", "")
        data = err.get("data") if isinstance(err.get("data"), dict) else None
    elif isinstance(err, str):  # OAuth 표준 형식 {"error": "...", "error_description": "..."}
        code, message = err, body.get("error_description", "")
    else:
        code, message = "http-error", ""
    if resp.status_code == 403 and code in ("ip-not-allowed", "access_denied"):
        message = f"{message} — 토스증권 PC 웹 → 설정 → Open API → 허용 IP 관리에 이 PC의 인터넷 주소를 등록하세요"
    return TossError(resp.status_code, code, message, data)


class TossClient:
    def __init__(self, client_id: str, client_secret: str, token_path: Path = TOKEN_PATH,
                 session=None, sleep=time.sleep, clock=time.time):
        self._id, self._secret, self._token_path = client_id, client_secret, Path(token_path)
        self._session = session or requests.Session()
        self._sleep, self._clock = sleep, clock
        self._last: dict[str, float] = {}
        self._account_seq: int | None = None

    # ── 내부 ──
    def _throttle(self, path: str) -> None:
        key = max((p for p in INTERVALS if path.startswith(p)), key=len, default="")
        wait = self._last.get(key, float("-inf")) + INTERVALS.get(key, DEFAULT_INTERVAL) - self._clock()
        if wait > 0:
            self._sleep(wait)
        self._last[key] = self._clock()

    def _send(self, method: str, path: str, retry: bool = True, **kw):
        """429·5xx·네트워크 오류는 쉬었다가 다시 보낸다. 주문은 clientOrderId가 있어 다시 보내도 한 번만 처리된다.
        retry=False(정정·취소: 같은 요청을 알아볼 번호가 없음)면 5xx·네트워크 오류는 바로 돌려준다(429는 처리 안 된 것이라 다시 보냄)."""
        for attempt in range(1, 6):
            self._throttle(path)
            try:
                resp = self._session.request(method, BASE_URL + path, timeout=30, **kw)
            except requests.RequestException as e:
                if attempt >= 3 or not retry:
                    raise TossError(0, "network", type(e).__name__) from None
                self._sleep(attempt)
                continue
            if resp.status_code == 429 and attempt < 5:
                self._sleep(float(resp.headers.get("Retry-After", 1)) * attempt)
                continue
            if resp.status_code >= 500 and attempt < 3 and retry:
                self._sleep(attempt)
                continue
            return resp
        return resp

    def _token(self, force: bool = False) -> str:
        if not force:
            try:
                saved = json.loads(self._token_path.read_text(encoding="utf-8"))
                if saved["expires_at"] - 300 > self._clock():
                    return saved["access_token"]
            except (OSError, ValueError, KeyError):
                pass
        resp = self._send("POST", "/oauth2/token", data={
            "grant_type": "client_credentials", "client_id": self._id, "client_secret": self._secret})
        if resp.status_code >= 400:
            raise _error(resp)
        body = resp.json()
        self._token_path.parent.mkdir(parents=True, exist_ok=True)
        self._token_path.write_text(json.dumps({
            "access_token": body["access_token"],
            "expires_at": self._clock() + float(body.get("expires_in", 3600)),
        }), encoding="utf-8")
        return body["access_token"]

    def _call(self, method: str, path: str, params=None, body=None, account: bool = False, retry: bool = True):
        headers = {}
        if account:
            headers["X-Tossinvest-Account"] = str(self._account())
        for force in (False, True):
            headers["Authorization"] = f"Bearer {self._token(force)}"
            resp = self._send(method, path, retry, params=params, json=body, headers=headers)
            if resp.status_code != 401 or force or _error(resp).code not in REISSUE_CODES:
                break
        if resp.status_code >= 400:
            raise _error(resp)
        return resp.json().get("result")

    def _account(self) -> int:
        if self._account_seq is None:
            brokerage = [a for a in self.accounts() if a.get("accountType") == "BROKERAGE"]
            if not brokerage:
                raise TossError(0, "no-brokerage-account", "종합 위탁 계좌를 찾지 못했습니다")
            self._account_seq = brokerage[0]["accountSeq"]
        return self._account_seq

    def _chunked(self, path: str, symbols: list[str]) -> list[dict]:
        out = []
        for i in range(0, len(symbols), CHUNK):
            out += self._call("GET", path, params={"symbols": ",".join(symbols[i:i + CHUNK])}) or []
        return out

    # ── 조회 ──
    def accounts(self) -> list[dict]:
        return self._call("GET", "/api/v1/accounts") or []

    def holdings(self) -> dict:
        return self._call("GET", "/api/v1/holdings", account=True)

    def buying_power(self, currency: str) -> float:
        return float(self._call("GET", "/api/v1/buying-power", params={"currency": currency},
                                account=True)["cashBuyingPower"])

    def prices(self, symbols: list[str]) -> list[dict]:
        return self._chunked("/api/v1/prices", symbols)

    def candles(self, symbol: str, count: int = 200, before: str | None = None, interval: str = "1d") -> dict:
        params = {"symbol": symbol, "interval": interval, "count": count}
        if before:
            params["before"] = before
        return self._call("GET", "/api/v1/candles", params=params)

    def market_calendar(self, market: str) -> dict:
        return self._call("GET", f"/api/v1/market-calendar/{market.upper()}")

    def open_orders(self, symbol: str) -> list[dict]:
        result = self._call("GET", "/api/v1/orders", params={"status": "OPEN", "symbol": symbol}, account=True)
        return (result or {}).get("orders") or []

    def orderbook(self, symbol: str) -> dict:
        return self._call("GET", "/api/v1/orderbook", params={"symbol": symbol})

    def stocks_all(self, exchange: str) -> list[dict]:
        return self._call("GET", "/api/v1/stocks/all", params={"market": exchange}) or []

    def stocks(self, symbols: list[str]) -> list[dict]:
        return self._chunked("/api/v1/stocks", symbols)

    def upper_limit(self, symbol: str) -> float | None:
        """당일 상한가. 미국처럼 가격제한이 없으면 None."""
        value = self._call("GET", "/api/v1/price-limits", params={"symbol": symbol}).get("upperLimitPrice")
        return float(value) if value else None

    def warnings(self, symbol: str) -> list[dict]:
        result = self._call("GET", f"/api/v1/stocks/{symbol}/warnings")
        # 스펙에서 응답을 감싼 형태를 확인하지 못해 두 형태 모두 받는다
        return result.get("warnings", []) if isinstance(result, dict) else (result or [])

    def usd_krw(self) -> float:
        result = self._call("GET", "/api/v1/exchange-rate", params={"baseCurrency": "USD", "quoteCurrency": "KRW"})
        rate = float(result["rate"])
        if not 500 <= rate <= 3000:  # 돈 계산에 쓰는 값이라 말이 안 되면 멈춘다
            raise TossError(0, "bad-exchange-rate", f"환율 값이 이상합니다: {rate}")
        return rate

    # ── 주문 ──
    def place_order(self, symbol: str, side: str, quantity: int, client_order_id: str,
                    price: str | None = None) -> str:
        body = {"symbol": symbol, "side": side, "orderType": "MARKET", "quantity": str(quantity),
                "clientOrderId": client_order_id}
        if price is not None:
            body.update(orderType="LIMIT", price=price)
        return self._call("POST", "/api/v1/orders", body=body, account=True)["orderId"]

    def modify_order(self, order_id: str, price: str | None) -> str:
        """정정하면 새 주문번호가 나온다."""
        body = {"orderType": "LIMIT", "price": price} if price is not None else {"orderType": "MARKET"}
        return self._call("POST", f"/api/v1/orders/{order_id}/modify", body=body, account=True, retry=False)["orderId"]

    def cancel_order(self, order_id: str) -> str:
        """취소 응답의 orderId도 새로 발급된 번호다."""
        return self._call("POST", f"/api/v1/orders/{order_id}/cancel", body={}, account=True, retry=False)["orderId"]
