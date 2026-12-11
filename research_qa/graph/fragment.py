"""One report's graph fragment (graph/<doc>.json), written by ingest from what ingest already extracted.

Only facts from that report: its metadata, analysts, companies, sectors, figures and tables with their passages, and
every passage id. Links between reports (editions, the same figure in another edition) depend on the whole corpus
and are derived when fragments are loaded (see links.py). Schema:
specs/001-add-graph-database/contracts/graph-fragment.schema.json.
"""
from __future__ import annotations

from .base import FIGURE_KINDS, FRAGMENT_VERSION, analyst_key, caption_key, company_key, norm_name, sector_key, series_key

REPORT_FIELDS = ("title", "date", "published_date", "publication_name", "publication_type", "report_type", "ticker",
                 "rating", "target_price", "share_price", "priced_as_of")


def _as_list(v) -> list[str]:
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    return [s.strip() for s in str(v or "").split(";") if s.strip()]


def _get(obj, name: str, default=""):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def build_fragment(doc_id: str, metadata: dict, chunks: list, facts: list, raw_sha: str = "") -> dict:
    """`chunks` and `facts` may be dicts (as stored) or the schema dataclasses (as ingest holds them)."""
    md = dict(metadata or {})
    report = {k: str(md.get(k) or "") for k in REPORT_FIELDS}
    report["title"] = report["title"] or str(md.get("subtitle") or "")
    report["series_key"] = series_key(report["publication_name"] or report["title"])
    warnings: list[str] = []

    contacts = {norm_name(_get(c, "name")): str(_get(c, "email") or "") for c in md.get("analyst_contacts") or []}
    analysts, seen = [], set()
    for raw in _as_list(md.get("analysts")):
        name, _, rest = raw.partition("<")      # "Name <email>" as in Markdown front matter
        name = name.strip()
        email = contacts.get(norm_name(name), "") or rest.rstrip(">").strip()
        key = analyst_key(name, email)
        if key and key not in seen:
            seen.add(key)
            analysts.append({"key": key, "name": name, "email": email, "order": len(analysts)})

    names = _as_list(md.get("companies"))
    ticker = report["ticker"]
    companies = [{"key": company_key(n), "name": n, "ticker": ticker if len(names) == 1 else ""} for n in names]
    sectors = [{"key": sector_key(s), "name": s} for s in dict.fromkeys(_as_list(md.get("sectors") or md.get("sector")))]

    has_facts = {(_get(f, "figure_id") or "") for f in facts} | {
        f"{doc_id}:{_get(f, 'figure_label') or _get(f, 'figure')}" for f in facts}
    figures: dict[str, dict] = {}
    kinds: dict[str, str] = {}
    for c in chunks:
        cid = str(_get(c, "id"))
        kinds[cid] = str(_get(c, "kind") or "")
        label = str(_get(c, "figure_label") or _get(c, "figure") or "")
        if kinds[cid] not in FIGURE_KINDS or not (_get(c, "figure_id") or label):
            continue
        key = str(_get(c, "figure_id") or f"{doc_id}:{label}")
        fig = figures.setdefault(key, {"key": key, "label": label, "caption": str(_get(c, "caption") or ""),
                                       "caption_key": caption_key(_get(c, "caption")), "kind": kinds[cid],
                                       "has_facts": key in has_facts or f"{doc_id}:{label}" in has_facts,
                                       "passages": []})
        fig["passages"].append(cid)

    if not analysts:
        warnings.append("graph: no analysts in the metadata; the report has no AUTHORED_BY links")
    if not sectors:
        warnings.append("graph: no sectors in the metadata")
    if not (report["published_date"] or report["date"]):
        warnings.append("graph: no publication date; the report cannot be placed in an edition series")
    return {"version": FRAGMENT_VERSION, "doc_id": doc_id, "raw_sha": raw_sha, "report": report,
            "analysts": analysts, "companies": companies, "sectors": sectors, "figures": list(figures.values()),
            "passages": list(kinds), "passage_kinds": kinds, "warnings": warnings}


def fragment_from_store(store, doc_id: str) -> dict | None:
    """The fragment of a report ingested before fragments existed, rebuilt from what the store already holds:
    the manifest metadata, the Markdown front matter (analyst e-mails), chunks and facts. No model calls."""
    import yaml

    from ..storage import CHUNKS, FACTS, MANIFEST, MARKDOWN

    if not store.exists(f"{CHUNKS}/{doc_id}.jsonl"):
        return None
    entry = (store.json(MANIFEST, {}) if store.exists(MANIFEST) else {}).get(doc_id) or {}
    md = dict(entry.get("metadata") or {})
    md.setdefault("analysts", entry.get("analysts") or [])
    md.setdefault("title", entry.get("title") or "")
    md.setdefault("date", entry.get("date") or "")
    if store.exists(f"{MARKDOWN}/{doc_id}.md"):
        text = store.text(f"{MARKDOWN}/{doc_id}.md")
        if text.startswith("---"):
            try:
                front = yaml.safe_load(text.split("---", 2)[1]) or {}
            except yaml.YAMLError:
                front = {}
            if "<" in str(front.get("analysts") or ""):
                md["analysts"] = front["analysts"]
    facts = store.json(f"{FACTS}/{doc_id}.json") if store.exists(f"{FACTS}/{doc_id}.json") else []
    return build_fragment(doc_id, md, store.jsonl(f"{CHUNKS}/{doc_id}.jsonl"),
                          facts if isinstance(facts, list) else facts.get("figures", []),
                          raw_sha=str(entry.get("raw_sha") or ""))
