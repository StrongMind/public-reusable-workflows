import json

import pulumi
import pulumi_aws as aws

OTLP_HTTP_PORT = 4318
# us-west-2, x86_64. The ADOT layer covers python3.10 to python3.14.
ADOT_PYTHON_LAYER = "arn:aws:lambda:us-west-2:615299751070:layer:AWSOpenTelemetryDistroPython:39"
DATADOG_EXTENSION_LAYER = "arn:aws:lambda:us-west-2:464622532012:layer:Datadog-Extension:106"
# ADR-0085 caps a cached secret at one hour.
API_KEY_RELOAD_SECONDS = 3600
# Not a secret: an identifier. Workload Identity Federation still needs an intake mapping for the function's role.
DATADOG_ORG_UUID = "2b51eb30-b355-11f0-a121-4a83c4979c9b"


def otel_lambda_layers():
    """Python functions only: ADOT supplies the Python OTel SDK and Lambda instrumentation; the Datadog Extension receives its OTLP.

    Both layers run inside the function's memory limit, so raise memory_size when adopting them: running out fails the invocation.
    """
    return [ADOT_PYTHON_LAYER, DATADOG_EXTENSION_LAYER]


def otel_lambda_env_vars(service_name, env_name, api_key_secret_arn=None):
    """Traces go over OTLP to the extension on localhost.

    With a secret ARN the extension reads its API key from it at run time. Without one it uses Workload
    Identity Federation: the function's role gets a Datadog-managed key, so nothing is stored.
    The extension's own log shipping and enhanced metrics are off: logs stay on the Forwarder, and its
    OTLP endpoint takes traces only.
    service_name and env_name must be plain strings, not Pulumi Outputs. Merge these values last, so the
    function's own variables cannot replace them.
    """
    if api_key_secret_arn == "":
        raise ValueError("api_key_secret_arn is empty; leave it out to use Workload Identity Federation")
    if api_key_secret_arn is None:
        auth = {"DD_ORG_UUID": DATADOG_ORG_UUID}
    else:
        auth = {"DD_API_KEY_SECRET_ARN": api_key_secret_arn}
    return {
        **auth,
        # Applies to both modes: without it the extension never retries a failed key lookup.
        "DD_API_KEY_SECRET_RELOAD_INTERVAL": str(API_KEY_RELOAD_SECONDS),
        "AWS_LAMBDA_EXEC_WRAPPER": "/opt/otel-instrument",
        "OTEL_AWS_APPLICATION_SIGNALS_ENABLED": "false",
        "OTEL_SERVICE_NAME": service_name,
        "OTEL_RESOURCE_ATTRIBUTES": f"deployment.environment.name={env_name}",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": f"http://localhost:{OTLP_HTTP_PORT}/v1/traces",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
        # Seconds in the Python SDK.
        "OTEL_EXPORTER_OTLP_TRACES_TIMEOUT": "2",
        # Lambda passes a not-sampled X-Ray parent unless Active tracing is on; the default parent-based sampler would drop every span.
        "OTEL_TRACES_SAMPLER": "always_on",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_LOGS_EXPORTER": "none",
        "DD_SITE": "datadoghq.com",
        "DD_ENV": env_name,
        "DD_SERVICE": service_name,
        "DD_OTLP_CONFIG_RECEIVER_PROTOCOLS_HTTP_ENDPOINT": f"localhost:{OTLP_HTTP_PORT}",
        "DD_SERVERLESS_LOGS_ENABLED": "false",
        "DD_ENHANCED_METRICS": "false",
    }


def grant_api_key_read(name, role_name, api_key_secret_arn, opts=None):
    """Lets the function's role read only its own Datadog API key secret.

    Enough for the default aws/secretsmanager key; a secret on a customer-managed KMS key also needs kms:Decrypt on that key.
    """
    policy = pulumi.Output.from_input(api_key_secret_arn).apply(lambda arn: json.dumps({
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Action": "secretsmanager:GetSecretValue", "Resource": arn}],
    }))
    return aws.iam.RolePolicy(f"{name}-datadog-api-key-read", role=role_name, policy=policy, opts=opts)
