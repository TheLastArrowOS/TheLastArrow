"""Research tools and fetch-log recording."""

from datetime import datetime, timezone
from typing import Callable
from urllib.request import Request, urlopen

from .models import FetchLog, FetchRecord


class FetchToolError(RuntimeError):
    pass


class ResearchTools:
    def __init__(
        self,
        *,
        search: Callable[[str], list[str]],
        fetch_text: Callable[[str], str] | None = None,
    ):
        self.search = search
        self.fetch_text = fetch_text or self._http_fetch
        self.fetch_log = FetchLog()

    @staticmethod
    def _http_fetch(url: str) -> str:
        request = Request(url, headers={"User-Agent": "TheLastArrowOS/1.0"})
        try:
            with urlopen(request, timeout=20) as response:
                charset = response.headers.get_content_charset() or "utf-8"
                return response.read().decode(charset, errors="replace")
        except Exception as exc:
            raise FetchToolError(f"fetch failed for {url}: {exc}") from exc

    def fetch(self, url: str) -> FetchRecord:
        text = self.fetch_text(url)
        record = FetchRecord(
            url=url,
            retrieved_at=datetime.now(timezone.utc),
            text=text,
        )
        self.fetch_log.add(record)
        return record
