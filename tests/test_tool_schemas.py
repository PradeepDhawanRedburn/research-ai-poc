"""Foundry registers the agent's function tools with strict=True, which rejects a schema unless every property is
listed in `required` (optional values are expressed as nullable types instead). The service only says so when
`agents` runs, so check it here."""
import pytest

from research_qa.agent import tools


@pytest.mark.parametrize("name, schema", [
    (tools.FACTS_TOOL, tools.FACTS_PARAMETERS),
    (tools.FIGURE_TOOL, tools.FIGURE_PARAMETERS),
    (tools.GRAPH_TOOL, tools.GRAPH_PARAMETERS),
])
def test_strict_schema_requires_every_property(name, schema):
    assert schema.get("additionalProperties") is False, name
    assert set(schema["required"]) == set(schema["properties"]), name
