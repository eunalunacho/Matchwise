"""원티드(wanted.co.kr) 개발 직군 신입·1년차 공고 크롤러.

robots.txt(2026-12-16 확인)가 `/api/`를 막고 `/wdlist`·`/wd/{id}`는 허용한다. 그래서 목록 API를 직접
부르지 않는다.

  1) 목록  /wdlist/518/{직군ID}?...최신순·신입·1년   Playwright로 렌더링한 화면에서 `/wd/{id}` 링크를 모은다.
     목록 HTML에는 공고가 없고 화면이 JS로 그린다(2026-12-16 확인). 스크롤하면 더 불러온다.
  2) 상세  /wd/{id}                                  HTTP만 사용. `__NEXT_DATA__` → props.pageProps.initialData에
     직무명·회사·주요업무·자격요건·우대사항·게시일(confirm_time)·마감(due_time)·근무지가 구조화돼 있다.

하루 기준은 다른 사이트와 같다(base.default_lookback_days). 게시일 confirm_time("2026-12-16", 날짜만)이
조회 기간 안인 공고만 저장한다. 최신순은 공고 ID 순서가 아니라 게시일 순서이므로 ID로 신규를 판단하지 않는다.
게시일은 상세에만 있어서, 잡코리아처럼 상세를 열어 보고 오래된 공고가 직군별로 연속 N건이면 그 직군을 멈춘다.

목록 화면은 일반 크롬 User-Agent의 브라우저로 연다 — 헤드리스 기본 User-Agent("HeadlessChrome")는 CloudFront가
403으로 막는다(2026-12-17 확인). 사용자 결정(2026-12-17)으로 하루 1회·사람이 둘러보는 간격으로만 연다(crawler/browser.py).
상세 페이지는 이름을 밝힌 User-Agent로도 열려서 httpx로 받는다.

상세 요청 사이에는 랜덤 간격(기본 5~12초)을 둔다. 429·5xx·연결 오류는 지수 백오프(5→10→20초)로 다시 시도하고,
403이 오면 차단으로 보고 그 회차를 거기서 끝낸다(남은 공고는 저장되지 않았으므로 다음 실행에서 다시 본다).
"""
import json
import logging
import random
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import httpx

from crawler.base import BaseCrawler, RawJob, default_lookback_days, join_career_level
from crawler.browser import human_pause, new_browser_context

logger = logging.getLogger(__name__)

BASE_URL = "https://www.wanted.co.kr"
JOB_GROUP_DEV = 518
LIST_URL = f"{BASE_URL}/wdlist/{JOB_GROUP_DEV}/{{tag_id}}"
DETAIL_URL = f"{BASE_URL}/wd/{{wd_id}}"
# 최신순 · 국내 · 신입(0)·1년(1). 연차 필터는 years를 반복한다.
LIST_QUERY = "country=kr&job_sort=job.latest_order&years=0&years=1&locations=all"

KST = timezone(timedelta(hours=9))

# 개발(518) 하위 직군 중 수집 대상. 사용자 결정(2026-12-16): DevOps(674)·서버 개발자(872) 제외.
JOB_TAGS: dict[int, str] = {
    1634: "AI·머신러닝 엔지니어",
    10805: "AI 에이전트 엔지니어",
    10806: "FDE",
    10808: "AI 서비스 개발자",
    899: "파이썬 개발자",
    655: "데이터 엔지니어",
    10110: "소프트웨어 엔지니어",
    1024: "데이터 사이언티스트",
}

_HEADERS = {
    "User-Agent": "Matchwise/0.2 (personal job-search tool)",
    "Accept-Language": "ko-KR,ko;q=0.9",
}

DETAIL_DELAY_SEC = (5.0, 12.0)  # 상세 요청 사이 랜덤 대기 범위 (첫 요청 앞에는 쉬지 않음)
RETRY_WAITS_SEC = (5.0, 10.0, 20.0)  # 429·5xx·연결 오류 재시도 전 대기 (지수 백오프). 길이 = 재시도 횟수
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}

_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_WD_HREF_RE = re.compile(r"^/wd/(\d+)")

# jd_text에 넣을 상세 섹션 (initialData 키, 제목). 원티드 화면의 섹션 이름을 따른다.
_SECTIONS = (
    ("intro", "포지션 상세"),
    ("main_tasks", "주요업무"),
    ("requirements", "자격요건"),
    ("preferred_points", "우대사항"),
    ("benefits", "혜택 및 복지"),
    ("hire_rounds", "채용 전형"),
    ("employment_note", "기타"),
)
_REQUIRED_KEYS = ("position", "main_tasks", "requirements")


@dataclass(frozen=True)
class _Card:
    """목록 화면의 공고 카드 한 건."""

    wd_id: str
    tag_id: int
    text: str  # 카드 문구(직무명·회사·지역·연차) — 로그·payload용

    @property
    def url(self) -> str:
        return DETAIL_URL.format(wd_id=self.wd_id)


class _Blocked(Exception):
    """상세 요청이 403으로 막힘 — 이번 회차를 끝낸다."""


# 목록 수집기: (직군ID 목록, 이미 아는 URL) → 직군별 카드 목록(화면 순서). 테스트에서 가짜로 바꿔 끼운다.
ListFetcher = Callable[[Iterable[int], set[str]], dict[int, list[_Card]]]


def list_url(tag_id: int) -> str:
    return f"{LIST_URL.format(tag_id=tag_id)}?{LIST_QUERY}"


def collect_cards_with_playwright(
    tag_ids: Iterable[int],
    known_urls: set[str],
    max_scrolls: int = 3,
    scroll_wait_sec: tuple[float, float] = (3.0, 7.0),
    tag_wait_sec: tuple[float, float] = (8.0, 20.0),
    render_timeout_ms: int = 15000,
) -> dict[int, list[_Card]]:
    """직군별 목록 화면을 브라우저로 열어 카드(`/wd/{id}`)를 모은다.

    직군마다: 목록 열기 → 카드 링크가 나타날 때까지 대기 → 카드 읽기 → 스크롤·랜덤 대기 → 다시 읽기.
    스크롤 중단: ① 이번 스크롤에서 새로 나온 카드가 모두 이미 아는 URL ② 카드가 더 늘지 않음 ③ max_scrolls 도달.
    한 직군이 실패(렌더링 시간 초과 등)해도 다른 직군은 계속한다 — 실패한 직군은 빈 목록.
    """
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    result: dict[int, list[_Card]] = {}
    with sync_playwright() as p:
        browser, context = new_browser_context(p)
        try:
            page = context.new_page()
            for index, tag_id in enumerate(tag_ids):
                if index:
                    human_pause(tag_wait_sec)
                try:
                    result[tag_id] = _collect_one_tag(
                        page, tag_id, known_urls, max_scrolls, scroll_wait_sec, render_timeout_ms
                    )
                except PlaywrightError:
                    logger.warning("원티드 목록 렌더링 실패 tag=%s — 건너뜀", tag_id, exc_info=True)
                    result[tag_id] = []
        finally:
            browser.close()
    return result


def _collect_one_tag(page, tag_id, known_urls, max_scrolls, scroll_wait_sec, render_timeout_ms) -> list[_Card]:
    response = page.goto(list_url(tag_id), wait_until="domcontentloaded")
    if response is not None and response.status == 403:
        logger.warning("원티드 목록 403 tag=%s — 차단으로 보고 건너뜀", tag_id)
        return []
    page.wait_for_selector('a[href^="/wd/"]', timeout=render_timeout_ms)

    cards: dict[str, _Card] = {}

    def read_new() -> list[_Card]:
        found = page.eval_on_selector_all(
            'a[href^="/wd/"]', "els => els.map(e => [e.getAttribute('href'), e.innerText])"
        )
        new = []
        for href, text in found:
            match = _WD_HREF_RE.match(href or "")
            if match and match.group(1) not in cards:
                card = _Card(wd_id=match.group(1), tag_id=tag_id, text=" / ".join((text or "").split("\n")))
                cards[card.wd_id] = card
                new.append(card)
        return new

    read_new()
    for _ in range(max_scrolls):
        page.mouse.wheel(0, 20000)
        human_pause(scroll_wait_sec)
        new = read_new()
        if not new or all(card.url in known_urls for card in new):
            break
    return list(cards.values())


def _parse_initial_data(html: str) -> dict | None:
    match = _NEXT_DATA_RE.search(html)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except ValueError:
        return None
    initial = data.get("props", {}).get("pageProps", {}).get("initialData")
    return initial if isinstance(initial, dict) else None


def _parse_date(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _parse_deadline(value) -> datetime | None:
    """due_time("2026-12-31T00:00:00", 시간대 없음)을 KST 시각으로. 상시(null)·형식 오류면 None."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=KST)


def _career_level(initial: dict) -> str:
    """연차 시작(annual_from)이 0·없음이면 신입, 연차 범위가 1년 이상을 포함하면 경력."""
    career = initial.get("career") or {}
    annual_from = career.get("annual_from") or 0
    annual_to = career.get("annual_to") or 0
    levels = set()
    if annual_from == 0:
        levels.add("신입")
    if annual_from > 0 or annual_to > 0:
        levels.add("경력")
    return join_career_level(levels)


def _jd_text(initial: dict) -> str:
    """근무지·마감 머리말 + 상세 섹션을 이어 붙인다. 근무지는 2차 저장(요약)이 work_locations로 뽑는다."""
    address = initial.get("address") or {}
    location = address.get("full_location") or " ".join(
        part for part in (address.get("location"), address.get("district")) if part
    )
    lines = []
    if location:
        lines.append(f"근무지: {location}")
    lines.append(f"마감일: {initial.get('due_time') or '상시'}")
    if initial.get("employment_type"):
        lines.append(f"고용형태: {initial['employment_type']}")
    parts = ["\n".join(lines)]
    for key, heading in _SECTIONS:
        value = initial.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(f"[{heading}]\n{value.strip()}")
    return "\n\n".join(parts)


class WantedCrawler(BaseCrawler):
    source = "wanted"

    def __init__(
        self,
        lookback_days: int | None = None,
        client: httpx.Client | None = None,
        list_fetcher: ListFetcher | None = None,
        today: date | None = None,
        tag_ids: Iterable[int] | None = None,
        detail_delay_sec: tuple[float, float] = DETAIL_DELAY_SEC,
        retry_waits_sec: tuple[float, ...] = RETRY_WAITS_SEC,
        timeout_sec: float = 30.0,
        max_consecutive_old: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ):
        """
        Args:
            lookback_days: 오늘(KST)을 포함해 며칠 전까지 게시된 공고를 볼지. 없으면 요일로(base.default_lookback_days).
            client: 테스트용 주입(상세 요청). 없으면 자체 생성하고 종료 시 닫는다.
            list_fetcher: 테스트용 주입(목록). 없으면 Playwright 수집기.
            today: 테스트용 기준일(KST).
            tag_ids: 수집할 개발 하위 직군. 없으면 JOB_TAGS 전체.
            detail_delay_sec: 상세 요청 사이 랜덤 대기 범위(초).
            retry_waits_sec: 429·5xx·연결 오류 재시도 전 대기(초).
            max_consecutive_old: 직군 안에서 조회 기간보다 오래된 공고가 이만큼 연속이면 그 직군을 멈춘다.
                오래된 공고는 저장하지 않아 매일 다시 보이므로, 작게 둬서 매일 반복되는 상세 요청을 줄인다.
            sleep: 테스트용 주입.
        """
        self._lookback_days = lookback_days
        self._client = client
        self._list_fetcher = list_fetcher or collect_cards_with_playwright
        self._today = today
        self._tag_ids = tuple(tag_ids) if tag_ids is not None else tuple(JOB_TAGS)
        self._delay = detail_delay_sec
        self._retry_waits = retry_waits_sec
        self._timeout = timeout_sec
        self._max_consecutive_old = max_consecutive_old
        self._sleep = sleep
        self._requested = False

    def fetch_jobs(
        self, limit: int | None = None, known_urls: set[str] | None = None
    ) -> list[RawJob]:
        self.seen_count = 0
        self.detail_failed_count = 0
        self._requested = False
        own_client = self._client is None
        client = self._client or httpx.Client(timeout=self._timeout, headers=_HEADERS, follow_redirects=True)
        try:
            return self._crawl(client, limit, known_urls or set())
        finally:
            if own_client:
                client.close()

    def _crawl(self, client: httpx.Client, limit: int | None, known_urls: set[str]) -> list[RawJob]:
        today = self._today or datetime.now(KST).date()
        lookback = self._lookback_days if self._lookback_days is not None else default_lookback_days(today)
        first_day = today - timedelta(days=lookback)

        cards_by_tag = self._list_fetcher(self._tag_ids, known_urls)
        jobs: list[RawJob] = []
        visited: set[str] = set()  # 여러 직군에 같은 공고가 뜨면 한 번만 연다
        for tag_id in self._tag_ids:
            cards = cards_by_tag.get(tag_id, [])
            self.seen_count += len(cards)
            old_streak = 0
            for card in cards:
                if card.url in known_urls or card.wd_id in visited:
                    continue
                visited.add(card.wd_id)
                try:
                    initial = self._fetch_detail(client, card)
                except _Blocked:
                    logger.warning("원티드 상세 403 — 차단으로 보고 이번 회차를 끝냄 (wd=%s)", card.wd_id)
                    return jobs
                if initial is None:
                    self.detail_failed_count += 1
                    continue

                posted = _parse_date(initial.get("confirm_time"))
                if posted is not None and posted < first_day:
                    old_streak += 1
                    if old_streak >= self._max_consecutive_old:
                        break  # 이 직군은 여기까지 — 다음 직군으로
                    continue
                old_streak = 0

                if initial.get("status") not in (None, "active"):
                    continue  # 마감·비공개
                deadline = _parse_deadline(initial.get("due_time"))
                if deadline is not None and deadline.date() < today:
                    continue

                job = self._build_job(card, initial, deadline)
                jobs.append(job)
                logger.info("crawled %s | %s", job.company, job.title)
                if limit and len(jobs) >= limit:
                    return jobs
        return jobs

    def _fetch_detail(self, client: httpx.Client, card: _Card) -> dict | None:
        """상세 페이지의 initialData. 실패하거나 필수 키가 없으면 None(구조 변경 의심 — 경고 로그)."""
        try:
            html = self._get(client, card.url).text
        except _Blocked:
            raise
        except (httpx.HTTPError, ValueError):
            logger.warning("원티드 상세 조회 실패 wd=%s", card.wd_id, exc_info=True)
            return None
        initial = _parse_initial_data(html)
        if initial is None:
            logger.warning("원티드 상세에 __NEXT_DATA__ initialData가 없음 wd=%s — 페이지 구조가 바뀌었을 수 있다", card.wd_id)
            return None
        company = (initial.get("company") or {}).get("company_name")
        missing = [key for key in _REQUIRED_KEYS if not initial.get(key)]
        if not company or missing:
            logger.warning("원티드 상세 필수 값 없음 wd=%s (회사=%r, 없는 키=%s)", card.wd_id, company, missing)
            return None
        return initial

    def _build_job(self, card: _Card, initial: dict, deadline: datetime | None) -> RawJob:
        position = initial["position"]
        return RawJob(
            source=self.source,
            url=card.url,
            title=position,
            company=initial["company"]["company_name"],
            jd_text=_jd_text(initial),
            deadline=deadline,
            apply_url=None,
            payload={
                "card": {"wd_id": card.wd_id, "tag_id": card.tag_id, "tag": JOB_TAGS.get(card.tag_id), "text": card.text},
                "initial_data": initial,
            },
            hints={"positions": [{"name": position, "career_level": _career_level(initial)}]},
            image_urls=[],
        )

    def _get(self, client: httpx.Client, url: str) -> httpx.Response:
        """GET 1건. 앞 요청과 랜덤 간격을 두고, 429·5xx·연결 오류는 지수 백오프로 다시 시도한다. 403은 _Blocked."""
        if self._requested:
            self._sleep(random.uniform(*self._delay))
        self._requested = True

        for attempt in range(len(self._retry_waits) + 1):
            last_try = attempt == len(self._retry_waits)
            try:
                response = client.get(url)
            except httpx.TransportError as exc:
                if last_try:
                    raise
                logger.warning("원티드 연결 오류 %s — %.0f초 뒤 재시도 (%s)", url, self._retry_waits[attempt], exc)
                self._sleep(self._retry_waits[attempt])
                continue
            if response.status_code == 403:
                raise _Blocked(url)
            if response.status_code not in _RETRYABLE_STATUS or last_try:
                response.raise_for_status()
                return response
            logger.warning("원티드 %s %s — %.0f초 뒤 재시도", response.status_code, url, self._retry_waits[attempt])
            self._sleep(self._retry_waits[attempt])
        raise AssertionError("unreachable")
