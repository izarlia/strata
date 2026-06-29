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
- **Governance posture view** — estate-wide executive view: storage-tier landscape (where sensitive data lives vs. where it should), exposure by owner, severity breakdown, and remediation status
- **Export risk report** — download the current posture as CSV
- **Multimodal ingest** — plain text, images (Claude vision), and PDFs/scans (Amazon Textract OCR, single- and multi-page), plus Word `.docx`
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

This guide assumes no prior AWS or CDK experience. Follow the steps in order
and you'll have a live deployment. Every `cdk` command below assumes your
virtual environment is **active** (Step 3) — that's the most common thing
beginners miss.

### 1. Install the prerequisites

You need four things installed on your computer. Check each with the "verify"
command; if it prints a version, you're good.

| Tool | Why you need it | Install | Verify |
|------|-----------------|---------|--------|
| **Python 3.12** | Runs the app and tests | [python.org/downloads](https://www.python.org/downloads/) | `python3 --version` |
| **Node.js 18+** | Required by the AWS CDK command-line tool | [nodejs.org](https://nodejs.org/) | `node --version` |
| **AWS CDK CLI v2** | Deploys the infrastructure | `npm install -g aws-cdk` | `cdk --version` |
| **AWS CLI v2** | Connects to your AWS account | [AWS CLI install guide](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) | `aws --version` |

### 2. Set up your AWS account

1. **Create an AWS account** if you don't have one: [aws.amazon.com](https://aws.amazon.com/).
2. **Configure your credentials** so the tools can talk to your account. Run
   `aws configure` and paste in your Access Key ID and Secret Access Key
   (create these in the AWS Console under **IAM → Users → Security
   credentials**). Set the default region to `us-east-1`:

   ```bash
   aws configure
   # AWS Access Key ID:     <your key>
   # AWS Secret Access Key: <your secret>
   # Default region name:   us-east-1
   # Default output format:  json
   ```

3. **Enable Amazon Bedrock model access.** Strata uses Anthropic Claude models,
   which are off by default. In the AWS Console (region **us-east-1**), go to
   **Amazon Bedrock → Model access**, click **Enable specific models**, select
   the **Anthropic Claude** models, and submit. Access is usually granted within
   a minute or two. Without this, deployment succeeds but classification calls
   will fail.

### 3. Get the code and create a virtual environment

A virtual environment ("venv") keeps this project's Python packages isolated
from the rest of your system.

```bash
# Clone the repository and enter it
git clone <your-fork-or-repo-url> Strata
cd Strata

# Create the virtual environment
python3 -m venv .venv

# Activate it — pick the line for your operating system:
source .venv/bin/activate        # macOS / Linux
# .venv\Scripts\activate         # Windows (PowerShell or Command Prompt)
```

When the venv is active your prompt shows `(.venv)`. You'll need to re-run the
activate command each time you open a new terminal.

### 4. Install dependencies

```bash
pip install -r requirements.txt        # runtime + deployment libraries
pip install -r requirements-dev.txt    # adds test tooling (optional — needed only to run tests)
```

### 5. Bootstrap your AWS environment (first time only)

CDK needs a one-time setup in each AWS account + region before its first
deploy. This creates a small support stack (an S3 bucket and roles CDK uses to
deploy).

```bash
cdk bootstrap
```

You only do this once per account/region. If it's already bootstrapped, the
command finishes quickly with no changes.

### 6. Deploy

```bash
cdk deploy StrataStack
```

Review the IAM/security changes it lists and type `y` to proceed. Deployment
takes a few minutes. When it finishes, look for the **Outputs** section:

```
Outputs:
StrataStack.StrataUrl = https://xxxxxxxxxx.execute-api.us-east-1.amazonaws.com/
```

Open that `StrataUrl` in your browser — that's your live Strata web app.

### 7. Run the tests (optional)

Requires the dev dependencies from Step 4.

```bash
PYTHONPATH=. python -m pytest strata/test_classifier_core.py -v
```

### 8. Tear down when you're done

To avoid ongoing AWS charges, delete everything this project created:

```bash
cdk destroy StrataStack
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

## Roadmap / stretch goals

Shipped: profile + plain-English classification, **structured profile editor**
(save named policies with their own tiers from the UI), risk dashboard,
**governance posture view** (storage-tier landscape, exposure by owner,
remediation status) with **CSV risk-report export**, grounded chat, model
switching, real S3 remediation (preview/download/move/delete), **bulk "fix all
misplaced"**, quarantine + notify, an **action audit log**, and multimodal
ingest (text, images via Claude vision, single- and multi-page PDFs via
Textract, Word `.docx`).

Planned / stretch:
- **Connect a data source** — scan data where it already lives instead of
  uploading: Amazon S3 buckets first (native, reuses the classify pipeline),
  then a connector framework for databases (RDS / Athena), other clouds
  (Azure Blob, GCS), and SaaS repositories (Box, SharePoint, Salesforce)
- **Authentication** — Amazon Cognito on the web app (deferred to last)
- **Historical trend reporting** — track risk posture over time (the natural
  point to revisit Amazon QuickSight once there's a persistent data history)
- **Format edges** (stretch):
  - Multi-page OCR currently polls inside the request (~90s budget); move to a
    job-id + async-poll pattern for large documents
  - OCR embedded images inside otherwise-digital PDFs / Word docs
  - Support additional Office formats: `.xlsx`, `.pptx`, and legacy binary `.doc`
  - Auto-resize images that exceed Claude vision's per-image size limits

## Security notes

This is a reference implementation / prototype. Before production use:
- Add authentication (the web app is currently unauthenticated)
- Scope IAM to specific model and resource ARNs
- Enable encryption-at-rest choices appropriate to your data
- Review the notification recipient and data-retention settings

## License

MIT-0. See [LICENSE](LICENSE).
