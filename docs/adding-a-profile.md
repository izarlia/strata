# Adding an industry profile

A profile is a JSON file in `strata/profiles/` that defines the sensitivity
categories for an industry or use case. It's the structured, reusable form of a
data-classification policy.

## Anatomy

```json
{
  "id": "healthcare",
  "display_name": "Healthcare (HIPAA)",
  "description": "Providers and payers handling protected health information.",
  "confidence_threshold": 0.80,
  "categories": [
    {
      "id": "PHI",
      "display_name": "Protected Health Information",
      "severity": "critical",
      "target_location": "s3://phi-store/ (customer-managed KMS, 7-year retention)",
      "description": "Patient identifiers, diagnoses, treatment records, claims data under HIPAA (45 CFR Part 164).",
      "indicators": ["patient name", "diagnosis", "MRN", "ICD-10", "treatment record"]
    },
    {
      "id": "PII",
      "display_name": "Personally Identifiable Information",
      "severity": "high",
      "target_location": "s3://pii-store/ (AWS-managed KMS)",
      "description": "Names, addresses, SSNs, and other personal data outside a clinical context.",
      "indicators": ["SSN", "date of birth", "home address"]
    },
    {
      "id": "PUBLIC",
      "display_name": "Public",
      "severity": "low",
      "target_location": "s3://public-store/ (SSE-S3)",
      "description": "Non-sensitive content: marketing, public filings, general communications.",
      "indicators": []
    }
  ],
  "compliance_frameworks": ["HIPAA", "HITRUST", "SOC 2"]
}
```

## Fields

| Field | Purpose |
|---|---|
| `id` | Slug used in the API and the UI dropdown |
| `display_name` | Human-readable name |
| `confidence_threshold` | Below this, a document is flagged for human review |
| `categories[].id` | The label the classifier assigns (UPPERCASE convention) |
| `categories[].severity` | `critical` / `high` / `medium` / `low` — drives UI coloring |
| `categories[].target_location` | Where a document of this category *should* live; used to detect misplaced data |
| `categories[].description` | The rubric the model uses to assign this label — be specific |
| `categories[].indicators` | Example terms (guidance for the model and the reader) |
| `compliance_frameworks` | Frameworks this profile maps to |

## Tips

- **Order matters for the safe default.** The *last* category is used as the
  fallback if the model returns an unrecognized label. Make it your least
  sensitive category (e.g. `PUBLIC`).
- **Descriptions are the real spec.** The model classifies primarily from the
  `description` text. Invest there.
- **Add the file, redeploy, done.** The UI dropdown and API pick it up
  automatically — no code change.

## No profile? Use plain English.

For one-off or exploratory use, skip the profile entirely: choose "Custom" in
the web app and type your policy in a sentence. Strata builds the classifier on
the fly.
