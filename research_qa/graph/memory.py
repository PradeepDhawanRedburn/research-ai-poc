"""In-process graph backend (GRAPH_BACKEND=memory): dictionaries, nothing to run. Used by tests and on machines
without Neo4j. Same elements and same semantics as the Neo4j backend (see base.py)."""
from __future__ import annotations

from datetime import datetime, timezone

from .base import DERIVED_PROPS, REPORT, fragment_elements


class MemoryGraph:
    name = "memory"

    def __init__(self) -> None:
        self.clear()

    # --- write
    def clear(self) -> None:
        self._nodes: dict[str, dict] = {}
        self._rels: dict[tuple[str, str, str], dict] = {}
        self.updated_at = ""
        self.loaded = False

    def _touch(self) -> None:
        self.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def _drop_node(self, nid: str) -> None:
        self._nodes.pop(nid, None)
        for k in [k for k in self._rels if nid in (k[1], k[2])]:
            del self._rels[k]

    def delete_doc(self, doc_id: str) -> int:
        n = 0
        for k, r in list(self._rels.items()):
            if doc_id in r["docs"]:
                r["docs"].discard(doc_id)
                if not r["docs"] and not r["derived"]:
                    del self._rels[k]
                    n += 1
        for nid, node in list(self._nodes.items()):
            if doc_id in node["docs"]:
                node["docs"].discard(doc_id)
                if not node["docs"] and not node["derived"]:
                    self._drop_node(nid)
                    n += 1
        self._touch()
        return n

    def upsert_fragment(self, fragment: dict) -> None:
        doc = fragment["doc_id"]
        self.delete_doc(doc)
        nodes, rels = fragment_elements(fragment)
        for e in nodes:
            node = self._nodes.setdefault(e["id"], {"id": e["id"], "label": e["label"], "key": e["key"], "props": {},
                                                     "docs": set(), "derived": False})
            node["props"].update(e["props"])
            node["docs"].add(doc)
        for e in rels:
            if e["from"] not in self._nodes or e["to"] not in self._nodes:
                continue
            rel = self._rels.setdefault((e["type"], e["from"], e["to"]),
                                        {"type": e["type"], "from": e["from"], "to": e["to"], "props": {},
                                         "docs": set(), "derived": False})
            rel["props"].update(e["props"])
            rel["docs"].add(doc)
        self._touch()

    def set_links(self, derived: dict) -> None:
        for k in [k for k, r in self._rels.items() if r["derived"]]:
            del self._rels[k]
        for nid in [nid for nid, n in self._nodes.items() if n["derived"]]:
            self._drop_node(nid)
        for node in self._nodes.values():
            for p in DERIVED_PROPS:
                node["props"].pop(p, None)
        for e in derived.get("nodes", []):
            self._nodes[e["id"]] = {"id": e["id"], "label": e["label"], "key": e["key"], "props": dict(e["props"]),
                                    "docs": set(), "derived": True}
        for e in derived.get("rels", []):
            if e["from"] in self._nodes and e["to"] in self._nodes:
                self._rels[(e["type"], e["from"], e["to"])] = {"type": e["type"], "from": e["from"], "to": e["to"],
                                                               "props": dict(e["props"]), "docs": set(),
                                                               "derived": True}
        for nid, p in derived.get("props", {}).items():
            if nid in self._nodes:
                self._nodes[nid]["props"].update(p)
        self.loaded = True
        self._touch()

    # --- read
    @staticmethod
    def _out(node: dict) -> dict:
        return {"id": node["id"], "label": node["label"], "key": node["key"], **node["props"]}

    def reports(self) -> list[dict]:
        return self.nodes(REPORT)

    def nodes(self, label: str) -> list[dict]:
        return sorted((self._out(n) for n in self._nodes.values() if n["label"] == label), key=lambda n: n["id"])

    def neighbours(self, node_id: str, rel: str | None = None, direction: str = "both") -> list[dict]:
        out = []
        for (t, a, b), r in self._rels.items():
            if rel and t != rel:
                continue
            if a == node_id and direction in ("out", "both") and b in self._nodes:
                out.append({"rel": t, "dir": "out", "props": dict(r["props"]), "node": self._out(self._nodes[b])})
            elif b == node_id and direction in ("in", "both") and a in self._nodes:
                out.append({"rel": t, "dir": "in", "props": dict(r["props"]), "node": self._out(self._nodes[a])})
        return sorted(out, key=lambda x: (x["rel"], x["node"]["id"]))

    def stats(self) -> dict:
        nodes: dict[str, int] = {}
        for n in self._nodes.values():
            nodes[n["label"]] = nodes.get(n["label"], 0) + 1
        rels: dict[str, int] = {}
        for r in self._rels.values():
            rels[r["type"]] = rels.get(r["type"], 0) + 1
        return {"nodes": dict(sorted(nodes.items())), "rels": dict(sorted(rels.items())),
                "docs": sorted(n["key"] for n in self._nodes.values() if n["label"] == REPORT),
                "updated_at": self.updated_at}

    def ping(self) -> bool:
        return True
