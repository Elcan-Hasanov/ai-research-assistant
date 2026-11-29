"""What the offline acquisition tests assume about arXiv, checked against arXiv.

The scripted arXiv of the other acquisition tests answers as arXiv answered
when they were written. These tests ask the real one, through the real client,
the real gate and our own calls, so a change on arXiv's side shows up here
rather than as wrong rows in a run. Five requests, about fifteen seconds;
skipped unless --live is given.

The articles are ones whose answers were observed in the probes. Version
numbers are lower bounds, since arXiv may publish new versions; a version
that exists never goes away.
"""

import pytest

from indexing.acquisition_fetcher import (
    MIN_INTERVAL_SECONDS,
    Fetcher,
    PoliteGate,
    SnapshotOutcome,
    create_client,
)
from indexing.acquisition_policy import Unit

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def gate() -> PoliteGate:
    """One gate for the whole module, so requests stay three seconds apart
    across tests, not only within one. It holds no event loop, so it can
    outlive each test's."""
    return PoliteGate(MIN_INTERVAL_SECONDS)


@pytest.fixture
async def fetcher(gate):
    """A Fetcher over the client a run uses. The client is tied to its test's
    event loop, so each test opens its own."""
    async with create_client() as client:
        yield Fetcher(client, gate)


async def test_the_api_names_the_latest_version_of_each_id_as_vn(fetcher):
    """Asked about ids without a version, the API answers each with its latest
    version, written as vN after the id, which parse_entry reads as an int. A
    new id scheme, a dropped suffix or a different one would leave the version
    unread here."""
    entries = await fetcher.fetch_entries(["1706.03762", "2608.01247"])

    versions = {entry["arxiv_id"]: entry["version"] for entry in entries}
    assert set(versions) == {"1706.03762", "2608.01247"}
    assert all(isinstance(version, int) for version in versions.values())
    assert versions["1706.03762"] >= 7
    assert versions["2608.01247"] >= 1


async def test_the_html_of_a_version_is_served_at_its_address(fetcher):
    """The page comes straight from the versioned address, as an HTML page.
    Another HTML page, such as one asking whether we are a robot, would pass
    too: telling them apart needs the page's structure, which extracting its
    text will know."""
    row = await fetcher.fetch_snapshot(Unit("2608.01247", 1, "html"))

    assert row["outcome"] is SnapshotOutcome.OK
    assert row["status_code"] == 200
    assert row["final_url"] == row["requested_url"]
    assert row["content_type"].startswith("text/html")


async def test_the_pdf_of_a_version_is_a_pdf(fetcher):
    """Content-Type is arXiv's label for the body; the first bytes are the
    file's own signature. A 200 page standing in for the PDF fails both."""
    row = await fetcher.fetch_snapshot(Unit("2607.21861", 1, "pdf"))

    assert row["outcome"] is SnapshotOutcome.OK
    assert row["status_code"] == 200
    assert row["content_type"] == "application/pdf"
    assert row["content"].startswith(b"%PDF-")


async def test_the_e_print_of_a_version_redirects_to_the_same_version(fetcher):
    """The e-print address answers with a redirect to /src/, and the source
    must be the requested version's. The probes saw only the redirect of an
    address without a version, which drops nothing; a redirect that dropped
    the version would serve the latest one, and a resumed run would store
    v3's source as v2's. The gzip signature shows the body is the archive."""
    row = await fetcher.fetch_snapshot(Unit("2607.21861", 1, "source"))

    assert row["requested_url"] == "https://export.arxiv.org/e-print/2607.21861v1"
    assert row["final_url"] == "https://export.arxiv.org/src/2607.21861v1"
    assert row["outcome"] is SnapshotOutcome.OK
    assert row["content_type"] == "application/gzip"
    assert row["content"].startswith(b"\x1f\x8b")


async def test_a_version_that_does_not_exist_is_a_404(fetcher):
    """Asked on the same path that served v1's page, so the 404 cannot come
    from a broken path. Not redirected to a version that exists: that would
    store another version's content under this one."""
    row = await fetcher.fetch_snapshot(Unit("2608.01247", 99, "html"))

    assert row["outcome"] is SnapshotOutcome.NOT_AVAILABLE
    assert row["status_code"] == 404
    assert row["final_url"] == row["requested_url"]
    assert row["content"] is None
    assert row["content_sha256"] is None
