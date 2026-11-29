import re
from datetime import datetime
from typing import Any
import requests
from bs4 import BeautifulSoup, Tag


class ArxivClient:

    def fetch_raw_data(self, url: str) -> BeautifulSoup:
        response = requests.get(url, timeout=10)
        response.raise_for_status()
        return BeautifulSoup(response.text, "lxml-xml")

    def parse_entry(self, entry: Tag) -> dict[str, Any]:
        title = entry.find("title").text.strip()
        summary = entry.find("summary").text.strip()

        published_raw = entry.find("published").text
        published_at = datetime.fromisoformat(
            published_raw.replace("Z", "+00:00")
        )

        authors_list = [
            author.find("name").text for author in entry.find_all("author")
        ]
        authors_str = ", ".join(authors_list)

        categories_list = [
            cat.get("term") for cat in entry.find_all("category")
        ]

        # The entry's id names a version, as in .../abs/2608.01247v1. The id
        # is stored without it; the version is kept beside it, or None when
        # the suffix is missing.
        arxiv_id_raw = entry.find("id").text
        id_with_prefix = arxiv_id_raw.split("abs/")[-1]
        version_suffix = re.search(r"v(\d+)$", id_with_prefix)
        if version_suffix is None:
            clean_id, version = id_with_prefix, None
        else:
            clean_id = id_with_prefix[: version_suffix.start()]
            version = int(version_suffix.group(1))

        return {
            "arxiv_id": clean_id,
            "version": version,
            "title": title,
            "summary": summary,
            "authors": authors_str,
            "categories": categories_list,
            "published_at": published_at,
        }
