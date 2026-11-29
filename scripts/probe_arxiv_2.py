"""Second discovery probe for arXiv's content endpoints.

Like scripts/probe_arxiv.py, this is NOT a measurement script: no decision
rule is written here and no threshold is derived from its output. It sends
seventeen requests, saves nothing, and prints what came back, to answer four
questions the first probe left open:

    P7   An article with seven versions: which version do the addresses
         without a version (PDF, source, HTML) resolve to, and does its first
         version have HTML?
    P8   Addresses with no content behind them: the HTML of a version
         uploaded without TeX source, the PDF of a version whose PDF page says
         it is unavailable, and a version that does not exist. What status and
         body does each return, and can the three be told apart?
    P9   The same stored document (same ETag) came back with different bytes
         from different addresses. Does one address return the same bytes
         twice, and where in the body do the differences sit?
    P10  Does the server answer a conditional request (If-None-Match) with
         304, also when the ETag came without quotes?

Same rules as the first probe: one request at a time, three seconds apart on
export.arxiv.org and fifteen on arxiv.org, a User-Agent that says who is
asking, and no further request to a host that answered 403 or 429.

Run from the repository root (about a minute):
    python -m scripts.probe_arxiv_2

BEFORE RUNNING: write down your prediction for P7-P10.
"""

import difflib
import hashlib
import re
import sys
import time
from urllib.parse import urlsplit

import requests

API_URL = "https://export.arxiv.org/api/query"
EXPORT = "https://export.arxiv.org"  # the site arXiv sets aside for programs
MAIN = "https://arxiv.org"  # the site for human readers

# Seconds to wait before each request, by host; the same values and reasons
# as in scripts/probe_arxiv.py.
DELAYS = {"export.arxiv.org": 3.0, "arxiv.org": 15.0}

USER_AGENT = (
    "ai-research-assistant-probe/1.0 "
    "(+https://github.com/Elcan-Hasanov/ai-research-assistant)"
)

# (connect, read), in seconds.
TIMEOUT = (5.0, 30.0)

# The first probe's control: submitted in 2017, seven versions since.
MANY_VERSIONS = "1706.03762"
# A version uploaded without TeX source: arXiv's pages under its HTML address
# say the author provided no source to generate HTML.
PDF_ONLY = ("2405.20584", 2)
# A version whose PDF page says the PDF is unavailable.
NO_PDF = ("1802.04140", 2)
# The known-item target whose bodies differed in the first probe. The API
# reports v1 as its latest version, so v9 does not exist.
TARGET = "2608.01247"
MISSING_VERSION = 9
# The known-item target whose PDF ETag came without quotes in the first probe.
UNQUOTED = "2607.21861"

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
# How many differing regions to print per comparison.
MAX_REGIONS = 6


class Probe:
    """Sends the requests one at a time and keeps count of them."""

    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.planned = 0
        self.sent = 0
        self.refused_hosts: set[str] = set()

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        read_body: bool = True,
    ) -> requests.Response | None:
        """Wait as the host asks, send one request and print what came back.

        With read_body=False the body of a GET is not downloaded: only the
        status and the headers are read.
        """
        self.planned += 1
        host = urlsplit(url).hostname
        print(f"\n  {method} {url}")
        for name, value in (headers or {}).items():
            _line(f"sent {name.lower()}", value)
        if host in self.refused_hosts:
            _line("skipped", "this host refused an earlier request")
            return None

        time.sleep(DELAYS[host])
        self.sent += 1
        try:
            response = self.session.request(
                method,
                url,
                headers=headers,
                timeout=TIMEOUT,
                allow_redirects=True,
                stream=not read_body,
            )
        except requests.exceptions.RequestException as exc:
            # Only the type: the message can run to several lines.
            _line("failed", type(exc).__name__)
            return None

        if response.status_code in REFUSALS:
            self.refused_hosts.add(host)
        describe(response, with_body=(method == "GET" and read_body))
        if not read_body:
            response.close()
        return response

    def skip(self, method: str, url: str, reason: str) -> None:
        """Count a planned request that cannot be sent, and say why."""
        self.planned += 1
        print(f"\n  {method} {url}")
        _line("skipped", reason)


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


def describe_page(response: requests.Response | None) -> None:
    """Print what a body says about itself: title and converter, or how it starts."""
    if response is None or not response.content:
        return
    if not response.headers.get("content-type", "").startswith("text/"):
        _line("body starts", repr(response.content[:8]))
        return
    text = response.content.decode("utf-8", errors="replace")
    title = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
    generator = re.search(
        r"<!--\s*(Generated[^>]*?LaTeXML[^>]*?)-->", text, re.IGNORECASE | re.DOTALL
    )
    _line("title", " ".join(title.group(1).split())[:100] if title else "-")
    _line("generator", " ".join(generator.group(1).split())[:100] if generator else "-")
    if response.status_code != 200 or generator is None:
        # Tags removed: what a reader of this page would see first.
        visible = " ".join(re.sub(r"<[^>]+>", " ", text).split())
        _line("text starts", visible[:200])


def digest(response: requests.Response | None) -> str | None:
    """A short hash of a successful response's body, or None."""
    if response is None or response.status_code != 200:
        return None
    return hashlib.sha256(response.content).hexdigest()[:16]


def header(response: requests.Response | None, name: str) -> str | None:
    return None if response is None else response.headers.get(name)


def same_etag(
    label: str, first: requests.Response | None, second: requests.Response | None
) -> None:
    """Whether two responses named the same stored file."""
    left, right = header(first, "etag"), header(second, "etag")
    if first is None or second is None:
        verdict = "n/a (a request got no response)"
    elif left is None or right is None:
        verdict = "n/a (a response came without an ETag)"
    else:
        verdict = str(left == right)
    print(f"  same ETag, {label:<28}: {verdict}")


def _clip(text: str, width: int = 200) -> str:
    if len(text) <= width:
        return text
    half = width // 2
    return f"{text[:half]} [...] {text[-half:]}"


def _window(old: str, new: str, context: int = 40) -> tuple[str, str]:
    """The part of two strings where they differ, with some context on each side."""
    limit = min(len(old), len(new))
    start = 0
    while start < limit and old[start] == new[start]:
        start += 1
    end = 0
    while end < limit - start and old[-1 - end] == new[-1 - end]:
        end += 1
    low = max(0, start - context)
    return (
        _clip(old[low : len(old) - end + context]),
        _clip(new[low : len(new) - end + context]),
    )


def _visible(text: str) -> str:
    """Line breaks written out as \\r and \\n, so a region fits on one printed line."""
    return text.replace("\r", "\\r").replace("\n", "\\n")


def _span(start: int, stop: int) -> str:
    """A 0-based half-open line range, written 1-based for a reader."""
    if start == stop:
        return f"none (after line {start})"
    return f"{start + 1}-{stop}"


def show_difference(
    label: str, first: requests.Response | None, second: requests.Response | None
) -> None:
    """Print where two successful bodies differ, region by region."""
    print(f"\n  bodies, {label}")
    if digest(first) is None or digest(second) is None:
        _line("compared", "n/a (a request failed or did not return 200)")
        return
    if digest(first) == digest(second):
        _line("compared", "identical bytes")
        return
    # Line endings are kept, so bodies that differ only in them still differ here.
    old = first.content.decode("utf-8", errors="replace").splitlines(keepends=True)
    new = second.content.decode("utf-8", errors="replace").splitlines(keepends=True)
    regions = [
        opcode
        for opcode in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
        if opcode[0] != "equal"
    ]
    size_change = len(second.content) - len(first.content)
    _line(
        "compared",
        f"{len(regions)} differing region(s); bytes {len(first.content)} vs "
        f"{len(second.content)} ({size_change:+d})",
    )
    for number, (_, i1, i2, j1, j2) in enumerate(regions[:MAX_REGIONS], start=1):
        first_part, second_part = _window(
            _visible("".join(old[i1:i2])), _visible("".join(new[j1:j2]))
        )
        print(f"    region {number}: lines {_span(i1, i2)} vs {_span(j1, j2)}")
        print(f"      first : {first_part}")
        print(f"      second: {second_part}")
    if len(regions) > MAX_REGIONS:
        print(f"    ... {len(regions) - MAX_REGIONS} more region(s) not shown")


def _tag(entry: str, pattern: str) -> str:
    found = re.search(pattern, entry, re.DOTALL)
    return " ".join(found.group(1).split())[:100] if found else "-"


def read_entries(feed: requests.Response | None) -> dict[str, int]:
    """The latest version the API reports for each article, printed as it is read."""
    versions: dict[str, int] = {}
    if feed is None or feed.status_code != 200:
        return versions
    for entry in re.findall(r"<entry>(.*?)</entry>", feed.text, re.DOTALL):
        found = re.search(r"arxiv\.org/abs/([^\"<\s]+?)v(\d+)[\"<\s]", entry)
        if found is None:
            print("    an entry without a versioned abstract address:")
            print("      " + " ".join(entry.split())[:200])
            continue
        arxiv_id, version = found.group(1), int(found.group(2))
        versions[arxiv_id] = version
        print(
            f"    {arxiv_id:<12} latest=v{version}  "
            f"published={_tag(entry, r'<published>(.*?)</published>')}  "
            f"updated={_tag(entry, r'<updated>(.*?)</updated>')}"
        )
        print(f"    {'':<12} comment={_tag(entry, r'<arxiv:comment[^>]*>(.*?)</arxiv:comment>')}")
    return versions


def _other_form(etag: str) -> str:
    """The same ETag with its quotes removed, or added if it came without them."""
    if len(etag) >= 2 and etag.startswith('"') and etag.endswith('"'):
        return etag[1:-1]
    return f'"{etag}"'


def main() -> int:
    # A title or a header can hold characters the console cannot print;
    # they are shown as escapes instead of stopping the probe.
    sys.stdout.reconfigure(errors="backslashreplace")
    probe = Probe()

    print("\n" + SEPARATOR)
    print("API - LATEST VERSIONS AND COMMENTS")
    print(SEPARATOR)
    id_list = ",".join([MANY_VERSIONS, PDF_ONLY[0], NO_PDF[0], TARGET])
    versions = read_entries(probe.request("GET", f"{API_URL}?id_list={id_list}"))

    print("\n" + SEPARATOR)
    print(f"P7 - AN ARTICLE WITH MANY VERSIONS: {MANY_VERSIONS}")
    print(SEPARATOR)
    # If the API call failed, v7 (the first probe's answer) is the guess.
    latest = versions.get(MANY_VERSIONS, 7)
    probe.request("HEAD", f"{EXPORT}/pdf/{MANY_VERSIONS}")
    probe.request("HEAD", f"{EXPORT}/e-print/{MANY_VERSIONS}")
    no_version = probe.request("GET", f"{EXPORT}/html/{MANY_VERSIONS}")
    describe_page(no_version)
    newest = probe.request("GET", f"{EXPORT}/html/{MANY_VERSIONS}v{latest}")
    describe_page(newest)
    oldest = probe.request("GET", f"{EXPORT}/html/{MANY_VERSIONS}v1")
    describe_page(oldest)
    print()
    same_etag(f"html no version vs v{latest}", no_version, newest)
    same_etag("html no version vs v1", no_version, oldest)

    print("\n" + SEPARATOR)
    print("P8 - ADDRESSES WITH NO CONTENT BEHIND THEM")
    print(SEPARATOR)
    describe_page(probe.request("GET", f"{EXPORT}/html/{PDF_ONLY[0]}v{PDF_ONLY[1]}"))
    describe_page(probe.request("GET", f"{EXPORT}/pdf/{NO_PDF[0]}v{NO_PDF[1]}"))
    describe_page(probe.request("GET", f"{EXPORT}/html/{TARGET}v{MISSING_VERSION}"))

    print("\n" + SEPARATOR)
    print(f"P9 - SAME DOCUMENT, DIFFERENT BYTES? {TARGET}")
    print(SEPARATOR)
    first = probe.request("GET", f"{EXPORT}/html/{TARGET}")
    describe_page(first)
    again = probe.request("GET", f"{EXPORT}/html/{TARGET}")
    pinned = probe.request("GET", f"{EXPORT}/html/{TARGET}v1")
    on_main = probe.request("GET", f"{MAIN}/html/{TARGET}")
    print()
    same_etag("same address, twice", first, again)
    same_etag("no version vs v1", first, pinned)
    same_etag("export vs arxiv.org", first, on_main)
    show_difference("same address, twice", first, again)
    show_difference("no version vs v1", first, pinned)
    show_difference("export vs arxiv.org", first, on_main)

    print("\n" + SEPARATOR)
    print("P10 - CONDITIONAL REQUESTS")
    print(SEPARATOR)
    html_url = f"{EXPORT}/html/{TARGET}"
    html_etag = header(first, "etag")
    if html_etag is None:
        probe.skip("GET", html_url, "no ETag came with the first response to this address")
    else:
        probe.request("GET", html_url, headers={"If-None-Match": html_etag})

    pdf_url = f"{EXPORT}/pdf/{UNQUOTED}"
    pdf_etag = header(probe.request("HEAD", pdf_url), "etag")
    for form in ("as received", "other form"):
        if pdf_etag is None:
            probe.skip("GET", pdf_url, "no ETag came with the HEAD response")
            continue
        value = pdf_etag if form == "as received" else _other_form(pdf_etag)
        # The body is not downloaded: the status says whether the server
        # matched the ETag.
        probe.request("GET", pdf_url, headers={"If-None-Match": value}, read_body=False)

    print(f"\nprobe finished: {probe.planned} planned, {probe.sent} sent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
