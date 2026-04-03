"""Abstract base class for all data collectors."""
import abc
import logging
import time

import httpx

from engine.models import RawEvent

# SEC requires a descriptive User-Agent including contact info.
_USER_AGENT = "SmartMoneyTracker/1.0 (personal research tool; contact via GitHub)"


class BaseCollector(abc.ABC):
    name: str = "base"
    _rate_limit_delay: float = 0.5   # minimum seconds between requests

    def __init__(self) -> None:
        self.logger = logging.getLogger(f"collector.{self.name}")
        self._client = httpx.Client(
            headers={"User-Agent": _USER_AGENT, "Accept-Encoding": "gzip"},
            timeout=30,
            follow_redirects=True,
        )

    def _get(
        self,
        url: str,
        *,
        params: dict | None = None,
        headers: dict | None = None,
        max_retries: int = 3,
        backoff_base: float = 2.0,
    ) -> httpx.Response:
        """GET with exponential backoff on 429 / 5xx. Enforces per-collector rate limit."""
        time.sleep(self._rate_limit_delay)
        last_exc: Exception | None = None

        for attempt in range(max_retries):
            try:
                resp = self._client.get(url, params=params, headers=headers)

                if resp.status_code == 429:
                    wait = backoff_base ** (attempt + 1)
                    self.logger.warning("Rate limited by %s — waiting %.1fs", url, wait)
                    time.sleep(wait)
                    continue

                if resp.status_code >= 500:
                    wait = backoff_base ** (attempt + 1)
                    self.logger.warning(
                        "Server error %d from %s — waiting %.1fs",
                        resp.status_code, url, wait,
                    )
                    time.sleep(wait)
                    continue

                resp.raise_for_status()
                return resp

            except httpx.RequestError as exc:
                wait = backoff_base ** (attempt + 1)
                self.logger.warning(
                    "Request error for %s: %s — waiting %.1fs", url, exc, wait
                )
                last_exc = exc
                time.sleep(wait)

        raise RuntimeError(
            f"{self.name}: failed after {max_retries} retries on {url}"
        ) from last_exc

    @abc.abstractmethod
    def collect(self) -> list[RawEvent]:
        """Fetch new events since last run. Must be idempotent — safe to call repeatedly."""
        ...

    def __del__(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass
