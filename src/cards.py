"""출발까지 남은 날에 맞춘 여행 준비 카드를 고른다.

카드는 `cards/<날짜>.md` 로 저장소에 미리 들어 있다. 처음에는 "오늘 날짜 카드"만
찾아 보냈는데, 그러면 카드가 조용히 사라진다.

digest 는 하루 한 번 돌도록 적어 두었지만 GitHub 이 예약을 제때 띄우지 않는다.
2026-11-25~12-14 실측에서 실행 간격은 13.2~31.9시간이었고 24시간을 넘는 날이
흔했다. 간격이 24시간을 넘으면 한국 날짜가 하루 건너뛰고, "오늘 카드"만 찾는
방식에서는 그날 카드가 **영영 나가지 않는다**. 실제로 12-02 와 12-15 한국 날짜에
digest 가 돌지 않았다.

그래서 "오늘 것"이 아니라 **아직 안 보낸 것 중 가장 오래된 것**을 보낸다.
하루가 밀리더라도 순서대로 다 나간다. 앞당겨 나가지는 않는다 — 오늘보다 뒤
날짜의 카드는 고르지 않는다.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from .config import DATA_DIR, ROOT

CARDS_DIR = ROOT / "cards"
SENT_FILE = DATA_DIR / "cards_sent.json"


def _sent() -> set[str]:
    try:
        data = json.loads(SENT_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return set(data.get("sent", []))


def mark_sent(day: date) -> None:
    """보낸 카드를 기록한다. data/ 안이라 기존 상태 커밋 단계가 함께 올린다."""
    days = _sent()
    days.add(day.isoformat())
    SENT_FILE.parent.mkdir(parents=True, exist_ok=True)
    SENT_FILE.write_text(
        json.dumps({"sent": sorted(days)}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def pending(today: date) -> tuple[date, Path] | None:
    """아직 안 보낸 카드 중 가장 오래된 것. 오늘보다 뒤 날짜는 고르지 않는다."""
    if not CARDS_DIR.is_dir():
        return None
    sent = _sent()
    found: list[tuple[date, Path]] = []
    for path in CARDS_DIR.glob("*.md"):
        try:
            day = date.fromisoformat(path.stem)
        except ValueError:
            continue  # 날짜 형식이 아닌 파일은 카드가 아니다
        if day <= today and path.stem not in sent:
            found.append((day, path))
    if not found:
        return None
    return min(found, key=lambda pair: pair[0])


def read(day: date, path: Path, today: date) -> str:
    """카드 본문. 예정일보다 늦게 나가면 그 사실을 맨 앞에 적는다."""
    text = path.read_text(encoding="utf-8").strip()
    if day < today:
        late = (today - day).days
        note = "※ 원래 {}월 {}일에 보낼 카드입니다. 자동 발송이 {}일 밀렸습니다.".format(
            day.month, day.day, late
        )
        return note + "\n\n" + text
    return text
