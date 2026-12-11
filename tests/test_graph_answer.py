"""The Markdown+ arm uses the graph: single-pass adds passages from linked reports, the agent may call explore_graph.
Access control applies to graph results, the Word arm and GRAPH_BACKEND=none are untouched, and a failing graph
never fails an answer."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from research_qa import graph as graph_pkg
from research_qa.config import settings
from research_qa.graph import query
from research_qa.graph.load import load
from research_qa.graph.memory import MemoryGraph
from research_qa.lc import answer as lc
from research_qa.schema import Chunk
from research_qa.storage import LocalStore, graph_key, set_store

from .test_graph_build import chunk, money_map


def company_report():
    from research_qa.graph.fragment import build_fragment

    md = {"title": "Winter of Discontent", "date": "2025-10-20", "published_date": "2025-10-20",
          "publication_name": "Winter of Discontent", "analysts": ["Andrew Tam"], "companies": ["Evolution AB"],
          "ticker": "EVO SS", "rating": "Sell", "target_price": "SEK610", "sectors": ["BLT: Transport & Leisure"]}
    return build_fragment("RA02283", md, [chunk("RA02283", 0)], [])


@pytest.fixture
def store(tmp_path):
    s = LocalStore(tmp_path / "s")
    frags = [money_map("RA01220", "The Money Map April 2025", "2025-04-30", "Fig 18", "RA01220:17:223a7e99"),
             money_map("RA01734", "The Money Map July 2025", "2025-07-23", "Fig 14", "RA01734:14:223a7e99"),
             company_report()]
    for f in frags:
        s.put_json(graph_key(f["doc_id"]), f)
        rows = [dict(chunk(f["doc_id"], 0, "metadata"), title=f["report"]["title"])]
        rows += [dict(c, title=f["report"]["title"], text=f"{c['caption']} in {f['doc_id']}")
                 for c in (chunk(f["doc_id"], 2, "chart", x["key"], x["label"], x["caption"]) for x in f["figures"])]
        s.put_jsonl(f"chunks/{f['doc_id']}.jsonl", rows)
    set_store(s)
    yield s
    set_store(None)


@pytest.fixture
def g(store):
    m = MemoryGraph()
    load(store, m)
    graph_pkg.set_graph(m)
    yield m
    graph_pkg.reset_graph()


# ----------------------------------------------------------------------------- query layer

def test_expand_matches_series_analyst_and_ticker(g):
    e = query.expand(g, "How did the Money Map's ECB view change between April and July?", ())
    assert [r["doc_id"] for r in e.reports] == ["RA01220", "RA01734"] and e.series
    e = query.expand(g, "What does Melissa Davies expect?", ())
    assert {r["doc_id"] for r in e.reports} == {"RA01220", "RA01734"}
    e = query.expand(g, "What is the target price for EVO?", ())
    assert [r["doc_id"] for r in e.reports] == ["RA02283"]
    assert query.expand(g, "What was US CPI in March?", ()).reports == []


def test_expand_follows_the_same_figure_into_the_other_edition(g):
    e = query.expand(g, "Compare the wage tracker in the April and July Money Maps", (),
                     figure_ids=["RA01220:17:223a7e99"])
    assert [(s["doc_id"], s["label"]) for s in e.same_figure] == [("RA01734", "Fig 14")]
    assert e.same_figure[0]["passages"] == ["RA01734-00002"]


def test_explore_returns_editions_and_same_figure(g):
    res = query.explore(g, "The Money Map", "editions", None, ())
    assert [(r["doc_id"], r["edition"]) for r in res["reports"]] == [("RA01220", 1), ("RA01734", 2)]
    res = query.explore(g, "Atlanta Fed wage tracker", "same_figure", None, ())
    assert [l["label"] for l in res["same_figure"][0]["links"]] == ["Fig 18", "Fig 14"]
    res = query.explore(g, None, None, "RA02283", ())
    assert res["companies"][0]["rating"] == "Sell" and res["analysts"] == ["Andrew Tam"]


def test_access_control_hides_restricted_reports(store, g):
    store.put_json("acl.json", {"default": ["public"], "docs": {"RA01734": ["group:macro"]}})
    load(store, g)
    e = query.expand(g, "Compare the April and July Money Maps", (), figure_ids=["RA01220:17:223a7e99"])
    assert [r["doc_id"] for r in e.reports] == ["RA01220"] and e.same_figure == []
    res = query.explore(g, "Melissa Davies", None, None, ())
    assert [r["doc_id"] for r in res["reports"]] == ["RA01220"] and "RA01734" not in str(res)
    assert [r["doc_id"] for r in query.explore(g, "Melissa Davies", None, None, ("group:macro",))["reports"]] == \
        ["RA01220", "RA01734"]


def test_a_failing_backend_is_reported_not_raised(g):
    class Broken:
        def reports(self):
            raise ConnectionError("neo4j down")

    e = query.expand(Broken(), "Money Map", ())
    assert "neo4j down" in e.skipped and e.reports == []
    assert "neo4j down" in query.explore(Broken(), "Money Map", None, None, ())["note"]


# ----------------------------------------------------------------------------- answer paths (langchain engine)

def fake_chunks(store):
    out = []
    for k in store.keys("chunks/", ".jsonl"):
        out += [Chunk.from_dict(c) for c in store.jsonl(k)]
    return out


@pytest.fixture
def engine(store, monkeypatch):
    chunks = fake_chunks(store)
    calls = []

    def retrieve(arm, query_, k, doc_id=None, info=None, principals=None):
        calls.append(doc_id)
        rows = [c for c in chunks if (doc_id is None and c.doc_id == "RA01220") or c.doc_id == doc_id]
        return rows[: k or 3]

    monkeypatch.setattr(lc, "_retrieve", retrieve)
    model = SimpleNamespace(invoke=lambda msgs: SimpleNamespace(content="answer [1]", usage_metadata={}))
    monkeypatch.setattr("research_qa.lc.models.chat_model", lambda: model)
    monkeypatch.setattr("research_qa.lc.models.usage_of", lambda msg: (0, 0, 0))
    monkeypatch.setattr(lc, "settings", replace(settings, stream_single_pass=False, single_pass_images=False,
                                                graph_expand_max=6, graph_expand_per_doc=3))
    return calls


def test_single_pass_adds_passages_from_linked_reports(g, engine):
    ans = lc.ask_single_pass("How did the Money Map's view change between April and July?", "markdown-plus")
    assert "RA01734" in engine and {p.doc_id for p in ans.passages} == {"RA01220", "RA01734"}
    step = next(s for s in ans.steps if s.kind == "graph")
    assert any("RA01734" in i for i in step.items) and [p.rank for p in ans.passages] == list(range(1, len(ans.passages) + 1))


def test_single_pass_is_unchanged_when_the_graph_is_off(store, engine):
    graph_pkg.set_graph(None)
    try:
        ans = lc.ask_single_pass("How did the Money Map's view change between April and July?", "markdown-plus")
    finally:
        graph_pkg.reset_graph()
    assert engine == [None] and not [s for s in ans.steps if s.kind == "graph"]
    assert {p.doc_id for p in ans.passages} == {"RA01220"}


def test_word_arm_never_uses_the_graph(g, engine):
    ans = lc.ask_single_pass("How did the Money Map's view change between April and July?", "word")
    assert engine == [None] and not [s for s in ans.steps if s.kind == "graph"]
    assert "explore_graph" not in [s["function"]["name"] for s in lc._tool_specs("word")]


def test_failing_graph_does_not_fail_the_answer(engine):
    class Broken:
        def reports(self):
            raise ConnectionError("neo4j down")

    graph_pkg.set_graph(Broken())
    try:
        ans = lc.ask_single_pass("Money Map April vs July", "markdown-plus")
    finally:
        graph_pkg.reset_graph()
    assert ans.text == "answer [1]" and any("graph skipped" in e and "neo4j down" in e for e in ans.errors)


# ----------------------------------------------------------------------------- answer paths (azure engine)

def test_azure_single_pass_adds_linked_passages(g, store, monkeypatch):
    from research_qa.agent import single_pass as sp

    asked = []

    def retrieve(arm, question, max_docs=None, doc_id=None, principals=None, filters=None):
        asked.append(doc_id)
        doc = doc_id or "RA01220"
        rows = [c for c in fake_chunks(store) if c.doc_id == doc]
        return {"references": [{"sourceData": dict(c.to_dict(), page_chunk=c.text)} for c in rows]}

    monkeypatch.setattr(sp, "retrieve", retrieve)
    reply = SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content="answer [1]"))])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: reply)))
    monkeypatch.setattr("research_qa.search.azure.openai_client", lambda: client)
    monkeypatch.setattr(sp, "settings", replace(settings, stream_single_pass=False, single_pass_images=False))
    ans = sp.ask_single_pass("Money Map April versus July", "markdown-plus")
    assert asked == [None, "RA01734"] and {p.doc_id for p in ans.passages} == {"RA01220", "RA01734"}
    assert any(s.kind == "graph" for s in ans.steps)


def test_foundry_run_tool_answers_explore_graph(g, store):
    import json

    from research_qa.agent import foundry
    from research_qa.schema import Answer

    ans = Answer(arm="markdown-plus", mode="agentic", question="q", text="")
    out = json.loads(foundry.run_tool(ans, store, "explore_graph",
                                      {"entity": None, "relation": None, "doc_id": "RA01734"}, True))
    assert [r["doc_id"] for r in out["reports"]] == ["RA01220", "RA01734"]
    assert {r["reason"] for r in out["reports"]} >= {"previous edition"}
    assert ans.tool_calls[0]["tool"] == "explore_graph" and ans.steps[0].kind == "graph"


def test_agent_explore_graph_tool_is_recorded(g, store):
    turns = iter([
        SimpleNamespace(content="", tool_calls=[{"name": "search_reports", "args": {"query": "q", "doc_id": None}, "id": "1"}]),
        SimpleNamespace(content="", tool_calls=[{"name": "explore_graph",
                                                 "args": {"entity": "The Money Map", "relation": "editions",
                                                          "doc_id": None}, "id": "2"}]),
        SimpleNamespace(content="Two editions [1]", tool_calls=[]),
    ])
    chat = lc.Chat("markdown-plus", store=store, model=lambda m, specs, force: next(turns),
                   retrieve=lambda q, k, d: [], principals=())
    assert "explore_graph" in [s["function"]["name"] for s in lc._tool_specs("markdown-plus")]
    import research_qa.lc.models as models

    orig = models.usage_of
    models.usage_of = lambda msg: (0, 0, 0)
    try:
        ans = chat.ask("Which editions of the Money Map exist?")
    finally:
        models.usage_of = orig
    call = next(c for c in ans.tool_calls if c["tool"] == "explore_graph")
    assert "2 reports" in call["result"] and any(s.kind == "graph" for s in ans.steps)


# ----------------------------------------------------------------------------- report catalogue

def test_catalogue_answers_questions_about_the_reports_themselves(g):
    cards = query.catalogue(g, "Which report is rated Sell, and what is its target price?", ())
    assert [c["doc_id"] for c in cards] == ["RA01220", "RA01734", "RA02283"]   # no entity named: every report
    text = query.render_catalogue(cards, 3)
    assert "all 3 reports" in text and "rating Sell" in text and "target price SEK610" in text
    assert "analysts: Andrew Tam" in text


def test_catalogue_marks_the_latest_and_previous_edition(g):
    cards = query.catalogue(g, "What did the latest Money Map edition expect from the ECB?", ())
    assert [c["doc_id"] for c in cards] == ["RA01220", "RA01734"]            # the series named: its editions only
    latest = cards[1]["series"]
    assert latest["edition"] == 2 and latest["of"] == 2 and latest["latest"] and latest["previous"] == "RA01220"
    text = query.render_catalogue(cards, 3)
    assert "2 of the 3 reports" in text and "edition 2 of 2 (the latest), previous edition RA01220" in text


def test_catalogue_stays_out_of_content_questions(g):
    assert query.catalogue(g, "What is the latest value of the wage tracker in Fig 14?", ()) == []  # content
    assert query.catalogue(g, "What is the value of the wage tracker in Fig 14?", ()) == []
    assert query.expand(g, "What is the value of the wage tracker in Fig 14?", ()).catalogue == []


def test_catalogue_respects_access_control(store, g):
    store.put_json("acl.json", {"default": ["public"], "docs": {"RA01734": ["group:macro"]}})
    load(store, g)
    cards = query.catalogue(g, "Which Money Map edition is the latest?", ())
    assert [c["doc_id"] for c in cards] == ["RA01220"] and cards[0]["series"]["latest"]
    assert "RA01734" not in query.render_catalogue(cards, 2)


def test_single_pass_adds_the_catalogue_as_a_citable_passage(g, engine):
    ans = lc.ask_single_pass("Which analysts wrote the reports, and which report is rated Sell?", "markdown-plus")
    cat = [p for p in ans.passages if p.id == "graph:catalogue"]
    assert len(cat) == 1 and "rating Sell" in cat[0].text and cat[0].source_file == ""
    assert [p.rank for p in ans.passages] == list(range(1, len(ans.passages) + 1))
    assert "report catalogue" in next(s for s in ans.steps if s.kind == "graph").title


def test_explore_without_a_starting_point_returns_the_whole_catalogue(g):
    import json

    from research_qa.agent import tools
    from research_qa.schema import Answer

    res = query.explore(g, None, None, None, ())
    assert [r["doc_id"] for r in res["reports"]] == ["RA01220", "RA01734", "RA02283"] and len(res["catalogue"]) == 3
    ans = Answer(arm="markdown-plus", mode="agentic", question="q", text="")
    out = json.loads(tools.graph_tool_output(ans, res))
    assert out["catalogue_passage"].startswith("[1] Report catalogue") and "catalogue" not in out
    assert [p.id for p in ans.passages] == ["graph:catalogue"]
    tools.graph_tool_output(ans, query.explore(g, "The Money Map", None, None, ()))   # a later call refreshes it
    assert len(ans.passages) == 1 and "2 of the 3 reports" in ans.passages[0].text


# ----------------------------------------------------------------------------- review fixes

def test_catalogue_needs_report_phrasing_or_a_named_entity(g):
    assert query.catalogue(g, "What is the latest value of the savings ratio in figure 3 of the report?", ()) == []
    assert query.catalogue(g, "Which report covers transport?", ()) != []
    assert query.catalogue(g, "How many reports are there?", ()) != []
    assert query.catalogue(g, "Is the July Money Map the latest?", ()) != []     # entity + broad word


def test_explore_returns_per_report_relations_for_an_entity(g):
    res = query.explore(g, "The Money Map", "analysts", None, ())
    assert {a["doc_id"] for a in res["analysts"]} == {"RA01220", "RA01734"} and not res["note"]
    assert res["reports"] == [] and len(res["catalogue"]) == 2
    res = query.explore(g, "EVO", "companies", None, ())
    assert res["companies"][0]["rating"] == "Sell" and res["companies"][0]["doc_id"] == "RA02283"


def test_a_multi_company_report_gives_no_company_the_report_rating():
    from research_qa.graph.base import COVERS, fragment_elements
    from research_qa.graph.fragment import build_fragment

    md = {"title": "Pair trade", "date": "2025-10-01", "companies": ["Evolution AB", "Kindred Group"],
          "ticker": "EVO SS", "rating": "Buy", "target_price": "500p"}
    nodes, rels = fragment_elements(build_fragment("RA09999", md, [chunk("RA09999", 0)], []))
    assert all(r["props"] == {} for r in rels if r["type"] == COVERS)
    single = fragment_elements(company_report())[0]
    assert "Company:evolution" in {n["id"] for n in nodes} and "Company:evolution" in {n["id"] for n in single}


def test_memory_graph_opened_for_answering_does_not_write_the_store(store, monkeypatch):
    import dataclasses

    store.put_json("manifest.json", {"RA01220": {"warnings": ["graph: edition stale"]}})
    before = sorted(store.keys(""))
    monkeypatch.setattr(graph_pkg, "settings", dataclasses.replace(settings, graph_backend="memory"))
    graph_pkg.reset_graph()
    g = graph_pkg.open_graph()
    assert "RA01734" in g.stats()["docs"] and graph_pkg.open_graph() is g
    assert sorted(store.keys("")) == before
    assert store.json("manifest.json")["RA01220"]["warnings"] == ["graph: edition stale"]


def test_a_failed_open_is_not_retried_for_every_question(monkeypatch):
    import dataclasses

    tries = []

    def broken():
        tries.append(1)
        raise RuntimeError("Neo4j at bolt://x not reachable")

    monkeypatch.setattr(graph_pkg, "settings", dataclasses.replace(settings, graph_backend="neo4j"))
    monkeypatch.setattr(graph_pkg, "_open", broken)
    graph_pkg.reset_graph()
    for _ in range(3):
        g, err = graph_pkg.graph_or_error()
        assert g is None and "not reachable" in err
    assert len(tries) == 1


def test_one_failing_report_keeps_the_rest_of_the_expansion(g, store):
    from research_qa.agent import tools

    def fetch(doc_id, k):
        raise ConnectionError("429")

    new, step, err = tools.graph_expand(g, store, "Which analysts wrote the Money Map reports?", [], (), fetch, 6, 3)
    assert new and new[0].id == "graph:catalogue" and step is not None
    assert "RA01220" in err and "429" in err


def test_agent_is_not_told_to_use_a_graph_tool_it_does_not_have():
    assert "explore_graph" not in lc.instructions("markdown-plus", graph=False)
    assert "explore_graph" in lc.instructions("markdown-plus", graph=True)
    assert "explore_graph" not in [s["function"]["name"] for s in lc._tool_specs("markdown-plus", graph=False)]


def test_foundry_explore_graph_uses_the_callers_principals(g, store):
    import json

    from research_qa.agent import foundry
    from research_qa.schema import Answer

    store.put_json("acl.json", {"default": ["public"], "docs": {"RA01734": ["group:macro"]}})
    load(store, g)
    args = {"entity": "The Money Map", "relation": None, "doc_id": None}
    ans = Answer(arm="markdown-plus", mode="agentic", question="q", text="")
    out = json.loads(foundry.run_tool(ans, store, "explore_graph", args, True, principals=()))
    assert [r["doc_id"] for r in out["reports"]] == ["RA01220"]
    out = json.loads(foundry.run_tool(ans, store, "explore_graph", args, True, principals=("group:macro",)))
    assert [r["doc_id"] for r in out["reports"]] == ["RA01220", "RA01734"]
