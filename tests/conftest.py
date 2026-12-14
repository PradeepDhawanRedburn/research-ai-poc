"""Tests never touch the graph configured in .env (GRAPH_BACKEND): code paths such as reconcile open the graph
themselves, and deleting a test report from a real Neo4j re-derives its links from the test store, wiping the
edition and same-figure links of the real corpus. Every test starts with the graph off; a test that needs one
calls set_graph() with its own MemoryGraph (or the opt-in Neo4j fixture)."""
import dataclasses

import pytest

from research_qa import graph
from research_qa.config import settings


@pytest.fixture(autouse=True)
def _graph_off(monkeypatch):
    # open_graph() reads these settings: off also after a test's own reset_graph()
    monkeypatch.setattr(graph, "settings", dataclasses.replace(settings, graph_backend="none"))
    graph.set_graph(None)
    yield
    graph.reset_graph()
