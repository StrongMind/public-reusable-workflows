import pulumi
import pulumi_aws as aws
from strongmind_deployment.autotag import component_tags
from pulumi import Output
import os
import json
import subprocess


class SecretsComponent(pulumi.ComponentResource):
    def __init__(self, name, opts=None, **kwargs):
        """
        Resource that creates a SecretsManager secret.

        :param name: The _unique_ name of the resource.
        :param opts: Not used in this resource, but provided for consistency with Pulumi components.
        """
        super().__init__('strongmind:global_build:commons:secretsmanager', name, None, opts)

        self.env_name = os.environ.get('ENVIRONMENT_NAME', 'stage')
        self.formatted_secrets = []
        self.secret_string = kwargs.get('secret_string', '{}')

        project = pulumi.get_project()
        stack = pulumi.get_stack()
        self.namespace = kwargs.get('namespace', f"{project}-{stack}")

        path = subprocess.check_output(['git', 'rev-parse', '--show-toplevel']).decode('utf-8').strip()
        file_path = f"{path}/CODEOWNERS"
        with open(file_path, 'r') as file:
            owning_team = [line.strip().split('@')[-1] for line in file if '@' in line][-1].split('/')[1]

        self.tags = component_tags(project, self.env_name, owning_team)

        self.sm_secret = aws.secretsmanager.Secret(
            f"{self.namespace}-secrets",
            name=f"{self.namespace}-secrets",
            tags=self.tags
        )

        # put initial dummy secret value
        self.sm_secret_version = aws.secretsmanager.SecretVersion(
            f"{self.namespace}-secrets-version",
            secret_id=self.sm_secret.arn,
            secret_string=self.secret_string
        )
        self.register_outputs({})

    async def get_secrets(self):
        is_known = await self.sm_secret.arn.is_known()
        if is_known:
            return self.get_known_secrets()

    def get_known_secrets(self):
        secret_value = aws.secretsmanager.get_secret_version(
            secret_id=self.sm_secret.arn,
        )
        return format_secrets(secret_value.arn, secret_value.secret_string)

    def get_secrets_output(self):
        # Output form of get_secrets: no blocking lookup, so it can be combined with other Outputs.
        secret_value = aws.secretsmanager.get_secret_version_output(secret_id=self.sm_secret_version.secret_id)
        return Output.unsecret(Output.all(secret_value.arn, secret_value.secret_string)
                               .apply(lambda args: format_secrets(*args)))


def format_secrets(secret_arn, secret_string):
    return [{"name": secret, "valueFrom": f"{secret_arn}:{secret}::"}
            for secret in json.loads(secret_string).keys()]
