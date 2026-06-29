"""Strata — generalized, policy-driven document classifier core.

This module is the heart of the Strata accelerator. It replaces the
hardcoded ITAR/CUI/UNCLASSIFIED logic from the original hardcoded build with a
configuration-driven classifier that works for any industry.

Two modes of operation:

1. **Profile mode** — a structured JSON profile (see profiles/*.json) defines
   the sensitivity categories for an industry. The classifier asks Bedrock to
   assign one of those categories to a document.

2. **Freeform-policy mode** — the "describe your policy in plain English" wow.
   A user pastes a natural-language data-handling policy. The classifier feeds
   that policy to Bedrock as the classification rubric, alongside the allowed
   label set, and asks for a structured result.

Both modes produce the same output schema so everything downstream (storage
routing, risk dashboard, chat) is profile-agnostic.

Designed to run unchanged inside a Lambda — only dependency is boto3 + stdlib.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import boto3

# Default to Claude Haiku 4.5 via the US cross-region inference profile —
# same model the original pipeline standardized on. Overridable via env or
# the classify() argument so customers can swap models without code changes.
DEFAULT_BEDROCK_MODEL_ID = "us.anthropic.claude-haiku-4-5-20251001-v1:0"

# Below this confidence the document is flagged for human review regardless
# of label. A per-profile override is read from the profile when present.
DEFAULT_CONFIDENCE_THRESHOLD = 0.80


@dataclass
class Category:
    """One sensitivity category within a profile."""

    id: str
    display_name: str
    severity: str  # "critical" | "high" | "medium" | "low"
    description: str
    indicators: list[str] = field(default_factory=list)
    # Where a document of this category should live. Used to detect
    # misplaced data (current location != target) and drive remediation.
    target_location: str = ""


@dataclass
class Profile:
    """An industry profile: a named set of sensitivity categories.

    A profile is the structured, reusable form of a data-classification
    policy. The freeform-policy path produces an equivalent in-memory
    Profile so the rest of the pipeline does not care which path was used.
    """

    id: str
    display_name: str
    description: str
    categories: list[Category]
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD
    compliance_frameworks: list[str] = field(default_factory=list)

    @property
    def label_ids(self) -> list[str]:
        return [c.id for c in self.categories]

    def category_for(self, label: str) -> Optional[Category]:
        """Return the Category matching a label id, or None."""
        for category in self.categories:
            if category.id == label:
                return category
        return None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Profile:
        return cls(
            id=data["id"],
            display_name=data["display_name"],
            description=data.get("description", ""),
            categories=[
                Category(
                    id=c["id"],
                    display_name=c.get("display_name", c["id"]),
                    severity=c.get("severity", "medium"),
                    description=c["description"],
                    indicators=c.get("indicators", []),
                    target_location=c.get("target_location", ""),
                )
                for c in data["categories"]
            ],
            confidence_threshold=float(
                data.get("confidence_threshold", DEFAULT_CONFIDENCE_THRESHOLD)
            ),
            compliance_frameworks=data.get("compliance_frameworks", []),
        )

    @classmethod
    def load(cls, profile_id: str, profiles_dir: Optional[Path] = None) -> Profile:
        """Load a profile by id from the profiles/ directory."""
        base = profiles_dir or (Path(__file__).parent / "profiles")
        path = base / f"{profile_id}.json"
        with path.open(encoding="utf-8") as handle:
            return cls.from_dict(json.load(handle))


@dataclass
class ClassificationResult:
    """Result of classifying one document. Profile-agnostic output schema."""

    classification: str  # one of the profile's label ids
    confidence: float  # 0.0 - 1.0
    reasoning: str  # human-readable explanation from the model
    matched_indicators: list[str]
    profile_id: str
    model_id: str
    classified_at: str  # ISO 8601 UTC
    needs_review: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def profile_from_freeform_policy(
    policy_text: str,
    *,
    profile_id: str = "custom",
    display_name: str = "Custom Policy",
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> Profile:
    """Build a Profile from a plain-English policy the user typed.

    This is the generalization wow: rather than parse the policy into rigid
    categories ourselves, we keep the whole policy as the classification
    rubric and represent it as a single-category Profile whose description
    carries the user's words. The prompt builder detects the freeform case
    and lets the model choose labels the policy implies.

    For demo predictability we still ask the model to return a label, but in
    freeform mode the allowed labels are discovered from the policy text by
    the model rather than constrained up front. See build_prompt().
    """
    return Profile(
        id=profile_id,
        display_name=display_name,
        description=policy_text.strip(),
        categories=[],  # empty signals freeform mode to build_prompt()
        confidence_threshold=confidence_threshold,
    )


def build_instructions(profile: Profile) -> str:
    """Build the classification rubric + JSON schema (no document body).

    Shared by the text and image (vision) paths so both classify against
    the same policy and return the same output shape.
    """
    if profile.categories:
        category_block = "\n".join(
            f"- **{c.id}** ({c.severity}): {c.description}"
            for c in profile.categories
        )
        allowed = " | ".join(profile.label_ids)
        return f"""You are a document classification system for the \
"{profile.display_name}" data-governance policy.

Classify the document into exactly ONE of these categories:

{category_block}

Respond in JSON only:
{{
  "classification": "{allowed}",
  "confidence": 0.0-1.0,
  "reasoning": "Brief explanation of why this category was assigned",
  "matched_indicators": ["specific terms or phrases found in the document"]
}}"""

    return f"""You are a document classification system. A data owner has \
described their classification policy in plain language. Apply it faithfully.

CLASSIFICATION POLICY:
---
{profile.description}
---

Choose a single, concise UPPERCASE label that best matches the policy. If the
policy names specific categories, use those exact names.

Respond in JSON only:
{{
  "classification": "THE_LABEL",
  "confidence": 0.0-1.0,
  "reasoning": "Brief explanation grounded in the policy",
  "matched_indicators": ["specific terms or phrases found in the document"]
}}"""


def build_prompt(profile: Profile, document_text: str) -> str:
    """Construct the text-classification prompt for profile or freeform mode."""
    truncated = document_text[:10000]  # keep within the model context budget
    return (
        build_instructions(profile)
        + f"\n\nDocument text to classify:\n---\n{truncated}\n---"
    )


def _parse_model_json(raw_text: str) -> dict[str, Any]:
    """Parse the model response, tolerating markdown code fences."""
    text = raw_text.strip()
    if text.startswith("```"):
        # Strip ```json ... ``` fences.
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    return json.loads(text)


def classify(
    document_text: str,
    profile: Profile,
    *,
    bedrock_client: Any = None,
    model_id: str = DEFAULT_BEDROCK_MODEL_ID,
) -> ClassificationResult:
    """Classify one document against a profile (or freeform policy).

    Args:
        document_text: The text to classify.
        profile: A structured Profile, or one built via
            profile_from_freeform_policy().
        bedrock_client: Optional pre-configured boto3 bedrock-runtime client
            (injected in tests).
        model_id: Bedrock model id; defaults to Claude Haiku 4.5.

    Returns:
        A ClassificationResult with a profile-agnostic shape.
    """
    if bedrock_client is None:
        bedrock_client = boto3.client("bedrock-runtime", region_name="us-east-1")

    prompt = build_prompt(profile, document_text)
    response = bedrock_client.invoke_model(
        modelId=model_id,
        contentType="application/json",
        accept="application/json",
        body=json.dumps({
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 512,
            "temperature": 0.0,  # deterministic for repeatable demos
            "messages": [{"role": "user", "content": prompt}],
        }),
    )

    body = json.loads(response["body"].read())
    result = _parse_model_json(body["content"][0]["text"])

    classification = str(result.get("classification", "")).upper().strip()
    confidence = float(result.get("confidence", 0.0))

    # In structured mode, reject any label outside the declared set so a
    # mis-behaving model can never route a document to an unknown tier.
    if profile.categories and classification not in profile.label_ids:
        classification = profile.label_ids[-1]  # last category = safest default
        confidence = 0.0

    return ClassificationResult(
        classification=classification,
        confidence=confidence,
        reasoning=str(result.get("reasoning", "")),
        matched_indicators=list(result.get("matched_indicators", [])),
        profile_id=profile.id,
        model_id=model_id,
        classified_at=datetime.now(timezone.utc).isoformat(),
        needs_review=confidence < profile.confidence_threshold,
    )


def classify_image(
    image_b64: str,
    media_type: str,
    profile: Profile,
    *,
    bedrock_client: Any = None,
    model_id: str = DEFAULT_BEDROCK_MODEL_ID,
) -> ClassificationResult:
    """Classify an image document using Claude's vision capability.

    Sends the image directly to a multimodal Claude model alongside the
    same classification rubric used for text — so scanned documents,
    diagrams, screenshots, and photos are classified without a separate
    OCR step. Returns the same profile-agnostic ClassificationResult.
    """
    if bedrock_client is None:
        bedrock_client = boto3.client("bedrock-runtime", region_name="us-east-1")

    instructions = build_instructions(profile) + (
        "\n\nClassify the document shown in the image above."
    )
    response = bedrock_client.invoke_model(
        modelId=model_id,
        contentType="application/json",
        accept="application/json",
        body=json.dumps({
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 512,
            "temperature": 0.0,
            "messages": [{
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": image_b64,
                        },
                    },
                    {"type": "text", "text": instructions},
                ],
            }],
        }),
    )

    body = json.loads(response["body"].read())
    result = _parse_model_json(body["content"][0]["text"])

    classification = str(result.get("classification", "")).upper().strip()
    confidence = float(result.get("confidence", 0.0))
    if profile.categories and classification not in profile.label_ids:
        classification = profile.label_ids[-1]
        confidence = 0.0

    return ClassificationResult(
        classification=classification,
        confidence=confidence,
        reasoning=str(result.get("reasoning", "")),
        matched_indicators=list(result.get("matched_indicators", [])),
        profile_id=profile.id,
        model_id=model_id,
        classified_at=datetime.now(timezone.utc).isoformat(),
        needs_review=confidence < profile.confidence_threshold,
    )
