"""Strata Lambda handler — serves the web app and the JSON API.

Single Lambda behind a Function URL. Routes by HTTP method + path:

  GET  /                 -> the single-page web app (index.html)
  POST /classify         -> classify documents against a profile or freeform policy
  GET  /risk-summary     -> aggregated risk posture from DynamoDB
  POST /chat             -> ask a question about the classified inventory

Function URL events use the Lambda payload format 2.0, so the method is at
event['requestContext']['http']['method'] and the path at event['rawPath'].

Only dependency beyond stdlib is boto3, which the Lambda runtime provides.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import boto3

from classifier_core import (
    DEFAULT_BEDROCK_MODEL_ID,
    Profile,
    classify,
    profile_from_freeform_policy,
)

TABLE_NAME = os.environ.get("STRATA_TABLE", "StrataDocuments")
MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", DEFAULT_BEDROCK_MODEL_ID)
TOPIC_ARN = os.environ.get("STRATA_TOPIC_ARN", "")
BUCKET = os.environ.get("STRATA_BUCKET", "")

# Models the UI may select. All are Anthropic Claude family, so they share
# the same messages request format the classifier builds — switching is a
# drop-in. Validated server-side so a tampered request can't invoke an
# arbitrary, ungranted model.
ALLOWED_MODELS = {
    "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "us.anthropic.claude-opus-4-5-20251101-v1:0",
}

_dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
_table = _dynamodb.Table(TABLE_NAME)
_bedrock = boto3.client("bedrock-runtime", region_name="us-east-1")
_sns = boto3.client("sns", region_name="us-east-1")
_s3 = boto3.client("s3", region_name="us-east-1")


def _slug(text: str) -> str:
    """Turn a location string into an S3-key-safe prefix."""
    cleaned = re.sub(r"^s3://", "", text or "").strip().strip("/")
    cleaned = re.sub(r"\s*\(.*\)\s*", "", cleaned)  # drop "(KMS...)" notes
    cleaned = re.sub(r"[^A-Za-z0-9._/-]", "-", cleaned).strip("-/")
    return cleaned or "landing"


def _s3_key(profile_id: str, location: str, name: str) -> str:
    """Physical S3 key reflecting a document's logical location."""
    return f"{profile_id}/{_slug(location)}/{name}"

# Cache the web app HTML at cold start — it never changes within a deploy.
_INDEX_HTML = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")


def _resolve_model(payload: dict[str, Any]) -> str:
    """Pick a valid model id from the request, falling back to the default."""
    requested = (payload.get("model_id") or "").strip()
    return requested if requested in ALLOWED_MODELS else MODEL_ID


# ---------------------------------------------------------------------------
# Response helpers
# ---------------------------------------------------------------------------

def _html(body: str) -> dict[str, Any]:
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "text/html; charset=utf-8"},
        "body": body,
    }


def _json(payload: Any, status: int = 200) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(payload, default=str),
    }


# ---------------------------------------------------------------------------
# Endpoint implementations
# ---------------------------------------------------------------------------

def _resolve_profile(payload: dict[str, Any]) -> Profile:
    """Pick a structured profile or build one from freeform policy text."""
    policy_text = (payload.get("policy_text") or "").strip()
    if policy_text:
        return profile_from_freeform_policy(
            policy_text,
            display_name=payload.get("policy_name", "Custom Policy"),
        )
    profile_id = payload.get("profile_id", "defense")
    return Profile.load(profile_id)


def _do_classify(payload: dict[str, Any]) -> dict[str, Any]:
    """Classify a batch of documents and persist results to DynamoDB."""
    profile = _resolve_profile(payload)
    model_id = _resolve_model(payload)
    documents = payload.get("documents", [])
    results = []

    for doc in documents:
        name = doc.get("name", "untitled")
        text = doc.get("text", "")
        current_location = (doc.get("current_location") or "").strip()
        owner = (doc.get("owner") or "").strip()

        result = classify(text, profile, bedrock_client=_bedrock, model_id=model_id)
        record = result.to_dict()
        record["name"] = name

        # Where SHOULD this document live, per its classification?
        category = profile.category_for(result.classification)
        recommended = category.target_location if category else ""
        record["recommended_location"] = recommended
        record["current_location"] = current_location
        # Misplaced = we know both locations and they disagree. This is the
        # "data ended up in the wrong spot after a migration" signal.
        record["misplaced"] = bool(
            current_location and recommended
            and current_location not in recommended
        )
        record["owner"] = owner
        record["pipeline_status"] = "CLASSIFIED"

        # Composite id keeps re-classifications of the same doc idempotent
        # within a profile while letting two profiles hold the same name.
        record["doc_id"] = f"{profile.id}#{name}"

        # Store the document body in S3 so preview / download / move /
        # delete are real operations. Key reflects the current location.
        stored_key = _s3_key(profile.id, current_location or "landing", name)
        if BUCKET:
            _s3.put_object(
                Bucket=BUCKET, Key=stored_key,
                Body=text.encode("utf-8"), ContentType="text/plain",
            )
        record["stored_key"] = stored_key

        _table.put_item(Item=_to_ddb(record))
        results.append(record)

    # Offer the profile's tiers (plus Quarantine) as move destinations.
    destinations = [
        {"label": c.display_name, "location": c.target_location}
        for c in profile.categories
    ]
    destinations.append(
        {"label": "Quarantine", "location": "s3://quarantine-store/"}
    )

    return {"profile": profile.display_name, "profile_id": profile.id,
            "model_id": model_id, "destinations": destinations,
            "results": results}


def _do_risk_summary(profile_id: str) -> dict[str, Any]:
    """Aggregate the classified inventory into a risk posture."""
    # Demo-scale volume — a scan is fine. Production would use a GSI.
    items = _table.scan().get("Items", [])
    if profile_id:
        items = [i for i in items if i.get("profile_id") == profile_id]

    by_label: dict[str, int] = {}
    needs_review = 0
    misplaced = 0
    total = len(items)
    for item in items:
        label = item.get("classification", "UNKNOWN")
        by_label[label] = by_label.get(label, 0) + 1
        if item.get("needs_review"):
            needs_review += 1
        if item.get("misplaced"):
            misplaced += 1

    return {
        "total_documents": total,
        "by_label": by_label,
        "needs_review": needs_review,
        "misplaced": misplaced,
        "documents": [
            {
                "name": i.get("name"),
                "classification": i.get("classification"),
                "confidence": float(i.get("confidence", 0)),
                "needs_review": bool(i.get("needs_review")),
                "misplaced": bool(i.get("misplaced")),
                "current_location": i.get("current_location", ""),
                "recommended_location": i.get("recommended_location", ""),
                "pipeline_status": i.get("pipeline_status", ""),
                "owner": i.get("owner", ""),
                "reasoning": i.get("reasoning", ""),
            }
            for i in items
        ],
    }


def _do_notify(payload: dict[str, Any]) -> dict[str, Any]:
    """Quarantine a misplaced document and notify its owner via SNS.

    This is the remediation action for the migration scenario: a document
    classified into a tier it isn't currently stored in gets flagged, and
    one click here publishes a notification and marks it QUARANTINED.
    """
    profile_id = payload.get("profile_id", "")
    name = payload.get("name", "")
    doc_id = f"{profile_id}#{name}"

    item = _table.get_item(Key={"doc_id": doc_id}).get("Item", {})
    label = item.get("classification", payload.get("classification", "UNKNOWN"))
    current = item.get("current_location", payload.get("current_location", "unknown"))
    recommended = item.get("recommended_location", "")
    owner = item.get("owner") or payload.get("owner") or "data-owner (unresolved)"

    subject = f"[Strata] {label} document quarantined — action required"
    message = (
        f"A document classified as {label} was found in the wrong location and "
        f"has been quarantined.\n\n"
        f"Document: {name}\n"
        f"Owner: {owner}\n"
        f"Found in: {current}\n"
        f"Should live in: {recommended}\n\n"
        f"The document has been quarantined pending relocation to the correct "
        f"secure tier. No action is required from you unless you believe this "
        f"classification is incorrect."
    )

    published = False
    if TOPIC_ARN:
        _sns.publish(TopicArn=TOPIC_ARN, Subject=subject[:100], Message=message)
        published = True

    # Mark the row quarantined + notified for the dashboard.
    if item:
        _table.update_item(
            Key={"doc_id": doc_id},
            UpdateExpression="SET pipeline_status = :s, notified = :n",
            ExpressionAttributeValues={":s": "QUARANTINED", ":n": True},
        )

    return {"quarantined": True, "notified": published, "document": name,
            "owner": owner, "subject": subject}


def _do_chat(payload: dict[str, Any]) -> dict[str, Any]:
    """Answer a natural-language question about the classified inventory."""
    question = payload.get("question", "").strip()
    profile_id = payload.get("profile_id", "")
    model_id = _resolve_model(payload)
    summary = _do_risk_summary(profile_id)

    # Ground the model in the actual classified inventory so answers are
    # specific and cited rather than generic.
    inventory_lines = [
        f"- {d['name']}: {d['classification']} "
        f"(confidence {d['confidence']:.2f}"
        f"{', NEEDS REVIEW' if d['needs_review'] else ''}) — {d['reasoning']}"
        for d in summary["documents"]
    ]
    inventory = "\n".join(inventory_lines) or "(no documents classified yet)"

    prompt = f"""You are Strata, a data-risk assistant. Answer the user's \
question using ONLY the classified document inventory below. Be specific, cite \
document names, and keep it concise. If the inventory does not contain the \
answer, say so.

CLASSIFIED INVENTORY ({summary['total_documents']} documents, \
{summary['needs_review']} flagged for review):
{inventory}

USER QUESTION: {question}

Answer:"""

    response = _bedrock.invoke_model(
        modelId=model_id,
        contentType="application/json",
        accept="application/json",
        body=json.dumps({
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 600,
            "temperature": 0.2,
            "messages": [{"role": "user", "content": prompt}],
        }),
    )
    body = json.loads(response["body"].read())
    answer = body["content"][0]["text"]
    return {"question": question, "answer": answer, "model_id": model_id,
            "grounded_on": summary["total_documents"]}


# ---------------------------------------------------------------------------
# DynamoDB serialization — store floats as strings (DynamoDB has no float)
# ---------------------------------------------------------------------------

def _to_ddb(record: dict[str, Any]) -> dict[str, Any]:
    item = dict(record)
    item["confidence"] = str(record.get("confidence", 0))
    item["matched_indicators"] = record.get("matched_indicators", [])
    return item


# ---------------------------------------------------------------------------
# Document actions — preview, download, move, delete (real S3 operations)
# ---------------------------------------------------------------------------

def _get_item(doc_id: str) -> dict[str, Any]:
    return _table.get_item(Key={"doc_id": doc_id}).get("Item", {})


def _do_preview(doc_id: str) -> dict[str, Any]:
    """Return the document body + metadata for the preview panel."""
    item = _get_item(doc_id)
    if not item:
        return {"error": "not_found", "doc_id": doc_id}
    text = ""
    key = item.get("stored_key", "")
    if BUCKET and key:
        try:
            obj = _s3.get_object(Bucket=BUCKET, Key=key)
            text = obj["Body"].read().decode("utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001
            text = f"(could not load document body: {exc})"
    return {
        "doc_id": doc_id,
        "name": item.get("name"),
        "classification": item.get("classification"),
        "confidence": float(item.get("confidence", 0)),
        "reasoning": item.get("reasoning", ""),
        "matched_indicators": item.get("matched_indicators", []),
        "current_location": item.get("current_location", ""),
        "recommended_location": item.get("recommended_location", ""),
        "misplaced": bool(item.get("misplaced")),
        "owner": item.get("owner", ""),
        "pipeline_status": item.get("pipeline_status", ""),
        "stored_key": item.get("stored_key", ""),
        "text": text,
    }


def _do_download(doc_id: str) -> dict[str, Any]:
    """Return a short-lived presigned URL to download the document."""
    item = _get_item(doc_id)
    key = item.get("stored_key", "")
    if not (BUCKET and key):
        return {"error": "no_object", "doc_id": doc_id}
    url = _s3.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": BUCKET,
            "Key": key,
            "ResponseContentDisposition":
                f'attachment; filename="{item.get("name", "document.txt")}"',
        },
        ExpiresIn=300,
    )
    return {"doc_id": doc_id, "url": url, "expires_in": 300}


def _do_move(payload: dict[str, Any]) -> dict[str, Any]:
    """Move a document to a different data source (real S3 copy + delete)."""
    doc_id = payload.get("doc_id", "")
    destination = (payload.get("destination") or "").strip()
    item = _get_item(doc_id)
    if not item or not destination:
        return {"error": "bad_request", "doc_id": doc_id}

    old_key = item.get("stored_key", "")
    profile_id = doc_id.split("#", 1)[0]
    name = item.get("name", "document.txt")
    new_key = _s3_key(profile_id, destination, name)

    if BUCKET and old_key and new_key != old_key:
        _s3.copy_object(
            Bucket=BUCKET, Key=new_key,
            CopySource={"Bucket": BUCKET, "Key": old_key},
        )
        _s3.delete_object(Bucket=BUCKET, Key=old_key)

    # Recompute misplaced against the recommended tier.
    recommended = item.get("recommended_location", "")
    is_quarantine = "quarantine" in destination.lower()
    misplaced = bool(
        destination and recommended and destination not in recommended
        and not is_quarantine
    )
    _table.update_item(
        Key={"doc_id": doc_id},
        UpdateExpression=(
            "SET current_location = :loc, stored_key = :k, "
            "misplaced = :m, pipeline_status = :s"
        ),
        ExpressionAttributeValues={
            ":loc": destination, ":k": new_key, ":m": misplaced,
            ":s": "QUARANTINED" if is_quarantine else "RELOCATED",
        },
    )
    return {
        "doc_id": doc_id, "moved_to": destination, "new_key": new_key,
        "current_location": destination, "recommended_location": recommended,
        "misplaced": misplaced, "is_quarantine": is_quarantine,
    }


def _do_delete(payload: dict[str, Any]) -> dict[str, Any]:
    """Permanently delete a document (real S3 delete + DynamoDB row)."""
    doc_id = payload.get("doc_id", "")
    item = _get_item(doc_id)
    if not item:
        return {"error": "not_found", "doc_id": doc_id}
    key = item.get("stored_key", "")
    if BUCKET and key:
        _s3.delete_object(Bucket=BUCKET, Key=key)
    _table.delete_item(Key={"doc_id": doc_id})
    return {"doc_id": doc_id, "deleted": True}


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = event.get("rawPath", "/")

    try:
        if method == "GET" and path in ("/", "/index.html"):
            return _html(_INDEX_HTML.replace("{{BUCKET}}", BUCKET))

        if method == "POST" and path == "/classify":
            payload = json.loads(event.get("body") or "{}")
            return _json(_do_classify(payload))

        if method == "GET" and path == "/risk-summary":
            params = event.get("queryStringParameters") or {}
            return _json(_do_risk_summary(params.get("profile_id", "")))

        if method == "POST" and path == "/chat":
            payload = json.loads(event.get("body") or "{}")
            return _json(_do_chat(payload))

        if method == "POST" and path == "/notify":
            payload = json.loads(event.get("body") or "{}")
            return _json(_do_notify(payload))

        if method == "GET" and path == "/models":
            return _json({"models": sorted(ALLOWED_MODELS), "default": MODEL_ID})

        if method == "GET" and path == "/document":
            params = event.get("queryStringParameters") or {}
            return _json(_do_preview(params.get("doc_id", "")))

        if method == "GET" and path == "/download":
            params = event.get("queryStringParameters") or {}
            return _json(_do_download(params.get("doc_id", "")))

        if method == "POST" and path == "/move":
            payload = json.loads(event.get("body") or "{}")
            return _json(_do_move(payload))

        if method == "POST" and path == "/delete":
            payload = json.loads(event.get("body") or "{}")
            return _json(_do_delete(payload))

        return _json({"error": "not_found", "path": path, "method": method}, 404)

    except Exception as exc:  # noqa: BLE001 — surface any error to the demo UI
        # Prototype-scope: return the error so it's visible in the browser.
        # Production would log structured errors and return a generic message.
        return _json({"error": "internal_error", "detail": str(exc)}, 500)
