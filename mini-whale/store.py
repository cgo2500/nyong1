"""SQLite 저장소. 원문(messages)은 항상 보존하고, signals는 원문에서 다시 만들 수 있다."""
import sqlite3
from datetime import datetime, timezone

from parser import is_target, parse

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    chat_id     INTEGER NOT NULL,
    msg_id      INTEGER NOT NULL,
    posted_at   TEXT NOT NULL,   -- 텔레그램 게시 시각 (UTC)
    received_at TEXT,            -- 이 PC가 실시간으로 받은 시각 (UTC). 과거 메시지는 NULL
    source      TEXT NOT NULL,   -- live | history | export
    text        TEXT NOT NULL,   -- 처음 저장된 원문
    edited_text TEXT,            -- 저장 이후 수정된 내용
    edited_at   TEXT,            -- 값이 있으면 게시 후 수정된 메시지
    PRIMARY KEY (chat_id, msg_id)
);
CREATE TABLE IF NOT EXISTS signals (
    chat_id    INTEGER NOT NULL,
    msg_id     INTEGER NOT NULL,
    symbol     TEXT NOT NULL,
    side       TEXT NOT NULL,
    strength   TEXT NOT NULL,
    price      REAL NOT NULL,
    change_24h REAL NOT NULL,
    signal_at  TEXT NOT NULL,    -- 메시지에 적힌 시각 (UTC로 변환)
    PRIMARY KEY (chat_id, msg_id)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    chat_id INTEGER PRIMARY KEY,
    msg_id  INTEGER NOT NULL
);
"""


def iso(t: datetime | None) -> str | None:
    return t.astimezone(timezone.utc).isoformat(timespec="milliseconds") if t else None


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def commit(self):
        self.db.commit()

    def add(self, chat_id, msg_id, posted_at, text, source, received_at=None, edited_at=None):
        """새 메시지면 True. 이미 있으면 원문은 그대로 두고 수정 내용만 기록한다."""
        cur = self.db.execute(
            "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?,NULL,?)",
            (chat_id, msg_id, iso(posted_at), iso(received_at), source, text, iso(edited_at)),
        )
        if cur.rowcount:
            self._save_signal(chat_id, msg_id, text, posted_at)
            return True
        if edited_at:
            self.db.execute(
                "UPDATE messages SET edited_text=?, edited_at=?"
                " WHERE chat_id=? AND msg_id=? AND text<>?",
                (text, iso(edited_at), chat_id, msg_id, text),
            )
        return False

    def _save_signal(self, chat_id, msg_id, text, posted_at):
        s = parse(text, posted_at)
        if s:
            self.db.execute(
                "INSERT OR REPLACE INTO signals VALUES (?,?,?,?,?,?,?,?)",
                (chat_id, msg_id, s.symbol, s.side, s.strength, s.price, s.change_24h, iso(s.signal_at)),
            )

    def reparse(self):
        """parser.py를 고친 뒤 저장된 원문 전체를 다시 해석한다."""
        with self.db:
            self.db.execute("DELETE FROM signals")
            for r in self.db.execute("SELECT * FROM messages").fetchall():
                self._save_signal(r["chat_id"], r["msg_id"], r["text"], datetime.fromisoformat(r["posted_at"]))

    def checkpoint(self, chat_id):
        r = self.db.execute("SELECT msg_id FROM checkpoints WHERE chat_id=?", (chat_id,)).fetchone()
        return r[0] if r else 0

    def set_checkpoint(self, chat_id, msg_id):
        self.db.execute("INSERT OR REPLACE INTO checkpoints VALUES (?,?)", (chat_id, msg_id))

    def signals(self):
        return self.db.execute(
            "SELECT s.*, m.posted_at, m.received_at, m.source, m.edited_at, m.text"
            " FROM signals s JOIN messages m USING (chat_id, msg_id) ORDER BY m.posted_at, s.msg_id"
        ).fetchall()

    def unparsed(self):
        """미니 웨일헌터 메시지인데 형식을 해석하지 못한 것."""
        rows = self.db.execute(
            "SELECT m.* FROM messages m LEFT JOIN signals s USING (chat_id, msg_id)"
            " WHERE s.msg_id IS NULL ORDER BY m.posted_at"
        ).fetchall()
        return [r for r in rows if is_target(r["text"])]
