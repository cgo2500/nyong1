"""Gate 손매매 포지션 관리 텔레그램 봇. 실행: python bot.py"""
import html
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation

import requests

from gate import Gate, GateError, GateUncertain
from ledger import D0, MANUAL_TEXTS, OWN, Ledger, classify, split_fill

log = logging.getLogger("manual-bot")
SYNC_SEC = 5
CONFIRM_SEC = 60
KST = timezone(timedelta(hours=9))
KO = {"long": "롱", "short": "숏"}
HELP = """<b>손매매 포지션 관리</b>
아래 버튼을 누르세요. 버튼이 안 보이면 입력창 옆 네모 아이콘을 누르면 나옵니다.

📌 포지션 – 평단·손익, 시장가·지정가·전체 청산, 손절 설정
📊 총손익 – 손매매 전체 합산 (기간별·코인별)
📋 대기 주문 – 손매매 지정가 수정·취소, TP/SL 보기
📝 장부 수정 – 수량·평단 고치기 (주문은 안 나감)

지정가 청산은 수량 버튼(25~100%)을 고른 뒤 가격만 보냅니다.
예: <code>98500</code> · <code>+2%</code> (평단에서 2% 이익인 가격)
손절은 <code>95000</code> · <code>-2%</code> 처럼 보냅니다. 손매매 수량만큼만 걸리고, 수량이 바뀌면 따라갑니다."""

SET_HELP = """<b>장부 수정</b> (주문은 안 나감)
<code>코인 방향 수량 평단</code>을 보내 주세요. 수량은 코인 개수입니다.
예: <code>BTC 롱 0.05 96000</code>
장부에서 지우기: <code>BTC 롱 0</code>"""
# 채팅창 아래에 항상 보이는 버튼 -> 명령
MENU = {"📌 포지션": "/pos", "📊 총손익": "/pnl", "📋 대기 주문": "/orders",
        "📝 장부 수정": "/set", "❓ 도움말": "/help"}
MENU_ROWS = [["📌 포지션", "📊 총손익"], ["📋 대기 주문", "📝 장부 수정"], ["❓ 도움말"]]


class UserError(Exception):
    """사용자에게 그대로 보여줄 오류."""


def fmt(d, places=None):
    if places is not None:
        return f"{d:,.{places}f}"
    s = f"{d:,f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def price_str(d):
    """평단처럼 자릿수가 긴 가격을 유효숫자 7자리로."""
    return fmt(d if d == 0 else d.quantize(Decimal(1).scaleb(min(0, d.adjusted() - 6))))


def money(d):
    return f"{'+' if d >= 0 else '-'}${abs(d):,.2f}"


def floor_step(q, step):
    return (q / step).to_integral_value(ROUND_DOWN) * step


def order_kind(o):
    """대기 주문 -> (방향, 청산인지). 포지션 전체 청산은 방향을 모를 수 있다(None)."""
    size, auto = Decimal(str(o["size"])), o.get("auto_size") or ""
    if o.get("is_reduce_only") or o.get("is_close"):
        return ("short" if size > 0 or "short" in auto else "long" if size < 0 or "long" in auto else None), True
    return ("long" if size > 0 else "short"), False


def kind_ko(o):
    side, closing = order_kind(o)
    return f"{KO.get(side, '')} {'청산' if closing else '진입'}".strip()


def number(s):
    try:
        d = Decimal(s.replace(",", ""))
    except InvalidOperation:
        raise UserError(f"숫자가 아닙니다: {s}")
    if not d.is_finite() or d < 0:
        raise UserError(f"쓸 수 없는 숫자입니다: {s}")
    return d


class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"
        self.http = requests.Session()

    def call(self, method, timeout=15, **params):
        try:
            r = self.http.post(self.base + method, json=params, timeout=timeout).json()
        except (requests.RequestException, ValueError) as e:
            # 예외 문구에는 토큰이 든 URL 이 있으므로 종류만 남긴다
            log.warning("telegram %s: %s", method, type(e).__name__)
            return None
        if not r.get("ok"):
            log.warning("telegram %s: %s", method, r.get("description"))
            return None
        return r["result"]


class Bot:
    def __init__(self, gate, tg, ledger, user_id, live=False, history_days=7, rebate_pct=0):
        self.gate, self.tg, self.led = gate, tg, ledger
        self.uid, self.live, self.history = user_id, live, history_days
        self.rebate = Decimal(rebate_pct) / 100  # 낸 수수료 중 페이백으로 돌려받는 비율
        self.confirms = {}   # token -> (만료, 함수)
        self.awaiting = None  # 입력을 기다리는 (만료, 받은 글을 처리할 함수)
        self.fit_fail = set()
        self.warned = set()
        self.origins = {}     # 예약 주문 체결의 text -> 분류
        self.origin_fail = {}  # text -> 조회 실패 횟수
        self.sync_fail = 0

    # --- 화면 ---
    def send(self, text, buttons=None, ask=None):
        p = {"chat_id": self.uid, "text": text, "parse_mode": "HTML"}
        if buttons:
            p["reply_markup"] = {"inline_keyboard": [
                [{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
        elif ask:  # 입력창을 열고 안내 문구를 띄운다
            p["reply_markup"] = {"force_reply": True, "input_field_placeholder": ask}
        else:  # 텔레그램 앱이 메뉴를 접는 일이 있어 메시지마다 다시 붙인다
            p["reply_markup"] = {"keyboard": [[{"text": t} for t in row] for row in MENU_ROWS],
                                 "resize_keyboard": True, "is_persistent": True}
        return self.tg.call("sendMessage", **p)

    def confirm(self, text, action):
        now = time.time()
        self.confirms = {k: v for k, v in self.confirms.items() if v[0] > now}
        tok = secrets.token_hex(6)
        self.confirms[tok] = (now + CONFIRM_SEC, action)
        mode = "" if self.live else "\n🧪 모의 모드: 실제 주문은 나가지 않습니다."
        self.send(f"{text}{mode}\n<i>{CONFIRM_SEC}초 안에 눌러 주세요.</i>",
                  [[("✅ 실행", f"ok:{tok}"), ("취소", f"no:{tok}")]])

    def mult(self, contract):
        return self.gate.contract(contract)["mult"]

    def coins(self, contract, qty):
        return f"{fmt(qty * self.mult(contract))} {contract.split('_')[0]}"

    # --- 동기화 ---
    def sync(self):
        """체결·주문 상태를 가져와 장부를 맞춘다. 실패하면 예외."""
        now = time.time()
        cursor = self.led.meta("cursor")
        first = cursor is None
        since = now - self.history * 86400 if first else float(cursor) - 300
        for o in self.led.active_orders():
            self.refresh_order(o)
        gone = self.refresh_stops()
        # 주문 상태를 먼저, 체결을 나중에 읽어야 '체결됐는데 장부에 없는' 양이 예약으로 잡힌다
        rows = self.gate.fills(since, now + 60)
        texts = {r.get("text") or "" for r in rows}
        new = self.led.add_fills(rows, {t: self.origin(t) for t in texts if t.startswith("ao-")})
        self.led.meta("cursor", now)
        if first:
            if n := len([f for f in new if f["cls"] == "unknown"]):
                self.send(f"지난 {self.history}일에 출처가 불분명한 체결이 {n}건 있어 장부에서 뺐습니다. "
                          "/pos 값이 다르면 /set 으로 고쳐 주세요.")
        elif new:
            self.notify_fills(new)
        self.trim_orders()
        if gone:
            led = self.led.positions(self.mult)
            for s, why in gone:
                if (p := led.get((s["contract"], s["side"]))) and p.qty:
                    self.send(f"⚠️ {s['contract']} {KO[s['side']]} 손절 {fmt(Decimal(s['price']))} 이 없어졌습니다 "
                              f"({html.escape(why)}). 필요하면 /pos 에서 다시 설정해 주세요.")
        self.fit_stops()

    def origin(self, text):
        """예약 주문(TP/SL) 체결 'ao-<번호>' 를 누가 걸었는지 원래 예약에서 찾는다."""
        if self.led.is_mine(text):
            return "manual"
        if text not in self.origins:
            try:
                r = self.gate.trigger_order(text[3:])
                self.origins[text] = classify((r.get("initial") or {}).get("text"), self.led.manual_texts)
            except (GateError, GateUncertain) as e:
                gone = isinstance(e, GateError) and e.status in (400, 404)
                n = self.origin_fail[text] = self.origin_fail.get(text, 0) + 1
                if not gone and n < 3:
                    raise  # 일시 오류: 이번 동기화를 멈추고 다음에 다시 조회한다
                self.origins[text] = "unknown"  # 못 찾으면 사용자에게 묻는다
        return self.origins[text]

    def refresh_order(self, o):
        try:
            r = self.gate.order(o["oid"] or o["text"])
        except GateError as e:
            # 접수 여부를 몰랐던 주문이 1분 뒤에도 없으면 접수되지 않은 것
            if e.status == 404 and time.time() - o["ts"] > 60:
                self.led.update_order(o["text"], None, o["left_"], False)
                self.send(f"⚠️ {o['contract']} 청산 주문을 거래소에서 찾을 수 없습니다. "
                          "체결 여부를 Gate 앱에서 확인해 주세요.")
            return
        left, done = self.save_order(o, r)
        if done and left and Decimal(o["price"]) > 0:
            self.send(f"ℹ️ {o['contract']} {KO[o['side']]} 지정가 청산 {fmt(Decimal(o['price']))} 이 "
                      f"취소됐습니다 (남은 {self.coins(o['contract'], left)}, 사유 {r.get('finish_as')}).")

    def save_order(self, o, r):
        """거래소의 주문 상태를 장부에 옮긴다. 지정가는 앱에서 고칠 수도 있어 수량·가격도 맞춘다."""
        left, done = abs(Decimal(str(r["left"]))), r["status"] == "finished"
        now = {}
        if Decimal(o["price"]) > 0:
            now = {"qty": abs(Decimal(str(r["size"]))), "price": Decimal(str(r["price"]))}
        self.led.update_order(o["text"], r["id"], left, not done, **now)
        return left, done

    # --- 손절 ---
    def refresh_stops(self):
        """이 봇이 건 손절의 상태를 읽는다. 발동 없이 없어진 것 [(손절, 사유)] 를 돌려준다."""
        gone = []
        for s in self.led.active_stops():
            if not s["id"]:
                self.find_stop(s)
                continue
            try:
                r = self.gate.trigger_order(s["id"])
            except GateError as e:
                if e.status != 404:
                    raise
                r = {"status": "finished", "finish_as": "찾을 수 없음"}
            if r["status"] not in ("finished", "invalid"):
                continue
            if r.get("finish_as") == "succeeded":
                # 발동으로 생긴 시장가 주문을 이 봇의 주문으로 올려, 체결이 장부에 잡힐 때까지 그 양을 뺀다
                self.led.add_order(f"ao-{s['id']}", s["contract"], s["side"], Decimal(s["qty"]), None,
                                   r.get("trade_id") or None)
                self.send(f"🛑 {s['contract']} {KO[s['side']]} 손절 {fmt(Decimal(s['price']))} 이 발동했습니다.")
            else:
                gone.append((s, r.get("finish_as") or r["status"]))
            self.led.set_stop(s["key"], None, False)
        return gone

    def find_stop(self, s):
        """응답을 못 받은 손절이 실제로 걸렸는지 찾는다."""
        known = {r["id"] for r in self.led.db.execute("SELECT id FROM stops WHERE id IS NOT NULL")}
        want = Decimal(s["qty"]) * (-1 if s["side"] == "long" else 1)
        same = [t for t in self.gate.trigger_orders(s["contract"])
                if str(t["id"]) not in known and Decimal(str(t["initial"]["size"])) == want
                and Decimal(str(t["trigger"]["price"])) == Decimal(s["price"])
                and float(t.get("create_time") or 0) >= s["ts"] - 10]
        if same:
            self.led.set_stop(s["key"], max(same, key=lambda t: float(t["create_time"]))["id"], True)
        elif time.time() - s["ts"] > 60:
            self.led.set_stop(s["key"], None, False)
            self.send(f"⚠️ {s['contract']} {KO[s['side']]} 손절 {fmt(Decimal(s['price']))} 이 걸리지 않았습니다. "
                      "/pos 에서 다시 설정해 주세요.")

    def drop_stop(self, s):
        """손절 취소. 그사이 발동했으면 False (다음 동기화가 처리한다)."""
        try:
            self.gate.cancel_trigger(s["id"])
        except GateError:
            pass  # 이미 끝난 손절. 바로 아래에서 상태를 읽는다
        r = self.gate.trigger_order(s["id"])
        if r["status"] == "open":
            raise UserError("손절이 아직 취소되지 않았습니다. 다시 시도해 주세요.")
        if r.get("finish_as") == "succeeded":
            return False
        self.led.set_stop(s["key"], None, False)
        return True

    def replace_stop(self, contract, side, qty, price):
        """새 손절을 먼저 건 뒤 옛 손절을 취소한다. 실패해도 손절이 없는 순간이 생기지 않는다."""
        old = self.led.active_stops(contract, side)
        if any(not s["id"] for s in old):
            raise UserError("앞서 건 손절이 접수됐는지 확인하는 중입니다. 잠시 뒤 다시 눌러 주세요.")
        key = secrets.token_hex(8)
        self.led.add_stop(key, contract, side, qty, price)  # 전송 전에 기록: 응답이 없어도 찾을 수 있게
        try:
            r = self.gate.place_stop(contract, side, qty, price)
        except GateError:
            self.led.set_stop(key, None, False)
            raise
        self.led.set_stop(key, r["id"], True)
        fired = [s for s in old if not self.drop_stop(s)]
        if fired:
            self.drop_stop(next(s for s in self.led.active_stops(contract, side) if s["key"] == key))
            raise UserError("바꾸는 사이 기존 손절이 발동했습니다. /pos 로 확인해 주세요.")

    def fit_stops(self):
        """손절 수량을 손매매 수량에 맞춘다. 더 크면 봇 물량을 닫고, 작으면 일부가 보호되지 않는다."""
        if not self.live:
            return
        led = self.led.positions(self.mult)
        for contract, side in {(s["contract"], s["side"]) for s in self.led.active_stops()}:
            stops = self.led.active_stops(contract, side)
            if any(not s["id"] for s in stops) or (contract, side) in self.warned:
                continue
            p = led.get((contract, side))
            want = floor_step(p.qty, Decimal(1)) if p else D0
            try:
                for s in stops[:-1]:
                    self.drop_stop(s)
                s = stops[-1]
                if want == 0:
                    if self.drop_stop(s):
                        self.send(f"ℹ️ 손매매 포지션이 끝나 {contract} {KO[side]} 손절을 취소했습니다.")
                elif Decimal(s["qty"]) != want:
                    self.replace_stop(contract, side, want, Decimal(s["price"]))
                    self.send(f"ℹ️ {contract} {KO[side]} 손절 {fmt(Decimal(s['price']))} 의 수량을 "
                              f"{self.coins(contract, want)}로 맞췄습니다.")
            except (GateError, UserError) as e:
                k = (stops[-1]["key"], str(want))
                if k not in self.fit_fail:
                    self.fit_fail.add(k)
                    self.send(f"⚠️ {contract} {KO[side]} 손절 수량을 손매매 수량에 맞추지 못했습니다: "
                              f"{html.escape(str(e))}\n/pos 에서 손절을 확인해 주세요.")

    def notify_fills(self, new):
        groups = {}
        for f in new:
            groups.setdefault((f["contract"], f["oid"]), []).append(f)
        led = self.led.positions(self.mult)
        for (contract, oid), fs in groups.items():
            total = sum(abs(Decimal(f["size"])) for f in fs)
            avg = sum(abs(Decimal(f["size"])) * Decimal(f["price"]) for f in fs) / total
            name = html.escape(contract)
            if fs[0]["cls"] == "unknown":
                self.send(f"❓ {name} 체결 {self.coins(contract, total)} @ {price_str(avg)}\n"
                          f"출처: <code>{html.escape(fs[0]['text'] or '없음')}</code>\n"
                          "예약 주문(TP/SL)이나 강제 청산일 수 있습니다. 손매매 장부에 넣을까요?",
                          [[("손매매", f"cls:{oid}:manual"), ("봇·무시", f"cls:{oid}:bot")]])
                continue
            changes = {}
            for f in fs:
                for side, ch in split_fill(Decimal(f["size"]), Decimal(f["close_size"])):
                    changes[side, ch > 0] = changes.get((side, ch > 0), D0) + abs(ch)
            for (side, opened), q in changes.items():
                p = led[contract, side]
                s = (f"{'🟢 진입' if opened else '🔵 청산'} {name} {KO[side]} "
                     f"{self.coins(contract, q)} @ {price_str(avg)}\n")
                s += (f"남은 손매매: {self.coins(contract, p.qty)} · 평단 {price_str(p.avg)}"
                      if p.qty else f"손매매 포지션 종료 · 실현 {money(p.realized)} (수수료 전)")
                if p.over and not p.realized:
                    s = (f"ℹ️ {name} {KO[side]} {self.coins(contract, q)} 를 앱에서 청산했습니다. "
                         "손매매 수량이 없어 봇 물량 청산으로 봤습니다.")
                elif p.over:
                    s += (f"\n⚠️ 손매매 수량보다 {self.coins(contract, p.over)} 더 청산됐습니다. "
                          "봇 물량이 줄었을 수 있습니다.")
                self.send(s)

    def trim_orders(self):
        """손매매 수량보다 많은 지정가 청산은 봇 물량을 깎으므로 취소한다."""
        if not self.live:
            return
        led = self.led.positions(self.mult)
        for contract, side in {(o["contract"], o["side"]) for o in self.led.active_orders()}:
            p = led.get((contract, side))
            have = p.qty if p else D0
            for o in reversed(self.led.active_orders(contract, side)):
                if self.led.reserved(contract, side) <= have:
                    break
                if Decimal(o["price"]) == 0:
                    continue
                self.cancel_own(o)
                self.send(f"ℹ️ 손매매 수량이 줄어 {contract} {KO[side]} 지정가 청산 "
                          f"{fmt(Decimal(o['price']))} 을 취소했습니다.")

    def cancel_own(self, o):
        try:
            self.gate.cancel(o["oid"] or o["text"])
        except GateError:
            pass  # 이미 끝난 주문. 바로 아래에서 상태를 다시 읽는다
        r = self.gate.order(o["oid"] or o["text"])
        if r["status"] != "finished":
            raise UserError("지정가 주문이 아직 취소되지 않았습니다. 다시 시도해 주세요.")
        self.save_order(o, r)

    # --- 수량 ---
    def app_order(self, o):
        """앱·웹에서 직접 건 손매매 주문인지."""
        oid, text = str(o["id"]), o.get("text") or ""
        if text.startswith(OWN) or oid in {r["oid"] for r in self.led.active_orders()}:
            return False
        return self.led.is_mine(oid) or classify(text, self.led.manual_texts) == "manual"

    def app_closes(self, contract, side):
        """앱·웹에서 직접 걸어 둔 이 방향의 청산 지정가."""
        out = []
        for o in self.gate.open_orders(contract):
            size = Decimal(str(o["size"]))
            if not self.app_order(o):
                continue
            if not (o.get("is_reduce_only") or o.get("is_close")):
                continue
            auto = o.get("auto_size") or ""
            if side in auto or (not auto and (size == 0 or (size < 0) == (side == "long"))):
                out.append(o)
        return out

    def state(self, contract, side):
        """(장부 포지션, 지금 청산할 수 있는 장수, 실제 포지션)"""
        p = self.led.positions(self.mult).get((contract, side))
        if not p or not p.qty:
            raise UserError(f"{contract} {KO[side]} 손매매 포지션이 없습니다.")
        actual = self.gate.positions().get((contract, side))
        real = abs(Decimal(str(actual["size"]))) if actual else D0
        used = self.led.reserved(contract, side)
        if real < p.qty - used:
            raise UserError(
                f"장부의 손매매 수량({self.coins(contract, p.qty)})이 실제 포지션"
                f"({self.coins(contract, real)})보다 많아 주문을 막았습니다.\n"
                "봇이 전체 청산을 했거나 강제 청산됐을 수 있습니다. 확인한 뒤 /set 으로 고쳐 주세요.")
        for o in self.app_closes(contract, side):
            left = abs(Decimal(str(o["left"])))
            used += left if Decimal(str(o["size"])) else p.qty
        return p, max(D0, p.qty - used), actual

    # --- 명령 ---
    def show_all(self):
        self.sync()
        led = [p for p in self.led.positions(self.mult).values() if p.qty]
        if not led:
            return self.send("손매매 포지션이 없습니다.")
        actual = self.gate.positions()
        for p in led:
            self.send(*self.card(p, actual))

    def show_pnl(self):
        """모든 손매매를 합친 손익. 실현손익은 수수료를 빼고 페이백을 더한 값."""
        self.sync()
        led, hist = self.led.replay(self.mult)
        paid = sum((h[3] for h in hist), D0)
        hist = [(ts, c, gain, fee * (1 - self.rebate)) for ts, c, gain, fee in hist]
        held = [p for p in led.values() if p.qty]
        if not hist and not held:
            return self.send("손매매 기록이 없습니다.")
        actual = self.gate.positions() if held else {}
        coins, open_pnl, short = {}, D0, False
        for p in held:
            a = actual.get((p.contract, p.side))
            mark = Decimal(str(a["mark_price"])) if a else self.gate.mark(p.contract)
            u = p.pnl(mark, self.mult(p.contract))
            open_pnl += u
            coins.setdefault(p.contract, [D0, D0])[1] += u
            short |= (abs(Decimal(str(a["size"]))) if a else D0) < p.qty
        for _, c, gain, fee in hist:
            coins.setdefault(c, [D0, D0])[0] += gain - fee
        note = f"실현은 수수료 ${paid:,.2f}를 뺀 값, 펀딩비 제외"
        if self.rebate:
            note = (f"실현은 수수료 ${paid:,.2f}를 빼고 페이백 {fmt(self.rebate * 100)}%"
                    f"(${paid * self.rebate:,.2f})를 더한 값, 펀딩비 제외")
        net = sum((h[2] - h[3] for h in hist), D0)
        total = net + open_pnl

        day = datetime.now(KST).replace(hour=0, minute=0, second=0, microsecond=0)
        spans = [("오늘", day), ("최근 7일", day - timedelta(days=6)),
                 ("이번 달", day.replace(day=1))]
        lines = [f"<b>📊 손매매 총손익</b> ({datetime.fromtimestamp(self.led.since(), KST):%Y-%m-%d}부터)",
                 f"{'🟩' if total >= 0 else '🟥'} <b>{money(total)}</b>",
                 f"실현 {money(net)} · 미실현 {money(open_pnl)}",
                 f"<i>{note}</i>",
                 "", "<b>기간별 실현</b>"]
        for name, start in spans:
            s = sum((h[2] - h[3] for h in hist if h[0] >= start.timestamp()), D0)
            lines.append(f"{name} {money(s)}")
        lines += ["", "<b>코인별</b> (실현 + 미실현)"]
        rows = sorted(coins.items(), key=lambda x: -abs(sum(x[1])))
        for c, (r, u) in rows[:20]:
            lines.append(f"{html.escape(c.removesuffix('_USDT'))} {money(r + u)}"
                         + (f" (미실현 {money(u)})" if u else ""))
        if len(rows) > 20:
            lines.append(f"그 밖 {len(rows) - 20}개 {money(sum((sum(v) for _, v in rows[20:]), D0))}")
        if short:
            lines.append("\n⚠️ 실제 포지션이 장부보다 적은 코인이 있어 미실현 손익이 틀릴 수 있습니다. /pos")
        self.send("\n".join(lines), [[("🔄 새로고침", "pnl"), ("포지션", "pos")]])

    def card(self, p, actual):
        c, a, m = p.contract, actual.get((p.contract, p.side)), self.mult(p.contract)
        mark = Decimal(str(a["mark_price"])) if a else self.gate.mark(c)
        pnl, cost = p.pnl(mark, m), p.avg * p.qty * m
        pct = pnl / cost * 100
        lines = [f"<b>{c.replace('_', '/')} {KO[p.side]}</b> · 손매매"
                 + ("" if self.live else " · 🧪 모의"),
                 f"수량 {self.coins(c, p.qty)} (${fmt(p.qty * m * mark, 0)})",
                 f"평단 {price_str(p.avg)} · 현재 {price_str(mark)}"]
        lev = Decimal(str((a or {}).get("leverage") or 0))
        if a and not lev:
            lev = Decimal(str(a.get("cross_leverage_limit") or 0))
        roi = f" · ROI {pct * lev:+.1f}% ({fmt(lev)}배)" if lev else ""
        lines.append(f"{'🟩' if pnl >= 0 else '🟥'} <b>{money(pnl)}</b> ({pct:+.2f}%{roi})")
        if p.realized:
            lines.append(f"부분청산 실현 {money(p.realized)}")
        lines.append(f"낸 수수료 ${p.fee:,.2f}")
        used = self.led.reserved(c, p.side)
        if used:
            lines.append(f"지정가 청산 대기 {self.coins(c, used)}")
        stops = self.led.active_stops(c, p.side)
        for s in stops:
            lines.append(f"🛑 손절 {fmt(Decimal(s['price']))} · {self.coins(c, Decimal(s['qty']))}"
                         + ("" if s["id"] else " (접수 확인 중)"))
        real = abs(Decimal(str(a["size"]))) if a else D0
        if real >= p.qty:
            lines.append(f"<i>계좌 합산 {self.coins(c, real)}, 그중 봇 {self.coins(c, real - p.qty)}</i>")
        else:
            lines.append(f"⚠️ 실제 포지션({self.coins(c, real)})이 장부보다 적습니다. /set 으로 고쳐 주세요.")
        k = f"{c}:{p.side}"
        return "\n".join(lines), [
            [(f"시장가 {n}%", f"m:{k}:{n}") for n in (25, 50, 75)],
            [("지정가 청산", f"l:{k}"), ("🔴 전체 청산", f"f:{k}")],
            [("🛑 손절 수정", f"s:{k}"), ("손절 취소", f"d:{k}")] if stops else [("🛑 손절 설정", f"s:{k}")],
            [("🔄 새로고침", "pos"), ("📊 총손익", "pnl")]]

    def part(self, p, pct):
        step = self.gate.contract(p.contract)["step"]
        q = floor_step(p.qty * pct / 100, step)
        if q <= 0:
            raise UserError(f"최소 주문 수량({self.coins(p.contract, step)})보다 작습니다.")
        return q

    def check(self, contract, avail, qty):
        if qty > avail:
            raise UserError(f"지금 청산할 수 있는 수량은 {self.coins(contract, avail)}입니다. "
                            "지정가 대기 주문이 있으면 /orders 에서 취소해 주세요.")

    def ask_market(self, contract, side, pct):
        self.sync()
        p, avail, a = self.state(contract, side)
        q = self.part(p, pct)
        self.check(contract, avail, q)
        mark = Decimal(str(a["mark_price"]))
        self.confirm(f"<b>{contract} {KO[side]} 시장가 청산</b>\n{self.coins(contract, q)} ({fmt(pct)}%)\n"
                     f"현재가 {price_str(mark)} 기준 {money(p.pnl(mark, self.mult(contract), q))} 예상",
                     lambda: self.execute(contract, side, q, None))

    def ask_full(self, contract, side):
        self.sync()
        p, _, a = self.state(contract, side)
        mark = Decimal(str(a["mark_price"]))
        n = len(self.led.active_orders(contract, side)) + len(self.app_closes(contract, side))
        note = f"\n대기 중인 손매매 청산 지정가 {n}건을 먼저 취소합니다." if n else ""
        if self.led.active_stops(contract, side):
            note += "\n이 봇으로 건 손절도 취소합니다."
        self.confirm(f"<b>{contract} {KO[side]} 손매매 전체 청산 (시장가)</b>\n{self.coins(contract, p.qty)}\n"
                     f"현재가 {price_str(mark)} 기준 {money(p.pnl(mark, self.mult(contract)))} 예상"
                     f"{note}\n봇 물량은 그대로 둡니다.",
                     lambda: self.full_close(contract, side, p.qty))

    def full_close(self, contract, side, seen_qty):
        if self.live:
            self.sync()
            for o in self.led.active_orders(contract, side):
                self.cancel_own(o)
            for o in self.app_closes(contract, side):
                self.gate.cancel(o["id"])
            stops = self.led.active_stops(contract, side)
            if any(not s["id"] for s in stops):
                raise UserError("앞서 건 손절이 접수됐는지 확인하는 중입니다. 잠시 뒤 다시 눌러 주세요.")
            if not all([self.drop_stop(s) for s in stops]):
                raise UserError("방금 손절이 발동했습니다. 잠시 뒤 /pos 로 확인해 주세요.")
            try:
                return self.full_close_now(contract, side, seen_qty)
            except (GateError, GateUncertain, UserError):
                if stops:
                    self.send(f"⚠️ {contract} {KO[side]} 손절은 이미 취소했습니다. "
                              "포지션이 남아 있으면 다시 설정해 주세요.")
                raise
        self.execute(contract, side, seen_qty, None)

    def full_close_now(self, contract, side, seen_qty):
        """지정가와 손절을 취소한 뒤 남은 손매매 수량을 시장가로 닫는다."""
        self.sync()
        p, avail, _ = self.state(contract, side)
        if p.qty > seen_qty:
            raise UserError("확인하는 사이 손매매 수량이 늘었습니다. 다시 눌러 주세요.")
        if avail <= 0:
            raise UserError("방금 낸 주문의 체결을 반영하는 중입니다. 잠시 뒤 /pos 로 확인해 주세요.")
        self.execute(contract, side, avail, None)
        left = [o for o in self.gate.trigger_orders(contract)
                if (o.get("initial") or {}).get("text") in self.led.manual_texts]
        if left:
            self.send(f"⚠️ 앱에서 건 {contract} TP/SL 예약 {len(left)}건이 남아 있습니다. "
                      "그대로 두면 봇 물량을 청산할 수 있으니 앱에서 확인해 주세요.")

    def wait_input(self, action):
        self.awaiting = (time.time() + 300, action)

    def parse_price(self, contract, side, ps, avg=None):
        """'98500' 또는 '+2%'(평단에서 2% 이익인 가격)를 호가 단위 가격으로."""
        if ps[-1:] == "%":
            if avg is None:
                raise UserError("진입 주문은 가격을 숫자로 보내 주세요. 예: <code>98500</code>")
            if ps[0] not in "+-":
                raise UserError("비율 가격은 +2% 나 -1% 처럼 부호를 붙여 주세요.")
            move = number(ps[1:-1]) / 100 * (1 if ps[0] == "+" else -1)
            price = avg * (1 + move * (1 if side == "long" else -1))
        else:
            price = number(ps)
        tick = self.gate.contract(contract)["tick"]
        price = ((price / tick).to_integral_value(ROUND_HALF_UP) * tick).quantize(tick)
        if price <= 0:
            raise UserError("가격이 0보다 커야 합니다.")
        return price

    # --- 손절 설정 ---
    def ask_stop_price(self, contract, side):
        self.sync()
        p, _, _ = self.state(contract, side)
        old = self.led.active_stops(contract, side)
        self.wait_input(lambda t: self.ask_stop(contract, side, t))
        now = f"\n지금 손절 {fmt(Decimal(old[-1]['price']))}" if old else ""
        self.send(f"<b>{contract} {KO[side]} 손절 {'수정' if old else '설정'}</b>\n"
                  f"평단 {price_str(p.avg)} · 현재 {price_str(self.gate.last(contract))}{now}\n"
                  "손절 가격을 입력해 주세요. <code>-2%</code> 는 평단에서 2% 손실인 가격입니다.",
                  ask="손절 가격 (예: 95000 또는 -2%)")

    def stop_plan(self, contract, side, price):
        """(장부 포지션, 손절 수량). 걸 수 없으면 오류."""
        p, _, _ = self.state(contract, side)
        qty, last = floor_step(p.qty, Decimal(1)), self.gate.last(contract)
        if qty <= 0:
            raise UserError("손절은 1계약 단위로만 걸 수 있어 이 수량에는 설정할 수 없습니다.")
        if price >= last if side == "long" else price <= last:
            raise UserError(f"{KO[side]} 손절은 현재가({price_str(last)})보다 {'낮아야' if side == 'long' else '높아야'} "
                            "합니다. 가격을 다시 보내 주세요.")
        return p, qty

    def ask_stop(self, contract, side, text):
        self.sync()
        p, _, _ = self.state(contract, side)
        price = self.parse_price(contract, side, text.strip(), p.avg)
        p, qty = self.stop_plan(contract, side, price)
        old = self.led.active_stops(contract, side)
        self.awaiting = None
        was = f"{fmt(Decimal(old[-1]['price']))} → " if old else ""
        rest = f"\n⚠️ {self.coins(contract, p.qty - qty)}은 1계약보다 작아 손절에서 빠집니다." if p.qty > qty else ""
        self.confirm(f"<b>{contract} {KO[side]} 손절 {'수정' if old else '설정'}</b>\n가격 {was}{fmt(price)}\n"
                     f"수량 {self.coins(contract, qty)} (손매매 수량, 바뀌면 따라감)\n"
                     f"발동하면 {money(p.pnl(price, self.mult(contract), qty))} 예상{rest}\n"
                     "<i>최근 체결가가 닿으면 시장가로 청산합니다. 급변할 때는 더 불리하게 체결될 수 있습니다.</i>",
                     lambda: self.set_stop(contract, side, price))

    def set_stop(self, contract, side, price):
        name = f"{contract} {KO[side]} 손절 {fmt(price)}"
        if not self.live:
            return self.send(f"🧪 모의: {name} 을 걸었을 것입니다. (LIVE=1 이면 실제 주문)")
        self.sync()
        _, qty = self.stop_plan(contract, side, price)
        try:
            self.replace_stop(contract, side, qty, price)
        except GateError as e:
            raise UserError(f"❌ {name} 거절: {html.escape(str(e))}")
        except GateUncertain:
            return self.send(f"⚠️ {name}: 응답을 못 받아 접수 여부를 확인하는 중입니다. 잠시 뒤 /pos 로 확인해 주세요.")
        self.send(f"✅ {name} · {self.coins(contract, qty)} 를 걸었습니다.")

    def ask_drop_stop(self, contract, side):
        self.sync()
        stops = self.led.active_stops(contract, side)
        if not stops:
            raise UserError("이 봇으로 건 손절이 없습니다.")
        self.confirm(f"<b>{contract} {KO[side]} 손절 취소</b>\n가격 {fmt(Decimal(stops[-1]['price']))}",
                     lambda: self.drop_stops(contract, side))

    def drop_stops(self, contract, side):
        if not self.live:
            return self.send("🧪 모의 모드라 취소를 보내지 않았습니다.")
        self.sync()
        stops = self.led.active_stops(contract, side)
        if any(not s["id"] for s in stops):
            raise UserError("손절이 접수됐는지 확인하는 중입니다. 잠시 뒤 다시 눌러 주세요.")
        if not all([self.drop_stop(s) for s in stops]):
            raise UserError("이미 발동한 손절입니다. /pos 로 확인해 주세요.")
        self.send(f"✅ {contract} {KO[side]} 손절을 취소했습니다.")

    # --- 대기 주문 수정·취소 ---
    def load_order(self, oid):
        try:
            o = self.gate.order(oid)
        except GateError as e:
            if e.status == 404:
                raise UserError("이미 끝난 주문입니다. /orders")
            raise
        own = (o.get("text") or "").startswith(OWN) or str(o["id"]) in {r["oid"] for r in self.led.active_orders()}
        if not own and not self.app_order(o):
            raise UserError("손매매 주문이 아니라서 바꿀 수 없습니다.")
        if o["status"] != "open":
            raise UserError("이미 끝난 주문입니다. /orders")
        return o

    def order_card(self, oid):
        self.sync()
        o = self.load_order(oid)
        c, size, left = o["contract"], Decimal(str(o["size"])), abs(Decimal(str(o["left"])))
        price, mark = Decimal(str(o["price"])), self.gate.mark(c)
        lines = [f"<b>{html.escape(c)} {kind_ko(o)} 지정가</b>", f"가격 {fmt(price)} · 현재 {price_str(mark)}"]
        edit = [("가격 수정", f"ep:{oid}"), ("수량 수정", f"eq:{oid}")]
        if size:
            lines.append(f"남은 수량 {self.coins(c, left)} (${fmt(left * self.mult(c) * price, 0)})")
            if left < abs(size):
                lines.append(f"이미 체결 {self.coins(c, abs(size) - left)}")
        else:
            lines.append("⚠️ 포지션 전체를 닫는 주문이라 봇 물량까지 닫힙니다. 여기서는 취소만 됩니다.")
            edit = []
        self.send("\n".join(lines), [edit, [("주문 취소", f"c:{oid}")]] if edit else [[("주문 취소", f"c:{oid}")]])

    def ask_amend_value(self, oid, field):
        o = self.load_order(oid)
        c, left = o["contract"], abs(Decimal(str(o["left"])))
        self.wait_input(lambda t: self.ask_amend(oid, field, t))
        if field == "price":
            tail = " <code>+2%</code> 는 평단에서 2% 이익인 가격입니다." if order_kind(o)[1] else ""
            self.send(f"{html.escape(c)} {kind_ko(o)} 지정가 {fmt(Decimal(str(o['price'])))} · "
                      f"현재 {price_str(self.gate.mark(c))}\n새 가격을 입력해 주세요.{tail}", ask="새 가격")
        else:
            self.send(f"{html.escape(c)} {kind_ko(o)} 지정가 · 남은 수량 {self.coins(c, left)}\n"
                      "새로 남길 수량을 코인 개수로 입력해 주세요.", ask=f"새 수량 (예: {fmt(left * self.mult(c))})")

    def amend_check(self, o, new_left):
        """청산 주문은 손매매 수량 안에서만 고친다. 장부 포지션(진입이면 None)을 돌려준다."""
        if not Decimal(str(o["size"])):
            raise UserError("포지션 전체를 닫는 주문은 앱에서 고쳐 주세요.")
        side, closing = order_kind(o)
        if not closing:
            return None
        p, avail, _ = self.state(o["contract"], side)
        left = abs(Decimal(str(o["left"])))
        if new_left > left and new_left > avail + left:
            raise UserError(f"이 주문은 {self.coins(o['contract'], avail + left)}까지 늘릴 수 있습니다 (손매매 수량 기준).")
        return p

    def ask_amend(self, oid, field, text):
        self.sync()
        o = self.load_order(oid)
        c, side = o["contract"], order_kind(o)[0]
        info, buy = self.gate.contract(c), Decimal(str(o["size"])) > 0
        price, left = Decimal(str(o["price"])), abs(Decimal(str(o["left"])))
        new_price, new_left = price, left
        if field == "qty":
            new_left = floor_step(number(text.strip()) / info["mult"], info["step"])
            if new_left <= 0:
                raise UserError(f"최소 주문 수량({self.coins(c, info['step'])})보다 작습니다. 없애려면 주문 취소를 눌러 주세요.")
        p = self.amend_check(o, new_left)
        if field == "price":
            new_price = self.parse_price(c, side, text.strip(), p and p.avg)
        if (new_price, new_left) == (price, left):
            raise UserError("지금과 같은 값입니다. 다른 값을 보내 주세요.")
        self.awaiting = None
        mark = self.gate.mark(c)
        lines = [f"<b>{html.escape(c)} {kind_ko(o)} 지정가 수정</b>"]
        arrow = lambda a, b: a if a == b else f"{a} → <b>{b}</b>"
        lines.append("가격 " + arrow(fmt(price), fmt(new_price)) + f" (현재 {price_str(mark)})")
        lines.append("남은 수량 " + arrow(self.coins(c, left), self.coins(c, new_left)))
        lines.append("주문 금액 " + arrow(f"${fmt(left * info['mult'] * price, 0)}",
                                       f"${fmt(new_left * info['mult'] * new_price, 0)}"))
        if p:
            lines.append(f"체결되면 {money(p.pnl(new_price, info['mult'], new_left))} 예상")
        if new_price != price and (new_price >= mark if buy else new_price <= mark):
            lines.append("⚠️ 현재가보다 불리한 가격이라 <b>바로 체결</b>될 수 있습니다.")
        seen = (Decimal(str(o["size"])), left, price)
        self.confirm("\n".join(lines), lambda: self.amend(oid, field, new_price, new_left, seen))

    def amend(self, oid, field, new_price, new_left, seen):
        if not self.live:
            return self.send("🧪 모의: 주문을 고쳤을 것입니다. (LIVE=1 이면 실제 수정)")
        self.sync()
        o = self.load_order(oid)
        size, left = Decimal(str(o["size"])), abs(Decimal(str(o["left"])))
        if (size, left, Decimal(str(o["price"]))) != seen:
            raise UserError("확인하는 사이 주문이 바뀌었거나 일부 체결됐습니다. /orders 에서 다시 골라 주세요.")
        self.amend_check(o, new_left)
        self.led.add_mine(oid)  # 고친 뒤 출처 표시가 바뀌어도 손매매로 잡히게
        name = f"{o['contract']} {kind_ko(o)} 지정가"
        total = abs(size) - left + new_left  # 거래소의 수량은 이미 체결된 양을 포함한다
        try:
            r = (self.gate.amend(oid, price=new_price) if field == "price" else
                 self.gate.amend(oid, size=total if size > 0 else -total))
        except GateError as e:
            raise UserError(f"❌ {name} 수정 거절: {html.escape(str(e))}")
        except GateUncertain:
            return self.send(f"⚠️ {name}: 응답을 못 받았습니다. /orders 에서 바뀌었는지 확인해 주세요.")
        row = next((x for x in self.led.active_orders() if x["oid"] == str(oid)), None)
        if row:
            self.save_order(row, r)
        if r["status"] == "finished":
            how = "바로 체결됐습니다" if r.get("finish_as") == "filled" else f"끝났습니다 (사유 {r.get('finish_as')})"
            return self.send(f"ℹ️ {name}: 고치는 중 주문이 {how}. /pos")
        self.send(f"✅ {name}를 고쳤습니다: {fmt(Decimal(str(r['price'])))} · "
                  f"남은 {self.coins(o['contract'], abs(Decimal(str(r['left']))))}")

    def ask_cancel(self, oid):
        o = self.load_order(oid)
        self.confirm(f"<b>{html.escape(o['contract'])} {kind_ko(o)} 지정가 취소</b>\n가격 {fmt(Decimal(str(o['price'])))}"
                     + (f" · {self.coins(o['contract'], abs(Decimal(str(o['left']))))}" if Decimal(str(o["size"])) else ""),
                     lambda: self.cancel_order(oid))

    def cancel_order(self, oid):
        if not self.live:
            return self.send("🧪 모의 모드라 취소를 보내지 않았습니다.")
        o = self.load_order(oid)
        row = next((x for x in self.led.active_orders() if x["oid"] == str(oid)), None)
        if row:
            self.cancel_own(row)
        else:
            try:
                self.gate.cancel(oid)
            except GateError:
                pass  # 이미 끝난 주문. 바로 아래에서 상태를 읽는다
        r = self.gate.order(oid)
        if r["status"] != "finished":
            raise UserError("주문이 아직 취소되지 않았습니다. 다시 시도해 주세요.")
        name = f"{o['contract']} {kind_ko(o)} 지정가 {fmt(Decimal(str(o['price'])))}"
        self.send(f"ℹ️ {name} 은 이미 체결됐습니다." if r.get("finish_as") == "filled" else f"✅ {name} 을 취소했습니다.")

    def limit_menu(self, contract, side):
        """지정가 청산 1단계: 수량 고르기."""
        self.sync()
        p, avail, a = self.state(contract, side)
        step = self.gate.contract(contract)["step"]
        qtys = [(n, floor_step(p.qty * n / 100, step)) for n in (25, 50, 75, 100)]
        rows = [(f"{n}% · {self.coins(contract, q)}", f"q:{contract}:{side}:{n}") for n, q in qtys if q > 0]
        self.wait_input(lambda t: self.ask_limit(contract, side, t))
        wait = f"\n지금 청산할 수 있는 수량 {self.coins(contract, avail)}" if avail < p.qty else ""
        self.send(f"<b>{contract} {KO[side]} 지정가 청산</b>\n평단 {price_str(p.avg)} · "
                  f"현재 {price_str(Decimal(str(a['mark_price'])))}{wait}\n청산할 수량을 고르세요.",
                  [rows[i:i + 2] for i in range(0, len(rows), 2)])

    def ask_price(self, contract, side, pct):
        """지정가 청산 2단계: 가격 입력받기."""
        self.sync()
        p, avail, a = self.state(contract, side)
        q = self.part(p, pct)
        self.check(contract, avail, q)
        self.wait_input(lambda t: self.ask_limit(contract, side, t, pct))
        self.send(f"<b>{contract} {KO[side]} {self.coins(contract, q)} ({fmt(pct)}%) 지정가 청산</b>\n"
                  f"평단 {price_str(p.avg)} · 현재 {price_str(Decimal(str(a['mark_price'])))}\n"
                  "가격을 입력해 주세요. <code>+2%</code> 는 평단에서 2% 이익인 가격입니다.",
                  ask="가격 입력 (예: 98500 또는 +2%)")

    def ask_limit(self, contract, side, text, pct=None):
        if len(text.split()) == 1:
            if pct is None:
                raise UserError("수량 버튼을 먼저 골라 주세요.")
            text = f"{text.strip()} {pct}%"
        m = re.fullmatch(r"\s*(\S+)\s+(\S+)\s*", text)
        if not m:
            raise UserError("가격만 보내 주세요. 예: <code>98500</code> · <code>+2%</code>")
        self.sync()
        p, avail, a = self.state(contract, side)
        info = self.gate.contract(contract)
        ps, qs = m.groups()
        price = self.parse_price(contract, side, ps, p.avg)
        if qs == "전체":
            qty = self.part(p, Decimal(100))
        elif qs[-1] == "%":
            pct = number(qs[:-1])
            if not 0 < pct <= 100:
                raise UserError("수량 비율은 0~100% 사이여야 합니다.")
            qty = self.part(p, pct)
        else:
            qty = floor_step(number(qs) / info["mult"], info["step"])
            if qty <= 0:
                raise UserError(f"최소 주문 수량({self.coins(contract, info['step'])})보다 작습니다.")
        self.check(contract, avail, qty)
        self.awaiting = None
        mark = Decimal(str(a["mark_price"]))
        now = price <= mark if side == "long" else price >= mark
        warn = "\n⚠️ 현재가보다 불리한 가격이라 <b>바로 체결</b>될 수 있습니다." if now else ""
        self.confirm(f"<b>{contract} {KO[side]} 지정가 청산</b>\n가격 {fmt(price)} (현재 {price_str(mark)})\n"
                     f"수량 {self.coins(contract, qty)} ({fmt(qty / p.qty * 100, 0)}%)\n"
                     f"체결되면 {money(p.pnl(price, info['mult'], qty))} 예상{warn}",
                     lambda: self.execute(contract, side, qty, price))

    def execute(self, contract, side, qty, price):
        kind = "시장가" if price is None else f"지정가 {fmt(price)}"
        label = f"{contract} {KO[side]} {self.coins(contract, qty)} {kind} 청산"
        if not self.live:
            return self.send(f"🧪 모의: {label} 주문을 냈을 것입니다. (LIVE=1 이면 실제 주문)")
        # 확인을 누르는 사이 바뀐 상태로 다시 검사한다
        self.sync()
        self.check(contract, self.state(contract, side)[1], qty)
        text = OWN + secrets.token_hex(8)
        self.led.add_order(text, contract, side, qty, price)  # 전송 전에 기록: 중간에 죽어도 추적
        try:
            r = self.gate.close_order(contract, side, qty, price, text)
        except GateError as e:
            self.led.update_order(text, None, qty, False)
            raise UserError(f"❌ {label} 거절: {html.escape(str(e))}")
        except GateUncertain:
            return self.send(f"⚠️ {label}: 응답을 못 받아 접수 여부를 확인하는 중입니다. "
                             "결과를 알릴 때까지 다시 누르지 마세요.")
        left = abs(Decimal(str(r["left"])))
        done = r["status"] == "finished"
        self.led.update_order(text, r["id"], left, not done)
        if not done:
            return self.send(f"✅ {label} 주문을 걸었습니다. /orders 에서 취소할 수 있습니다.")
        s = f"✅ {contract} {KO[side]} {self.coins(contract, qty - left)} 청산 체결"
        if left < qty and Decimal(str(r.get("fill_price") or 0)):
            s += f" @ {price_str(Decimal(str(r['fill_price'])))}"
        if left:
            s += f"\n⚠️ {self.coins(contract, left)}은 체결되지 않았습니다. /pos 로 확인해 주세요."
        self.send(s)

    def show_orders(self):
        self.sync()
        rows = [o for o in self.led.active_orders() if Decimal(o["price"]) > 0]
        app = [o for o in self.gate.open_orders() if self.app_order(o)]
        stops = self.led.active_stops()
        triggers = [t for t in self.gate.trigger_orders()
                    if classify((t.get("initial") or {}).get("text"), self.led.manual_texts) == "manual"]
        if not (rows or app or stops or triggers):
            return self.send("대기 중인 손매매 지정가와 TP/SL이 없습니다.")
        for o in rows:
            self.send(f"{o['contract']} {KO[o['side']]} 지정가 청산 {fmt(Decimal(o['price']))}\n"
                      f"남은 {self.coins(o['contract'], Decimal(o['left_']))} / "
                      f"{self.coins(o['contract'], Decimal(o['qty']))}",
                      [[("수정", f"o:{o['oid']}"), ("취소", f"c:{o['oid']}")] if o["oid"]
                       else [("취소", f"x:{o['text']}")]])
        if app:
            self.send(*self.app_list(app))
        for s in stops:
            k = f"{s['contract']}:{s['side']}"
            self.send(f"🛑 {s['contract']} {KO[s['side']]} 손절 {fmt(Decimal(s['price']))}\n"
                      f"{self.coins(s['contract'], Decimal(s['qty']))}" + ("" if s["id"] else " (접수 확인 중)"),
                      [[("손절 수정", f"s:{k}"), ("손절 취소", f"d:{k}")]])
        if triggers:
            self.send(*self.trigger_list(triggers))

    def trigger_line(self, t):
        """앱·웹에서 건 예약 주문 한 줄: (이름, 설명)"""
        i, tr = t["initial"], t["trigger"]
        c, size, kind = i["contract"], Decimal(str(i.get("size") or 0)), t.get("order_type") or ""
        price, up = fmt(Decimal(str(tr["price"]))), int(tr.get("rule") or 0) == 1
        if i.get("is_reduce_only") or i.get("is_close") or "close" in kind:
            side = "long" if "long" in kind + (i.get("auto_size") or "") or (not kind and size < 0) else "short"
            what = f"{KO[side]} {'익절' if up == (side == 'long') else '손절'}"
        else:
            what = f"{'롱' if size > 0 else '숏'} 예약 진입"
        name = f"{c.removesuffix('_USDT')} {what} {price}"
        return name, self.coins(c, abs(size)) if size else "⚠️ 포지션 전체 (봇 물량까지 닫힘)"

    def trigger_list(self, triggers):
        """앱·웹에서 건 TP/SL. 취소만 된다."""
        lines = [f"<b>📱 앱·웹에서 건 TP/SL {len(triggers)}건</b>", "<i>취소하려면 아래에서 고르세요.</i>", ""]
        buttons = []
        for t in triggers[:30]:
            name, qty = self.trigger_line(t)
            lines.append(f"{html.escape(name)} · {qty}")
            buttons.append([(f"✖ {name}", f"t:{t['id']}")])
        if len(triggers) > 30:
            lines.append(f"그 밖 {len(triggers) - 30}건")
        return "\n".join(lines), buttons

    def load_trigger(self, tid):
        t = self.gate.trigger_order(tid)
        if classify((t.get("initial") or {}).get("text"), self.led.manual_texts) != "manual":
            raise UserError("손매매 TP/SL이 아니라서 취소할 수 없습니다.")
        if t["status"] != "open":
            raise UserError("이미 끝난 TP/SL입니다. /orders")
        return t

    def ask_cancel_trigger(self, tid):
        name, qty = self.trigger_line(self.load_trigger(tid))
        self.confirm(f"<b>앱·웹에서 건 TP/SL 취소</b>\n{html.escape(name)} · {qty}", lambda: self.cancel_trigger(tid))

    def cancel_trigger(self, tid):
        if not self.live:
            return self.send("🧪 모의 모드라 취소를 보내지 않았습니다.")
        name = self.trigger_line(self.load_trigger(tid))[0]
        try:
            self.gate.cancel_trigger(tid)
        except GateError:
            pass  # 이미 끝난 예약. 바로 아래에서 상태를 읽는다
        t = self.gate.trigger_order(tid)
        if t["status"] == "open":
            raise UserError("TP/SL이 아직 취소되지 않았습니다. 다시 시도해 주세요.")
        self.send(f"ℹ️ {html.escape(name)} 은 이미 발동했습니다. /pos" if t.get("finish_as") == "succeeded"
                  else f"✅ {html.escape(name)} 을 취소했습니다.")

    def app_list(self, orders):
        """앱·웹에서 건 지정가 목록과, 고칠 주문을 고르는 버튼."""
        lines = [f"<b>📱 앱·웹에서 건 지정가 {len(orders)}건</b>", "<i>고치거나 취소하려면 아래에서 고르세요.</i>"]
        groups, buttons = {}, []
        for o in orders:
            groups.setdefault((o["contract"], kind_ko(o)), []).append(o)
        room = 40
        for (c, kind), os_ in sorted(groups.items()):
            lines += ["", f"<b>{html.escape(c.removesuffix('_USDT'))} {kind}</b> {len(os_)}건"]
            os_.sort(key=lambda o: -Decimal(str(o["price"])))
            for o in os_[:max(0, room)]:
                left = abs(Decimal(str(o["left"])))
                qty = self.coins(c, left) if Decimal(str(o["size"])) else "포지션 전체"
                lines.append(f"{fmt(Decimal(str(o['price'])))} · {qty}")
                buttons.append((f"{c.removesuffix('_USDT')} {kind} {fmt(Decimal(str(o['price'])))}", f"o:{o['id']}"))
            if len(os_) > max(0, room):
                lines.append(f"그 밖 {len(os_) - max(0, room)}건")
            room -= len(os_)
        return "\n".join(lines), [buttons[i:i + 2] for i in range(0, len(buttons), 2)]

    def cancel_cmd(self, text):
        o = next((o for o in self.led.active_orders() if o["text"] == text), None)
        if not o:
            raise UserError("이미 끝난 주문입니다.")
        if not self.live:
            return self.send("🧪 모의 모드라 취소를 보내지 않았습니다.")
        self.cancel_own(o)
        self.send(f"✅ {o['contract']} 지정가 청산 {fmt(Decimal(o['price']))} 을 취소했습니다.")

    def ask_set(self, args):
        if len(args) not in (3, 4) or args[1] not in ("롱", "숏", "long", "short"):
            raise UserError("예: <code>/set BTC 롱 0.05 96000</code> · <code>/set BTC 롱 0</code>")
        contract = args[0].upper()
        contract += "" if contract.endswith("_USDT") else "_USDT"
        if not re.fullmatch(r"[A-Z0-9]+_USDT", contract):
            raise UserError("코인 이름을 확인해 주세요.")
        side = {"롱": "long", "숏": "short"}.get(args[1], args[1])
        try:
            info = self.gate.contract(contract)
        except GateError:
            raise UserError(f"{contract} 계약을 찾을 수 없습니다.")
        qty = floor_step(number(args[2]) / info["mult"], info["step"])
        avg = number(args[3]) if len(args) == 4 else D0
        if number(args[2]) and (not qty or not avg):
            raise UserError("수량(최소 주문 이상)과 평단을 함께 적어 주세요.")

        def apply():
            self.sync()
            self.led.adjust(contract, side, qty, avg)
            self.warned.discard((contract, side))
            self.send("✅ 장부를 고쳤습니다. /pos")
        self.awaiting = None
        text = f"{self.coins(contract, qty)} · 평단 {price_str(avg)}" if qty else "손매매 포지션 없음"
        self.confirm(f"<b>장부 수정</b> (주문은 나가지 않음)\n{contract} {KO[side]} → {text}", apply)

    # --- 텔레그램 입력 ---
    def handle(self, upd):
        q = upd.get("callback_query")
        msg = (q or {}).get("message") or upd.get("message") or {}
        who = (q or upd.get("message") or {}).get("from", {}).get("id")
        if who != self.uid or msg.get("chat", {}).get("id") != self.uid:
            return
        if q:
            self.tg.call("answerCallbackQuery", callback_query_id=q["id"])
        try:
            self.on_button(q.get("data") or "", msg) if q else self.on_text(msg.get("text") or "")
        except UserError as e:
            self.send(str(e))
        except GateError as e:
            self.send(f"❌ Gate 오류: {html.escape(str(e))}")
        except GateUncertain as e:
            self.send(f"⚠️ Gate 응답이 없어 중단했습니다 ({html.escape(str(e))}). /pos 로 상태를 확인해 주세요.")

    def on_button(self, data, msg):
        cmd, _, rest = data.partition(":")
        if cmd in ("ok", "no"):
            exp, action = self.confirms.pop(rest, (0, None))  # 한 번만 쓸 수 있다
            self.tg.call("editMessageReplyMarkup", chat_id=self.uid, message_id=msg["message_id"])
            if cmd == "no":
                return self.send("취소했습니다.")
            if time.time() > exp:
                raise UserError("확인 시간이 지났습니다. 다시 눌러 주세요.")
            return action()
        a = rest.split(":")
        if cmd == "pos":
            self.show_all()
        elif cmd == "pnl":
            self.show_pnl()
        elif cmd == "m":
            self.ask_market(a[0], a[1], Decimal(a[2]))
        elif cmd == "f":
            self.ask_full(a[0], a[1])
        elif cmd == "l":
            self.limit_menu(a[0], a[1])
        elif cmd == "q":
            self.ask_price(a[0], a[1], Decimal(a[2]))
        elif cmd == "s":
            self.ask_stop_price(a[0], a[1])
        elif cmd == "d":
            self.ask_drop_stop(a[0], a[1])
        elif cmd == "o":
            self.order_card(rest)
        elif cmd in ("ep", "eq"):
            self.ask_amend_value(rest, "price" if cmd == "ep" else "qty")
        elif cmd == "c":
            self.ask_cancel(rest)
        elif cmd == "t":
            self.ask_cancel_trigger(rest)
        elif cmd == "x":
            self.cancel_cmd(rest)
        elif cmd == "cls":
            n = self.led.set_class(a[0], a[1])
            self.send(("손매매 장부에 넣었습니다. /pos" if a[1] == "manual" else "봇 체결로 보고 무시합니다.")
                      if n else "이미 분류한 체결입니다.")

    def on_text(self, text):
        args = MENU.get(text.strip(), text).split()
        if not args:
            return
        cmd = args[0].split("@")[0].lower()
        if cmd == "/pos":
            self.show_all()
        elif cmd == "/pnl":
            self.show_pnl()
        elif cmd == "/orders":
            self.show_orders()
        elif cmd == "/set" and len(args) == 1:
            self.wait_input(lambda t: self.ask_set(t.split()))
            self.send(SET_HELP)
        elif cmd == "/set":
            self.ask_set(args[1:])
        elif not cmd.startswith("/") and self.awaiting and time.time() < self.awaiting[0]:
            self.awaiting[1](text)
        else:
            self.send(HELP)

    # --- 실행 ---
    def watch(self):
        """장부보다 실제 포지션이 적어지면 한 번 알린다."""
        led = {k: p for k, p in self.led.positions(self.mult).items() if p.qty}
        actual = self.gate.positions() if led else {}
        short = {k for k, p in led.items()
                 if abs(Decimal(str(actual.get(k, {}).get("size", 0)))) + self.led.reserved(*k) < p.qty}
        for c, side in short - self.warned:
            self.send(f"⚠️ {c} {KO[side]} 실제 포지션이 손매매 장부보다 적습니다. "
                      "봇의 전체 청산이나 강제 청산일 수 있습니다. 고칠 때까지 이 포지션의 청산 버튼은 막힙니다. /pos")
        self.warned = short

    def tick(self):
        try:
            self.sync()
            self.watch()
            if self.sync_fail >= 12:
                self.send("✅ Gate 연결이 돌아왔습니다.")
            self.sync_fail = 0
        except (GateError, GateUncertain, UserError) as e:
            self.sync_fail += 1
            log.warning("sync: %s", e)
            if self.sync_fail == 12:
                self.send(f"⚠️ Gate 동기화가 계속 실패합니다: {html.escape(str(e))}")

    def run(self):
        acc = self.gate.account()
        mode = acc.get("position_mode") or ("dual" if acc.get("in_dual_mode") else "single")
        if mode != "dual":
            raise SystemExit(f"헤지(양방향) 모드 계좌만 지원합니다. 지금 모드: {mode}")
        self.tg.call("setMyCommands", commands=[
            {"command": "pos", "description": "손매매 포지션"},
            {"command": "pnl", "description": "손매매 총손익"},
            {"command": "orders", "description": "대기 주문"},
            {"command": "set", "description": "장부 수정"},
            {"command": "help", "description": "도움말"}])
        self.send("손매매 관리 봇을 켰습니다. " + ("🔴 실주문 모드" if self.live else "🧪 모의 모드"))
        offset, last = 0, 0.0
        while True:
            ups = self.tg.call("getUpdates", offset=offset, timeout=SYNC_SEC,
                               allowed_updates=["message", "callback_query"])
            if ups is None:
                time.sleep(3)
            for u in ups or []:
                offset = u["update_id"] + 1
                try:
                    self.handle(u)
                except Exception:
                    log.exception("handle")
                    self.send("⚠️ 내부 오류가 났습니다. 주문 상태를 Gate 앱에서 확인해 주세요.")
            if time.time() - last >= SYNC_SEC:
                try:
                    self.tick()
                except Exception:
                    log.exception("tick")
                last = time.time()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    here = os.path.dirname(os.path.abspath(__file__))
    env = dict(os.environ)
    path = os.path.join(here, ".env")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                k, eq, v = line.strip().partition("=")
                if eq and not k.startswith("#"):
                    env.setdefault(k.strip(), v.strip())
    missing = [k for k in ("TG_TOKEN", "TG_USER_ID", "GATE_KEY", "GATE_SECRET") if not env.get(k)]
    if missing:
        raise SystemExit(".env 에 값을 넣어 주세요: " + ", ".join(missing))
    texts = [t.strip() for t in (env.get("MANUAL_TEXTS") or ",".join(MANUAL_TEXTS)).split(",") if t.strip()]
    led = Ledger(os.path.join(here, env.get("DB_PATH", "manual.db")), texts)
    Bot(Gate(env["GATE_KEY"], env["GATE_SECRET"]), Telegram(env["TG_TOKEN"]), led,
        int(env["TG_USER_ID"]), env.get("LIVE") == "1", int(env.get("HISTORY_DAYS", 7)),
        env.get("FEE_REBATE_PCT") or "75").run()


if __name__ == "__main__":
    main()
