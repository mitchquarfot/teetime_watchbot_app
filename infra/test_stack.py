import aws_cdk as cdk
from aws_cdk.assertions import Match, Template
from stack import CommonGroundBotStack


def template() -> Template:
    app = cdk.App()
    stack = CommonGroundBotStack(
        app,
        "TestStack",
        env=cdk.Environment(account="123456789012", region="us-east-1"),
    )
    return Template.from_stack(stack)


def test_instance_is_release_discoverable_and_hardened():
    result = template()
    result.has_resource_properties(
        "AWS::EC2::Instance",
        {
            "Tags": Match.array_with([{"Key": "Name", "Value": "commonground-bot"}]),
        },
    )
    result.has_resource_properties(
        "AWS::EC2::LaunchTemplate",
        {
            "LaunchTemplateData": Match.object_like({
                "MetadataOptions": {"HttpTokens": "required"},
            }),
        },
    )


def test_backup_bucket_is_encrypted_versioned_and_retained():
    result = template()
    result.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "VersioningConfiguration": {"Status": "Enabled"},
            "BucketEncryption": Match.any_value(),
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            },
        },
    )
    result.has_resource(
        "AWS::S3::Bucket",
        {"DeletionPolicy": "Retain", "UpdateReplacePolicy": "Retain"},
    )


def test_alarms_publish_to_sns():
    template().has_resource_properties(
        "AWS::CloudWatch::Alarm",
        {"AlarmActions": Match.any_value()},
    )