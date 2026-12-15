import json

import pulumi.runtime
import pytest

from strongmind_deployment.otel_lambda import grant_api_key_read, otel_lambda_env_vars, otel_lambda_layers
from tests.mocks import get_pulumi_mocks
from tests.shared import assert_output_equals


def describe_otel_lambda():
    @pytest.fixture
    def service_name(faker):
        return faker.word()

    @pytest.fixture
    def env_name(faker):
        return faker.word()

    @pytest.fixture
    def secret_arn(faker):
        return f"arn:aws:secretsmanager:us-west-2:123456789012:secret:{faker.word()}/dev/datadog-telemetry-api-key-AbCdEf"

    def describe_layers():
        def it_adds_the_pinned_adot_sdk_and_datadog_extension():
            assert otel_lambda_layers() == [
                "arn:aws:lambda:us-west-2:615299751070:layer:AWSOpenTelemetryDistroPython:39",
                "arn:aws:lambda:us-west-2:464622532012:layer:Datadog-Extension:106",
            ]

        def it_adds_no_datadog_tracing_layer():
            assert not any(":layer:Datadog-Python" in arn for arn in otel_lambda_layers())

    def describe_env_vars():
        @pytest.fixture
        def sut(service_name, env_name, secret_arn):
            return otel_lambda_env_vars(service_name, env_name, secret_arn)

        def it_exports_traces_to_the_extension_on_localhost(sut):
            assert sut["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == "http://localhost:4318/v1/traces"
            assert sut["OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"] == "http/protobuf"
            assert sut["DD_OTLP_CONFIG_RECEIVER_PROTOCOLS_HTTP_ENDPOINT"] == "localhost:4318"

        def it_starts_the_function_through_the_adot_wrapper(sut):
            assert sut["AWS_LAMBDA_EXEC_WRAPPER"] == "/opt/otel-instrument"

        def it_sends_to_the_us1_datadog_site(sut):
            assert sut["DD_SITE"] == "datadoghq.com"

        def it_limits_how_long_an_export_can_hold_the_function(sut):
            assert sut["OTEL_EXPORTER_OTLP_TRACES_TIMEOUT"] == "2"

        def it_rejects_an_empty_secret_arn(service_name, env_name):
            with pytest.raises(ValueError):
                otel_lambda_env_vars(service_name, env_name, "")

        def it_keeps_every_span_instead_of_following_the_x_ray_parent(sut):
            assert sut["OTEL_TRACES_SAMPLER"] == "always_on"

        def it_reads_the_api_key_from_the_secret_and_reloads_it_within_an_hour(sut, secret_arn):
            assert sut["DD_API_KEY_SECRET_ARN"] == secret_arn
            assert sut["DD_API_KEY_SECRET_RELOAD_INTERVAL"] == "3600"

        def it_never_holds_the_api_key_itself(sut):
            assert "DD_API_KEY" not in sut
            assert "OTEL_EXPORTER_OTLP_HEADERS" not in sut
            assert "OTEL_EXPORTER_OTLP_TRACES_HEADERS" not in sut

        def it_names_the_service_and_environment(sut, service_name, env_name):
            assert sut["OTEL_SERVICE_NAME"] == service_name
            assert sut["DD_SERVICE"] == service_name
            assert sut["DD_ENV"] == env_name
            assert sut["OTEL_RESOURCE_ATTRIBUTES"] == f"deployment.environment.name={env_name}"

        def it_leaves_logs_and_metrics_off_the_extension(sut):
            assert sut["DD_SERVERLESS_LOGS_ENABLED"] == "false"
            assert sut["DD_ENHANCED_METRICS"] == "false"
            assert sut["OTEL_METRICS_EXPORTER"] == "none"
            assert sut["OTEL_LOGS_EXPORTER"] == "none"

    def describe_env_vars_with_workload_identity_federation():
        @pytest.fixture
        def sut(service_name, env_name):
            return otel_lambda_env_vars(service_name, env_name)

        def it_authenticates_with_the_org_uuid(sut):
            assert sut["DD_ORG_UUID"] == "2b51eb30-b355-11f0-a121-4a83c4979c9b"

        def it_retries_the_key_lookup_within_an_hour(sut):
            assert sut["DD_API_KEY_SECRET_RELOAD_INTERVAL"] == "3600"

        def it_names_no_secret_and_holds_no_key(sut):
            assert "DD_API_KEY" not in sut
            assert "DD_API_KEY_SECRET_ARN" not in sut
            assert "OTEL_EXPORTER_OTLP_TRACES_HEADERS" not in sut

        def it_still_exports_traces_to_the_extension(sut):
            assert sut["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == "http://localhost:4318/v1/traces"
            assert sut["DD_OTLP_CONFIG_RECEIVER_PROTOCOLS_HTTP_ENDPOINT"] == "localhost:4318"

    def describe_api_key_grant():
        @pytest.fixture
        def app_name(faker):
            return faker.word()

        @pytest.fixture
        def stack(faker):
            return faker.word()

        @pytest.fixture
        def pulumi_mocks(faker):
            return get_pulumi_mocks(faker)

        @pytest.fixture
        def role_name(faker):
            return f"{faker.word()}-lambda-role"

        @pytest.fixture
        def sut(pulumi_set_mocks, role_name, secret_arn):
            return grant_api_key_read("processor", role_name, secret_arn)

        @pulumi.runtime.test
        def it_attaches_to_the_function_role(sut, role_name):
            return assert_output_equals(sut.role, role_name)

        @pulumi.runtime.test
        def it_allows_reading_only_that_secret(sut, secret_arn):
            return assert_output_equals(sut.policy.apply(json.loads), {
                "Version": "2012-10-17",
                "Statement": [{"Effect": "Allow", "Action": "secretsmanager:GetSecretValue", "Resource": secret_arn}],
            })
