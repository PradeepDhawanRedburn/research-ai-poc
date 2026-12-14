"""The corpus graph: reports, edition series, analysts, companies, sectors, figures and passages, and the links
between them. Derived from per-report fragments in the store (graph/<doc>.json, written by ingest) and loaded by
`index` into the backend GRAPH_BACKEND selects: none (off, the default), memory (in-process), neo4j.

Design: specs/001-add-graph-database/. Used only by the Markdown+ arm, in both modes and on both engines.
"""
from __future__ import annotations

import threading
import time

from ..config import settings
from .load import delete_doc, load

BACKENDS = ("none", "memory", "neo4j")
RETRY_AFTER_S = 60.0   # an unreachable backend is not tried again for this long; answers skip the graph meanwhile

_graph = None
_override = False
_failed: tuple[float, str] | None = None   # (when, error) of the last failed open
_lock = threading.Lock()


def open_graph():
    """The configured graph backend, created once per process; None when the graph is off.

    The memory backend loads itself from the store's fragments on first use, read-only: it reflects the store at
    that moment (restart the process, or run `index`, to see later ingests). A failed open is remembered for
    RETRY_AFTER_S, so a stopped Neo4j costs one connection attempt per minute, not one per question."""
    global _graph, _failed
    if _override:
        return _graph
    if not settings.graph_on:
        return None
    if settings.graph_backend not in BACKENDS:
        raise RuntimeError(f"GRAPH_BACKEND must be one of {list(BACKENDS)}, got {settings.graph_backend!r}")
    if _graph is not None:
        return _graph
    with _lock:  # eval workers and app threads: one of them opens, the others wait and share it
        if _graph is not None:
            return _graph
        if _failed is not None and time.monotonic() - _failed[0] < RETRY_AFTER_S:
            raise RuntimeError(_failed[1])
        try:
            _graph = _open()
            _failed = None
        except Exception as e:
            _failed = (time.monotonic(), str(e))
            raise
    return _graph


def _open():
    if settings.graph_backend == "memory":
        from ..storage import open_store
        from .memory import MemoryGraph

        g = MemoryGraph()
        load(open_store(), g, persist=False)
        return g
    try:
        from .neo4j_store import Neo4jGraph
    except ImportError as e:
        raise RuntimeError("GRAPH_BACKEND=neo4j needs the neo4j driver: install the project with "
                           "--extra graph") from e
    if not settings.neo4j_password:
        raise RuntimeError("GRAPH_BACKEND=neo4j needs NEO4J_PASSWORD (and NEO4J_URI, NEO4J_USER) in .env")
    try:
        return Neo4jGraph()
    except Exception as e:  # noqa: BLE001 - one readable line for the CLI and the answer's errors
        raise RuntimeError(f"Neo4j at {settings.neo4j_uri} not reachable: {type(e).__name__}: "
                           f"{str(e)[:160]}") from e


def graph_or_error():
    """(graph or None, error string): answering uses this so an unreachable backend never fails an answer."""
    try:
        return open_graph(), ""
    except Exception as e:  # noqa: BLE001
        return None, f"graph skipped: {type(e).__name__}: {str(e)[:200]}"


def set_graph(graph) -> None:
    """For tests: use this graph (or None for 'off') whatever GRAPH_BACKEND says. `reset_graph()` undoes it."""
    global _graph, _override, _failed
    _graph, _override, _failed = graph, True, None


def reset_graph() -> None:
    global _graph, _override, _failed
    _graph, _override, _failed = None, False, None


__all__ = ["open_graph", "graph_or_error", "set_graph", "reset_graph", "load", "delete_doc", "BACKENDS"]
