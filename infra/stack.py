from pathlib import Path

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    Tags,
)
from aws_cdk import (
    aws_cloudwatch as cloudwatch,
)
from aws_cdk import (
    aws_cloudwatch_actions as cloudwatch_actions,
)
from aws_cdk import (
    aws_ec2 as ec2,
)
from aws_cdk import (
    aws_ecr as ecr,
)
from aws_cdk import (
    aws_iam as iam,
)
from aws_cdk import (
    aws_kms as kms,
)
from aws_cdk import (
    aws_logs as logs,
)
from aws_cdk import (
    aws_s3 as s3,
)
from aws_cdk import (
    aws_sns as sns,
)
from constructs import Construct


class CommonGroundBotStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        vpc = ec2.Vpc.from_lookup(self, "Vpc", is_default=True)
        security_group = ec2.SecurityGroup(
            self,
            "SecurityGroup",
            vpc=vpc,
            allow_all_outbound=True,
            description="CommonGround bot outbound-only security group",
        )
        role = iam.Role(
            self,
            "Role",
            assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "AmazonSSMManagedInstanceCore"
                )
            ],
        )
        role.add_to_policy(iam.PolicyStatement(
            actions=["ecr:GetAuthorizationToken"],
            resources=["*"],
        ))
        role.add_to_policy(iam.PolicyStatement(
            actions=[
                "ecr:BatchCheckLayerAvailability",
                "ecr:BatchGetImage",
                "ecr:GetDownloadUrlForLayer",
            ],
            resources=[f"arn:aws:ecr:{self.region}:{self.account}:repository/commonground-bot"],
        ))
        role.add_to_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter", "ssm:GetParameters"],
            resources=[f"arn:aws:ssm:{self.region}:{self.account}:parameter/commonground-bot/*"],
        ))
        role.add_to_policy(iam.PolicyStatement(
            actions=["cloudwatch:PutMetricData"],
            resources=["*"],
            conditions={"StringEquals": {"cloudwatch:namespace": "CommonGroundBot"}},
        ))

        instance = ec2.Instance(
            self,
            "Instance",
            vpc=vpc,
            instance_type=ec2.InstanceType("t3.micro"),
            machine_image=ec2.MachineImage.latest_amazon_linux2023(
                cpu_type=ec2.AmazonLinuxCpuType.X86_64
            ),
            role=role,
            security_group=security_group,
            require_imdsv2=True,
            block_devices=[ec2.BlockDevice(
                device_name="/dev/xvda",
                volume=ec2.BlockDeviceVolume.ebs(
                    16,
                    volume_type=ec2.EbsDeviceVolumeType.GP3,
                    encrypted=True,
                ),
            )],
        )
        Tags.of(instance).add("Name", "commonground-bot")
        ec2.CfnEIPAssociation(
            self,
            "ElasticIpAssociation",
            allocation_id=ec2.CfnEIP(self, "ElasticIp", domain="vpc").attr_allocation_id,
            instance_id=instance.instance_id,
        )

        log_group = logs.LogGroup(
            self,
            "Logs",
            log_group_name="/commonground-bot/application",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.RETAIN,
        )
        log_group.grant_write(role)

        backup_key = kms.Key(
            self,
            "BackupKey",
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.RETAIN,
        )
        backup_bucket = s3.Bucket(
            self,
            "BackupBucket",
            encryption=s3.BucketEncryption.KMS,
            encryption_key=backup_key,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            versioned=True,
            enforce_ssl=True,
            lifecycle_rules=[s3.LifecycleRule(
                expiration=Duration.days(90),
                noncurrent_version_expiration=Duration.days(30),
            )],
            removal_policy=RemovalPolicy.RETAIN,
        )
        backup_bucket.grant_read_write(role)
        backup_key.grant_encrypt_decrypt(role)
        alarm_topic = sns.Topic(self, "AlarmTopic", master_key=backup_key)
        instance.add_user_data(
            f"export BACKUP_BUCKET={backup_bucket.bucket_name}\n",
            Path(__file__)
            .resolve()
            .parent.parent.joinpath("ec2-user-data.sh")
            .read_text()
        )

        sweep_filter = logs.MetricFilter(
            self,
            "SweepSuccessFilter",
            log_group=log_group,
            metric_namespace="CommonGroundBot",
            metric_name="SweepSuccess",
            filter_pattern=logs.FilterPattern.any_term("sweep_success"),
            metric_value="1",
        )
        provider_error_filter = logs.MetricFilter(
            self,
            "ProviderErrorFilter",
            log_group=log_group,
            metric_namespace="CommonGroundBot",
            metric_name="ProviderErrors",
            filter_pattern=logs.FilterPattern.any_term("provider_error"),
            metric_value="1",
        )
        delivery_error_filter = logs.MetricFilter(
            self,
            "DeliveryErrorFilter",
            log_group=log_group,
            metric_namespace="CommonGroundBot",
            metric_name="DeliveryErrors",
            filter_pattern=logs.FilterPattern.any_term("alert_delivery_error"),
            metric_value="1",
        )

        alarms = []
        alarms.append(cloudwatch.Alarm(
            self,
            "StatusAlarm",
            metric=cloudwatch.Metric(
                namespace="AWS/EC2",
                metric_name="StatusCheckFailed",
                dimensions_map={"InstanceId": instance.instance_id},
                statistic="Maximum",
                period=Duration.minutes(5),
            ),
            threshold=1,
            evaluation_periods=2,
        ))
        alarms.append(cloudwatch.Alarm(
            self,
            "CpuAlarm",
            metric=cloudwatch.Metric(
                namespace="AWS/EC2",
                metric_name="CPUUtilization",
                dimensions_map={"InstanceId": instance.instance_id},
                statistic="Average",
                period=Duration.minutes(5),
            ),
            threshold=85,
            evaluation_periods=3,
        ))
        alarms.append(cloudwatch.Alarm(
            self,
            "StaleSweepAlarm",
            metric=sweep_filter.metric(
                statistic="Sum",
                period=Duration.minutes(30),
            ),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
        ))
        alarms.append(cloudwatch.Alarm(
            self,
            "ProviderFailureAlarm",
            metric=provider_error_filter.metric(
                statistic="Sum",
                period=Duration.minutes(15),
            ),
            threshold=3,
            evaluation_periods=1,
        ))
        alarms.append(cloudwatch.Alarm(
            self,
            "DeliveryFailureAlarm",
            metric=delivery_error_filter.metric(
                statistic="Sum",
                period=Duration.minutes(15),
            ),
            threshold=1,
            evaluation_periods=1,
        ))

        for alarm_id, metric_name, threshold in (
            ("MemoryAlarm", "mem_used_percent", 85),
            ("SwapAlarm", "swap_used_percent", 70),
            ("DiskAlarm", "disk_used_percent", 80),
        ):
            alarms.append(cloudwatch.Alarm(
                self,
                alarm_id,
                metric=cloudwatch.Metric(
                    namespace="CommonGroundBot",
                    metric_name=metric_name,
                    dimensions_map={"InstanceId": instance.instance_id},
                    statistic="Average",
                    period=Duration.minutes(5),
                ),
                threshold=threshold,
                evaluation_periods=3,
            ))

        for alarm in alarms:
            alarm.add_alarm_action(cloudwatch_actions.SnsAction(alarm_topic))

        repository = ecr.Repository.from_repository_name(
            self,
            "Repository",
            "commonground-bot",
        )
        repository.grant_pull(role)

        CfnOutput(self, "InstanceId", value=instance.instance_id)
        CfnOutput(self, "LogGroup", value=log_group.log_group_name)
        CfnOutput(self, "BackupBucketName", value=backup_bucket.bucket_name)
        CfnOutput(self, "AlarmTopicArn", value=alarm_topic.topic_arn)