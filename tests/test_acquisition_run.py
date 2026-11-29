"""resolve_versions and acquire against the test database and a scripted arXiv.

The database is the real test database, inside the transaction db_conn rolls
back after each test. arXiv is a ScriptedArxiv behind a MockTransport and the
gate runs on FakeTime, so a run sends its requests in order without waiting
and a test can read every address it asked for.
"""

import hashlib
import logging
from datetime import datetime, timezone

import asyncpg
import httpx
import pytest

from indexing import acquisition_fetcher
from indexing.acquisition_fetcher import (
    MIN_INTERVAL_SECONDS,
    AcquisitionSummary,
    Fetcher,
    PoliteGate,
    RunStopped,
    SnapshotOutcome,
    acquire,
    create_client,
    resolve_versions,
)
from indexing.acquisition_policy import MAX_ATTEMPTS, Unit
from tests.conftest import FakeTime, ScriptedArxiv, api_entry, api_feed, raising, responding
from tests.factories import insert_article, insert_snapshot

pytestmark = pytest.mark.db

ARTICLE = "9999.00001"


def _fetcher_for(arxiv: ScriptedArxiv) -> Fetcher:
    """A Fetcher that sends its requests to the script, on fake time."""
    fake_time = FakeTime()
    client = create_client(transport=httpx.MockTransport(arxiv))
    gate = PoliteGate(MIN_INTERVAL_SECONDS, clock=fake_time.clock, sleep=fake_time.sleep)
    return Fetcher(client, gate)


async def _articles(conn, *arxiv_ids: str) -> dict[str, tuple[int | None, str]]:
    """(version, title) of each given article that has a row, read with plain SQL."""
    rows = await conn.fetch(
        "SELECT arxiv_id, version, title FROM articles WHERE arxiv_id = ANY($1)",
        list(arxiv_ids),
    )
    return {row["arxiv_id"]: (row["version"], row["title"]) for row in rows}


async def _snapshot_keys(conn, arxiv_id: str) -> set[tuple[int, str]]:
    """(version, format) of every stored unit of the article, read with plain SQL."""
    rows = await conn.fetch(
        "SELECT version, format FROM article_snapshots WHERE arxiv_id = $1", arxiv_id
    )
    return {(row["version"], row["format"]) for row in rows}


# ============================================================================
# resolve_versions
# ============================================================================

async def test_resolve_versions_writes_each_entry_with_the_version_it_names(
    db_conn, repository, caplog
):
    """Four kinds of id in one batch, and one row outside it.

    9999.00001 has a row without a version: refreshed in place from its entry.
    9999.00002 has no row: added. 9999.00003 has a row the API leaves out: not
    resolved, untouched. 9999.00005's entry names no version: not written, and
    the warning is the only trace of why. 9999.00004 is not asked about:
    untouched. The versionless entry comes first, so a loop that stopped at it
    would lose the two after it.
    """
    await insert_article(db_conn, "9999.00001", "Old title")
    await insert_article(db_conn, "9999.00003", "Left out by the API")
    await insert_article(db_conn, "9999.00004", "Not asked about")
    arxiv = ScriptedArxiv(responding(200, content=api_feed(
        api_entry("9999.00005", None),
        api_entry("9999.00001", 3, title="New title"),
        api_entry("9999.00002", 1, title="Added"),
    )))

    with caplog.at_level(logging.WARNING, logger="indexing.acquisition_fetcher"):
        resolved = await resolve_versions(
            repository,
            _fetcher_for(arxiv),
            ["9999.00001", "9999.00002", "9999.00003", "9999.00005"],
        )

    assert resolved == {"9999.00001": 3, "9999.00002": 1}
    assert await _articles(
        db_conn, "9999.00001", "9999.00002", "9999.00003", "9999.00004", "9999.00005"
    ) == {
        "9999.00001": (3, "New title"),
        "9999.00002": (1, "Added"),
        "9999.00003": (None, "Left out by the API"),
        "9999.00004": (None, "Not asked about"),
    }
    assert [record.getMessage() for record in caplog.records] == [
        "9999.00005: API entry names no version; not written"
    ]


async def test_a_stopped_resolution_keeps_the_batches_already_written(
    db_conn, repository, monkeypatch
):
    """Rows are written batch by batch: when arXiv refuses the second batch,
    RunStopped reaches the caller and the first batch is already in the
    database, so the next run does not ask for it again. Batches of two keep
    the test small; the rule does not depend on the size."""
    monkeypatch.setattr(acquisition_fetcher, "API_BATCH_SIZE", 2)
    arxiv = ScriptedArxiv(
        responding(200, content=api_feed(api_entry("9999.00001", 1), api_entry("9999.00002", 4))),
        responding(403),
    )

    with pytest.raises(RunStopped):
        await resolve_versions(
            repository, _fetcher_for(arxiv), ["9999.00001", "9999.00002", "9999.00003"]
        )

    assert [request.url.params["id_list"] for request in arxiv.requests] == [
        "9999.00001,9999.00002",
        "9999.00003",
    ]
    assert await _articles(db_conn, "9999.00001", "9999.00002", "9999.00003") == {
        "9999.00001": (1, "A synthetic title"),
        "9999.00002": (4, "A synthetic title"),
    }


# ============================================================================
# acquire
# ============================================================================

async def test_a_run_resolves_unknown_versions_and_stores_every_unit(db_conn, repository):
    """Neither sample article has a version, so the API is asked about both.
    9999.00001 comes back as v2: its row is refreshed in place and its three
    units are fetched at v2. 9999.00002 is left out: reported unresolved,
    nothing of it fetched, so the run is not complete. A row outside the
    sample is untouched."""
    await insert_article(db_conn, "9999.00001", "Old title")
    await insert_article(db_conn, "9999.00002", "Unknown to the API")
    await insert_article(db_conn, "9999.00009", "Outside the sample")
    arxiv = ScriptedArxiv(
        responding(200, content=api_feed(api_entry("9999.00001", 2, title="New title"))),
        responding(200, content=b"synthetic html"),
        responding(200, content=b"synthetic pdf"),
        responding(404),
    )

    summary = await acquire(repository, _fetcher_for(arxiv), ["9999.00001", "9999.00002"])

    assert arxiv.requests[0].url.params["id_list"] == "9999.00001,9999.00002"
    assert arxiv.urls[1:] == [
        "https://export.arxiv.org/html/9999.00001v2",
        "https://export.arxiv.org/pdf/9999.00001v2",
        "https://export.arxiv.org/e-print/9999.00001v2",
    ]
    assert summary == AcquisitionSummary(
        sample_size=2,
        resolved=1,
        unresolved=["9999.00002"],
        planned_units=3,
        stored={SnapshotOutcome.OK: 2, SnapshotOutcome.NOT_AVAILABLE: 1},
    )
    assert summary.complete is False
    assert await _articles(db_conn, "9999.00001", "9999.00002", "9999.00009") == {
        "9999.00001": (2, "New title"),
        "9999.00002": (None, "Unknown to the API"),
        "9999.00009": (None, "Outside the sample"),
    }
    assert await _snapshot_keys(db_conn, "9999.00001") == {(2, "html"), (2, "pdf"), (2, "source")}


async def test_a_resumed_run_asks_only_for_the_missing_unit_of_the_stored_version(
    db_conn, repository
):
    """Yesterday's run stopped after the html and the source of v2, and arXiv
    has since published v3. The stored version is the one fetched: no API
    request, and the only content request is the missing pdf of v2. The script
    holds that one answer, so asking the API, or for any other unit, fails
    the test."""
    await insert_article(db_conn, ARTICLE, "A title", version=2)
    await insert_snapshot(db_conn, ARTICLE, 2, "html")
    await insert_snapshot(db_conn, ARTICLE, 2, "source")
    arxiv = ScriptedArxiv(responding(200, content=b"synthetic pdf"))

    summary = await acquire(repository, _fetcher_for(arxiv), [ARTICLE])

    assert arxiv.urls == ["https://export.arxiv.org/pdf/9999.00001v2"]
    assert summary == AcquisitionSummary(
        sample_size=1,
        planned_units=1,
        stored={SnapshotOutcome.OK: 1, SnapshotOutcome.NOT_AVAILABLE: 0},
    )
    assert summary.complete is True
    assert await _articles(db_conn, ARTICLE) == {ARTICLE: (2, "A title")}
    assert await _snapshot_keys(db_conn, ARTICLE) == {(2, "html"), (2, "pdf"), (2, "source")}


async def test_a_unit_with_no_answer_is_reported_and_not_stored(db_conn, repository):
    """The unit goes into skipped_units and nothing is written for it, so the
    next run asks for it again; meanwhile the run is not complete."""
    await insert_article(db_conn, ARTICLE, "A title", version=2)
    await insert_snapshot(db_conn, ARTICLE, 2, "html")
    await insert_snapshot(db_conn, ARTICLE, 2, "source")
    arxiv = ScriptedArxiv(*[raising(httpx.ConnectTimeout)] * MAX_ATTEMPTS)

    summary = await acquire(repository, _fetcher_for(arxiv), [ARTICLE])

    assert summary == AcquisitionSummary(
        sample_size=1,
        planned_units=1,
        skipped_units=[Unit(ARTICLE, 2, "pdf")],
    )
    assert summary.complete is False
    assert await _snapshot_keys(db_conn, ARTICLE) == {(2, "html"), (2, "source")}


async def test_a_stopped_run_returns_what_it_did_and_why_it_stopped(db_conn, repository):
    """arXiv refuses the second unit. acquire does not raise: its summary
    carries the unit stored before the refusal and the reason, which
    fetch_fulltext prints, and the stored row stays. Nothing is asked after
    the refusal: the script holds two answers."""
    await insert_article(db_conn, ARTICLE, "A title", version=2)
    arxiv = ScriptedArxiv(responding(200, content=b"synthetic html"), responding(403))

    summary = await acquire(repository, _fetcher_for(arxiv), [ARTICLE])

    assert arxiv.urls == [
        "https://export.arxiv.org/html/9999.00001v2",
        "https://export.arxiv.org/pdf/9999.00001v2",
    ]
    assert summary == AcquisitionSummary(
        sample_size=1,
        planned_units=3,
        stored={SnapshotOutcome.OK: 1, SnapshotOutcome.NOT_AVAILABLE: 0},
        stopped="https://export.arxiv.org/pdf/9999.00001v2: HTTP 403, Retry-After None",
    )
    assert summary.complete is False
    assert await _snapshot_keys(db_conn, ARTICLE) == {(2, "html")}


async def test_any_other_error_ends_the_run_with_that_error(db_conn, repository):
    """Only RunStopped ends a run quietly. Anything else is a bug: it must reach
    the caller, not hide in summary.stopped."""
    await insert_article(db_conn, ARTICLE, "A title", version=2)
    arxiv = ScriptedArxiv(raising(RuntimeError))

    with pytest.raises(RuntimeError):
        await acquire(repository, _fetcher_for(arxiv), [ARTICLE])


# ============================================================================
# The storage contract
# ============================================================================

async def test_a_second_snapshot_of_the_same_unit_is_refused(db_conn, repository):
    """insert_snapshot has no ON CONFLICT on purpose: a unit is fetched only when
    no row holds it, so a second row means a bug upstream and must fail loudly.
    An ON CONFLICT DO NOTHING, or a primary key that let both rows in, would
    quiet that failure; this test is what notices the safety net is gone.

    The failing insert runs inside a savepoint, so the transaction db_conn
    rolls back stays usable for the last check."""
    await insert_article(db_conn, ARTICLE, "A title", version=2)
    content = b"synthetic pdf"
    row = {
        "arxiv_id": ARTICLE,
        "version": 2,
        "format": "pdf",
        "outcome": SnapshotOutcome.OK,
        "requested_url": "https://export.arxiv.org/pdf/9999.00001v2",
        "final_url": "https://export.arxiv.org/pdf/9999.00001v2",
        "status_code": 200,
        "content_type": "application/pdf",
        "etag": None,
        "last_modified": None,
        "content": content,
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "fetched_at": datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc),
    }
    await repository.insert_snapshot(**row)

    with pytest.raises(asyncpg.UniqueViolationError):
        async with db_conn.transaction():
            await repository.insert_snapshot(**row)

    assert await _snapshot_keys(db_conn, ARTICLE) == {(2, "pdf")}
