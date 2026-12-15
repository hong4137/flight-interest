"""알림 규칙과 텔레그램 발송.

알림은 두 경우에만 나간다.
  1. 1인당 가격이 목표 임계값 이하  → 즉시 (쿨다운을 무시하되, 더 싸졌을 때만 재발송)
  2. 해당 노선 역대 최저가를 일정 % 이상 갱신 → 참고용

그 외에는 조용히 이력만 쌓는다. 알림이 흔해지면 아무도 안 보게 된다.
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

import requests

from .clock import now
from .config import Config
from .gflights import deep_link_for
from .models import Deal
from .store import Store, read_history

log = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"

AlertReason = Literal["threshold", "new_low"]


@dataclass
class AlertDecision:
    send: bool
    reason: AlertReason | None = None
    previous_best: int | None = None


def split_route_key(route_key: str) -> tuple[str, str, str, str] | None:
    """'FCO|BCN|2027-01-03|2027-01-17' 을 되쪼갠다.

    state.json 은 코드 변경을 넘어 살아남으므로, 옛 형식이나 손상된 키를 만나도
    다이제스트 전체가 죽지 않도록 None 을 돌려준다.
    """
    parts = route_key.split("|")
    if len(parts) != 4:
        return None
    return (parts[0], parts[1], parts[2], parts[3])


def route_label(origin: str, entry: str, exit_city: str) -> str:
    """FCO→FCO 는 읽기 나쁘다. 왕복이면 ICN↔FCO, 오픈조면 양쪽을 다 보여준다."""
    if entry == exit_city:
        return "{}↔{}".format(origin, entry)
    return "{o}→{e} / {x}→{o}".format(o=origin, e=entry, x=exit_city)


def booking_link(cfg: Config, entry: str, exit_city: str, out_d: date, in_d: date) -> str:
    """예약 화면 링크를 그때그때 만든다. 상태에 저장하지 않으므로 옛 기록에도 붙는다."""
    legs = [
        (cfg.origin, entry, out_d),
        (exit_city, cfg.origin, in_d),
    ]
    trip = "round-trip" if entry == exit_city else "multi-city"
    return deep_link_for(cfg, legs, trip)


def md(value) -> str:
    """1/3 형태의 짧은 날짜. strftime("%-m/%-d") 는 Windows 에서 동작하지 않는다."""
    return "{}/{}".format(value.month, value.day)


def mdhm(value) -> str:
    return "{}/{} {:02d}:{:02d}".format(value.month, value.day, value.hour, value.minute)


def won(value: int) -> str:
    """2875000 -> '287.5만원'"""
    man = value / 10_000
    if man >= 100:
        return "{:,.0f}만원".format(man)
    return "{:,.1f}만원".format(man)


def evaluate(deal: Deal, store: Store, cfg: Config) -> AlertDecision:
    """이 딜을 알릴지 판단한다. 상태를 갱신하는 부수효과가 있다."""
    # 기록하기 전의 전체 최저를 잡아둔다.
    previous_global = store.global_best()
    _improved, previous_route = store.record_price(deal)

    if deal.price_per_person <= cfg.threshold_pp:
        # 목표 달성은 알릴 가치가 있다. 다만 이미 달성한 뒤에는 매 스윕마다
        # 같은 소식이 반복된다 — 하루 8건이 나갔고 절반이 "-0%" 였다.
        # 같은 여정을 다시 알리려면 의미 있게 싸져야 한다.
        if store.should_alert(deal, cfg.cooldown_hours, cfg.realert_min_drop_pct):
            return AlertDecision(True, "threshold", previous_global)
        return AlertDecision(False, None, previous_global)

    # "역대 최저 갱신" 은 **전체 최저**를 깼을 때만 알린다.
    #
    # 노선별로 판단하면, 이미 아는 것보다 비싼 가격에 "최저 갱신" 이 뜬다.
    # 실제로 전체 최저가 299만원인 상태에서 336만원 알림이 나갔다 — 그 노선의
    # 옛 기록(440만원)보다는 쌌기 때문이다. 파서를 고쳐 80개 노선 가격이
    # 한꺼번에 내려간 날, 이런 알림이 줄줄이 나갔다.
    if previous_global is not None and deal.price_per_person < previous_global:
        drop_pct = (previous_global - deal.price_per_person) / previous_global * 100
        if drop_pct >= cfg.new_low_drop_pct and store.should_alert(
            deal, cfg.cooldown_hours, cfg.realert_min_drop_pct
        ):
            return AlertDecision(True, "new_low", previous_global)

    return AlertDecision(False, None, previous_route)


# ── 메시지 조립 ──────────────────────────────────────────────

def _esc(text: str) -> str:
    return html.escape(str(text), quote=False)


# alert-test 가 쓰는 값. 진짜 딜과 헷갈리면 나중에 실제 특가를 무시하게 된다.
TEST_SOURCE = "테스트"


def format_deal(deal: Deal, cfg: Config, decision: AlertDecision) -> str:
    is_test = deal.source == TEST_SOURCE
    if is_test:
        head = "🧪 <b>[테스트] 실제 특가가 아닙니다</b>"
    elif decision.reason == "threshold":
        head = "🔥 <b>목표가 달성</b>"
    else:
        head = "📉 <b>역대 최저 갱신</b>"
    total = deal.price_per_person * cfg.passengers

    route = (
        "{o}→{e} · {x}→{o}".format(o=cfg.origin, e=deal.entry, x=deal.exit)
        if deal.kind == "open-jaw"
        else "{o}↔{e}".format(o=cfg.origin, e=deal.entry)
    )

    lines = [
        head,
        "",
        "<b>{pp}</b> / 1인 <b>왕복</b>  (총 {tot}, {n}명)".format(
            pp=won(deal.price_per_person), tot=won(total), n=cfg.passengers
        ),
        "<code>{:,}원</code> / 1인".format(deal.price_per_person),
        "",
        "{} {}".format(_esc(route), "(오픈조)" if deal.kind == "open-jaw" else ""),
        "{} 출발 · {} 귀국편".format(md(deal.outbound_date), md(deal.inbound_date)),
    ]
    # 왕복 조회 결과에는 "가는 편" 구간만 담긴다 (가격은 왕복 총액). 여정 전체인
    # 것처럼 쓰면 링크를 눌렀을 때 "전혀 다른 항공편" 으로 보인다.
    lines.append("")
    lines.append(
        "<b>가는 편</b>  {} · 경유 {}회{}".format(
            _esc(", ".join(deal.airlines) or "?"),
            deal.stops,
            " · " + _esc(deal.outbound_via) if deal.outbound_via else "",
        )
    )
    if deal.outbound_depart and deal.outbound_arrive:
        lines.append(
            "     {} → {}".format(mdhm(deal.outbound_depart), mdhm(deal.outbound_arrive))
        )
    if deal.korea_arrival:
        # 왕복 응답에는 오는 편 정보가 없어, 이 도착 시각만 같은 날짜 편도
        # 조회에서 가져온다. "예상" 한 단어로 성격을 밝히고 끝낸다 — 안 하는 일을
        # 문단으로 해명하면 정작 읽어야 할 내용이 묻힌다.
        lines.append(
            "<b>오는 편</b>  {} {} 출발 · 인천 {} 도착 예상".format(
                md(deal.inbound_date), _esc(deal.exit), mdhm(deal.korea_arrival)
            )
        )

    if decision.previous_best:
        diff = decision.previous_best - deal.price_per_person
        pct = diff / decision.previous_best * 100 if diff > 0 else 0
        # 반올림해서 0% 면 적지 않는다. "-0%" 는 알려주는 게 없다.
        if round(pct) >= 1:
            lines.append(
                "직전 최저 {} 대비 <b>-{:.0f}%</b>".format(won(decision.previous_best), pct)
            )

    if deal.price_per_person > cfg.threshold_pp:
        gap = deal.price_per_person - cfg.threshold_pp
        lines.append("목표({})까지 {} 남음".format(won(cfg.threshold_pp), won(gap)))

    if deal.deep_link:
        lines += [
            "",
            "<i>링크에서 위 <b>가는 편</b>을 고른 뒤 가장 싼 오는 편을 선택하세요.</i>",
            "",
            '<a href="{}">▶ Google Flights 에서 열기</a>'.format(_esc(deal.deep_link)),
        ]
    if cfg.dashboard_url:
        lines.append('<a href="{}">📊 다른 조합 보기</a>'.format(_esc(cfg.dashboard_url)))

    if is_test:
        lines += [
            "",
            "<i>알림 서식과 발송 경로를 점검하는 가짜 데이터입니다. "
            "위 가격·항공사·날짜는 실제 조회 결과가 아닙니다.</i>",
        ]
    else:
        lines.append("<i>출처: {}</i>".format(deal.source))
    return "\n".join(lines)


# 이보다 오래 못 본 관측은 "최근 조회" 가 아니다. 2026-12-16 에 이 눈금이 없어서
# 9월 26일에 딱 한 번 본 270만원이 석 달 내내 요약 1위에 링크까지 달려 올라갔고,
# 덕분에 "목표 290만원 달성 상태" 가 함께 찍혔다. 실제로 살 수 있는 값은 그때
# 344만원이었다. 7일은 full 스윕이 모든 조합을 한 바퀴 도는 데 걸리는 시간이다.
DIGEST_FRESH_DAYS = 7


def format_digest(cfg: Config, store: Store) -> str:
    rows = read_history(days=7)
    best_map = store.state.get("best_by_route", {})

    # 역대 최저가 아니라 **가장 최근에 관측한 값**으로 줄 세운다. 266만원짜리가
    # 사라진 뒤에도 "현재 최저가 266만원" 이라고 알렸다.
    def current(info: dict) -> int:
        return int(info.get("last_price") or info["price"])

    def fresh(info: dict) -> bool:
        """최근에 실제로 본 값인가. 못 본 지 오래면 살 수 있다고 말하지 않는다."""
        seen = info.get("last_seen") or info.get("at")
        if not seen:
            return False
        try:
            when = datetime.fromisoformat(seen)
        except ValueError:
            return False
        return (now() - when).days < DIGEST_FRESH_DAYS

    live = {k: v for k, v in best_map.items() if fresh(v)}
    stale_count = len(best_map) - len(live)
    if not live and best_map:
        # 스윕이 오래 멈춘 경우. 비워 두는 것보다 낡았다고 밝히고 보여 주는 편이 낫다.
        live = best_map

    ranked = sorted(live.items(), key=lambda kv: current(kv[1]))[: cfg.digest_top_n]

    lines = ["📊 <b>일일 요약</b> · {}".format(md(now())), ""]

    if not ranked:
        lines.append("아직 확인된 왕복/오픈조 가격이 없습니다.")
    else:
        lines.append("<b>최근 조회 최저가 TOP {}</b> (1인)".format(len(ranked)))
        shown = 0
        for route_key, info in ranked:
            parsed = split_route_key(route_key)
            if parsed is None:
                continue  # 옛 형식/손상된 키는 조용히 건너뛴다
            entry, exit_city, out_d, in_d = parsed
            shown += 1

            try:
                link = booking_link(
                    cfg, entry, exit_city, date.fromisoformat(out_d), date.fromisoformat(in_d)
                )
            except ValueError:
                link = ""

            tag = " · 오픈조" if entry != exit_city else ""
            price_now = current(info)
            lines.append(
                "{}. <b>{}</b> · {} · {} → {}{}".format(
                    shown,
                    won(price_now),
                    _esc(route_label(cfg.origin, entry, exit_city)),
                    out_d[5:], in_d[5:], tag,
                )
            )
            if info.get("price") and info["price"] < price_now:
                lines.append("    <i>역대 최저 {} (지금은 아님)</i>".format(won(info["price"])))

            detail = _esc(info.get("last_airlines") or info.get("airlines") or "?")
            stops = info.get("last_stops", info.get("stops"))
            if stops is not None:
                detail += " · 경유 {}회".format(stops)
            if link:
                detail += ' · <a href="{}">열기</a>'.format(_esc(link))
            lines.append("    {}".format(detail))

    current_best = min((current(v) for v in live.values()), default=None)
    gb = {"price": current_best} if current_best is not None else None
    if gb:
        gap = gb["price"] - cfg.threshold_pp
        if gap <= 0:
            lines += ["", "🎯 목표 {} 달성 상태".format(won(cfg.threshold_pp))]
        else:
            pct = gap / cfg.threshold_pp * 100
            lines += [
                "",
                "목표 {} 까지 <b>{}</b> ({:.0f}%) 남음".format(
                    won(cfg.threshold_pp), won(gap), pct
                ),
            ]

    if stale_count:
        lines.append(
            "<i>{}일 넘게 못 본 조합 {}개는 뺐습니다</i>".format(
                DIGEST_FRESH_DAYS, stale_count
            )
        )

    if rows:
        prices = [r["price_per_person"] for r in rows]
        lines += [
            "",
            "<b>최근 7일</b> · 관측 {}건 · 최저 {} · 중앙값 {}".format(
                len(prices), won(min(prices)), won(sorted(prices)[len(prices) // 2])
            ),
        ]

    labels = {"round-trip": "왕복", "open-jaw": "오픈조"}
    parts = []
    for kind, ratio, n in store.calibration_summary():
        shown = ratio if ratio else cfg.ratio_for(kind == "open-jaw")
        parts.append("{} {:.2f}(표본 {})".format(labels[kind], shown, n))
    lines.append("편도합산 환산비 — " + " · ".join(parts))

    month_left, day_left = store.serp_budget(cfg.serpapi_monthly_cap, cfg.serpapi_daily_cap)
    if cfg.serpapi_enabled:
        lines.append("SerpApi 잔여 {}콜/월".format(max(month_left, 0)))
        if month_left <= cfg.serpapi_monthly_cap * cfg.serpapi_warn_pct / 100:
            lines.append("⚠️ SerpApi 크레딧이 얼마 남지 않았습니다 (오픈조 확인 제한)")
    else:
        lines.append("<i>SerpApi 미설정 — 오픈조 실가 확인은 건너뜁니다</i>")

    last = store.state.get("last_sweep")
    if last:
        lines.append(
            "<i>마지막 스윕 {} · {} · 조회 {}건 · 실패율 {:.0%}</i>".format(
                last.get("at", "?")[5:16], last.get("mode", "?"),
                last.get("queries", 0), last.get("fail_rate", 0.0),
            )
        )
    if cfg.dashboard_url:
        lines += ["", '<a href="{}">📊 대시보드에서 자세히 보기</a>'.format(
            _esc(cfg.dashboard_url))]

    return "\n".join(lines)


# ── 발송 ─────────────────────────────────────────────────────

def send(
    cfg: Config, text: str, *, silent: bool = False, chat_id: str | None = None
) -> bool:
    """chat_id 를 주면 그 대화에만, 없으면 등록된 모든 대화에 보낸다.

    명령 답장은 명령이 온 대화로 가야 하므로 chat_id 를 지정한다. 알림과 요약은
    등록된 모두가 봐야 하므로 지정하지 않는다.
    """
    if not cfg.telegram_enabled:
        log.warning("텔레그램 미설정 - 아래 메시지를 보내지 못했습니다:%s%s", chr(10), text)
        return False

    targets = [chat_id] if chat_id else cfg.telegram_chat_ids
    sent_any = False
    for target in targets:
        try:
            resp = requests.post(
                TELEGRAM_API.format(token=cfg.telegram_token),
                json={
                    "chat_id": target,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                    "disable_notification": silent,
                },
                timeout=cfg.timeout,
            )
            if resp.status_code == 200:
                sent_any = True
            else:
                # 한 대화가 막혀도(봇 차단, 그룹 탈퇴 등) 나머지에는 보내야 한다.
                log.error("텔레그램 발송 실패 chat=%s %s: %s",
                          target, resp.status_code, resp.text[:200])
        except requests.RequestException as exc:
            log.error("텔레그램 발송 중 네트워크 오류 chat=%s: %s", target, exc)
    return sent_any


def notify_deal(cfg: Config, store: Store, deal: Deal, decision: AlertDecision) -> bool:
    ok = send(cfg, format_deal(deal, cfg, decision))
    if ok:
        store.mark_alerted(deal)
    return ok


def notify_health(cfg: Config, message: str) -> bool:
    return send(cfg, "⚠️ <b>감시 시스템 경고</b>\n\n{}".format(_esc(message)), silent=True)
