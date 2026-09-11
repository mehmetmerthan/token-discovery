"""Shared async HTTP client: rate limiting, retries and on-disk caching."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)


class RateLimiter:
    """Token bucket limiting requests per second.

    Public market-data endpoints are generous but not unlimited; exceeding
    them returns 429s that would otherwise appear as missing routes.  A
    bucket with burst capacity lets short scans run at full speed while
    holding the long-run rate below the published ceiling.
    """

    def __init__(self, rate_per_second: float, burst: float | None = None) -> None:
        if rate_per_second <= 0:
            raise ValueError("rate_per_second must be positive")
        self.rate = rate_per_second
        self.capacity = burst if burst is not None else max(1.0, rate_per_second)
        self._tokens = self.capacity
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                elapsed = now - self._updated
                self._updated = now
                self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                await asyncio.sleep((1.0 - self._tokens) / self.rate)


class DiskCache:
    """JSON response cache keyed by URL.

    Used only for slow-moving reference data -- the currency and symbol
    tables -- so that repeated discovery runs do not re-download tens of
    thousands of records.  Live prices, order books and pool reserves are
    never cached: caching them would silently reintroduce the stale-data
    problem the paper identifies as a source of mispriced quotes.
    """

    def __init__(self, directory: str | Path, ttl_seconds: float) -> None:
        self.directory = Path(directory)
        self.ttl = ttl_seconds
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path_for(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return self.directory / f"{digest}.json"

    def get(self, key: str) -> Any | None:
        path = self._path_for(key)
        if not path.exists():
            return None
        if self.ttl > 0 and time.time() - path.stat().st_mtime > self.ttl:
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def set(self, key: str, value: Any) -> None:
        try:
            self._path_for(key).write_text(
                json.dumps(value), encoding="utf-8"
            )
        except (OSError, TypeError) as exc:
            logger.debug("cache write failed for %s: %s", key, exc)


class HttpError(RuntimeError):
    """Raised when a request fails after exhausting retries."""

    def __init__(self, url: str, status: int, message: str) -> None:
        super().__init__(f"{status} for {url}: {message}")
        self.url = url
        self.status = status


class HttpClient:
    """Rate-limited aiohttp wrapper with retry and optional caching."""

    def __init__(
        self,
        rate_per_second: float,
        timeout_seconds: float = 20.0,
        max_retries: int = 3,
        max_concurrent: int = 8,
        cache: DiskCache | None = None,
        user_agent: str = "arbsim/1.0",
    ) -> None:
        self.limiter = RateLimiter(rate_per_second)
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self.max_retries = max_retries
        self.semaphore = asyncio.Semaphore(max_concurrent)
        self.cache = cache
        self.headers = {"User-Agent": user_agent, "Accept": "application/json"}
        self._session: aiohttp.ClientSession | None = None
        self.request_count = 0
        self.error_count = 0

    async def __aenter__(self) -> HttpClient:
        self._session = aiohttp.ClientSession(
            timeout=self.timeout, headers=self.headers
        )
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def get_json(
        self,
        url: str,
        use_cache: bool = False,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """GET and decode JSON, retrying transient failures.

        Retries use exponential backoff and honour ``Retry-After`` on 429.
        4xx responses other than 429 are not retried: they indicate the
        resource does not exist for this input, which for a per-token lookup
        is an ordinary outcome rather than an error.
        """
        cache_key = url if not params else f"{url}?{sorted(params.items())}"
        if use_cache and self.cache is not None:
            cached = self.cache.get(cache_key)
            if cached is not None:
                return cached

        if self._session is None:
            raise RuntimeError("HttpClient must be used as an async context manager")

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                await self.limiter.acquire()
                async with self.semaphore:
                    self.request_count += 1
                    async with self._session.get(url, params=params) as response:
                        if response.status == 429:
                            delay = float(
                                response.headers.get("Retry-After", 2 ** attempt)
                            )
                            logger.warning(
                                "rate limited on %s, sleeping %.1fs", url, delay
                            )
                            await asyncio.sleep(min(delay, 30.0))
                            continue
                        if 400 <= response.status < 500:
                            body = (await response.text())[:200]
                            raise HttpError(url, response.status, body)
                        if response.status >= 500:
                            raise HttpError(url, response.status, "server error")
                        payload = await response.json(content_type=None)

                if use_cache and self.cache is not None:
                    self.cache.set(cache_key, payload)
                return payload

            except HttpError as exc:
                if 400 <= exc.status < 500:
                    self.error_count += 1
                    raise
                last_error = exc
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = exc

            if attempt < self.max_retries:
                await asyncio.sleep(min(2 ** attempt * 0.5, 8.0))

        self.error_count += 1
        raise HttpError(url, 0, f"exhausted retries: {last_error}")

    async def get_json_safe(
        self,
        url: str,
        use_cache: bool = False,
        params: dict[str, Any] | None = None,
        default: Any = None,
    ) -> Any:
        """Like :meth:`get_json` but returns ``default`` instead of raising.

        Discovery fans out over hundreds of independent lookups; one failing
        token must not abort the sweep.
        """
        try:
            return await self.get_json(url, use_cache=use_cache, params=params)
        except (HttpError, asyncio.TimeoutError) as exc:
            logger.debug("request failed: %s", exc)
            return default
