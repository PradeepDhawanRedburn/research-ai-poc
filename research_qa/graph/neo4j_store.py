"""Neo4j graph backend (GRAPH_BACKEND=neo4j; install the project with --extra graph).

Every node carries the common label `GraphNode` (unique `id`, indexed) plus its own label (Report, Analyst, ...).
Ownership as in base.py: `_docs` lists the reports a node or relationship came from, `_derived` marks what
links.derive_links produced. Only `GraphNode`/`GraphMeta` data is ever read, written or deleted, so the database
may hold other data. Labels and relationship types are fixed constants (base.LABELS, base.REL_TYPES), never input.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from ..config import settings
from .base import DERIVED_PROPS, LABELS, REL_TYPES, REPORT, fragment_elements

_HIDDEN = ("_docs", "_derived")


def _value(v):
    if isinstance(v, (str, bool, int, float)):
        return v
    if isinstance(v, (list, tuple, set)):
        items = [x for x in v if isinstance(x, (str, bool, int, float))]
        return items if len(items) == len(v) else json.dumps(list(v), ensure_ascii=False)
    return json.dumps(v, ensure_ascii=False)


def _clean(props: dict) -> dict:
    return {k: _value(v) for k, v in props.items() if v is not None}


def _label(label: str) -> str:
    if label not in LABELS:
        raise ValueError(f"unknown graph label {label!r}")
    return label


def _rel(rel: str) -> str:
    if rel not in REL_TYPES:
        raise ValueError(f"unknown graph relationship {rel!r}")
    return rel


def _grouped(items: list[dict], key: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for item in items:
        out.setdefault(item[key], []).append(item)
    return out


class Neo4jGraph:
    name = "neo4j"

    def __init__(self, uri: str | None = None, user: str | None = None, password: str | None = None,
                 database: str | None = None) -> None:
        from neo4j import GraphDatabase

        self.database = database or settings.neo4j_database
        self.driver = GraphDatabase.driver(uri or settings.neo4j_uri,
                                           auth=(user or settings.neo4j_user, password or settings.neo4j_password))
        try:
            self._run("CREATE CONSTRAINT graph_node_id IF NOT EXISTS FOR (n:GraphNode) REQUIRE n.id IS UNIQUE")
        except Exception:
            self.driver.close()   # unreachable or refused: do not leave the driver's connection pool behind
            raise

    def close(self) -> None:
        self.driver.close()

    # --- plumbing
    def _run(self, query: str, **params) -> list[dict]:
        records, _, _ = self.driver.execute_query(query, params, database_=self.database)
        return [r.data() for r in records]

    def _write(self, work) -> None:
        with self.driver.session(database=self.database) as s:
            s.execute_write(work)

    @staticmethod
    def _touch(tx) -> None:
        tx.run("MERGE (m:GraphMeta {id: 'meta'}) SET m.updated_at = $t",
               t=datetime.now(timezone.utc).isoformat(timespec="seconds")).consume()

    @staticmethod
    def _out(node: dict, labels: list[str]) -> dict:
        label = next((l for l in labels if l != "GraphNode"), "")
        props = {k: v for k, v in node.items() if k not in _HIDDEN and k not in ("id", "key")}
        return {"id": node["id"], "label": label, "key": node.get("key", ""), **props}

    # --- write
    @staticmethod
    def _delete_doc_tx(tx, doc_id: str) -> int:
        n = tx.run("MATCH (:GraphNode)-[r]->(:GraphNode) WHERE $doc IN r._docs "
                   "SET r._docs = [d IN r._docs WHERE d <> $doc] "
                   "WITH r WHERE size(r._docs) = 0 AND NOT r._derived DELETE r RETURN count(*) AS n",
                   doc=doc_id).single()["n"]
        n += tx.run("MATCH (n:GraphNode) WHERE $doc IN n._docs SET n._docs = [d IN n._docs WHERE d <> $doc] "
                    "WITH n WHERE size(n._docs) = 0 AND NOT n._derived DETACH DELETE n RETURN count(*) AS n",
                    doc=doc_id).single()["n"]
        Neo4jGraph._touch(tx)
        return n

    def delete_doc(self, doc_id: str) -> int:
        with self.driver.session(database=self.database) as s:
            return s.execute_write(self._delete_doc_tx, doc_id)

    def upsert_fragment(self, fragment: dict) -> None:
        doc = fragment["doc_id"]
        nodes, rels = fragment_elements(fragment)

        def work(tx):
            self._delete_doc_tx(tx, doc)
            for label, group in _grouped(nodes, "label").items():
                tx.run(f"UNWIND $rows AS row MERGE (n:GraphNode {{id: row.id}}) "
                       f"ON CREATE SET n:{_label(label)}, n._derived = false, n._docs = [] "
                       f"SET n += row.props, n.key = row.key, "
                       f"n._docs = CASE WHEN $doc IN n._docs THEN n._docs ELSE n._docs + $doc END",
                       rows=[{"id": e["id"], "key": e["key"], "props": _clean(e["props"])} for e in group],
                       doc=doc).consume()
            for rel, group in _grouped(rels, "type").items():
                tx.run(f"UNWIND $rows AS row MATCH (a:GraphNode {{id: row.from}}) MATCH (b:GraphNode {{id: row.to}}) "
                       f"MERGE (a)-[r:{_rel(rel)}]->(b) ON CREATE SET r._derived = false, r._docs = [] "
                       f"SET r += row.props, r._docs = CASE WHEN $doc IN r._docs THEN r._docs ELSE r._docs + $doc END",
                       rows=[{"from": e["from"], "to": e["to"], "props": _clean(e["props"])} for e in group],
                       doc=doc).consume()
            self._touch(tx)

        self._write(work)

    def set_links(self, derived: dict) -> None:
        def work(tx):
            tx.run("MATCH (:GraphNode)-[r]->(:GraphNode) WHERE r._derived DELETE r").consume()
            tx.run("MATCH (n:GraphNode) WHERE n._derived DETACH DELETE n").consume()
            tx.run("MATCH (n:GraphNode) REMOVE " + ", ".join(f"n.{p}" for p in DERIVED_PROPS)).consume()
            for label, group in _grouped(derived.get("nodes", []), "label").items():
                tx.run(f"UNWIND $rows AS row MERGE (n:GraphNode {{id: row.id}}) SET n:{_label(label)}, "
                       f"n += row.props, n.key = row.key, n._derived = true, n._docs = []",
                       rows=[{"id": e["id"], "key": e["key"], "props": _clean(e["props"])} for e in group]).consume()
            for rel, group in _grouped(derived.get("rels", []), "type").items():
                tx.run(f"UNWIND $rows AS row MATCH (a:GraphNode {{id: row.from}}) MATCH (b:GraphNode {{id: row.to}}) "
                       f"CREATE (a)-[r:{_rel(rel)}]->(b) SET r += row.props, r._derived = true, r._docs = []",
                       rows=[{"from": e["from"], "to": e["to"], "props": _clean(e["props"])} for e in group]).consume()
            rows = [{"id": k, "props": _clean(v)} for k, v in derived.get("props", {}).items()]
            tx.run("UNWIND $rows AS row MATCH (n:GraphNode {id: row.id}) SET n += row.props", rows=rows).consume()
            self._touch(tx)

        self._write(work)

    def clear(self) -> None:
        self._run("MATCH (n:GraphNode) DETACH DELETE n")
        self._run("MATCH (m:GraphMeta) DELETE m")

    # --- read
    def reports(self) -> list[dict]:
        return self.nodes(REPORT)

    def nodes(self, label: str) -> list[dict]:
        rows = self._run(f"MATCH (n:{_label(label)}:GraphNode) RETURN properties(n) AS n, labels(n) AS l ORDER BY n.id")
        return [self._out(r["n"], r["l"]) for r in rows]

    def neighbours(self, node_id: str, rel: str | None = None, direction: str = "both") -> list[dict]:
        pattern = f"[r:{_rel(rel)}]" if rel else "[r]"
        out = []
        if direction in ("out", "both"):
            out += [{"rel": r["t"], "dir": "out", "props": {k: v for k, v in r["p"].items() if k not in _HIDDEN},
                     "node": self._out(r["m"], r["l"])} for r in self._run(
                f"MATCH (n:GraphNode {{id: $id}})-{pattern}->(m:GraphNode) "
                f"RETURN type(r) AS t, properties(r) AS p, properties(m) AS m, labels(m) AS l", id=node_id)]
        if direction in ("in", "both"):
            out += [{"rel": r["t"], "dir": "in", "props": {k: v for k, v in r["p"].items() if k not in _HIDDEN},
                     "node": self._out(r["m"], r["l"])} for r in self._run(
                f"MATCH (n:GraphNode {{id: $id}})<-{pattern}-(m:GraphNode) "
                f"RETURN type(r) AS t, properties(r) AS p, properties(m) AS m, labels(m) AS l", id=node_id)]
        return sorted(out, key=lambda x: (x["rel"], x["node"]["id"]))

    def stats(self) -> dict:
        nodes = {r["l"]: r["n"] for r in self._run(
            "MATCH (n:GraphNode) RETURN [l IN labels(n) WHERE l <> 'GraphNode'][0] AS l, count(*) AS n")}
        rels = {r["t"]: r["n"] for r in self._run(
            "MATCH (:GraphNode)-[r]->(:GraphNode) RETURN type(r) AS t, count(*) AS n")}
        docs = [r["k"] for r in self._run("MATCH (n:Report:GraphNode) RETURN n.key AS k ORDER BY k")]
        meta = self._run("MATCH (m:GraphMeta {id: 'meta'}) RETURN m.updated_at AS t")
        return {"nodes": dict(sorted(nodes.items())), "rels": dict(sorted(rels.items())), "docs": docs,
                "updated_at": meta[0]["t"] if meta else ""}

    def ping(self) -> bool:
        try:
            self.driver.verify_connectivity()
            return True
        except Exception:  # noqa: BLE001 - reachability is the answer
            return False
