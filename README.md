# Strata

**AI data-risk assessment you can talk to — driven by a policy you write in plain English.**

Strata classifies documents against a sensitivity policy, shows you where your
risk lives, lets you remediate misplaced data, and answers natural-language
questions about your document estate. The classification rubric is *yours*:
pick a pre-built industry profile or describe your policy in a sentence. Same
engine, any industry.

Built on AWS with Amazon Bedrock (Anthropic Claude), AWS Lambda, Amazon API
Gateway, Amazon DynamoDB, Amazon S3, and Amazon SNS — deployed with the AWS CDK.

---

## Why Strata is different

Most tools *find* sensitive data. Strata goes further:

1. **Policy in plain English.** Type "label anything with customer card numbers
   as PCI, contracts as CONFIDENTIAL, everything else PUBLIC" and Strata
   classifies against it — no code change, any industry.
2. **Explainable.** Every classification comes with the model's reasoning, a
   confidence score, and the specific indicators it found.
3. **Acts on the result.** Detects misplaced documents (wrong storage tier),
   quarantines them, notifies owners, and relocates them — real S3 operations.
4. **Talk to your data.** Ask "what's my highest exposure?" and get a grounded,
   cited answer.

## What it does

- **Classify** documents against an industry profile or a freeform plain-English policy
- **Assess** overall risk posture (counts by label, misplaced documents, items needing review)
- **Detect misplaced data** — when a document's storage location doesn't match its sensitivity tier
- **Remediate** — quarantine + notify owner, or move documents between data sources (real S3 copy/delete)
- **Preview / download / move / delete** any document
- **Chat** with a data-risk assistant grounded in your classified inventory
- **Switch models** at will across the Anthropic Claude family

## Architecture

```
Browser ──> API Gateway (HTTP API) ──> Lambda ──> Amazon Bedrock (Claude)
                                         │
                                         ├──> DynamoDB  (classification metadata)
                                         ├──> S3        (document store / data sources)
                                         └──> SNS       (owner notifications)
```

A single Lambda serves both the single-page web app and the JSON API.
Documents are stored in S3 so move/download/delete are genuine operations.

## Quickstart

Prerequisites: AWS account with Amazon Bedrock access to Anthropic Claude
models in `us-east-1`, AWS CDK v2, Python 3.12, Node.js (for the CDK CLI).

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Deploy (uses your current AWS credentials / region us-east-1)
cdk deploy StrataStack

# The stack output 'StrataUrl' is your live web app URL.
```

Run the tests:

```bash
PYTHONPATH=. python -m pytest strata/test_classifier_core.py -v
```

## Industry profiles

Profiles live in `strata/profiles/*.json`. Each defines sensitivity categories,
their target storage tiers, and the compliance frameworks they map to.

Bundled profiles:
- `defense` — ITAR / CUI / Unclassified
- `oil-and-gas` — Exploration Proprietary / JV Confidential / Export-Controlled / Operational Sensitive / Public

Add your own: see [`docs/adding-a-profile.md`](docs/adding-a-profile.md). Or skip
profiles entirely and type a policy in plain English in the web app.

## Project layout

```
app.py                      CDK app entry point
cdk.json                    CDK config (set account/region here)
stacks/strata_stack.py      The single deployable stack
strata/
  classifier_core.py        Profile + freeform-policy classification engine
  handler.py                Lambda: web app + JSON API
  index.html                Single-page web app
  profiles/*.json           Industry profiles
  test_classifier_core.py   Unit tests
docs/                       Guides
```

## Security notes

This is a reference implementation / prototype. Before production use:
- Add authentication (the web app is currently unauthenticated)
- Scope IAM to specific model and resource ARNs
- Enable encryption-at-rest choices appropriate to your data
- Review the notification recipient and data-retention settings

## License

MIT-0. See [LICENSE](LICENSE).
