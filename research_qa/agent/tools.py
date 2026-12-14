"""The Markdown+ agent's two function tools. Both run on our side (function tools are executed by the client)
and read only the store: `lookup_facts` over facts/<doc>.json, `inspect_figure` over assets/<doc>/<sha>.png.

The Word arm has neither: its data does not exist there, which is the point of the comparison.
"""
from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass, field

from ..config import settings
from ..schema import FactFigure
from ..storage import FACTS, Store

MAX_ROWS = 40
MAX_PICTURES = 3

# ----------------------------------------------------------------------------- lookup_facts

FACTS_TOOL = "lookup_facts"
FACTS_DESCRIPTION = (
    "Exact values read from the reports' charts and matrices at ingestion: every series point of a native Word "
    "chart or a digitised Excel chart (value, unit, date or category) and every cell of a tick/cross matrix "
    "(row, column, state such as tick_green or cross_red), plus what a vision model read from each picture at "
    "ingestion (per item: its printed text and count; every labelled number such as employees or a share). Use it "
    "for any number from a chart, any state from a matrix, and any printed text, count or number from a picture "
    "before looking at the picture. Filter by report id (doc_id, e.g. RA01220), stable figure_id, printed figure "
    "label (e.g. 'Fig 27') plus caption text to disambiguate repeated labels, "
    "series name (substring), x (a year such as 2030, a month such as 2025-06, or a category label) or a free-text "
    "query over captions and series names. Returns rows {doc_id, figure, caption, series, x, value, unit, "
    "approximate}; approximate=true means the value was read from a drawing to within about 1% of the axis range."
)
FACTS_PARAMETERS = {
    "type": "object",
    "properties": {
        "doc_id": {"type": ["string", "null"], "description": "report id such as RA01220, or null"},
        "figure": {"type": ["string", "null"], "description": "figure label such as 'Fig 27', or null"},
        "series": {"type": ["string", "null"], "description": "part of a series or row name, e.g. 'Germany', or null"},
        "x": {"type": ["string", "null"],
              "description": "a year (2030), a month (2025-06), a date, or a category/column label, or null"},
        "query": {"type": ["string", "null"], "description": "free text matched against captions and series names, or null"},
        "figure_id": {"type": ["string", "null"], "description": "stable figure id, preferred for repeated labels"},
        "caption": {"type": ["string", "null"], "description": "caption text to disambiguate a printed figure label"},
    },
    "required": ["doc_id", "figure", "series", "x", "query", "figure_id", "caption"],
    "additionalProperties": False,
}

FIG_RE = re.compile(r"(fig(?:ure)?|chart|table|exhibit)\.?\s*(\d+[a-z]?)", re.I)


def _norm_figure(s: str | None) -> str:
    m = FIG_RE.search(s or "")
    return m.group(2).lower() if m else (s or "").strip().lower()


def _x_matches(x: str, want: str) -> bool:
    x, want = str(x).strip().lower(), want.strip().lower()
    if not want:
        return True
    if x == want:
        return True
    # year or month prefix: "2030" matches "2030", "2030-12-31"; "2025-06" matches "2025-06-15"
    if re.fullmatch(r"\d{4}(-\d{2})?", want) and x.startswith(want):
        return True
    # "Jun-25" / "June 2025" style labels against "2025-06"
    return want in x


def load_facts(store: Store, doc_id: str | None = None) -> list[FactFigure]:
    keys = [f"{FACTS}/{doc_id}.json"] if doc_id else store.keys(f"{FACTS}/", ".json")
    out: list[FactFigure] = []
    for k in keys:
        if not store.exists(k):
            continue
        data = store.json(k)
        out.extend(FactFigure.from_dict(d) for d in (data if isinstance(data, list) else data.get("figures", [])))
    return out


def lookup_facts(store: Store, doc_id: str | None = None, figure: str | None = None, series: str | None = None,
                 x: str | None = None, query: str | None = None, figure_id: str | None = None,
                 caption: str | None = None) -> dict:
    """Rows matching the filters, at most MAX_ROWS, plus a note when truncated or empty."""
    doc_id = (doc_id or "").strip().upper() or None
    requested_id = (figure_id or "").strip() or (figure if figure and ":" in figure else "")
    fig = _norm_figure(figure) if figure and not requested_id else ""
    ser = (series or "").strip().lower()
    q = (query or "").strip().lower()
    cap = (caption or "").strip().lower()
    rows: list[dict] = []
    total = 0
    facts = load_facts(store, doc_id)
    label_matches = [f for f in facts if fig and _norm_figure(f.figure_label or f.figure) == fig]
    label_ids = {f.figure_id or f.figure_label or f.figure for f in label_matches}
    label_ambiguous = bool(fig and len(label_ids) > 1)
    selected = []
    for f in facts:
        current_id = f.figure_id or ""
        if requested_id and current_id != requested_id:
            continue
        if fig and _norm_figure(f.figure_label or f.figure) != fig:
            continue
        if cap and cap not in f.caption.lower():
            continue
        if q and q not in f.caption.lower() and not any(q in s.name.lower() for s in f.series) \
                and not any(q in c.row.lower() or q in c.col.lower() for c in f.cells):
            continue
        selected.append(f)
    selected_ids = {f.figure_id or f.figure_label or f.figure for f in selected}
    for f in selected:
        # a query that matched only through cell rows/columns (picture or matrix facts) narrows to those cells
        cell_only = bool(q) and q not in f.caption.lower() and not any(q in s.name.lower() for s in f.series)
        label = f.figure_label or f.figure
        base = {"doc_id": f.doc_id, "figure": label, "figure_label": label, "figure_id": f.figure_id,
                "caption": f.caption, "approximate": f.approximate}
        for s in f.series:
            if ser and ser not in s.name.lower():
                continue
            for px, py in s.points:
                if x and not _x_matches(px, x):
                    continue
                total += 1
                if len(rows) < MAX_ROWS:
                    rows.append({**base, "series": s.name, "x": px, "value": py, "unit": s.unit})
        for c in f.cells:
            if ser and ser not in c.row.lower():
                continue
            if cell_only and q not in c.row.lower() and q not in c.col.lower():
                continue
            if x and not _x_matches(c.col, x):
                continue
            total += 1
            if len(rows) < MAX_ROWS:
                rows.append({**base, "series": c.row, "x": c.col, "value": c.state, "unit": ""})
    note = ""
    if label_ambiguous:
        if len(selected_ids) > 1:
            ids = ", ".join(sorted(str(value) for value in selected_ids))
            note = f"Printed label {figure!r} is ambiguous across figure IDs: {ids}; add caption text or figure_id."
        elif selected_ids:
            note = f"Printed label {figure!r} was ambiguous; caption/query resolved to {next(iter(selected_ids))}."
    if not rows:
        note = ((note + " ") if note else "") + (
            "No facts match. Facts exist only for charts and matrices; try the figure label (e.g. 'Fig 27'), "
            "a different series name, or no x filter. For a picture use inspect_figure.")
    elif total > len(rows):
        note = (note + " " if note else "") + f"{total} rows match; showing the first {len(rows)}. Narrow with figure, series or x."
    return {"rows": rows, "count": total, "note": note}


# ----------------------------------------------------------------------------- inspect_figure

FIGURE_TOOL = "inspect_figure"
FIGURE_DESCRIPTION = (
    "Look at the picture behind a figure chunk and answer a question about what it shows: counting objects, "
    "colours, labels, layout, or values read from a chart that lookup_facts does not have. Use it only when the "
    "answer depends on the picture and neither the chunk text nor lookup_facts gives it exactly. Use chunk_id when "
    "available; otherwise use figure_id or a printed label plus caption text to disambiguate repeated labels."
)
FIGURE_PARAMETERS = {
    "type": "object",
    "properties": {
        "chunk_id": {"type": ["string", "null"], "description": "id of the figure chunk, e.g. RA02752-00145"},
        "figure_id": {"type": ["string", "null"], "description": "stable identity of this figure, when available"},
        "figure": {"type": ["string", "null"], "description": "printed label such as 'Fig 27'"},
        "caption": {"type": ["string", "null"], "description": "caption text to disambiguate repeated labels"},
        "doc_id": {"type": ["string", "null"], "description": "report id when resolving a printed label"},
        "question": {"type": "string", "description": "precise question about the picture, in the user's own words"},
    },
    "required": ["chunk_id", "figure_id", "figure", "caption", "doc_id", "question"],
    "additionalProperties": False,
}

VISION_SYSTEM = (
    "You look at a picture from a financial research report and answer one question about it. Describe only what is "
    "visible. When counting, first list every instance you find (where it is, what form it takes: whole fruit, "
    "slice, wedge, drawing, logo), then give the count per item (can, panel) and the total. Include partly hidden "
    "or cut ones and say which they are. Consider the whole picture: if the question names only part of it (for "
    "example 'the Fanta image' when other brands are shown), answer for that part and also report the rest "
    "separately. Read chart labels and values exactly as printed. If something is unclear or cut off, say so "
    "instead of guessing."
)


@dataclass
class FigureLook:
    chunk_id: str
    question: str
    answer: str
    assets: list[str] = field(default_factory=list)   # store keys shown to the model
    seconds: float = 0.0
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    figure_id: str = ""


def data_url(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode()


def store_chunks(store: Store, doc_id: str = "") -> list[dict]:
    from ..storage import CHUNKS

    keys = [f"{CHUNKS}/{doc_id}.jsonl"] if doc_id else store.keys(f"{CHUNKS}/", ".jsonl")
    return [chunk for key in keys if store.exists(key) for chunk in store.jsonl(key)]


def _resolve_figure_chunk(store: Store, chunk_id: str, figure_id: str, figure: str,
                          caption: str, doc_id: str) -> tuple[dict | None, str]:
    all_chunks = store_chunks(store, doc_id)
    candidates = []
    for chunk in all_chunks:
        if chunk_id and chunk.get("id") != chunk_id:
            continue
        if figure_id and chunk.get("figure_id") != figure_id:
            continue
        if figure and not figure_id and _norm_figure(chunk.get("figure_label") or chunk.get("figure")) != _norm_figure(figure):
            continue
        if caption and caption.casefold() not in str(chunk.get("caption") or "").casefold():
            continue
        candidates.append(chunk)
    identities = {chunk.get("figure_id") or chunk.get("id") for chunk in candidates}
    if len(identities) > 1:
        return None, f"Printed label {figure!r} is ambiguous; add caption text or figure_id."
    if not candidates:
        return None, "No figure chunk matches the supplied identity and caption."
    candidates.sort(key=lambda chunk: not bool(chunk.get("assets")))
    resolution = ""
    if figure and caption:
        same_label = [chunk for chunk in all_chunks
                      if _norm_figure(chunk.get("figure_label") or chunk.get("figure")) == _norm_figure(figure)]
        if len({chunk.get("figure_id") or chunk.get("id") for chunk in same_label}) > 1:
            resolution = f"Printed label {figure!r} was ambiguous; caption resolved to {candidates[0].get('figure_id')}."
    return candidates[0], resolution


# ----------------------------------------------------------------------------- explore_graph (corpus graph)

GRAPH_TOOL = "explore_graph"
GRAPH_DESCRIPTION = (
    "The catalogue of research reports and the links between them, read from the corpus graph: for each report its "
    "title, publication date, analysts, companies covered with rating and target price, sectors, and its edition in "
    "a recurring series (edition n of N, the latest, previous and next), plus the same chart in other editions even "
    "when its figure number changed. Call it with entity and doc_id both null for the whole catalogue. Use it "
    "before searching whenever the question is about the reports themselves (which reports exist, how many, who "
    "wrote them, which is rated Buy or Sell, target prices, which edition is the latest or previous) or compares "
    "editions or names an analyst, company, ticker or sector across reports; then call the search tool with the "
    "doc_id values it returns. The catalogue comes back as a numbered passage you can cite. Returns only reports "
    "the user may see."
)
GRAPH_PARAMETERS = {
    "type": "object",
    "properties": {
        "entity": {"type": ["string", "null"],
                   "description": "analyst name, company name or ticker, sector, series name (e.g. 'The Money Map'), "
                                  "or a figure caption; null when doc_id is given"},
        "relation": {"type": ["string", "null"],
                     "enum": ["reports", "editions", "same_figure", "analysts", "companies", "sectors", None],
                     "description": "what to return; null returns everything linked"},
        "doc_id": {"type": ["string", "null"], "description": "start from this report, e.g. RA01734"},
    },
    "required": ["entity", "relation", "doc_id"],
    "additionalProperties": False,
}
GRAPH_INSTRUCTION = ("Reports and links between them: when the question is about the reports themselves (which "
                     "exist, how many, authors, ratings, target prices, the latest or previous edition) or compares "
                     "editions or names an analyst, company, ticker or sector across reports, call explore_graph "
                     "first. Answer metadata questions from its catalogue passage and cite it; for content, search "
                     "each report it returns by doc_id. 'Latest' and 'previous' edition mean what the catalogue says, "
                     "not the order passages arrive in.")


def graph_step(args: dict, result: dict, seconds: float = 0.0):
    """The answer's record of one explore_graph call: matched entities and the reports / figure links returned."""
    from ..schema import Step

    items = [f"{r['doc_id']} {r.get('title', '')} ({r.get('reason', '')})".strip() for r in result.get("reports", [])]
    items += [" ↔ ".join(f"{l['doc_id']} {l['label']}" for l in c["links"]) + f": {c['caption']}"
              for c in result.get("same_figure", [])]
    shown = ", ".join(f"{k}={v}" for k, v in args.items() if v) or "no filter"
    matched = ", ".join(f"{m['label']} {m['name']}" for m in result.get("matched", []))
    return Step("graph", f"explore_graph({shown}): {len(result.get('reports', []))} reports",
                (f"Matched: {matched}. " if matched else "") + (result.get("note") or ""), items=items, seconds=seconds)


CATALOGUE_ID = "graph:catalogue"


def catalogue_passage(cards: list[dict], total: int, rank: int):
    """The graph's report catalogue as a passage the model can cite. No source file: it is not a report chunk."""
    from ..graph.query import render_catalogue
    from ..schema import Passage

    return Passage(rank=rank, id=CATALOGUE_ID, doc_id="graph", source_file="", kind="graph",
                   heading="Report catalogue (knowledge graph)", text=render_catalogue(cards, total))


def graph_tool_output(ans, res: dict) -> str:
    """explore_graph result for the agent. The report cards also become a citable passage of the answer (one per
    answer, refreshed by later calls), and the output tells the agent its number."""
    cards = res.pop("catalogue", None) or []
    total = res.pop("total_reports", len(cards))
    if cards:
        old = next((p for p in ans.passages if p.id == CATALOGUE_ID), None)
        p = catalogue_passage(cards, total, old.rank if old else len(ans.passages) + 1)
        if old:
            ans.passages[ans.passages.index(old)] = p
        else:
            ans.passages.append(p)
        res["catalogue_passage"] = f"[{p.rank}] {p.text}"
    return json.dumps(res, ensure_ascii=False)


def chunk_passage(c: dict, rank: int):
    """A stored chunk (chunks/<doc>.jsonl row) as an answer passage."""
    from ..schema import Passage

    return Passage(rank=rank, id=str(c.get("id", "")), doc_id=str(c.get("doc_id", "")),
                   source_file=str(c.get("source_file") or f"{c.get('doc_id', '')}.docx"), kind=str(c.get("kind", "")),
                   heading=str(c.get("caption") or c.get("section") or ""), text=str(c.get("text", "")),
                   assets=list(c.get("assets") or []), title=str(c.get("title", "")), date=str(c.get("date", "")),
                   figure_id=str(c.get("figure_id", "")), figure_label=str(c.get("figure_label") or c.get("figure") or ""))


def graph_expand(graph, store: Store, question: str, passages: list, principals, fetch_doc,
                 max_total: int, per_doc: int) -> tuple[list, object, str]:
    """Single-pass mode, both engines: passages from reports the question links to through the graph.

    `fetch_doc(doc_id, k)` is the engine's own retrieval restricted to one report. Returns (new passages ranked
    after `passages`, a Step or None, an error string or ""; a report whose retrieval fails is named in the
    error and skipped). Reports already among `passages` are not searched
    again; the same figure in another edition is taken straight from the store by chunk id."""
    from ..graph import query

    t0 = time.perf_counter()
    exp = query.expand(graph, question, principals, figure_ids=[p.figure_id for p in passages if p.figure_id])
    if exp.skipped:
        return [], None, f"graph skipped: {exp.skipped}"
    if exp.empty:
        return [], None, ""
    have_docs, have_ids = {p.doc_id for p in passages}, {p.id for p in passages}
    new, items, errors = [], [], []
    for r in exp.reports:
        if r["doc_id"] in have_docs:
            items.append(f"{r['doc_id']} {r['title']} ({r['reason']}): already retrieved")
            continue
        try:  # one report's retrieval failing costs that report, not the catalogue and the other reports
            found = fetch_doc(r["doc_id"], per_doc)
        except Exception as e:  # noqa: BLE001
            errors.append(f"graph: retrieval in {r['doc_id']} failed: {type(e).__name__}: {str(e)[:160]}")
            items.append(f"{r['doc_id']} {r['title']} ({r['reason']}): retrieval failed")
            continue
        got = [p for p in found if p.id not in have_ids][:per_doc]
        got = got[:max(0, max_total - len(new))]
        have_ids |= {p.id for p in got}
        new += got
        items.append(f"{r['doc_id']} {r['title']} ({r['reason']}): {len(got)} passages")
    chunks_by_doc: dict[str, dict] = {}
    for s in exp.same_figure:
        if len(new) >= max_total or not s["passages"]:
            continue
        if s["doc_id"] not in chunks_by_doc:  # read each report's chunks once
            chunks_by_doc[s["doc_id"]] = {c["id"]: c for c in store_chunks(store, s["doc_id"])}
        rows = chunks_by_doc[s["doc_id"]]
        c = rows.get(s["passages"][0])
        if c is not None and c["id"] not in have_ids:
            have_ids.add(c["id"])
            new.append(chunk_passage(c, 0))
            items.append(f"{s['doc_id']} {s['label']}: {s['caption']} ({s['reason']})")
    n_linked = len(new)
    if exp.catalogue:  # the reports themselves: authors, ratings, editions; one citable passage
        new.insert(0, catalogue_passage(exp.catalogue, exp.total_reports, 0))
        items.insert(0, f"report catalogue: {len(exp.catalogue)} of {exp.total_reports} reports")
    for i, p in enumerate(new, len(passages) + 1):
        p.rank = i
    from ..schema import Step

    matched = ", ".join(f"{m['label']} {m['name']}" for m in exp.matched)
    step = Step("graph", f"Graph: {n_linked} passages from linked reports"
                + (", report catalogue" if exp.catalogue else ""),
                (f"The question names {matched}; the graph links it to the reports below." if matched
                 else "The question is about the reports themselves; the graph lists them."), items=items,
                seconds=time.perf_counter() - t0)
    return new, step, "; ".join(errors)


def expand_answer(ans, question: str, principals, fetch_doc, max_total: int, per_doc: int) -> None:
    """Single-pass mode, both engines: add graph-linked passages to `ans` (Markdown+ only; the caller checks the
    arm). Off -> nothing; unreachable or failing graph -> `graph skipped: ...` in errors, the answer goes on."""
    from ..graph import graph_or_error
    from ..storage import open_store

    g, err = graph_or_error()
    if g is None:
        if err:
            ans.errors.append(err)
        return
    t0 = time.perf_counter()
    try:
        new, step, err = graph_expand(g, open_store(), question, ans.passages, principals, fetch_doc, max_total, per_doc)
    except Exception as e:  # noqa: BLE001 - the answer goes on without the graph
        new, step, err = [], None, f"graph skipped: {type(e).__name__}: {str(e)[:200]}"
    ans.passages.extend(new)
    if step is not None:
        ans.steps.append(step)
    if err:
        ans.errors.append(err)
    ans.retrieval_s += time.perf_counter() - t0


PICTURES_NOTE = ("Pictures attached to this message are the originals behind the figure passages named next to them. "
                 "Read them for counts, printed text, colours and layout; when an answer rests on a picture, say so "
                 "and cite that passage.")


def picture_blocks(store: Store, passages: list, max_n: int) -> tuple[list[dict], list[tuple]]:
    """OpenAI-style content blocks with the original pictures behind the top-ranked figure passages, at most
    `max_n` pictures in rank order, each preceded by a line naming its passage. Returns (blocks, [(passage, key)]).
    Used by single-pass mode when settings.single_pass_images is on; the agentic mode has inspect_figure instead."""
    blocks: list[dict] = []
    shown: list[tuple] = []
    seen: set[str] = set()
    for p in sorted(passages, key=lambda p: p.rank):
        for key in p.assets:
            if len(shown) >= max_n:
                return blocks, shown
            if key in seen or not store.exists(key):
                continue
            seen.add(key)
            blocks.append({"type": "text", "text": f"Picture of passage [{p.rank}] ({p.heading or p.kind}):"})
            blocks.append({"type": "image_url", "image_url": {"url": data_url(store.get(key)), "detail": "high"}})
            shown.append((p, key))
    return blocks, shown


def inspect_figure(store: Store, chunk_id: str, chunk_assets: list[str], caption_and_text: str,
                   question: str, figure_id: str = "", figure: str = "", caption: str = "",
                   doc_id: str = "") -> FigureLook:
    """A vision model looks at up to MAX_PICTURES pictures of the chunk (fetched from the store) and answers."""
    t0 = time.perf_counter()
    chunk_id, resolution = chunk_id or "", ""
    if figure_id or figure:
        selected, resolution = _resolve_figure_chunk(store, chunk_id, figure_id, figure, caption, doc_id)
        if selected is None:
            return FigureLook(chunk_id, question, resolution, seconds=time.perf_counter() - t0, figure_id=figure_id)
        chunk_id = str(selected.get("id") or chunk_id)
        figure_id = str(selected.get("figure_id") or figure_id)
        chunk_assets = chunk_assets or selected.get("assets") or []
        caption_and_text = caption_and_text or selected.get("text") or ""
    assets = [a for a in chunk_assets if store.exists(a)][:MAX_PICTURES]
    if not assets:
        return FigureLook(chunk_id, question, (resolution + " " if resolution else "")
                          + f"Chunk {chunk_id} has no picture in the store; answer from its text "
                          "or lookup_facts.", seconds=time.perf_counter() - t0, figure_id=figure_id)
    from ..search.azure import openai_client

    content = [{"type": "text", "text": f"Caption and description of the figure:\n{caption_and_text[:1500]}\n\n"
                                        f"Question: {question}"}]
    content += [{"type": "image_url", "image_url": {"url": data_url(store.get(a)), "detail": "high"}} for a in assets]
    reasoning = settings.vision_deployment.startswith(("gpt-5", "o"))  # reasoning models: no temperature
    kw = {"reasoning_effort": settings.vision_effort} if reasoning else {"temperature": 0}
    resp = openai_client().chat.completions.create(
        model=settings.vision_deployment,
        messages=[{"role": "system", "content": VISION_SYSTEM}, {"role": "user", "content": content}],
        max_completion_tokens=2000, **kw,
    )
    u = getattr(resp, "usage", None)
    answer = (resp.choices[0].message.content or "").strip()
    if resolution:
        answer = resolution + "\n" + answer
    return FigureLook(chunk_id, question, answer, assets,
                      time.perf_counter() - t0, settings.vision_deployment,
                      int(getattr(u, "prompt_tokens", 0) or 0), int(getattr(u, "completion_tokens", 0) or 0),
                      figure_id)
