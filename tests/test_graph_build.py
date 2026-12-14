"""The corpus graph is built from per-report fragments: normalisers, fragments, cross-report links, and loading into
a backend (memory here; the Neo4j backend runs the same checks when NEO4J_URI is reachable)."""
import os

import pytest

from research_qa.graph import base, links
from research_qa.graph.fragment import build_fragment
from research_qa.graph.load import load
from research_qa.graph.memory import MemoryGraph
from research_qa.storage import LocalStore, graph_key


# ----------------------------------------------------------------------------- normalisers

def test_series_key_strips_a_trailing_period():
    assert base.series_key("The Money Map April 2025") == "the money map"
    assert base.series_key("The Money Map  JULY 2025") == "the money map"
    assert base.series_key("Sector Outlook Q3 2025") == "sector outlook"
    assert base.series_key("Sector Outlook 3Q25") == "sector outlook"
    assert base.series_key("Winter of Discontent") == ""
    assert base.series_key("") == ""


def test_caption_key_ignores_units_and_figure_numbers():
    assert base.caption_key("Atlanta Fed wage tracker (%)") == "atlanta fed wage tracker"
    assert base.caption_key("Fig 14: Atlanta Fed wage tracker") == "atlanta fed wage tracker"
    assert base.caption_key("US ISM surveys") == "us ism surveys"


def test_entity_keys_prefer_email_and_ticker():
    assert base.analyst_key("Melissa Davies", "Melissa.Davies@Example.com") == "melissa.davies@example.com"
    assert base.analyst_key("Mélissa  Davies", "") == "melissa davies"
    assert base.company_key("Evolution AB", "EVO SS") == "evo ss"
    assert base.company_key("Evolution AB", "") == "evolution"


# ----------------------------------------------------------------------------- fragments

def metadata(title, date, analysts=(("Melissa Davies", "md@example.com"),), **extra):
    md = {"title": title, "date": date, "published_date": date, "publication_name": title,
          "publication_type": "Blue Top", "report_type": "macro_or_sector", "sectors": ["Economics"],
          "analysts": [a for a, _ in analysts], "analyst_contacts": [{"name": a, "email": e} for a, e in analysts]}
    md.update(extra)
    return md


def chunk(doc, n, kind="text", figure_id="", label="", caption=""):
    return {"id": f"{doc}-{n:05d}", "doc_id": doc, "chunk": n, "kind": kind, "figure_id": figure_id, "figure_label": label,
            "figure": label, "caption": caption, "text": "x"}


def money_map(doc, title, date, wage_label, wage_id):
    chunks = [chunk(doc, 0, "metadata"), chunk(doc, 1),
              chunk(doc, 2, "chart", wage_id, wage_label, "Atlanta Fed wage tracker (%)"),
              chunk(doc, 3, "chart", f"{doc}:9:only", "Fig 9", f"Only in {doc}")]
    facts = [{"doc_id": doc, "figure": wage_label, "figure_id": wage_id, "caption": "x", "kind": "native_chart"}]
    return build_fragment(doc, metadata(title, date), chunks, facts, raw_sha="sha")


def test_fragment_has_the_schema_keys_and_figures():
    f = money_map("RA01220", "The Money Map April 2025", "2025-04-30", "Fig 18", "RA01220:17:223a7e99")
    for key in ("version", "doc_id", "report", "analysts", "companies", "sectors", "figures", "passages", "warnings"):
        assert key in f, key
    assert f["report"]["series_key"] == "the money map"
    assert f["analysts"] == [{"key": "md@example.com", "name": "Melissa Davies", "email": "md@example.com", "order": 0}]
    wage = next(x for x in f["figures"] if x["label"] == "Fig 18")
    assert wage["caption_key"] == "atlanta fed wage tracker" and wage["has_facts"] and wage["passages"] == ["RA01220-00002"]
    assert len(f["passages"]) == 4 and f["warnings"] == []


def test_fragment_without_metadata_still_has_figures_and_a_warning():
    f = build_fragment("X1", {}, [chunk("X1", 0, "table", "X1:1:aa", "Fig 1", "A table")], [], raw_sha="")
    assert [x["label"] for x in f["figures"]] == ["Fig 1"] and f["passages"] == ["X1-00000"]
    assert any("analysts" in w for w in f["warnings"]) and any("date" in w for w in f["warnings"])


# ----------------------------------------------------------------------------- links

def two_editions():
    return [money_map("RA01734", "The Money Map July 2025", "2025-07-23", "Fig 14", "RA01734:14:223a7e99"),
            money_map("RA01220", "The Money Map April 2025", "2025-04-30", "Fig 18", "RA01220:17:223a7e99")]


def test_editions_are_ordered_by_date_and_chained():
    d = links.derive_links(two_editions())
    nxt = [r for r in d["rels"] if r["type"] == "NEXT_EDITION"]
    assert [(r["from"], r["to"]) for r in nxt] == [("Report:RA01220", "Report:RA01734")]
    assert nxt[0]["props"]["days_between"] == 84
    editions = {r["from"]: r["props"]["edition_index"] for r in d["rels"] if r["type"] == "IN_SERIES"}
    assert editions == {"Report:RA01220": 1, "Report:RA01734": 2}


def test_same_figure_links_only_matching_captions_across_editions():
    d = links.derive_links(two_editions())
    same = [r for r in d["rels"] if r["type"] == "SAME_FIGURE_AS"]
    assert len(same) == 1
    assert {same[0]["props"]["from_label"], same[0]["props"]["to_label"]} == {"Fig 18", "Fig 14"}


def test_ambiguous_edition_order_gives_no_link_and_a_warning():
    frags = two_editions()
    frags[0]["report"]["published_date"] = frags[0]["report"]["date"] = "2025-04-30"
    d = links.derive_links(frags)
    assert not [r for r in d["rels"] if r["type"] == "NEXT_EDITION"]
    assert d["warnings"]["RA01220"] and d["warnings"]["RA01734"]


def test_entities_from_several_reports_merge_into_one_node():
    d = links.derive_links(two_editions())
    assert d["aliases"]["Analyst:md@example.com"] == ["Melissa Davies"]


# ----------------------------------------------------------------------------- load into a backend

def backends():
    yield pytest.param(lambda: MemoryGraph(), id="memory")
    if os.environ.get("GRAPH_TEST_NEO4J"):  # opt-in: wipes the configured Neo4j database
        def neo():
            from research_qa.graph.neo4j_store import Neo4jGraph

            return Neo4jGraph()
        yield pytest.param(neo, id="neo4j")


@pytest.fixture(params=list(backends()))
def graph(request):
    g = request.param()
    g.clear()
    yield g
    g.clear()


def seeded_store(tmp_path):
    store = LocalStore(tmp_path / "s")
    for f in two_editions():
        store.put_json(graph_key(f["doc_id"]), f)
    store.put_json("manifest.json", {"RA01220": {"warnings": []}, "RA01734": {"warnings": []}})
    return store


def test_load_is_idempotent_and_delete_keeps_shared_entities(tmp_path, graph):
    store = seeded_store(tmp_path)
    first = load(store, graph)["stats"]
    assert first["nodes"]["Report"] == 2 and first["nodes"]["Series"] == 1 and first["nodes"]["Analyst"] == 1
    assert first["rels"]["NEXT_EDITION"] == 1 and first["rels"]["SAME_FIGURE_AS"] == 1
    again = load(store, graph)["stats"]
    assert {k: v for k, v in again.items() if k != "updated_at"} == {k: v for k, v in first.items() if k != "updated_at"}
    assert load(store, graph, reset=True)["stats"]["nodes"] == first["nodes"]

    from research_qa.graph.load import delete_doc

    store.delete(graph_key("RA01734"))
    delete_doc(store, graph, "RA01734")
    s = graph.stats()
    assert s["docs"] == ["RA01220"] and s["nodes"]["Analyst"] == 1
    assert s["rels"].get("NEXT_EDITION", 0) == 0 and s["rels"].get("SAME_FIGURE_AS", 0) == 0


def test_reports_ingested_before_fragments_are_backfilled_from_the_store(tmp_path):
    store = LocalStore(tmp_path / "s")
    store.put("raw/RA1.docx", b"x", "application/octet-stream")
    store.put("markdown/RA1.md", "---\ndoc_id: RA1\nanalysts: Ann Lee <ann@example.com>\n---\n# T\n", "text/markdown")
    store.put_jsonl("chunks/RA1.jsonl", [chunk("RA1", 0), chunk("RA1", 1, "chart", "RA1:1:aa", "Fig 1", "A chart")])
    store.put_json("facts/RA1.json", [])
    store.put_json("manifest.json", {"RA1": {"analysts": ["Ann Lee"], "title": "Report One", "date": "2025-01-01",
                                             "metadata": {"title": "Report One", "date": "2025-01-01",
                                                          "sectors": "Economics"}}})
    g = MemoryGraph()
    res = load(store, g)
    assert res["backfilled"] == ["RA1"] and store.exists(graph_key("RA1"))
    assert [a["key"] for a in g.nodes("Analyst")] == ["ann@example.com"]
    assert g.stats()["nodes"]["Figure"] == 1 and load(store, g)["backfilled"] == []


def test_load_applies_the_access_list(tmp_path, graph):
    store = seeded_store(tmp_path)
    store.put_json("acl.json", {"default": ["public"], "docs": {"RA01734": ["group:macro"]}})
    load(store, graph)
    acl = {r["key"]: r.get("acl") for r in graph.reports()}
    assert acl == {"RA01220": ["public"], "RA01734": ["group:macro"]}
