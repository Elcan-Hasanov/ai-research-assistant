"""Carrying out the acquisition policy against export.arxiv.org.

Every request in a run, the API's included, goes through one PoliteGate: one
request at a time, at least MIN_INTERVAL_SECONDS between starts, and none
before a Retry-After the host sent has passed. What a response means and
whether to try again is decided in acquisition_policy.py; this module only
acts on it.
"""

import asyncio
import hashlib
import logging
import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum

import httpx
from bs4 import BeautifulSoup

from app import __version__
from app.repositories.article_repository import ArticleRepository
from indexing.acquisition_policy import (
    FORMATS,
    Action,
    Unit,
    decide_action,
    missing_units,
    retry_delay,
)
from indexing.arxiv_client import ArxivClient

logger = logging.getLogger(__name__)

EXPORT_BASE_URL = "https://export.arxiv.org"
API_URL = f"{EXPORT_BASE_URL}/api/query"

# The path each format is served under. The e-print answers with a redirect
# to /src/, which the client follows at once: the one request that does not
# wait for the gate. Two content requests back to back stay within the burst
# arXiv allows for content.
FORMAT_PATHS = {"html": "html", "pdf": "pdf", "source": "e-print"}

# arXiv publishes two rates: one request every three seconds on a single
# connection for its legacy APIs, and bursts of four per second for content.
# Both kinds of request go to the same host, so the stricter rule is applied
# to all of them.
MIN_INTERVAL_SECONDS = 3.0

# Ids per API request. The API answers ten entries unless max_results says
# otherwise, so every request states it. The largest id_list the API accepts
# has not been verified.
API_BATCH_SIZE = 100

USER_AGENT = (
    f"ai-research-assistant/{__version__} "
    "(+https://github.com/Elcan-Hasanov/ai-research-assistant)"
)

# How many stored pages acquire_text_sources reads between two progress lines.
PAGES_PER_PROGRESS_LINE = 500

# A 2.5 MB PDF arrives in pieces; the read timeout bounds the silence between
# them, not the whole download.
TIMEOUT = httpx.Timeout(30.0, connect=5.0)


class SnapshotOutcome(str, Enum):
    """What a stored snapshot records: the content, or that there is none.

    A str Enum because the value is written to article_snapshots.outcome,
    whose CHECK constraint accepts exactly these two strings.
    """

    OK = "ok"
    NOT_AVAILABLE = "not_available"


class RunStopped(Exception):
    """arXiv refused the run, or asked it to stay away longer than a run waits."""


class PoliteGate:
    """Spaces the requests of one run.

    wait_turn() returns when the next request may start: no sooner than the
    interval after the previous start, and no sooner than any hold. hold()
    is how a Retry-After or a backoff reaches every later request, whichever
    unit it belongs to. The clock and the sleep are injected so tests can
    see every wait without waiting.
    """

    def __init__(
        self,
        interval: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._interval = interval
        self._clock = clock
        self._sleep = sleep
        self._next_start: float | None = None

    async def wait_turn(self) -> None:
        if self._next_start is not None:
            remaining = self._next_start - self._clock()
            if remaining > 0:
                await self._sleep(remaining)
        self._next_start = self._clock() + self._interval

    def hold(self, seconds: float) -> None:
        """No request may start until `seconds` from now.

        A hold only ever moves the next start later: a short backoff must not
        cancel a longer Retry-After that is already in force.
        """
        until = self._clock() + seconds
        if self._next_start is None or until > self._next_start:
            self._next_start = until


def create_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """The one HTTP client of a run. Tests pass a MockTransport."""
    return httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        timeout=TIMEOUT,
        follow_redirects=True,
        limits=httpx.Limits(max_connections=1),
        transport=transport,
    )


def content_url(unit: Unit) -> str:
    """The versioned address of one unit: the version is asked for, not read back."""
    return f"{EXPORT_BASE_URL}/{FORMAT_PATHS[unit.format]}/{unit.arxiv_id}v{unit.version}"


def retry_after_seconds(headers: httpx.Headers) -> float | None:
    """The Retry-After the host sent, in seconds, or None.

    The same rule as app.core.llm.parse_retry_after without its
    provider-specific retry-after-ms header; importing it would pull the LLM
    SDK into acquisition. The HTTP-date form is read as absent, as there.
    """
    raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    if math.isfinite(seconds) and seconds >= 0:
        return seconds
    return None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Fetcher:
    """Requests units and API entries through the gate, as the policy says."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        gate: PoliteGate,
        *,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._client = client
        self._gate = gate
        self._now = now
        self._parser = ArxivClient()

    async def get(self, url: str) -> tuple[Action, httpx.Response | None]:
        """Request url until the policy settles it; RETRY never comes back.

        Returns the final action with the response it was decided on (None
        if no response arrived). Raises RunStopped on STOP_RUN. Every skip is
        logged here, once, with its reason.
        """
        failed_attempts = 0
        while True:
            await self._gate.wait_turn()
            try:
                response = await self._client.get(url)
            except httpx.TransportError as exc:
                response, status_code, retry_after = None, None, None
                reason = type(exc).__name__
            else:
                status_code = response.status_code
                retry_after = retry_after_seconds(response.headers)
                reason = f"HTTP {status_code}"
            content = response.content if response is not None else None
            if status_code == 200 and not content:
                reason += " with an empty body"

            action = decide_action(status_code, retry_after, content)
            if action is Action.STOP_RUN:
                raise RunStopped(f"{url}: {reason}, Retry-After {retry_after}")
            if action is Action.SKIP_UNIT:
                logger.warning("%s: unexpected %s; skipped", url, reason)
                return action, response
            if action is not Action.RETRY:
                return action, response

            failed_attempts += 1
            delay = retry_delay(failed_attempts, retry_after)
            if delay is None:
                # Retry-After is about the host, not this unit: it still holds
                # back whatever request comes next once this unit is given up.
                if retry_after is not None:
                    self._gate.hold(retry_after)
                logger.warning(
                    "%s: %s on attempt %d; left for the next run", url, reason, failed_attempts
                )
                return Action.SKIP_UNIT, response
            # A Retry-After reaches the next attempt through the policy, which
            # puts it in place of the backoff.
            self._gate.hold(delay)
            logger.warning(
                "%s: %s on attempt %d; retrying in %.1fs", url, reason, failed_attempts, delay
            )

    async def fetch_snapshot(self, unit: Unit) -> dict | None:
        """The row to store for one unit, or None if this run cannot settle it.

        None writes nothing, so the next run asks for the unit again.
        """
        url = content_url(unit)
        action, response = await self.get(url)
        if action is Action.STORE_CONTENT:
            outcome = SnapshotOutcome.OK
        elif action is Action.STORE_NOT_AVAILABLE:
            outcome = SnapshotOutcome.NOT_AVAILABLE
        else:
            return None

        content = response.content if outcome is SnapshotOutcome.OK else None
        return {
            "arxiv_id": unit.arxiv_id,
            "version": unit.version,
            "format": unit.format,
            "outcome": outcome,
            "requested_url": url,
            "final_url": str(response.url),
            "status_code": response.status_code,
            "content_type": response.headers.get("content-type"),
            "etag": response.headers.get("etag"),
            "last_modified": response.headers.get("last-modified"),
            "content": content,
            "content_sha256": None if content is None else hashlib.sha256(content).hexdigest(),
            "fetched_at": self._now(),
        }

    async def fetch_entries(self, arxiv_ids: Sequence[str]) -> list[dict]:
        """The latest version's metadata for each id, parsed as ingestion parses it.

        Ids whose request failed or whose entry cannot be read are left out;
        their version stays unknown and no unit of theirs is fetched.
        """
        entries = []
        for start in range(0, len(arxiv_ids), API_BATCH_SIZE):
            batch = list(arxiv_ids[start : start + API_BATCH_SIZE])
            url = f"{API_URL}?id_list={','.join(batch)}&max_results={len(batch)}"
            action, response = await self.get(url)
            if action is not Action.STORE_CONTENT:
                logger.warning("API request for %d ids was not answered; skipped", len(batch))
                continue
            wanted = set(batch)
            soup = BeautifulSoup(response.content, "lxml-xml")
            for entry in soup.find_all("entry"):
                try:
                    parsed = self._parser.parse_entry(entry)
                except AttributeError as exc:
                    logger.warning("Unreadable API entry skipped: %s", exc)
                    continue
                if parsed["arxiv_id"] in wanted:
                    entries.append(parsed)
        return entries


@dataclass
class AcquisitionSummary:
    """What one run did. A run is complete when nothing is left for the next one.

    pdf_reasons counts why PDFs were asked for, by the reasons html_rejection
    gives; only acquire_text_sources fills it.
    """

    sample_size: int
    resolved: int = 0
    unresolved: list[str] = field(default_factory=list)
    planned_units: int = 0
    stored: dict[SnapshotOutcome, int] = field(
        default_factory=lambda: {outcome: 0 for outcome in SnapshotOutcome}
    )
    skipped_units: list[Unit] = field(default_factory=list)
    pdf_reasons: Counter[str] = field(default_factory=Counter)
    stopped: str | None = None

    @property
    def complete(self) -> bool:
        return self.stopped is None and not self.unresolved and not self.skipped_units


async def resolve_versions(
    repository: ArticleRepository, fetcher: Fetcher, arxiv_ids: Sequence[str]
) -> dict[str, int]:
    """Fix the latest version of each id from the API and write its row from that entry.

    The row's title and abstract come from the same entry that names the
    version, so the two always belong together; an id with no row yet gets
    one. Rows are written batch by batch, so a run that stops keeps what it
    resolved. Returns the versions resolved; an id missing from the result
    could not be resolved.
    """
    resolved: dict[str, int] = {}
    batches = math.ceil(len(arxiv_ids) / API_BATCH_SIZE)
    for number, start in enumerate(range(0, len(arxiv_ids), API_BATCH_SIZE), start=1):
        batch = arxiv_ids[start : start + API_BATCH_SIZE]
        written = 0
        for entry in await fetcher.fetch_entries(batch):
            if entry["version"] is None:
                logger.warning("%s: API entry names no version; not written", entry["arxiv_id"])
                continue
            await repository.upsert_article(**entry)
            resolved[entry["arxiv_id"]] = entry["version"]
            written += 1
        logger.info("API batch %d/%d: %d of %d ids resolved", number, batches, written, len(batch))
    return resolved


async def acquire(
    repository: ArticleRepository, fetcher: Fetcher, sample_ids: Sequence[str]
) -> AcquisitionSummary:
    """Fetch every format of every article that no stored row holds yet.

    An article's version is resolved once, when its row has none, and the
    row is refreshed in place from the same API entry. After that the stored
    version is the one fetched, even if arXiv has published a newer one.
    Only RunStopped ends a run quietly; any other error is raised.
    """
    summary = AcquisitionSummary(sample_size=len(sample_ids))
    try:
        versions = await _fixed_versions(repository, fetcher, sample_ids, summary)
        existing = await repository.fetch_snapshot_keys(list(sample_ids))
        units = missing_units(sample_ids, versions, existing, FORMATS)
        await _store_units(repository, fetcher, units, summary)
    except RunStopped as exc:
        summary.stopped = str(exc)
        logger.error("Run stopped: %s", exc)
    return summary


async def acquire_text_sources(
    repository: ArticleRepository,
    fetcher: Fetcher,
    article_ids: Sequence[str],
    html_rejection: Callable[[bytes | None, str], tuple[str, ...]],
) -> AcquisitionSummary:
    """Fetch what each article's text needs: the HTML, and the PDF only where
    the HTML gives no text.

    Every missing HTML comes first. Then html_rejection is asked about each
    article that has an HTML row and no PDF row, and the PDF is fetched where
    it names a reason. The rules are the extraction's, handed in by the
    caller, and they are asked again in every run: after they change, the
    same command fetches the PDFs they now need. An article whose HTML was
    left for the next run is not asked about. Versions and RunStopped are
    treated as in acquire.
    """
    summary = AcquisitionSummary(sample_size=len(article_ids))
    try:
        versions = await _fixed_versions(repository, fetcher, article_ids, summary)
        existing = await repository.fetch_snapshot_keys(list(article_ids))
        pages = missing_units(article_ids, versions, existing, ("html",))
        await _store_units(repository, fetcher, pages, summary)

        pdfs = await _needed_pdfs(repository, article_ids, versions, html_rejection, summary)
        await _store_units(repository, fetcher, pdfs, summary)
    except RunStopped as exc:
        summary.stopped = str(exc)
        logger.error("Run stopped: %s", exc)
    return summary


async def _fixed_versions(
    repository: ArticleRepository,
    fetcher: Fetcher,
    arxiv_ids: Sequence[str],
    summary: AcquisitionSummary,
) -> dict[str, int | None]:
    """Each article's version, resolved from the API where its row has none."""
    versions = await repository.fetch_versions(list(arxiv_ids))
    to_resolve = [arxiv_id for arxiv_id in arxiv_ids if versions.get(arxiv_id) is None]
    if to_resolve:
        logger.info("Resolving the version of %d articles from the API", len(to_resolve))
        resolved = await resolve_versions(repository, fetcher, to_resolve)
        versions.update(resolved)
        summary.resolved = len(resolved)
    summary.unresolved = [arxiv_id for arxiv_id in arxiv_ids if versions.get(arxiv_id) is None]
    return versions


async def _store_units(
    repository: ArticleRepository,
    fetcher: Fetcher,
    units: Sequence[Unit],
    summary: AcquisitionSummary,
) -> None:
    """Fetch the units one after another, each stored as its answer arrives."""
    summary.planned_units += len(units)
    logger.info("%d units to fetch", len(units))
    for number, unit in enumerate(units, start=1):
        row = await fetcher.fetch_snapshot(unit)
        if row is None:
            summary.skipped_units.append(unit)
            result = "skipped"
        else:
            await repository.insert_snapshot(**row)
            summary.stored[row["outcome"]] += 1
            result = row["outcome"].value
        logger.info(
            "%d/%d %s v%d %s: %s",
            number, len(units), unit.arxiv_id, unit.version, unit.format, result,
        )


async def _needed_pdfs(
    repository: ArticleRepository,
    article_ids: Sequence[str],
    versions: Mapping[str, int | None],
    html_rejection: Callable[[bytes | None, str], tuple[str, ...]],
    summary: AcquisitionSummary,
) -> list[Unit]:
    """The missing PDFs of the articles whose stored HTML gives no text.

    A page html_rejection fails on is recorded like any other reason, and its
    PDF is fetched: one odd page must not end a run of hours.
    """
    existing = await repository.fetch_snapshot_keys(list(article_ids))
    candidates = [
        unit
        for unit in missing_units(article_ids, versions, existing, ("pdf",))
        if (unit.arxiv_id, unit.version, "html") in existing
    ]
    logger.info("%d stored pages to read before any PDF is asked for", len(candidates))
    needed = []
    for number, unit in enumerate(candidates, start=1):
        html = await repository.fetch_snapshot_content(unit.arxiv_id, unit.version, "html")
        abstract = (await repository.get_by_arxiv_id(unit.arxiv_id))["summary"]
        try:
            reasons = html_rejection(html, abstract)
        except Exception as exc:
            reasons = (f"extraction failed: {type(exc).__name__}",)
            logger.warning("%s v%d: %s: %s", unit.arxiv_id, unit.version, reasons[0], exc)
        if reasons:
            needed.append(unit)
            summary.pdf_reasons.update(reasons)
            if html is not None:
                logger.info("%s v%d needs its PDF: %s", unit.arxiv_id, unit.version, reasons)
        if number % PAGES_PER_PROGRESS_LINE == 0:
            logger.info("%d/%d pages read, %d PDFs needed", number, len(candidates), len(needed))
    return needed
