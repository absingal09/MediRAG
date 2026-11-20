# MediRAG – Build Log

What was done, in order, and why. Add to it as you go.

---

## Phase 0 – Planning and data (Oct 29–30)

### 1. Picked the data
- 14 ICMR Standard Treatment Workflows (STWs): official Indian treatment
  guidelines, one condition per PDF.
- Chosen to overlap with AnviksaAI's conditions (MI, stroke, DKA, dengue, sepsis…).
- Most are 1-page **flowcharts**, which makes text extraction the main challenge.
- `data/sources.csv`: official URL and edition date of every PDF, so answers can
  be traced to the guideline version used.

### 2. Wrote the eval set before writing code
- `evals/questions.yaml`: 40 questions, each with its source document, page and
  a reference answer.
  - 25 direct, 10 multi-part, 5 unanswerable (tests refusal)
  - **30 dev** (used while tuning) / **10 held-out** (run once at the end, the
    score that gets reported). Prevents overfitting to the questions.
- Written *before* the system so the questions aren't biased toward whatever
  the system already handles.

### 3. Design doc
- `DESIGN.md`: data, ingestion, storage, retrieval, answering, API, evals.
- Reviewed by ChatGPT; fixed overclaims (temperature 0 isn't deterministic,
  HNSW not needed at ~100 chunks, invalid citations must not be silently
  dropped) and added the **extraction audit** step.

---

## Phase 1 – Repo setup (Oct 30)

| Step | File | What / why |
|---|---|---|
| 1 | folders | `app/ db/ scripts/ evals/ docs/ data/pdfs/` |
| 2 | `.gitignore` | Keeps `.env` (secrets), `.venv/`, `__pycache__/`, `.vscode/` out of git |
| 3 | `docker-compose.yml` | Postgres 16 + pgvector in Docker. Host port **5433** (5432 is used by genai-basics). Password comes from `.env` via `${POSTGRES_PASSWORD}`. Mounts `db/` so `schema.sql` runs on first start. |
| 4 | `db/schema.sql` | `documents` (name, source_url, edition, pages) and `chunks` (document_id → documents, page_no, content, embedding `vector(384)`). `ON DELETE CASCADE` so deleting a document deletes its chunks. No vector index yet. |
| 5 | `requirements.txt` + `.venv` | Isolated environment so packages don't clash with other projects |
| 6 | `.env` / `.env.example` | `.env` = real secrets (never committed). `.env.example` = same names, no values (committed) |
| 7 | `app/config.py` | Loads `.env` once; every other file imports settings from here. `DATABASE_URL` is required (crash if missing); others have defaults. |
| 8 | `app/db.py` | `connect()` with `register_vector` and `connect_timeout=5` |
| 9 | `app/main.py` | FastAPI app with `GET /health`: `SELECT 1` → 200, DB down → 503 |

### Verified
- `docker exec … psql -c "\dt"` → both tables exist
- `python -c "...connect()...SELECT 1"` → `(1,)`
- `/health` → 200 with DB up, 503 within ~5 s with DB down

### Bugs hit and what they taught
- **Files not saved** (`Ctrl+K` alone doesn't save; it's half a shortcut) → turned on Auto Save
- **`@` in the DB password broke `DATABASE_URL`** (`@` separates password from host) → no special characters, or URL-encode them
- **Mixed-case DB names** → Postgres lowercases unquoted names; use lowercase
- **`/health` hung forever when the DB was down** → no connect timeout; added `connect_timeout=5`
- **`from pgvector.psycopg import psycopg`** worked by accident → import packages directly

### Commands to remember
```powershell
docker compose up -d          # start DB
docker compose stop / start   # pause / resume
docker compose down -v        # delete DB + data (schema re-runs next start)
docker ps                     # what's running
.venv\Scripts\Activate.ps1    # activate venv
uvicorn app.main:app --reload # run API → http://127.0.0.1:8000/docs
```

---

## Phase 2 – Extraction audit (Oct 30)

- `scripts/inspect_pdf.py`: printed DKA, NSTEMI and Aortic Syndrome three ways.
- **Plain text:** headings land after their content; DKA pitfalls run into
  treatment steps (an error to avoid reads like an instruction).
- **Blocks sorted by y:** full-width sections fixed, side-by-side columns interleaved.
- **pymupdf4llm:** best on DKA, but on NSTEMI it merged columns and attached
  doses to the wrong drug (clopidogrel line ended with metoprolol's dose).
- **Decision: `get_text("blocks")`.** Each block's own text is clean; the job
  is grouping blocks correctly, never merging across columns.
- Tables (DKA severity, NSTEMI GRACE, Aortic drug doses) marked unsupported;
  no eval question depends on them.
- Details: `docs/extraction_audit.md`.

## Phase 3 – Parsing and chunking (Oct 30)

| File | What |
|---|---|
| `app/parse.py` | `parse_pdf()`: text blocks with doc, page, x0/y0/x1/y1. `clean_text()`: NFKC (ﬁ→fi) + collapse whitespace. `is_boilerplate()`: drops disclaimer, header, edition date, watermark. |
| `app/chunking.py` | `same_box()` → `group_blocks()` → `find_heading()` → `split_text()` → `make_chunks()` |
| `scripts/check_parse.py` | Per PDF: pages, blocks, chunks, longest chunk, chunks over 1,000 chars |

Result: **470 chunks**, all ≤ 800 characters, every one with doc, page and heading.
(Later lowered to 600 characters → 494 chunks; see Phase 4.)

### Bugs hit and what they taught
- **Ligatures:** `ﬁ` is one character, so "first" didn't match "ﬁrst" → `unicodedata.normalize("NFKC")`
- **`return` inside the loop** → only 1 group came back
- **Headings spanning two columns glued them together** → overlap must cover ≥ 80% of the narrower block
- **Vertical `stw.icmr.org.in` watermark glued whole columns** (Asthma: one 3,836-char chunk) → removed as boilerplate
- **Huge single blocks** (Aortic complications table) over the embedding limit → split at bullets into ≤ 800 chars
- **`startswith("A", "B")`** → second argument is a position; pass a tuple `startswith(("A", "B"))`
- **Running a script inside `scripts/` couldn't import `app`** → run as a module: `python -m scripts.check_parse`

## Phase 4 – Embed and store (Oct 31)

| File | What |
|---|---|
| `db/schema.sql` | Added `heading TEXT NOT NULL DEFAULT ''` to `chunks` (DB reset with `down -v`) |
| `app/embeddings.py` | Loads all-MiniLM-L6-v2 once. `embed()` returns normalized 384-dim vectors; `count_tokens()` uses the model's own tokenizer |
| `scripts/ingest.py` | `load_sources()` reads sources.csv; `insert_document()` (`RETURNING id`); `insert_chunks()` (`executemany`); `main()` wipes and re-ingests everything |

**Run:** `python -m scripts.ingest` → **14 documents, 494 chunks.** Verified per-document counts in Postgres.

How ingest works:
- `TRUNCATE documents RESTART IDENTITY CASCADE` empties both tables, so re-running never duplicates.
- Embedded text = heading + text; stored `content` = text only, heading in its own column.
- Any chunk over 256 tokens **raises an error** instead of being silently truncated.
- Everything runs in one transaction: if anything fails, nothing changes (the wipe is rolled back too).
- Adding a PDF = add it to `data/pdfs/` **and** a row to `data/sources.csv`, then re-run.
- No HNSW index at this point: exact search is enough at ~500 chunks (added later, see Phase 22).

### Bugs hit and what they taught
- **Character estimate was wrong:** 800 chars was assumed ≈ 200 tokens, but the real max was 265 (> 256).
  Doses, units and abbreviations tokenize densely (~3 chars/token here) → lowered to 600 chars; max is now 211.
- **`psql` failed right after `docker compose up`** → Postgres needs a few seconds to initialise a fresh volume
- **`NameError: connect`** → a script must import everything it uses
- **SQL placeholders:** values go in as `%s` parameters, never f-strings (SQL injection)

## Phase 5 – /search and /ask (Oct 31)

| File | What |
|---|---|
| `app/search.py` | `search(query, k)`: embed the query, order chunks by cosine distance (`<=>`), score = 1 − distance. Returns doc, page, heading, content, score. |
| `app/prompting.py` | System prompt (answer only from sources, cite `[S1]`, copy doses exactly, refuse with `NOT_IN_DOCUMENTS`). `build_messages()` numbers chunks `[S1] (doc, page) HEADING`. `parse_answer()` detects refusal, finds `[S<n>]` tags, maps each to its chunk's doc + page, collects tags pointing to no source in `invalid`. |
| `app/llm.py` | `complete(messages)`: Sarvam chat API, temperature 0, `reasoning_effort` low, 60 s timeout. Raises with Sarvam's own error text on failure. |
| `app/ask.py` | `ask(question)`: search → prompt → LLM → parse. Invalid citations → retry once; still invalid → refuse. Refusals return "I couldn't find this in the guidelines." Sources attached so answers can be checked. |
| `app/main.py` | `GET /search?q=…&k=…`; `POST /ask` with a Pydantic `AskRequest` (question 3–500 characters, otherwise 422). |

### Results
- *"What is the aspirin loading dose?"* → "325 mg [S1][S2]", cited STW_STEMI p.1 and STW_NSTEMI p.1 ✅
- *"Anti-snake venom dose for a krait bite?"* (not in any PDF) → refused ✅
- Same question, two runs, temperature 0: "325 mg [S1][S2]" vs a full sentence.
  Temperature 0 reduces variation but doesn't remove it.

### What `parse_answer` does and doesn't check
- ✅ Every `[S<n>]` points to a real source, then it's converted to doc + page.
  The model never writes page numbers, so it can't invent one.
- ❌ It does **not** check that the cited chunk actually contains the claim
  (a wrong dose with a valid `[S1]` passes). That's measured in evals; a possible
  later check is that every number in the answer appears in the cited chunk.

### Retrieval observations (baseline, vector-only)
- Tenecteplase dose question: right document in the top 5, but the dose chunk isn't in the top 20.
- Query `tenecteplase dose`: top 3 are heart-failure and headache doses.
- An NSTEMI chunk glued the two drug columns ("…90 mg BD Anti thrombotics: 1. Metoprolol…")
  and got the wrong heading ("ANGINA UNLIKELY IF:").
- Causes: small model doesn't understand drug names; mixed-topic chunks; tiny fragments
  ("Yes", "Immediately") rank high. Details in `docs/extraction_audit.md`.
- Not fixed yet: the baseline eval measures it first.

### Bugs hit and what they taught
- **403 with a brand-new key:** an old `SARVAM_API_KEY` in the system environment
  overrode `.env`, because `load_dotenv()` doesn't override by default → `override=True`
- **Sarvam rejects unknown parameters** (`reasoning-effort` vs `reasoning_effort`) → read the error body, not just the status code
- **`json=messages`** sent a bare list → the API body is an object: model, messages, settings
- **Search SQL without parameters** → 3 `%s` placeholders need 3 values `(vec, vec, k)`
- **`(x,)` vs `(x)`:** commas make a tuple, not brackets; only a 1-item tuple needs the trailing comma
- **`{a, b}` without keys is a set, not a dict** → `{"doc_name": a, "page_no": b}`
- **Dicts have no `.append()`** → add a key with `result["sources"] = chunks`
- **`seen[n]` on a set** → sets use `.add(n)` and `in`; `continue` skips to the next iteration
- **Refusal logic inside the retry loop** → it refused after the first failure and never attached
  sources on success; post-processing belongs after the loop

## Phase 6 – Refusal tests and baseline evals (Nov 2)

| File | What |
|---|---|
| `scripts/eval_refusal.py` | Runs only dev questions through `ask()` and counts correct and false refusals. |
| `scripts/eval_retrieval.py` | Measures hit@5, MRR@5, page coverage and all-required-pages@5 by document + page; prints passages for inspection. |
| `scripts/eval_answers.py` | Saves 30 dev answers, citations and sources in formatted JSON; resumes by saved ID. |
| `scripts/eval_judge.py` | Judges 27 answerable responses against references; validates and saves verdicts, skipping completed IDs. |
| `evals/evidence_review.md` | Manual reference-fact coverage review of 8 multi-part dev questions. |
| `evals/answer_review.md` | Manual review of all 27 answerable responses and their cited evidence. |
| `evals/results.md` | Baseline settings, results and limitations. |

### Results
- **Correct refusals: 3/3; false refusals: 7/27.**
- Two refusal runs produced the same counts.
- **Hit@5: 27/27; MRR@5: 0.907.**
- **Mean page coverage@5: 100%; all-required-pages@5: 27/27.**
- Page-level metrics overstate evidence retrieval: q06 passes despite
  missing the answer-bearing chunk.
- Multi-part reference coverage: **full 3/8, partial 4/8, none 1/8**.
- Raw LLM judge: **14 correct, 5 partial, 8 incorrect**.
- All 27 answerable responses manually reviewed; raw verdicts preserved.
- Review found scope penalties (q08, q17), unclear migration detail (q23),
  ambiguous question wording (q34), and unsupported SAH citation linkage (q29).
- q22 substituted special-case targets; q12 required original-PDF checking.
- No adjusted accuracy reported while ambiguities remain.
- Generator and judge: `glm5.3`; no tuning; held-out untouched.

### Bugs hit and what they taught
- **Iterating over `data` yielded keys** → use `data["questions"]`;
  confirmed 30 dev questions before running.
- **Totals updated before metrics; calculations outside the loop**
  → calculate per-question metrics first, then accumulate.
- **Correct page mistaken for complete evidence**
  → inspect required facts, not just document + page.
- **`json.loads(file)`** → use `json.load(file)` for an open file.
- **Appending JSON lists created invalid JSON**
  → save the complete list with `"w"` and `indent=2`.
- **Judge penalized unrequested reference details**
  → manually check question scope and citation support separately.

### Next
- [x] Dev refusal and retrieval baselines.
- [x] Multi-part reference-fact coverage review.
- [x] LLM judging and manual review of all answerable responses.
- [x] Record baseline settings and results in `evals/results.md`.
- [ ] Resolve outstanding label ambiguities before adjusted scoring.
- [ ] Begin measured experiments, one change at a time.

## Phase 7 – Streaming answers (Nov 3)

| File | What |
|---|---|
| `app/llm.py` | Added `stream_complete()`: parses Sarvam SSE events, yields text fragments and closes the response. |
| `app/ask.py` | Added `ask_stream()`: provisional deltas, citation validation, one retry and a final result. Existing `ask()` unchanged. |
| `app/main.py` | Added `POST /ask/stream` with delta, final and error events. |
| `scripts/check_stream.py` | Checks streamed model text. |
| `scripts/check_ask_stream.py` | Checks streamed retrieval and final citations. |
| `scripts/check_stream_retry.py` | Mocks invalid citations to verify retry and final refusal. |

### Results
- Longer answer arrived progressively through curl.
- Answerable question returned mapped citations.
- Unsupported question returned a normalized refusal with no citations.
- Mocked invalid citations triggered one retry, then refusal.
- Deltas are provisional; clients must replace them with the final result
  or discard them on error.
- No retrieval tuning; held-out untouched.

### Bugs hit and what they taught
- **Duplicate pasted functions** → keep one definition of each function.
- **Citation clearing outside the invalid check** → successful retries
  must retain their citations.
- **`return` in a generator** → use `yield` to deliver the final event.
- **Yielding dictionaries to StreamingResponse** → serialize SSE text
  with a blank line between events.
- **DB connection timeout** → start Docker and the Compose database.

## Phase 8 – Caching and usage logging (Nov 3)

| File | What |
|---|---|
| `app/cache.py` | Shared in-memory cache with deep copies; keys include question, k, corpus, models and pipeline version. |
| `app/config.py` | Added `CORPUS_VERSION`; documented in `.env.example`. |
| `app/telemetry.py` | Structured request logs: mode, cache hit, latency, status and error type; separate model-usage logs. |
| `app/ask.py` | Both answer paths reuse finalized cached results; invalid-citation failures aren't cached. Logs success, errors and generator closure. |
| `app/llm.py` | Captures normal/streaming token usage once per attempted call; closes responses in `finally`. |
| `app/main.py` | Logs streaming exceptions and explicitly closes the answer generator. |
| `scripts/check_cache.py`, `scripts/check_ask_cache.py`, `scripts/check_stream_cache.py` | Mock checks for cache isolation and repeated-request reuse. |
| `scripts/check_request_logging.py`, `scripts/check_usage_logging.py` | Mock checks for failures, generator closure, unknown usage and response cleanup. |

### Results
- Repeated requests skip retrieval and generation; cache shared across endpoints.
- Live `/ask`: **4,589 ms uncached, 0.107 ms cached**; 525 tokens on miss.
- Normal and streaming usage logs verified; cache hits make no model call.
- Failure and closure checks passed without database or API calls.
- Unavailable usage is `null`, not zero.
- Cache resets on restart; update corpus/pipeline versions after relevant changes.
- No retrieval tuning; saved baseline unchanged; held-out untouched.

### Bugs hit and what they taught
- **Timer outside function** → measured time since import; start per request.
- **Empty choices skipped streaming usage** → capture usage before that check.
- **Cached questions hid usage logs** → test an uncached request.
- **Sarvam overload/timeouts** → inspect provider errors and server tracebacks;
  increasing the timeout alone did not resolve overload.
- **1,024 output tokens, 1,023 reasoning tokens** → a successful HTTP response
  can still exhaust the generation budget.
- **List-iterator mock lacked `.close()`** → use a generator mock for closure tests.

### Limitations / next
- Cache is process-local and currently unbounded.
- Incomplete-generation validation remains pending.
- Stream closure was mock-tested; HTTP disconnect detection may wait for
  a blocking provider read. Immediate disconnect handling is not verified.
- Next planner task: timeouts, exponential-backoff retries and model fallback.

## Phase 9 – Timeouts, retries and fallback (Nov 4)

| File | What |
|---|---|
| `app/llm.py` | Explicit connection/read timeouts, bounded retries, exponential backoff and model fallback for normal and streaming calls. |
| `app/config.py`, `app/cache.py` | Fallback model setting included in cache keys. |
| `scripts/check_retries.py`, `scripts/check_fallback.py` | Mock checks for retry limits, HTTP errors, fallback and interrupted streams. |
| `scripts/check_fallback_model.py` | Direct fallback-model compatibility check. |

### Results
- Timeout: 10 seconds to connect, 60 seconds between received data.
- Maximum three attempts per model; waits of 1 and 2 seconds.
- Retries timeouts, connection errors and HTTP 429/500/502/503/504.
- Authentication errors do not trigger retries or fallback.
- Streaming retries/fallback stop once text has been sent.
- Retry and fallback mock checks passed; fallback model direct call worked.
- Response cleanup and per-attempt usage logging retained.
- No retrieval tuning; held-out untouched.

### Bugs hit and what they taught
- **Return inside the stream loop** → end only after processing all events.
- **Retry tests called the fallback wrapper** → test single-model helpers separately.
- **Missing model default** → preserve existing calls through a wrapper.

### Limitations / next
- Timeouts apply per attempt, not to the whole request.
- Incomplete-stream detection remains pending.
- Next planner task: frontend.

## Phase 10 – Frontend and citation highlighting (Nov 4–5)

| File | What |
|---|---|
| `frontend/src/App.tsx`, `App.css` | Editorial Brief interface: question form, streamed answers, citations, library and responsive source drawer. |
| `frontend/src/api.ts` | Reads SSE delta, final and error events; discards provisional text on failure. |
| `frontend/src/PdfPage.tsx` | PDF reader with page navigation, zoom, expanded view and selected-passage highlighting. |
| `frontend/scripts/build_source_locations.py` | Generates original PDF character coordinates for all 494 chunks across 14 documents. |
| `frontend/src/corpusSourceLocation.ts`, `vite.config.ts` | Matches citations by document, page, heading and content; checks PDF hashes against the location index. |

### Results
- **28 frontend tests and production build passed.**
- Five independent reviewers passed the same unchanged final candidate.
- Live checks passed: streamed answers, citation navigation, refusal,
  repeated-question caching and API error display.
- All four distinct citations in a live DKA answer highlighted their passages.
- Cross-document citations opened and highlighted the matching PDFs.
- Mobile highlighting checked at 390px without horizontal overflow.
- Removed the connecting arrow; clicking a citation selects its PDF passage.
- Local PDF import supports preview only.
- No retrieval tuning or evaluation-data changes; held-out untouched.

### Bugs hit and what they taught
- **PDF.js text order differed from ingestion**
  → use coordinates from the original PyMuPDF extraction.
- **Matching removed Unicode comparison symbols**
  → preserve operators, decimals and dose ranges; add regression tests.
- **Different citations can share a document and page**
  → locate by heading and complete source content as well.

### Limitations / next
- Highlights locate retrieved text; they do not prove claim support.
- Regenerate the frontend location index after corpus or chunking changes.
- Searchable PDF uploads are deferred; not required for current work.
- Next planner task: hosted PostgreSQL + pgvector using Supabase.

## Phase 11 – Hosted PostgreSQL with Supabase (Nov 5)

| Configuration | What |
|---|---|
| Supabase | Project in Singapore; Data API and automatic table exposure off, automatic RLS on. |
| SQL Editor | Enabled pgvector in `extensions`; created `documents` and `chunks`. |
| `.env` | Session-pooler connection with SSL; password URL-encoded. Docker URL preserved separately. |

### Results
- Existing Python connection and pgvector registration succeeded.
- Re-ingestion completed; SQL counts confirmed **14 documents, 494 chunks**.
- Restarted FastAPI; `/health` returned `{"status":"ok"}`.
- Frontend requests reached the Supabase-backed pipeline.
- No retrieval tuning; held-out untouched.

### Observations
- A multi-part DKA question retrieved stopping criteria but missed starting
  dose and adjustment instructions.
- Provisional streamed text was replaced by a final refusal.
- Hosting works; retrieval completeness remains a known baseline limitation.

### Next
- [ ] Deploy FastAPI and the frontend.
- Searchable PDF uploads remain deferred.

## Phase 12 – Backend and frontend deployment (Nov 5)

| Service / file | What |
|---|---|
| Render | FastAPI on Free compute, using CPU-only PyTorch and one worker. |
| Vercel | React/Vite frontend at https://medirag-desk.vercel.app/. |
| `frontend/vercel.json` | Proxies `/api` requests to https://medirag-3xvf.onrender.com/. |

### Results
- Render and Vercel-proxied `/health` returned `{"status":"ok"}`.
- Live answer returned with a working PDF citation and passage highlighting.
- Unsupported question refused with no stale citations or highlights.
- Deployment smoke checks passed; load testing is not completed.
- Replaced the BEFAST example with the potassium-in-DKA question verified through the deployed API.
- No retrieval tuning; held-out untouched. Searchable uploads remain deferred.

## Phase 13 – Dev baseline finalization (Nov 6)

### Results
- Restored aggregate retrieval evaluation; rerun matched the baseline:
  hit@5 27/27, MRR@5 0.907, page coverage and all-required-pages@5 100%.
- Final manual results: **15 correct, 4 partial, 8 incorrect**.
- q08/q17: partial → correct for asked scope; q23: correct → partial
  for unclear pain migration. Raw judge verdicts preserved.
- Added README results table and updated DESIGN evaluation status.
- No tuning or question changes; held-out untouched.

## Phase 14 – Hybrid retrieval experiment (Nov 6)

| File | What |
|---|---|
| `app/lexical.py` | Cached BM25 index over chunk headings and content. |
| `app/search.py` | Preserved vector search; added hybrid search with RRF. |
| `scripts/check_lexical.py` | Inspects keyword/hybrid results independently. |

### Results
- Hybrid: 20 candidates per method, equal-weight RRF with constant 60.
- Hit@5 remained 27/27; MRR@5 increased from 0.907 to 0.915.
- q06 dose passage appeared at BM25 rank 3 but was lost after fusion.
- q28 evidence coverage regressed from full to partial.
- Configuration not adopted; app and evaluator retain vector search.
- Full hybrid answer evaluation not run; held-out untouched.

### What it taught
- Better page-level MRR can hide worse answer-bearing evidence.
- RRF can favour chunks appearing in both lists over a useful
  chunk retrieved by only one method.

## Phase 15 – Short-chunk filter experiment (Nov 6)

### Built
- Separate vector search excluding trimmed content under 30 characters.
- Separate saved answers, judge results and manual review; baseline preserved.
- Experiment runner bypasses answer caching.

### Results
- MRR@5: 0.907 → 0.926; hit@5 unchanged at 27/27.
- All-required-pages@5: 27/27 → 26/27; q26 lost a fragment-only page match.
- Multi-part evidence: 3 full, 5 partial, 0 none; q32 improved.
- Correct refusals: 3/3; false refusals: 7/27 → 6/27.
- Manual answers: 15/4/8 → 16/4/7; all 27 reviewed.
- q35 judge inconsistency corrected manually; raw verdict preserved.

### Decision
- Not adopted yet: q30/q34 answer gains occurred with unchanged sources.
- q06 remains unresolved; q32 still refused despite more evidence.
- App retains vector baseline; held-out untouched.

## Phase 16 – Cross-encoder reranking experiment (Nov 6)

### Built
- CPU cross-encoder reranks 20 original vector candidates into top 5.
- Separate retrieval/answer/judge runners and saved results.
- Local warm-retrieval latency comparison.

### Results
- MRR@5: 0.907 → 0.944; hit@5 and page coverage remain 100%.
- Multi-part evidence: 3/4/1 → 4/4/0 (full/partial/none).
- q30 gains timing/transfer evidence; q32 gains partial evidence.
- q29 loses useful evidence and regresses to refusal.
- Correct refusals: 3/3; false refusals: 7/27 → 4/27.
- Manual answers: 15/4/8 → 21/2/4; all 27 reviewed.
- Warm median retrieval: 839.9 → 1166.6 ms on laptop.
- Raw judge results and baseline artifacts preserved.

### Decision
- Reranking is the preferred candidate; app still uses vector baseline.
- Finalize configuration before held-out evaluation.
- Render latency/memory not established; held-out untouched.

## Phase 17 – Held-out evaluation (Nov 6)

### Results
- Ran frozen reranked configuration on 10 held-out questions.
- Retrieval: hit@5 8/8, MRR@5 1.000, mean page coverage 93.8%,
  all-required-pages@5 7/8.
- Correct refusals: 2/2; false refusals: 3/8.
- Raw judge and manual review: 5 correct, 0 partial, 3 incorrect.
- Reviewed all 8 answerable responses and cited passages.
- q20/q31/q33 refused with required evidence missing.
- q31 lacked the sepsis page and both discharge-criteria lists.
- q10 accepted as listing options; “and” versus “or” ambiguity recorded.
- Saved answers, judge outputs and manual review separately.

### Decision
- No tuning after inspecting held-out results.
- Perfect page-level ranking does not establish complete evidence.
- Deployed app remains on vector baseline; reranking not shipped.

## Phase 18 – Reranker memory checks (Nov 7)

### Results
- Tested CPU-only Linux Docker container: 512 MiB limit, swap disabled.
- Batch size 1 reduced post-retrieval anonymous memory:
  480.3 → 363.6 MiB in separate smoke runs.
- Dev retrieval metrics unchanged: MRR@5 0.944, hit@5 27/27.
- Single-worker HTTP /ask and /ask/stream completed with reranking.
- Streaming reached final event; container remained running, no OOM kill.
- Post-request Docker stats: 434.1 MiB normal, 436.1 MiB streaming.
- These are snapshots, not peak measurements or concurrent-load tests.

### Next
- Connect selected reranker to the app and invalidate old answer caches.
- Verify on Render; local Docker success does not establish hosted capacity.

## Phase 19 – Connect reranking to the app (Nov 7)

### Built
- Default search now calls reranked retrieval through a lazy import.
- Baseline evaluator explicitly retains vector-only search.
- Cache pipeline version changed to v2-reranked.

### Results
- Local /ask returned classification, timing and transfer with citations.
- First request missed cache; repeated request hit cache.
- Uncached /ask/stream reached final with citations.
- Reranker uses batch_size=1; dev retrieval metrics unchanged.

### Next
- Commit code and docs separately.
- Deploy and verify on Render; live app has not been updated yet.

## Phase 20 – Deploy reranking and limit CPU threads (Nov 7)

### Results
- Deployed reranked retrieval and v2-reranked cache version.
- Initial hosted retrieval-only probe took 73.3 seconds.
- Added Render environment settings:
  OMP_NUM_THREADS=1 and MKL_NUM_THREADS=1.
- After redeployment: first probe 18.5 s; warm probes 8.5 s and 8.2 s.
- Both warm probes returned the same ranked chunk IDs.
- User confirmed live frontend question checks work.
- Timings exclude Sarvam generation; concurrent load not tested.

### What it taught
- Passing a memory limit does not establish acceptable CPU performance.
- Docker memory tests did not reproduce Render Free's 0.1 CPU allocation.

## Phase 21 – Fresh 50-question evaluation (Nov 7)

- Froze 30 direct, 10 multi-part and 10 unanswerable questions before generation;
  preserved the original 40-question evaluation and production configuration.
- **82.5% answer correctness (33/40)**; **10/10 correct refusals**; MRR@5 **0.951**.
- LLM judging and assistant review agreed; seven failures were false refusals
  with incomplete retrieved evidence. No completed answers were rerun.
- Saved questions, evidence, hashes, outputs and reviews in `evals/fresh50/`;
  runner: `scripts/eval_fresh50.py`. Total evaluation coverage: **90 questions**.
- Supplementary same-corpus score, not a replacement for the old held-out result
  or independent clinical validation.

## Phase 22 – HNSW vector indexes (Nov 20)

| File / config | What |
|---|---|
| Supabase SQL Editor | Created two HNSW indexes on `chunks.embedding` (cosine, `m = 16`, `ef_construction = 64`): one full, one partial (`WHERE char_length(trim(content)) >= 30`) for the length-filtered search. |
| `db/schema.sql` | Added both `CREATE INDEX IF NOT EXISTS` statements so a fresh database gets them. |
| `app/search.py` | Sets `hnsw.ef_search = 100` per query with `SET LOCAL`, inside a transaction. |
| `scripts/test_hnsw.py` | Runs both search functions on a test query: result count, timing, top hits. |

### Results
- `EXPLAIN ANALYZE`: planner chose `Index Scan using chunks_embedding_hnsw_filtered`.
- Recall against exact search (`enable_indexscan = off`): **20/20** on 10 test chunks.
- Dev retrieval unchanged: hit@5 27/27, MRR@5 **0.907** (vector) and **0.944** (reranked).
- Answer correctness not re-run, since retrieval results are identical.
- No retrieval tuning; held-out untouched.

### What it taught
- The planner picks the index on its own; no query change was needed. It only
  works if the query operator (`<=>`) matches the index operator class
  (`vector_cosine_ops`), and a partial index needs the same `WHERE` as the query.
- `ef_search` is a per-query setting; `m` and `ef_construction` are fixed when
  the index is built.
- At 494 chunks the speedup is negligible. This prepares for a larger corpus and
  supersedes the "no HNSW index" decision in Phase 4.