import os
import sys
import time
import unittest
from decimal import Decimal as D

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot import MENU, MENU_ROWS, Bot  # noqa: E402
from gate import GateError, GateUncertain  # noqa: E402
from ledger import Ledger, classify  # noqa: E402

C = "BTC_USDT"


class FakeTG:
    def __init__(self):
        self.sent = []

    def call(self, method, **p):
        if method == "sendMessage":
            self.sent.append(p)
        return {}


class FakeGate:
    """헤지 모드 거래소 흉내. 포지션은 봇·손매매를 합쳐서 든다."""

    def __init__(self):
        self.pos = {"long": D(0), "short": D(0)}
        self.trades, self.orders, self.n = [], {}, 0
        self.price, self.lag, self.timeout, self.reject = D(100000), False, False, False
        self.hidden, self.triggers, self.stops = [], [], {}
        self.stop_reject = self.stop_timeout = self.amend_timeout = False
        self.trigger_text, self.trigger_error, self.lookups = {}, None, 0

    def contract(self, c):
        return {"mult": D("0.0001"), "tick": D("0.1"), "step": D(1)}

    def fill(self, side, change, price, text, oid=None):
        """change > 0 진입, < 0 청산"""
        self.n += 1
        self.pos[side] = max(D(0), self.pos[side] + change)
        size = D(change) * (1 if side == "long" else -1)
        row = {"trade_id": str(self.n), "create_time": time.time(), "contract": C,
               "order_id": oid or f"o{self.n}", "size": str(size),
               "close_size": str(size if change < 0 else 0),
               "price": str(price), "fee": "0.1", "text": text}
        (self.hidden if self.lag else self.trades).append(row)

    def fills(self, since, until):
        return [t for t in self.trades if since <= t["create_time"] <= until]

    def positions(self):
        return {(C, s): {"size": str(q if s == "long" else -q), "mark_price": str(self.price),
                         "leverage": "10"} for s, q in self.pos.items() if q}

    def mark(self, c):
        return self.price

    def close_order(self, contract, side, qty, price, text):
        if self.reject:
            raise GateError(400, "INSUFFICIENT", "x")
        self.n += 1
        oid = f"x{self.n}"
        o = {"id": oid, "text": text, "contract": contract, "size": str(-qty if side == "long" else qty), "left": str(qty),
             "status": "open", "is_reduce_only": True, "price": price, "side": side}
        self.orders[oid] = o
        if price is None:
            self.fill_order(oid)
            o["fill_price"] = str(self.price)
        if self.timeout:
            raise GateUncertain("ReadTimeout")
        return o

    def fill_order(self, oid, qty=None):
        o = self.orders[oid]
        qty = qty or D(o["left"])
        o["left"] = str(D(o["left"]) - qty)
        if D(o["left"]) == 0:
            o.update(status="finished", finish_as="filled")
        self.fill(o["side"], -qty, o["price"] or self.price, o["text"], oid)

    def order(self, ref):
        for o in self.orders.values():
            if ref in (o["id"], o["text"]):
                return o
        raise GateError(404, "ORDER_NOT_FOUND", "")

    def cancel(self, ref):
        o = self.order(ref)
        if o["status"] == "finished":
            raise GateError(400, "ORDER_FINISHED", "")
        o.update(status="finished", finish_as="cancelled")

    def open_orders(self, c=None):
        return [o for o in self.orders.values() if o["status"] == "open"]

    def last(self, c):
        return self.price

    def place_stop(self, contract, side, qty, price):
        if self.stop_reject:
            raise GateError(400, "INVALID_TRIGGER", "x")
        self.n += 1
        tid = 9000 + self.n
        self.stops[str(tid)] = {
            "id": tid, "status": "open", "create_time": time.time(), "side": side,
            "initial": {"contract": contract, "size": int(-qty if side == "long" else qty), "text": "api",
                        "is_reduce_only": True},
            "trigger": {"price": str(price), "rule": 2 if side == "long" else 1},
            "order_type": f"plan-close-{side}-position"}
        if self.stop_timeout:
            raise GateUncertain("ReadTimeout")
        return {"id": tid}

    def cancel_trigger(self, tid):
        s = self.stops[str(tid)]
        if s["status"] != "open":
            raise GateError(400, "FINISHED", "")
        s.update(status="finished", finish_as="cancelled")

    def fire(self, tid):
        """손절 발동: 시장가 주문이 새로 생기고 체결의 text 는 ao-<번호>"""
        s = self.stops[str(tid)]
        oid, qty = f"m{tid}", abs(D(s["initial"]["size"]))
        s.update(status="finished", finish_as="succeeded", trade_id=oid)
        self.orders[oid] = {"id": oid, "text": f"ao-{tid}", "contract": C, "size": str(s["initial"]["size"]),
                            "left": "0", "status": "finished", "finish_as": "filled", "price": "0"}
        self.fill(s["side"], -qty, D(s["trigger"]["price"]), f"ao-{tid}", oid)

    def live_stops(self):
        return [(abs(s["initial"]["size"]), D(s["trigger"]["price"])) for s in self.stops.values()
                if s["status"] == "open"]

    def amend(self, oid, size=None, price=None):
        o = self.order(oid)
        if o["status"] != "open":
            raise GateError(400, "ORDER_FINISHED", "")
        if price is not None:
            o["price"] = price
        if size is not None:
            filled = abs(D(o["size"])) - D(o["left"])
            o.update(size=str(size), left=str(abs(size) - filled))
        if self.amend_timeout:
            raise GateUncertain("ReadTimeout")
        return o

    def trigger_order(self, tid):
        if str(tid) in self.stops:
            return self.stops[str(tid)]
        self.lookups += 1
        if self.trigger_error:
            raise self.trigger_error
        if tid not in self.trigger_text:
            raise GateError(404, "ORDER_NOT_FOUND", "")
        return {"initial": {"text": self.trigger_text[tid]}}

    def trigger_orders(self, c=None):
        return self.triggers + [s for s in self.stops.values() if s["status"] == "open"]


class BotTest(unittest.TestCase):
    def setUp(self):
        self.g, self.tg = FakeGate(), FakeTG()
        self.b = Bot(self.g, self.tg, Ledger(":memory:"), 7, live=True)
        self.b.sync()

    def tearDown(self):
        self.b.led.db.close()

    def text(self, s, uid=7):
        self.b.handle({"message": {"from": {"id": uid}, "chat": {"id": uid}, "text": s}})
        return self.last()

    def press(self, data):
        self.b.handle({"callback_query": {"id": "1", "from": {"id": 7}, "data": data,
                                          "message": {"message_id": 1, "chat": {"id": 7}}}})
        return self.last()

    def last(self):
        return self.tg.sent[-1]["text"] if self.tg.sent else None

    def ok(self):
        for m in reversed(self.tg.sent):
            for row in m.get("reply_markup", {}).get("inline_keyboard", []):
                for b in row:
                    if b["callback_data"].startswith("ok:"):
                        return self.press(b["callback_data"])

    def manual(self, side="long"):
        return self.b.led.positions(self.b.mult).get((C, side))

    def mixed(self):
        """봇 100장 @ 90000 + 손매매 40장 @ 100000"""
        self.g.fill("long", 100, 90000, "t-atropos")
        self.g.fill("long", 30, 99000, "app")
        self.g.fill("long", 10, 103000, "web")
        self.b.sync()

    def test_classify(self):
        m = {"web", "app"}
        self.assertEqual([classify(t, m) for t in ("web", "t-mh-1", "t-x", "api", "apiv4", "ao-1", "liq-1", "")],
                         ["manual", "manual", "bot", "bot", "bot", "unknown", "unknown", "unknown"])

    def test_avg_excludes_bot(self):
        self.mixed()
        p = self.manual()
        self.assertEqual((p.qty, p.avg), (40, 100000))
        self.g.price = D(101000)
        s = self.text("/pos")
        self.assertIn("+$4.00", s)      # 0.004 BTC * 1000
        self.assertIn("ROI +10.0%", s)
        self.assertIn("그중 봇 0.01 BTC", s)

    def test_short_pnl(self):
        self.g.fill("short", 40, 100000, "app")
        self.g.price = D(99000)
        self.assertIn("+$4.00", self.text("/pos"))

    def test_bot_close_does_not_change_manual(self):
        self.mixed()
        self.g.fill("long", -100, 95000, "t-atropos")
        self.b.sync()
        self.assertEqual(self.manual().qty, 40)

    def test_full_close_leaves_bot_position(self):
        self.mixed()
        self.press(f"f:{C}:long")
        self.ok()
        self.b.sync()
        self.assertEqual(self.g.pos["long"], 100)
        self.assertEqual(self.manual().qty, 0)

    def test_partial_market(self):
        self.mixed()
        self.press(f"m:{C}:long:25")
        self.assertEqual(self.g.pos["long"], 140)  # 확인 전에는 주문 없음
        self.ok()
        self.b.sync()
        self.assertEqual((self.manual().qty, self.g.pos["long"], self.manual().avg), (30, 130, 100000))

    def test_confirm_single_use_and_expiry(self):
        self.mixed()
        self.press(f"m:{C}:long:25")
        data = self.tg.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.press(data)
        self.press(data)
        self.assertEqual(self.g.pos["long"], 130)
        self.press(f"m:{C}:long:25")
        tok, (_, act) = list(self.b.confirms.items())[-1]
        self.b.confirms[tok] = (0, act)
        self.press("ok:" + tok)
        self.assertEqual(self.g.pos["long"], 130)

    def test_lagging_fill_cannot_double_close(self):
        self.mixed()
        self.g.lag = True
        self.press(f"f:{C}:long")
        self.ok()
        self.press(f"f:{C}:long")
        self.ok()
        self.press(f"m:{C}:long:50")
        self.assertEqual(self.g.pos["long"], 100)

    def test_lag_without_bot_position(self):
        self.g.fill("long", 40, 100000, "app")
        self.b.sync()
        self.g.lag = True
        self.press(f"f:{C}:long")
        self.ok()
        self.b.watch()
        self.assertIn("체결", self.last())
        self.press(f"m:{C}:long:50")
        self.assertIn("청산할 수 있는 수량은 0 BTC", self.last())

    def test_app_close_of_bot_qty_only(self):
        self.g.fill("long", 100, 90000, "t-atropos")
        self.g.fill("long", -50, 95000, "app")
        self.b.sync()
        self.assertIn("봇 물량 청산으로", self.last())

    def test_timeout_order_is_tracked(self):
        self.mixed()
        self.g.timeout = self.g.lag = True
        self.press(f"m:{C}:long:75")
        self.assertIn("다시 누르지", self.ok())
        self.g.timeout = False
        self.press(f"m:{C}:long:75")
        self.assertIn("청산할 수 있는 수량은 0.001 BTC", self.last())
        self.g.trades += self.g.hidden
        self.b.sync()
        self.assertEqual(self.manual().qty, 10)

    def test_rejected_order_frees_qty(self):
        self.mixed()
        self.g.reject = True
        self.press(f"m:{C}:long:50")
        self.assertIn("거절", self.ok())
        self.assertEqual(self.b.led.reserved(C, "long"), 0)

    def test_limit_flow(self):
        self.mixed()
        self.press(f"l:{C}:long")
        self.assertIn("102,000", self.text("+2% 50%"))
        self.ok()
        self.assertEqual(self.b.led.reserved(C, "long"), 20)
        self.press(f"m:{C}:long:75")
        self.assertIn("청산할 수 있는 수량은 0.002 BTC", self.last())
        oid = self.b.led.active_orders()[0]["oid"]
        self.g.fill_order(oid, D(5))
        self.b.sync()
        self.assertEqual((self.manual().qty, self.b.led.reserved(C, "long")), (35, 15))
        self.press("x:" + self.b.led.active_orders()[0]["text"])
        self.assertEqual(self.b.led.reserved(C, "long"), 0)

    def test_limit_by_buttons(self):
        self.mixed()
        self.press(f"l:{C}:long")
        kb = sum(self.tg.sent[-1]["reply_markup"]["inline_keyboard"], [])
        self.assertEqual([b["text"] for b in kb],
                         ["25% · 0.001 BTC", "50% · 0.002 BTC", "75% · 0.003 BTC", "100% · 0.004 BTC"])
        self.assertIn("수량 버튼", self.text("102000"))
        self.press(kb[2]["callback_data"])
        self.assertTrue(self.tg.sent[-1]["reply_markup"]["force_reply"])
        self.assertIn("숫자가 아닙니다", self.text("abc"))  # 틀리면 다시 입력할 수 있다
        s = self.text("102000")
        self.assertIn("가격 102,000", s)
        self.assertIn("0.003 BTC (75%)", s)
        self.ok()
        o = self.b.led.active_orders()[0]
        self.assertEqual((D(o["qty"]), D(o["price"])), (30, 102000))
        self.press(f"q:{C}:long:50")
        self.assertIn("청산할 수 있는 수량은 0.001 BTC", self.last())

    def test_limit_button_percent_price(self):
        self.g.fill("short", 40, 100000, "app")
        self.b.sync()
        self.press(f"q:{C}:short:100")
        s = self.text("+2%")
        self.assertIn("가격 98,000", s)
        self.assertIn("0.004 BTC (100%)", s)

    def test_limit_buttons_skip_too_small(self):
        self.g.fill("long", 2, 100000, "app")
        self.b.sync()
        self.press(f"l:{C}:long")
        kb = sum(self.tg.sent[-1]["reply_markup"]["inline_keyboard"], [])
        self.assertEqual([b["callback_data"][-3:] for b in kb], [":50", ":75", "100"])

    def test_limit_input_and_immediate_warning(self):
        self.mixed()
        self.press(f"l:{C}:long")
        self.assertIn("숫자가 아닙니다", self.text("abc 50%"))
        self.assertIn("최소 주문", self.text("101000 0.00001"))
        self.assertIn("청산할 수 있는", self.text("101000 1"))
        self.assertIn("바로 체결", self.text("99000 0.002"))

    def test_full_close_cancels_limits_first(self):
        self.mixed()
        self.press(f"l:{C}:long")
        self.text("110000 전체")
        self.ok()
        self.g.orders["app1"] = {"id": "app1", "text": "app", "size": "-10", "left": "10", "status": "open",
                                 "is_reduce_only": True, "side": "long"}
        self.press(f"f:{C}:long")
        self.ok()
        self.assertFalse(self.g.open_orders(C))
        self.assertEqual(self.g.pos["long"], 100)

    def test_app_close_trims_our_limit(self):
        self.mixed()
        self.press(f"l:{C}:long")
        self.text("110000 전체")
        self.ok()
        self.g.fill("long", -40, 101000, "app")
        self.b.sync()
        self.assertFalse(self.g.open_orders(C))
        self.assertEqual(self.g.pos["long"], 100)

    def test_app_overclose_warns(self):
        self.mixed()
        self.g.fill("long", -60, 101000, "app")
        self.b.sync()
        self.assertIn("봇 물량", self.last())
        self.assertEqual(self.manual().qty, 0)

    def test_blocked_when_actual_is_smaller(self):
        self.mixed()
        self.g.fill("long", -140, 95000, "t-atropos")  # 봇이 합산 포지션을 통째로 청산
        self.b.tick()
        self.assertIn("적습니다", self.last())
        self.assertIn("막았습니다", self.press(f"f:{C}:long"))
        self.text("/set BTC 롱 0")
        self.ok()
        self.assertEqual(self.manual().qty, 0)

    def test_unknown_source_asks(self):
        self.mixed()
        self.g.fill("long", -10, 105000, "ao-123", oid="77")
        self.b.sync()
        self.assertEqual(self.manual().qty, 40)
        self.press("cls:77:manual")
        self.assertEqual(self.manual().qty, 30)

    def test_trigger_fill_is_sorted_by_its_origin(self):
        self.mixed()
        self.g.trigger_text = {"1": "api", "2": "app"}
        n = len(self.tg.sent)
        self.g.fill("long", -100, 95000, "ao-1")  # 전략 봇 스탑: 묻지도 알리지도 않음
        self.b.sync()
        self.b.sync()
        self.assertEqual((self.manual().qty, len(self.tg.sent), self.g.lookups), (40, n, 1))
        self.g.fill("long", -10, 105000, "ao-2")  # 앱에서 건 TP
        self.b.sync()
        self.assertEqual(self.manual().qty, 30)
        self.assertIn("🔵 청산", self.last())

    def test_trigger_lookup_retries_then_asks(self):
        self.mixed()
        self.g.trigger_error = GateUncertain("ReadTimeout")
        self.g.fill("long", -10, 105000, "ao-3")
        n = len(self.tg.sent)
        for _ in range(2):
            self.b.tick()
        self.assertEqual(len(self.tg.sent), n)
        self.b.tick()
        self.assertIn("장부에 넣을까요", self.last())

    def test_trigger_lookup_recovers(self):
        self.mixed()
        self.g.trigger_error = GateError(429, "TOO_MANY_REQUESTS", "")
        self.g.trigger_text = {"4": "web"}
        self.g.fill("long", -10, 105000, "ao-4")
        self.b.tick()
        self.assertEqual(self.manual().qty, 40)
        self.g.trigger_error = None
        self.b.tick()
        self.assertEqual(self.manual().qty, 30)

    def test_scaled_orders_are_manual(self):
        self.g.fill("long", 20, 100000, "app-scaled")
        self.g.fill("long", 20, 100000, "web-scaled")
        self.b.sync()
        self.assertEqual(self.manual().qty, 40)

    def test_set_then_new_fill(self):
        self.g.fill("long", 50, 1, "t-x")
        self.text("/set btc 롱 0.002 96000")
        self.ok()
        self.g.fill("long", 20, 98000, "app")
        self.b.sync()
        self.assertEqual((self.manual().qty, self.manual().avg), (40, 97000))

    def test_total_pnl_is_manual_only(self):
        self.assertIn("기록이 없습니다", self.text("/pnl"))
        self.mixed()                                    # 손매매 40장 @ 100000, 수수료 0.2
        self.g.fill("long", -100, 120000, "t-atropos")  # 봇 수익은 빠져야 함
        self.g.fill("long", -20, 101000, "app")         # +2.00, 수수료 0.1
        self.g.fill("short", 10, 99000, "web")          # 수수료 0.1
        self.g.price = D(98000)                         # 롱 20장 -4.00, 숏 10장 +1.00
        s = self.text("/pnl")
        self.assertIn("<b>-$1.40</b>", s)
        self.assertIn("실현 +$1.60 · 미실현 -$3.00", s)
        self.assertIn("오늘 +$1.60", s)
        self.assertIn("BTC -$1.40 (미실현 -$3.00)", s)

    def test_total_pnl_adds_fee_rebate(self):
        self.b.rebate = D("0.75")
        self.g.fill("long", 40, 100000, "app")
        self.g.fill("long", -40, 101000, "app")         # +4.00, 수수료 0.20 중 0.15 페이백
        s = self.text("/pnl")
        self.assertIn("<b>+$3.95</b>", s)
        self.assertIn("실현 +$3.95 · 미실현 +$0.00", s)
        self.assertIn("오늘 +$3.95", s)
        self.assertIn("BTC +$3.95", s)
        self.assertIn("수수료 $0.20를 빼고 페이백 75%($0.15)를 더한 값", s)

    def test_pnl_periods_and_overclose(self):
        self.g.fill("long", 40, 100000, "app")
        self.g.fill("long", 60, 100000, "t-x")
        self.g.fill("long", -80, 101000, "app")         # 손매매 40장 몫만: +4.00, 수수료 0.05
        for t in self.g.trades:
            t["create_time"] -= 40 * 86400
        self.b.led.add_fills(self.g.trades)
        s = self.press("pnl")
        self.assertIn("실현 +$3.85 · 미실현 +$0.00", s)
        self.assertIn("최근 7일 +$0.00", s)

    def test_menu_buttons(self):
        self.assertEqual(sorted(sum(MENU_ROWS, [])), sorted(MENU))
        self.text("/start")
        self.assertEqual([[b["text"] for b in r] for r in self.tg.sent[-1]["reply_markup"]["keyboard"]], MENU_ROWS)
        self.mixed()
        for label, want in (("📌 포지션", "평단"), ("📊 총손익", "총손익"), ("📋 대기 주문", "TP/SL이 없습니다"),
                            ("❓ 도움말", "포지션 관리")):
            self.assertIn(want, self.text(label))

    def test_menu_comes_back_after_confirm(self):
        self.mixed()
        self.press(f"m:{C}:long:25")
        self.assertIn("inline_keyboard", self.tg.sent[-1]["reply_markup"])
        self.ok()
        self.assertIn("keyboard", self.tg.sent[-1]["reply_markup"])

    def test_orders_show_app_limits_but_not_bot(self):
        self.mixed()
        self.press(f"q:{C}:long:50")
        self.text("102000")
        self.ok()
        def add(oid, text, size, price, **kw):
            self.g.orders[oid] = {"id": oid, "text": text, "contract": C, "size": size, "status": "open",
                                  "left": size.lstrip("-"), "price": price, **kw}
        add("a1", "app-scaled", "10", "95000")
        add("a2", "app-scaled", "10", "96000")
        add("a3", "web", "-5", "110000", is_reduce_only=True)
        add("a4", "app", "0", "120000", is_close=True)
        add("b1", "t-atropos", "-7", "77777", is_reduce_only=True)
        n = len(self.tg.sent)
        s = self.text("📋 대기 주문")
        self.assertEqual(len(self.tg.sent) - n, 2)
        self.assertIn("지정가 청산 102,000", self.tg.sent[-2]["text"])
        edit, cancel = self.tg.sent[-2]["reply_markup"]["inline_keyboard"][0]
        self.assertEqual((edit["text"], cancel["text"]), ("수정", "취소"))
        self.assertIn("지정가 4건", s)
        self.assertIn("<b>BTC 롱 진입</b> 2건\n96,000 · 0.001 BTC\n95,000 · 0.001 BTC", s)
        self.assertIn("<b>BTC 롱 청산</b> 1건\n110,000 · 0.0005 BTC", s)
        self.assertIn("<b>BTC 청산</b> 1건\n120,000 · 포지션 전체", s)
        self.assertNotIn("77,777", s)
        self.assertNotIn("102,000", s)

    def test_orders_list_is_capped(self):
        app = [{"contract": f"C{i % 3}_USDT", "size": "1", "left": "1", "price": str(i + 1), "text": "app", "id": i}
               for i in range(100)]
        s, kb = self.b.app_list(app)
        self.assertEqual(sum(map(len, kb)), 40)
        self.assertEqual(s.count(" · "), 40)
        self.assertLess(len(s), 4096)
        self.assertIn("그 밖 33건", s)

    # --- 손절 ---
    def stop(self, price="95000", side="long"):
        self.press(f"s:{C}:{side}")
        self.text(price)
        return self.ok()

    def test_stop_set_fires_and_counts_as_manual(self):
        self.mixed()
        self.assertIn("손절 설정", str(self.text("/pos") and self.tg.sent[-1]["reply_markup"]))
        self.assertIn("걸었습니다", self.stop("-5%"))
        self.assertEqual(self.g.live_stops(), [(40, 95000)])  # 손매매 수량만
        self.assertIn("🛑 손절 95,000 · 0.004 BTC", self.text("/pos"))
        self.g.fire(next(iter(self.g.stops)))
        self.b.tick()
        self.assertEqual((self.manual().qty, self.g.pos["long"]), (0, 100))
        self.assertEqual(self.manual().realized, -20)
        self.assertEqual(self.b.led.reserved(C, "long"), 0)
        self.assertFalse(self.b.led.active_stops())

    def test_short_stop(self):
        self.g.fill("short", 40, 100000, "app")
        self.b.sync()
        self.press(f"s:{C}:short")
        self.assertIn("높아야", self.text("99000"))
        self.assertIn("가격 102,000", self.text("-2%"))
        self.ok()
        s = next(iter(self.g.stops.values()))
        self.assertEqual((s["initial"]["size"], s["trigger"]["rule"]), (40, 1))

    def test_stop_must_be_on_losing_side_of_price(self):
        self.mixed()
        self.press(f"s:{C}:long")
        self.assertIn("낮아야", self.text("100000"))
        self.assertIn("발동하면 -$2.00", self.text("99500"))

    def test_stop_edit_replaces_old(self):
        self.mixed()
        self.stop()
        self.press(f"s:{C}:long")
        self.assertIn("95,000 → 97,000", self.text("97000"))
        self.ok()
        self.assertEqual(self.g.live_stops(), [(40, 97000)])

    def test_stop_edit_rejected_keeps_old(self):
        self.mixed()
        self.stop()
        self.g.stop_reject = True
        self.assertIn("거절", self.stop("97000"))
        self.assertEqual(self.g.live_stops(), [(40, 95000)])
        self.assertEqual(len(self.b.led.active_stops()), 1)

    def test_stop_follows_manual_qty(self):
        self.mixed()
        self.stop()
        self.g.fill("long", -10, 101000, "app")
        self.b.tick()
        self.assertEqual(self.g.live_stops(), [(30, 95000)])
        self.g.fill("long", 20, 101000, "app")
        self.b.tick()
        self.assertEqual(self.g.live_stops(), [(50, 95000)])
        self.g.fill("long", -100, 101000, "t-atropos")  # 봇 청산은 손절과 무관
        self.b.tick()
        self.assertEqual(self.g.live_stops(), [(50, 95000)])
        self.g.fill("long", -50, 101000, "app")
        self.b.tick()
        self.assertEqual(self.g.live_stops(), [])
        self.assertIn("손절을 취소했습니다", self.last())

    def test_stop_fit_failure_warns_once(self):
        self.mixed()
        self.stop()
        self.g.stop_reject = True
        self.g.fill("long", -10, 101000, "app")
        self.b.tick()
        n = len(self.tg.sent)
        self.assertIn("맞추지 못했습니다", self.last())
        self.b.tick()
        self.assertEqual((len(self.tg.sent), self.g.live_stops()), (n, [(40, 95000)]))

    def test_stop_timeout_is_found_later(self):
        self.mixed()
        self.g.stop_timeout = True
        self.assertIn("확인하는 중", self.stop())
        self.assertIsNone(self.b.led.active_stops()[0]["id"])
        self.g.stop_timeout = False
        self.b.tick()
        self.assertEqual(self.b.led.active_stops()[0]["id"], next(iter(self.g.stops)))
        self.assertEqual(len(self.g.live_stops()), 1)

    def test_stop_never_placed_is_reported(self):
        self.mixed()
        self.g.stop_timeout = True
        self.stop()
        self.g.stops.clear()
        self.b.led.db.execute("UPDATE stops SET ts=ts-100")
        self.b.tick()
        self.assertIn("걸리지 않았습니다", self.last())
        self.assertFalse(self.b.led.active_stops())

    def test_fired_stop_with_lagging_fill_blocks_double_close(self):
        self.mixed()
        self.stop()
        self.g.lag = True
        self.g.fire(next(iter(self.g.stops)))
        self.press(f"m:{C}:long:50")
        self.assertIn("수량은 0 BTC", self.last())
        self.press(f"f:{C}:long")
        self.ok()
        self.assertEqual(self.g.pos["long"], 100)

    def test_stop_gone_outside_is_reported(self):
        self.mixed()
        self.stop()
        self.g.cancel_trigger(next(iter(self.g.stops)))
        self.b.tick()
        self.assertIn("없어졌습니다", self.last())

    def test_full_close_drops_stop(self):
        self.mixed()
        self.stop()
        self.press(f"f:{C}:long")
        self.assertIn("손절도 취소", self.last())
        self.ok()
        self.assertEqual((self.g.live_stops(), self.g.pos["long"]), ([], 100))

    def test_full_close_failure_says_stop_is_gone(self):
        self.mixed()
        self.stop()
        self.press(f"f:{C}:long")
        self.g.reject = True
        self.ok()
        self.assertTrue(any("손절은 이미 취소" in m["text"] for m in self.tg.sent))

    def test_stop_cancel_button(self):
        self.mixed()
        self.stop()
        self.press(f"d:{C}:long")
        self.assertEqual(len(self.g.live_stops()), 1)
        self.ok()
        self.assertEqual(self.g.live_stops(), [])

    # --- 대기 주문 수정 ---
    def app_limit(self, size="10", price="95000", oid="a1", text="app", **kw):
        self.g.orders[oid] = {"id": oid, "text": text, "contract": C, "size": size, "status": "open",
                              "left": size.lstrip("-"), "price": price, **kw}

    def test_amend_app_entry(self):
        self.app_limit()
        self.assertIn("롱 진입", self.press("o:a1"))
        self.press("ep:a1")
        self.assertIn("숫자로", self.text("+2%"))
        self.assertIn("95,000 → <b>94,000</b>", self.text("94000"))
        self.assertEqual(self.g.orders["a1"]["price"], "95000")  # 확인 전에는 그대로
        self.ok()
        self.assertEqual(self.g.orders["a1"]["price"], 94000)
        self.press("eq:a1")
        self.assertIn("0.001 BTC → <b>0.003 BTC</b>", self.text("0.003"))
        self.ok()
        self.assertEqual(self.g.orders["a1"]["size"], "30")
        # 고친 주문의 체결 출처가 api 로 바뀌어도 손매매로 잡는다
        self.g.fill("long", 30, 94000, "api", oid="a1")
        self.b.sync()
        self.assertEqual(self.manual().qty, 30)

    def test_amend_keeps_filled_part_and_sign(self):
        self.app_limit(size="-10", price="105000")
        self.g.orders["a1"]["left"] = "6"
        self.press("eq:a1")
        self.text("0.0002")
        self.ok()
        self.assertEqual((self.g.orders["a1"]["size"], self.g.orders["a1"]["left"]), ("-6", "2"))

    def test_amend_stops_if_order_changed(self):
        self.app_limit()
        self.press("eq:a1")
        self.text("0.002")
        self.g.orders["a1"]["left"] = "4"
        self.assertIn("일부 체결", self.ok())
        self.assertEqual(self.g.orders["a1"]["size"], "10")

    def test_amend_close_cannot_exceed_manual(self):
        self.mixed()
        self.app_limit(size="-10", price="110000", is_reduce_only=True)
        self.press("eq:a1")
        self.assertIn("0.004 BTC까지", self.text("0.005"))
        self.text("0.004")
        self.ok()
        self.assertEqual(self.g.orders["a1"]["size"], "-40")

    def test_amend_own_limit_updates_reserved(self):
        self.mixed()
        self.press(f"q:{C}:long:50")
        self.text("102000")
        self.ok()
        oid = self.b.led.active_orders()[0]["oid"]
        self.press(f"eq:{oid}")
        self.text("0.003")
        self.ok()
        self.assertEqual(self.b.led.reserved(C, "long"), 30)
        self.press(f"ep:{oid}")
        self.text("+3%")
        self.ok()
        self.assertEqual(D(self.b.led.active_orders()[0]["price"]), 103000)
        self.text("📋 대기 주문")
        self.press(self.tg.sent[-1]["reply_markup"]["inline_keyboard"][0][1]["callback_data"])
        self.ok()
        self.assertEqual(self.b.led.reserved(C, "long"), 0)

    def test_bot_orders_cannot_be_touched(self):
        self.app_limit(oid="b1", text="t-atropos")
        for cmd in ("o:b1", "ep:b1", "eq:b1", "c:b1"):
            self.assertIn("손매매 주문이 아니", self.press(cmd))
        self.g.stops["5"] = {"id": 5, "status": "open", "initial": {"contract": C, "text": "api"}, "trigger": {}}
        self.assertIn("아니라서", self.press("t:5"))

    def test_amend_warns_immediate_fill(self):
        self.app_limit()
        self.press("ep:a1")
        self.assertIn("바로 체결", self.text("100500"))

    def test_whole_position_close_is_cancel_only(self):
        self.app_limit(size="0", price="120000", is_close=True, auto_size="close_long")
        self.press("o:a1")
        self.assertNotIn("ep:", str(self.tg.sent[-1]["reply_markup"]))
        self.press("c:a1")
        self.ok()
        self.assertEqual(self.g.orders["a1"]["status"], "finished")

    def test_app_tp_sl_list_and_cancel(self):
        def add(tid, size, rule, kind, auto="", text="app"):
            self.g.stops[tid] = {"id": tid, "status": "open", "create_time": 0, "order_type": kind,
                                 "initial": {"contract": C, "size": size, "text": text, "auto_size": auto,
                                             "is_reduce_only": True}, "trigger": {"price": "97000", "rule": rule}}
        add("1", 30, 1, "plan-close-short-position")
        add("2", 0, 1, "close-long-position", "close_long")
        add("3", 30, 1, "plan-close-short-position", text="api")
        s = self.text("📋 대기 주문")
        self.assertIn("TP/SL 2건", s)
        self.assertIn("BTC 숏 손절 97,000 · 0.003 BTC", s)
        self.assertIn("BTC 롱 익절 97,000 · ⚠️ 포지션 전체", s)
        self.press("t:1")
        self.ok()
        self.assertEqual([self.g.stops[k]["status"] for k in "123"], ["finished", "open", "open"])

    def test_dry_run_changes_no_orders(self):
        self.b.live = False
        self.mixed()
        self.app_limit()
        self.assertIn("모의", self.stop())
        self.press("ep:a1")
        self.text("94000")
        self.assertIn("모의", self.ok())
        self.press("c:a1")
        self.assertIn("모의", self.ok())
        self.assertFalse(self.g.stops)
        self.assertEqual((self.g.orders["a1"]["price"], self.g.orders["a1"]["status"]), ("95000", "open"))

    def test_set_by_button(self):
        self.g.fill("long", 50, 1, "t-x")
        self.assertIn("장부 수정", self.text("📝 장부 수정"))
        self.assertIn("장부 수정", self.text("btc 롱 0.002 96000"))
        self.ok()
        self.assertEqual((self.manual().qty, self.manual().avg), (20, 96000))
        self.assertIn("포지션 관리", self.text("btc 롱 0"))  # 한 번 쓰면 입력 대기가 끝난다

    def test_menu_switches_input_from_limit_to_set(self):
        self.mixed()
        self.press(f"l:{C}:long")
        self.text("📝 장부 수정")
        self.assertIn("예:", self.text("98500 50%"))
        self.press(f"l:{C}:long")
        self.assertIn("지정가 청산", self.text("101000 50%"))
        self.assertFalse(self.g.orders)

    def test_stranger_ignored(self):
        self.assertIsNone(self.text("/pos", uid=8))

    def test_dry_run_sends_nothing(self):
        self.b.live = False
        self.mixed()
        for d in (f"f:{C}:long", f"m:{C}:long:50"):
            self.press(d)
            self.assertIn("모의", self.ok())
        self.assertFalse(self.g.orders)


if __name__ == "__main__":
    unittest.main()
