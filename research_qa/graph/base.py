"""The graph's shape, shared by every backend: labels, relationship types, key normalisers, and the conversion of a
per-report fragment (graph/<doc>.json) into nodes and relationships.

Backends store what `fragment_elements` and `links.derive_links` produce and nothing else, so the same fragments
give the same graph in memory and in Neo4j. Element shapes:

    node: {"id": "Report:RA01220", "label": "Report", "key": "RA01220", "props": {...}}
    rel:  {"type": "AUTHORED_BY", "from": "Report:RA01220", "to": "Analyst:md@x.com", "props": {...}}

Nodes and relationships from a fragment are owned by that report (a node shared by several reports, such as an
analyst, is owned by all of them and disappears with the last one). Derived elements (Series, IN_SERIES,
NEXT_EDITION, SAME_FIGURE_AS) are recomputed over all fragments and replaced as a whole.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Protocol

# labels
REPORT, SERIES, ANALYST, COMPANY, SECTOR, PUBTYPE, FIGURE, PASSAGE = (
    "Report", "Series", "Analyst", "Company", "Sector", "PublicationType", "Figure", "Passage")
LABELS = (REPORT, SERIES, ANALYST, COMPANY, SECTOR, PUBTYPE, FIGURE, PASSAGE)

# relationship types
AUTHORED_BY, COVERS, IN_SECTOR, OF_TYPE = "AUTHORED_BY", "COVERS", "IN_SECTOR", "OF_TYPE"
IN_SERIES, NEXT_EDITION, CONTAINS_FIGURE, CONTAINS_PASSAGE, SAME_FIGURE_AS = (
    "IN_SERIES", "NEXT_EDITION", "CONTAINS_FIGURE", "CONTAINS_PASSAGE", "SAME_FIGURE_AS")
REL_TYPES = (AUTHORED_BY, COVERS, IN_SECTOR, OF_TYPE, IN_SERIES, NEXT_EDITION, CONTAINS_FIGURE, CONTAINS_PASSAGE,
             SAME_FIGURE_AS)
DERIVED_RELS = (IN_SERIES, NEXT_EDITION, SAME_FIGURE_AS)
DERIVED_PROPS = ("aliases", "edition_index")   # node properties set by links.derive_links, cleared on every reload

FRAGMENT_VERSION = 1
FIGURE_KINDS = ("figure", "chart", "table", "matrix")


class GraphStore(Protocol):
    """See specs/001-add-graph-database/contracts/graph-store.md."""
    name: str

    def upsert_fragment(self, fragment: dict) -> None: ...
    def delete_doc(self, doc_id: str) -> int: ...
    def set_links(self, derived: dict) -> None: ...
    def clear(self) -> None: ...
    def reports(self) -> list[dict]: ...
    def nodes(self, label: str) -> list[dict]: ...
    def neighbours(self, node_id: str, rel: str | None = None, direction: str = "both") -> list[dict]: ...
    def stats(self) -> dict: ...
    def ping(self) -> bool: ...


# ----------------------------------------------------------------------------- normalisers

MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")
_MONTH_RE = "|".join([m for m in MONTHS] + [m[:3] for m in MONTHS] + ["sept"])
_PERIOD_RE = re.compile(rf"[\s,\-–]+(?:(?:{_MONTH_RE})\.?|q[1-4]|[1-4]q|h[12]|[12]h)\s*'?(?:\d{{4}}|\d{{2}})\s*$", re.I)
_PERIOD_TIGHT_RE = re.compile(r"[\s,\-–]+[1-4]q\d{2}\s*$", re.I)
_LEGAL_RE = re.compile(r"\s+(?:ab|plc|sa|se|nv|ag|inc|ltd|limited|corp|corporation|group|holdings?|spa|asa|oyj)\.?$")


def norm_name(s: str | None) -> str:
    """Case-folded, accents stripped, punctuation turned into spaces, single spaces."""
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    s = re.sub(r"[^\w@.&+]+", " ", s.casefold())
    return re.sub(r"\s+", " ", s).strip(" .")


def series_key(publication_name: str | None) -> str:
    """'The Money Map April 2025' -> 'the money map'; '' when the name carries no month/quarter/half-year suffix."""
    name = str(publication_name or "").strip()
    stripped = _PERIOD_RE.sub("", name)
    if stripped == name:
        stripped = _PERIOD_TIGHT_RE.sub("", name)
    return norm_name(stripped) if stripped != name and stripped.strip() else ""


def caption_key(caption: str | None) -> str:
    """Figure caption without the printed number and without bracketed units: 'Fig 14: X (%)' -> 'x'."""
    s = re.sub(r"^\s*(?:fig(?:ure)?|chart|table|exhibit)\.?\s*\d+[a-z]?\s*[:.\-–]?\s*", "", str(caption or ""), flags=re.I)
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", s)
    return norm_name(re.sub(r"[,;:]", " ", s))


def analyst_key(name: str | None, email: str | None = "") -> str:
    return (email or "").strip().lower() or norm_name(name)


def company_key(name: str | None, ticker: str | None = "") -> str:
    return norm_name(ticker) if ticker else _LEGAL_RE.sub("", norm_name(name))


def sector_key(name: str | None) -> str:
    return norm_name(name)


def node_id(label: str, key: str) -> str:
    return f"{label}:{key}"


# ----------------------------------------------------------------------------- fragment -> elements

def fragment_elements(fragment: dict) -> tuple[list[dict], list[dict]]:
    """Nodes and relationships owned by one report."""
    doc = fragment["doc_id"]
    rep = dict(fragment.get("report") or {})
    rid = node_id(REPORT, doc)
    nodes = [{"id": rid, "label": REPORT, "key": doc, "props": {"doc_id": doc, **rep}}]
    rels: list[dict] = []

    def add(label: str, key: str, props: dict, rel: str, rel_props: dict | None = None, src: str = rid):
        if not key:
            return
        nid = node_id(label, key)
        nodes.append({"id": nid, "label": label, "key": key, "props": props})
        rels.append({"type": rel, "from": src, "to": nid, "props": rel_props or {}})

    for a in fragment.get("analysts", []):
        add(ANALYST, a["key"], {"name": a["name"], "email": a.get("email", "")}, AUTHORED_BY, {"order": a.get("order", 0)})
    companies = fragment.get("companies", [])
    for c in companies:
        # One key per company whatever the report: by name (a ticker is only known for single-company reports,
        # so keying by it would split a company in two). The ticker is kept only when known, so a report without
        # it never blanks it out. Rating, target and prices in the metadata are the report's, not per company:
        # they belong to a company only when it is the report's only one.
        props = {"name": c["name"], **({"ticker": c["ticker"]} if c.get("ticker") else {})}
        rel_props = ({k: rep.get(k, "") for k in ("rating", "target_price", "share_price", "priced_as_of")}
                     if len(companies) == 1 else {})
        add(COMPANY, company_key(c["name"]) or c["key"], props, COVERS, rel_props)
    for s in fragment.get("sectors", []):
        add(SECTOR, s["key"], {"name": s["name"]}, IN_SECTOR)
    if rep.get("publication_type"):
        add(PUBTYPE, norm_name(rep["publication_type"]), {"name": rep["publication_type"]}, OF_TYPE)
    in_figure: set[str] = set()
    for f in fragment.get("figures", []):
        fid = node_id(FIGURE, f["key"])
        add(FIGURE, f["key"], {"doc_id": doc, "label": f["label"], "caption": f["caption"],
                               "caption_key": f["caption_key"], "kind": f.get("kind", ""),
                               "has_facts": bool(f.get("has_facts"))}, CONTAINS_FIGURE)
        for pid in f.get("passages", []):
            rels.append({"type": CONTAINS_PASSAGE, "from": fid, "to": node_id(PASSAGE, pid), "props": {}})
            in_figure.add(pid)
    kinds = fragment.get("passage_kinds") or {}
    for pid in fragment.get("passages", []):
        add(PASSAGE, pid, {"doc_id": doc, "kind": kinds.get(pid, "")}, CONTAINS_PASSAGE)
    return nodes, rels
