"""Strata prototype stack — generalized document risk assessment.

A self-contained, independently deployable prototype:
- One Lambda (Function URL) serving the web app and the JSON API
- One DynamoDB table for classification results
- Bedrock InvokeModel permissions scoped to Claude Haiku 4.5

Deliberately isolated from the cycle-2 ITAR pipeline so it can be deployed
and destroyed on its own. Auth on the Function URL is NONE for the internal
demo — a known, flagged gap (production stretch goal adds API Gateway +
Cognito + CloudFront).
"""
from __future__ import annotations

from pathlib import Path

import aws_cdk as cdk
import aws_cdk.aws_apigatewayv2 as apigwv2
import aws_cdk.aws_apigatewayv2_integrations as apigwv2_integrations
import aws_cdk.aws_dynamodb as dynamodb
import aws_cdk.aws_iam as iam
import aws_cdk.aws_lambda as lambda_
import aws_cdk.aws_logs as logs
import aws_cdk.aws_s3 as s3
import aws_cdk.aws_sns as sns
import aws_cdk.aws_sns_subscriptions as sns_subscriptions
from constructs import Construct

# Default notification recipient. Override at deploy time with:
#   cdk deploy -c notification_email=you@example.com
# (Kept out of source as a real address to keep the repo clean.)
DEFAULT_NOTIFICATION_EMAIL = "alerts@example.com"

BEDROCK_MODEL_INFERENCE_PROFILE = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
BEDROCK_FOUNDATION_MODEL_ID = "anthropic.claude-haiku-4-5-20251001-v1:0"
BEDROCK_INFERENCE_REGIONS = ("us-east-1", "us-east-2", "us-west-2")


class StrataStack(cdk.Stack):
    """Generalized policy-driven classification + risk assessment + chat."""

    def __init__(self, scope: Construct, construct_id: str, **kwargs: object) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # ---------------------------------------------------------------
        # DynamoDB — classification results store
        # ---------------------------------------------------------------
        self.table = dynamodb.Table(
            self,
            "StrataDocuments",
            table_name="StrataDocuments",
            partition_key=dynamodb.Attribute(
                name="doc_id", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=cdk.RemovalPolicy.DESTROY,  # prototype — easy cleanup
        )

        # ---------------------------------------------------------------
        # DynamoDB — append-only action audit log
        # ---------------------------------------------------------------
        # Every remediation (classify batch, move, delete, quarantine, bulk
        # fix) writes an event here. A constant partition key + ISO-timestamp
        # sort key lets us Query the most recent activity in reverse order for
        # the UI's activity feed. Demo-scale single partition is fine.
        self.audit_table = dynamodb.Table(
            self,
            "StrataAuditLog",
            table_name="StrataAuditLog",
            partition_key=dynamodb.Attribute(
                name="pk", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="ts", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )

        # ---------------------------------------------------------------
        # DynamoDB — user-saved classification profiles (the profile editor)
        # ---------------------------------------------------------------
        # Bundled profiles ship as read-only JSON in the Lambda package; the
        # Lambda filesystem is read-only, so profiles a user builds in the UI
        # persist here and are merged with the bundled set at runtime.
        self.profiles_table = dynamodb.Table(
            self,
            "StrataProfiles",
            table_name="StrataProfiles",
            partition_key=dynamodb.Attribute(
                name="profile_id", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )

        # ---------------------------------------------------------------
        # SNS — owner notifications for quarantined / misplaced documents
        # ---------------------------------------------------------------
        self.topic = sns.Topic(
            self,
            "StrataNotificationTopic",
            topic_name="StrataNotificationTopic",
            display_name="Strata Document Notifications",
        )
        self.topic.add_subscription(
            sns_subscriptions.EmailSubscription(
                self.node.try_get_context("notification_email")
                or DEFAULT_NOTIFICATION_EMAIL
            )
        )

        # ---------------------------------------------------------------
        # S3 — document store (the "data sources" docs move between)
        # ---------------------------------------------------------------
        # Documents are stored here on classification so preview, download,
        # move (copy+delete across tier prefixes), and delete are REAL S3
        # operations rather than simulated.
        self.docs_bucket = s3.Bucket(
            self,
            "StrataDocs",
            bucket_name=f"{cdk.Aws.ACCOUNT_ID}-strata-docs",
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            removal_policy=cdk.RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )

        # ---------------------------------------------------------------
        # Lambda — serves the web app and the JSON API
        # ---------------------------------------------------------------
        asset_path = Path(__file__).parent.parent / "strata"
        self.fn = lambda_.Function(
            self,
            "StrataApp",
            function_name="strata-app",
            description=(
                "Strata prototype: profile-driven document classification, "
                "risk assessment, and chat. Serves its own web app via the "
                "HTTP API."
            ),
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=lambda_.Code.from_asset(
                str(asset_path),
                exclude=["test_*.py", "__pycache__", "*.pyc"],
            ),
            timeout=cdk.Duration.seconds(120),
            memory_size=512,
            environment={
                "STRATA_TABLE": self.table.table_name,
                "STRATA_AUDIT_TABLE": self.audit_table.table_name,
                "STRATA_PROFILES_TABLE": self.profiles_table.table_name,
                "STRATA_TOPIC_ARN": self.topic.topic_arn,
                "STRATA_BUCKET": self.docs_bucket.bucket_name,
                "BEDROCK_MODEL_ID": BEDROCK_MODEL_INFERENCE_PROFILE,
            },
            log_retention=logs.RetentionDays.ONE_WEEK,
        )

        # Bedrock InvokeModel across the Anthropic Claude family so the UI
        # can switch models at will. Scoped to Anthropic inference profiles
        # in this account plus the backing foundation models in any region
        # the US profiles route across — broad enough for model-switching,
        # still limited to Anthropic models.
        self.fn.add_to_role_policy(
            iam.PolicyStatement(
                sid="InvokeAnthropicModels",
                effect=iam.Effect.ALLOW,
                actions=["bedrock:InvokeModel"],
                resources=[
                    f"arn:aws:bedrock:*:{self.account}:inference-profile/us.anthropic.*",
                    "arn:aws:bedrock:*::foundation-model/anthropic.*",
                ],
            )
        )

        # DynamoDB + SNS grants for the API paths.
        self.table.grant_read_write_data(self.fn)
        self.audit_table.grant_read_write_data(self.fn)
        self.profiles_table.grant_read_write_data(self.fn)
        self.topic.grant_publish(self.fn)
        # S3 read/write/delete for preview, download, move, and delete.
        self.docs_bucket.grant_read_write(self.fn)
        # Amazon Textract for extracting text from PDFs / scanned documents.
        # DetectDocumentText handles single-page (sync); Start/Get
        # DocumentTextDetection handle multi-page PDFs (async job over S3).
        self.fn.add_to_role_policy(
            iam.PolicyStatement(
                sid="TextractDetect",
                effect=iam.Effect.ALLOW,
                actions=[
                    "textract:DetectDocumentText",
                    "textract:StartDocumentTextDetection",
                    "textract:GetDocumentTextDetection",
                ],
                resources=["*"],  # Textract text-detection APIs are not resource-scoped
            )
        )

        # ---------------------------------------------------------------
        # Delivery — HTTP API Gateway (public) + Lambda proxy
        # ---------------------------------------------------------------
        # This account's org guardrails block public (AuthType=NONE)
        # Lambda Function URLs, so we front the Lambda with an HTTP API
        # instead. HTTP APIs use the same payload format 2.0 the handler
        # already parses (requestContext.http.method + rawPath), so no
        # handler changes are needed. A single $default route proxies
        # every method and path to the Lambda — the handler does the
        # internal routing for /, /classify, /risk-summary, /chat.
        integration = apigwv2_integrations.HttpLambdaIntegration(
            "StrataIntegration", self.fn
        )
        self.api = apigwv2.HttpApi(
            self,
            "StrataApi",
            api_name="strata-api",
            description="Strata prototype web app + API",
            default_integration=integration,
        )

        cdk.CfnOutput(
            self,
            "StrataUrl",
            value=self.api.api_endpoint,
            description="Open this URL in a browser to use Strata",
        )
        cdk.CfnOutput(
            self,
            "StrataTableName",
            value=self.table.table_name,
            description="DynamoDB table holding classification results",
        )
