# MediRAG – Design

## Goal

Answer clinical questions using only official ICMR treatment guidelines,
with document/page citations. Refuse when retrieved evidence is insufficient.

This is a retrieval prototype, not a validated clinical tool. A refusal may
reflect missing retrieval evidence rather than missing guidance.

## Data

- 14 ICMR Standard Treatment Workflow PDFs; 15 pages in total.
- `data/sources.csv` records official URLs and guideline editions.
- Main extraction challenge: flowcharts, columns and tables can separate
  conditions from their instructions.

## Ingestion

1. **Extract:** PyMuPDF text blocks with document, page and coordinates.
   Normalise ligatures/whitespace and remove boilerplate.
2. **Audit:** compare extraction against original PDFs; record unsupported
   material in `docs/extraction_audit.md`.
3. **Chunk:** group aligned blocks into flowchart boxes, attach nearby headings
   and split oversized groups. Maximum **600 characters**, **no overlap**,
   never crossing pages.
4. **Embed:** heading + content using `all-MiniLM-L6-v2`:
   **384 dimensions**, 256-token limit, current maximum 211 tokens.
5. **Store:** rebuild the corpus in one transaction. Current result:
   **14 documents, 494 chunks**.

Grouping and heading assignment are heuristics and can produce incorrect
associations. Token limits are checked explicitly during ingestion.

## Storage

PostgreSQL + pgvector:

```text
documents(id, name, source_url, edition, pages)
chunks(id, document_id, page_no, heading, content, embedding vector(384))
```

Chunks reference documents with cascading deletion.

Two HNSW indexes on `chunks.embedding` (cosine, `m = 16`,
`ef_construction = 64`), defined in `db/schema.sql`:
- a full index, used by plain vector search;
- a partial index (`WHERE char_length(trim(content)) >= 30`), used by the
  length-filtered search. A partial index is only used when the query repeats
  its `WHERE` exactly.

The planner picks them automatically when the query orders by `<=>` (the
operator must match the index's `vector_cosine_ops`). Each query sets
`hnsw.ef_search = 100`, above the default of 40 and well above the 20
candidates retrieved. At 494 chunks the speedup is negligible and exact
search was sufficient; HNSW was added to prepare for a larger corpus.
Checked against exact search: top-20 recall 20/20 on 10 test chunks, and dev
retrieval metrics unchanged.

## Retrieval

- Embed the question with the same model.
- Retrieve candidates ordered by cosine distance (`<=>`) using the HNSW index.
- Displayed similarity = `1 − cosine distance`.

HNSW search is approximate. Recall against exact search is the check to repeat
after corpus growth or any change to the index settings.

Known weaknesses: exact drug names/doses can be missed, tiny fragments rank
highly, and correct page retrieval does not guarantee complete evidence.

Completed pipeline experiments, measured one at a time:
1. BM25 + vector search with Reciprocal Rank Fusion: not adopted;
   useful evidence regressed despite slightly higher page-level MRR.
2. Excluding chunks under 30 characters: not adopted; answer gains were
   not attributable to filtering in the single saved run.
3. Cross-encoder reranking: selected for frozen evaluation. Vector search
   retrieves 20; `cross-encoder/ms-marco-MiniLM-L6-v2` on CPU scores
   question + content pairs and keeps 5, without a score threshold.

The deployed app uses HNSW vector top 20 → cross-encoder reranking → top 5,
with inference `batch_size=1` to reduce temporary memory use.
Alternative chunk sizes were not tested. No model weights were fine-tuned.

## Answering

- Send numbered sources `[S1]…[S5]` and the question to the configured Sarvam model.
- Require source-only answers, accurate doses/units and citation tags.
- Map tags to document/page metadata in code.
- Retry invalid tags once; refuse if they remain invalid.
- Convert `NOT_IN_DOCUMENTS` into a consistent refusal message.
- Temperature 0 reduces variation; it does not guarantee identical output.

Valid tags locate sources but do not prove that those sources support the claims.

### Streaming and resilience

- SSE text is provisional; the final result replaces it.
- Errors/cancellation discard provisional text and stale citations.
- Normal and streaming requests share a process-local answer cache.
- Cache keys include question, retrieval settings, corpus and model/pipeline versions.
- Log request outcomes, latency, cache hits and available token usage.
- Retry eligible failures with bounded exponential backoff, then model fallback.
- No retry or model switch after streaming answer text has been emitted.

Limits: cache is unbounded; incomplete-generation detection remains pending.

## API

| Method | Path | Input | Output |
|---|---|---|---|
| GET | `/health` | none | Database connectivity status |
| GET | `/search` | Query parameters: `q`, `k` | Ranked chunks and metadata |
| POST | `/ask` | `{question}` | Answer, refusal, citations, invalid tags and sources |
| POST | `/ask/stream` | `{question}` | SSE `delta`, `final` and `error` events |

Citations use `{doc_name, page_no}`. The frontend uses a local document catalog;
`/documents` is not implemented.

## Frontend

- React + TypeScript + Vite; Editorial Brief interface.
- Streamed answers, workflow library and responsive source drawer.
- PDF reader with page navigation, zoom and expanded view.
- Each citation opens its document/page and highlights its retrieved passage.
- A frontend index maps all 494 chunks to original PyMuPDF character coordinates.
  Lookup uses document, page, heading and content; PDF hashes detect stale indexes.
- Regenerate the index after corpus or chunking changes.
- Unlocatable text retains page access without an invented highlight.
- Highlights locate retrieved text; they do not independently verify claims.
- Saved examples are labelled separately from live answers.
- PDF imports provide local preview only.

## Evaluation

40 questions: 25 direct, 10 multi-part, 5 unanswerable.

- **30 dev:** used for development and pipeline tuning.
- **10 held-out:** evaluated after the reranked configuration was frozen;
  no subsequent tuning against these results.

Measure:
- Hit@5, MRR@5, page coverage and all-required-pages@5.
- Fact-level evidence coverage, answer accuracy and citation support.
- Correct and false refusals, reported as counts.

Baseline: **vector-only, chunks ≤600 characters, no overlap, top 5**.
Dev results and manual reviews are in `evals/results.md`. Raw judge verdicts
are preserved alongside finalized manual results: 15 correct, 4 partial
and 8 incorrect out of 27 answerable dev questions.

Selected reranker dev manual results: **21 correct, 2 partial, 4 incorrect**.
Held-out manual results: **5 correct, 0 partial, 3 incorrect** out of 8
answerable questions; **2/2 correct refusals**, **3/8 false refusals**.
Held-out hit@5 was 8/8, MRR@5 1.000, mean page coverage 93.8% and
all-required-pages@5 7/8. Wording caveats and failures are recorded in
`evals/heldout_answer_review.md`; raw judge results remain preserved.

After HNSW indexing, dev retrieval was re-run: hit@5 27/27 and MRR@5 0.907
(vector) and 0.944 (reranked), identical to the earlier results. Answer
correctness was not re-run because retrieval output is unchanged.

Page-level scores can overstate performance because most PDFs have one page.
Change one retrieval component at a time and record every result.

## Hosting

- **Database hosted on Supabase in Singapore.**
- pgvector enabled in the `extensions` schema.
- FastAPI uses the session pooler over SSL with server-side credentials.
- Hosted counts verified: **14 documents, 494 chunks**.
- Python connection, pgvector registration, health and retrieval checks passed.
- Data API and automatic table exposure off; automatic RLS selected.
- Docker remains available for local development.
- FastAPI deployed on Render Free: https://medirag-3xvf.onrender.com/.
- Render CPU threading: `OMP_NUM_THREADS=1` and `MKL_NUM_THREADS=1`.
- Frontend deployed on Vercel: https://medirag-desk.vercel.app/.
- Vercel proxies `/api` to Render; deployed health, answer, refusal and citation highlighting checks passed.

## Deferred

- Searchable PDF uploads: backend ingestion endpoint and frontend integration.
- OCR, additional documents, user accounts and chat history.
- Clinical use without further validation.

History and verification: `docs/BUILD_LOG.md`.
Setup: `README.md` and `frontend/README.md`.