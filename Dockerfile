FROM python:3.12-slim AS base
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
COPY pyproject.toml uv.lock* ./
RUN uv sync --no-dev --frozen

FROM base AS web
COPY . .
CMD ["uv", "run", "uvicorn", "web.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM base AS bot
COPY . .
CMD ["uv", "run", "python", "-m", "bot.main"]

FROM base AS scheduler
# 자소설·원티드 목록은 브라우저로 연다 (crawler/browser.py)
# playwright에 든 node가 libatomic1을 요구한다(slim 이미지엔 없음). --no-dev: 개발용 의존성을 설치하지 않는다
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 && rm -rf /var/lib/apt/lists/* \
    && uv run --no-dev playwright install --with-deps chromium
COPY . .
CMD ["uv", "run", "python", "-m", "scheduler.main"]

FROM base AS crawler
# 자소설·원티드 목록은 브라우저로 연다 (crawler/browser.py)
# playwright에 든 node가 libatomic1을 요구한다(slim 이미지엔 없음). --no-dev: 개발용 의존성을 설치하지 않는다
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 && rm -rf /var/lib/apt/lists/* \
    && uv run --no-dev playwright install --with-deps chromium
COPY . .
CMD ["uv", "run", "python", "-m", "crawler.main"]
