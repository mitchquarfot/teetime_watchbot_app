#!/usr/bin/env python3
import os

import aws_cdk as cdk
from stack import CommonGroundBotStack

app = cdk.App(outdir="cdk.out")
CommonGroundBotStack(
    app,
    "CommonGroundBot",
    env=cdk.Environment(
        account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=os.environ.get("CDK_DEFAULT_REGION", "us-east-1"),
    ),
)
app.synth()