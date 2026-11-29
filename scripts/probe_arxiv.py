"""One-shot discovery probe for arXiv's content endpoints.

This is NOT a measurement script: no decision rule is written here and no
threshold is derived from its output. It sends sixteen requests, saves
nothing, and prints what came back, so that questions the documentation
leaves open are answered by observation: which host serves which format, what
an address without a version resolves to, what "no HTML for this article"
looks like, and which response headers describe the content.

The requests are sent one at a time, spaced as each host asks (see DELAYS),
and carry a User-Agent that says who is asking. A host that answers 403 or
429 gets no further request.

Run from the repository root (about two minutes):
    python -m scripts.probe_arxiv

BEFORE RUNNING: write down your prediction for every marker below.

    P1  Which version does the API report as the latest for each of the three
        target articles, and do their `updated` and `published` dates differ?
    P2  What does the same /html/<id> address return on export.arxiv.org and
        on arxiv.org (status, redirects)?
    P3  Is the body behind the address without a version byte-for-byte the
        body behind the latest version's own address? If not, why might the
        two differ?
    P4  For an article that has no HTML, what do the status and the body of
        /html/<id> look like?
    P5  Which headers describe the content of a PDF and of a source file
        (type, size, ETag, Last-Modified)? Which of the two is larger?
    P6  How many of the three target articles have an HTML version?
"""

import hashlib
import re
import sys
import time
from urllib.parse import urlsplit

import requests

API_URL = "http://export.arxiv.org/api/query"  # as scripts/ingest_arxiv.py calls it
EXPORT = "https://export.arxiv.org"  # the site arXiv sets aside for programs
MAIN = "https://arxiv.org"  # the site for human readers

# Seconds to wait before each request, by host. Three seconds is the limit
# arXiv's API terms set for its legacy APIs; fifteen is the Crawl-delay that
# arxiv.org's robots.txt sets for robots it does not name.
DELAYS = {"export.arxiv.org": 3.0, "arxiv.org": 15.0}

# Says who is asking and where to find them: a client that cannot be
# identified can only be blocked, never contacted.
USER_AGENT = (
    "ai-research-assistant-probe/1.0 "
    "(+https://github.com/Elcan-Hasanov/ai-research-assistant)"
)

# (connect, read), in seconds.
TIMEOUT = (5.0, 30.0)

# The known-item targets of the retrieval evaluation, copied from
# KNOWN_TARGETS in scripts/compare_retrieval.py. This is a probe: nothing is
# scored against them here.
TARGETS = ["2608.01247", "2607.21861", "2608.04286"]

# Submitted in 2017, years before arXiv began producing HTML.
CONTROL = "1706.03762"

SHOWN_HEADERS = (
    "content-type",
    "content-length",
    "content-encoding",
    "etag",
    "last-modified",
    "content-disposition",
    "retry-after",
)
# A host that answers with one of these is telling this client to stop.
REFUSALS = (403, 429)
SEPARATOR = "=" * 70


class Probe:
    """Sends the requests one at a time and keeps count of them."""

    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.planned = 0
        self.sent = 0
        self.refused_hosts: set[str] = set()

    def request(self, method: str, url: str) -> requests.Response | None:
        """Wait as the host asks, send one request and print what came back."""
        self.planned += 1
        host = urlsplit(url).hostname
        print(f"\n  {method} {url}")
        if host in self.refused_hosts:
            _line("skipped", "this host refused an earlier request")
            return None

        time.sleep(DELAYS[host])
        self.sent += 1
        try:
            response = self.session.request(
                method, url, timeout=TIMEOUT, allow_redirects=True
            )
        except requests.exceptions.RequestException as exc:
            # Only the type: the message can run to several lines.
            _line("failed", type(exc).__name__)
            return None

        if response.status_code in REFUSALS:
            self.refused_hosts.add(host)
        describe(response, with_body=(method == "GET"))
        return response


def _line(label: str, value: object) -> None:
    print(f"    {label:<19}: {value}")


def describe(response: requests.Response, *, with_body: bool) -> None:
    """Print the redirects, the status and the headers that describe the content."""
    for hop in response.history:
        _line("redirect", f"{hop.status_code} -> {hop.headers.get('location')}")
    _line("status", response.status_code)
    if response.history:
        _line("final url", response.url)
    for name in SHOWN_HEADERS:
        if name in response.headers:
            _line(name, response.headers[name])
    # Named rather than left out: a header that did not come is a finding too.
    absent = [name for name in SHOWN_HEADERS if name not in response.headers]
    _line("absent headers", ", ".join(absent) or "-")
    if with_body:
        # .content is the body after any transfer compression is undone, so
        # its length can differ from the content-length header.
        _line("body bytes", len(response.content))
        _line("body sha256", digest(response) or "-")


def describe_html(response: requests.Response | None) -> None:
    """Print what an HTML body says about itself: title, base address, converter."""
    if response is None:
        return
    text = response.content.decode("utf-8", errors="replace")
    for label, pattern in (
        ("title", r"<title[^>]*>(.*?)</title>"),
        ("base href", r"<base[^>]*href=\"([^\"]*)\""),
        ("generator", r"<!--\s*(Generated[^>]*?LaTeXML[^>]*?)-->"),
    ):
        match = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
        _line(label, " ".join(match.group(1).split())[:100] if match else "-")
    if response.status_code != 200:
        _line("body starts", " ".join(text.split())[:160])


def digest(response: requests.Response | None) -> str | None:
    """A short hash of a successful response's body, or None."""
    if response is None or response.status_code != 200:
        return None
    return hashlib.sha256(response.content).hexdigest()[:16]


def same_body(first: requests.Response | None, second: requests.Response | None) -> str:
    """Whether two successful responses carried the same bytes."""
    if digest(first) is None or digest(second) is None:
        return "n/a"
    return str(digest(first) == digest(second))


def status_of(response: requests.Response | None) -> str:
    return "-" if response is None else str(response.status_code)


def _tag(entry: str, tag: str) -> str:
    found = re.search(rf"<{tag}>(.*?)</{tag}>", entry, re.DOTALL)
    return found.group(1).strip() if found else "-"


def read_versions(feed: requests.Response | None) -> dict[str, int]:
    """The latest version the API reports for each article, printed as it is read."""
    versions: dict[str, int] = {}
    if feed is None or feed.status_code != 200:
        return versions
    for entry in re.findall(r"<entry>(.*?)</entry>", feed.text, re.DOTALL):
        # The version is read from the first abstract-page address in the
        # entry, whether that is its <id> or one of its <link> elements.
        found = re.search(r"arxiv\.org/abs/([^\"<\s]+?)v(\d+)[\"<\s]", entry)
        if found is None:
            print("    an entry without a versioned abstract address:")
            print("      " + " ".join(entry.split())[:200])
            continue
        arxiv_id, version = found.group(1), int(found.group(2))
        versions[arxiv_id] = version
        print(
            f"    {arxiv_id:<12} latest=v{version}  "
            f"published={_tag(entry, 'published')}  updated={_tag(entry, 'updated')}"
        )
    return versions


def main() -> int:
    # A title or a header can hold characters the console cannot print;
    # they are shown as escapes instead of stopping the probe.
    sys.stdout.reconfigure(errors="backslashreplace")
    probe = Probe()

    print("\n" + SEPARATOR)
    print("API - LATEST VERSIONS   P1")
    print(SEPARATOR)
    id_list = ",".join(TARGETS + [CONTROL])
    versions = read_versions(probe.request("GET", f"{API_URL}?id_list={id_list}"))

    rows = []
    for index, arxiv_id in enumerate(TARGETS):
        print("\n" + SEPARATOR)
        print(f"TARGET {arxiv_id}   P2 P3 P5 P6")
        print(SEPARATOR)

        on_export = probe.request("GET", f"{EXPORT}/html/{arxiv_id}")
        describe_html(on_export)
        on_main = probe.request("GET", f"{MAIN}/html/{arxiv_id}")
        describe_html(on_main)

        if index == 0:
            # One comparison is enough to see what an address without a
            # version resolves to. If the API call failed, v1 is the guess.
            latest = versions.get(arxiv_id, 1)
            pinned = probe.request("GET", f"{MAIN}/html/{arxiv_id}v{latest}")
            describe_html(pinned)
            print(f"\n  same body, no version vs v{latest}   : {same_body(on_main, pinned)}")
            print(f"  same body, export vs arxiv.org  : {same_body(on_export, on_main)}")

        pdf = probe.request("HEAD", f"{EXPORT}/pdf/{arxiv_id}")
        source = probe.request("HEAD", f"{EXPORT}/e-print/{arxiv_id}")
        rows.append(
            (
                arxiv_id,
                f"v{versions[arxiv_id]}" if arxiv_id in versions else "-",
                status_of(on_export),
                status_of(on_main),
                status_of(pdf),
                status_of(source),
            )
        )

    print("\n" + SEPARATOR)
    print(f"CONTROL {CONTROL} - an article from before HTML   P4")
    print(SEPARATOR)
    describe_html(probe.request("GET", f"{EXPORT}/html/{CONTROL}"))
    describe_html(probe.request("GET", f"{MAIN}/html/{CONTROL}"))

    print("\n" + SEPARATOR)
    print("SUMMARY - final status per address")
    print(SEPARATOR)
    header = ("article", "latest", "html export", "html arxiv.org", "pdf", "e-print")
    for row in (header, *rows):
        print("  " + "".join(f"{cell:<16}" for cell in row))

    print(f"\nprobe finished: {probe.planned} planned, {probe.sent} sent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
