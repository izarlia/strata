"""Local tests for the Strata generalized classifier core.

Proves the generalization claim without hitting AWS: the same code classifies
against a defense profile, an oil-and-gas profile, and a freeform plain-English
policy, all producing the same output schema.

Run: PYTHONPATH=. .venv/bin/python -m pytest strata/test_classifier_core.py -v
"""
from __future__ import annotations

import io
import json
from unittest.mock import MagicMock

from strata.classifier_core import (
    Profile,
    classify,
    build_prompt,
    profile_from_freeform_policy,
)


def _mock_bedrock(classification: str, confidence: float,
                  reasoning: str = "test", indicators=None) -> MagicMock:
    """Mock bedrock-runtime returning a well-formed classification."""
    payload = {
        "content": [{"text": json.dumps({
            "classification": classification,
            "confidence": confidence,
            "reasoning": reasoning,
            "matched_indicators": indicators or [],
        })}]
    }
    client = MagicMock()
    client.invoke_model.return_value = {"body": io.BytesIO(json.dumps(payload).encode())}
    return client


class TestProfileLoading:
    def test_defense_profile_loads(self) -> None:
        p = Profile.load("defense")
        assert p.id == "defense"
        assert "ITAR" in p.label_ids
        assert "CUI" in p.label_ids
        assert "UNCLASSIFIED" in p.label_ids

    def test_oil_and_gas_profile_loads(self) -> None:
        p = Profile.load("oil-and-gas")
        assert p.id == "oil-and-gas"
        assert "EXPLORATION_PROPRIETARY" in p.label_ids
        assert "EXPORT_CONTROLLED" in p.label_ids
        # Five categories proves the pipeline isn't hardcoded to three labels.
        assert len(p.categories) == 5


class TestStructuredClassification:
    def test_defense_itar(self) -> None:
        p = Profile.load("defense")
        client = _mock_bedrock("ITAR", 0.99, "USML Category VIII reference")
        result = classify("USML Category VIII technical data", p, bedrock_client=client)
        assert result.classification == "ITAR"
        assert result.profile_id == "defense"
        assert result.needs_review is False

    def test_oil_and_gas_exploration(self) -> None:
        p = Profile.load("oil-and-gas")
        client = _mock_bedrock("EXPLORATION_PROPRIETARY", 0.95, "seismic survey data")
        result = classify("Seismic survey results for block 42", p, bedrock_client=client)
        assert result.classification == "EXPLORATION_PROPRIETARY"
        assert result.profile_id == "oil-and-gas"

    def test_low_confidence_sets_needs_review(self) -> None:
        p = Profile.load("oil-and-gas")
        client = _mock_bedrock("OPERATIONAL_SENSITIVE", 0.62)
        result = classify("ambiguous content", p, bedrock_client=client)
        assert result.needs_review is True

    def test_out_of_range_label_defaults_safely(self) -> None:
        # If the model returns a label not in the profile, fall back to the
        # last (safest-default) category at confidence 0.0 — never route to
        # an unknown tier.
        p = Profile.load("defense")
        client = _mock_bedrock("TOP_SECRET", 0.99)  # not a valid label
        result = classify("text", p, bedrock_client=client)
        assert result.classification == "UNCLASSIFIED"  # last category
        assert result.confidence == 0.0
        assert result.needs_review is True


class TestFreeformPolicy:
    def test_freeform_policy_classifies(self) -> None:
        # The "describe your policy in plain English" wow.
        policy = (
            "Label anything containing customer credit card numbers or bank "
            "details as PCI. Label contracts and pricing as CONFIDENTIAL. "
            "Everything else is PUBLIC."
        )
        profile = profile_from_freeform_policy(policy)
        client = _mock_bedrock("PCI", 0.91, "contains a 16-digit card number")
        result = classify("Customer card 4111 1111 1111 1111", profile,
                          bedrock_client=client)
        assert result.classification == "PCI"
        assert result.profile_id == "custom"

    def test_freeform_prompt_embeds_policy_text(self) -> None:
        policy = "Flag anything mentioning Project Titan as RESTRICTED."
        profile = profile_from_freeform_policy(policy)
        prompt = build_prompt(profile, "some document")
        # The user's policy text must reach the model verbatim.
        assert "Project Titan" in prompt
        assert "CLASSIFICATION POLICY" in prompt


class TestPromptConstruction:
    def test_structured_prompt_lists_all_labels(self) -> None:
        p = Profile.load("oil-and-gas")
        prompt = build_prompt(p, "document text")
        for label in p.label_ids:
            assert label in prompt

    def test_prompt_truncates_long_documents(self) -> None:
        p = Profile.load("defense")
        # Use a sentinel char that never appears in the prompt template so
        # we measure only how much of the document body made it through.
        huge = "\u2588" * 50000  # full-block char, not in any template text
        prompt = build_prompt(p, huge)
        # Document body capped at 10k chars to fit the context budget.
        assert prompt.count("\u2588") == 10000
