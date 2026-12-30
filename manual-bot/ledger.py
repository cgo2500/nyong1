"""손매매 장부.

Gate 체결의 text(주문 출처)로 손매매 체결만 골라 저장하고, 포지션은 매번 체결을
처음부터 다시 계산한다. 그래서 늦게 도착한 체결이나 분류 변경에도 값이 맞는다.
"""
import sqlite3
import time
from dataclasses import dataclass
from decimal import Decimal

OWN = "t-mh-"  # 이 봇이 낸 청산 주문의 표시
MANUAL_TEXTS = ("web", "app", "web-scaled", "app-scaled")  # -scaled = 분할 주문
D0 = Decimal(0)


def classify(text, manual_texts):
    """manual = 손매매, bot = 전략 봇, unknown = 사용자에게 물어봄."""
    text = text or ""
    if text.startswith(OWN) or text in manual_texts:
        return "manual"
    if text.startswith("t-") or text in ("api", "apiv4"):
        return "bot"
    return "unknown"  # ao-…(예약 주문, Bot.origin 이 다시 나눔), liq-…(강제 청산) 등


def split_fill(size, close_size):
    """헤지 모드 체결 하나를 [(side, 수량변화)] 로. 양수 = 늘림, 음수 = 줄임."""
    out = []
    if close_size:
        out.append(("short" if close_size > 0 else "long", -abs(close_size)))
    opened = size - close_size
    if opened:
        out.append(("long" if opened > 0 else "short", abs(opened)))
    return out


@dataclass
class Pos:
    contract: str
    side: str
    qty: Decimal = D0     # 계약 수(장)
    avg: Decimal = D0
    realized: Decimal = D0  # 이번 포지션에서 실현한 손익 (수수료 전)
    fee: Decimal = D0
    over: Decimal = D0    # 손매매 수량을 넘겨 청산한 양 = 봇 물량을 건드린 양

    def pnl(self, price, mult, qty=None):
        sign = 1 if self.side == "long" else -1
        return (price - self.avg) * (self.qty if qty is None else qty) * mult * sign


class Ledger:
    def __init__(self, path, manual_texts=MANUAL_TEXTS):
        self.manual_texts = set(manual_texts)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS fills(id TEXT PRIMARY KEY, ts REAL, tid INTEGER, contract TEXT,
          oid TEXT, size TEXT, close_size TEXT, price TEXT, fee TEXT, text TEXT, cls TEXT);
        CREATE TABLE IF NOT EXISTS adjusts(ts REAL, contract TEXT, side TEXT, qty TEXT, avg TEXT);
        CREATE TABLE IF NOT EXISTS orders(text TEXT PRIMARY KEY, oid TEXT, contract TEXT, side TEXT,
          qty TEXT, price TEXT, left_ TEXT, active INTEGER, ts REAL);
        CREATE TABLE IF NOT EXISTS stops(key TEXT PRIMARY KEY, id TEXT, contract TEXT, side TEXT,
          qty TEXT, price TEXT, active INTEGER, ts REAL);
        CREATE TABLE IF NOT EXISTS mine(k TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        """)

    def meta(self, k, v=None):
        if v is None:
            r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
            return r and r["v"]
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, str(v)))

    def add_fills(self, rows, origins=None):
        """새 체결만 저장하고 돌려준다. 봇 체결은 저장하지 않는다.
        origins = {text: 분류}. 예약 주문처럼 text 만으로 알 수 없는 체결의 분류."""
        new = []
        mine = {r["k"] for r in self.db.execute("SELECT k FROM mine")}
        with self.db:
            for r in rows:
                cls = (origins or {}).get(r.get("text")) or classify(r.get("text"), self.manual_texts)
                if str(r["order_id"]) in mine:
                    cls = "manual"
                if cls == "bot":
                    continue
                tid = str(r.get("trade_id") or r.get("id"))
                key = f'{r["contract"]}:{tid}:{r["order_id"]}'
                rec = (key, float(r["create_time"]), int(tid), r["contract"], str(r["order_id"]),
                       str(r["size"]), str(r.get("close_size") or 0), str(r["price"]),
                       str(r.get("fee") or 0), r.get("text") or "", cls)
                cur = self.db.execute(
                    "INSERT OR IGNORE INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?)", rec)
                if cur.rowcount:
                    new.append(self.db.execute("SELECT * FROM fills WHERE id=?", (key,)).fetchone())
        return new

    def set_class(self, oid, cls):
        with self.db:
            return self.db.execute("UPDATE fills SET cls=? WHERE oid=? AND cls='unknown'",
                                   (cls, oid)).rowcount

    def adjust(self, contract, side, qty, avg):
        with self.db:
            self.db.execute("INSERT INTO adjusts VALUES(?,?,?,?,?)",
                            (time.time(), contract, side, str(qty), str(avg)))

    def positions(self, mult):
        """{(contract, side): Pos}. mult(contract) = 1장당 코인 수."""
        return self.replay(mult)[0]

    def replay(self, mult):
        """(포지션, 손익 기록). 손익 기록 = [(시각, contract, 실현손익, 수수료)]"""
        pnl = []
        ev = [(r["ts"], 0, r["tid"], r) for r in
              self.db.execute("SELECT * FROM fills WHERE cls='manual'")]
        ev += [(r["ts"], 1, i, r) for i, r in
               enumerate(self.db.execute("SELECT * FROM adjusts ORDER BY rowid"))]
        out = {}
        for _, kind, _, r in sorted(ev, key=lambda e: e[:3]):
            if kind:
                out[(r["contract"], r["side"])] = Pos(
                    r["contract"], r["side"], Decimal(r["qty"]), Decimal(r["avg"]))
                continue
            size, price, fee = Decimal(r["size"]), Decimal(r["price"]), Decimal(r["fee"])
            for side, change in split_fill(size, Decimal(r["close_size"])):
                key = (r["contract"], side)
                p = out.get(key)
                part = fee * abs(change) / abs(size)
                if change > 0:
                    if p is None or p.qty == 0:
                        p = out[key] = Pos(r["contract"], side)
                    p.avg = (p.avg * p.qty + price * change) / (p.qty + change)
                    p.qty += change
                    p.fee += part
                    pnl.append((r["ts"], r["contract"], D0, part))
                else:
                    if p is None:
                        p = out[key] = Pos(r["contract"], side)
                    n = min(p.qty, -change)
                    p.over += -change - n
                    if n:
                        gain, cost = p.pnl(price, mult(r["contract"]), n), part * n / -change
                        p.realized += gain
                        p.fee += cost
                        pnl.append((r["ts"], r["contract"], gain, cost))
                        p.qty -= n
        return out, pnl

    def since(self):
        """장부에 있는 첫 손매매 기록의 시각."""
        return self.db.execute("SELECT MIN(ts) FROM (SELECT ts FROM fills WHERE cls='manual' "
                               "UNION ALL SELECT ts FROM adjusts)").fetchone()[0]

    # --- 출처 표시와 상관없이 손매매로 볼 것: 이 봇이 고친 주문 번호, 이 봇이 건 손절의 'ao-<번호>' ---
    def add_mine(self, k):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO mine VALUES(?)", (str(k),))

    def is_mine(self, k):
        return self.db.execute("SELECT 1 FROM mine WHERE k=?", (str(k),)).fetchone() is not None

    # --- 이 봇이 건 손절 ---
    def add_stop(self, key, contract, side, qty, price):
        with self.db:
            self.db.execute("INSERT INTO stops VALUES(?,?,?,?,?,?,1,?)",
                            (key, None, contract, side, str(qty), str(price), time.time()))

    def set_stop(self, key, tid, active):
        if tid:
            self.add_mine(f"ao-{tid}")
        with self.db:
            self.db.execute("UPDATE stops SET id=COALESCE(?,id), active=? WHERE key=?",
                            (tid and str(tid), int(active), key))

    def active_stops(self, contract=None, side=None):
        return [r for r in self.db.execute("SELECT * FROM stops WHERE active=1 ORDER BY ts, rowid")
                if contract in (None, r["contract"]) and side in (None, r["side"])]

    # --- 이 봇이 낸 주문 ---
    def add_order(self, text, contract, side, qty, price, oid=None):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO orders VALUES(?,?,?,?,?,?,?,1,?)", (
                text, oid and str(oid), contract, side, str(qty), str(price or 0), str(qty), time.time()))

    def update_order(self, text, oid, left, active, qty=None, price=None):
        with self.db:
            self.db.execute("UPDATE orders SET oid=COALESCE(?,oid), left_=?, active=?, "
                            "qty=COALESCE(?,qty), price=COALESCE(?,price) WHERE text=?",
                            (oid and str(oid), str(left), int(active),
                             qty and str(qty), price and str(price), text))

    def active_orders(self, contract=None, side=None):
        return [r for r in self.db.execute("SELECT * FROM orders WHERE active=1 ORDER BY ts")
                if contract in (None, r["contract"]) and side in (None, r["side"])]

    def reserved(self, contract, side):
        """대기 중이거나, 체결됐지만 아직 체결 내역에 안 잡힌 이 봇의 주문 수량."""
        total = D0
        for o in self.db.execute("SELECT * FROM orders WHERE contract=? AND side=?", (contract, side)):
            due = Decimal(o["qty"]) - (D0 if o["active"] else Decimal(o["left_"]))
            seen = sum((abs(Decimal(f["size"])) for f in self.db.execute(
                "SELECT size FROM fills WHERE text=? OR oid=?", (o["text"], o["oid"]))), D0)
            total += max(D0, due - seen)
        return total
