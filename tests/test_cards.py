"""여행 준비 카드 고르기.

핵심은 "오늘 것"이 아니라 "아직 안 보낸 것 중 가장 오래된 것"을 보낸다는 점이다.
digest 가 하루 걸러 돌아도 카드가 사라지지 않아야 한다.
"""

from datetime import date

import pytest

from src import cards


@pytest.fixture
def card_dir(tmp_path, monkeypatch):
    cd = tmp_path / "cards"
    cd.mkdir()
    monkeypatch.setattr(cards, "CARDS_DIR", cd)
    monkeypatch.setattr(cards, "SENT_FILE", tmp_path / "data" / "cards_sent.json")
    return cd


def write(card_dir, day: str, body: str = "본문") -> None:
    (card_dir / (day + ".md")).write_text(body, encoding="utf-8")


def test_없으면_없다고_한다(card_dir):
    assert cards.pending(date(2026, 12, 16)) is None


def test_오늘_카드를_고른다(card_dir):
    write(card_dir, "2026-12-16")
    day, path = cards.pending(date(2026, 12, 16))
    assert day == date(2026, 12, 16)
    assert path.name == "2026-12-16.md"


def test_미래_카드는_고르지_않는다(card_dir):
    write(card_dir, "2026-12-17")
    assert cards.pending(date(2026, 12, 16)) is None


def test_안_보낸_것_중_가장_오래된_것을_고른다(card_dir):
    for d in ("2026-12-16", "2026-12-17", "2026-12-18"):
        write(card_dir, d)
    day, _ = cards.pending(date(2026, 12, 18))
    assert day == date(2026, 12, 16)


def test_보낸_것은_다시_고르지_않는다(card_dir):
    write(card_dir, "2026-12-16")
    write(card_dir, "2026-12-17")
    cards.mark_sent(date(2026, 12, 16))
    day, _ = cards.pending(date(2026, 12, 17))
    assert day == date(2026, 12, 17)


def test_하루_건너뛰어도_카드가_사라지지_않는다(card_dir):
    """digest 가 12-16 에 돌고 12-17 을 건너뛴 뒤 12-18 에 돌아도,
    12-17 카드가 먼저 나가야 한다. 이것이 고치려던 결함이다."""
    for d in ("2026-12-16", "2026-12-17", "2026-12-18"):
        write(card_dir, d)
    day, _ = cards.pending(date(2026, 12, 16))
    cards.mark_sent(day)
    # 12-17 에는 digest 가 돌지 않았다.
    day, _ = cards.pending(date(2026, 12, 18))
    assert day == date(2026, 12, 17), "건너뛴 날 카드가 사라졌다"


def test_같은_날_두_번_돌아도_앞당겨_보내지_않는다(card_dir):
    write(card_dir, "2026-12-16")
    write(card_dir, "2026-12-17")
    day, _ = cards.pending(date(2026, 12, 16))
    cards.mark_sent(day)
    assert cards.pending(date(2026, 12, 16)) is None


def test_날짜가_아닌_파일은_무시한다(card_dir):
    (card_dir / "읽어보기.md").write_text("설명", encoding="utf-8")
    assert cards.pending(date(2026, 12, 16)) is None


def test_늦게_나가면_그_사실을_맨_앞에_적는다(card_dir):
    write(card_dir, "2026-12-17", "D-11 카드")
    day, path = cards.pending(date(2026, 12, 19))
    text = cards.read(day, path, date(2026, 12, 19))
    assert text.startswith("※ 원래 12월 17일에 보낼 카드입니다")
    assert "2일 밀렸습니다" in text
    assert text.rstrip().endswith("D-11 카드")


def test_제날짜에_나가면_군말을_붙이지_않는다(card_dir):
    write(card_dir, "2026-12-16", "D-12 카드")
    day, path = cards.pending(date(2026, 12, 16))
    assert cards.read(day, path, date(2026, 12, 16)) == "D-12 카드"


def test_보낸_목록은_쌓인다(card_dir):
    cards.mark_sent(date(2026, 12, 16))
    cards.mark_sent(date(2026, 12, 17))
    assert cards._sent() == {"2026-12-16", "2026-12-17"}
