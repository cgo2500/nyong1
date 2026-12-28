import asyncio
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from collector import sync
from parser import KST, parse
from store import Store

SAMPLE = "🟢 [미니 웨일헌터] MAGMA 매수 라벨 가장 강함 ·\n0.64170 · 24h +41.7% · 00:00:09"
POSTED = datetime(2026, 12, 29, 0, 0, 10, tzinfo=KST)


class ParserTest(unittest.TestCase):
    def test_sample(self):
        s = parse(SAMPLE, POSTED)
        self.assertEqual((s.symbol, s.side, s.strength, s.price, s.change_24h),
                         ("MAGMA", "buy", "가장 강함", 0.6417, 41.7))
        self.assertEqual(s.signal_at, datetime(2026, 12, 29, 0, 0, 9, tzinfo=KST))

    def test_sell_negative_and_midnight(self):
        s = parse("🔴 [미니 웨일헌터] BTC 매도 라벨 강함 · 101,234.5 · 24h -3.2% · 23:59:58",
                  POSTED.astimezone(timezone.utc))
        self.assertEqual((s.side, s.price, s.change_24h), ("sell", 101234.5, -3.2))
        self.assertEqual(s.signal_at, datetime(2026, 12, 28, 23, 59, 58, tzinfo=KST))

    def test_rejects_other(self):
        for t in ("안녕하세요", "[미니 웨일헌터] MAGMA 매수 라벨 가장 강함",
                  "[다른 지표] MAGMA 매수 라벨 강함 · 1 · 24h +1% · 00:00:09"):
            self.assertIsNone(parse(t, POSTED))


class FakeClient:
    def __init__(self, ids):
        self.ids = ids

    async def iter_messages(self, chat, min_id, reverse):
        assert reverse
        for i in self.ids:
            if i > min_id:
                yield SimpleNamespace(id=i, date=POSTED, raw_text=SAMPLE, edit_date=None)


class StoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = Store(Path(tmp.name) / "t.db")
        self.addCleanup(self.s.close)

    def test_edit_keeps_original(self):
        self.assertTrue(self.s.add(1, 1, POSTED, SAMPLE, "live", received_at=POSTED))
        self.assertFalse(self.s.add(1, 1, POSTED, SAMPLE.replace("0.64170", "0.5"), "live",
                                    edited_at=POSTED + timedelta(hours=1)))
        row = self.s.signals()[0]
        self.assertEqual(row["price"], 0.6417)
        self.assertIsNotNone(row["edited_at"])

    def test_unparsed_and_reparse(self):
        self.s.add(1, 1, POSTED, SAMPLE, "live")
        self.s.add(1, 2, POSTED, "[미니 웨일헌터] 새로운 형식", "live")
        self.s.add(1, 3, POSTED, "잡담", "live")
        self.s.reparse()
        self.assertEqual((len(self.s.signals()), len(self.s.unparsed())), (1, 1))

    def test_sync_fills_gap_behind_live_message(self):
        run = lambda ids: asyncio.run(sync(FakeClient(ids), None, 1, self.s))
        self.assertEqual(run([1, 2]), 2)
        self.s.add(1, 5, POSTED, SAMPLE, "live", received_at=POSTED)  # 3, 4는 놓친 상황
        self.assertEqual(run([1, 2, 3, 4, 5]), 2)
        self.assertEqual(run([1, 2, 3, 4, 5]), 0)
        self.assertEqual(len(self.s.signals()), 5)


if __name__ == "__main__":
    unittest.main()
