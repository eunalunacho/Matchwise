"""사이트가 자동 클라이언트를 막을 때 쓰는 브라우저 세션 (Playwright Chromium).

원티드(CloudFront)는 헤드리스 브라우저(User-Agent의 "HeadlessChrome")를, 자소설닷컴(Cloudflare)은 httpx 요청을
403으로 막는다(2026-12-17 확인). 사용자 결정(2026-12-17): 하루 1회, 사람이 둘러보는 만큼의 양과 간격으로만
요청하는 조건으로 일반 크롬 User-Agent의 브라우저로 접근한다. CAPTCHA 풀이나 브라우저 지문 위장은 하지 않는다 —
사이트가 그 이상으로 막으면(403·확인 페이지) 그 회차는 실패로 남기고 멈춘다.

BrowserClient.get()은 페이지 안에서 fetch()로 요청하고 결과를 httpx.Response로 돌려준다. 그래서 httpx.Client를
쓰던 크롤러 코드(raise_for_status·json)를 그대로 쓸 수 있다. 같은 출처(origin) 요청이므로 브라우저가 통과한
쿠키가 그대로 실린다.
"""
import logging
import random
import time
from urllib.parse import urlencode

import httpx

logger = logging.getLogger(__name__)

# 일반 데스크톱 크롬 값. 헤드리스 기본값("HeadlessChrome/...")은 원티드가 막는다.
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_FETCH_JS = """async ([url, headers]) => {
  const r = await fetch(url, {headers, credentials: 'include'});
  return [r.status, await r.text()];
}"""


def human_pause(bounds: tuple[float, float]) -> None:
    """사람이 화면을 보는 정도의 랜덤 대기."""
    time.sleep(random.uniform(*bounds))


def new_browser_context(playwright, headless: bool = True):
    """일반 크롬 User-Agent·한국어·서울 시간대의 브라우저와 컨텍스트를 연다. (browser, context)를 돌려준다."""
    browser = playwright.chromium.launch(headless=headless)
    context = browser.new_context(
        user_agent=BROWSER_USER_AGENT,
        locale="ko-KR",
        timezone_id="Asia/Seoul",
        viewport={"width": 1366, "height": 900},
    )
    return browser, context


class BrowserClient:
    """httpx.Client.get 대신 쓰는 브라우저 기반 GET. 처음 한 번 warmup_url을 열어 사이트의 확인 단계를 통과한다.

    Args:
        warmup_url: 처음 여는 사람용 페이지(같은 출처). 여기서 받은 쿠키로 이후 API를 부른다.
        warmup_wait_sec: 첫 페이지를 연 뒤 머무는 시간 범위(초).
        headers: fetch()에 붙일 헤더(예: Accept).
        timeout_ms: 페이지 이동 시간 제한.
    """

    def __init__(
        self,
        warmup_url: str,
        warmup_wait_sec: tuple[float, float] = (4.0, 8.0),
        headers: dict[str, str] | None = None,
        timeout_ms: int = 30000,
    ):
        from playwright.sync_api import sync_playwright

        self._headers = headers or {}
        self._playwright = sync_playwright().start()
        try:
            self._browser, context = new_browser_context(self._playwright)
            self._page = context.new_page()
            self._page.set_default_timeout(timeout_ms)
            response = self._page.goto(warmup_url, wait_until="domcontentloaded")
            status = response.status if response else None
            logger.info("브라우저 세션 시작 %s (status=%s, title=%r)", warmup_url, status, self._page.title()[:40])
            human_pause(warmup_wait_sec)
        except Exception:
            self.close()
            raise

    def get(self, url: str, params: dict | None = None, **_ignored) -> httpx.Response:
        """페이지 안에서 GET한 결과를 httpx.Response로. 상태 코드 판단(raise_for_status)은 호출한 쪽이 한다."""
        full_url = f"{url}?{urlencode(params, doseq=True)}" if params else url
        status, text = self._page.evaluate(_FETCH_JS, [full_url, self._headers])
        return httpx.Response(status, text=text, request=httpx.Request("GET", full_url))

    def close(self) -> None:
        """브라우저와 Playwright를 닫는다. 이미 닫혔거나 열다 실패한 경우도 조용히 넘어간다."""
        browser = getattr(self, "_browser", None)
        playwright = getattr(self, "_playwright", None)
        try:
            if browser is not None:
                browser.close()
        except Exception:
            logger.debug("브라우저 종료 중 오류", exc_info=True)
        try:
            if playwright is not None:
                playwright.stop()
        except Exception:
            logger.debug("Playwright 종료 중 오류", exc_info=True)
