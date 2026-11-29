# Known gaps

What is known to be missing or wrong and is still open. Each entry says why it
is accepted for now and gives its trigger — the observable condition under
which it is reassessed. An entry leaves this list when it is closed, and the
decision record of the version that closed it says how. The decisions these
gaps belong to are in [`decisions/`](decisions/).

Unless an entry says otherwise, it has been open since v4.0.

## LLM provider and client

- **The direct path has never run against the provider's own API.** It is
  implemented — selected by leaving `LLM_BASE_URL` empty — and its branch of
  the client factory is covered by offline tests. Running it needs a key from
  the provider, whose console was closed to new accounts, and the
  provider-native model id. The live test skips on it. Trigger: direct access
  becoming available, or a deployment on the direct path; it then gets a live
  test of its own, without the cost assertion.
- **The gateway may route a request to a provider that ignores a parameter.**
  The gateway balances requests across upstream providers — the recorded
  response came from Amazon Bedrock — and by default a provider that does not
  support a request parameter still receives the request and ignores the
  parameter. Whether `output_config`, sent through the Anthropic-compatible
  endpoint, takes part in that routing has not been verified. A provider that
  ignored it would return unconstrained text — without the schema, the model
  wrapped its JSON in a markdown fence 30 times in 30 — and local validation
  would turn that into a `500`. So far, all 31 calls of the
  response-variability measurement completed and parsed. Candidate: the
  gateway's `provider.require_parameters` option, which routes a request only
  to providers that support every parameter in it; unverified on this endpoint.
  Trigger: an extraction failing as `unparseable`, or the live test failing at
  the parse step, traced to the provider that served the call.
- **A gateway error sent inside a `200` raises `TypeError` in
  `to_completion`.** It is unclassified, surfaces as `500`, is recorded as an
  `unclassified` attempt, and is not retried: the retry layer reads only
  categories, and this failure has none. Whether it is transient, and so worth
  retrying, is unknown until it is classified. Documented and simulated, not
  observed live. Trigger: the first sighting.
- **The live test runs only when someone runs it.** A change on the provider's
  side is noticed at the next `pytest --live -m live`, not when it happens.
  Trigger: a scheduled CI job (v7), which passes `--live` explicitly.

## Generation

- **`summarize_article` has no consumer.** No route calls it, and its own
  guards — the not-found check and `_require_completed` — are pinned only
  through `extract_facts`: removing either from `summarize_article` breaks no
  test. Trigger: its first consumer.
- **`summarize_article`'s `max_tokens` is unmeasured.** The value is copied
  from extraction, where thirty calls used at most 122 of 500 tokens; a
  free-text summary has not been measured. Trigger: the method getting a
  consumer, or a `TRUNCATED` stop in its records.
- **Removing `StrictUndefined` breaks no test.** The registry checks the
  declared variables before rendering, which shadows it; what `StrictUndefined`
  alone guards, a missing attribute on a supplied object, no template uses.
  Trigger: a template that reads an attribute of a variable.

## Retries and timeouts

- **A caller that gives up does not stop the attempts.** At the ASGI level a
  handler runs to completion after the client disconnects, so retries go on,
  billed, for a reader who has left, and nothing inside the service can see it.
  `httpx`'s own default timeout is 5s, so the first Python client written with
  defaults carries a deadline this service cannot observe. Trigger: a caller
  that declares a deadline.
- **`Retry-After` in its HTTP-date form is read as absent,** and the retry
  falls back to the backoff. The raw header is not stored, so in the records a
  date-form header and no header look the same. Trigger: a date-form header
  observed.
- **A response that keeps trickling bytes is not bounded:** every phase timeout
  measures silence, and there is no deadline on the request. Trigger: an
  attempt in `llm_attempts` that outlasted connect plus read.

## Usage records

- **The attempts of a request wait in memory until the request ends,** so a
  process that dies between a provider call and the write loses that request's
  records. Accepted while the records serve cost visibility. Trigger: the
  records being used for billing.
- **A request's cost read from `llm_attempts` is a lower bound whenever one of
  its attempts failed:** a failed attempt's cost is unknown, and it may still
  have been billed. On the direct path no cost is known at all. The README's
  query counts priced attempts so that the bound shows. Trigger: a consumer
  that needs the exact cost of a request.
- **Cancelled attempts are not recorded:** the recorder catches `Exception`,
  not `BaseException`. Nothing cancels an attempt today. Trigger: the first
  change that does, such as a deadline.
- **`prompt_identifier` is stored as written,** so ordering by it is textual
  and `v10` sorts before `v9`. Trigger: records being grouped by prompt version
  (v6).

## Errors and logging

- **A chained `ValidationError` puts the failing field's value in a
  traceback.** Closed for the `AppError` path, whose errors are logged without
  their chain. `handle_database_error` still logs a traceback, deliberately
  (see its decision). Trigger: a leak observed on the `PostgresError` path.
- **The `log_level` half of `_CATEGORY_CONFIG` has no test.** Changing a
  category's level breaks nothing, and the levels carry a real decision —
  `NOT_FOUND` logs at `INFO` precisely because it is not a malfunction.
  Trigger: alerting rules binding to the levels (v6).
- **The request id in the fail-open log line is not asserted:** removing it
  from the message breaks no test. Nothing correlates log lines by request id
  yet. Trigger: tracing that does (v6).
- **The statuses `POST /articles/{arxiv_id}/facts` declares are kept consistent
  by hand.** The route's `responses`, `_CATEGORY_CONFIG` and the README's API
  table agree today, and no test ties them together. Trigger: a client
  generated from the OpenAPI document.
- **Readiness does not cover the LLM provider.** `/health/ready` checks the
  database and the embedding model; a revoked key or an unreachable gateway
  shows only on the first request that calls the provider. Trigger: a
  deployment that routes traffic by readiness (v7).

## Full-text acquisition

Open since v5.0.

- **The largest batch the arXiv API accepts is unverified.** A request asks
  for 100 ids and states `max_results`, since the API answers ten entries
  otherwise; on 28 November 2026, 51 such requests resolved all 5,002 ids.
  Trigger: an answer with fewer entries than the ids it was asked for and no
  error, or an error on a long `id_list`.
- **The e-print's redirect is not spaced by the gate.** The client follows the
  `301` to `/src/` at once, so a source unit is two requests in one turn. This
  stays within the burst arXiv allows for content, four requests a second,
  but not within the three seconds applied to everything else. Trigger: a
  `429` or `503` right after an e-print request.
- **`fetch_entries` batches a second time, and that loop is never
  exercised.** `resolve_versions` hands it one batch at a time, so a request
  that goes unanswered never has a next batch to continue with: a `break` in
  place of its `continue` breaks no test. Trigger: a caller that passes it
  more than one batch.
- **The live test of HTML checks only the content type.** A page that answers
  `200` with `text/html` but is not the article, such as an error page or a
  page for robots, would pass it and be stored as `ok`. In the sample, all 95
  stored HTML pages carry LaTeXML's markup. Trigger: extraction meeting a
  stored HTML page that is not an article; extraction's own checks then cover
  it.
- **Acquisition loads the embedding stack to read three ids.**
  `scripts/fetch_fulltext.py` imports the known-item targets from
  `scripts/compare_retrieval.py`, so that one list serves both, and the import
  costs a few seconds. Trigger: the list moving to a module of its own.
- **The raw content has no backup of its own.** It is 785 MB for the sample.
  Every unit is versioned and can be fetched again — the 309 took about 25
  minutes — and a dump of the working database now carries it as well, about
  0.8 GB. Trigger: content that can no longer be fetched, or a sample large
  enough that fetching it again would take hours.

## Corpus and evaluation

Open since v5.0.

- **The v3 retrieval findings are not a baseline for this corpus.** The
  corpus they measured was lost when the database volume was recreated on
  24 August 2026 (see the corpus decisions in the v5.0 record). Comparing a
  new result with them would mix a change in retrieval with a change in the
  corpus. Trigger: the retrieval measurement, which first takes a new
  baseline on this corpus.
- **A known-item target missing from the corpus reads as a retrieval miss.**
  `scripts/compare_retrieval.py` reports such a target as not found, exactly
  as it reports a target that retrieval failed to rank. Trigger: the
  retrieval measurement; it checks that every target is in the corpus before
  ranking.
- **The sample changes when the corpus grows.** The draw depends on which ids
  exist, so after new articles arrive the same seed and size draw another
  sample, and a resumed run would ask for other articles. Ingestion does not
  run again in v5. Trigger: ingestion running again, or growing the corpus.
- **Withdrawn articles are not marked.** 2608.15584 was withdrawn before the
  corpus was ingested. Its latest version has no content, while its abstract
  and vector remain, so retrieval can return it and an answer could cite it;
  nothing records a withdrawal. Trigger: the retrieval measurement or
  citations, whichever comes first.

## Tests and tooling

- **The suite's one warning is not an error.** `StarletteDeprecationWarning`,
  raised when `fastapi.testclient` imports `starlette.testclient`, appears on
  every run; turning warnings into errors would stop the suite at import.
  Trigger: a CI run, where nobody reads the warnings summary (v7), or an
  upgrade that removes Starlette's `httpx` support.
- **The migration runner depends on the working directory** (open since v3.0).
  `scripts/migrate.py` reads `migrations/` relative to where it is started, so
  it runs only from the repository root, and the suite checks that the test
  database's schema exists instead of creating it. Trigger: a CI job that sets
  up its own database (v7).
- **Type hints are not checked** (open since v5.0). The project runs no type
  checker, so the abstract parameter types of the new modules (`Sequence`,
  `Mapping`, `Collection`) document intent and nothing enforces them.
  Trigger: adding a type checker; its errors then decide what changes.

## Naming

- **`search_articles` does not say which search it is,** while its sibling
  `semantic_search` does. The name was accurate in v2, when there was one
  search to name, and went stale when the second arrived rather than through
  any decision. Renaming touches the repository, the service, the router, a
  script and two test files, plus the `/articles/search` path, which is a
  public contract. Trigger: hybrid search (v5), which forces all three to be
  named at once; a path change belongs on a version boundary.
