import json

import pulumi
import pulumi_aws as aws

OTLP_HTTP_PORT = 4318
# us-west-2, x86_64. The ADOT layer covers python3.10 to python3.14.
ADOT_PYTHON_LAYER = "arn:aws:lambda:us-west-2:615299751070:layer:AWSOpenTelemetryDistroPython:39"
DATADOG_EXTENSION_LAYER = "arn:aws:lambda:us-west-2:464622532012:layer:Datadog-Extension:105"
# ADR-0085 caps a cached secret at one hour.
API_KEY_RELOAD_SECONDS = 3600


def otel_lambda_layers():
    """ADOT supplies the OpenTelemetry SDK and Lambda instrumentation; the Datadog Extension receives its OTLP."""
    return [ADOT_PYTHON_LAYER, DATADOG_EXTENSION_LAYER]


def otel_lambda_env_vars(service_name, env_name, api_key_secret_arn):
    """Traces go over OTLP to the extension on localhost; it reads its API key from the secret at run time.

    The extension's own log shipping and enhanced metrics are off: logs stay on the Forwarder, and its
    OTLP endpoint takes traces only.
    """
    return {
        "AWS_LAMBDA_EXEC_WRAPPER": "/opt/otel-instrument",
        "OTEL_AWS_APPLICATION_SIGNALS_ENABLED": "false",
        "OTEL_SERVICE_NAME": service_name,
        "OTEL_RESOURCE_ATTRIBUTES": f"deployment.environment.name={env_name}",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": f"http://localhost:{OTLP_HTTP_PORT}/v1/traces",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_LOGS_EXPORTER": "none",
        "DD_SITE": "datadoghq.com",
        "DD_ENV": env_name,
        "DD_SERVICE": service_name,
        "DD_API_KEY_SECRET_ARN": api_key_secret_arn,
        "DD_API_KEY_SECRET_RELOAD_INTERVAL": str(API_KEY_RELOAD_SECONDS),
        "DD_OTLP_CONFIG_RECEIVER_PROTOCOLS_HTTP_ENDPOINT": f"localhost:{OTLP_HTTP_PORT}",
        "DD_SERVERLESS_LOGS_ENABLED": "false",
        "DD_ENHANCED_METRICS": "false",
    }


def grant_api_key_read(name, role_name, api_key_secret_arn, opts=None):
    """Lets the function's role read only its own Datadog API key secret."""
    policy = pulumi.Output.from_input(api_key_secret_arn).apply(lambda arn: json.dumps({
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Action": "secretsmanager:GetSecretValue", "Resource": arn}],
    }))
    return aws.iam.RolePolicy(f"{name}-datadog-api-key-read", role=role_name, policy=policy, opts=opts)
