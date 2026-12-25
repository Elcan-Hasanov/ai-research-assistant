# AI Research Assistant API

A backend service for collecting, storing, and retrieving ArXiv research papers, built with **FastAPI**, **PostgreSQL**, and **pgvector**.

The project is developed as a single long-lived system rather than a series of disposable demos. It began as a data collection pipeline (v1.0), became a structured asynchronous API (v2.0), and now provides both lexical and semantic retrieval over a vector-indexed corpus (v3.0). v4.0 adds the first generation layer: a disciplined LLM integration with managed prompts, structured output, and token/cost accounting. v5.0, in progress, begins with full-text acquisition: the raw HTML, PDF and LaTeX source of a sample of the corpus, fetched from arXiv by version.

**Latest release:** `v4.0.0`

What changed in each release is in [`CHANGELOG.md`](CHANGELOG.md). The decisions behind a release, with the measurements that settled them, are in [`docs/decisions/`](docs/decisions/), and the gaps known to be open are in [`docs/known-gaps.md`](docs/known-gaps.md).

---

## Architecture

A layered backend where each layer owns exactly one kind of decision:

```text
Client
  │
  ▼
FastAPI Router          HTTP concerns only — params, status codes
  │
  ▼
Service Layer           Retrieval and generation orchestration; query
  │                     encoding, distance → score conversion, prompt
  │                     rendering, stop-reason diagnosis, contract mapping,
  │                     recording every provider attempt
  ▼
Repository Layer        Raw SQL only — no ranking policy, no HTTP
  │
  ▼
PostgreSQL + pgvector   Lexical index (GIN) and vector index (HNSW)
```

```text
app/
├── api/              Routers and the composition root for request-scoped wiring
├── core/             Config, database pool, embedding model, LLM client, retry policy,
│                     attempt records, lifespan, error handlers
├── generation/       LLM output contracts — response schemas, parsing, validation
├── prompts/          Versioned prompt templates and the loader that renders them
├── repositories/     Data access — raw SQL via asyncpg
├── schemas/          Pydantic DTOs
└── services/         Retrieval and generation orchestration

indexing/             The offline indexing path, run from scripts and never imported
                      by app/: the arXiv API client, full-text acquisition,
                      text extraction and chunking
migrations/           Numbered, forward-only SQL migrations
scripts/              Operational and laboratory scripts (migrate, ingest, backfill, full text, measure_*)
tests/                Integration and unit tests
evaluation/           Retrieval evaluation set and findings
docs/                 Decision records per version and the open known gaps
```

### Key design decisions

- **Shared retrieval contract.** Lexical and semantic search both return `RetrievalResult` (`document_id`, `score`, `method`), so a future hybrid ranker can combine them without either side leaking its internals upward.
- **Two-phase retrieve → hydrate.** Retrieval returns identifiers and scores; documents are fetched separately from the source-of-truth table. The contract stays stable when chunk-level retrieval arrives in v5.
- **Vectors are namespaced by model.** `article_embeddings` uses a composite primary key (`arxiv_id`, `model_name`), so vectors from different models never share a ranking. `content_hash` records the exact text that produced each vector, making the backfill idempotent.
- **Fail fast on mismatch.** The application verifies at startup that the loaded model's output dimension matches the configured schema dimension, rather than writing vectors the column will reject.
- **CPU-bound work leaves the event loop.** Query encoding runs on a worker thread (`asyncio.to_thread`).
- **Prompts are data, not code.** Templates live on disk as versioned files and are addressed by a `<name>.v<N>` identifier, so a generation can be tied to the exact prompt revision that produced it. Rendering is strict in both directions: a missing variable and an unexpected one both raise, because either one silently produces a prompt the caller did not intend.
- **Generation is constrained at the source and validated on arrival.** Requests carry a JSON Schema so the provider constrains decoding, and the response is still validated locally against the same Pydantic model that produced that schema. The two are not redundant: constrained decoding guarantees syntax and only while the provider supports it, while local validation is the contract and holds regardless. Prompt instructions alone were measured and rejected — asked in words not to wrap its JSON in a markdown fence, the model did so on every one of 30 calls. Validation is structural: output that satisfies the schema while being factually wrong passes, which is why faithfulness is a separate concern for v6.
- **What a use case sends is a value.** Each generation use case builds its request — messages, system prompt, token budget, schema — with a function that does no I/O, and the service only sends it. The measurement script and the live test call the same functions, so what they check is what production sends, not a copy that can drift from it.
- **Diagnosis lives where the evidence is complete.** A parse failure has four
  possible causes — the model produced malformed JSON, `max_tokens` cut the
  stream, the model refused, or the context window overflowed — and the parser
  cannot tell them apart, because the distinguishing evidence is the stop
  reason and that never reaches it. The service is the only layer holding the
  completion and the parse outcome at once, so the check sits there and runs
  *before* validation rather than as an explanation after it. Constrained
  decoding does not exempt a response from truncation: a cut that lands after
  the closing brace still parses, and a parse-first ordering would accept it
  silently.
- **Checks that can run before the call, do.** An article with no abstract is
  rejected before a request is sent. Rendering a null abstract produces the
  literal string `None` in the prompt — the strict-undefined setting does not
  catch it, because `None` is a value rather than a missing variable — and the
  answer built on it satisfies the schema while being invented. The embedding
  pipeline solved the same nullable column by substituting an empty string;
  that answer is not carried over, because there the cost was CPU and here it
  is a billed call plus a plausible wrong result.
- **Failures are classified by what the caller can do, not by where they came
  from.** Every error type carries one of four categories in the application's
  own vocabulary — neither the provider's nor HTTP's — and a single handler at
  the outermost layer is the only place that turns a category into a status
  code. Two failures raised in different modules share a status when they leave
  the caller the same options: a model refusal and an article with no abstract
  both surface as `422`. The category is also what the retry layer reads, so
  the decision to retry never has to be reconstructed from a status code chosen
  for a different audience. Domain errors are logged without their traceback,
  because the exception chain carries exactly what the error types were built to
  withhold — the value a validation rejected, the response body a provider
  attached. Unclassified failures keep theirs: for a genuine bug there is
  nothing else to log.
- **Retries live in one layer, above a client that never retries.** The SDK's
  own retry is switched off and `complete()` makes exactly one provider call;
  a single retry layer between the service and the client decides, reading
  only the failure category. Retries at two layers multiply — three attempts
  at each would be nine billed calls. The policy restores the one the SDK
  shipped with: three attempts, a wait that starts at half a second and
  doubles, and a `Retry-After` from the provider honoured up to a minute. A
  longer one ends the retrying instead, because trying sooner than asked
  repeats a request the provider has just refused. A request that timed out
  is retried even though the provider may already have billed it:
  `max_tokens` caps that cost, and the read bound sits well above the longest
  generation `max_tokens` allows, so a timeout signals a stall rather than a
  slow answer. There is no deadline on the whole request — cancelling a
  non-streaming call does not stop the provider's billing — so the worst case
  is bounded by the attempt count and the per-phase timeouts instead: roughly
  two and a half minutes, absent a response that trickles bytes. Adding one
  would also mean recording cancelled attempts, which the usage records do
  not cover today: a cancelled attempt may still have been billed.
- **Every provider attempt is recorded, not every request.** A retried
  request makes several attempts and any of them may have been billed, so
  `llm_attempts` holds one row per attempt, keyed by a request id the service
  generates and the attempt's number. One table serves the three ways an
  attempt can end — a response, a translated provider error, an unclassified
  exception — and an empty column means unknown or not applicable, with the
  outcome saying which: a failed attempt's tokens are unknown, not zero. The
  attempts of a request are written together, once, when it ends, whether it
  succeeded or not. A single `executemany` is all-or-nothing, so a request is
  never half recorded, and the primary key refuses a second write of the same
  request's attempts instead of counting their cost twice. Recording never
  changes the outcome: if the write fails, the caller still gets what the
  provider produced, and the records go to an `ERROR` log line, where the
  loss is visible rather than silent. Cost is the figure the gateway reports
  for each call; the direct path reports none, so there it is left empty
  rather than estimated.
- **Raw full text is kept by version, as arXiv served it.** `article_snapshots`
  holds each unit — an article's HTML, PDF or source at one version — with its
  SHA-256 and the addresses asked and answered. The version is fixed when the
  row is first resolved and asked for by name, so a stored text always belongs
  to the title and abstract beside it. Every request to arXiv waits for one
  schedule, three seconds apart, and an interrupted run resumes where it
  stopped.

---

## Technology Stack

| Category | Technology |
| --- | --- |
| **Language** | Python 3.12+ |
| **Framework** | FastAPI · Uvicorn |
| **Database** | PostgreSQL 16 + pgvector (GIN and HNSW indexes) |
| **Database Driver** | asyncpg |
| **Embeddings** | Sentence Transformers (`BAAI/bge-small-en-v1.5`, 384-dim) |
| **LLM** | Anthropic SDK (Messages API) |
| **Validation** | Pydantic v2 · pydantic-settings |
| **Testing** | pytest · pytest-asyncio |
| **Data Collection** | Requests · BeautifulSoup4 |
| **Runtime** | Docker Compose |
| **Prompt Templates** | Jinja2 (`StrictUndefined`) |

---

## Getting Started

**Prerequisites:** Python 3.12+, Docker, Git.

```bash
git clone https://github.com/Elcan-Hasanov/ai-research-assistant.git
cd ai-research-assistant

python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

pip install -r requirements.txt
pip install -r requirements-dev.txt    # test dependencies, never in a production image
```

Create a `.env` file in the project root — see `.env.example` for the full key list:

```env
DB_NAME=arxiv_db
DB_USER=postgres
DB_PASSWORD=your_password
DB_HOST=localhost
DB_PORT=5432

PYTHONPATH=.
APP_NAME="AI Research Assistant API"

EMBEDDING_MODEL_NAME="BAAI/bge-small-en-v1.5"
EMBEDDING_DEVICE="cpu"
EMBEDDING_DIMENSION=384
EMBEDDING_BATCH_SIZE=32
HNSW_EF_SEARCH=100

LLM_API_KEY=
LLM_BASE_URL="https://openrouter.ai/api/v1"
LLM_MODEL="anthropic/claude-haiku-4.5"
LLM_TIMEOUT_SECONDS=30
```

`LLM_BASE_URL` selects the transport. Requests currently route through an Anthropic-compatible gateway, because direct provider access is closed to new accounts. The two paths do not share model identifiers: the gateway resolves names against its own catalogue, so the provider-native id returns 404 through it. Leaving `LLM_BASE_URL` empty switches back to the direct path and requires the native id. The paths also differ in what they report: only the gateway says what a call cost, so on the direct path the usage records keep their token counts but leave the cost empty. The direct path is implemented and covered by offline tests, but it has never been run against the provider's own API: that takes a key from the provider and the native model id.

`LLM_TIMEOUT_SECONDS` bounds the read, write and pool phases of one attempt.
Each is a limit on silence within the phase, not on the length of the call —
a response that keeps sending bytes can outlast it. Connection setup has its
own fixed 5-second bound: a connection either completes quickly or not at
all, and a request that never left is the cheapest one to retry.

`EMBEDDING_DIMENSION` must match the vector column width defined in migration `005`; the application refuses to start if the loaded model disagrees. `LLM_API_KEY` is required at startup — a missing credential is a configuration error and should fail before the first request, not during it.

Then bring the system up:

```bash
docker compose up -d                 # PostgreSQL 16 with pgvector, named volume
python -m scripts.migrate            # forward-only, numbered, idempotent
python -m scripts.ingest_arxiv --categories cs.AI cs.CL cs.LG --target 5000
python -m scripts.backfill_embeddings    # add --dry-run to preview
uvicorn app.main:app --reload
```

Apply schema changes only through `scripts.migrate`. The runner is idempotent because it records each file in `schema_migrations` in the same transaction that applies it; the SQL files themselves are not, and several fail on a second run. A file run by hand, from a SQL console for example, changes the schema without telling the ledger, and the runner's next run then fails trying to apply it again.

Ingestion is idempotent (`ON CONFLICT DO UPDATE`), so cross-listed papers and repeated runs are handled without duplication. The backfill processes only articles without a current vector; its first run downloads the embedding model and may take several minutes. The application then runs at `http://127.0.0.1:8000`.

---

## API

Interactive documentation is generated automatically: [Swagger UI](http://127.0.0.1:8000/docs) · [ReDoc](http://127.0.0.1:8000/redoc)

| Method | Endpoint | Purpose | Status Codes |
| --- | --- | --- | --- |
| `GET` | `/health` | Application liveness check | `200` |
| `GET` | `/health/ready` | Database and embedding model readiness | `200`, `503` |
| `GET` | `/articles` | Paginated article listing with category filter | `200`, `422` |
| `GET` | `/articles/search` | Lexical full-text search with relevance ranking | `200`, `422` |
| `GET` | `/articles/semantic-search` | Vector similarity search by cosine distance | `200`, `422` |
| `GET` | `/articles/{arxiv_id}` | Fetch a single article by ArXiv ID | `200`, `404`, `500` |
| `POST` | `/articles/{arxiv_id}/facts` | Extract structured facts from one article via the LLM | `200`, `404`, `422`, `500`, `503` |

`POST /articles/{arxiv_id}/facts` returns a `PaperFacts` object — the problem
the paper addresses, its claimed contributions, and whether it reports
experiments of its own:

```json
{
  "problem": "There is a lack of publicly available Arabic datasets for evaluating cross-target generalization in stance detection.",
  "contributions": [
    "Released a dataset of manually annotated Arabic tweets",
    "Established baselines with transformer and zero-shot models"
  ],
  "evaluated": true
}
```

`404` means no article answers to that id. `422` means the article exists but
cannot be turned into facts: it has no abstract, the model declined it, or it
is longer than the context window — a different article may work. `503` means
the language model service stayed saturated or unreachable through this
service's own retries — up to three attempts, waiting as long as the provider
asks up to a minute — so the same request may succeed later. Because of those
retries, a `503` can take far longer to arrive than a success. `500` means the
failure is on this side — a bad credential, a response the schema rejected, a
bug — and there is nothing the caller can do differently.

Both search endpoints return a paginated envelope of `RetrievalResult` objects:

```json
{
  "items": [
    { "document_id": "2608.01247", "score": 0.8332, "method": "semantic" }
  ],
  "total": 4981,
  "limit": 20,
  "offset": 0
}
```

`score` is comparable only within a single method. Lexical `ts_rank_cd` values and cosine-derived similarities live on different scales — a fact measured directly on this corpus, and the reason a future hybrid ranker will use rank fusion rather than score addition.

---

## Usage Accounting

Every provider attempt leaves one row in `llm_attempts`: the request and
attempt it belongs to, the prompt identifier, how it ended (`response`,
`llm_error` or `unclassified`) and what is known about it — tokens, model,
reported cost and duration for a response; status code, provider error type
and requested wait for a failure. Nothing in the application reads the table
yet; it is queried directly. How many attempts each request took, and what
they are known to have cost:

```sql
SELECT request_id,
       prompt_identifier,
       count(*)                 AS attempts,
       count(reported_cost_usd) AS priced_attempts,
       sum(reported_cost_usd)   AS known_cost_usd
FROM llm_attempts
GROUP BY request_id, prompt_identifier
ORDER BY min(created_at) DESC;
```

`known_cost_usd` is a lower bound whenever `priced_attempts` is smaller than
`attempts`: a failed attempt's cost is unknown, and it may still have been
billed. On the direct path no cost is reported, and the column stays empty.

---

## Full-Text Acquisition

The raw full text of a sample of the corpus — 100 articles drawn with a fixed seed, plus the known-item targets, or as many as `--size` says — is fetched from `export.arxiv.org` and stored in `article_snapshots`, never in the repository. An article's text comes from its HTML, so a run stores the HTML first and then fetches the PDF only where the HTML gives no text: arXiv has none, or extraction turns the page down. The steps, in order:

```bash
python -m scripts.resolve_article_versions --plan    # articles without a version; no network, no writes
python -m scripts.resolve_article_versions           # fix each one's latest version from the API
python -m scripts.backfill_embeddings                # re-embed the titles and abstracts that changed
python -m scripts.export_corpus_snapshot evaluation/corpus_<date>.tsv
python -m scripts.fetch_fulltext --plan              # what a run would request; no network, no writes
python -m scripts.fetch_fulltext                     # fetch; run it again to resume
python -m scripts.fetch_fulltext --every-format      # HTML, PDF and e-print of every article, for the measurements below
```

`resolve_article_versions --add <id> ...` adds articles by id. Resolving a version rewrites the row's title and abstract from the same API entry, so the backfill has to follow it: a vector computed from the old text no longer matches the row. Every request waits at least three seconds after the previous one started, on one connection, so the number of requests bounds a run's length from below; the sample's 309 units, in every format, took 25 minutes. A run that stops — on a `403`, on a `Retry-After` above five minutes, or by interruption — keeps what it stored, and the same command fetches only what is missing. A `404` is stored as an answer (`not_available`); a unit that failed for another reason leaves no row and is tried again. What was stored, by format:

```sql
SELECT format, outcome, count(*), pg_size_pretty(sum(octet_length(content)))
FROM article_snapshots
GROUP BY format, outcome
ORDER BY format, outcome;
```

arXiv does not grant the right to redistribute its articles, so the content stays in the database, and anything built on it links back to arXiv for the download.

### Text extraction

An article version's text comes from its stored HTML, LaTeXML's conversion of the source, or from its PDF when the HTML is missing, unusable or rejected by R1; `indexing/article_text.py` makes the choice and says why. The text is a list of blocks, each with its kind, its section path and an anchor that links back to its place on arXiv. Text a reader cannot see is left out of the blocks and recorded. Once `fetch_fulltext --every-format` has stored the sample, the measurement runs on it:

```bash
python -m scripts.measure_text_extraction --review-dir ../v5.3-review
```

It writes a report, the eye-review files — each reviewed page's blocks next to a copy of its stored file — and every hidden and small piece of text to the review directory, which has to lie outside the repository and be new or empty. Nothing is written to the database.

### Chunking

An article version's blocks are cut into chunks, the units the answering path will search (`indexing/chunking.py`). A chunk holds consecutive blocks of one section, or text of one page of a PDF, up to the 512 tokens the embedding model reads; a longer block is cut between its sentences or its rows. The title and the section path stand above the text when it is embedded and are not stored with it. Every chunk carries its article, version and number, a hash of its embedding text, and the anchors of its blocks, which link back to arXiv. A version without text gets one from its title and abstract. Chunks are not stored yet. The measurement runs on the same sample, twice, since two runs have to give the same digest:

```bash
python -m scripts.measure_chunking --review-dir ../v5.4-review/run1
python -m scripts.measure_chunking --review-dir ../v5.4-review/run2
```

Each run writes a report, one line per article, and the cuts to read by eye to its review directory, under the same conditions as above, and nothing to the database. The report gives the results of the rules written before the run, the chunks per article, the tokens per chunk and an estimate for the whole corpus.

---

## Testing

The suite targets the surfaces where a wrong answer is **silent** — a swapped
`ORDER BY` direction, a dropped `WHERE` clause, a transposed `LIMIT`/`OFFSET`
pair, a deleted route whose requests are quietly absorbed by the catch-all
below it. Paths that fail loudly, and lab scripts whose output a human already
reads, are deliberately out of scope. This is not a coverage-driven suite.

Create a dedicated test database once, then apply the schema to it:

```sql
CREATE DATABASE arxiv_test;
```

```bash
DB_NAME=arxiv_test python -m scripts.migrate
```

```powershell
# Windows PowerShell
$env:DB_NAME = "arxiv_test"; python -m scripts.migrate; Remove-Item Env:\DB_NAME
```

```bash
pytest                    # full suite
pytest -m "not db"        # deselect the database-backed tests
pytest --collect-only -q  # verify every test is actually collected
pytest --live -m live     # only the live tests: real external services; the provider's call is billed
```

`-m "not db"` deselects the tests that query PostgreSQL, and the rest of the suite then runs without it: the database check runs only when a selected test carries the `db` marker. Because the check trusts the marker, a test that uses the database fixture without it fails at setup instead of reaching the database unchecked.

Live tests are skipped unless `--live` is given, and none of them needs the database. The provider's test sends a real request to the configured provider and costs about a tenth of a cent. The arXiv tests send five requests to `export.arxiv.org`, three seconds apart, and check the behaviour acquisition relies on: the API names each id's latest version as `vN`; a version's HTML is served at its versioned address and its PDF is a PDF; the e-print redirects to the source of the same version, a gzip file; and a version that does not exist is a `404`. The switch is an option rather than a marker expression because `-m` options do not combine: a default `-m "not live"` would be replaced by any `-m` on the command line, `-m "not db"` included.

### Design

- **Isolation:** Each test runs inside an open transaction that is always rolled back, including when the test raises. Cleanup is a property of the transaction, not code at the end of the test, so it cannot be skipped by an early failure. One test is the deliberate exception: it checks that a batch the database refuses part-way commits none of its rows, which a transaction rolled back afterwards would hide, so it writes through its own pool and deletes its rows in a `finally` block.
- **Separate database:** Tests never touch the working corpus. Before any database test runs, a guard refuses to continue if the target database holds more articles than a test database plausibly would.
- **Hand-written test doubles, not mocks:** the embedding model and the LLM client are each replaced by a small duck-typed stand-in. Service-level doubles sit at the dependency boundary instead: one returns canned results or raises, another records which method the router dispatched to, because a request that reaches the wrong handler can still answer `200`. One double goes the other way and replaces nothing — the provider-error tests keep a real SDK client and fake only the socket beneath it, so the SDK still maps the status to its own exception class. The database is never replaced — the behaviour under test (`= ANY` semantics, `websearch_to_tsquery` conjunction, cosine distance) lives inside PostgreSQL, and mocking it would verify nothing. A double is written only where a dependency must be injected; the prompt registry and the output parser are pure and deterministic, so neither has one. A usage store that refuses every write stands in for an unreachable database, so the fail-open path is tested without taking a real one down. Time is a dependency too: the retry layer's sleep and random draw are injected, and its tests replace the sleep with a recorder, so every wait is asserted without waiting; the LLM client's clock is injected the same way, so a call's duration is asserted exactly.
- **Recorded and live responses:** One real response from the gateway is kept in `tests/recordings/`, captured on the wire by `scripts/measure_response_variability.py` and never edited by hand. Offline tests replay it beneath a real SDK client, so parsing is checked against what the provider actually sends rather than only against hand-written bodies; hand-written bodies remain for the situations one recording cannot show, such as an absent or negative cost or a truncated answer. A live test sends the production request to the real gateway and checks only what production relies on: the answer completed, it fits the schema, and the cost and token counts arrived. It is the check on the doubles: when it fails, the provider has changed, and a new recording shows which part of the code has to follow.
- **arXiv beneath the HTTP client:** the acquisition tests run the real fetcher against a scripted arXiv placed beneath `httpx` as a `MockTransport`. Each test lists the answers arXiv gives, in order, and a request past the end of the list fails the test, so a request the code should not have made cannot pass unnoticed. The gate takes an injected clock and sleep, like the retry layer, so the three seconds between requests and every hold are asserted without waiting. The live tests are the check on this script: they confirm against arXiv itself the answers it assumes.
- **Mutation-calibrated:** Every test was validated by deliberately breaking the decision it claims to protect and confirming the test fails. A green suite is evidence only after this step.

---

## Evaluation & Measurement

`evaluation/` holds a hand-built comparison of the two retrieval strategies, stratified by query type (exact term, acronym, named entity, paraphrase, conceptual, out-of-corpus) before any query was written. Selected findings:

- **Failure modes differ more than success rates.** Lexical search fails honestly — zero results means "not found". Semantic search fails silently, returning full, high-scoring, topically plausible lists that do not contain the target.
- **Score is not a reliability signal.** The single highest semantic score observed across the whole evaluation sat on a wrong result.
- **Out-of-corpus queries expose the asymmetry.** Lexical returns nothing; semantic returns its nearest neighbours at scores indistinguishable from genuine matches.
- **The two scales are incomparable.** Lexical and semantic top scores differ by nearly an order of magnitude on the same corpus.

These artefacts form the first version of the benchmark dataset that v6's evaluation harness will build on.

The `scripts/measure_*.py` family characterises the system rather than testing it: token-length distributions against the model's sequence limit, query-prefix impact on ranking, and HNSW recall versus latency across `ef_search` settings. `scripts/probe_llm.py` is a one-shot discovery probe for the LLM provider — it reports the SDK's default timeout and retry policy and dumps the SDK's parsed response object, deliberately deriving no thresholds from a single sample.

`scripts/probe_structured.py` does the same for structured output. `scripts/measure_json_compliance.py` is a measurement rather than a probe: it compares prompt-only instruction against a schema sent with the request over repeated calls on a fixed input, with the decision rule written before the run. Its two arms are interleaved rather than run in blocks — a blocked earlier version attributed a swing in gateway load to whichever arm happened to be running, and the causal claim built on it did not survive a second run.

`scripts/measure_response_variability.py` sends the request `extract_facts` sends, thirty times by default, for one fixed article, and reports for every field the project reads which values it took: the evidence for which fields the tests may assert exactly, within a range, or not at all. With `--record` it also saves one complete response, taken on the wire below the SDK, as the recording the offline tests replay.

---

## Roadmap

- [x] **v1.0 — Data Infrastructure:** Scraping, PostgreSQL integration, data cleaning, filtering, modular OOP structure.
- [x] **v2.0 — Backend Fundamentals & Lexical Search:** FastAPI, pydantic-settings, router architecture, Repository Pattern, asyncpg connection pooling, PostgreSQL full-text search, Swagger UI.
- [x] **v3.0 — Retrieval Fundamentals + Semantic Search:** Containerised pgvector runtime, SQL migrations, Sentence Transformers embeddings, `article_embeddings` schema, idempotent backfill pipeline, semantic search endpoint, HNSW index, lexical vs semantic evaluation, integration test suite.
- [x] **v4.0 — LLM Application:** Native LLM API through an Anthropic-compatible gateway, prompt template management and versioning, structured output with schema validation, error taxonomy, retry/backoff, per-attempt token and cost accounting, recorded and live response tests.
- [ ] **v5.0 — RAG System:** Full-text acquisition, chunking engine, hybrid search (BM25 + vector, rank fusion), context injection, citation mechanism.
- [ ] **v6.0 — Evaluation + Observability:** RAGAS metrics, Langfuse / OpenTelemetry tracing, cost, token and latency tracking, benchmark dataset.
- [ ] **v7.0 — Productionization:** Docker image and Compose stack, GitHub Actions CI/CD, environment and secret management, background workers.
- [ ] **v8.0 — Agentic Research Assistant:** Tool calling, state and workflow management, multi-step planning, automatic report generation.
- [ ] **v9.0 — Production Agent:** Human-in-the-loop, trajectory evaluation, memory management, failure recovery and fallback.
