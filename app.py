#!/usr/bin/env python3
"""Strata — CDK application entry point.

Strata is an AI data-risk assessment platform: classify documents against a
policy you write in plain English (or a pre-built industry profile), see your
risk posture, talk to your data, and remediate misplaced documents — all on
AWS with Amazon Bedrock.

Single deployable stack. Targets us-east-1 by default; override via cdk.json
context (account/region) or the standard CDK environment variables.
"""
from __future__ import annotations

import aws_cdk as cdk

from stacks.strata_stack import StrataStack

app = cdk.App()

# Deployment target comes from cdk.json context or CDK_DEFAULT_* env vars.
account = (
    app.node.try_get_context("account")
    or cdk.Aws.ACCOUNT_ID  # resolved at deploy time if not pinned
)
region = app.node.try_get_context("region") or "us-east-1"

env = cdk.Environment(account=app.node.try_get_context("account"), region=region)

# Project-wide tags (override in cdk.json context).
for key, value in (app.node.try_get_context("tags") or {}).items():
    cdk.Tags.of(app).add(key, value)

StrataStack(app, "StrataStack", env=env)

app.synth()
