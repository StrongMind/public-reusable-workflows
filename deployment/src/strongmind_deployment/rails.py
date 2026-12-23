import hashlib
import os
import subprocess

import pulumi
import pulumi_aws as aws
import pulumi_awsx as awsx
import pulumi_random as random
from pulumi import export, Output
import boto3
from botocore.exceptions import ClientError

from strongmind_deployment import datadog, operations
from strongmind_deployment.container import ContainerComponent
from strongmind_deployment.execution import ExecutionComponent, ExecutionResourceInputs
from strongmind_deployment.redis import RedisComponent, QueueComponent, CacheComponent
from strongmind_deployment.secrets import SecretsComponent
from strongmind_deployment.storage import StorageComponent
from strongmind_deployment.dashboard import DashboardComponent
from strongmind_deployment.util import create_ecs_cluster, qualify_component_name
from strongmind_deployment.autotag import component_tags


def sidekiq_present():  # pragma: no cover
    return os.path.exists('../Gemfile') and 'sidekiq' in open('../Gemfile').read()


def with_db_password_secrets(args):
    app_secrets, secret_arn, version_id = args
    value_from = f"{secret_arn}:::{version_id}"
    return app_secrets + [{"name": "DB_PASSWORD", "valueFrom": value_from},
                          {"name": "DB_PASS", "valueFrom": value_from}]


class RailsComponent(pulumi.ComponentResource):

    def __init__(self, name, opts=None, **kwargs):
        """
        Resource that produces a Rails application running on AWS Fargate.

        :param name: The _unique_ name of the resource.
        :param opts: A bag of optional settings that control this resource's behavior.
        :key env_vars: A dictionary of environment variables to pass to the Rails application.
        :key namespace: A name to override the default naming of resources and DNS names.
        :key queue_redis: Either True to create a default queue Redis instance or a RedisComponent to use. Defaults to True if sidekiq is in the Gemfile.
        :key cache_redis: Either True to create a default cache Redis instance or a RedisComponent to use.
        :key execution_cmd: The command for the pre-deployment execution container. Defaults to `["sh", "-c",
                                      "bundle exec rails db:prepare db:migrate db:seed assets:precompile && echo 'Migrations complete'"]`.
        :key web_entry_point: The entry point for the web container. Defaults to the ENTRYPOINT in the Dockerfile.
        :key web_cmd: The command for the web container. Defaults to `["sh", "-c", "rails assets:precompile && rails server -b 0.0.0.0"]`.
        :key cpu: The number of CPU units to reserve for the web container. Defaults to 2048.
        :key memory: The amount of memory (in MiB) to allow the web container to use. Defaults to 4096.
        :key need_worker: Whether to create a worker container. Defaults to True if sidekiq is in the Gemfile.
        :key worker_entry_point: The entry point for the worker container. Defaults to the ENTRYPOINT in the Dockerfile. Requires need_worker to be True.
        :key worker_cmd: The command for the worker container. Defaults to `["sh", "-c", "bundle exec sidekiq"]`. Requires need_worker to be True.
        :key worker_cpu: The number of CPU units to reserve for the worker container. Defaults to 2048.
        :key worker_memory: The amount of memory (in MiB) to allow the worker container to use. Defaults to 4096.
        :key worker_log_metric_filters: A list of log metric filters to create for the worker container. Defaults to `[]`.
        :key dynamo_tables: A list of DynamoDB tables to create. Defaults to `[]`. Each table is a DynamoComponent.
        :key md5_hash_db_password: Whether to MD5 hash the database password. Defaults to False.
        :key db_password_from_secret: Whether the containers read DB_PASSWORD and DB_PASS from a Secrets Manager
                                      secret instead of plaintext task definition environment. Defaults to False.
                                      valueFrom pins the secret version, so a new password deploys new tasks.
                                      Earlier task definition revisions keep the plaintext password; rotate it
                                      after opting in on an existing stack.
        :key secret_entries: Optional dictionary of environment variable name to the Secrets Manager entry it comes
                             from, as {"arn": <full secret ARN>, "key": <JSON key in the secret>}. Leave out "key"
                             to pass the whole secret value. When set, the containers get these instead of every key
                             in the {namespace}-secrets entry, and each execution role may read only the secrets its
                             task definition names (see ContainerComponent's scope_secret_access). An empty dictionary
                             means no app secrets. Names may not repeat RAILS_MASTER_KEY, DB_PASSWORD, DB_PASS
                             or an env_vars key. The {namespace}-secrets entry is still created and kept, so
                             nothing is deleted when a stack opts in. Defaults to None (every key in
                             {namespace}-secrets, execution roles may read any secret).
        :key scope_secret_access: With secret_entries set, whether each execution role may read only the secrets
                                  its task definition names. Defaults to True when secret_entries is set. The
                                  policy is narrowed in place, so once it is on, earlier task definition revisions
                                  can no longer start tasks that read other secrets. Opt in an existing stack in
                                  two deploys: first add secret_entries with scope_secret_access=False and wait
                                  until the services are steady, then remove scope_secret_access=False. After
                                  scoping is on, roll back through Pulumi (deploy the earlier code), not by pointing
                                  a service at an older task definition revision.
        :key storage: Whether to create an S3 bucket for the Rails application. Defaults to False.
        :key storage_private: Sets the bucket to public when false. Defaults to True.
        :key custom_health_check_path: The path to use for the health check. Defaults to `/up`.
        :key snapshot_identifier: The snapshot identifier to use for the RDS cluster. Defaults to None.
        :key kms_key_id: The KMS key ID to use for the RDS cluster. Defaults to None.
        :key db_name: The name of the database. Defaults to app.
        :key db_username: The username for connecting to the app database. Defaults to project name and environment.
        :key db_password_keepers: Optional dictionary passed as the keepers of the database master password. Defaults to None.
                                  Changing any value generates a new password, which updates the cluster's master password
                                  and the containers' DB_PASSWORD. The cluster changes first, so running containers can't open
                                  new connections until web and worker finish rolling out. If the migration step fails, they stay
                                  on the old password until the next successful deploy, so rotate in a quiet window on a deploy
                                  with no pending migrations. Without it, the cluster ignores master password changes. Once set, never remove it: change a value to rotate.
                                  Removing it regenerates the password while the cluster goes back to ignoring it.
                                  Incident stopgap until the cluster uses an RDS-managed master password (ADR-0082 decision 7).
        :key autoscale: Whether to autoscale the web container. Defaults to True.
        :key worker_autoscale: Whether to autoscale the worker container. Defaults to True.
        :key db_engine_version: The version of the database engine. Defaults to 15.4.
        :key desired_web_count: The number of instances of the web container to run. Defaults to 1.
        :key desired_worker_count: The number of instances of the worker container to run. Defaults to 1.
        :key rds_minimum_capacity: The minimum capacity of the RDS cluster. Defaults to 0.5.
        :key rds_maximum_capacity: The maximum capacity of the RDS cluster. Defaults to 16.
        :key cross_account_assume_roles: A list of additional cross-account role ARNs that containers can assume. Defaults to [].
                                        Note: All containers automatically have access to assume the StrongmindStageAccessRole.
        :key cross_account_arn_role: The primary cross-account role ARN that containers can assume. Defaults to StrongmindStageAccessRole.
        :key reader_instance_count: The number of reader instances for the RDS cluster. Defaults to 0.
        :key enable_rds_proxy: Whether to enable RDS Proxy for connection pooling. Defaults to False.
                               When enabled, creates a read/write proxy endpoint (exported as 'rds_proxy_endpoint').
                               If reader_instance_count > 0, also creates a read-only proxy endpoint (exported as 'rds_proxy_readonly_endpoint').
                               The following environment variables are automatically added to containers:
                               - RDS_PROXY_ENDPOINT: The read/write proxy endpoint
                               - RDS_PROXY_READONLY_ENDPOINT: The read-only proxy endpoint (only if reader instances exist)
                               Note: When enabled, two proxy authentications are created:
                               1. Primary authentication using the master database credentials
                               2. ELT reader authentication using a placeholder secret ({namespace}-rds-proxy-elt-reader-secret)
                                  that must be manually populated with the appropriate database user credentials
        :key vpc_subnet_ids: Optional list of VPC subnet IDs for the RDS Proxy. If not provided when enable_rds_proxy is True, uses default VPC public subnets.
        :key vpc_security_group_ids: Optional list of VPC security group IDs for the RDS Proxy. If not provided, AWS will use the default VPC security group.
        :key sidecar_containers: Optional list of additional container definitions to run alongside Rails containers (e.g., Datadog agent, logging sidecars).
                                Each should be a TaskDefinitionContainerDefinitionArgs object. Applied to web and worker containers. Defaults to [].
        :key datadog: Whether to run the Datadog agent sidecar on the web and worker containers and point their
                      OpenTelemetry export at it. Defaults to False.
        :key enable_db_cloudwatch_logs: Whether to enable CloudWatch Logs exports for the RDS cluster. Defaults to True.
                                        When enabled, PostgreSQL logs are exported to CloudWatch Logs at /aws/rds/cluster/{cluster-identifier}/postgresql.
                                        This enables monitoring of slow queries, connections, errors, and DDL statements.
        :key publicly_accessible: Whether the RDS cluster instances (primary and readers) get a public IP address. Defaults to True.
                                  The web, worker and migration containers reach the database over its private address
                                  inside the VPC, so they are unaffected by this setting. The change applies immediately
                                  and does not restart the database, but anything that connects from outside the VPC
                                  (an ELT or BI tool, a laptop) loses access as soon as it is set to False. Check for
                                  such clients first.
        :key rds_tags: Optional dictionary of additional tags to apply to RDS resources (cluster and instances). Defaults to {}.
                      These tags are merged with the default tags (product, repository, service, environment, owner).
        :key allow_db_from_web_and_worker: Whether to add Postgres ingress rules on the database security group for the web
                                           and worker services' own security groups. Defaults to False, which admits only
                                           the migration service's group. Each enabled stack adds up to two rules to the
                                           database group, so check its inbound-rule quota first. The rules go on the
                                           cluster's group only; an RDS Proxy with its own vpc_security_group_ids needs
                                           its own rules. Can't be combined with use_nat_gateway.
        """
        super().__init__('strongmind:global_build:commons:rails', name, None, opts)
        self.container_security_groups = None
        self.execution = None
        self.ecs_cluster = None
        self.migration_container = None
        self.queue_redis = None
        self.cache_redis = None
        self.storage = None
        self.storage_private = None
        self.need_worker = None
        self.cname_record = None
        self.firewall_rule = None
        self.web_firewall_rule = None
        self.worker_firewall_rule = None
        self.web_container = None
        self.worker_container = None
        self.secret = None
        self.kwargs = kwargs
        if self.kwargs.get('allow_db_from_web_and_worker') and self.kwargs.get('use_nat_gateway'):
            raise ValueError("allow_db_from_web_and_worker needs each service's own security group, "
                             "and services behind use_nat_gateway don't have one")
        if self.kwargs.get('secret_entries') is not None:
            clashing = sorted(set(self.kwargs['secret_entries'])
                              & ({'RAILS_MASTER_KEY', 'DB_PASSWORD', 'DB_PASS'} | set(self.kwargs.get('env_vars') or {})))
            if clashing:
                raise ValueError(f"secret_entries names already set as environment variables: {', '.join(clashing)}")
            self.kwargs.setdefault('scope_secret_access', True)
        self.worker_log_metric_filters = self.kwargs.get('worker_log_metric_filters', [])
        self.snapshot_identifier = self.kwargs.get('snapshot_identifier', None)
        self.kms_key_id = self.kwargs.get('kms_key_id', None)
        self.dynamo_tables = self.kwargs.get('dynamo_tables', [])
        self.env_vars = self.kwargs.get('env_vars', {})
        self.autoscale = self.kwargs.get('autoscale', True)
        self.worker_autoscale = self.kwargs.get('worker_autoscale', True)
        self.engine_version = self.kwargs.get('db_engine_version', '15.4')
        self.desired_web_count = self.kwargs.get('desired_web_count', 1)
        self.desired_worker_count = self.kwargs.get('desired_worker_count', 1)
        self.rds_minimum_capacity = self.kwargs.get('rds_minimum_capacity', 1)
        self.rds_maximum_capacity = self.kwargs.get('rds_maximum_capacity', 128)
        self.enable_db_cloudwatch_logs = self.kwargs.get('enable_db_cloudwatch_logs', True)
        self.publicly_accessible = self.kwargs.get('publicly_accessible', True)
        self.kwargs['sns_topic_arn'] = self.kwargs.get('sns_topic_arn',
                                                       operations.get_opsgenie_sns_topic_arn())
        
        # Set default cross-account role ARN for container task policies
        self.kwargs['cross_account_arn_role'] = self.kwargs.get('cross_account_arn_role',
                                                               'arn:aws:iam::058264302180:role/StrongmindStageAccessRole')

        self.env_name = os.environ.get('ENVIRONMENT_NAME', 'stage')

        project = pulumi.get_project()
        stack = pulumi.get_stack()
        self.namespace = self.kwargs.get('namespace', f"{project}-{stack}")
        path = subprocess.check_output(['git', 'rev-parse', '--show-toplevel']).decode('utf-8').strip()
        file_path = f"{path}/CODEOWNERS"
        with open(file_path, 'r') as file:
            owning_team = [line.strip().split('@')[-1] for line in file if '@' in line][-1].split('/')[1]

        self.tags = component_tags(project, self.env_name, owning_team)
        
        # Merge additional RDS-specific tags with default tags
        self.rds_tags = {**self.tags, **self.kwargs.get('rds_tags', {})}
        
        ecs_client = kwargs.get('ecs_client') or boto3.client('ecs', region_name='us-west-2')

        possible_service_names = [
            self.namespace,  
            f"{self.namespace}-{self.namespace}-container", 
        ]

        found_service = False
        for service_name in possible_service_names:
            try:
                response = ecs_client.describe_services(
                    cluster=self.namespace,
                    services=[service_name]
                )

                if response.get('services') and len(response['services']) > 0:
                    self.current_desired_count = response['services'][0]['desiredCount']
                    pulumi.log.info(f"Found service {service_name} with desired count: {self.current_desired_count}")
                    found_service = True
                    break
            except ClientError as e:
                error_code = e.response['Error']['Code']
                if error_code in ['ClusterNotFoundException', 'ServiceNotFoundException']:
                    pulumi.log.info(f"Service {service_name} not found: {e}")
                    continue
                else:
                    pulumi.log.warn(f"Unexpected error checking service {service_name}: {str(e)}")
                    continue

        if not found_service:
            pulumi.log.info("No existing services found, using default desired count")
            self.current_desired_count = self.desired_web_count

        self.rds()

        self.setup_dynamo()

        self.setup_redis()

        self.secrets()

        self.ecs()

        self.security()

        self.register_outputs({})

        if self.env_name == "prod":
            self.setup_dashboard(self.namespace)

    def setup_redis(self):
        if sidekiq_present():
            self.env_vars['REDIS_PROVIDER'] = 'QUEUE_REDIS_URL'
            if 'queue_redis' not in self.kwargs:
                self.kwargs['queue_redis'] = True
        if 'queue_redis' in self.kwargs:
            queue_redis_kwargs = {}
            if 'namespace' in self.kwargs:
                queue_redis_kwargs['namespace'] = self.kwargs['namespace']

            if isinstance(self.kwargs['queue_redis'], RedisComponent):
                self.queue_redis = self.kwargs['queue_redis']
            elif self.kwargs['queue_redis']:
                self.queue_redis = QueueComponent(qualify_component_name('queue-redis', self.kwargs),
                                                  **queue_redis_kwargs)

            if self.queue_redis:
                self.env_vars['QUEUE_REDIS_URL'] = self.queue_redis.url
        if 'cache_redis' in self.kwargs:
            if isinstance(self.kwargs['cache_redis'], RedisComponent):
                self.cache_redis = self.kwargs['cache_redis']
            elif self.kwargs['cache_redis']:
                cache_redis_kwargs = {}
                if 'namespace' in self.kwargs:
                    cache_redis_kwargs['namespace'] = self.kwargs['namespace']
                self.cache_redis = CacheComponent(qualify_component_name('cache-redis', self.kwargs),
                                                  **cache_redis_kwargs)

            if self.cache_redis:
                self.env_vars['CACHE_REDIS_URL'] = self.cache_redis.url
                self.env_vars['REDIS_SERVER'] = self.cache_redis.url

    def security(self):
        self.firewall_rule = aws.ec2.SecurityGroupRule(
            qualify_component_name('rds_security_group_rule', self.kwargs),
            type='ingress',
            from_port=5432,
            to_port=5432,
            protocol='tcp',
            security_group_id=self.rds_serverless_cluster.vpc_security_group_ids[0],
            source_security_group_id=self.container_security_groups[0],
            opts=pulumi.ResourceOptions(parent=self,
                                        depends_on=[self.rds_serverless_cluster_instance,
                                                    self.web_container])
        )

        # The rule above admits the migration task's security group. The web and worker
        # services each get their own security group from awsx, so they need their own rules.
        # Opt-in, because a database security group can be shared by several stacks and each
        # stack adds up to two rules, which counts against the group's inbound-rule quota.
        if not self.kwargs.get('allow_db_from_web_and_worker', False):
            return
        self.web_firewall_rule = self._allow_postgres_from_container('web', self.web_container)
        if self.worker_container:
            self.worker_firewall_rule = self._allow_postgres_from_container('worker', self.worker_container)

    def _allow_postgres_from_container(self, role, container):
        return aws.ec2.SecurityGroupRule(
            qualify_component_name(f'{role}_rds_security_group_rule', self.kwargs),
            type='ingress',
            from_port=5432,
            to_port=5432,
            protocol='tcp',
            description=f'Postgres from the {role} service',
            security_group_id=self.rds_serverless_cluster.vpc_security_group_ids[0],
            source_security_group_id=container.fargate_service.service.network_configuration.security_groups[0],
            opts=pulumi.ResourceOptions(parent=self,
                                        depends_on=[self.rds_serverless_cluster_instance])
        )

    def ecs(self):
        self.ecs_cluster = create_ecs_cluster(self, self.namespace, self.kwargs)
        self.kwargs['ecs_cluster'] = self.ecs_cluster

        container_image = os.environ['CONTAINER_IMAGE']
        master_key = os.environ['RAILS_MASTER_KEY']
        additional_env_vars = {
            'RAILS_MASTER_KEY': master_key,
            'DATABASE_HOST': self.rds_serverless_cluster.endpoint,
            'DB_HOST': self.rds_serverless_cluster.endpoint,
            'DB_USERNAME': self.db_username,
            'DB_USER': self.db_username,
            'DB_PASSWORD': self.db_password.result,
            'DB_PASS': self.db_password.result,
            'DB_NAME': self.db_name,
            'DB_PORT': '5432',
            'RAILS_ENV': 'production',
            'NAMESPACE': self.namespace
        }

        if self.kwargs.get('db_password_from_secret'):
            del additional_env_vars['DB_PASSWORD'], additional_env_vars['DB_PASS']

        # Add RDS Proxy endpoints if enabled
        if self.kwargs.get('enable_rds_proxy', False):
            additional_env_vars['RDS_PROXY_ENDPOINT'] = self.rds_proxy.endpoint
            if hasattr(self, 'proxy_readonly_endpoint') and self.proxy_readonly_endpoint:
                additional_env_vars['RDS_PROXY_READONLY_ENDPOINT'] = self.proxy_readonly_endpoint.endpoint

        self.env_vars.update(additional_env_vars)
        self.kwargs['env_vars'] = self.env_vars
        self.kwargs['secrets'] = self.container_secrets()  # pragma: no cover
        self.kwargs['container_image'] = container_image

        execution_entry_point = self.kwargs.get("execution_entry_point", [])
        self.kwargs['entry_point'] = execution_entry_point

        execution_cmd = self.kwargs.get("execution_cmd",
                                        ["sh", "-c",
                                         "bundle exec rails db:prepare db:migrate db:seed assets:precompile && "
                                         "echo 'Migrations complete'"])
        self.kwargs['command'] = execution_cmd

        if self.kwargs.get('storage', False):
            self.setup_storage()
            self.kwargs['env_vars'].update(self.storage.s3_env_vars)

        self.kwargs['autoscale'] = False
        self.kwargs['worker_autoscale'] = False

        self.check_secret_entry_names()

        # Sidecars stay off: the execution provider reads the first container's exit code.
        self.migration_container = ContainerComponent(
            qualify_component_name("migration", self.kwargs),
            need_load_balancer=False,
            desired_count=0,
            opts=pulumi.ResourceOptions(parent=self,
                                        depends_on=[self.rds_serverless_cluster_instance]),
            **{**self.kwargs, 'sidecars': False}
        )

        subnets = self.kwargs.get(
            'container_subnets',
            self.migration_container.fargate_service.service.network_configuration.subnets)  # pragma: no cover
        self.container_security_groups = self.kwargs.get(
            'container_security_groups',
            self.migration_container.fargate_service.service.network_configuration.security_groups)  # pragma: no cover
        execution_inputs = ExecutionResourceInputs(
            cluster=self.ecs_cluster.arn,
            family=self.migration_container.namespace,
            subnets=subnets,
            security_groups=self.container_security_groups,
        )
        self.execution = ExecutionComponent(qualify_component_name("execution", self.kwargs),
                                            execution_inputs,
                                            opts=pulumi.ResourceOptions(parent=self,
                                                                        depends_on=[self.migration_container]))

        web_entry_point = self.kwargs.get('web_entry_point')
        web_command = self.kwargs.get('web_cmd', ["sh", "-c", "rails assets:precompile && rails server -b 0.0.0.0"])

        self.kwargs['secrets'] = self.container_secrets()  # pragma: no cover
        self.kwargs['entry_point'] = web_entry_point
        self.kwargs['command'] = web_command
        self.kwargs['env_vars'].update({
            'PROCESS_TYPE': 'web'
        })
        self.kwargs['desired_count'] = self.current_desired_count
        self.kwargs['autoscale'] = self.autoscale
        self.kwargs['worker_autoscale'] = False
        
        self.web_container = ContainerComponent(qualify_component_name("container", self.kwargs),
                                                pulumi.ResourceOptions(parent=self,
                                                                       depends_on=[self.execution]
                                                                       ),
                                                **self.kwargs
                                                )
        self.need_worker = self.kwargs.get('need_worker', None)
        if self.need_worker is None:  # pragma: no cover
            # If we don't know if we need a worker, check for sidekiq in the Gemfile
            self.need_worker = sidekiq_present()

        if self.need_worker:
            self.setup_worker()

    def setup_worker(self):  # , execution):
        worker_cmd = self.kwargs.get('worker_cmd', ["sh", "-c", "bundle exec sidekiq"])
        worker_entry_point = self.kwargs.get('worker_entry_point')
        if "WORKER_CONTAINER_IMAGE" in os.environ:
            self.kwargs['container_image'] = os.environ["WORKER_CONTAINER_IMAGE"]
        self.kwargs['entry_point'] = worker_entry_point
        self.kwargs['command'] = worker_cmd
        if self.kwargs.get('worker_cpu'):
            self.kwargs['cpu'] = self.kwargs.get('worker_cpu')
        if self.kwargs.get('worker_memory'):
            self.kwargs['memory'] = self.kwargs.get('worker_memory')
        self.kwargs['ecs_cluster_arn'] = self.ecs_cluster.arn
        self.kwargs['need_load_balancer'] = False
        self.kwargs['secrets'] = self.container_secrets()  # pragma: no cover
        self.kwargs['log_metric_filters'] = self.worker_log_metric_filters
        self.kwargs['desired_count'] = self.desired_worker_count
        self.kwargs['autoscale'] = False
        self.kwargs['worker_autoscale'] = self.worker_autoscale
        self.kwargs['deployment_maximum_percent'] = 200
        self.kwargs['env_vars'].update({
            'PROCESS_TYPE': 'worker'
        })

        self.worker_container = ContainerComponent(qualify_component_name("worker", self.kwargs),
                                                   pulumi.ResourceOptions(parent=self,
                                                                          depends_on=[self.execution]
                                                                          ),
                                                   **self.kwargs
                                                   )
        self.kwargs['log_metric_filters'] = []

    def secrets(self):
        self.secret = SecretsComponent(qualify_component_name("secrets", self.kwargs),
                                       pulumi.ResourceOptions(parent=self),
                                       **self.kwargs
                                       )
        if self.kwargs.get('db_password_from_secret'):
            self.setup_db_password_secret()

    def setup_db_password_secret(self):
        self.db_password_secret = aws.secretsmanager.Secret(
            qualify_component_name('db_password_secret', self.kwargs),
            name=f"{self.namespace}-db-password",
            recovery_window_in_days=0,
            tags=self.rds_tags,
            opts=pulumi.ResourceOptions(parent=self)
        )
        self.db_password_secret_version = aws.secretsmanager.SecretVersion(
            qualify_component_name('db_password_secret_version', self.kwargs),
            secret_id=self.db_password_secret.id,
            secret_string=self.db_password.result,
            opts=pulumi.ResourceOptions(parent=self.db_password_secret)
        )

    def check_secret_entry_names(self):
        if self.kwargs.get('secret_entries') is None:
            return
        set_names = set(self.kwargs['env_vars']) | {'PROCESS_TYPE'}
        if self.kwargs.get('datadog'):
            set_names |= set(datadog.otel_env_vars('', '', ':', '/up'))
        clashing = sorted(set(self.kwargs['secret_entries']) & set_names)
        if clashing:
            raise ValueError(f"secret_entries names already set as environment variables: {', '.join(clashing)}")

    def container_secrets(self):
        if self.kwargs.get('secret_entries') is not None:
            return self.secret_entries_secrets()
        if not self.kwargs.get('db_password_from_secret'):
            return self.secret.get_secrets()
        return Output.all(self.secret.get_secrets_output(),
                          self.db_password_secret.arn,
                          self.db_password_secret_version.version_id).apply(with_db_password_secrets)

    def secret_entries_secrets(self):
        app_secrets = Output.from_input([
            {"name": name, "valueFrom": Output.concat(entry["arn"], f":{entry['key']}::") if entry.get("key")
             else entry["arn"]}
            for name, entry in self.kwargs['secret_entries'].items()
        ])
        if not self.kwargs.get('db_password_from_secret'):
            return app_secrets
        return Output.all(app_secrets,
                          self.db_password_secret.arn,
                          self.db_password_secret_version.version_id).apply(with_db_password_secrets)

    def salt_and_hash_password(self, pwd):
        string_to_hash = f'{pwd}{self.db_username}'
        hashed = hashlib.md5(string_to_hash.encode('utf-8')).hexdigest()
        return f'md5{hashed}'

    def rds_cluster_ignore_changes(self):
        ignored = ['snapshotIdentifier', #* results in replace
                   'clusterIdentifier', #*
                   'engineVersion', ### results in an outage
                   'masterUsername', #*
                   'storageEncrypted']
        # Opting into db_password_keepers lets Pulumi set the new master password on the cluster.
        if self.kwargs.get('db_password_keepers') is None:
            ignored.insert(0, 'masterPassword')
        return ignored

    def rds(self):
        self.db_username = self.kwargs.get("db_username", self.namespace.replace('-', '_'))
        self.db_password = random.RandomPassword(qualify_component_name("password", self.kwargs),
                                                                 length=30,
                                                                 special=False,
                                                                 keepers=self.kwargs.get('db_password_keepers'),)
        self.db_name = self.kwargs.get("db_name", "app")

        self.hashed_password = self.db_password.result.apply(self.salt_and_hash_password)

        master_db_password = self.db_password.result
        if self.kwargs.get('md5_hash_db_password'):
            master_db_password = self.hashed_password

        self.rds_serverless_cluster = aws.rds.Cluster(
            qualify_component_name('rds_serverless_cluster', self.kwargs),
            cluster_identifier=self.namespace,
            engine='aurora-postgresql',
            engine_mode='provisioned',
            engine_version=self.engine_version,
            database_name=self.db_name,
            master_username=self.db_username,
            master_password=master_db_password,
            apply_immediately=True,
            deletion_protection=True,
            skip_final_snapshot=False,
            final_snapshot_identifier=f'{self.namespace}-final-snapshot',
            backup_retention_period=14,
            enabled_cloudwatch_logs_exports=["postgresql"] if self.enable_db_cloudwatch_logs else [],
            serverlessv2_scaling_configuration=aws.rds.ClusterServerlessv2ScalingConfigurationArgs(
                min_capacity=self.rds_minimum_capacity,
                max_capacity=self.rds_maximum_capacity,
            ),
            snapshot_identifier=self.snapshot_identifier,
            kms_key_id=self.kms_key_id,
            storage_encrypted=bool(self.kms_key_id),
            tags=self.rds_tags,
            opts=pulumi.ResourceOptions(parent=self,  # pragma: no cover
                                        protect=True,
                                        ignore_changes=self.rds_cluster_ignore_changes())
        )
        
        # Create the primary instance (backward compatible)
        self.rds_serverless_cluster_instance = aws.rds.ClusterInstance(
            qualify_component_name('rds_serverless_cluster_instance', self.kwargs),
            identifier=self.namespace,
            cluster_identifier=self.rds_serverless_cluster.cluster_identifier,
            instance_class='db.serverless',
            engine=self.rds_serverless_cluster.engine,
            engine_version=self.rds_serverless_cluster.engine_version,
            apply_immediately=True,
            publicly_accessible=self.publicly_accessible,
            tags=self.rds_tags,
            opts=pulumi.ResourceOptions(parent=self,
                                        depends_on=[self.rds_serverless_cluster],
                                        protect=True,
                                        ignore_changes=[
                                            'masterPassword', ##
                                            'snapshotIdentifier', #*
                                            'clusterIdentifier', #*
                                            'identifier', #*
                                        ]),
        )
        
        # Create additional reader instances if specified
        reader_instance_count = self.kwargs.get('reader_instance_count', 0)
        self.reader_instances = []
        for i in range(reader_instance_count):
            reader_instance = aws.rds.ClusterInstance(
                qualify_component_name(f'rds_reader_instance_{i}', self.kwargs),
                identifier=f"{self.namespace}-reader-{i}",
                cluster_identifier=self.rds_serverless_cluster.cluster_identifier,
                instance_class='db.serverless',
                engine=self.rds_serverless_cluster.engine,
                engine_version=self.rds_serverless_cluster.engine_version,
                apply_immediately=True,
                publicly_accessible=self.publicly_accessible,
                promotion_tier=i + 2,  # Higher tier = lower priority for promotion
                tags=self.rds_tags,
                opts=pulumi.ResourceOptions(
                    parent=self,
                    depends_on=[self.rds_serverless_cluster],
                    protect=True,
                    ignore_changes=[
                        'masterPassword',
                        'snapshotIdentifier',
                        'clusterIdentifier',
                        'identifier',
                    ]
                ),
            )
            self.reader_instances.append(reader_instance)
        
        # Create RDS Proxy if enabled
        enable_rds_proxy = self.kwargs.get('enable_rds_proxy', False)
        if enable_rds_proxy:
            self._create_rds_proxy()
            # Export proxy endpoints
            export("rds_proxy_endpoint", self.rds_proxy.endpoint)
            if self.proxy_readonly_endpoint:
                export("rds_proxy_readonly_endpoint", self.proxy_readonly_endpoint.endpoint)

        export("db_endpoint", Output.concat(self.rds_serverless_cluster.endpoint))

    def _create_rds_proxy(self):
        """Create an RDS Proxy for connection pooling."""
        vpc_subnet_ids = self.kwargs.get('vpc_subnet_ids')
        vpc_security_group_ids = self.kwargs.get('vpc_security_group_ids')
        
        # If no VPC IDs are provided, use the default VPC
        if not vpc_subnet_ids:
            default_vpc = awsx.ec2.DefaultVpc(qualify_component_name("default_vpc_for_proxy", self.kwargs))
            vpc_subnet_ids = default_vpc.public_subnet_ids
            # If no security groups specified, we'll let AWS use the default VPC security group
            # by not specifying vpc_security_group_ids parameter
        
        # Create a secret for the proxy to use
        self.proxy_secret = aws.secretsmanager.Secret(
            qualify_component_name('rds_proxy_secret', self.kwargs),
            name=f"{self.namespace}-rds-proxy-secret",
            tags=self.rds_tags,
            opts=pulumi.ResourceOptions(parent=self)
        )

        # Store the database credentials in the secret
        self.proxy_secret_version = aws.secretsmanager.SecretVersion(
            qualify_component_name('rds_proxy_secret_version', self.kwargs),
            secret_id=self.proxy_secret.id,
            secret_string=Output.all(
                self.db_username,
                self.db_password.result
            ).apply(lambda args: f'{{"username":"{args[0]}","password":"{args[1]}"}}'),
            opts=pulumi.ResourceOptions(parent=self.proxy_secret)
        )

        # Create a secret for the ELT reader authentication (to be populated manually)
        self.proxy_elt_reader_secret = aws.secretsmanager.Secret(
            qualify_component_name('rds_proxy_elt_reader_secret', self.kwargs),
            name=f"{self.namespace}-rds-proxy-elt-reader-secret",
            tags=self.rds_tags,
            opts=pulumi.ResourceOptions(parent=self)
        )

        # Create IAM role for RDS Proxy
        assume_role_policy = aws.iam.get_policy_document(
            statements=[aws.iam.GetPolicyDocumentStatementArgs(
                actions=["sts:AssumeRole"],
                principals=[aws.iam.GetPolicyDocumentStatementPrincipalArgs(
                    type="Service",
                    identifiers=["rds.amazonaws.com"],
                )],
            )]
        )

        self.proxy_role = aws.iam.Role(
            qualify_component_name('rds_proxy_role', self.kwargs),
            name=f"{self.namespace}-rds-proxy-role",
            assume_role_policy=assume_role_policy.json,
            tags=self.rds_tags,
            opts=pulumi.ResourceOptions(parent=self)
        )

        # Create policy for the proxy role to access secrets
        self.proxy_policy = aws.iam.RolePolicy(
            qualify_component_name('rds_proxy_policy', self.kwargs),
            role=self.proxy_role.id,
            policy=Output.all(
                self.proxy_secret.arn,
                self.proxy_elt_reader_secret.arn
            ).apply(
                lambda arns: f'''{{
                    "Version": "2012-10-17",
                    "Statement": [
                        {{
                            "Effect": "Allow",
                            "Action": [
                                "secretsmanager:GetSecretValue"
                            ],
                            "Resource": [
                                "{arns[0]}",
                                "{arns[1]}"
                            ]
                        }}
                    ]
                }}'''
            ),
            opts=pulumi.ResourceOptions(parent=self.proxy_role)
        )

        # Collect all instances to depend on
        all_instances = [self.rds_serverless_cluster_instance] + self.reader_instances

        # Create the RDS Proxy
        proxy_args = {
            'name': f"{self.namespace}-rds-proxy",
            'engine_family': "POSTGRESQL",
            'auths': [
                aws.rds.ProxyAuthArgs(
                    auth_scheme="SECRETS",
                    iam_auth="DISABLED",
                    secret_arn=self.proxy_secret.arn,
                ),
                aws.rds.ProxyAuthArgs(
                    auth_scheme="SECRETS",
                    iam_auth="DISABLED",
                    secret_arn=self.proxy_elt_reader_secret.arn,
                )
            ],
            'role_arn': self.proxy_role.arn,
            'vpc_subnet_ids': vpc_subnet_ids,
            'require_tls': self.kwargs.get('require_tls', False),
            'tags': self.rds_tags,
        }

        # Add security groups if provided
        if vpc_security_group_ids:
            proxy_args['vpc_security_group_ids'] = vpc_security_group_ids

        self.rds_proxy = aws.rds.Proxy(
            qualify_component_name('rds_proxy', self.kwargs),
            **proxy_args,
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[
                    self.proxy_secret_version,
                    self.proxy_elt_reader_secret,
                    self.proxy_policy
                ] + all_instances
            )
        )

        # Create proxy target group
        self.proxy_default_target_group = aws.rds.ProxyDefaultTargetGroup(
            qualify_component_name('rds_proxy_target_group', self.kwargs),
            db_proxy_name=self.rds_proxy.name,
            connection_pool_config=aws.rds.ProxyDefaultTargetGroupConnectionPoolConfigArgs(
                max_connections_percent=100,
                max_idle_connections_percent=5,
                connection_borrow_timeout=120,
            ),
            opts=pulumi.ResourceOptions(parent=self.rds_proxy)
        )

        # Attach the cluster to the proxy
        self.proxy_target = aws.rds.ProxyTarget(
            qualify_component_name('rds_proxy_target', self.kwargs),
            db_proxy_name=self.rds_proxy.name,
            target_group_name=self.proxy_default_target_group.name,
            db_cluster_identifier=self.rds_serverless_cluster.cluster_identifier,
            opts=pulumi.ResourceOptions(parent=self.proxy_default_target_group)
        )

        # Create a read-only endpoint for the proxy if there are reader instances
        if self.reader_instances:
            self.proxy_readonly_endpoint = aws.rds.ProxyEndpoint(
                qualify_component_name('rds_proxy_readonly_endpoint', self.kwargs),
                db_proxy_name=self.rds_proxy.name,
                db_proxy_endpoint_name=f"{self.namespace}-readonly",
                vpc_subnet_ids=vpc_subnet_ids,
                target_role="READ_ONLY",
                tags=self.rds_tags,
                opts=pulumi.ResourceOptions(
                    parent=self.rds_proxy,
                    depends_on=[self.proxy_target]
                )
            )
        else:
            self.proxy_readonly_endpoint = None

    def setup_dynamo(self):
        for table_component in self.dynamo_tables:
            env_var_name = table_component._name.upper() + '_DYNAMO_TABLE_NAME'
            self.env_vars[env_var_name] = table_component.table.name

    def setup_storage(self):
        self.storage = StorageComponent(qualify_component_name("storage", self.kwargs),
                                        pulumi.ResourceOptions(parent=self, protect=True),
                                        **self.kwargs
                                        )
        self.env_vars.update(self.storage.s3_env_vars)

    def setup_dashboard(self, namespace):
        self.dashboard = DashboardComponent(qualify_component_name("dashboard", self.kwargs),
            namespace=self.namespace,
            web_container=self.web_container,
            ecs_cluster=self.ecs_cluster,
            rds_serverless_cluster_instance=self.rds_serverless_cluster_instance,
                                            opts=pulumi.ResourceOptions(parent=self, depends_on=self.ecs_cluster),
        )
