"""Loading graph fragments from the store into a backend: the graph is derived and rebuildable from the store alone.

`load` is what `index` calls (`--reset` clears first); `delete_doc` is what `reconcile` calls. Both re-derive the
cross-report links over every fragment still in the store, so editions and same-figure links stay consistent.
"""
from __future__ import annotations

from pathlib import PurePosixPath

from .. import acl as access
from ..storage import GRAPH, MANIFEST, Store
from .links import derive_links

WARN_PREFIX = "graph: edition"


def fragments(store: Store) -> list[dict]:
    return [store.json(k) for k in sorted(store.keys(f"{GRAPH}/", ".json"))]


def fragment_ids(store: Store) -> list[str]:
    return sorted(PurePosixPath(k).stem for k in store.keys(f"{GRAPH}/", ".json"))


def _relink(store: Store, graph, frags: list[dict], persist: bool = True) -> dict:
    derived = derive_links(frags)
    graph.set_links(derived)
    if persist:
        _record_warnings(store, derived["warnings"])
    return derived


def _record_warnings(store: Store, warnings: dict[str, list[str]]) -> None:
    """Edition-order warnings belong to the reports involved: replace them in each manifest entry."""
    if not store.exists(MANIFEST):
        return
    manifest = store.json(MANIFEST, {})
    changed = False
    for doc, entry in manifest.items():
        old = list(entry.get("warnings") or [])
        new = [w for w in old if not w.startswith(WARN_PREFIX)] + list(warnings.get(doc, []))
        if new != old:
            entry["warnings"] = new
            changed = True
    if changed:
        store.put_json(MANIFEST, manifest)


def _missing(store: Store) -> list[dict]:
    """Fragments for ingested reports that have none in the store (ingested before fragments existed)."""
    from .fragment import fragment_from_store

    have = set(fragment_ids(store))
    out = []
    for doc in store.doc_ids():
        if doc not in have:
            f = fragment_from_store(store, doc)
            if f is not None:
                out.append(f)
    return out


def backfill(store: Store) -> list[str]:
    """Write graph/<doc>.json for ingested reports that have none (ingested before fragments existed)."""
    from ..storage import graph_key

    made = _missing(store)
    for f in made:
        store.put_json(graph_key(f["doc_id"]), f)
    return [f["doc_id"] for f in made]


def load(store: Store, graph, doc_ids: list[str] | None = None, reset: bool = False, persist: bool = True) -> dict:
    """Upsert the fragments of `doc_ids` (all when None) and re-derive links. Returns counts and warnings.
    Reports ingested before fragments existed get one built from the store first (`backfilled`).

    `persist=False` is a read-only load (the in-process memory graph built on first use by answering, status or
    an eval worker): missing fragments are built in memory only and the manifest's warnings are left alone, so
    readers never write to the store and never race `ingest` over manifest.json."""
    if persist:
        made = backfill(store)
        frags = fragments(store)
    else:
        extra = _missing(store)
        made = [f["doc_id"] for f in extra]
        frags = sorted(fragments(store) + extra, key=lambda f: f["doc_id"])
    if reset:
        graph.clear()
    acl_map = access.load(store)
    wanted = set(doc_ids) if doc_ids and not reset else None
    loaded = 0
    for f in frags:
        if wanted is not None and f["doc_id"] not in wanted:
            continue
        f = dict(f, report=dict(f.get("report") or {}, acl=access.for_doc(acl_map, f["doc_id"])))
        graph.upsert_fragment(f)
        loaded += 1
    derived = _relink(store, graph, frags, persist)
    return {"loaded": loaded, "backfilled": made, "stats": graph.stats(), "warnings": derived["warnings"]}


def delete_doc(store: Store, graph, doc_id: str) -> int:
    """Remove a report from the graph (its fragment is already gone from the store) and re-derive links."""
    n = graph.delete_doc(doc_id)
    _relink(store, graph, fragments(store))
    return n
