"""Questions to graph links, written once over the backend primitives so every backend answers the same.

- `expand(question)`: single-pass mode. Deterministic matching of the question against series, analysts,
  companies (name or ticker) and sectors; returns the visible reports they link to and, when a series is named, the
  same figure in other editions of figures already retrieved.
- `explore(entity, relation, doc_id)`: the agent's explore_graph tool (contracts/explore-graph-tool.json).
- `catalogue(question)` / `render_catalogue(cards)`: report cards (authors, companies with rating and target,
  sectors, series edition "n of N", latest, previous/next) for questions about the reports themselves: who wrote
  what, ratings, editions, how many. Retrieval finds passages; it cannot list or order reports.

Access control: a report the caller may not see (acl.allowed on its access list) is dropped, and so is everything
reachable only through it. Any backend failure is caught and reported (`skipped` / `note`); answering goes on
without the graph.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import acl as access
from .base import (ANALYST, AUTHORED_BY, COMPANY, CONTAINS_PASSAGE, COVERS, FIGURE, IN_SECTOR, IN_SERIES, MONTHS,
                   NEXT_EDITION, REPORT, SAME_FIGURE_AS, SECTOR, SERIES, caption_key, node_id, norm_name)

MIN_VARIANT = 4          # shorter names and tickers are not matched (too many false hits)
MAX_CARDS = 20           # report cards in one catalogue passage

# A question about the reports themselves (not their content): the catalogue answers it, retrieval cannot.
# Strict: phrasing that is about the reports on its own ("which report is rated Sell?", "who wrote ...?").
_DOCS = r"(?:reports?|editions?|issues?|publications?)"
CATALOGUE_RE = re.compile(
    rf"\b(?:which|what|list|all|any)\s+(?:of\s+the\s+)?{_DOCS}\b"
    rf"|\bhow\s+many\b(?:\s+\w+){{0,3}}?\s+{_DOCS}\b"
    r"|\bwho\s+(?:wrote|writes|authored|covers?|covered)\b|\b(?:analysts?|authors?|authored|written\s+by)\b"
    r"|\brat(?:ed|ing|ings)\b|\b(?:target\s+prices?|price\s+targets?)\b"
    rf"|\b(?:latest|most\s+recent|newest|earliest|oldest|first|last|previous|prior|next|earlier|later)"
    rf"(?:\s+\w+){{0,3}}?\s+{_DOCS}\b"
    rf"|\bwhen\s+(?:was|were)\b.*\bpublished\b", re.I)
# Broad: these words ask about the reports only when the question also names a series, analyst, company or sector
# ("is the July Money Map the latest?"); alone they are common in content questions ("the latest value in Fig 3").
CATALOGUE_BROAD_RE = re.compile(
    r"\b(?:reports?|editions?|issues?|publications?|published|wr[io]te|written|buy|sell|hold|covers?|covered|"
    r"coverage|latest|most recent|newest|earliest|oldest|previous|prior|earlier|later|how many|series|sectors?)\b",
    re.I)


@dataclass
class Expansion:
    matched: list[dict] = field(default_factory=list)      # {label, key, name}
    reports: list[dict] = field(default_factory=list)      # {doc_id, title, date, reason}
    same_figure: list[dict] = field(default_factory=list)  # {doc_id, figure_id, label, caption, passages, reason}
    series: list[str] = field(default_factory=list)        # series keys named by the question
    catalogue: list[dict] = field(default_factory=list)    # report cards, see report_card()
    total_reports: int = 0                                  # reports visible to the caller
    skipped: str = ""

    @property
    def empty(self) -> bool:
        return not (self.reports or self.same_figure or self.catalogue)


# ----------------------------------------------------------------------------- matching

def _variants(node: dict) -> set[str]:
    names = {node.get("name", ""), node.get("key", ""), *(node.get("aliases") or [])}
    out = set()
    for n in names:
        v = norm_name(n)
        out.add(v)
        if node["label"] == SERIES and v.startswith("the "):
            out.add(v[4:])
        if node["label"] == COMPANY:
            out.add(re.sub(r"\s+(?:ab|plc|sa|se|nv|ag|inc|ltd|group|holdings?)$", "", v))
            if node.get("ticker"):
                out.add(norm_name(node["ticker"]).split(" ")[0])
        if node["label"] == SECTOR and ":" in n:
            out.add(norm_name(n.split(":", 1)[1]))
    return {v for v in out if len(v) >= MIN_VARIANT or (node["label"] == COMPANY and len(v) >= 3)}


def _mentions(text: str, variant: str) -> bool:
    return re.search(rf"(?<![\w]){re.escape(variant)}(?:s|es)?(?![\w])", text) is not None   # plural allowed


def _match(graph, text: str) -> list[dict]:
    t = norm_name(text)
    hits = []
    for label in (SERIES, ANALYST, COMPANY, SECTOR):
        for node in graph.nodes(label):
            if any(_mentions(t, v) for v in _variants(node)):
                hits.append(node)
    return hits


def _visible(graph, principals) -> dict[str, dict]:
    return {r["key"]: r for r in graph.reports() if access.allowed(r.get("acl"), principals)}


def _report_row(r: dict, reason: str) -> dict:
    return {"doc_id": r["key"], "title": r.get("title", ""), "date": r.get("published_date") or r.get("date", ""),
            "reason": reason}


def _linked_reports(graph, node: dict, visible: dict[str, dict]) -> list[tuple[dict, dict]]:
    rel = {SERIES: IN_SERIES, ANALYST: AUTHORED_BY, COMPANY: COVERS, SECTOR: IN_SECTOR}[node["label"]]
    out = [(visible[n["node"]["key"]], n["props"]) for n in graph.neighbours(node["id"], rel, "in")
           if n["node"]["label"] == REPORT and n["node"]["key"] in visible]
    return sorted(out, key=lambda x: (x[0].get("published_date") or x[0].get("date") or "", x[0]["key"]))


def _months(text: str) -> set[int]:
    t = text.lower()
    return {i + 1 for i, m in enumerate(MONTHS) if re.search(rf"\b{m}\b", t)}


def _reason(node: dict, props: dict) -> str:
    name = node.get("name") or node["key"]
    if node["label"] == SERIES:
        return f"edition {props.get('edition_index') or '?'} of {name}"
    return {ANALYST: f"written by {name}", COMPANY: f"covers {name}", SECTOR: f"in sector {name}"}[node["label"]]


# ----------------------------------------------------------------------------- single-pass expansion

def expand(graph, question: str, principals, figure_ids=(), max_reports: int = 4) -> Expansion:
    try:
        return _expand(graph, question, principals, list(figure_ids), max_reports)
    except Exception as e:  # noqa: BLE001 - the answer goes on without the graph
        return Expansion(skipped=f"{type(e).__name__}: {str(e)[:200]}")


def _expand(graph, question: str, principals, figure_ids: list[str], max_reports: int) -> Expansion:
    visible = _visible(graph, principals)
    exp = Expansion(total_reports=len(visible))
    months = _months(question)
    seen: set[str] = set()
    matched = _match(graph, question)
    exp.catalogue = _catalogue(graph, question, visible, matched)
    for node in matched:
        exp.matched.append({"label": node["label"], "key": node["key"], "name": node.get("name") or node["key"]})
        linked = _linked_reports(graph, node, visible)
        if node["label"] == SERIES:
            exp.series.append(node["key"])
            if months:  # "April and July" -> those editions first
                linked.sort(key=lambda x: int((x[0].get("published_date") or x[0].get("date") or "0000-00")[5:7] or 0)
                            not in months)
        for report, props in linked:
            if report["key"] not in seen and len(exp.reports) < max_reports:
                seen.add(report["key"])
                exp.reports.append(_report_row(report, _reason(node, props)))
    if exp.series:
        exp.same_figure = _same_figures(graph, figure_ids, visible)
    exp.reports.sort(key=lambda r: (r["date"], r["doc_id"]))
    return exp


def _same_figures(graph, figure_ids: list[str], visible: dict[str, dict]) -> list[dict]:
    out, seen = [], set(figure_ids)
    for fid in dict.fromkeys(figure_ids):
        for n in graph.neighbours(node_id(FIGURE, fid), SAME_FIGURE_AS):
            other = n["node"]
            if other["key"] in seen or other.get("doc_id") not in visible:
                continue
            seen.add(other["key"])
            passages = [p["node"]["key"] for p in graph.neighbours(other["id"], CONTAINS_PASSAGE, "out")]
            out.append({"doc_id": other["doc_id"], "figure_id": other["key"], "label": other.get("label", ""),
                        "caption": other.get("caption", ""), "passages": passages,
                        "reason": f"same figure as {fid.split(':')[0]}'s, here {other.get('label', '')}"})
    return out


# ----------------------------------------------------------------------------- report catalogue

def _date(r: dict) -> str:
    return r.get("published_date") or r.get("date") or ""


def report_card(graph, report: dict, visible: dict[str, dict]) -> dict:
    """What the graph knows about one report, in plain fields: the metadata a reader would ask about."""
    rid = report["id"]
    authors = sorted(graph.neighbours(rid, AUTHORED_BY, "out"), key=lambda n: n["props"].get("order", 0))
    card = {"doc_id": report["key"], "title": report.get("title", ""), "published": _date(report),
            "publication_type": report.get("publication_type", ""), "report_type": report.get("report_type", ""),
            "analysts": [n["node"].get("name", "") for n in authors],
            "companies": [{"name": n["node"].get("name", ""), "ticker": n["node"].get("ticker", ""),
                           **{k: v for k, v in n["props"].items() if v}}
                          for n in graph.neighbours(rid, COVERS, "out")],
            "sectors": [n["node"].get("name", "") for n in graph.neighbours(rid, IN_SECTOR, "out")]}
    for n in graph.neighbours(rid, IN_SERIES, "out"):
        editions = sorted((visible[e["node"]["key"]] for e in graph.neighbours(n["node"]["id"], IN_SERIES, "in")
                           if e["node"]["key"] in visible), key=lambda r: (_date(r), r["key"]))
        keys = [r["key"] for r in editions]
        if report["key"] not in keys:
            continue
        i = keys.index(report["key"])
        card["series"] = {"name": n["node"].get("name") or n["node"]["key"], "edition": i + 1, "of": len(keys),
                          "latest": i == len(keys) - 1,
                          "previous": keys[i - 1] if i > 0 else "", "next": keys[i + 1] if i + 1 < len(keys) else ""}
    return card


def _catalogue(graph, question: str, visible: dict[str, dict], matched: list[dict]) -> list[dict]:
    """Cards for a question about the reports themselves: the reports its entities link to, or every visible
    report when it names none ("which report is rated Sell?", "how many reports ...?"). A question with no
    entity needs the strict phrasing; one naming an entity also qualifies on the broad words."""
    q = question or ""
    if not (CATALOGUE_RE.search(q) or (matched and CATALOGUE_BROAD_RE.search(q))):
        return []
    keys: dict[str, None] = {}
    for node in matched:
        for report, _ in _linked_reports(graph, node, visible):
            keys[report["key"]] = None
    reports = [visible[k] for k in keys] if keys else list(visible.values())
    reports.sort(key=lambda r: (_date(r), r["key"]))
    return [report_card(graph, r, visible) for r in reports[:MAX_CARDS]]


def catalogue(graph, question: str, principals) -> list[dict]:
    visible = _visible(graph, principals)
    return _catalogue(graph, question, visible, _match(graph, question))


def render_catalogue(cards: list[dict], total: int) -> str:
    """The catalogue as one passage the model can read and cite."""
    scope = (f"all {total} reports" if len(cards) == total else f"{len(cards)} of the {total} reports")
    lines = [f"Report catalogue from the knowledge graph: {scope} available to you, oldest first. "
             "Dates are publication dates; ratings and target prices are as published in each report."]
    for c in cards:
        parts = [f'{c["doc_id"]} "{c["title"]}", published {c["published"] or "date unknown"}']
        if c.get("publication_type") or c.get("report_type"):
            parts[0] += f' ({", ".join(x for x in (c.get("publication_type"), c.get("report_type")) if x)})'
        if c["analysts"]:
            parts.append("analysts: " + ", ".join(c["analysts"]))
        for co in c["companies"]:
            bits = [f'{co["name"]}' + (f' ({co["ticker"]})' if co.get("ticker") else "")]
            bits += [f"{label} {co[k]}" for k, label in (("rating", "rating"), ("target_price", "target price"),
                                                         ("share_price", "share price"), ("priced_as_of", "priced as of"))
                     if co.get(k)]
            parts.append("company: " + ", ".join(bits))
        if c["sectors"]:
            parts.append("sectors: " + ", ".join(c["sectors"]))
        s = c.get("series")
        if s:
            ed = f'series {s["name"]}: edition {s["edition"]} of {s["of"]}' + (" (the latest)" if s["latest"] else "")
            if s["previous"]:
                ed += f', previous edition {s["previous"]}'
            if s["next"]:
                ed += f', next edition {s["next"]}'
            parts.append(ed)
        lines.append("- " + "; ".join(parts) + ".")
    return "\n".join(lines)


# ----------------------------------------------------------------------------- explore_graph tool

def explore(graph, entity: str | None, relation: str | None, doc_id: str | None, principals) -> dict:
    try:
        return _explore(graph, entity, relation, (doc_id or "").strip().upper() or None, principals)
    except Exception as e:  # noqa: BLE001
        return {"matched": [], "reports": [], "same_figure": [], "note": f"graph unavailable: {type(e).__name__}: {str(e)[:200]}"}


PER_REPORT = ("analysts", "companies", "sectors")


def _report_links(graph, rid: str) -> dict[str, list]:
    """One report's analysts (in author order), companies (with that report's rating and target) and sectors."""
    out: dict[str, list] = {"analysts": [], "companies": [], "sectors": []}
    for n in sorted(graph.neighbours(rid, None, "out"), key=lambda n: n["props"].get("order", 0)):
        if n["rel"] == AUTHORED_BY:
            out["analysts"].append(n["node"].get("name", ""))
        elif n["rel"] == COVERS:
            out["companies"].append({"name": n["node"].get("name", ""), "ticker": n["node"].get("ticker", ""),
                                     **{k: v for k, v in n["props"].items() if v}})
        elif n["rel"] == IN_SECTOR:
            out["sectors"].append(n["node"].get("name", ""))
    return out


def _explore(graph, entity, relation, doc_id, principals) -> dict:
    visible = _visible(graph, principals)
    want = (lambda part: relation in (None, "", part))
    res: dict = {"matched": [], "reports": [], "same_figure": [], "note": ""}
    rows: dict[str, dict] = {}

    def add_report(r: dict, reason: str, edition=None):
        row = rows.setdefault(r["key"], {**_report_row(r, reason), "edition": edition})
        if edition and not row.get("edition"):
            row["edition"] = edition

    starts = []
    if doc_id:
        if doc_id not in visible:
            res["note"] = f"No report {doc_id} visible to this user."
            return res
        rep = visible[doc_id]
        add_report(rep, "the report asked about")
        res["matched"].append({"label": REPORT, "key": doc_id, "name": rep.get("title", "")})
        rid = node_id(REPORT, doc_id)
        starts += [n["node"] for n in graph.neighbours(rid, IN_SERIES, "out")]
        for part, items in _report_links(graph, rid).items():
            if items and want(part):
                res[part] = items
        for n in graph.neighbours(rid, NEXT_EDITION):
            if n["node"]["key"] in visible:
                add_report(visible[n["node"]["key"]], "next edition" if n["dir"] == "out" else "previous edition")
    if entity:
        starts += _match(graph, entity)
    for node in starts:
        res["matched"].append({"label": node["label"], "key": node["key"], "name": node.get("name") or node["key"]})
        for report, props in _linked_reports(graph, node, visible):
            add_report(report, _reason(node, props), props.get("edition_index") if node["label"] == SERIES else None)
    if not doc_id and relation in PER_REPORT:  # e.g. the analysts of every Money Map edition: per report, by doc_id
        for key in sorted(rows, key=lambda k: (rows[k]["date"], k)):
            for item in _report_links(graph, node_id(REPORT, key))[relation]:
                res.setdefault(relation, []).append({**item, "doc_id": key} if isinstance(item, dict)
                                                    else {"name": item, "doc_id": key})
    if entity and want("same_figure"):
        res["same_figure"] = _figure_chains(graph, entity, visible)
    ordered = sorted(rows.values(), key=lambda r: (r["date"], r["doc_id"]))
    if want("reports") or want("editions"):
        res["reports"] = ordered
    if not entity and not doc_id:  # no starting point: the whole catalogue
        res["reports"] = [_report_row(r, "in the corpus") for r in sorted(visible.values(), key=lambda r: (_date(r), r["key"]))]
    keys = [r["doc_id"] for r in (res["reports"] or ordered)][:MAX_CARDS]
    res["catalogue"] = [report_card(graph, visible[k], visible) for k in keys if k in visible]
    res["total_reports"] = len(visible)
    if not (res["reports"] or res["same_figure"] or any(res.get(p) for p in PER_REPORT)):
        res["note"] = ("Nothing in the graph matches. Use a series name (e.g. 'The Money Map'), an analyst, a company "
                       "or ticker, a sector, a figure caption, or a report id as doc_id.")
    return res


def _figure_chains(graph, text: str, visible: dict[str, dict]) -> list[dict]:
    want = caption_key(text)
    if len(want) < MIN_VARIANT:
        return []
    chains, done = [], set()
    for fig in graph.nodes(FIGURE):
        if fig["key"] in done or want not in (fig.get("caption_key") or "") or fig.get("doc_id") not in visible:
            continue
        chain, todo = {}, [fig]
        while todo:  # the connected set of SAME_FIGURE_AS links
            f = todo.pop()
            if f["key"] in chain or f.get("doc_id") not in visible:
                continue
            chain[f["key"]] = f
            todo += [n["node"] for n in graph.neighbours(f["id"], SAME_FIGURE_AS)]
        done |= set(chain)
        if len(chain) > 1:
            links = sorted(chain.values(), key=lambda f: (visible[f["doc_id"]].get("published_date") or "", f["doc_id"]))
            chains.append({"caption": links[-1].get("caption", ""),
                           "links": [{"doc_id": f["doc_id"], "label": f.get("label", ""), "figure_id": f["key"]}
                                     for f in links]})
    return chains
