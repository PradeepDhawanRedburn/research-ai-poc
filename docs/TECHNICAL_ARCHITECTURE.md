# Technical architecture

*For engineers and architects. Decisions and alternatives: [DESIGN.md](DESIGN.md). Operations: [RUNBOOK.md](RUNBOOK.md).
Business view: [EXECUTIVE_OVERVIEW.md](EXECUTIVE_OVERVIEW.md).*

## 1. Scope and principles

Question answering over Word research reports whose answers live in charts, tick/cross matrices and pictures.

1. **One system of record.** A single Blob container (or a local folder) holds all inputs, derived artefacts and
   evaluation runs. Indexes and Chroma collections are derived and rebuildable.
2. **Convert once, answer cheaply.** Expensive understanding (chart digitisation, vision) happens at ingest and is
   cached by content hash and prompt version.
3. **Exact data beside searchable text.** Markdown for retrieval, a facts file for exact lookups.
4. **Same questions, same judge, every route.** Two arms x two modes x two engines are comparable by construction.
5. **No local paths in any index.** Pictures are referenced by store key.

## 2. System context

```mermaid
flowchart LR
    Analyst["Analyst"] -->|upload .docx| Store[("Blob container<br/>system of record")]
    User["User / presenter"] --> App["Streamlit app"]
    CLI["CLI<br/>python -m research_qa"] --> Store
    App --> QA["research_qa"]
    CLI --> QA
    QA <--> Store
    QA --> Search["Azure AI Search<br/>knowledge bases"]
    QA --> Chroma[("Chroma<br/>local, derived")]
    QA --> Foundry["Azure OpenAI / Foundry<br/>chat, vision, embeddings,<br/>agents"]
    Search --> Foundry
    Entra["Microsoft Entra ID"] -.auth.-> QA
```

## 3. Concepts

| Concept | Values | Meaning |
|---|---|---|
| **Arm** | `word`, `markdown-plus` | Input format. `word` = commodity baseline (Azure Blob ingestion, or stock MarkItDown under langchain). `markdown-plus` = our extraction with facts, assets, vision |
| **Mode** | `agentic`, `single-pass` | `agentic`: planning loop with tools. `single-pass`: one retrieval + one completion (streams tokens). Rows stored under the old names `agent`/`direct` are read as the new names |
| **Engine** | `azure`, `langchain` | `RETRIEVAL_BACKEND`. `azure`: AI Search knowledge bases + Foundry agents. `langchain`: Chroma (vector + BM25, RRF) + a LangChain tool-calling loop |

```mermaid
flowchart TB
    subgraph Engines
        direction LR
        AZ["azure<br/>AI Search KB + Foundry agent"]
        LC["langchain<br/>Chroma + LangChain"]
    end
    subgraph Arms
        direction LR
        W["word"]
        M["markdown-plus"]
    end
    subgraph Modes
        direction LR
        AG["agentic"]
        DI["single-pass"]
    end
    Engines --- Arms --- Modes
```

## 4. Store layout

```
<container>/
  raw/<doc>.docx               input (upload)
  markdown/<doc>.md            Markdown+ with metadata front matter
  assets/<doc>/<sha>.png       pictures rasterised once, named by content hash
  facts/<doc>.json             chart series, matrix cells, picture facts
  chunks/<doc>.jsonl           retrieval chunks with context header
  descriptions/<sha>.json      vision output cache (per picture and prompt version)
  graph/<doc>.json             graph fragment: metadata, analysts, companies, sectors, figures, passage ids
  manifest.json                per report: counts, timings, warnings
  acl.json                     optional access list
  eval/<run>/rows.jsonl, report.md, summary.json, baseline-k<k>.md
```

`research_qa/storage.py` exposes one `Store` API with Blob and local-folder implementations.

## 5. Ingest flow

```mermaid
flowchart TB
    RAW["raw/doc.docx"] --> EXT["src/research_ingest<br/>OOXML extractor"]
    EXT --> |reading order, headings,<br/>tables + spans, figure grids| MODEL["Canonical model"]
    EXT --> |native chart XML| NATIVE["Series (exact)"]
    EXT --> |EMF drawings| DIG["Digitiser<br/>vector -> series<br/>quality gate"]
    EXT --> |Wingdings glyph + colour| MAT["Matrix states"]
    EXT --> |images by sha| IMG["Pictures"]
    DIG -- doubtful reading --> IMG
    IMG --> VIS["Vision model<br/>JSON: items, numbers,<br/>text, table, summary"]
    VIS --> CACHE[("descriptions/ cache")]
    MODEL --> MD["markdown/doc.md<br/>(MarkItDown plugin)"]
    NATIVE --> FACTS["facts/doc.json"]
    DIG --> FACTS
    MAT --> FACTS
    VIS --> FACTS
    MODEL --> CH["Chunker"]
    VIS --> CH
    CH --> CHUNKS["chunks/doc.jsonl"]
    MD & FACTS & CHUNKS --> MAN["manifest.json"]
```

Key behaviours (`research_qa/ingest/`):

| Step | Detail |
|---|---|
| `convert.py` | Word to canonical model; rasterises pictures to `assets/`. MarkItDown is the public interface, the research plugin (`research_ingest.markitdown_plugin`) does the Word step. Metadata reads the SharePoint `documentManagement` block from any `customXml/item*.xml`; it overrides heuristics, records `metadata_sources`, and warns when absent or malformed |
| Chart digitisation | Excel charts pasted as EMF are vector drawings; named series with positions and confident axis alignment are read from geometry. Unnamed, duplicate, positionless, undated, sign-conflicting or lower-confidence readings are withheld and routed to vision; failed check names appear in the report manifest. `chart-report` summarizes paired native/digitised error as median, p90 and max percentage of digitised axis range, or reports N/A when the store has no paired points |
| `describe.py` | Vision prompt v3 returns fixed JSON (items with printed text and counts, labelled numbers, printed text, table transcription, summary). Cached per picture hash + prompt version; `--vision auto|all|none` |
| `facts.py` | Native series, digitised series (marked approximate), matrix cells, picture facts; every figure/table fact carries its stable `figure_id` and printed `figure_label` |
| `chunks.py` | Prose grouped by section up to 1,800 chars; a table is one chunk (row-group split with header repeat if long); a figure is one chunk (caption, description, compact series summary, source); metadata block is a chunk; every figure/table chunk carries its stable `figure_id` and printed `figure_label`; each chunk has a context header (doc id, title, date, analysts, companies, sectors, publication type/date, section, figure) |
| `pipeline.py` | Idempotent: skips reports already in the manifest unless `--force`; `--doc` selects reports |
| `reconcile.py` | The only deletion path: removes outputs and index/Chroma chunks for documents no longer in `raw/` |

## 6. Indexing and retrieval

### 6.1 Azure engine

```mermaid
flowchart LR
    RAW["raw/*.docx"] --> KSB["Blob knowledge source<br/>(Azure cracking, chunking,<br/>embeddings, image verbalisation)"]
    KSB --> KBW["Knowledge base: word"]
    CHUNKS["chunks/*.jsonl"] --> EMB["Embed<br/>text-embedding-3-large"]
    EMB --> IDX["Markdown+ index<br/>vector + semantic + filters"]
    IDX --> KSI["Index knowledge source"] --> KBM["Knowledge base: markdown-plus"]
    KBW & KBM --> MCP["MCP endpoint<br/>retrieve"]
    MCP --> AG["Foundry agent (agentic) / single-pass"]
```

- Markdown+ index: `page_chunk`, vector `page_embedding_text_3_large` (HNSW), semantic config, filterable `doc_id`, `date`,
  `kind`, `figure`, `analysts`, `companies`, `sectors`, `publication_type`, `published_date`, plus `assets` (store keys),
    `figure_id`, `figure_label`, `has_facts`, `acl`. Chroma stores the same fields; collection-valued metadata is membership-filtered on the dense
  candidate set and the BM25 leg, so chunks predating these optional fields still load with empty values.
- The Word arm index is created and filled by the service. Limitation: files above the tier's cap (16 MB on Basic)
  are skipped. This is a finding about the commodity path; `word-sync` shows per-document results.
- Foundry agents are created per arm (`agents`), each with its MCP connection (`up` does sources, bases and agents).

### 6.2 LangChain engine

- One Chroma collection per arm (`research-<arm>`, cosine), under `CHROMA_DIR`.
- Hybrid retrieval: vector search and BM25 (tokeniser preserves `Fig 27`, `2030`, `CCEP`), 30 candidates each,
  reciprocal rank fusion (k=60). Optional figure boost and Cohere reranker (`RERANKER=cohere`), each an A/B flag
  recorded in every evaluation run.
- The Word arm is the stock MarkItDown conversion (no plugin, no vision, no facts). Size is not a limit.
- One locked Chroma client per process (client construction is not thread-safe and the UI asks arms in parallel).

### 6.3 Graph (both engines, optional)

`GRAPH_BACKEND=none|memory|neo4j` (default `none`). `research_qa/graph/`, design in
[specs/001-add-graph-database](../specs/001-add-graph-database/).

- **Content.** Built only from what ingest already extracts, with no model calls:
  - nodes: reports, edition series, analysts (keyed by e-mail), companies (by ticker), sectors, figures and passages;
  - links: `AUTHORED_BY`, `COVERS` (rating and target), `IN_SECTOR`, `IN_SERIES`, `NEXT_EDITION`, and
    `SAME_FIGURE_AS` for the same chart in consecutive editions even when its number changed.
- **Derived.** Ingest writes `graph/<doc>.json`. `index` loads the fragments and recomputes series, editions and
  same-figure links over all of them (`--reset` rebuilds, `--graph-only` skips the search index). Reports ingested
  before fragments existed get one built from the store. `reconcile` removes a deleted report, and `status` compares
  the graph with the store.
- **Answering (Markdown+ only).**
  - Single-pass: the question is matched against series, analysts, companies/tickers and sectors. Reports it links to
    that retrieval missed are searched by `doc_id` (at most `GRAPH_EXPAND_PER_DOC` passages each, `GRAPH_EXPAND_MAX`
    in total). When a series is named, the same figure in the other edition is added by chunk id.
  - Agentic: an `explore_graph` tool on both engines. On the azure engine, re-run `agents` after changing
    `GRAPH_BACKEND`.
  - A `graph` step records the followed links.
- **Access and failure.** Reports hidden by `acl.json` never appear in graph results. An unreachable backend adds
  `graph skipped: ...` to the answer's errors, and the answer continues without the graph.
- **Backends.**
  - `memory` loads itself from the store on first use.
  - `neo4j` is any Neo4j 5+ server; locally use the `docker run` line in `.env.example`. Nodes carry the label
    `GraphNode`, and only those nodes are touched.
- **Evaluation.** The setting is recorded in every evaluation run (`graph`, `graph_expand_*`), so runs with and
  without the graph compare on the Scorecard page.

## 7. Answering flows

### 7.1 Single-pass mode

```mermaid
sequenceDiagram
    participant U as Caller
    participant D as ask_single_pass
    participant R as Retrieval
    participant L as Chat model
    U->>D: question, arm, principals
    D->>R: retrieve(question, max_docs, ACL filter)
    R-->>D: passages (+ store keys of pictures)
    opt SINGLE_PASS_IMAGES=1
        D->>D: attach pictures behind top figure passages
    end
    D->>L: instructions + passages + question (stream)
    L-->>D: tokens, usage
    D-->>U: Answer (text, passages, tokens, seconds)
```

### 7.2 Agentic mode (Markdown+ arm)

```mermaid
sequenceDiagram
    participant U as Caller
    participant A as Agent (Foundry or LangChain loop)
    participant K as Knowledge base / retriever
    participant T as Tools
    U->>A: question
    loop until answer, bounded rounds
        A->>K: planned search
        K-->>A: passages
        opt exact value or state needed
            A->>T: lookup_facts(doc, figure, series, x)
            T-->>A: values from facts/
        end
        opt answer depends on a picture
            A->>T: inspect_figure(chunk id)
            T-->>A: vision reading of assets/ picture
        end
    end
    A-->>U: Answer with citations, steps, tool calls, tokens
```

- Both arms share model, reasoning effort and base instructions (`agent/foundry.py`). Common rule: never answer from
  own knowledge; unanswerable questions return exactly `The documents do not say.`
- Tools exist only for Markdown+ because their data does not exist for the Word arm.
- `agent/ask.py` is the single entry point (`ask`) and `run_parallel` runs arms concurrently for the UI.
- Every answer is an `Answer` (`schema.py`): text, passages, steps, tool calls, tokens by kind (input, output,
  reasoning, vision), seconds by phase, errors.

## 8. Access control

`research_qa/acl.py`. `acl.json`: `{"default": ["public"], "docs": {"<doc>": ["group:x", "user:y"]}}`.

```mermaid
flowchart LR
    ACL["acl.json"] --> IDX["index: ACL copied onto each chunk"]
    P["PRINCIPALS (.env) or caller"] --> Q["query time"]
    IDX --> Q
    Q --> F1["Azure: OData filter on acl"]
    Q --> F2["Chroma: post-filter"]
    Q --> F3["facts tool: same check"]
```

No `acl.json` means everything is public. Chunks indexed before the file existed count as public until `index`;
`status` flags it. Principals come from configuration, not from a verified identity token yet (see next steps).

## 9. Evaluation

```mermaid
flowchart LR
    G["golden/questions.yaml<br/>122 verified"] --> RUN["eval runner<br/>arm x mode"]
    RUN --> ASK["ask()"]
    ASK --> J["Judge model<br/>one prompt, one scale"]
    ASK --> EV["Evidence retrieved?"]
    J & EV --> ROWS["eval/run/rows.jsonl"]
    ROWS --> REP["report.py<br/>summary + Markdown"]
    ROWS --> BASE["report --run --k<br/>recall@k, p50/p95"]
    REP & BASE --> UI["Scorecard page"]
    G --> RET["retention<br/>no model: evidence in Markdown+"]
```

- Question types: text_fact, table_lookup, image, chart_native, chart_picture, symbol_matrix, relationship,
    cross_document, unanswerable, temporal_change, analyst_view, metadata_filter, multi_doc_aggregate,
    wrong_edition_trap ([golden_set.md](golden_set.md)). Golden entries carry `source_of_truth` (`pdf_analyst`,
    `word_engineer`, `extractor_output`) plus optional `verified_by` and `verified_on`; the current 122 questions are
    explicitly marked `extractor_output`.
- `report --run --k` presents three separate layers: extraction evidence coverage over Markdown+ and structured facts,
    retrieval recall@k, and answer-judge scores. Wilson 95% intervals are shown for accuracy and recall. Exact paired
    McNemar tests report strict and lenient results; p ≥ 0.05 is labelled not significant.
- Runs record corpus size, optional distractor document IDs and retrieval flags. `calibration-sample` exports a
    type-stratified answered-row CSV; `calibration-report` calculates percent agreement and Cohen's kappa. Retention
    honours cross-document `docs` and warns that extractor-output retention is not independent verification.
- Run options: `--resume`, `--redo`, `--ids`, `--types`, `--limit`. Name runs by engine.
- `tests/`: baseline-report unit tests and a synthetic-fixture loss report ([audit/02-loss-report.md](audit/02-loss-report.md)).

## 10. Application

| File | Page |
|---|---|
| `app/Overview.py` | Question, latest scorecard per arm, pipeline figure, reports in store |
| `app/pages/1_Ask.py` | Four tiles in parallel threads, streaming for single-pass, follow-ups, eight golden one-click questions |
| `app/pages/2_Scorecard.py` | Run selection, by type, run vs run, per-question with judge reason |
| `app/pages/3_Reports.py` | Figures redrawn from facts, pictures + descriptions, Markdown, passages, Word-arm view |

## 11. CLI reference

| Command | Purpose |
|---|---|
| `upload <files>` | copy .docx into `raw/` |
| `ingest [--doc] [--vision] [--force] [--publish-container] [--publish-dry-run]` | Word to Markdown+, assets, facts, chunks, manifest; optionally publish root Markdown plus per-report canonical, metadata, facts, chunks, manifest, and assets to an existing container |
| `index [--reset] [--doc] [--arm] [--graph-only]` | azure: push Markdown+ index; langchain: build Chroma; then load the graph when `GRAPH_BACKEND` is set |
| `knowledge`, `agents`, `up`, `word-sync`, `down` | azure engine objects (sources, bases, agents, Word ingestion, teardown) |
| `ask "<q>" --arm --mode [--no-tools]` | one question |
| `eval --arm --mode --run [...] [--distractor-docs ids]` | score the golden set and record corpus configuration |
| `report --run --k` | extraction coverage, retrieval recall@k and answer judge results, with intervals and paired tests |
| `chart-report` | distribution of paired native-versus-digitised chart point error, no model |
| `retention` | evidence retention, no model |
| `export-documents [--out md-docs] [--dry-run]` | export current report artifacts and embedded source media into a local bundle; prune only stale files owned by a prior export |
| `calibration-sample --run [--n 50] [--out file.csv]` | stratified human judge-calibration sample |
| `calibration-report --csv file.csv` | percent agreement and Cohen's kappa |
| `reconcile [--dry-run]` | remove artefacts of deleted raw files |
| `status` | store and Azure state |
| `app` | print the Streamlit command |

## 12. Configuration (`.env`)

| Group | Keys |
|---|---|
| Store | `STORAGE_ACCOUNT_URL`, `STORAGE_CONTAINER`, `STORAGE_RESOURCE_ID`, or `STORE_LOCAL_DIR` |
| Models | `AZURE_OPENAI_ENDPOINT`, `ANSWER_MODEL` (default gpt-5-mini), `AGENT_REASONING_EFFORT`, `VISION_DEPLOYMENT`, `JUDGE_DEPLOYMENT`, `AZURE_EMBEDDING_*` (text-embedding-3-large, 3072 dims) |
| Engine | `RETRIEVAL_BACKEND`, `CHROMA_DIR`, `RETRIEVAL_FIGURE_BOOST`, `RETRIEVAL_METADATA_CONTEXT`, `RERANKER` + `RERANK_*`, `SINGLE_PASS_IMAGES(_MAX)`, `STREAM_SINGLE_PASS` |
| Graph | `GRAPH_BACKEND` (`none`/`memory`/`neo4j`), `NEO4J_URI`, `NEO4J_USER`, `NEO4J_PASSWORD`, `NEO4J_DATABASE`, `GRAPH_EXPAND_MAX`, `GRAPH_EXPAND_PER_DOC` |
| Security | `PRINCIPALS`, `AZURE_OPENAI_API_KEY` (optional; Entra ID otherwise) |

Corporate TLS inspection: `native-tls = true` under `[tool.uv]`; `truststore` is injected at runtime.

## 13. Deployment topology (today)

```mermaid
flowchart TB
    subgraph Sub["Azure subscription"]
        ST[("Storage account<br/>container research")]
        SR["AI Search"]
        AI["Foundry / Azure OpenAI<br/>chat, vision, embeddings"]
        AG["Foundry agents"]
    end
    Dev["Developer machine<br/>uv, Streamlit, optional Chroma"] -->|Entra ID| ST & SR & AI & AG
    SR -->|managed identity| ST
```

Roles are granted once per environment by `scripts/setup_access.ps1`; `scripts/runbook.ps1` runs the full bring-up
idempotently.

## 14. Known limits

| Limit | Source |
|---|---|
| Not extracted: comments, tracked deletions, footers; header text only into metadata; body-picture caption not linked to figure number | [audit/02-loss-report.md](audit/02-loss-report.md) |
| Charts whose cached values are absent (external workbook only) are not read | same |
| Word arm on Azure engine skips files above tier cap | [DESIGN.md](DESIGN.md) 3.4a |
| Golden set verified against Word, not published PDFs; four reports only | [golden_set.md](golden_set.md) |
| Principals come from configuration, not a validated token | section 8 |
| Single-pass-mode token counts rely on usage metadata of the final streamed chunk; rows recorded before that fix have zero tokens and need `--redo` | operations note |
| Streamlit and eval processes must be restarted to pick up code changes | operations note |
