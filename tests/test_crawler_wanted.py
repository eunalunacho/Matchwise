"""WantedCrawler 테스트 — 목록(Playwright)은 가짜 list_fetcher로, 상세는 httpx.MockTransport로 대신한다.

상세 페이지 구조는 2026-12-16 원티드 /wd/{id}에서 직접 받은 형태를 줄여서 따른다:
  <script id="__NEXT_DATA__">{"props": {"pageProps": {"initialData": {...}}}}</script>
"""
import json
from datetime import date, datetime, timedelta, timezone

import httpx

from crawler.wanted import JOB_TAGS, WantedCrawler, _Card, list_url

KST = timezone(timedelta(hours=9))
TODAY = date(2026, 12, 16)  # 수요일 — 기본 조회 기간은 어제·오늘 12/15~12/16


def _initial(wd_id, *, posted="2026-12-16", due="2026-12-31T00:00:00", status="active",
             annual_from=0, annual_to=1, drop=()):
    data = {
        "id": wd_id,
        "position": f"AI 엔지니어 {wd_id}",
        "company": {"company_id": 1, "company_name": f"회사{wd_id}"},
        "intro": "에이전트를 만듭니다.",
        "main_tasks": "• LLM 에이전트 개발",
        "requirements": "• Python 개발 경험",
        "preferred_points": "• MCP 경험",
        "benefits": "• 점심 제공",
        "hire_rounds": "서류 - 면접",
        "confirm_time": posted,
        "due_time": due,
        "status": status,
        "address": {"location": "서울", "district": "강남구", "full_location": "서울 강남구 테헤란로 1"},
        "career": {"annual_from": annual_from, "annual_to": annual_to},
        "employment_type": "regular",
    }
    for key in drop:
        data.pop(key)
    return data


def _page(initial):
    next_data = {"props": {"pageProps": {"initialData": initial}}}
    return f'<html><head></head><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data, ensure_ascii=False)}</script></body></html>'


class FakeDetails:
    """MockTransport 핸들러. details는 wd_id → initialData(dict) | 상태코드(int) | 원시 HTML(str)."""

    def __init__(self, details):
        self.details = details
        self.requested: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        wd_id = request.url.path.rsplit("/", 1)[1]
        self.requested.append(wd_id)
        value = self.details.get(wd_id)
        if isinstance(value, int):
            return httpx.Response(value, text="blocked")
        if isinstance(value, list):  # 응답 순서 (재시도 테스트)
            item = value.pop(0)
            return httpx.Response(item, text="x") if isinstance(item, int) else httpx.Response(200, text=_page(item))
        if isinstance(value, str):
            return httpx.Response(200, text=value)
        return httpx.Response(200, text=_page(value or _initial(wd_id)))


def _fetcher(cards_by_tag):
    calls = []

    def fetch(tag_ids, known_urls):
        calls.append((tuple(tag_ids), set(known_urls)))
        return {tag: [_Card(wd_id=str(w), tag_id=tag, text="") for w in ids] for tag, ids in cards_by_tag.items()}

    fetch.calls = calls
    return fetch


def _crawl(cards_by_tag, details=None, *, known_urls=None, limit=None, tag_ids=None, sleeps=None, **options):
    fake = FakeDetails(details or {})
    client = httpx.Client(transport=httpx.MockTransport(fake))
    fetcher = _fetcher(cards_by_tag)
    crawler = WantedCrawler(
        client=client, list_fetcher=fetcher, today=TODAY,
        tag_ids=tag_ids if tag_ids is not None else tuple(cards_by_tag),
        sleep=(sleeps.append if sleeps is not None else (lambda _: None)), **options,
    )
    jobs = crawler.fetch_jobs(limit=limit, known_urls=known_urls)
    return jobs, fake, crawler


def _url(wd_id):
    return f"https://www.wanted.co.kr/wd/{wd_id}"


def test_default_tags_exclude_devops_and_server():
    """사용자 결정(2026-12-16): DevOps(674)·서버 개발자(872)는 수집하지 않는다."""
    assert 674 not in JOB_TAGS and 872 not in JOB_TAGS
    assert {1634, 10805, 10806, 10808, 899, 655, 10110, 1024} == set(JOB_TAGS)


def test_list_url_uses_latest_order_newbie_and_one_year():
    url = list_url(1634)
    assert url.startswith("https://www.wanted.co.kr/wdlist/518/1634?")
    assert "job_sort=job.latest_order" in url and "years=0&years=1" in url


def test_builds_raw_job_from_initial_data():
    jobs, _, crawler = _crawl({1634: [401]})

    assert len(jobs) == 1
    job = jobs[0]
    assert job.source == "wanted"
    assert job.url == _url(401)
    assert job.title == "AI 엔지니어 401"
    assert job.company == "회사401"
    assert job.deadline == datetime(2026, 12, 31, tzinfo=KST)
    assert job.jd_text.startswith("근무지: 서울 강남구 테헤란로 1\n마감일: 2026-12-31T00:00:00")
    for heading in ("[포지션 상세]", "[주요업무]", "[자격요건]", "[우대사항]", "[채용 전형]"):
        assert heading in job.jd_text
    assert job.hints == {"positions": [{"name": "AI 엔지니어 401", "career_level": "신입/경력"}]}
    assert job.payload["card"]["tag"] == "AI·머신러닝 엔지니어"
    assert job.payload["initial_data"]["confirm_time"] == "2026-12-16"
    assert crawler.seen_count == 1 and crawler.detail_failed_count == 0


def test_newbie_only_career_level_and_open_ended_deadline():
    jobs, _, _ = _crawl({1634: [401]}, {"401": _initial("401", due=None, annual_from=0, annual_to=0)})
    assert jobs[0].hints["positions"][0]["career_level"] == "신입"
    assert jobs[0].deadline is None
    assert "마감일: 상시" in jobs[0].jd_text


def test_known_urls_skip_detail_request():
    jobs, fake, _ = _crawl({1634: [401, 402]}, known_urls={_url(401)})
    assert fake.requested == ["402"]
    assert [j.url for j in jobs] == [_url(402)]


def test_same_posting_in_two_tags_is_fetched_once():
    jobs, fake, crawler = _crawl({1634: [401, 402], 10805: [402, 403]})
    assert fake.requested == ["401", "402", "403"]
    assert len(jobs) == 3
    assert crawler.seen_count == 4  # 목록에서 본 카드 수(중복 포함)


def test_posting_older_than_window_is_skipped():
    """화~토는 어제·오늘. 12/14 게시는 조회 기간 밖."""
    details = {"402": _initial("402", posted="2026-12-14")}
    jobs, _, _ = _crawl({1634: [401, 402, 403]}, details)
    assert [j.url for j in jobs] == [_url(401), _url(403)]


def test_monday_window_includes_weekend():
    details = {"401": _initial("401", posted="2026-12-12")}  # 토요일
    fake = FakeDetails(details)
    crawler = WantedCrawler(
        client=httpx.Client(transport=httpx.MockTransport(fake)), list_fetcher=_fetcher({1634: [401]}),
        today=date(2026, 12, 14), tag_ids=(1634,), sleep=lambda _: None,
    )
    assert len(crawler.fetch_jobs()) == 1


def test_consecutive_old_postings_stop_only_that_tag():
    old = {str(w): _initial(str(w), posted="2026-12-01") for w in (401, 402, 403, 404)}
    jobs, fake, _ = _crawl({1634: [401, 402, 403, 404], 10805: [501]}, old, max_consecutive_old=3)
    assert fake.requested == ["401", "402", "403", "501"]  # 404는 열지 않고 다음 직군으로
    assert [j.url for j in jobs] == [_url(501)]


def test_recent_posting_resets_old_streak():
    details = {"401": _initial("401", posted="2026-12-01"), "402": _initial("402", posted="2026-12-01"),
               "404": _initial("404", posted="2026-12-01"), "405": _initial("405", posted="2026-12-01")}
    jobs, fake, _ = _crawl({1634: [401, 402, 403, 404, 405, 406]}, details, max_consecutive_old=3)
    assert fake.requested == ["401", "402", "403", "404", "405", "406"]
    assert [j.url for j in jobs] == [_url(403), _url(406)]


def test_closed_or_expired_postings_are_skipped():
    details = {"401": _initial("401", status="close"), "402": _initial("402", due="2026-12-10T00:00:00")}
    jobs, _, _ = _crawl({1634: [401, 402, 403]}, details)
    assert [j.url for j in jobs] == [_url(403)]


def test_missing_required_fields_count_as_detail_failure():
    details = {"401": _initial("401", drop=("requirements",)), "402": "<html>no next data</html>"}
    jobs, _, crawler = _crawl({1634: [401, 402, 403]}, details)
    assert [j.url for j in jobs] == [_url(403)]
    assert crawler.detail_failed_count == 2


def test_403_stops_the_run_and_keeps_earlier_jobs():
    jobs, fake, _ = _crawl({1634: [401, 402, 403]}, {"402": 403})
    assert fake.requested == ["401", "402"]
    assert [j.url for j in jobs] == [_url(401)]


def test_retry_with_exponential_backoff_on_429():
    sleeps = []
    details = {"401": [429, 503, _initial("401")]}
    jobs, fake, _ = _crawl({1634: [401]}, details, sleeps=sleeps)
    assert fake.requested == ["401", "401", "401"]
    assert sleeps == [5.0, 10.0]
    assert len(jobs) == 1


def test_gives_up_after_retries_and_counts_failure():
    sleeps = []
    jobs, _, crawler = _crawl({1634: [401, 402]}, {"401": 500}, sleeps=sleeps, retry_waits_sec=(1.0, 2.0))
    assert [j.url for j in jobs] == [_url(402)]
    assert crawler.detail_failed_count == 1
    assert sleeps[:2] == [1.0, 2.0]


def test_random_delay_between_detail_requests():
    sleeps = []
    _crawl({1634: [401, 402, 403]}, sleeps=sleeps, detail_delay_sec=(3.0, 8.0))
    assert len(sleeps) == 2  # 첫 요청 앞에는 쉬지 않는다
    assert all(3.0 <= s <= 8.0 for s in sleeps)


def test_limit_stops_early():
    jobs, fake, _ = _crawl({1634: [401, 402, 403]}, limit=2)
    assert len(jobs) == 2 and fake.requested == ["401", "402"]


def test_list_fetcher_receives_tags_and_known_urls():
    fetcher = _fetcher({1634: []})
    crawler = WantedCrawler(client=httpx.Client(transport=httpx.MockTransport(FakeDetails({}))),
                            list_fetcher=fetcher, today=TODAY, tag_ids=(1634, 899), sleep=lambda _: None)
    crawler.fetch_jobs(known_urls={_url(1)})
    assert fetcher.calls == [((1634, 899), {_url(1)})]
