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

📌 포지션 – 평단·손익, 시장가·지정가·전체 청산
📊 총손익 – 손매매 전체 합산 (기간별·코인별)
📋 대기 주문 – 대기 중인 손매매 지정가 / 취소
📝 장부 수정 – 수량·평단 고치기 (주문은 안 나감)

지정가 청산은 수량 버튼(25~100%)을 고른 뒤 가격만 보냅니다.
예: <code>98500</code> · <code>+2%</code> (평단에서 2% 이익인 가격)"""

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
        self.awaiting = None  # 입력을 기다리는 (contract, side, 만료, 수량%). contract 가 None 이면 장부 수정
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

    def origin(self, text):
        """예약 주문(TP/SL) 체결 'ao-<번호>' 를 누가 걸었는지 원래 예약에서 찾는다."""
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
        left, done = abs(Decimal(str(r["left"]))), r["status"] == "finished"
        self.led.update_order(o["text"], r["id"], left, not done)
        if done and left and Decimal(o["price"]) > 0:
            self.send(f"ℹ️ {o['contract']} {KO[o['side']]} 지정가 청산 {fmt(Decimal(o['price']))} 이 "
                      f"취소됐습니다 (남은 {self.coins(o['contract'], left)}, 사유 {r.get('finish_as')}).")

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
        self.led.update_order(o["text"], r["id"], abs(Decimal(str(r["left"]))), False)

    # --- 수량 ---
    def app_closes(self, contract, side):
        """앱·웹에서 직접 걸어 둔 이 방향의 청산 지정가."""
        out = []
        for o in self.gate.open_orders(contract):
            text, size = o.get("text") or "", Decimal(str(o["size"]))
            if text.startswith(OWN) or classify(text, self.led.manual_texts) != "manual":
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
        real = abs(Decimal(str(a["size"]))) if a else D0
        if real >= p.qty:
            lines.append(f"<i>계좌 합산 {self.coins(c, real)}, 그중 봇 {self.coins(c, real - p.qty)}</i>")
        else:
            lines.append(f"⚠️ 실제 포지션({self.coins(c, real)})이 장부보다 적습니다. /set 으로 고쳐 주세요.")
        k = f"{c}:{p.side}"
        return "\n".join(lines), [
            [(f"시장가 {n}%", f"m:{k}:{n}") for n in (25, 50, 75)],
            [("지정가 청산", f"l:{k}"), ("🔴 전체 청산", f"f:{k}")],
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
            self.sync()
            p, avail, _ = self.state(contract, side)
            if p.qty > seen_qty:
                raise UserError("확인하는 사이 손매매 수량이 늘었습니다. 다시 눌러 주세요.")
            if avail <= 0:
                raise UserError("방금 낸 주문의 체결을 반영하는 중입니다. 잠시 뒤 /pos 로 확인해 주세요.")
            qty = avail
        else:
            qty = seen_qty
        self.execute(contract, side, qty, None)
        if self.live:
            left = [o for o in self.gate.trigger_orders(contract)
                    if (o.get("initial") or {}).get("text") in self.led.manual_texts]
            if left:
                self.send(f"⚠️ 앱에서 건 {contract} TP/SL 예약 {len(left)}건이 남아 있습니다. "
                          "그대로 두면 봇 물량을 청산할 수 있으니 앱에서 확인해 주세요.")

    def limit_menu(self, contract, side):
        """지정가 청산 1단계: 수량 고르기."""
        self.sync()
        p, avail, a = self.state(contract, side)
        step = self.gate.contract(contract)["step"]
        qtys = [(n, floor_step(p.qty * n / 100, step)) for n in (25, 50, 75, 100)]
        rows = [(f"{n}% · {self.coins(contract, q)}", f"q:{contract}:{side}:{n}") for n, q in qtys if q > 0]
        self.awaiting = (contract, side, time.time() + 300, None)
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
        self.awaiting = (contract, side, time.time() + 300, pct)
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
        if ps[-1] == "%":
            if ps[0] not in "+-":
                raise UserError("비율 가격은 +2% 나 -1% 처럼 부호를 붙여 주세요.")
            move = number(ps[1:-1]) / 100 * (1 if ps[0] == "+" else -1)
            price = p.avg * (1 + move * (1 if side == "long" else -1))
        else:
            price = number(ps)
        price = ((price / info["tick"]).to_integral_value(ROUND_HALF_UP) * info["tick"]).quantize(info["tick"])
        if price <= 0:
            raise UserError("가격이 0보다 커야 합니다.")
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
        app = [o for o in self.gate.open_orders()
               if not (o.get("text") or "").startswith(OWN)
               and classify(o.get("text"), self.led.manual_texts) == "manual"]
        if not rows and not app:
            return self.send("대기 중인 손매매 지정가가 없습니다.")
        for o in rows:
            self.send(f"{o['contract']} {KO[o['side']]} 지정가 청산 {fmt(Decimal(o['price']))}\n"
                      f"남은 {self.coins(o['contract'], Decimal(o['left_']))} / "
                      f"{self.coins(o['contract'], Decimal(o['qty']))}",
                      [[("주문 취소", f"x:{o['text']}")]])
        if app:
            self.send(self.app_list(app))

    def app_list(self, orders):
        """앱·웹에서 건 지정가 목록 (보기만)."""
        lines = [f"<b>📱 앱·웹에서 건 지정가 {len(orders)}건</b>", "<i>보기만 됩니다. 취소는 앱에서 하세요.</i>"]
        groups = {}
        for o in orders:
            size, auto = Decimal(str(o["size"])), o.get("auto_size") or ""
            if o.get("is_reduce_only") or o.get("is_close"):
                side = "숏" if size > 0 or "short" in auto else "롱" if size < 0 or "long" in auto else ""
                kind = f"{side} 청산".strip()
            else:
                kind = "롱 진입" if size > 0 else "숏 진입"
            groups.setdefault((o["contract"], kind), []).append(o)
        room = 40
        for (c, kind), os_ in sorted(groups.items()):
            lines += ["", f"<b>{html.escape(c.removesuffix('_USDT'))} {kind}</b> {len(os_)}건"]
            os_.sort(key=lambda o: -Decimal(str(o["price"])))
            for o in os_[:max(0, room)]:
                left = abs(Decimal(str(o["left"])))
                qty = self.coins(c, left) if Decimal(str(o["size"])) else "포지션 전체"
                lines.append(f"{fmt(Decimal(str(o['price'])))} · {qty}")
            if len(os_) > max(0, room):
                lines.append(f"그 밖 {len(os_) - max(0, room)}건")
            room -= len(os_)
        return "\n".join(lines)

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
            self.awaiting = (None, None, time.time() + 300, None)
            self.send(SET_HELP)
        elif cmd == "/set":
            self.ask_set(args[1:])
        elif not cmd.startswith("/") and self.awaiting and time.time() < self.awaiting[2]:
            if self.awaiting[0]:
                self.ask_limit(*self.awaiting[:2], text, self.awaiting[3])
            else:
                self.ask_set(args)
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
