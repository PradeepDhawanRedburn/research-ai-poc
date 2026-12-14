"""Links between reports, derived from all fragments at once when the graph is loaded.

- Series and editions: reports whose publication name differs only by a trailing period ("The Money Map April
  2025", "... July 2025") form a series, ordered by publication date. A missing or shared date makes the order
  ambiguous: then the series gets no NEXT_EDITION links at all and each report involved gets a warning.
- The same figure in another edition: within a series, figures with the same caption (without number and units)
  are linked edition to edition. A caption used twice in one report is ambiguous there and not linked.
- Entities seen under several spellings keep every spelling as `aliases`.
"""
from __future__ import annotations

from datetime import date

from .base import (ANALYST, COMPANY, FIGURE, IN_SERIES, NEXT_EDITION, REPORT, SAME_FIGURE_AS, SECTOR, SERIES,
                   _PERIOD_RE, company_key, node_id)


def _when(report: dict) -> str:
    return str(report.get("published_date") or report.get("date") or "")[:10]


def _days(a: str, b: str) -> int | None:
    try:
        return (date.fromisoformat(b) - date.fromisoformat(a)).days
    except ValueError:
        return None


def derive_links(fragments: list[dict]) -> dict:
    nodes: list[dict] = []
    rels: list[dict] = []
    props: dict[str, dict] = {}
    warnings: dict[str, list[str]] = {}

    series: dict[str, list[dict]] = {}
    for f in fragments:
        key = (f.get("report") or {}).get("series_key") or ""
        if key:
            series.setdefault(key, []).append(f)

    for key, members in sorted(series.items()):
        sid = node_id(SERIES, key)
        first = members[0]["report"]
        name = _PERIOD_RE.sub("", first.get("publication_name") or first.get("title") or key).strip() or key
        nodes.append({"id": sid, "label": SERIES, "key": key, "props": {"name": name}})
        members = sorted(members, key=lambda f: (_when(f["report"]), f["doc_id"]))
        dates = [_when(f["report"]) for f in members]
        ambiguous = {f["doc_id"] for f, d in zip(members, dates) if not d or dates.count(d) > 1}
        for i, f in enumerate(members, 1):
            index = 0 if ambiguous else i
            rels.append({"type": IN_SERIES, "from": node_id(REPORT, f["doc_id"]), "to": sid,
                         "props": {"edition_index": index}})
            props[node_id(REPORT, f["doc_id"])] = {"edition_index": index}
        for d in sorted(ambiguous):
            warnings.setdefault(d, []).append(
                f"graph: edition order in series '{name}' is ambiguous (missing or shared date); no edition links")
        if not ambiguous:
            for a, b in zip(members, members[1:]):
                rels.append({"type": NEXT_EDITION, "from": node_id(REPORT, a["doc_id"]),
                             "to": node_id(REPORT, b["doc_id"]),
                             "props": {"days_between": _days(_when(a["report"]), _when(b["report"]))}})
        # the same figure in consecutive editions (ordered by date even when the edition order is ambiguous)
        by_caption: dict[str, list[dict]] = {}
        for f in members:
            counts: dict[str, int] = {}
            for fig in f.get("figures", []):
                if fig.get("caption_key"):
                    counts[fig["caption_key"]] = counts.get(fig["caption_key"], 0) + 1
            for fig in f.get("figures", []):
                if fig.get("caption_key") and counts[fig["caption_key"]] == 1:
                    by_caption.setdefault(fig["caption_key"], []).append(fig)
        for ck, figs in sorted(by_caption.items()):
            for a, b in zip(figs, figs[1:]):
                rels.append({"type": SAME_FIGURE_AS, "from": node_id(FIGURE, a["key"]), "to": node_id(FIGURE, b["key"]),
                             "props": {"from_label": a["label"], "to_label": b["label"], "caption": b["caption"]}})

    aliases: dict[str, set[str]] = {}
    for f in fragments:
        for label, items in ((ANALYST, f.get("analysts", [])), (COMPANY, f.get("companies", [])),
                             (SECTOR, f.get("sectors", []))):
            for item in items:
                key = (company_key(item["name"]) or item["key"]) if label == COMPANY else item["key"]  # as base.py
                aliases.setdefault(node_id(label, key), set()).add(item["name"])
    alias_lists = {k: sorted(v) for k, v in aliases.items()}
    for k, v in alias_lists.items():
        props.setdefault(k, {})["aliases"] = v
    return {"nodes": nodes, "rels": rels, "props": props, "aliases": alias_lists, "warnings": warnings}
