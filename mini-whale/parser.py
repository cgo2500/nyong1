"""미니 웨일헌터 텔레그램 메시지 해석.

예) 🟢 [미니 웨일헌터] MAGMA 매수 라벨 가장 강함 · 0.64170 · 24h +41.7% · 00:00:09
"""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
_SEP = r"\s*[·•∙ㆍ・|]\s*"
_TAG = re.compile(r"미니\s*웨일\s*헌터")
_SIGNAL = re.compile(
    r"\[\s*미니\s*웨일\s*헌터\s*\]\s*(?P<symbol>\S+)\s+(?P<side>매수|매도)\s*라벨\s*(?P<strength>.*?)"
    + _SEP + r"\$?(?P<price>\d[\d,]*(?:\.\d+)?)"
    + _SEP + r"24h\s*(?P<change>[+\-−–]?\s*\d[\d,]*(?:\.\d+)?)\s*%"
    + _SEP + r"(?P<time>\d{1,2}:\d{2}:\d{2})(?!\d)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Signal:
    symbol: str
    side: str  # "buy" | "sell"
    strength: str  # 원문 그대로 ("가장 강함" 등). 표시가 없으면 ""
    price: float
    change_24h: float  # %
    signal_at: datetime  # KST


def is_target(text: str) -> bool:
    return bool(_TAG.search(text))


def parse(text: str, posted_at: datetime) -> Signal | None:
    """형식이 정확히 맞을 때만 Signal을 돌려준다. 애매하면 추측하지 않고 None."""
    m = _SIGNAL.search(" ".join(text.split()))
    if not m:
        return None
    try:
        clock = datetime.strptime(m["time"], "%H:%M:%S").time()
    except ValueError:
        return None
    # 메시지에는 날짜가 없다. 게시 시각에 가장 가까운 날짜를 고른다(자정 전후 대응).
    base = datetime.combine(posted_at.astimezone(KST).date(), clock, KST)
    signal_at = min(
        (base + timedelta(days=d) for d in (-1, 0, 1)),
        key=lambda t: abs(t - posted_at),
    )
    change = re.sub(r"[\s,]", "", m["change"]).replace("−", "-").replace("–", "-")
    return Signal(
        symbol=m["symbol"].upper(),
        side="buy" if m["side"] == "매수" else "sell",
        strength=m["strength"].strip(),
        price=float(m["price"].replace(",", "")),
        change_24h=float(change),
        signal_at=signal_at,
    )
