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

import base64
import csv
import io
import json
import os
import re
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from classifier_core import (
    DEFAULT_BEDROCK_MODEL_ID,
    Profile,
    classify,
    classify_image,
    profile_from_freeform_policy,
)

TABLE_NAME = os.environ.get("STRATA_TABLE", "StrataDocuments")
AUDIT_TABLE_NAME = os.environ.get("STRATA_AUDIT_TABLE", "StrataAuditLog")
PROFILES_TABLE_NAME = os.environ.get("STRATA_PROFILES_TABLE", "StrataProfiles")
MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", DEFAULT_BEDROCK_MODEL_ID)
TOPIC_ARN = os.environ.get("STRATA_TOPIC_ARN", "")
BUCKET = os.environ.get("STRATA_BUCKET", "")

# A .docx is a zip of XML, not something Textract accepts — we parse it
# directly. This is the MIME type browsers report for Word documents.
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
# OOXML wordprocessing namespace — body text lives in <w:t> nodes.
_DOCX_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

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
_audit_table = _dynamodb.Table(AUDIT_TABLE_NAME)
_profiles_table = _dynamodb.Table(PROFILES_TABLE_NAME)
_bedrock = boto3.client("bedrock-runtime", region_name="us-east-1")
_sns = boto3.client("sns", region_name="us-east-1")
_s3 = boto3.client("s3", region_name="us-east-1")
_textract = boto3.client("textract", region_name="us-east-1")

# Directory of bundled, read-only profiles shipped with the Lambda package.
_PROFILES_DIR = Path(__file__).parent / "profiles"

# Single partition for the activity feed — demo-scale, lets us Query recent
# events in reverse chronological order cheaply.
_AUDIT_PK = "EVENT"


def _audit(action: str, *, doc_id: str = "", name: str = "", detail: str = "",
           classification: str = "", actor: str = "web (no auth)") -> None:
    """Append one event to the action audit log (best-effort).

    Auditing must never break the action it records, so any failure here is
    swallowed after logging to stdout. The ISO-timestamp + uuid sort key keeps
    events ordered and unique even within the same millisecond.
    """
    now = datetime.now(timezone.utc).isoformat()
    try:
        _audit_table.put_item(Item={
            "pk": _AUDIT_PK,
            "ts": f"{now}#{uuid.uuid4().hex[:8]}",
            "timestamp": now,
            "action": action,
            "doc_id": doc_id,
            "name": name,
            "classification": classification,
            "detail": detail,
            "actor": actor,
        })
    except Exception as exc:  # noqa: BLE001 — audit is best-effort
        print(f"[audit] failed to record {action}: {exc}")


def _do_audit_list(limit: int = 50) -> dict[str, Any]:
    """Return the most recent audit events, newest first."""
    limit = max(1, min(int(limit or 50), 200))
    resp = _audit_table.query(
        KeyConditionExpression=Key("pk").eq(_AUDIT_PK),
        ScanIndexForward=False,  # newest first
        Limit=limit,
    )
    events = [
        {
            "timestamp": i.get("timestamp", ""),
            "action": i.get("action", ""),
            "name": i.get("name", ""),
            "classification": i.get("classification", ""),
            "detail": i.get("detail", ""),
            "actor": i.get("actor", ""),
        }
        for i in resp.get("Items", [])
    ]
    return {"events": events, "count": len(events)}


def _textract_lines(blocks: list[dict[str, Any]]) -> str:
    """Join all LINE blocks from a Textract response into plain text."""
    return "\n".join(b["Text"] for b in blocks if b.get("BlockType") == "LINE")


def _textract_sync(raw: bytes) -> str:
    """Fast single-page OCR (image or one-page PDF) via Textract sync."""
    resp = _textract.detect_document_text(Document={"Bytes": raw})
    return _textract_lines(resp.get("Blocks", []))


def _textract_async(bucket: str, key: str) -> str:
    """Multi-page PDF OCR via an async Textract job.

    Sync DetectDocumentText only handles single-page documents, so multi-page
    PDFs go through StartDocumentTextDetection, which reads the object we've
    already stored in S3. We poll within the request (demo-scale documents
    finish in seconds) and stitch every page's LINE blocks together, walking
    NextToken so no page is dropped.
    """
    start = _textract.start_document_text_detection(
        DocumentLocation={"S3Object": {"Bucket": bucket, "Name": key}}
    )
    job_id = start["JobId"]
    resp: dict[str, Any] = {}
    status = "IN_PROGRESS"
    # ~90s polling budget, comfortably inside the 120s Lambda timeout.
    for _ in range(36):
        resp = _textract.get_document_text_detection(JobId=job_id)
        status = resp.get("JobStatus", "IN_PROGRESS")
        if status in ("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS"):
            break
        time.sleep(2.5)
    if status not in ("SUCCEEDED", "PARTIAL_SUCCESS"):
        raise RuntimeError(f"Textract job {job_id} did not succeed (status={status})")

    pages = [_textract_lines(resp.get("Blocks", []))]
    token = resp.get("NextToken")
    while token:
        resp = _textract.get_document_text_detection(JobId=job_id, NextToken=token)
        pages.append(_textract_lines(resp.get("Blocks", [])))
        token = resp.get("NextToken")
    return "\n".join(p for p in pages if p)


def _extract_pdf_text(raw: bytes, bucket: str, key: str) -> str:
    """Extract text from a PDF of any length.

    Tries fast single-page sync OCR first; if Textract rejects it as a
    multi-page document, falls back to the async job reading from S3.
    """
    try:
        return _textract_sync(raw)
    except ClientError:
        # Most commonly UnsupportedDocumentException for multi-page PDFs.
        pass
    if bucket and key:
        return _textract_async(bucket, key)
    return ""


def _extract_docx_text(raw: bytes) -> str:
    """Extract body text from a Word .docx using only the standard library.

    Textract doesn't accept Office formats, but a .docx is a zip archive whose
    word/document.xml carries the paragraph text in <w:t> nodes. We read each
    paragraph (<w:p>) so multi-page Word documents come through intact.
    """
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        xml = archive.read("word/document.xml")
    root = ET.fromstring(xml)
    paragraphs = []
    for para in root.iter(_DOCX_NS + "p"):
        text = "".join(node.text or "" for node in para.iter(_DOCX_NS + "t"))
        if text.strip():
            paragraphs.append(text)
    return "\n".join(paragraphs)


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

def _is_bundled_profile(profile_id: str) -> bool:
    """True if a read-only bundled profile JSON exists for this id."""
    return (_PROFILES_DIR / f"{profile_id}.json").exists()


def _profile_from_saved_item(item: dict[str, Any]) -> Profile:
    """Reconstruct a Profile from a DynamoDB-saved item.

    Saved profiles are either structured (categories with target tiers) or
    freeform (a plain-English policy string). Both rebuild into the same
    Profile type the rest of the pipeline expects.
    """
    if item.get("kind") == "freeform":
        return profile_from_freeform_policy(
            item.get("policy_text", ""),
            profile_id=item["profile_id"],
            display_name=item.get("display_name", item["profile_id"]),
        )
    # Structured — Profile.from_dict expects the same shape as the JSON files.
    # DynamoDB stores numbers as Decimal; normalize the threshold to float.
    data = {
        "id": item["profile_id"],
        "display_name": item.get("display_name", item["profile_id"]),
        "description": item.get("description", ""),
        "categories": item.get("categories", []),
        "confidence_threshold": float(
            item.get("confidence_threshold", 0.80)
        ),
        "compliance_frameworks": item.get("compliance_frameworks", []),
    }
    return Profile.from_dict(data)


def _resolve_profile(payload: dict[str, Any]) -> Profile:
    """Pick a structured profile or build one from freeform policy text.

    Resolution order: explicit freeform policy_text > bundled profile file >
    user-saved profile in DynamoDB.
    """
    policy_text = (payload.get("policy_text") or "").strip()
    if policy_text:
        return profile_from_freeform_policy(
            policy_text,
            display_name=payload.get("policy_name", "Custom Policy"),
        )
    profile_id = payload.get("profile_id", "defense")
    if _is_bundled_profile(profile_id):
        return Profile.load(profile_id)
    saved = _profiles_table.get_item(Key={"profile_id": profile_id}).get("Item")
    if saved:
        return _profile_from_saved_item(saved)
    # Fall back to a bundled default rather than error out a demo.
    return Profile.load("defense")


def _list_profiles() -> dict[str, Any]:
    """List every selectable profile: bundled files + user-saved profiles."""
    profiles = []
    for path in sorted(_PROFILES_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            profiles.append({
                "id": data["id"],
                "display_name": data.get("display_name", data["id"]),
                "kind": "bundled",
                "category_count": len(data.get("categories", [])),
            })
        except Exception as exc:  # noqa: BLE001
            print(f"[profiles] skipping {path.name}: {exc}")
    for item in _profiles_table.scan().get("Items", []):
        profiles.append({
            "id": item["profile_id"],
            "display_name": item.get("display_name", item["profile_id"]),
            "kind": item.get("kind", "structured"),
            "category_count": len(item.get("categories", [])),
        })
    return {"profiles": profiles}


def _save_profile(payload: dict[str, Any]) -> dict[str, Any]:
    """Create or update a user-defined profile from the UI editor.

    Accepts either structured categories (each with a target storage tier so
    misplaced-data detection works) or a freeform plain-English policy.
    """
    name = (payload.get("display_name") or "").strip()
    if not name:
        return {"error": "name_required"}

    profile_id = (payload.get("profile_id") or "").strip() or _slug(name).replace("/", "-")
    profile_id = re.sub(r"[^a-z0-9-]", "-", profile_id.lower())
    profile_id = re.sub(r"-+", "-", profile_id).strip("-") or "profile"
    # Never let a saved profile shadow a bundled one.
    if _is_bundled_profile(profile_id):
        profile_id = f"{profile_id}-custom"

    categories = payload.get("categories") or []
    if categories:
        clean_categories = []
        for cat in categories:
            label = (cat.get("display_name") or cat.get("id") or "").strip()
            if not label:
                continue
            cat_id = re.sub(r"[^A-Z0-9_]", "_",
                            (cat.get("id") or label).upper().replace(" ", "_")).strip("_")
            clean_categories.append({
                "id": cat_id or "CATEGORY",
                "display_name": label,
                "severity": (cat.get("severity") or "medium").lower(),
                "description": (cat.get("description") or "").strip(),
                "indicators": cat.get("indicators", []),
                "target_location": (cat.get("target_location") or "").strip(),
            })
        if not clean_categories:
            return {"error": "no_valid_categories"}
        item = {
            "profile_id": profile_id,
            "display_name": name,
            "kind": "structured",
            "description": (payload.get("description") or "").strip(),
            "categories": clean_categories,
            "compliance_frameworks": payload.get("compliance_frameworks", []),
        }
    else:
        policy_text = (payload.get("policy_text") or "").strip()
        if not policy_text:
            return {"error": "policy_or_categories_required"}
        item = {
            "profile_id": profile_id,
            "display_name": name,
            "kind": "freeform",
            "policy_text": policy_text,
        }

    _profiles_table.put_item(Item=item)
    _audit("SAVE_PROFILE", name=name,
           detail=f"Saved {item['kind']} profile '{name}' ({profile_id})")
    return {"saved": True, "profile_id": profile_id, "display_name": name,
            "kind": item["kind"]}


def _delete_profile(payload: dict[str, Any]) -> dict[str, Any]:
    """Delete a user-saved profile. Bundled profiles cannot be deleted."""
    profile_id = (payload.get("profile_id") or "").strip()
    if not profile_id or _is_bundled_profile(profile_id):
        return {"error": "cannot_delete", "profile_id": profile_id}
    _profiles_table.delete_item(Key={"profile_id": profile_id})
    _audit("DELETE_PROFILE", name=profile_id,
           detail=f"Deleted saved profile '{profile_id}'")
    return {"deleted": True, "profile_id": profile_id}


def _do_classify(payload: dict[str, Any]) -> dict[str, Any]:
    """Classify a batch of documents and persist results to DynamoDB."""
    profile = _resolve_profile(payload)
    model_id = _resolve_model(payload)
    documents = payload.get("documents", [])
    results = []

    for doc in documents:
        name = doc.get("name", "untitled")
        current_location = (doc.get("current_location") or "").strip()
        owner = (doc.get("owner") or "").strip()
        content_b64 = doc.get("content_b64")
        media_type = (doc.get("media_type") or "").lower()
        fname = name.lower()

        # ---- Decide the modality and recover the original bytes ----
        if content_b64 and media_type.startswith("image/"):
            modality, content_type = "image", media_type
            body_bytes = base64.b64decode(content_b64)
        elif content_b64 and (media_type == "application/pdf" or fname.endswith(".pdf")):
            modality, content_type = "pdf", "application/pdf"
            body_bytes = base64.b64decode(content_b64)
        elif content_b64 and (media_type == DOCX_MIME or fname.endswith(".docx")):
            modality, content_type = "docx", DOCX_MIME
            body_bytes = base64.b64decode(content_b64)
        else:
            modality, content_type = "text", "text/plain"
            body_bytes = doc.get("text", "").encode("utf-8")

        # Store the original bytes in S3 FIRST so multi-page PDF async OCR
        # (and later preview / download / move / delete) operate on a real
        # object. The physical key reflects the document's logical location.
        stored_key = _s3_key(profile.id, current_location or "landing", name)
        if BUCKET:
            _s3.put_object(
                Bucket=BUCKET, Key=stored_key,
                Body=body_bytes, ContentType=content_type,
            )

        # ---- Classify per modality (vision / OCR / docx / text) ----
        extracted_text = ""
        if modality == "image":
            result = classify_image(content_b64, media_type, profile,
                                    bedrock_client=_bedrock, model_id=model_id)
        elif modality == "pdf":
            extracted_text = _extract_pdf_text(body_bytes, BUCKET, stored_key)
            result = classify(extracted_text, profile, bedrock_client=_bedrock,
                              model_id=model_id)
        elif modality == "docx":
            extracted_text = _extract_docx_text(body_bytes)
            result = classify(extracted_text, profile, bedrock_client=_bedrock,
                              model_id=model_id)
        else:
            extracted_text = doc.get("text", "")
            result = classify(extracted_text, profile, bedrock_client=_bedrock,
                              model_id=model_id)

        record = result.to_dict()
        record["name"] = name
        record["modality"] = modality
        record["content_type"] = content_type
        # Keep a little extracted text for the preview panel (skip for images).
        record["extracted_text"] = extracted_text[:4000]

        # Where SHOULD this document live, per its classification?
        category = profile.category_for(result.classification)
        recommended = category.target_location if category else ""
        record["severity"] = category.severity if category else "medium"
        record["recommended_location"] = recommended
        record["current_location"] = current_location
        record["misplaced"] = bool(
            current_location and recommended
            and current_location not in recommended
        )
        record["owner"] = owner
        record["pipeline_status"] = "CLASSIFIED"
        record["doc_id"] = f"{profile.id}#{name}"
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

    _audit("CLASSIFY", detail=f"Assessed {len(results)} document(s) "
           f"using the {profile.display_name} policy", name=f"{len(results)} documents")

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
                "severity": i.get("severity", ""),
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


_REPORT_KEY = "reports/strata-risk-report.csv"
_REPORT_COLUMNS = [
    "name", "classification", "severity", "confidence", "needs_review",
    "misplaced", "current_location", "recommended_location",
    "pipeline_status", "owner", "profile_id", "modality", "classified_at",
]


def _do_governance(profile_id: str = "") -> dict[str, Any]:
    """Estate-wide governance posture for the CISO/data-governance view.

    Goes beyond the operational dashboard's counts: it answers "where does
    sensitive data actually live, who owns the exposure, and how far along is
    remediation" by pivoting the inventory on storage tier, owner, severity,
    and pipeline status.
    """
    items = _table.scan().get("Items", [])
    if profile_id:
        items = [i for i in items if i.get("profile_id") == profile_id]

    by_sev: dict[str, int] = {}
    by_class: dict[str, int] = {}
    by_status: dict[str, int] = {}
    tiers: dict[str, dict[str, Any]] = {}
    owners: dict[str, dict[str, Any]] = {}
    misplaced = review = 0

    for i in items:
        sev = (i.get("severity") or "medium").lower()
        cls = i.get("classification", "UNKNOWN")
        status = i.get("pipeline_status", "CLASSIFIED")
        loc = i.get("current_location") or "(unspecified)"
        owner = i.get("owner") or "(unassigned)"
        is_mis = bool(i.get("misplaced"))
        is_crit_high = sev in ("critical", "high")

        by_sev[sev] = by_sev.get(sev, 0) + 1
        by_class[cls] = by_class.get(cls, 0) + 1
        by_status[status] = by_status.get(status, 0) + 1
        if is_mis:
            misplaced += 1
        if i.get("needs_review"):
            review += 1

        tier = tiers.setdefault(loc, {"location": loc, "total": 0,
                                      "misplaced": 0, "critical_high": 0})
        tier["total"] += 1
        tier["misplaced"] += int(is_mis)
        tier["critical_high"] += int(is_crit_high)

        own = owners.setdefault(owner, {"owner": owner, "total": 0,
                                        "misplaced": 0, "critical_high": 0})
        own["total"] += 1
        own["misplaced"] += int(is_mis)
        own["critical_high"] += int(is_crit_high)

    tier_list = sorted(tiers.values(),
                       key=lambda x: (-x["misplaced"], -x["critical_high"], -x["total"]))
    owner_list = sorted(owners.values(),
                        key=lambda x: (-x["misplaced"], -x["critical_high"]))[:10]
    crit_high = sum(v for k, v in by_sev.items() if k in ("critical", "high"))

    return {
        "total": len(items),
        "misplaced": misplaced,
        "needs_review": review,
        "critical_high": crit_high,
        "by_severity": by_sev,
        "by_classification": by_class,
        "by_status": by_status,
        "tiers": tier_list,
        "owners": owner_list,
    }


def _do_export_report(profile_id: str = "") -> dict[str, Any]:
    """Export the classified inventory to S3 as a CSV and return a download URL.

    A governance artifact: a flat, header-row CSV of the current risk posture
    that auditors or a CISO can download and hand off. Rewrites a stable key
    each time and returns a short-lived presigned download link.
    """
    items = _table.scan().get("Items", [])
    if profile_id:
        items = [i for i in items if i.get("profile_id") == profile_id]

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=_REPORT_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for i in items:
        writer.writerow({
            "name": i.get("name", ""),
            "classification": i.get("classification", ""),
            "severity": i.get("severity", ""),
            "confidence": float(i.get("confidence", 0)),
            "needs_review": bool(i.get("needs_review")),
            "misplaced": bool(i.get("misplaced")),
            "current_location": i.get("current_location", ""),
            "recommended_location": i.get("recommended_location", ""),
            "pipeline_status": i.get("pipeline_status", ""),
            "owner": i.get("owner", ""),
            "profile_id": i.get("profile_id", ""),
            "modality": i.get("modality", "text"),
            "classified_at": i.get("classified_at", ""),
        })

    download_url = ""
    if BUCKET:
        _s3.put_object(Bucket=BUCKET, Key=_REPORT_KEY,
                       Body=buf.getvalue().encode("utf-8"), ContentType="text/csv")
        download_url = _s3.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": BUCKET, "Key": _REPORT_KEY,
                "ResponseContentDisposition":
                    'attachment; filename="strata-risk-report.csv"',
            },
            ExpiresIn=300,
        )

    _audit("EXPORT_REPORT", name=f"{len(items)} documents",
           detail=f"Exported risk-report CSV ({len(items)} rows)")
    return {"rows": len(items), "download_url": download_url}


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

    _audit("QUARANTINE", doc_id=doc_id, name=name, classification=label,
           detail=f"Quarantined from {current}; owner {owner} "
           f"{'notified' if published else 'not notified (no topic)'}")

    return {"quarantined": True, "notified": published, "document": name,
            "owner": owner, "subject": subject}


def _do_chat(payload: dict[str, Any]) -> dict[str, Any]:
    """Answer a natural-language question about the classified inventory."""
    question = payload.get("question", "").strip()
    profile_id = payload.get("profile_id", "")
    model_id = _resolve_model(payload)
    summary = _do_risk_summary(profile_id)

    # Ground the model in the actual classified inventory — including each
    # document's placement — so it can distinguish inherent sensitivity from
    # actual EXPOSURE (a sensitive doc stored in the wrong tier).
    inventory_lines = []
    for d in summary["documents"]:
        sev = (d.get("severity") or "").upper()
        placement = (
            f"MISPLACED — stored in {d['current_location'] or 'unknown'}, "
            f"should be in {d['recommended_location'] or 'unknown'}"
            if d["misplaced"]
            else f"correctly stored in {d['current_location'] or 'unknown'}"
        )
        inventory_lines.append(
            f"- {d['name']}: {d['classification']}"
            f"{f' [{sev}]' if sev else ''} "
            f"(confidence {d['confidence']:.2f}"
            f"{', NEEDS REVIEW' if d['needs_review'] else ''}) — "
            f"{placement}. {d['reasoning']}"
        )
    inventory = "\n".join(inventory_lines) or "(no documents classified yet)"

    prompt = f"""You are Strata, a data-risk assistant. Answer the user's \
question using ONLY the classified document inventory below. Be specific, cite \
document names, and keep it concise. If the inventory does not contain the \
answer, say so.

How to reason about RISK and EXPOSURE:
- "Exposure" means sensitive data that is actually AT RISK right now — first and \
foremost documents marked MISPLACED (stored outside their recommended secure \
tier). Lead with those.
- A highly sensitive document that is CORRECTLY stored is managed risk, not high \
exposure. If you mention it, say it is properly secured.
- When asked what is misplaced, list ONLY documents marked MISPLACED and state \
where each one should move.

CLASSIFIED INVENTORY ({summary['total_documents']} documents, \
{summary['misplaced']} misplaced, {summary['needs_review']} flagged for review):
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
    """Return the document body/metadata for the preview panel.

    Text and PDF: returns the extracted text. Image: returns a short-lived
    presigned URL so the UI can render the actual image.
    """
    item = _get_item(doc_id)
    if not item:
        return {"error": "not_found", "doc_id": doc_id}

    modality = item.get("modality", "text")
    content_type = item.get("content_type", "text/plain")
    key = item.get("stored_key", "")

    preview_url = ""
    text = item.get("extracted_text", "")
    if modality == "image" and BUCKET and key:
        preview_url = _s3.generate_presigned_url(
            "get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=300,
        )
    elif not text and BUCKET and key and content_type == "text/plain":
        # Older records without stored extracted_text — read from S3.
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
        "severity": item.get("severity", ""),
        "reasoning": item.get("reasoning", ""),
        "matched_indicators": item.get("matched_indicators", []),
        "current_location": item.get("current_location", ""),
        "recommended_location": item.get("recommended_location", ""),
        "misplaced": bool(item.get("misplaced")),
        "owner": item.get("owner", ""),
        "pipeline_status": item.get("pipeline_status", ""),
        "stored_key": key,
        "modality": modality,
        "content_type": content_type,
        "preview_url": preview_url,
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
    _audit("MOVE", doc_id=doc_id, name=name,
           classification=item.get("classification", ""),
           detail=f"Moved to {destination}"
           + (" (quarantine)" if is_quarantine
              else "" if not misplaced else " — still not recommended tier"))
    return {
        "doc_id": doc_id, "moved_to": destination, "new_key": new_key,
        "current_location": destination, "recommended_location": recommended,
        "misplaced": misplaced, "is_quarantine": is_quarantine,
    }


def _do_fix_all(payload: dict[str, Any]) -> dict[str, Any]:
    """Relocate every misplaced document to its recommended secure tier.

    One-click remediation: scan the inventory (optionally scoped to a
    profile), and for each document flagged as misplaced, move it to the
    target location its classification implies — reusing the same real
    S3 copy+delete path as a single move so the result is genuine, not
    simulated.
    """
    profile_id = payload.get("profile_id", "")
    items = _table.scan().get("Items", [])
    if profile_id:
        items = [i for i in items if i.get("profile_id") == profile_id]

    moved: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for item in items:
        if not item.get("misplaced"):
            continue
        recommended = item.get("recommended_location", "")
        name = item.get("name", "")
        if not recommended:
            skipped.append({"name": name, "reason": "no recommended location"})
            continue
        res = _do_move({"doc_id": item.get("doc_id"), "destination": recommended})
        if res.get("error"):
            skipped.append({"name": name, "reason": res["error"]})
        else:
            moved.append({
                "name": name,
                "doc_id": item.get("doc_id"),
                "classification": item.get("classification"),
                "moved_to": recommended,
            })

    _audit("FIX_ALL", name=f"{len(moved)} documents",
           detail=f"Bulk remediation: relocated {len(moved)} misplaced "
           f"document(s) to recommended tiers"
           + (f", {len(skipped)} skipped" if skipped else ""))

    return {"fixed": len(moved), "moved": moved,
            "skipped": skipped, "skipped_count": len(skipped)}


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
    _audit("DELETE", doc_id=doc_id, name=item.get("name", ""),
           classification=item.get("classification", ""),
           detail=f"Permanently deleted from {item.get('current_location', 'unknown')}")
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

        if method == "GET" and path == "/profiles":
            return _json(_list_profiles())

        if method == "POST" and path == "/profiles":
            payload = json.loads(event.get("body") or "{}")
            return _json(_save_profile(payload))

        if method == "POST" and path == "/profiles/delete":
            payload = json.loads(event.get("body") or "{}")
            return _json(_delete_profile(payload))

        if method == "GET" and path == "/document":
            params = event.get("queryStringParameters") or {}
            return _json(_do_preview(params.get("doc_id", "")))

        if method == "GET" and path == "/download":
            params = event.get("queryStringParameters") or {}
            return _json(_do_download(params.get("doc_id", "")))

        if method == "POST" and path == "/move":
            payload = json.loads(event.get("body") or "{}")
            return _json(_do_move(payload))

        if method == "POST" and path == "/fix-all":
            payload = json.loads(event.get("body") or "{}")
            return _json(_do_fix_all(payload))

        if method == "GET" and path == "/audit":
            params = event.get("queryStringParameters") or {}
            return _json(_do_audit_list(params.get("limit", 50)))

        if method == "GET" and path == "/governance":
            params = event.get("queryStringParameters") or {}
            return _json(_do_governance(params.get("profile_id", "")))

        if method == "POST" and path == "/export-report":
            payload = json.loads(event.get("body") or "{}")
            return _json(_do_export_report(payload.get("profile_id", "")))

        if method == "POST" and path == "/delete":
            payload = json.loads(event.get("body") or "{}")
            return _json(_do_delete(payload))

        return _json({"error": "not_found", "path": path, "method": method}, 404)

    except Exception as exc:  # noqa: BLE001 — surface any error to the demo UI
        # Prototype-scope: return the error so it's visible in the browser.
        # Production would log structured errors and return a generic message.
        return _json({"error": "internal_error", "detail": str(exc)}, 500)
