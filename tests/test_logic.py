"""네트워크 없이 도는 회귀 테스트.

이 시스템은 4개월간 무인으로 돈다. 파싱과 알림 판단이 조용히 망가지면
"특가가 안 뜬 것"과 구분이 안 되므로, 순수 로직만이라도 빠르게 검증한다.

    ./.venv/Scripts/python.exe -m pytest tests/ -q
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from src.alert import evaluate, format_deal, format_digest, md, won
from src.config import load_config
from src.gflights import parse_itineraries
from src.models import Deal, Itinerary, Segment
from src.store import Store


# 실제 운영 설정(config/search.yaml)은 텔레그램 명령으로 수시로 바뀐다.
# 테스트가 그걸 읽으면 사용자가 목표가를 고칠 때마다 테스트가 깨진다.
FIXTURE_CONFIG = Path(__file__).parent / "fixture_search.yaml"


@pytest.fixture
def cfg():
    return load_config(FIXTURE_CONFIG)


@pytest.fixture
def store(tmp_path, monkeypatch):
    import src.store as store_mod

    monkeypatch.setattr(store_mod, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(store_mod, "HISTORY_PATH", tmp_path / "history.csv")
    monkeypatch.setattr(store_mod, "DATA_DIR", tmp_path)
    return Store.load()


def make_deal(price: int, *, entry="FCO", exit_city="FCO", airlines=("LH",)) -> Deal:
    return Deal(
        entry=entry,
        exit=exit_city,
        outbound_date=date(2027, 1, 3),
        inbound_date=date(2027, 1, 17),
        price_per_person=price,
        airlines=list(airlines),
        stops=1,
        deep_link="https://example.test",
        source="test",
        kind="open-jaw" if entry != exit_city else "round-trip",
    )


# ── 파서 ─────────────────────────────────────────────────────

def _payload(entries: list, best: list | None = None) -> str:
    """ds:1 스크립트를 흉내낸 최소 HTML.

    결과는 두 묶음으로 온다 — payload[2][0] "인기 출발 항공편",
    payload[3][0] "기타 출발 항공편".
    """
    doc = [None, None, [best or []], [entries], None, None, None, [None, [[], []]]]
    return (
        '<html><body><script class="ds:1">AF_initDataCallback({key: 1, data:'
        + json.dumps(doc)
        + ", sideChannel: {}});</script></body></html>"
    )


def _entry(price, dep=(2027, 1, 3), dep_t=(23, 0), arr=(2027, 1, 4), arr_t=(17, 55)):
    seg = [None] * 23
    seg[3], seg[4] = "ICN", "인천"
    seg[5], seg[6] = "피우미치노", "FCO"
    seg[8], seg[10] = list(dep_t), list(arr_t)
    seg[11] = 780
    seg[17] = "Boeing 777"
    seg[20], seg[21] = list(dep), list(arr)
    flight = [None] * 23
    flight[0] = "1"
    flight[1] = ["루프트한자"]
    flight[2] = [seg]
    flight[22] = [None] * 9
    price_block = [[None, price], "token"] if price is not None else [[], "token"]
    return [flight, price_block] + [None] * 9


def test_가격없는_항목은_건너뛰고_나머지는_살린다():
    """fast-flights 3.1.0 이 여기서 IndexError 로 결과 전체를 버린다."""
    html = _payload([_entry(1000), _entry(None), _entry(800), _entry(None)])
    got = parse_itineraries(html, passengers=1)
    assert [it.price_per_person for it in got] == [800, 1000]


def test_가격은_인원수로_나눠_1인당으로_정규화된다():
    """Google 표시가는 전체 인원 합계다. 2명이면 절반이 1인가."""
    html = _payload([_entry(5_000_000)])
    assert parse_itineraries(html, passengers=2)[0].price_per_person == 2_500_000


def test_시간성분_생략을_복원한다():
    # [8] -> 08:00, [None, 31] -> 00:31
    html = _payload([_entry(1000, dep_t=(8,), arr_t=(None, 31))])
    it = parse_itineraries(html, passengers=1)[0]
    assert (it.depart_at.hour, it.depart_at.minute) == (8, 0)
    assert (it.arrive_at.hour, it.arrive_at.minute) == (0, 31)


def test_결과가_없으면_빈_목록():
    assert parse_itineraries(_payload([]), passengers=1) == []


# ── 알림 판단 ────────────────────────────────────────────────

def test_임계값_이하면_알린다(cfg, store):
    decision = evaluate(make_deal(cfg.threshold_pp - 1), store, cfg)
    assert decision.send and decision.reason == "threshold"


def test_임계값_초과_최초관측은_알리지_않는다(cfg, store):
    assert not evaluate(make_deal(cfg.threshold_pp + 500_000), store, cfg).send


def test_충분히_떨어진_최저가_갱신은_알린다(cfg, store):
    base = cfg.threshold_pp + 1_000_000
    evaluate(make_deal(base), store, cfg)
    decision = evaluate(make_deal(int(base * 0.90)), store, cfg)
    assert decision.send and decision.reason == "new_low"


def test_미미한_하락은_알리지_않는다(cfg, store):
    base = cfg.threshold_pp + 1_000_000
    evaluate(make_deal(base), store, cfg)
    assert not evaluate(make_deal(base - 1_000), store, cfg).send


def test_같은_지문은_쿨다운_안에_다시_알리지_않는다(cfg, store):
    deal = make_deal(cfg.threshold_pp - 1)
    assert evaluate(deal, store, cfg).send
    store.mark_alerted(deal)
    # 같은 가격 재관측 — 더 싸지지 않았으므로 침묵해야 한다.
    assert not evaluate(make_deal(cfg.threshold_pp - 1), store, cfg).send


def test_쿨다운_중이라도_더_싸지면_다시_알린다(cfg, store):
    deal = make_deal(cfg.threshold_pp - 1)
    evaluate(deal, store, cfg)
    store.mark_alerted(deal)
    assert evaluate(make_deal(cfg.threshold_pp - 300_000), store, cfg).send


# ── 상태 저장소 ──────────────────────────────────────────────

def test_route_key_는_날짜의_하이픈과_충돌하지_않는다():
    """route_key 를 '-' 로 나누면 날짜가 쪼개진다. 다이제스트가 이걸 되쪼갠다."""
    key = make_deal(1, entry="FCO", exit_city="BCN").route_key
    assert key.split("|") == ["FCO", "BCN", "2027-01-03", "2027-01-17"]


def test_환산비는_표본이_쌓이면_보정된다(cfg, store):
    assert store.calibrated_ratio(0.70) == 0.70  # 표본 부족 -> 설정값
    for _ in range(6):
        store.add_calibration(ow_sum=5_000_000, actual=3_000_000)
    assert store.calibrated_ratio(0.70) == pytest.approx(0.60)


def test_왕복과_오픈조_환산비는_서로_섞이지_않는다(store):
    """오픈조는 왕복만큼 할인되지 않는다. 하나로 뭉치면 오픈조를 과소평가해
    후보 상위를 점령하고 비싼 SerpApi 크레딧을 낭비한다."""
    for _ in range(6):
        store.add_calibration(5_000_000, 3_550_000, "round-trip")   # 0.71
        store.add_calibration(5_000_000, 4_000_000, "open-jaw")     # 0.80

    assert store.calibrated_ratio(0.70, "round-trip") == pytest.approx(0.71)
    assert store.calibrated_ratio(0.80, "open-jaw") == pytest.approx(0.80)


def test_예전_단일_환산비_형식도_읽힌다(store):
    """state.json 은 코드 변경을 넘어 살아남는다. 옛 표본은 전부 왕복이었다."""
    store.state["calibration"] = {"samples": [[5_000_000, 3_550_000]] * 6, "ratio": 0.71}

    assert store.calibrated_ratio(0.70, "round-trip") == pytest.approx(0.71)
    assert store.calibrated_ratio(0.80, "open-jaw") == 0.80  # 오픈조 표본은 없음
    assert "samples" not in store.state["calibration"]       # 새 형식으로 이관됨


def test_serpapi_예산은_날짜가_바뀌면_초기화된다(store):
    store.serp_budget(240, 8)
    store.spend_serp(3)
    assert store.serp_budget(240, 8) == (237, 5)
    store.state["serpapi"]["day"] = "1999-01-01"
    _, day_left = store.serp_budget(240, 8)
    assert day_left == 8


def test_오래된_알림_이력은_정리된다(store):
    store.state["alerts"] = {
        "old": (datetime.now() - timedelta(days=30)).isoformat(),
        "new": datetime.now().isoformat(),
    }
    store.prune_alerts(keep_days=14)
    assert list(store.state["alerts"]) == ["new"]


# ── 표시 ─────────────────────────────────────────────────────

def test_금액_표기(cfg):
    assert won(2_870_000) == "287만원"      # 100만 이상은 소수점을 떼서 읽기 쉽게
    assert won(950_000) == "95.0만원"       # 100만 미만은 소수 첫째 자리까지


def test_날짜_표기는_윈도우에서도_동작한다():
    # strftime("%-m/%-d") 는 Windows 에서 ValueError 를 낸다.
    assert md(date(2027, 1, 3)) == "1/3"


def test_알림_메시지에_핵심정보가_들어간다(cfg, store):
    deal = make_deal(2_870_000, entry="FCO", exit_city="BCN")
    text = format_deal(deal, cfg, evaluate(deal, store, cfg))
    assert "287만원" in text
    assert "오픈조" in text
    assert deal.deep_link in text


def test_다이제스트는_이력이_없어도_렌더링된다(cfg, store):
    assert "일일 요약" in format_digest(cfg, store)


def test_다이제스트가_route_key_를_바르게_분해한다(cfg, store):
    evaluate(make_deal(2_900_000, entry="FCO", exit_city="BCN"), store, cfg)
    text = format_digest(cfg, store)
    assert "ICN→FCO / BCN→ICN" in text and "오픈조" in text


def _aged(store, route_key: str, days: int) -> None:
    """그 조합을 며칠 전에 본 것으로 만든다."""
    from src.clock import now as kst_now
    seen = (kst_now() - timedelta(days=days)).isoformat(timespec="seconds")
    store.state["best_by_route"][route_key]["last_seen"] = seen


def test_오래_못_본_가격은_최근_조회라고_말하지_않는다(cfg, store):
    """2026-12-16 결함. 9월에 한 번 본 270만원이 석 달 내내 요약 1위에 링크까지
    달려 올라갔고 '목표 달성' 까지 찍혔다. 실제로 살 수 있는 값은 344만원이었다."""
    evaluate(make_deal(2_700_000, entry="MAD", exit_city="MAD"), store, cfg)
    evaluate(make_deal(3_440_000, entry="LIS", exit_city="LIS"), store, cfg)
    keys = list(store.state["best_by_route"])
    stale = [k for k in keys if k.startswith("MAD|MAD")][0]
    _aged(store, stale, 90)

    text = format_digest(cfg, store)
    assert "270만원" not in text, "석 달 된 값을 최근 조회라고 내놓았다"
    assert "344만원" in text
    assert "목표" in text and "달성" not in text
    assert "1개는 뺐습니다" in text


def test_모두_오래되었으면_숨기지_않고_낡았다고_밝힌다(cfg, store):
    """스윕이 오래 멈춘 경우. 아무것도 안 보여 주는 것보다는 낫다."""
    evaluate(make_deal(2_700_000, entry="MAD", exit_city="MAD"), store, cfg)
    for k in list(store.state["best_by_route"]):
        _aged(store, k, 90)
    text = format_digest(cfg, store)
    assert "270만원" in text
    assert "1개는 뺐습니다" in text


def test_최근에_본_값은_그대로_쓴다(cfg, store):
    evaluate(make_deal(2_700_000, entry="MAD", exit_city="MAD"), store, cfg)
    _aged(store, list(store.state["best_by_route"])[0], 1)
    text = format_digest(cfg, store)
    assert "270만원" in text
    assert "뺐습니다" not in text


# ── 확인 슬롯 배분 ───────────────────────────────────────────

class _FakeSerp:
    """SerpApiClient 대역. 예산만 흉내낸다."""

    def __init__(self, enabled: bool, month_left: int = 0, day_left: int = 0):
        self.enabled = enabled
        self._left = (month_left, day_left)

    def remaining(self):
        return self._left


def _cands(n_same: int, n_open: int):
    from src.models import Candidate

    out = []
    # 오픈조를 더 싸게 만들어 정렬 상 앞에 오게 한다 — 예산이 없으면
    # 이들이 슬롯을 다 먹어치우는 상황이 재현된다.
    for i in range(n_open):
        out.append(Candidate("FCO", "BCN", date(2027, 1, 3), date(2027, 1, 17), 3_000_000 + i))
    for i in range(n_same):
        out.append(Candidate("FCO", "FCO", date(2027, 1, 3), date(2027, 1, 17), 3_500_000 + i))
    out.sort(key=lambda c: c.estimated_pp)
    return out


def test_serpapi가_없으면_오픈조는_슬롯을_먹지_않는다(cfg):
    """실측에서 확인 슬롯 30개 중 24개가 확인 불가능한 오픈조로 낭비됐다."""
    from src.sweep import SweepResult, _select_for_confirmation

    result = SweepResult(mode="full")
    picked = _select_for_confirmation(cfg, _cands(10, 24), _FakeSerp(False), result, limit=10)

    assert len(picked) == 10
    assert all(not c.is_open_jaw for c in picked)
    assert result.skipped_open_jaw == 24


def test_오픈조는_남은_크레딧만큼만_확인한다(cfg, monkeypatch):
    from src.sweep import SweepResult, _select_for_confirmation

    monkeypatch.setattr(cfg, "serpapi_per_sweep_cap", 99)  # 스윕당 상한은 여기선 무관
    result = SweepResult(mode="full")
    serp = _FakeSerp(True, month_left=100, day_left=3)  # 오늘 3콜만 남음
    picked = _select_for_confirmation(cfg, _cands(10, 24), serp, result, limit=10)

    assert sum(c.is_open_jaw for c in picked) == 3
    assert len(picked) == 10


def test_한_스윕이_일일_오픈조_예산을_통째로_삼키지_않는다(cfg):
    """전부 첫 스윕이 써버리면 하루 중 나머지 시간대는 오픈조를 못 본다."""
    from src.sweep import SweepResult, _select_for_confirmation

    result = SweepResult(mode="full")
    serp = _FakeSerp(True, month_left=240, day_left=8)  # 예산은 넉넉하지만
    picked = _select_for_confirmation(cfg, _cands(10, 24), serp, result, limit=10)

    assert sum(c.is_open_jaw for c in picked) == cfg.serpapi_per_sweep_cap


def test_한도보다_후보가_적으면_있는_만큼만(cfg):
    from src.sweep import SweepResult, _select_for_confirmation

    result = SweepResult(mode="full")
    picked = _select_for_confirmation(cfg, _cands(2, 0), _FakeSerp(False), result, limit=30)
    assert len(picked) == 2


def test_hot_목록에_같은_조합이_두_번_들어가지_않는다(cfg):
    """확인된 딜과 미확인 후보는 estimated_pp 가 달라서, dict 통째로 비교하면
    같은 조합이 중복 등록됐다 (hot 스윕에 1/4·1/14 가 두 번 나왔다)."""
    from src.models import Candidate
    from src.sweep import SweepResult, _hot_list

    out, back = date(2027, 1, 4), date(2027, 1, 14)
    result = SweepResult(mode="full")
    result.confirmed = [make_deal(3_413_320)]
    result.confirmed[0].outbound_date, result.confirmed[0].inbound_date = out, back

    # 같은 조합이 후보로도 남아 있는 상황
    selected = [Candidate("FCO", "FCO", out, back, 3_550_104)]

    hot = _hot_list(cfg, selected, result)
    idents = [(h["entry"], h["exit"], h["outbound_date"], h["inbound_date"]) for h in hot]
    assert len(idents) == len(set(idents))
    assert len(hot) == 1


def test_테스트_알림은_진짜와_구분된다(cfg, store):
    """샘플 알림이 진짜와 똑같이 생기면, 나중에 실제 특가가 떠도 무시하게 된다."""
    from src.alert import TEST_SOURCE

    deal = make_deal(2_870_000)
    deal.source = TEST_SOURCE
    text = format_deal(deal, cfg, evaluate(deal, store, cfg))

    assert "[테스트]" in text
    assert "실제 조회 결과가 아닙니다" in text
    assert "목표가 달성" not in text


def test_진짜_알림에는_테스트_표시가_없다(cfg, store):
    deal = make_deal(2_870_000)
    deal.source = "gflights"
    text = format_deal(deal, cfg, evaluate(deal, store, cfg))

    assert "[테스트]" not in text
    assert "목표가 달성" in text
    assert "출처: gflights" in text


# ── 다이제스트에 실행 가능한 정보가 들어가는가 ──────────────────

def test_노선_표기는_왕복과_오픈조를_구분한다():
    from src.alert import route_label

    assert route_label("ICN", "FCO", "FCO") == "ICN↔FCO"   # FCO→FCO 는 읽기 나쁘다
    assert route_label("ICN", "FCO", "MAD") == "ICN→FCO / MAD→ICN"


def test_예약_링크는_저장하지_않고_매번_생성한다(cfg):
    """상태에 링크를 쌓지 않으므로 이미 기록된 옛 항목에도 링크가 붙는다."""
    from src.alert import booking_link

    rt = booking_link(cfg, "FCO", "FCO", date(2027, 1, 4), date(2027, 1, 16))
    oj = booking_link(cfg, "FCO", "MAD", date(2027, 1, 4), date(2027, 1, 16))

    assert rt.startswith("https://www.google.com/travel/flights")
    assert "curr=KRW" in rt
    assert rt != oj  # 오픈조는 다른 여정이므로 링크도 달라야 한다


def test_다이제스트에_항공사와_링크가_들어간다(cfg, store):
    """가격만 알려주면 직접 확인할 방법이 없다."""
    deal = make_deal(3_413_320, airlines=["루프트한자", "ITA"])
    deal.outbound_date, deal.inbound_date = date(2027, 1, 4), date(2027, 1, 16)
    evaluate(deal, store, cfg)

    text = format_digest(cfg, store)
    assert "루프트한자" in text
    assert "경유 1회" in text
    assert 'href="https://www.google.com/travel/flights' in text
    assert "ICN↔FCO" in text


# ── 빈 응답 재시도 ───────────────────────────────────────────

def _fetcher_with_responses(cfg, monkeypatch, responses):
    """fetch_flights_html 을 대역으로 갈아끼운 Fetcher. responses 는 HTML 목록."""
    import src.gflights as gf

    calls = {"n": 0}

    def fake_fetch(query, proxy=None):
        i = min(calls["n"], len(responses) - 1)
        calls["n"] += 1
        return responses[i]

    monkeypatch.setattr(gf, "fetch_flights_html", fake_fetch)
    monkeypatch.setattr(gf.time, "sleep", lambda *_: None)  # 테스트에서 대기 제거
    return gf.Fetcher(cfg), calls


def test_빈_응답은_재시도해서_살려낸다(cfg, monkeypatch):
    """Google 이 오류가 아닌 정상 응답에 0건을 담아 보낼 때가 있다. 실측에서
    84개 구간 중 9개가 이렇게 사라졌고, 재조회하니 전부 결과가 있었다."""
    empty, full = _payload([]), _payload([_entry(2_000_000)])
    fetcher, calls = _fetcher_with_responses(cfg, monkeypatch, [empty, full])

    got = fetcher.one_way("ICN", "FCO", date(2027, 1, 6))

    assert len(got) == 1
    assert calls["n"] == 2                 # 한 번 더 조회했다
    assert fetcher.empty_recovered == 1
    assert fetcher.failures == 0           # 빈 응답은 실패가 아니다


def test_진짜로_결과가_없으면_상한만큼만_재시도한다(cfg, monkeypatch):
    """노선 자체가 없는 구간까지 무한정 재시도하면 스윕이 느려진다."""
    fetcher, calls = _fetcher_with_responses(cfg, monkeypatch, [_payload([])])

    got = fetcher.one_way("ICN", "BLQ", date(2027, 1, 6))

    assert got == []
    assert calls["n"] == cfg.empty_retries + 1
    assert fetcher.empty_final == 1
    assert fetcher.empty_recovered == 0


def test_결과가_있으면_재시도하지_않는다(cfg, monkeypatch):
    fetcher, calls = _fetcher_with_responses(cfg, monkeypatch, [_payload([_entry(1_000)])])

    fetcher.one_way("ICN", "FCO", date(2027, 1, 4))

    assert calls["n"] == 1
    assert fetcher.empty_recovered == 0


# ── 시간대 ───────────────────────────────────────────────────

def test_시계는_러너의_UTC_가_아니라_한국시간을_쓴다(monkeypatch):
    """러너는 UTC 로 돈다. 한국시간 8/23 새벽 2시에 받은 요약에 8/22 가 찍혔다."""
    import src.clock as clock
    from datetime import datetime as real_dt, timezone as real_tz

    class FakeDatetime(real_dt):
        @classmethod
        def now(cls, tz=None):
            # 실제 순간: 2026-08-22 17:09 UTC = 2026-08-23 02:09 KST
            utc = real_dt(2026, 8, 22, 17, 9, tzinfo=real_tz.utc)
            return utc.astimezone(tz) if tz else utc.replace(tzinfo=None)

    monkeypatch.setattr(clock, "datetime", FakeDatetime)

    assert clock.now() == real_dt(2026, 8, 23, 2, 9)
    assert clock.today() == date(2026, 8, 23)


def test_serpapi_일일한도는_한국_자정에_초기화된다(store, monkeypatch):
    """UTC 자정 기준이면 한국시간 오전 9시에 한도가 풀린다."""
    import src.store as store_mod

    monkeypatch.setattr(store_mod, "today", lambda: date(2026, 8, 23))
    store.serp_budget(240, 8)
    store.spend_serp(8)
    assert store.serp_budget(240, 8)[1] == 0

    monkeypatch.setattr(store_mod, "today", lambda: date(2026, 8, 24))
    assert store.serp_budget(240, 8)[1] == 8   # 한국 자정을 넘겨 초기화


# ── 텔레그램 명령 ────────────────────────────────────────────

@pytest.fixture
def cfgfile(tmp_path):
    """건드려도 되는 설정 파일 사본."""
    import shutil

    dst = tmp_path / "search.yaml"
    shutil.copy2(FIXTURE_CONFIG, dst)
    return dst


def _run(text, cfgfile, store):
    from src.commands import handle
    from src.config import load_config

    return handle(text, load_config(cfgfile), store, cfgfile)


def test_목표가_명령은_만원_단위로_받는다(cfgfile, store):
    from src.config import load_config

    reply, changed = _run("/목표 320", cfgfile, store)

    assert changed
    assert load_config(cfgfile).threshold_pp == 3_200_000
    assert "320만원" in reply


def test_목표가는_원_단위로도_받는다(cfgfile, store):
    from src.config import load_config

    _run("/목표 3300000", cfgfile, store)
    assert load_config(cfgfile).threshold_pp == 3_300_000


def test_설정을_고쳐도_주석이_살아남는다(cfgfile, store):
    """search.yaml 의 주석은 왜 그 값인지를 설명한다. 잃으면 안 된다."""
    before = cfgfile.read_text(encoding="utf-8")
    assert "BLQ" in before  # 제외 이유를 적어둔 주석

    _run("/목표 320", cfgfile, store)

    after = cfgfile.read_text(encoding="utf-8")
    assert "BLQ" in after
    assert "실측" in after


def test_말도_안되는_값은_거부하고_설정을_건드리지_않는다(cfgfile, store):
    from src.config import load_config

    original = load_config(cfgfile).threshold_pp
    reply, changed = _run("/목표 999999999", cfgfile, store)

    assert not changed
    assert load_config(cfgfile).threshold_pp == original


def test_도시_추가와_제거(cfgfile, store):
    from src.config import load_config

    _run("/도시 추가 FLR", cfgfile, store)
    assert "FLR" in load_config(cfgfile).entry_airports

    _run("/도시 제거 FLR", cfgfile, store)
    assert "FLR" not in load_config(cfgfile).entry_airports


def test_도시를_전부_지우려_하면_되돌린다(cfgfile, store):
    """설정이 깨지면 파이프라인 전체가 멈춘다."""
    from src.config import load_config

    codes = load_config(cfgfile).entry_airports
    reply, changed = _run("/도시 제거 " + " ".join(codes), cfgfile, store)

    assert not changed
    assert "⚠️" in reply                                  # 이유를 알려준다
    assert load_config(cfgfile).entry_airports == codes   # 원상복구


def test_날짜_변경(cfgfile, store):
    from src.config import load_config

    _run("/날짜 출발 01-03 01-05", cfgfile, store)
    cfg = load_config(cfgfile)
    assert cfg.outbound_dates[0] == date(2027, 1, 3)
    assert cfg.outbound_dates[-1] == date(2027, 1, 5)


def test_출발창이_도착창을_넘어서면_되돌린다(cfgfile, store):
    from src.config import load_config

    before = load_config(cfgfile).outbound_dates
    reply, changed = _run("/날짜 출발 01-02 01-25", cfgfile, store)  # 도착창과 겹침

    assert not changed
    assert "⚠️" in reply
    assert load_config(cfgfile).outbound_dates == before


def test_모르는_명령은_도움말을_준다(cfgfile, store):
    reply, changed = _run("/아무거나", cfgfile, store)
    assert not changed
    assert "/목표" in reply


def test_허가되지_않은_chat_id_의_명령은_무시된다(cfg, store, monkeypatch, tmp_path):
    """봇은 공개돼 있어 누구나 말을 걸 수 있다."""
    import src.commands as cmds

    monkeypatch.setattr(cmds, "OFFSET_PATH", tmp_path / "telegram.json")
    monkeypatch.setattr(cmds, "DATA_DIR", tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111")
    monkeypatch.setattr(
        cmds, "fetch_updates",
        lambda c, o: [cmds.Update(1, 999, "/목표 100"), cmds.Update(2, 111, "/상태")],
    )
    sent = []
    monkeypatch.setattr(cmds, "send", lambda c, t, **k: sent.append(t) or True)

    result = cmds.run(load_config(FIXTURE_CONFIG), store)

    assert result.rejected == 1      # 낯선 chat_id
    assert result.processed == 1     # 등록된 chat_id 만
    assert result.applied == 0       # /상태 는 설정을 안 바꾼다
    assert cmds._read_offset() == 3              # 둘 다 소비 확정


def test_예약_링크는_가격이_안_떨어져도_채워진다(cfg, store):
    """best_by_route 는 가격이 갱신될 때만 덮어썼다. 값이 안 떨어지는 노선은
    영영 링크가 비어서 대시보드에 '열기' 버튼이 안 나왔다."""
    first = make_deal(3_400_000)
    first.deep_link = ""
    evaluate(first, store, cfg)
    assert store.state["best_by_route"][first.route_key].get("link") == ""

    # 같은 가격 재관측 — 최저가는 그대로지만 링크는 최신이어야 한다
    again = make_deal(3_400_000)
    again.deep_link = "https://example.test/booking"
    evaluate(again, store, cfg)

    entry = store.state["best_by_route"][again.route_key]
    assert entry["link"] == "https://example.test/booking"
    assert entry["price"] == 3_400_000   # 최저가 기록은 유지


def test_대시보드_링크가_알림과_요약에_들어간다(cfg, store):
    """가격만 보고 끝나지 않게, 다른 조합을 볼 수 있는 경로를 같이 준다."""
    assert cfg.dashboard_url.startswith("https://")

    deal = make_deal(2_900_000)
    assert cfg.dashboard_url in format_deal(deal, cfg, evaluate(deal, store, cfg))
    assert cfg.dashboard_url in format_digest(cfg, store)


def test_대시보드_주소가_비면_링크를_넣지_않는다(cfg, store, monkeypatch):
    monkeypatch.setattr(cfg, "dashboard_url", "")

    deal = make_deal(2_900_000)
    assert "대시보드" not in format_deal(deal, cfg, evaluate(deal, store, cfg))
    assert "대시보드" not in format_digest(cfg, store)


def test_영문_명령과_한글_명령이_같이_동작한다(cfgfile, store):
    """텔레그램 자동완성 메뉴는 영문 이름만 받는다 (한글은 BOT_COMMAND_INVALID).
    메뉴는 영문으로 등록하되 한글 입력도 계속 받아야 한다."""
    from src.config import load_config

    for cmd, expected in [("/target 310", 3_100_000), ("/목표 320", 3_200_000)]:
        _, changed = _run(cmd, cfgfile, store)
        assert changed, cmd
        assert load_config(cfgfile).threshold_pp == expected

    for cmd in ("/status", "/상태", "/city", "/도시"):
        reply, changed = _run(cmd, cfgfile, store)
        assert not changed
        assert "모르는 명령" not in reply, cmd


def test_자동완성_메뉴는_영문_이름만_쓴다():
    """한글 이름을 보내면 텔레그램이 400 BOT_COMMAND_INVALID 로 거부한다."""
    import inspect
    import re

    from src.commands import publish_commands

    names = re.findall(r'"command":\s*"([^"]+)"', inspect.getsource(publish_commands))
    assert names
    assert all(re.fullmatch(r"[a-z0-9_]{1,32}", n) for n in names), names


# ── 여러 대화 지원 ───────────────────────────────────────────

def test_알림은_등록된_모든_대화로_간다(cfg, monkeypatch):
    """개인방과 단체방을 함께 쓸 수 있어야 한다."""
    import src.alert as al

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111, -222")
    sent = []

    class Resp:
        status_code = 200
    monkeypatch.setattr(al.requests, "post",
                        lambda *a, **k: sent.append(k["json"]["chat_id"]) or Resp())

    assert al.send(cfg, "테스트")
    assert sent == ["111", "-222"]


def test_한_대화가_막혀도_나머지에는_간다(cfg, monkeypatch):
    """봇을 차단했거나 그룹에서 나갔다고 다른 사람 알림까지 끊기면 안 된다."""
    import src.alert as al

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111,-222")

    class Resp:
        def __init__(self, code): self.status_code, self.text = code, "blocked"
    calls = []

    def fake_post(*a, **k):
        cid = k["json"]["chat_id"]
        calls.append(cid)
        return Resp(403 if cid == "111" else 200)
    monkeypatch.setattr(al.requests, "post", fake_post)

    assert al.send(cfg, "테스트")      # 하나라도 갔으면 성공
    assert calls == ["111", "-222"]


def test_명령_답장은_명령이_온_대화로만_간다(cfg, store, monkeypatch, tmp_path):
    """개인방에서 물었는데 단체방에 답이 가면 곤란하다."""
    import src.commands as cmds

    monkeypatch.setattr(cmds, "OFFSET_PATH", tmp_path / "telegram.json")
    monkeypatch.setattr(cmds, "DATA_DIR", tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111,-222")
    monkeypatch.setattr(cmds, "fetch_updates",
                        lambda c, o: [cmds.Update(1, -222, "/상태")])
    seen = []
    monkeypatch.setattr(cmds, "send",
                        lambda c, t, **k: seen.append(k.get("chat_id")) or True)

    result = cmds.run(load_config(FIXTURE_CONFIG), store)

    assert result.processed == 1 and result.rejected == 0
    assert seen == ["-222"]          # 단체방에서 왔으니 단체방으로만


def test_목록에_없는_대화는_여전히_거부한다(cfg, store, monkeypatch, tmp_path):
    import src.commands as cmds

    monkeypatch.setattr(cmds, "OFFSET_PATH", tmp_path / "telegram.json")
    monkeypatch.setattr(cmds, "DATA_DIR", tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111,-222")
    monkeypatch.setattr(cmds, "fetch_updates",
                        lambda c, o: [cmds.Update(1, 999, "/목표 100")])
    monkeypatch.setattr(cmds, "send", lambda c, t, **k: True)

    result = cmds.run(load_config(FIXTURE_CONFIG), store)
    assert result.rejected == 1 and result.processed == 0


# ── 날짜 입력의 실제 형태 ────────────────────────────────────

@pytest.mark.parametrize("text,expect_start,expect_end", [
    ("/날짜 출발 2026-12-29부터 2027-01-01", date(2026, 12, 29), date(2027, 1, 1)),
    ("/날짜 출발 2026-12-29 2027-01-01",     date(2026, 12, 29), date(2027, 1, 1)),
    ("/날짜출발 2026-12-29 2027-01-01",      date(2026, 12, 29), date(2027, 1, 1)),
    ("/dates out 2026-12-29 2027-01-01",   date(2026, 12, 29), date(2027, 1, 1)),
    # 연도를 빼면 지금 창에서 가장 가까운 해로 본다. 1월 여행의 "12-29" 는
    # 11개월 뒤가 아니라 직전 12월이다.
    ("/날짜 출발 12/29 ~ 1/1",               date(2026, 12, 29), date(2027, 1, 1)),
    ("/날짜 출발 12-29 01-01",               date(2026, 12, 29), date(2027, 1, 1)),
])
def test_사람이_실제로_치는_날짜_형태를_받는다(cfgfile, store, text, expect_start, expect_end):
    from src.config import load_config

    reply, changed = _run(text, cfgfile, store)
    assert changed, reply
    cfg = load_config(cfgfile)
    assert cfg.outbound_dates[0] == expect_start
    assert cfg.outbound_dates[-1] == expect_end


def test_연도를_직접_적은_역순은_오타로_보고_거부한다(cfgfile, store):
    reply, changed = _run("/날짜 출발 2027-01-05 2027-01-01", cfgfile, store)
    assert not changed
    assert "빠릅니다" in reply


def test_날짜를_못_읽으면_예시를_알려준다(cfgfile, store):
    reply, changed = _run("/날짜 출발 아무말", cfgfile, store)
    assert not changed
    assert "2026-12-29" in reply      # 실제로 쓸 수 있는 예시


def test_조건이_바뀌면_못_사는_옛_기록을_버린다(cfg, store):
    """1월 창을 12월로 옮기면 1/4 출발 기록은 이제 살 수 없는 조합이다.
    그대로 두면 대시보드가 못 사는 가격을 '현재 최저가' 로 보여준다."""
    keep = make_deal(3_400_000)                    # 현재 창 안 (1/3 → 1/17)
    gone = make_deal(3_100_000)
    gone.outbound_date, gone.inbound_date = date(2026, 12, 29), date(2027, 1, 2)
    for d in (keep, gone):
        evaluate(d, store, cfg)
    assert store.state["global_best"]["price"] == 3_100_000

    dropped = store.prune_stale(cfg)

    assert dropped == 1
    assert gone.route_key not in store.state["best_by_route"]
    assert keep.route_key in store.state["best_by_route"]
    assert store.state["global_best"]["price"] == 3_400_000   # 최저가 재계산


def test_로직_명령이_지금_뭘_하는지_설명한다(cfg, store):
    """/상태 는 결과만 보여준다. 조건을 바꾼 뒤 '맞게 돌고 있나' 를 확인할
    방법이 없어서 만든 명령이다."""
    from src.commands import _logic

    text = _logic(cfg, store)

    assert "로마(FCO)" in text                    # 공항코드만이 아니라 도시 이름도
    assert "2027-01-02" in text                   # 출발창
    assert "2027-01-16" in text                   # 도착창
    assert "비즈니스 2석" in text
    assert "1,715개" in text                      # 7×7×5×7 조합 수
    assert "84회" in text                         # 편도 조회 수
    assert "4시간마다" in text and "매시간" in text  # 주기


def test_로직_명령의_별칭(cfgfile, store):
    for alias in ("/로직", "/logic", "/설명"):
        reply, changed = _run(alias, cfgfile, store)
        assert not changed
        assert "지금 하고 있는 일" in reply, alias


# ── 두 결과 묶음 ─────────────────────────────────────────────

def test_인기와_기타_묶음을_모두_읽는다():
    """Google 은 결과를 '인기 출발 항공편'(payload[2][0])과
    '기타 출발 항공편'(payload[3][0]) 두 묶음으로 내려준다. 어느 쪽이 싼지는
    그때그때 다르다. [3] 만 읽던 동안 왕복 최저가를 1인 15만원씩 놓쳤고,
    알림이 실제 최저가가 아닌 항공편을 가리켰다."""
    html = _payload(entries=[_entry(7_031_600)], best=[_entry(6_722_200)])

    got = parse_itineraries(html, passengers=2)

    assert [it.price_per_person for it in got] == [3_361_100, 3_515_800]


def test_한쪽_묶음만_있어도_동작한다():
    assert len(parse_itineraries(_payload([_entry(1000)]), 1)) == 1
    assert len(parse_itineraries(_payload([], best=[_entry(1000)]), 1)) == 1
    assert parse_itineraries(_payload([], best=[]), 1) == []


def test_두_묶음에_같은_여정이_있으면_한_번만_센다():
    """인기 묶음은 기타 묶음의 일부를 다시 보여주기도 한다."""
    same = _entry(1_000_000)
    got = parse_itineraries(_payload(entries=[same], best=[same]), passengers=1)
    assert len(got) == 1


def test_가격이_같아도_다른_여정이면_둘_다_남는다():
    a = _entry(1_000_000, dep_t=(9, 0))
    b = _entry(1_000_000, dep_t=(21, 0))
    got = parse_itineraries(_payload(entries=[a], best=[b]), passengers=1)
    assert len(got) == 2


def test_알림은_가는_편만_설명한다는_것을_밝힌다(cfg, store):
    """왕복 조회 결과에는 가는 편 구간만 담긴다 (가격은 왕복 총액).
    여정 전체인 것처럼 쓰면 링크를 눌렀을 때 '전혀 다른 항공편' 으로 보인다."""
    deal = make_deal(3_361_100, airlines=["카타르항공"])
    deal.outbound_depart = datetime(2026, 12, 30, 0, 20)
    deal.outbound_arrive = datetime(2026, 12, 30, 13, 25)
    deal.outbound_via = "DOH"
    deal.korea_arrival = datetime(2027, 1, 9, 17, 30)

    text = format_deal(deal, cfg, evaluate(deal, store, cfg))

    assert "가는 편" in text
    assert "DOH" in text                      # 경유지를 밝혀 찾아갈 수 있게
    assert "12/30 00:20" in text
    assert "오는 편" in text
    assert "왕복" in text                      # 가격이 무엇의 합인지


# ── 같은 도시 왕복은 추정하지 않는다 ──────────────────────────

def _legs(cfg, cities, n_out=None, n_in=None, price=2_500_000):
    """편도 스캔 결과를 흉내낸다."""
    seg = Segment("ICN", "XXX", datetime(2027, 1, 3, 10), datetime(2027, 1, 3, 20))
    def it(p):
        return Itinerary(price_per_person=p, airlines=["LH"], segments=[seg])
    outs = cfg.outbound_dates[: n_out or len(cfg.outbound_dates)]
    ins = cfg.return_search_dates[: n_in or len(cfg.return_search_dates)]
    ob = {(c, d): it(price) for c in cities for d in outs}
    ib = {(c, d): it(price) for c in cities for d in ins}
    return ob, ib


def test_같은_도시_왕복은_비싸_보여도_전부_조회한다(cfg, store):
    """편도 합산은 왕복가를 예측하는 힘이 약하다 (실측 환산비 0.563~0.941).
    추정으로 거르면 실제로 싼 조합이 탈락한다 — 전수 감사에서 80개 중 10개 이상."""
    from src.sweep import _same_city_targets

    # 편도 합산이 임계값을 한참 넘는 값이어도 걸러지면 안 된다
    ob, ib = _legs(cfg, ["FCO", "BCN"], price=9_000_000)

    targets = _same_city_targets(cfg, store, ob, ib)

    assert len(targets) == 2 * len(cfg.outbound_dates) * len(cfg.return_search_dates)
    assert all(not t.is_open_jaw for t in targets)


def test_조합이_상한을_넘으면_상한만큼만_조회한다(cfg, store, monkeypatch):
    from src.sweep import _same_city_targets

    monkeypatch.setattr(cfg, "direct_roundtrip_cap", 10)
    ob, ib = _legs(cfg, ["FCO", "BCN", "MAD"])

    assert len(_same_city_targets(cfg, store, ob, ib)) == 10


def test_상한을_넘으면_스윕마다_다른_구간을_훑는다(cfg, store, monkeypatch):
    """늘 같은 상위 N 만 보면 나머지는 영영 확인되지 않는다."""
    from src.sweep import _same_city_targets

    monkeypatch.setattr(cfg, "direct_roundtrip_cap", 10)
    # 도시마다 가격을 달리해 순위를 만든다
    ob, ib = _legs(cfg, ["FCO"])
    for i, key in enumerate(list(ob)):
        ob[key] = Itinerary(2_000_000 + i * 100_000, ["LH"], ob[key].segments)

    first = {t.key for t in _same_city_targets(cfg, store, ob, ib)}
    second = {t.key for t in _same_city_targets(cfg, store, ob, ib)}

    assert first != second          # 순환했다
    assert len(first | second) > 10  # 두 번에 걸쳐 더 넓게 덮었다


def test_오픈조는_보수적_환산비로_거른다(cfg, store):
    """중앙값으로 거르면 싼 쪽 꼬리가 과대 추정돼 탈락한다.
    실측 분포(0.563~0.941)처럼 넓게 퍼진 표본으로 확인한다."""
    for pct in range(56, 96):            # 0.56 ~ 0.95 를 고르게
        store.add_calibration(1_000_000, pct * 10_000, "open-jaw")

    median = store.calibrated_ratio(0.80, "open-jaw")
    screening = store.screening_ratio(0.80, "open-jaw", 10)

    assert median == pytest.approx(0.76, abs=0.02)
    assert screening == pytest.approx(0.60, abs=0.02)
    assert screening < median            # 스크리닝은 더 낮게 잡아 덜 거른다


def test_보수적_환산비는_싼_조합을_살려낸다(cfg, store):
    """실제로 있었던 누락: 추정 386.9만으로 걸러졌지만 실제는 329.8만이었다."""
    for pct in range(56, 96):
        store.add_calibration(1_000_000, pct * 10_000, "open-jaw")

    ow_sum = 5_318_562                   # LIS 12/29~1/12 의 편도 합산
    trigger = cfg.threshold_trigger_pp()

    with_median = ow_sum * store.calibrated_ratio(0.80, "open-jaw")
    with_screening = ow_sum * store.screening_ratio(0.80, "open-jaw", 10)

    assert with_median > trigger         # 중앙값이면 탈락했다
    assert with_screening <= trigger     # 보수적 비율이면 확인 대상에 남는다


def test_표본이_적으면_설정값을_쓴다(cfg, store):
    assert store.screening_ratio(0.80, "open-jaw", 10) == 0.80


# ── 역대 최저 갱신은 전체 기준이어야 한다 ────────────────────

def test_전체_최저보다_비싸면_최저갱신_알림을_보내지_않는다(cfg, store):
    """노선별로 판단하면 이미 아는 것보다 비싼 가격에 '최저 갱신' 이 뜬다.
    실제로 전체 최저 299만원인 상태에서 336만원 알림이 나갔다 — 그 노선의
    옛 기록(440만원)보다는 쌌기 때문이다."""
    cheap = make_deal(2_994_000, entry="BCN", exit_city="BCN")
    evaluate(cheap, store, cfg)                       # 전체 최저 299.4만

    expensive_route = make_deal(4_400_000, entry="MAD", exit_city="MAD")
    evaluate(expensive_route, store, cfg)             # 그 노선 첫 관측

    # 그 노선 기준으로는 -24% 지만, 전체 최저(299만)보다는 비싸다
    decision = evaluate(make_deal(3_357_000, entry="MAD", exit_city="MAD"), store, cfg)

    assert not decision.send


def test_전체_최저를_깨면_알린다(cfg, store):
    evaluate(make_deal(4_000_000, entry="BCN", exit_city="BCN"), store, cfg)

    decision = evaluate(make_deal(3_400_000, entry="MAD", exit_city="MAD"), store, cfg)

    assert decision.send and decision.reason == "new_low"
    assert decision.previous_best == 4_000_000        # 노선이 아니라 전체 기준


def test_임계값_이하는_전체_최저가_아니어도_알린다(cfg, store):
    """목표 달성은 그 자체로 알릴 가치가 있다. 더 싼 게 있어도 마찬가지다."""
    evaluate(make_deal(2_500_000, entry="BCN", exit_city="BCN"), store, cfg)

    decision = evaluate(make_deal(2_900_000, entry="MAD", exit_city="MAD"), store, cfg)

    assert decision.send and decision.reason == "threshold"


def test_한_스윕의_알림은_상한을_넘지_않는다(cfg, store, monkeypatch):
    """파서를 고쳐 80개 노선 가격이 한꺼번에 내려간 날, 알림이 줄줄이 나갔다."""
    import src.sweep as sw
    from src.alert import AlertDecision
    from src.models import Candidate

    monkeypatch.setattr(cfg, "max_alerts_per_sweep", 2)
    deals = [make_deal(3_000_000 + i) for i in range(5)]
    for i, d in enumerate(deals):
        d.entry = d.exit = "C{}".format(i)          # 노선을 다르게

    it = iter(deals)
    monkeypatch.setattr(sw, "_confirm", lambda *a, **k: next(it, None))
    monkeypatch.setattr(sw, "evaluate", lambda d, s, c: AlertDecision(True, "threshold", None))
    sent = []
    monkeypatch.setattr(sw, "notify_deal", lambda c, s, d, dec: sent.append(d) or True)

    result = sw.SweepResult(mode="full")
    cands = [Candidate("C{}".format(i), "C{}".format(i),
                       date(2027, 1, 3), date(2027, 1, 17), 0) for i in range(5)]

    sw._process(cfg, store, cands, None, None, result, dry_run=False)

    assert len(result.confirmed) == 5      # 확인은 전부 한다
    assert result.alerted == 2             # 알림만 상한에서 멈춘다
    assert [d.price_per_person for d in sent] == [3_000_000, 3_000_001]  # 싼 것부터


def test_알림은_싼_것부터_판단한다(cfg, store, monkeypatch):
    """확인 순서대로 판단하면 비싼 것이 먼저 전체 최저를 갱신해 알림이 나가고,
    뒤이어 더 싼 것이 또 알림을 낸다."""
    import src.sweep as sw
    from src.models import Candidate

    monkeypatch.setattr(cfg, "max_alerts_per_sweep", 9)
    # 비싼 것 -> 싼 것 순으로 확인된다고 하자. 둘 다 임계값 위다.
    order = [make_deal(cfg.threshold_pp + 900_000, entry="AAA", exit_city="AAA"),
             make_deal(cfg.threshold_pp + 100_000, entry="BBB", exit_city="BBB")]
    it = iter(order)
    monkeypatch.setattr(sw, "_confirm", lambda *a, **k: next(it, None))
    sent = []
    monkeypatch.setattr(sw, "notify_deal", lambda c, s, d, dec: sent.append(d) or True)

    result = sw.SweepResult(mode="full")
    cands = [Candidate("AAA", "AAA", date(2027, 1, 3), date(2027, 1, 17), 0),
             Candidate("BBB", "BBB", date(2027, 1, 3), date(2027, 1, 17), 0)]

    sw._process(cfg, store, cands, None, None, result, dry_run=False)

    # 싼 쪽이 먼저 전체 최저가 되므로, 비싼 쪽은 최저 갱신이 아니다.
    assert result.alerted <= 1


def test_알림이_왕복_가격임을_분명히_한다(cfg, store):
    """'(편도 조회 기준)' 이라고만 적었더니 가격까지 편도로 뽑은 것으로 오해를 샀다.
    실제로는 fetcher.round_trip 결과다."""
    deal = make_deal(3_357_000, entry="BCN", exit_city="BCN", airlines=["카타르항공"])
    deal.outbound_depart = datetime(2026, 12, 31, 0, 20)
    deal.outbound_arrive = datetime(2026, 12, 31, 13, 25)
    deal.outbound_via = "DOH"
    deal.korea_arrival = datetime(2027, 1, 10, 12, 25)

    text = format_deal(deal, cfg, evaluate(deal, store, cfg))

    assert "왕복" in text                       # 한 단어로 충분하다
    assert "편도" not in text                   # 안 하는 일을 해명하지 않는다
    assert "BCN 출발" in text                    # 오는 편이 어디서 뜨는지


# ── 목표 달성 뒤의 반복 알림 ──────────────────────────────────

def test_같은_여정은_의미있게_싸질_때만_다시_알린다(cfg, store):
    """목표를 이미 달성한 뒤에는 매 스윕마다 같은 소식이 반복된다.
    실제로 하루 8건이 나갔고 절반이 '직전 최저 295만원 대비 -0%' 였다."""
    first = make_deal(2_950_000)
    assert evaluate(first, store, cfg).send
    store.mark_alerted(first)

    # 0.06% 하락 — 사실상 같은 가격
    assert not evaluate(make_deal(2_948_300), store, cfg).send
    # 1% 하락 — 아직 부족하다 (기준 3%)
    assert not evaluate(make_deal(2_920_500), store, cfg).send
    # 4% 하락 — 알릴 만하다
    assert evaluate(make_deal(2_832_000), store, cfg).send


def test_가격이_조금_움직여도_같은_여정으로_본다():
    """지문에 가격 버킷이 있어 2,948,300 -> 2,952,200 이 '처음 보는 조합' 이 됐고
    쿨다운이 무력화됐다."""
    a = make_deal(2_948_300)
    b = make_deal(2_952_200)
    assert a.fingerprint() == b.fingerprint()

    different_flight = make_deal(2_948_300, airlines=("QR",))
    assert a.fingerprint() != different_flight.fingerprint()


def test_쿨다운이_지나면_다시_알린다(cfg, store):
    deal = make_deal(2_950_000)
    evaluate(deal, store, cfg)
    store.mark_alerted(deal)
    assert not evaluate(make_deal(2_949_000), store, cfg).send

    store.state["alerts"][deal.fingerprint()]["at"] = (
        datetime.now() - timedelta(hours=cfg.cooldown_hours + 1)
    ).isoformat()
    assert evaluate(make_deal(2_949_000), store, cfg).send


def test_예전_알림_이력_형식도_읽는다(cfg, store):
    """state.json 은 코드 변경을 넘어 살아남는다. 예전에는 시각 문자열만 넣었다."""
    deal = make_deal(2_950_000)
    store.state["alerts"][deal.fingerprint()] = now_iso = datetime.now().isoformat()
    assert isinstance(store.state["alerts"][deal.fingerprint()], str)

    # 가격 기록이 없으면 쿨다운 안에서는 보내지 않는다
    assert not store.should_alert(deal, cfg.cooldown_hours, cfg.realert_min_drop_pct)


def test_하락폭이_0으로_반올림되면_적지_않는다(cfg, store):
    """'직전 최저 295만원 대비 -0%' 는 알려주는 게 없다."""
    from src.alert import AlertDecision

    text = format_deal(make_deal(2_948_300), cfg, AlertDecision(True, "threshold", 2_950_000))
    assert "-0%" not in text
    assert "직전 최저" not in text

    text2 = format_deal(make_deal(2_800_000), cfg, AlertDecision(True, "threshold", 2_950_000))
    assert "직전 최저" in text2


def test_관측할_때마다_현재가를_남긴다(cfg, store):
    """역대 최저와 지금 살 수 있는 값은 다르다. 266만원이 사라진 뒤에도
    요약이 '현재 최저가 266만원' 이라고 알렸다."""
    evaluate(make_deal(2_655_100), store, cfg)
    evaluate(make_deal(3_087_200), store, cfg)          # 특가가 사라지고 올랐다

    entry = store.state["best_by_route"][make_deal(1).route_key]
    assert entry["price"] == 2_655_100        # 역대 최저는 그대로
    assert entry["last_price"] == 3_087_200   # 현재가는 최신
