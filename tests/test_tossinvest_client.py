"""실행: python tests/test_tossinvest_client.py  (인터넷 없이 가짜 응답으로 시험)"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tossinvest_client import TossClient, TossError  # noqa: E402

TOKEN = {"access_token": "T1", "token_type": "Bearer", "expires_in": 86400}
ACCOUNTS = {"result": [{"accountNo": "x", "accountSeq": 7, "accountType": "PENSION_SAVINGS"},
                       {"accountNo": "y", "accountSeq": 1, "accountType": "BROKERAGE"}]}


class Resp:
    def __init__(self, status, body, headers=None):
        self.status_code, self.body, self.headers = status, body, headers or {}

    def json(self):
        return self.body


class FakeSession:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.responses.pop(0)


def client(*responses, token_dir=None):
    session = FakeSession(*responses)
    sleeps = []
    t = [1000.0]

    def clock():  # 호출마다 10초씩 흐르게 해서 호출 간격 조절로는 쉬지 않게
        t[0] += 10
        return t[0]

    path = Path(token_dir or tempfile.mkdtemp()) / "token.json"
    return TossClient("cid", "SECRET", path, session=session, sleep=sleeps.append, clock=clock), session, sleeps


def auth(call):
    return call[2]["headers"]["Authorization"]


# test_token_cached
d = tempfile.mkdtemp()
c, s, _ = client(Resp(200, TOKEN), Resp(200, {"result": [1]}), Resp(200, {"result": [2]}), token_dir=d)
assert c.prices(["005930"]) == [1] and c.prices(["005930"]) == [2]
assert [call[1].endswith("/oauth2/token") for call in s.calls] == [True, False, False]
assert s.calls[0][2]["data"]["grant_type"] == "client_credentials"
assert auth(s.calls[1]) == "Bearer T1"
assert "SECRET" not in (Path(d) / "token.json").read_text()
c2, s2, _ = client(Resp(200, {"result": [3]}), token_dir=d)       # 새 실행도 저장된 토큰 재사용
assert c2.prices(["005930"]) == [3] and len(s2.calls) == 1

# test_token_revoked_reissues_once
c, s, _ = client(Resp(200, TOKEN), Resp(401, {"error": {"code": "token-revoked"}}),
                 Resp(200, {**TOKEN, "access_token": "T2"}), Resp(200, {"result": [1]}))
assert c.prices(["A"]) == [1] and auth(s.calls[-1]) == "Bearer T2"
c, s, _ = client(Resp(200, TOKEN), Resp(401, {"error": {"code": "token-revoked"}}),
                 Resp(200, TOKEN), Resp(401, {"error": {"code": "token-revoked"}}))
try:
    c.prices(["A"])
    raise AssertionError("두 번 연속 401이면 오류여야 함")
except TossError as e:
    assert e.status == 401 and e.code == "token-revoked"

# test_429_waits_retry_after
c, s, sleeps = client(Resp(200, TOKEN), Resp(429, {"error": {"code": "rate-limit-exceeded"}}, {"Retry-After": "2"}),
                      Resp(200, {"result": [1]}))
assert c.prices(["A"]) == [1] and 2.0 in sleeps

# 5xx는 다시 시도
c, s, _ = client(Resp(200, TOKEN), Resp(500, {}), Resp(200, {"result": [1]}))
assert c.prices(["A"]) == [1]

# test_error_body_parsed
c, s, _ = client(Resp(200, TOKEN), Resp(409, {"error": {"code": "opposite-pending-order-exists", "message": "m"}}))
try:
    c.prices(["A"])
    raise AssertionError("409는 오류여야 함")
except TossError as e:
    assert e.status == 409 and e.code == "opposite-pending-order-exists" and e.message == "m"

# 허용 IP 안내
c, s, _ = client(Resp(200, TOKEN), Resp(403, {"error": {"code": "ip-not-allowed", "message": "x"}}))
try:
    c.prices(["A"])
    raise AssertionError("403은 오류여야 함")
except TossError as e:
    assert "허용 IP" in str(e)

# test_account_header
c, s, _ = client(Resp(200, TOKEN), Resp(200, ACCOUNTS), Resp(200, {"result": {"items": []}}))
assert c.holdings() == {"items": []}
assert s.calls[-1][2]["headers"]["X-Tossinvest-Account"] == "1"

# test_order_body
c, s, _ = client(Resp(200, TOKEN), Resp(200, ACCOUNTS),
                 Resp(200, {"result": {"orderId": "O1", "clientOrderId": "20261105-kr-005930-BUY"}}))
assert c.place_order("005930", "BUY", 5, "20261105-kr-005930-BUY") == "O1"
method, url, kw = s.calls[-1]
assert method == "POST" and url.endswith("/api/v1/orders")
assert kw["json"] == {"symbol": "005930", "side": "BUY", "orderType": "MARKET", "quantity": "5",
                      "clientOrderId": "20261105-kr-005930-BUY"}

# test_usd_krw_sanity
c, s, _ = client(Resp(200, TOKEN), Resp(200, {"result": {"rate": "1400.5", "midRate": "1395"}}))
assert c.usd_krw() == 1400.5
c, s, _ = client(Resp(200, TOKEN), Resp(200, {"result": {"rate": "1.4"}}))
try:
    c.usd_krw()
    raise AssertionError("말이 안 되는 환율은 거부해야 함")
except TossError:
    pass

# 상한가: 국내는 숫자, 미국은 가격제한이 없어 None
c, s, _ = client(Resp(200, TOKEN), Resp(200, {"result": {"upperLimitPrice": "123400", "currency": "KRW"}}),
                 Resp(200, {"result": {"upperLimitPrice": None, "currency": "USD"}}))
assert c.upper_limit("000001") == 123_400.0 and s.calls[1][2]["params"] == {"symbol": "000001"}
assert c.upper_limit("AAPL") is None

# 봉 단위: 기본은 일봉, 1분봉도 받을 수 있음
c, s, _ = client(Resp(200, TOKEN), Resp(200, {"result": {"candles": []}}), Resp(200, {"result": {"candles": []}}))
c.candles("005930")
c.candles("005930", 200, "2026-03-10T11:00:00+09:00", interval="1m")
assert s.calls[1][2]["params"]["interval"] == "1d" and s.calls[2][2]["params"]["interval"] == "1m", s.calls

# 200개씩 나눠 조회
c, s, _ = client(Resp(200, TOKEN), Resp(200, {"result": [1]}), Resp(200, {"result": [2]}), Resp(200, {"result": [3]}))
assert c.prices([str(i) for i in range(450)]) == [1, 2, 3]
assert s.calls[1][2]["params"]["symbols"].count(",") == 199

# warnings가 목록이든 {"warnings": [...]}든 목록으로
c, s, _ = client(Resp(200, TOKEN), Resp(200, {"result": {"warnings": [{"warningType": "OVERHEATED"}]}}),
                 Resp(200, {"result": [{"warningType": "VI_STATIC"}]}))
assert c.warnings("A")[0]["warningType"] == "OVERHEATED" and c.warnings("B")[0]["warningType"] == "VI_STATIC"

# test_calendar_and_open_orders
c, s, _ = client(Resp(200, TOKEN), Resp(200, {"result": {"today": {"date": "2026-11-05"}}}))
assert c.market_calendar("us") == {"today": {"date": "2026-11-05"}}
assert s.calls[-1][1].endswith("/api/v1/market-calendar/US")
c, s, _ = client(Resp(200, TOKEN), Resp(200, ACCOUNTS),
                 Resp(200, {"result": {"orders": [{"orderId": "o", "symbol": "AAA", "side": "SELL"}]}}))
assert c.open_orders("AAA") == [{"orderId": "o", "symbol": "AAA", "side": "SELL"}]
assert s.calls[-1][2]["params"] == {"status": "OPEN", "symbol": "AAA"} and "X-Tossinvest-Account" in s.calls[-1][2]["headers"]

# 지정가 주문 본문, 호가, 정정(새 번호), 오류 data
c, s, _ = client(Resp(200, TOKEN), Resp(200, ACCOUNTS), Resp(200, {"result": {"orderId": "O2"}}))
assert c.place_order("AAPL", "SELL", 3, "cid-1", price="98.01") == "O2"
assert s.calls[-1][2]["json"] == {"symbol": "AAPL", "side": "SELL", "orderType": "LIMIT", "quantity": "3",
                                  "clientOrderId": "cid-1", "price": "98.01"}
c, s, _ = client(Resp(200, TOKEN), Resp(200, {"result": {"bids": [{"price": "99.5", "volume": "3"}], "asks": []}}))
assert c.orderbook("AAPL")["bids"][0]["price"] == "99.5"
assert s.calls[-1][1].endswith("/api/v1/orderbook") and s.calls[-1][2]["params"] == {"symbol": "AAPL"}
c, s, _ = client(Resp(200, TOKEN), Resp(200, ACCOUNTS), Resp(200, {"result": {"orderId": "NEW"}}),
                 Resp(200, {"result": {"orderId": "NEW2"}}))
assert c.modify_order("OLD", "97.00") == "NEW"
assert s.calls[-1][1].endswith("/api/v1/orders/OLD/modify") and s.calls[-1][2]["json"] == {"orderType": "LIMIT", "price": "97.00"}
assert "X-Tossinvest-Account" in s.calls[-1][2]["headers"]
assert c.modify_order("NEW", None) == "NEW2" and s.calls[-1][2]["json"] == {"orderType": "MARKET"}
c, s, _ = client(Resp(200, TOKEN), Resp(200, ACCOUNTS), Resp(422, {"error": {
    "code": "order-hours-closed", "message": "m", "data": {"retryAfterAt": "2026-01-02T09:00:00+09:00"}}}))
try:
    c.place_order("AAPL", "SELL", 1, "cid-2", price="1.00")
    raise AssertionError("TossError 기대")
except TossError as e:
    assert e.status == 422 and e.data == {"retryAfterAt": "2026-01-02T09:00:00+09:00"}
assert TossError(400, "x").data == {}

# 정정·취소는 같은 요청을 알아볼 번호가 없어 5xx면 다시 보내지 않음(한 번만 보냄)
c, s, _ = client(Resp(200, TOKEN), Resp(200, ACCOUNTS), Resp(500, {}), Resp(200, {"result": {"orderId": "NEW"}}))
try:
    c.modify_order("OLD", None)
    raise AssertionError("TossError 기대")
except TossError as e:
    assert e.status == 500
assert sum(call[1].endswith("/modify") for call in s.calls) == 1, s.calls
# 취소: 경로, 계좌 헤더, 빈 JSON 본문, 새 번호
c, s, _ = client(Resp(200, TOKEN), Resp(200, ACCOUNTS), Resp(200, {"result": {"orderId": "C1"}}))
assert c.cancel_order("O7") == "C1"
method, url, kw = s.calls[-1]
assert method == "POST" and url.endswith("/api/v1/orders/O7/cancel") and kw["json"] == {}
assert "X-Tossinvest-Account" in kw["headers"]
