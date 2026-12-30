"""Gate USDT 선물 REST 클라이언트 (필요한 호출만)."""
import hashlib
import hmac
import json
import time
from decimal import Decimal
from urllib.parse import urlencode

import requests

HOST = "https://api.gateio.ws"
PREFIX = "/api/v4"


class GateError(Exception):
    """거래소가 요청을 분명히 거절함 (4xx)."""

    def __init__(self, status, label, message):
        super().__init__(f"{label}: {message}" if message else label)
        self.status, self.label = status, label


class GateUncertain(Exception):
    """시간 초과·5xx. 요청이 처리됐는지 알 수 없음."""


def num(q):
    """주문 수량. 정수 계약은 문서대로 정수로, 소수 계약만 문자열로 보낸다."""
    return int(q) if q == q.to_integral_value() else format(q.normalize(), "f")


class Gate:
    def __init__(self, key, secret):
        self.key, self.secret = key, secret
        self.http = requests.Session()
        self._contracts = {}

    def _call(self, method, path, query=None, body=None):
        url, qs = PREFIX + path, urlencode(query or {})
        payload = json.dumps(body) if body is not None else ""
        ts = str(int(time.time()))
        msg = "\n".join([method, url, qs, hashlib.sha512(payload.encode()).hexdigest(), ts])
        headers = {
            "KEY": self.key, "Timestamp": ts, "Content-Type": "application/json",
            "SIGN": hmac.new(self.secret.encode(), msg.encode(), hashlib.sha512).hexdigest(),
            "X-Gate-Size-Decimal": "1",  # 소수 계약 수량(예: ETH 0.1장)을 잘리지 않게 받는다
        }
        try:
            r = self.http.request(method, HOST + url + ("?" + qs if qs else ""),
                                  data=payload or None, headers=headers, timeout=10)
            data = r.json()
        except (requests.RequestException, ValueError) as e:
            raise GateUncertain(type(e).__name__) from None
        if r.status_code >= 500:
            raise GateUncertain(f"HTTP {r.status_code}")
        if r.status_code >= 400:
            raise GateError(r.status_code, data.get("label", "ERROR"),
                            data.get("message") or data.get("detail") or "")
        return data

    def account(self):
        return self._call("GET", "/futures/usdt/accounts")

    def contract(self, name):
        old = self._contracts.get(name)
        if old and time.time() - old[0] < 3600:
            return old[1]
        c = self._call("GET", f"/futures/usdt/contracts/{name}")
        smin = Decimal(str(c.get("order_size_min") or 1))
        info = {
            "mult": Decimal(str(c["quanto_multiplier"])),
            "tick": Decimal(str(c["order_price_round"])),
            "step": smin if c.get("enable_decimal") and smin > 0 else Decimal(1),
        }
        self._contracts[name] = (time.time(), info)
        return info

    def positions(self):
        """{(contract, side): position}. 헤지 모드의 열린 포지션."""
        out = {}
        for p in self._call("GET", "/futures/usdt/positions", {"holding": "true"}):
            side = {"dual_long": "long", "dual_short": "short"}.get(p.get("mode"))
            if side and Decimal(str(p["size"])) != 0:
                out[(p["contract"], side)] = p
        return out

    def mark(self, contract):
        t = self._call("GET", "/futures/usdt/tickers", {"contract": contract})
        return Decimal(str(t[0]["mark_price"]))

    def last(self, contract):
        t = self._call("GET", "/futures/usdt/tickers", {"contract": contract})
        return Decimal(str(t[0]["last"]))

    def fills(self, since, until):
        """기간 안의 내 체결 전부. 다 못 받으면 예외를 낸다 (장부가 틀어지지 않게)."""
        out, limit = [], 100
        for page in range(300):
            rows = self._call("GET", "/futures/usdt/my_trades_timerange", {
                "from": int(since), "to": int(until), "limit": limit, "offset": page * limit})
            out += rows
            if len(rows) < limit:
                return out
        raise GateUncertain("체결 내역이 너무 많음 (HISTORY_DAYS를 줄이세요)")

    def open_orders(self, contract=None):
        """대기 중인 지정가. contract 가 없으면 모든 코인."""
        out, limit = [], 100
        only = {"contract": contract} if contract else {}
        for page in range(20):
            rows = self._call("GET", "/futures/usdt/orders", {
                "status": "open", "limit": limit, "offset": page * limit, **only})
            out += rows
            if len(rows) < limit:
                break
        return out

    def trigger_orders(self, contract=None):
        """대기 중인 예약 주문(TP/SL). contract 가 없으면 모든 코인."""
        out, limit = [], 100
        only = {"contract": contract} if contract else {}
        for page in range(20):
            rows = self._call("GET", "/futures/usdt/price_orders", {
                "status": "open", "limit": limit, "offset": page * limit, **only})
            out += rows
            if len(rows) < limit:
                break
        return out

    def place_stop(self, contract, side, qty, price):
        """최근 체결가가 price 에 닿으면 side 포지션을 qty(장)만큼 시장가로 줄이는 손절."""
        assert qty > 0
        return self._call("POST", "/futures/usdt/price_orders", body={
            "initial": {"contract": contract, "size": num(-qty if side == "long" else qty),
                        "price": "0", "tif": "ioc", "reduce_only": True},
            "trigger": {"strategy_type": 0, "price_type": 0, "price": format(price, "f"),
                        "rule": 2 if side == "long" else 1},
            "order_type": f"plan-close-{side}-position"})

    def cancel_trigger(self, tid):
        return self._call("DELETE", f"/futures/usdt/price_orders/{tid}")

    def amend(self, oid, size=None, price=None):
        """대기 주문 수정. size 는 이미 체결된 양을 포함한 전체 수량(부호 포함)."""
        body = {}
        if size is not None:
            body["size"] = num(size)
        if price is not None:
            body["price"] = format(price, "f")
        return self._call("PUT", f"/futures/usdt/orders/{oid}", body=body)

    def trigger_order(self, tid):
        return self._call("GET", f"/futures/usdt/price_orders/{tid}")

    def order(self, oid):
        return self._call("GET", f"/futures/usdt/orders/{oid}")

    def cancel(self, oid):
        return self._call("DELETE", f"/futures/usdt/orders/{oid}")

    def close_order(self, contract, side, qty, price, text):
        """side 포지션을 qty(장)만큼 줄이는 주문. price=None 이면 시장가. 항상 reduce_only."""
        assert qty > 0
        size = -qty if side == "long" else qty
        return self._call("POST", "/futures/usdt/orders", body={
            "contract": contract, "size": num(size),
            "price": "0" if price is None else format(price, "f"),
            "tif": "ioc" if price is None else "gtc",
            "reduce_only": True, "text": text})
