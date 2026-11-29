"""The fetcher's parts and the three Fetcher calls, without a network and without waiting.

Requests go to a ScriptedArxiv behind an httpx.MockTransport, one answer
per request, and the gate runs on FakeTime, which records every wait; both
doubles live in conftest.py. A test therefore sees how many requests went
out and how long each one waited for its turn.

Numbers arXiv or the server sets (the three-second interval, a status, a
Retry-After) are written as they are. Numbers we chose (the backoff, the
attempts, the cap) come from the policy, so retuning them does not break a
test whose promise still holds.
"""

import hashlib
import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from indexing.acquisition_fetcher import (
    MIN_INTERVAL_SECONDS,
    TIMEOUT,
    USER_AGENT,
    Fetcher,
    PoliteGate,
    RunStopped,
    SnapshotOutcome,
    _utc_now,
    content_url,
    create_client,
    retry_after_seconds,
)
from indexing.acquisition_policy import (
    MAX_ATTEMPTS,
    MAX_RETRY_AFTER_SECONDS,
    Action,
    Unit,
    retry_delay,
)
from tests.conftest import FakeTime, ScriptedArxiv, api_entry, api_feed, raising, responding

URL = "https://export.arxiv.org/pdf/9999.00001v2"
NEXT_URL = "https://export.arxiv.org/html/9999.00001v2"
# A 200 settles a request only with a body; one without is tried again.
BODY = b"synthetic body"
FETCHED_AT = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)

# A wait past the cap stays past it whatever the cap is.
PAST_THE_CAP = MAX_RETRY_AFTER_SECONDS + 1


# ============================================================================
# PoliteGate
# ============================================================================

@pytest.mark.parametrize(
    ("elapsed", "expected_second_start", "expected_third_start", "expected_waits"),
    [
        (3.0, 3.0, 6.0, []),
        (2.9, 3.0, 6.0, [0.1, 0.1]),
        (3.1, 3.1, 6.2, []),
    ],
    ids=["on-time", "early", "late"],
)
async def test_wait_turn_starts_requests_at_least_the_interval_apart(
    elapsed, expected_second_start, expected_third_start, expected_waits
):
    """A caller who comes early waits the rest of arXiv's three seconds; one
    who comes late does not wait. Three requests, because a gate that set
    the next start before waiting gets the second one right and the third
    one wrong."""
    fake_time = FakeTime()
    gate = PoliteGate(MIN_INTERVAL_SECONDS, clock=fake_time.clock, sleep=fake_time.sleep)

    await gate.wait_turn()
    assert fake_time.now == pytest.approx(0.0)

    fake_time.now += elapsed
    await gate.wait_turn()
    assert fake_time.now == pytest.approx(expected_second_start)

    fake_time.now += elapsed
    await gate.wait_turn()
    assert fake_time.now == pytest.approx(expected_third_start)
    assert fake_time.waits == pytest.approx(expected_waits)


@pytest.mark.parametrize(
    ("hold_seconds", "expected_next_start"),
    [
        (30.0, 33.0),
        (1.0, 6.0),
    ],
    ids=["longer-than-the-interval", "shorter-than-the-interval"],
)
async def test_hold_delays_the_next_start_and_never_brings_it_forward(
    hold_seconds, expected_next_start
):
    """After hold(s) the next request starts no sooner than s from now, and
    a shorter hold does not cancel the interval already in force."""
    fake_time = FakeTime()
    gate = PoliteGate(MIN_INTERVAL_SECONDS, clock=fake_time.clock, sleep=fake_time.sleep)

    await gate.wait_turn()
    fake_time.now += 3.0
    await gate.wait_turn()

    gate.hold(hold_seconds)
    await gate.wait_turn()

    assert fake_time.now == pytest.approx(expected_next_start)


# ============================================================================
# The client, the content address, the parts of a response
# ============================================================================

async def test_the_client_is_configured_for_arxiv():
    """The User-Agent and the single connection are arXiv's rules, following
    redirects is what the e-print needs, the timeout is ours.

    This pins configuration rather than behaviour where no fake can see it:
    given a MockTransport, httpx ignores the connection limits, so the limit
    is read from httpx's internals. An httpx upgrade may move them; this
    test then fails with an AttributeError rather than passing silently."""
    async with create_client() as client:
        assert client.headers["User-Agent"] == USER_AGENT
        assert client.timeout == TIMEOUT
        assert client.follow_redirects is True
        assert client._transport._pool._max_connections == 1


@pytest.mark.parametrize(
    ("fmt", "expected"),
    [
        ("html", "https://export.arxiv.org/html/9999.00001v2"),
        ("pdf", "https://export.arxiv.org/pdf/9999.00001v2"),
        ("source", "https://export.arxiv.org/e-print/9999.00001v2"),
    ],
    ids=["html", "pdf", "source"],
)
def test_content_url_asks_for_the_version_in_each_format(fmt, expected):
    """A wrong path is not an error anywhere else: arXiv's 404 for it would
    be stored as not available, and a stored unit is never asked for again."""
    assert content_url(Unit("9999.00001", 2, fmt)) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("abc", None),
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        ("-1", None),
        ("inf", None),
        ("-inf", None),
        ("nan", None),
        ("0", 0.0),
        ("15.0", 15.0),
        ("30", 30.0),
    ],
    ids=[
        "absent", "not-a-number", "http-date", "negative", "infinite",
        "minus-infinite", "nan", "zero", "decimal", "integer",
    ],
)
def test_retry_after_seconds_reads_only_a_finite_non_negative_number(raw, expected):
    headers = httpx.Headers() if raw is None else httpx.Headers({"Retry-After": raw})
    assert retry_after_seconds(headers) == expected


def test_utc_now_is_aware_and_in_utc():
    """fetched_at takes this value in a real run; the other tests pass their
    own now. asyncpg stores a naive datetime as the machine's local time, so
    datetime.utcnow() would land four hours early on a UTC+4 machine and be
    right on a UTC server, with no error on either."""
    assert _utc_now().utcoffset() == timedelta(0)


# ============================================================================
# Fetcher.get
# ============================================================================

def _fetcher_for(*handlers) -> tuple[Fetcher, FakeTime]:
    """A Fetcher whose requests follow the script, whose gate runs on fake
    time and whose fetched_at is fixed."""
    fake_time = FakeTime()
    client = create_client(transport=httpx.MockTransport(ScriptedArxiv(*handlers)))
    gate = PoliteGate(MIN_INTERVAL_SECONDS, clock=fake_time.clock, sleep=fake_time.sleep)
    return Fetcher(client, gate, now=lambda: FETCHED_AT), fake_time


async def test_get_waits_its_turn_before_every_request():
    """Two requests that succeed at once: the second waits arXiv's three seconds."""
    fetcher, fake_time = _fetcher_for(responding(200, content=BODY), responding(200, content=BODY))

    await fetcher.get(URL)
    await fetcher.get(NEXT_URL)

    assert fake_time.waits == pytest.approx([3.0])


@pytest.mark.parametrize(
    ("status_code", "headers", "expected_action"),
    [
        (200, None, Action.STORE_CONTENT),
        (404, {"Retry-After": "60"}, Action.STORE_NOT_AVAILABLE),
    ],
    ids=["200-stores-the-content", "404-stores-not-available"],
)
async def test_an_answer_that_settles_the_unit_is_returned_at_once(
    status_code, headers, expected_action
):
    """The versioned URL is the one requested, and one request settles it:
    the script holds a single answer. A 404 is an answer, not a failure,
    whatever Retry-After it carries."""
    fetcher, _ = _fetcher_for(responding(status_code, content=BODY, headers=headers))

    action, response = await fetcher.get(URL)

    assert action is expected_action
    assert response.status_code == status_code
    assert str(response.request.url) == URL


@pytest.mark.parametrize(
    ("status_code", "retry_after"),
    [
        (403, 60.0),
        (503, PAST_THE_CAP),
    ],
    ids=["403-refuses-the-run", "retry-after-past-the-cap"],
)
async def test_the_run_stops_and_says_why(status_code, retry_after):
    """A 403 stops the run whatever it asks. A wait longer than the cap stops
    it too, which get can only know by handing the Retry-After to the policy.
    The message becomes the run summary's reason for stopping."""
    fetcher, _ = _fetcher_for(
        responding(status_code, headers={"Retry-After": str(retry_after)})
    )

    with pytest.raises(RunStopped) as stopped:
        await fetcher.get(URL)

    assert str(stopped.value) == f"{URL}: HTTP {status_code}, Retry-After {retry_after}"


async def test_an_unexpected_status_skips_the_unit_with_one_warning(caplog):
    """Skipped at once, not retried, and the warning names the status."""
    fetcher, _ = _fetcher_for(responding(415))

    with caplog.at_level(logging.WARNING, logger="indexing.acquisition_fetcher"):
        action, response = await fetcher.get(URL)

    assert action is Action.SKIP_UNIT
    assert response.status_code == 415
    assert [record.getMessage() for record in caplog.records] == [
        f"{URL}: unexpected HTTP 415; skipped"
    ]
    assert caplog.records[0].levelno == logging.WARNING


async def test_a_unit_that_keeps_failing_is_given_up_after_the_backoffs():
    """Every attempt fails before an answer: each retry waits the policy's
    backoff, and after the last attempt the unit is left for the next run."""
    failures = [raising(httpx.ConnectTimeout)] * MAX_ATTEMPTS
    fetcher, fake_time = _fetcher_for(*failures)

    action, response = await fetcher.get(URL)

    assert action is Action.SKIP_UNIT
    assert response is None
    assert fake_time.waits == pytest.approx(
        [retry_delay(attempt, None) for attempt in range(1, MAX_ATTEMPTS)]
    )


async def test_each_failed_attempt_leaves_a_warning(caplog):
    """A unit given up leaves no error behind, so these warnings are the only
    trace of what happened to it."""
    failures = [raising(httpx.ConnectTimeout)] * MAX_ATTEMPTS
    fetcher, _ = _fetcher_for(*failures)

    with caplog.at_level(logging.WARNING, logger="indexing.acquisition_fetcher"):
        await fetcher.get(URL)

    retrying = [
        f"{URL}: ConnectTimeout on attempt {attempt}; "
        f"retrying in {retry_delay(attempt, None):.1f}s"
        for attempt in range(1, MAX_ATTEMPTS)
    ]
    given_up = f"{URL}: ConnectTimeout on attempt {MAX_ATTEMPTS}; left for the next run"
    assert [record.getMessage() for record in caplog.records] == [*retrying, given_up]
    assert all(record.levelno == logging.WARNING for record in caplog.records)


@pytest.mark.parametrize(
    ("first_failure", "second_failure", "expected_waits"),
    [
        (
            responding(429, headers={"Retry-After": "17"}),
            responding(429, headers={"Retry-After": "65"}),
            [17.0, 65.0],
        ),
        (
            raising(httpx.ConnectTimeout),
            responding(429, headers={"Retry-After": "60"}),
            [retry_delay(1, None), 60.0],
        ),
    ],
    ids=["on-every-answer", "after-a-backoff"],
)
async def test_a_retry_waits_for_the_retry_after_the_host_sent(
    first_failure, second_failure, expected_waits
):
    """Each Retry-After replaces the backoff for the attempt right after it,
    and the response returned is the one that settled the unit. Two failures
    come before the answer, so the script needs at least three attempts."""
    fetcher, fake_time = _fetcher_for(first_failure, second_failure, responding(200, content=BODY))

    action, response = await fetcher.get(URL)

    assert action is Action.STORE_CONTENT
    assert response.status_code == 200
    assert fake_time.waits == pytest.approx(expected_waits)


@pytest.mark.parametrize(
    ("failures", "expected_wait"),
    [
        (
            [raising(httpx.ConnectTimeout)] * (MAX_ATTEMPTS - 1)
            + [responding(503, headers={"Retry-After": "28"})],
            28.0,
        ),
        (
            [responding(429, headers={"Retry-After": "11"})]
            + [raising(httpx.ConnectTimeout)] * (MAX_ATTEMPTS - 1),
            3.0,
        ),
    ],
    ids=["last-answer-sent-one", "last-failure-sent-none"],
)
async def test_a_given_up_unit_holds_the_next_request_only_for_its_last_retry_after(
    failures, expected_wait
):
    """Retry-After is about the host, so it still holds back the next unit
    after this one is given up. A Retry-After from an earlier attempt does
    not: then the next request waits only arXiv's interval."""
    fetcher, fake_time = _fetcher_for(*failures, responding(200, content=BODY))

    action, _ = await fetcher.get(URL)
    assert action is Action.SKIP_UNIT

    waits_before = len(fake_time.waits)
    action, _ = await fetcher.get(NEXT_URL)

    assert action is Action.STORE_CONTENT
    assert fake_time.waits[waits_before:] == pytest.approx([expected_wait])


# ============================================================================
# Fetcher.fetch_snapshot
# ============================================================================

UNIT = Unit("9999.00001", 2, "pdf")
PDF = b"synthetic pdf bytes"
PDF_HEADERS = {
    "content-type": "application/pdf",
    "etag": '"synthetic-etag"',
    "last-modified": "Mon, 24 Aug 2026 19:40:00 GMT",
}
# How a server answers a 200 without a body. httpx leaves Content-Length out
# of a mock response that has no content, so it is written here: otherwise a
# check that read the header instead of the body would pass unseen.
EMPTY_200 = {"content-length": "0"}
STORED_PDF = {
    "outcome": SnapshotOutcome.OK,
    "status_code": 200,
    "content_type": "application/pdf",
    "etag": '"synthetic-etag"',
    "last_modified": "Mon, 24 Aug 2026 19:40:00 GMT",
    "content": PDF,
    "content_sha256": hashlib.sha256(PDF).hexdigest(),
}


def _row(**fields) -> dict:
    """The row for UNIT as fetch_snapshot builds it, with the given fields."""
    return {
        "arxiv_id": "9999.00001",
        "version": 2,
        "format": "pdf",
        "requested_url": URL,
        "final_url": URL,
        "fetched_at": FETCHED_AT,
        **fields,
    }


@pytest.mark.parametrize(
    ("answers", "expected_row"),
    [
        (
            [responding(200, content=PDF, headers=PDF_HEADERS)],
            _row(**STORED_PDF),
        ),
        (
            [
                responding(200, content=b"", headers=EMPTY_200),
                responding(200, content=PDF, headers=PDF_HEADERS),
            ],
            _row(**STORED_PDF),
        ),
        (
            [responding(200, content=b"", headers=EMPTY_200)] * MAX_ATTEMPTS,
            None,
        ),
        (
            [responding(404, headers={"Retry-After": "0"})],
            _row(
                outcome=SnapshotOutcome.NOT_AVAILABLE,
                status_code=404,
                content_type=None,
                etag=None,
                last_modified=None,
                content=None,
                content_sha256=None,
            ),
        ),
        (
            [raising(httpx.ConnectTimeout)] * MAX_ATTEMPTS,
            None,
        ),
    ],
    ids=[
        "200-stores-the-content",
        "200-without-a-body-is-asked-again",
        "200-without-a-body-every-time-stores-nothing",
        "404-stores-that-there-is-none",
        "no-answer-stores-nothing",
    ],
)
async def test_fetch_snapshot_records_what_arxiv_answered(answers, expected_row):
    """The content with where and when it came from; for a 404, that there is
    none, so the unit is not asked for again; with no answer, no row at all,
    so the next run asks again. A 200 without a body is no answer: only an
    answer with one is stored, and the script holds exactly the requests
    each case may make."""
    fetcher, _ = _fetcher_for(*answers)

    assert await fetcher.fetch_snapshot(UNIT) == expected_row


async def test_a_200_without_a_body_is_named_in_the_warning(caplog):
    """skipped_units shows that a unit was left behind, not why: the warning
    is the only trace, and a bare "HTTP 200" would read as a success."""
    fetcher, _ = _fetcher_for(*[responding(200, content=b"", headers=EMPTY_200)] * MAX_ATTEMPTS)

    with caplog.at_level(logging.WARNING, logger="indexing.acquisition_fetcher"):
        await fetcher.fetch_snapshot(UNIT)

    given_up = (
        f"{URL}: HTTP 200 with an empty body on attempt {MAX_ATTEMPTS}; left for the next run"
    )
    assert caplog.records[-1].getMessage() == given_up


async def test_the_e_print_redirect_is_followed_and_both_addresses_are_kept():
    """arXiv answers the e-print address with a redirect to /src/. The row keeps
    the address asked for, the one that answered, and the latter's content."""
    fetcher, _ = _fetcher_for(
        responding(301, headers={"Location": "/src/9999.00001v2"}),
        responding(200, content=b"synthetic tarball"),
    )

    row = await fetcher.fetch_snapshot(Unit("9999.00001", 2, "source"))

    assert row["requested_url"] == "https://export.arxiv.org/e-print/9999.00001v2"
    assert row["final_url"] == "https://export.arxiv.org/src/9999.00001v2"
    assert row["content"] == b"synthetic tarball"


# ============================================================================
# Fetcher.fetch_entries
# ============================================================================

async def test_fetch_entries_asks_for_exactly_its_ids_and_as_many_results():
    """Without max_results the API answers ten entries, so a hundred ids would
    come back with ninety reported unresolved and no error anywhere."""
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=api_feed())

    fetcher, _ = _fetcher_for(answer)
    await fetcher.fetch_entries(["9999.00001", "9999.00002"])

    assert sent[0].url.params["id_list"] == "9999.00001,9999.00002"
    assert sent[0].url.params["max_results"] == "2"


async def test_fetch_entries_returns_only_the_ids_it_asked_for():
    """Every entry returned is written to articles, so one the request did not
    name must not come back. Each carries the version its id names, which is
    what pins the article."""
    fetcher, _ = _fetcher_for(
        responding(200, content=api_feed(api_entry("9999.00001", 2), api_entry("9999.00099", 1)))
    )

    entries = await fetcher.fetch_entries(["9999.00001"])

    assert [(entry["arxiv_id"], entry["version"]) for entry in entries] == [("9999.00001", 2)]


async def test_an_unreadable_entry_is_skipped_and_the_rest_returned(caplog):
    """The unreadable entry comes first, so a loop that stopped at it would
    lose the second."""
    fetcher, _ = _fetcher_for(
        responding(200, content=api_feed(
            api_entry("9999.00001", 2, readable=False), api_entry("9999.00002", 1)
        ))
    )

    with caplog.at_level(logging.WARNING, logger="indexing.acquisition_fetcher"):
        entries = await fetcher.fetch_entries(["9999.00001", "9999.00002"])

    assert [entry["arxiv_id"] for entry in entries] == ["9999.00002"]
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.WARNING
    assert caplog.records[0].getMessage().startswith("Unreadable API entry skipped: ")


async def test_an_unanswered_api_request_is_skipped_with_a_warning(caplog):
    """Its ids stay without a version, so the next run asks for them again."""
    fetcher, _ = _fetcher_for(*[raising(httpx.ConnectTimeout)] * MAX_ATTEMPTS)

    with caplog.at_level(logging.WARNING, logger="indexing.acquisition_fetcher"):
        entries = await fetcher.fetch_entries(["9999.00001", "9999.00002"])

    assert entries == []
    assert caplog.records[-1].getMessage() == "API request for 2 ids was not answered; skipped"


# ============================================================================
# fetch_snapshot and fetch_entries
# ============================================================================

@pytest.mark.parametrize(
    "call",
    [
        lambda fetcher: fetcher.fetch_snapshot(UNIT),
        lambda fetcher: fetcher.fetch_entries(["9999.00001"]),
    ],
    ids=["fetch_snapshot", "fetch_entries"],
)
async def test_neither_call_swallows_a_stopped_run(call):
    """A refused run must stop. A call that caught RunStopped would let the
    next unit or batch ask a host that has just refused us."""
    fetcher, _ = _fetcher_for(responding(403))

    with pytest.raises(RunStopped):
        await call(fetcher)
