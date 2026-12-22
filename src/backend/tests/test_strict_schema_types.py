"""QA-413 D-1: OpenAI strict decoding rejects a schema node without a type."""
import pytest

from app.models.truth_engine_residual import RawSemanticResidualEnvelope
from app.providers.llm_provider import LLMProvider


def test_strict_schema_refuses_an_untyped_field_before_it_reaches_the_provider():
    with pytest.raises(ValueError):
        LLMProvider._strict_schema({"type": "object", "additionalProperties": False,
                                    "properties": {"value": {"title": "Value"}}})


def test_semantic_residual_envelope_is_expressible_in_strict_decoding():
    LLMProvider._strict_schema(LLMProvider._compact_schema(RawSemanticResidualEnvelope.model_json_schema()))
