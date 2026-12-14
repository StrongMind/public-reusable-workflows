import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from random import randint

import pulumi
import pytest
import boto3
from moto import mock_aws

from tests.mocks import ImmediateExecutor

@pytest.fixture(scope="session", autouse=True)
def faker_seed():
    return randint(0, 100000)

@pytest.fixture
def pulumi_set_mocks(pulumi_mocks, app_name, stack):
    loop = asyncio.get_event_loop()
    loop.set_default_executor(ImmediateExecutor())
    old_settings = pulumi.runtime.settings.SETTINGS
    try:
        pulumi.runtime.mocks.set_mocks(
            pulumi_mocks,
            project=app_name,
            stack=stack,
            preview=False)
        yield True
    finally:
        pulumi.runtime.settings.configure(old_settings)
        loop.set_default_executor(ThreadPoolExecutor())


@pytest.fixture
def awsx_creates_its_security_group():
    """Whether the fake engine below passes the awsx-style "<service>-sg" group through each transform."""
    return True


@pytest.fixture
def mock_engine_accepts_transforms(pulumi_set_mocks, monkeypatch, awsx_creates_its_security_group):
    # Pulumi's mock monitor has no callback server, so a resource with `transforms` fails to
    # register, and mocks never build awsx's children. Accept the registration and, like awsx,
    # pass the service's security group through the transform; tests also call it directly.
    from pulumi.runtime import resource, settings
    from pulumi.runtime.proto import callback_pb2

    class Callbacks:
        def register_transform(self, transform):
            if awsx_creates_its_security_group:
                transform(pulumi.ResourceTransformArgs(
                    custom=True, type_='aws:ec2/securityGroup:SecurityGroup', name=transform.group_name,
                    props={'ingress': []}, opts=pulumi.ResourceOptions()))
            return callback_pb2.Callback(token='mock-transform', target='mock')

    monkeypatch.setattr(resource, '_sync_monitor_supports_transforms', lambda: True)
    monkeypatch.setattr(settings.SETTINGS, 'callbacks', Callbacks())


@pytest.fixture(autouse=True)
def aws_credentials():
    os.environ["AWS_ACCESS_KEY_ID"] = "testing"
    os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
    os.environ["AWS_SECURITY_TOKEN"] = "testing"
    os.environ["AWS_SESSION_TOKEN"] = "testing"
    os.environ["AWS_DEFAULT_REGION"] = 'us-east-1'

    yield os.environ

@pytest.fixture(autouse=True)
def mock_boto():
    with mock_aws():
        ecs = boto3.client('ecs', region_name='us-west-2')
        yield ecs
