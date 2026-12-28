import argparse
import asyncio
import csv
import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from parser import KST
from store import Store

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"


def load_config():
    path = HERE / ".env"
    if not path.exists():
        raise SystemExit(".env 파일이 없습니다. setup.bat을 먼저 실행해 주세요.")
    env = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip("\"'")
    get = lambda k: os.environ.get(k) or env.get(k, "")
    if not get("TG_API_ID").isdigit() or not get("TG_API_HASH"):
        raise SystemExit(".env에 TG_API_ID와 TG_API_HASH를 입력해 주세요. (README 2번 참고)")
    return {
        "api_id": int(get("TG_API_ID")),
        "api_hash": get("TG_API_HASH"),
        "chat": get("TG_CHAT") or "BTC 알림",
        "session": str(DATA / "telegram"),
    }


def cmd_collect(store, _):
    from collector import collect
    asyncio.run(collect(load_config(), store))


def cmd_import(store, args):
    """텔레그램 데스크톱 '대화 내보내기' JSON을 불러온다."""
    chat = json.loads(Path(args.file).read_text(encoding="utf-8"))
    if "messages" not in chat or "id" not in chat:
        raise SystemExit("대화방 하나를 JSON으로 내보낸 result.json 파일이 아닙니다.")
    utc = lambda s: datetime.fromtimestamp(int(s), timezone.utc)
    added = 0
    for m in chat["messages"]:
        text = m.get("text", "")
        if isinstance(text, list):  # 서식이 섞이면 조각 목록으로 저장됨
            text = "".join(p if isinstance(p, str) else p["text"] for p in text)
        if m.get("type") == "message" and text:
            edited = m.get("edited_unixtime")
            added += store.add(chat["id"], m["id"], utc(m["date_unixtime"]), text, "export",
                               edited_at=utc(edited) if edited else None)
    store.commit()
    print(f"'{chat.get('name')}'에서 새 메시지 {added}개를 저장했습니다.\n")
    cmd_status(store, args)


def cmd_status(store, _):
    sig, bad = store.signals(), store.unparsed()
    total = store.db.execute("SELECT count(*) FROM messages").fetchone()[0]
    print(f"전체 메시지 {total}개 / 미니 웨일헌터 신호 {len(sig)}개 / 해석 실패 {len(bad)}개")
    if sig:
        kst = lambda s: datetime.fromisoformat(s).astimezone(KST)
        print(f"기간(KST): {kst(sig[0]['posted_at']):%Y-%m-%d %H:%M} ~ {kst(sig[-1]['posted_at']):%Y-%m-%d %H:%M}")
        print(f"종목 {len({s['symbol'] for s in sig})}개, 게시 후 수정된 신호 {sum(bool(s['edited_at']) for s in sig)}개")
        for (side, strength), n in Counter((s["side"], s["strength"]) for s in sig).most_common():
            print(f"  {'매수' if side == 'buy' else '매도'} / {strength or '(강도 없음)'}: {n}개")
        print("최근 신호:")
        for s in sig[-5:]:
            print(f"  {kst(s['signal_at']):%m-%d %H:%M:%S} {s['symbol']} {s['side']} {s['strength']} {s['price']:.10g}")
    if bad:
        print("해석 실패 예시 (이 내용을 알려주시면 parser.py에 추가):")
        for r in bad[-10:]:
            print("  " + " ".join(r["text"].split()))


def cmd_reparse(store, args):
    store.reparse()
    cmd_status(store, args)


def cmd_export(store, _):
    out, rows = DATA / "signals.csv", store.signals()
    if not rows:
        raise SystemExit("저장된 신호가 없습니다.")
    with open(out, "w", newline="", encoding="utf-8-sig") as f:  # BOM: 엑셀 한글 깨짐 방지
        w = csv.writer(f)
        w.writerow(rows[0].keys())
        w.writerows(rows)
    print(f"{len(rows)}개를 {out}에 저장했습니다.")


def main():
    p = argparse.ArgumentParser(description="미니 웨일헌터 신호 수집기")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn, text in (
        ("collect", cmd_collect, "과거 메시지 수집 후 실시간 수신"),
        ("import", cmd_import, "텔레그램 내보내기 result.json 불러오기"),
        ("status", cmd_status, "수집 현황"),
        ("reparse", cmd_reparse, "저장된 원문을 다시 해석"),
        ("export", cmd_export, "signals.csv로 저장"),
    ):
        s = sub.add_parser(name, help=text)
        s.set_defaults(fn=fn)
        if name == "import":
            s.add_argument("file")
    args = p.parse_args()
    DATA.mkdir(exist_ok=True)
    store = Store(DATA / "signals.db")
    try:
        args.fn(store, args)
    except KeyboardInterrupt:
        print("\n종료했습니다.")
    finally:
        store.close()


if __name__ == "__main__":
    main()
