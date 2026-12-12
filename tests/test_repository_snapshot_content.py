import pytest

from tests.factories import STORED_CONTENT, insert_article, insert_snapshot

pytestmark = pytest.mark.db

ARTICLE = "2601.00001"


@pytest.fixture
async def stored(db_conn):
    """Version 2 of one article: its HTML stored, its PDF not available on arXiv."""
    await insert_article(db_conn, ARTICLE, "A title", version=2)
    await insert_snapshot(db_conn, ARTICLE, 2, "html")
    await insert_snapshot(db_conn, ARTICLE, 2, "pdf", outcome="not_available")


async def test_fetch_snapshot_content_returns_the_stored_bytes(stored, repository):
    assert await repository.fetch_snapshot_content(ARTICLE, 2, "html") == STORED_CONTENT


async def test_fetch_snapshot_content_gives_none_when_arxiv_has_none(stored, repository):
    assert await repository.fetch_snapshot_content(ARTICLE, 2, "pdf") is None


@pytest.mark.parametrize(
    ("version", "format"),
    [(1, "html"), (2, "source")],
    ids=["another-version", "another-format"],
)
async def test_fetch_snapshot_content_refuses_a_unit_without_a_row(
    stored, repository, version, format
):
    with pytest.raises(LookupError):
        await repository.fetch_snapshot_content(ARTICLE, version, format)
