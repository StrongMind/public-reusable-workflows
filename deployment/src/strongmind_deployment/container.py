import json
import os
import re
import subprocess
from datetime import datetime, timezone, timedelta
from enum import Enum

import pulumi
import pulumi_aws as aws
import pulumi_awsx as awsx
from pulumi import Output
from pulumi_awsx.awsx import DefaultRoleWithPolicyArgs
from pulumi_cloudflare import Record

from strongmind_deployment import alb
from strongmind_deployment import datadog
from strongmind_deployment import edge_waf
from strongmind_deployment import operations
from strongmind_deployment.util import create_ecs_cluster, qualify_component_name
from strongmind_deployment.worker_autoscale import WorkerAutoscaleComponent
from strongmind_deployment.autotag import component_tags


class Ingress(str, Enum):
    """Values for ContainerComponent's `ingress` setting. Plain strings ("restricted") work too."""
    OPEN = "open"
    OPEN_AND_RESTRICTED = "open_and_restricted"
    RESTRICTED = "restricted"


def field_of(value, camel_name, snake_name):
    """A field of a container definition part given as a dict or as an awsx Args object."""
    if isinstance(value, dict):
        return value.get(camel_name, value.get(snake_name))
    return getattr(value, snake_name, None)


def value_from_of(secret):
    """valueFrom of a container secret given as a dict or as TaskDefinitionSecretArgs."""
    return field_of(secret, 'valueFrom', 'value_from')


def secret_arn_from_value_from(value_from):
    """The secret ARN in an ECS valueFrom, without its :<json-key>:<version-stage>:<version-id> suffix."""
    parts = (value_from or '').split(':')
    if len(parts) < 7 or parts[0] != 'arn' or parts[2] != 'secretsmanager' or parts[5] != 'secret':
        raise ValueError(f"scope_secret_access needs a full Secrets Manager ARN in each valueFrom, got {value_from!r}")
    if not re.search(r'-[A-Za-z0-9]{6}$', parts[6]):
        raise ValueError("scope_secret_access needs the full secret ARN, ending in the 6-character suffix "
                         f"Secrets Manager adds to the name (for example get_secret_output(...).arn), got {value_from!r}")
    return ':'.join(parts[:7])


class ContainerComponent(pulumi.ComponentResource):
    def __init__(self, name, opts=None, **kwargs):
        """
        Resource that produces a containerized application running on AWS Fargate.

        :param name: The _unique_ name of the resource.
        :param opts: A bag of optional settings that control this resource's behavior.
        :key namespace: A name to override the default naming of resources and DNS names.
        :key need_load_balancer: Whether to create a load balancer for the container. Defaults to True.
        :key container_image: The Docker image to use for the container. Required.
        :key container_port: The port to expose on the container. Defaults to 3000.
        :key env_vars: A dictionary of environment variables to pass to the Rails application.
        :key entry_point: The entry point for the container.
        :key command: The command to run when the container starts.
        :key cpu: The number of CPU units to reserve for the container. Defaults to 512.
        :key memory: The amount of memory (in MiB) to allow the web container to use. Defaults to 1028.
        :key secrets: A list of secrets to pass to the container. Each secret is a dictionary with the following keys:
        - name: The name of the secret.
        - value_from: The ARN of the secret.
        :key scope_secret_access: Whether the execution role may read only the Secrets Manager secrets named in
                                  `secrets` and in each sidecar's `secrets`, `repository_credentials` and
                                  `log_configuration` secret options, instead of every secret in the account.
                                  Each valueFrom must then be a full Secrets Manager ARN, optionally followed by
                                  `:<json-key>:<version-stage>:<version-id>`. Defaults to False.
        :key custom_health_check_path: The path to use for the health check. Defaults to `/up`.
        :key autoscale_threshold The amount of allowable TargetResponseTime before we scale.
        :key use_cloudfront: Whether to create a CloudFront distribution in front of the ALB. Defaults to False.
        :key scheduled_scaling: Whether to enable time-based scaling. Defaults to False.
        :key pre_scale_time: MST time to start peak hours (format: "HH:MM"). Required if scheduled_scaling is True.
        :key post_scale_time: MST time to end peak hours (format: "HH:MM"). Required if scheduled_scaling is True.
        :key peak_min_capacity: Minimum capacity during peak hours. Required if scheduled_scaling is True.
        :key desired_web_count: Minimum capacity during off-peak hours. Defaults to 1.
        :key additional_domain_aliases: Optional list of additional domain names to be included in the CloudFront distribution's 
                                      certificate and aliases. Each domain should be a full domain name 
                                      (e.g., ["enrollment.strongmind.com"]). These domains will be added to the certificate's 
                                      SAN and the CloudFront distribution's aliases.
        :key cross_account_assume_roles: A list of additional cross-account role ARNs that the container can assume. Defaults to [].
                                        Note: All containers automatically have access to assume the StrongmindStageAccessRole.
        :key cross_account_arn_role: The primary cross-account role ARN that the container can assume. Defaults to StrongmindStageAccessRole.
        :key port_mappings: Custom port mappings for the container. If provided, overrides automatic port mapping logic.
                           Should be a list of awsx.ecs.TaskDefinitionPortMappingArgs. Defaults to None.
        :key additional_port_mappings: Additional port mappings to supplement the automatic port mapping for container_port.
                                      Unlike port_mappings, this does NOT override the automatic behavior - it adds to it.
                                      Should be a list of awsx.ecs.TaskDefinitionPortMappingArgs. Defaults to [].
        :key sidecar_containers: Optional list of additional container definitions to run alongside the main container (e.g., Datadog agent, logging sidecars).
                                Each should be a TaskDefinitionContainerDefinitionArgs object. Defaults to [].
        :key datadog: Whether to run the Datadog agent sidecar and point the app's OpenTelemetry export at it.
                      The Datadog service name is the Pulumi project name. The OTel values assume the Ruby SDK;
                      non-Ruby services set their own OTEL_EXPORTER_OTLP_TIMEOUT in env_vars. Defaults to False.
        :key sidecars: Whether this task runs any sidecars, from sidecar_containers or from flags like datadog.
                       Set False for one-off tasks whose exit code must come from the app container. Defaults to True.
        :key use_nat_gateway: Whether to create a NAT Gateway so ECS tasks have a static outbound IP.
                             Tasks are placed in private subnets and all outbound traffic exits through
                             the NAT Gateway's Elastic IP. Useful when connecting to external services
                             that require IP whitelisting (e.g., Azure SQL). Defaults to False.
        :key nat_gateway_cidrs: Tuple of two CIDR blocks for private subnets when use_nat_gateway is True.
                               Must not overlap with existing subnets in the VPC.
                               Defaults to ("172.31.128.0/20", "172.31.144.0/20").
        :key waf_mode: off (default) | count | block. Attaches an AWS WAF web ACL to the app's
                       CloudFront distribution (or its ALB with waf_attach="alb"). Each waf_*
                       key may also come from Pulumi config. See edge_waf.py for every waf_* key.
        :key enable_execute_command: Whether ECS Exec is on for the service. Defaults to True.
        :key ingress: Inbound rules on the security group awsx creates for the service (an `Ingress` value or its
                      string). The group itself is kept
                      (same ID), only its inline ingress rules change. One of:
                      - "open" (default): all traffic from 0.0.0.0/0 and ::/0, as awsx creates it.
                      - "open_and_restricted": rollout step 1. Keeps the open rule and adds tcp container_port from
                        the load balancer's security group. Services without a load balancer stay open.
                      - "restricted": rollout step 2. Only tcp container_port from the load balancer's security
                        group; no inbound rules for services without a load balancer (workers, migrations).
                      Deploy "open_and_restricted" before "restricted": on an inline-rule change the AWS provider
                      revokes removed rules before it authorizes added ones, so a one-step change from "open" to
                      "restricted" leaves the group with no inbound rules for a moment.
                      Only container_port is opened; extra ports from port_mappings/additional_port_mappings are not.
                      Not supported with use_nat_gateway, which passes its own network configuration and so has no
                      awsx-created group. If the setting doesn't reach that group, the preview fails rather than
                      leaving the group open.
        """
        super().__init__('strongmind:global_build:commons:container', name, None, opts)
        stack = pulumi.get_stack()

        self.alb = None
        self.autoscaling_out_alarm = None
        self.log_metric_filters = []
        self.target_group = None
        self.load_balancer = None
        self.load_balancer_listener_redirect_http_to_https = None
        self.load_balancer_listener = None
        self.cert_validation_cert = None
        self.cert_validation_record = None
        self.cert = None
        self._security_group_name = None
        self.cname_record = None
        self.worker_autoscaling = None
        self.nat_eip = None
        self.nat_gateway = None
        self._private_subnet_ids = None
        self.ecs_cluster = kwargs.get('ecs_cluster')
        self.need_load_balancer = kwargs.get('need_load_balancer', True)
        self.container_image = kwargs.get('container_image')
        self.container_port = kwargs.get('container_port', 3000)
        self.cpu = kwargs.get('cpu', 2048)
        self.memory = kwargs.get("memory", 4096)
        self.entry_point = kwargs.get('entry_point')
        self.command = kwargs.get('command')
        self.env_vars = kwargs.get('env_vars', {})
        self.secrets = kwargs.get('secrets', [])
        self.scope_secret_access = kwargs.get('scope_secret_access', False)
        if self.scope_secret_access:
            # Read by both the task definition and the policy; an Output can be read twice, a coroutine cannot.
            self.secrets = Output.from_input(self.secrets).apply(lambda secrets: secrets or [])
        self.sidecars = kwargs.get('sidecars', True)
        self.sidecar_containers = kwargs.get('sidecar_containers', []) if self.sidecars else []
        self.kwargs = kwargs
        self.env_name = os.environ.get('ENVIRONMENT_NAME', 'stage')
        self.autoscaling_target = None
        self.autoscaling_out_policy = None
        self.autoscale_threshold = kwargs.get('autoscale_threshold', 5)
        self.desired_count = kwargs.get('desired_count', 1)
        self.max_capacity = 100
        self.min_capacity = kwargs.get('desired_web_count', 1)
        self.sns_topic_arn = kwargs.get('sns_topic_arn')
        self.binary_sns_topic_arn = os.environ.get('BINARY_SNS_TOPIC_ARN')
        self.strongmind_service_updates_topic_arn = os.environ.get('STRONGMIND_SERVICE_UPDATES_TOPIC_ARN')
        self.deployment_maximum_percent = kwargs.get('deployment_maximum_percent', 200)
        self.cloudfront_distribution = None
        self.edge_waf = None
        self.waf_settings = edge_waf.resolve_settings(kwargs)
        self.scheduled_scaling = kwargs.get('scheduled_scaling', False)
        self.pre_scale_time = kwargs.get('pre_scale_time')
        self.post_scale_time = kwargs.get('post_scale_time')
        self.peak_min_capacity = kwargs.get('peak_min_capacity')
        self.use_nat_gateway = kwargs.get('use_nat_gateway', False)
        self.stop_timeout = kwargs.get('stop_timeout')
        self.enable_execute_command = kwargs.get('enable_execute_command', True)
        ingress = kwargs.get('ingress', Ingress.OPEN)
        try:
            self.ingress = Ingress(ingress)
        except ValueError:
            raise ValueError(f"ingress must be one of {[mode.value for mode in Ingress]}, got {ingress!r}") from None
        if self.ingress != Ingress.OPEN and self.use_nat_gateway:
            raise ValueError("ingress other than 'open' is not supported with use_nat_gateway")

        project = pulumi.get_project()
        self.namespace = kwargs.get('namespace', f"{project}-{stack}")
        if name != 'container':
            self.namespace = f"{self.namespace}-{name}"

        path = subprocess.check_output(['git', 'rev-parse', '--show-toplevel']).decode('utf-8').strip()
        file_path = f"{path}/CODEOWNERS"
        with open(file_path, 'r') as file:
            owning_team = [line.strip().split('@')[-1] for line in file if '@' in line][-1].split('/')[1]

        self.tags = component_tags(project, self.env_name, owning_team)
        if self.sidecars and kwargs.get('datadog', False):
            self.add_datadog()
        self.ecs_cluster_arn = kwargs.get('ecs_cluster_arn')

        if not self.ecs_cluster:
            self.ecs_cluster = create_ecs_cluster(self, self.namespace, self.kwargs)

        self.ecs_cluster_arn = self.ecs_cluster.arn

        if self.need_load_balancer:
            self.setup_load_balancer(kwargs, project, self.namespace, stack)

        if self.use_nat_gateway:
            self.setup_nat_gateway(kwargs)

        log_name = 'log'
        if name != 'container':
            log_name = f'{name}-log'
        self.logs = aws.cloudwatch.LogGroup(
            qualify_component_name(log_name, self.kwargs),
            retention_in_days=365,
            name=f'/aws/ecs/{self.namespace}',
            tags=self.tags
        )
        
        # Create log groups for sidecar containers if they exist
        self.sidecar_log_groups = []
        self.sidecar_log_group_map = {}  # Map sidecar names to their log group names
        
        if self.sidecar_containers:
            for idx, sidecar in enumerate(self.sidecar_containers):
                # If sidecar has log configuration using awslogs, create a service-specific log group
                if (hasattr(sidecar, 'log_configuration') and 
                    sidecar.log_configuration and 
                    sidecar.log_configuration.log_driver == 'awslogs'):
                    
                    # Get the sidecar name
                    sidecar_name = sidecar.name if hasattr(sidecar, 'name') and sidecar.name else f'sidecar-{idx}'
                    # Generate service-specific log group name
                    log_group_name = f'/ecs/{self.namespace}-{sidecar_name}'
                    
                    # Only create if we haven't already created one with this name
                    if log_group_name not in self.sidecar_log_group_map:
                        sidecar_log = aws.cloudwatch.LogGroup(
                            qualify_component_name(f'{name}-{sidecar_name}-log', self.kwargs),
                            retention_in_days=365,
                            name=log_group_name,
                            tags=self.tags,
                            opts=pulumi.ResourceOptions(parent=self)
                        )
                        self.sidecar_log_groups.append(sidecar_log)
                        self.sidecar_log_group_map[sidecar_name] = log_group_name
        self.log_metric_filter_definitions = kwargs.get('log_metric_filters', [])
        for log_metric_filter in self.log_metric_filter_definitions:
            self.log_metric_filters.append(
                aws.cloudwatch.LogMetricFilter(
                    log_metric_filter["metric_transformation"]["name"],
                    name=self.namespace + "-" + log_metric_filter["metric_transformation"]["name"],
                    log_group_name=self.logs.name,
                    pattern=log_metric_filter["pattern"],
                    metric_transformation=aws.cloudwatch.LogMetricFilterMetricTransformationArgs(
                        name=self.namespace + "-" + log_metric_filter["metric_transformation"]["name"],
                        value=log_metric_filter["metric_transformation"]["value"],
                        namespace=log_metric_filter["metric_transformation"]["namespace"],
                        unit="Count"
                    )
                )
            )

        port_mappings = kwargs.get('port_mappings', None)
        additional_port_mappings = kwargs.get('additional_port_mappings', [])
        
        if port_mappings is None:
            # Use automatic port mapping for container_port
            if self.target_group is not None:
                port_mappings = [awsx.ecs.TaskDefinitionPortMappingArgs(
                    container_port=self.container_port,
                    host_port=self.container_port,
                    target_group=self.target_group,
                )]
            else:
                port_mappings = []
            
            # Add any additional port mappings
            if additional_port_mappings:
                port_mappings = port_mappings + additional_port_mappings

        self.execution_role = aws.iam.Role(
            f"{self.namespace}-execution-role",
            name=f"{self.namespace}-execution-role",
            assume_role_policy=json.dumps(
                {
                    "Version": "2008-10-17",
                    "Statement": [
                        {
                            "Sid": "",
                            "Effect": "Allow",
                            "Principal": {"Service": "ecs-tasks.amazonaws.com"},
                            "Action": "sts:AssumeRole",
                        }
                    ],
                }
            ),
            tags=self.tags,
            opts=pulumi.ResourceOptions(parent=self),
        )
        execution_policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Action": [
                        "ecs:*",
                        "ecr:GetAuthorizationToken",
                        "ecr:BatchCheckLayerAvailability",
                        "ecr:GetDownloadUrlForLayer",
                        "ecr:BatchGetImage",
                        "ecr:GetRepositoryPolicy",
                        "ecr:DescribeRepositories",
                        "ecr:ListImages",
                        "ecr:DescribeImages",
                        "ecr:InitiateLayerUpload",
                        "ecr:UploadLayerPart",
                        "ecr:CompleteLayerUpload",
                        "ecr:PutImage",
                        "logs:CreateLogStream",
                        "logs:PutLogEvents",
                        "secretsmanager:GetSecretValue",
                    ],
                    "Effect": "Allow",
                    "Resource": "*",
                }
            ],
        }
        self.execution_policy = aws.iam.RolePolicy(
            f"{self.namespace}-execution-policy",
            name=f"{self.namespace}-execution-policy",
            role=self.execution_role.id,
            policy=(self._scoped_execution_policy(execution_policy) if self.scope_secret_access
                    else json.dumps(execution_policy)),
            opts=pulumi.ResourceOptions(parent=self),
        )
        self.task_role = aws.iam.Role(
            f"{self.namespace}-task-role",
            name=f"{self.namespace}-task-role",
            assume_role_policy=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Sid": "",
                            "Effect": "Allow",
                            "Principal": {
                                "Service": "ecs-tasks.amazonaws.com"
                            },
                            "Action": "sts:AssumeRole"
                        }
                    ]
                }
            ),
            tags=self.tags,
            opts=pulumi.ResourceOptions(parent=self),
        )
        self.task_policy = aws.iam.RolePolicy(
            f"{self.namespace}-task-policy",
            name=f"{self.namespace}-task-policy",
            role=self.task_role.id,
            policy=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": self._build_task_policy_statements(),
                }
            ),
            opts=pulumi.ResourceOptions(parent=self),
        )

        self.s3_policy = aws.iam.Policy(
            f"{self.namespace}-s3-policy",
            name=f"{self.namespace}-s3Policy",
            policy=json.dumps({
                "Version": "2012-10-17",
                "Statement": [{
                    "Effect": "Allow",
                    "Action": [
                        "s3:GetObject",
                        "s3:PutObject",
                        "s3:DeleteObject"
                    ],
                    "Resource": "*"
                }]
            }),
            tags=self.tags
        )

        self.s3_policy_attachement = aws.iam.RolePolicyAttachment(
            f"{self.namespace}-s3PolicyAttachment",
            role=self.task_role.id,
            policy_arn=self.s3_policy.arn,
        )

        # Build primary container definition
        primary_container = awsx.ecs.TaskDefinitionContainerDefinitionArgs(
            name=self.namespace,
            log_configuration=awsx.ecs.TaskDefinitionLogConfigurationArgs(
                log_driver="awslogs",
                options={
                    "awslogs-group": self.logs.name,
                    "awslogs-region": "us-west-2",
                    "awslogs-stream-prefix": "container",
                },
            ),
            image=self.container_image,
            cpu=self.cpu,
            memory=self.memory,
            entry_point=self.entry_point,
            command=self.command,
            essential=True,
            port_mappings=port_mappings,
            secrets=self.secrets,
            environment=[{"name": k, "value": v} for k, v in self.env_vars.items()],
            stop_timeout=self.stop_timeout,
        )

        # Build task definition args - use 'containers' (plural) if we have sidecars, else 'container' (singular)
        task_def_kwargs = {
            "execution_role": DefaultRoleWithPolicyArgs(role_arn=self.execution_role.arn),
            "task_role": DefaultRoleWithPolicyArgs(role_arn=self.task_role.arn),
            "skip_destroy": True,
            "family": self.namespace,
        }
        
        # If we have sidecar containers, use 'containers' (plural), otherwise 'container' (singular)
        if self.sidecar_containers:
            # Combine primary container with sidecars into a dictionary
            all_containers = {primary_container.name: primary_container}
            
            for idx, sidecar in enumerate(self.sidecar_containers):
                sidecar_name = sidecar.name if hasattr(sidecar, 'name') and sidecar.name else f'sidecar-{idx}'
                
                # If we created a log group for this sidecar, update its log configuration
                if sidecar_name in self.sidecar_log_group_map:
                    log_group_name = self.sidecar_log_group_map[sidecar_name]
                    
                    # Get existing options or create new ones
                    existing_options = {}
                    if hasattr(sidecar, 'log_configuration') and sidecar.log_configuration:
                        if hasattr(sidecar.log_configuration, 'options') and sidecar.log_configuration.options:
                            existing_options = dict(sidecar.log_configuration.options) if isinstance(sidecar.log_configuration.options, dict) else {}
                    
                    # Set the service-specific log group name
                    existing_options['awslogs-group'] = log_group_name
                    
                    # Create updated sidecar with new log configuration
                    updated_sidecar = awsx.ecs.TaskDefinitionContainerDefinitionArgs(
                        name=sidecar.name,
                        image=sidecar.image,
                        cpu=sidecar.cpu,
                        memory=sidecar.memory,
                        essential=sidecar.essential if hasattr(sidecar, 'essential') else None,
                        environment=sidecar.environment if hasattr(sidecar, 'environment') else None,
                        secrets=sidecar.secrets if hasattr(sidecar, 'secrets') else None,
                        log_configuration=awsx.ecs.TaskDefinitionLogConfigurationArgs(
                            log_driver='awslogs',
                            options=existing_options
                        ),
                        entry_point=sidecar.entry_point if hasattr(sidecar, 'entry_point') else None,
                        command=sidecar.command if hasattr(sidecar, 'command') else None,
                        port_mappings=sidecar.port_mappings if hasattr(sidecar, 'port_mappings') else None,
                    )
                    all_containers[sidecar.name] = updated_sidecar
                else:
                    # Use sidecar as-is
                    all_containers[sidecar.name] = sidecar
                    
            task_def_kwargs["containers"] = all_containers
        else:
            task_def_kwargs["container"] = primary_container
            
        self.task_definition_args = awsx.ecs.FargateServiceTaskDefinitionArgs(**task_def_kwargs)
        service_name = 'service'
        if name != 'container':
            service_name = f'{name}-service'
        
        # Build dependencies list including sidecar log groups
        service_dependencies = [self.logs] + self.sidecar_log_groups
        if self.scope_secret_access:
            service_dependencies.append(self.execution_policy)
        fargate_service_name = qualify_component_name(f'{service_name}', self.kwargs)
        fargate_service_opts = dict(parent=self, ignore_changes=["desired_count"], depends_on=service_dependencies)
        self.fargate_service_transforms = []
        if self.ingress != Ingress.OPEN:
            self.fargate_service_transforms.append(self._security_group_ingress_transform(fargate_service_name))
            fargate_service_opts['transforms'] = self.fargate_service_transforms

        fargate_service_kwargs = dict(
            name=self.namespace,
            desired_count=self.desired_count,
            cluster=self.ecs_cluster_arn,
            continue_before_steady_state=True,
            health_check_grace_period_seconds=600 if self.need_load_balancer else None,
            propagate_tags="SERVICE",
            enable_execute_command=self.enable_execute_command,
            task_definition_args=self.task_definition_args,
            deployment_maximum_percent=self.deployment_maximum_percent,
            tags=self.tags,
            opts=pulumi.ResourceOptions(**fargate_service_opts),
        )

        if self._private_subnet_ids:
            fargate_service_kwargs['network_configuration'] = aws.ecs.ServiceNetworkConfigurationArgs(
                subnets=self._private_subnet_ids,
                assign_public_ip=False,
            )
        else:
            fargate_service_kwargs['assign_public_ip'] = True

        self.fargate_service = awsx.ecs.FargateService(
            fargate_service_name,
            **fargate_service_kwargs,
        )
        if self.fargate_service_transforms:
            # awsx registers its children before the service's URN resolves, so by then the
            # transform has run. Fail the preview rather than leave the group open silently.
            self.fargate_service.urn.apply(self._check_security_group_rewritten)

        if self.kwargs.get('autoscale'):
            self.autoscaling()
        if self.kwargs.get('worker_autoscale'):
            self.worker_autoscaling = WorkerAutoscaleComponent(qualify_component_name("worker-autoscale", self.kwargs),
                                                               fargate_service=self.fargate_service,
                                                               opts=pulumi.ResourceOptions(
                                                                   parent=self,
                                                                   depends_on=[self.fargate_service]
                                                               ),
                                                               **self.kwargs)

        self.register_outputs({})

    def _security_group_ingress_transform(self, fargate_service_name):
        """Rewrite the inline ingress of the security group awsx 1.x creates for the service.

        awsx names that group "<service name>-sg" and makes it a child of the FargateService, so a
        transform on the service reaches it and the group keeps its URN and ID.
        Properties arrive in wire (camelCase) form.
        """
        group_name = f"{fargate_service_name}-sg"
        self.security_group_rewritten = False

        def transform(args: pulumi.ResourceTransformArgs):
            if args.type_ != 'aws:ec2/securityGroup:SecurityGroup' or args.name != group_name:
                return None
            self.security_group_rewritten = True
            ingress = self._load_balancer_ingress()
            if self.ingress == Ingress.OPEN_AND_RESTRICTED:
                ingress = list(args.props.get('ingress') or []) + ingress
            opts = args.opts
            if self.need_load_balancer:
                # Returned props lose their dependencies, so restore the one on the LB group
                # (delete/replace ordering).
                opts = pulumi.ResourceOptions.merge(opts, pulumi.ResourceOptions(depends_on=[self.alb.security_group]))
            return pulumi.ResourceTransformResult(props={**args.props, 'ingress': ingress}, opts=opts)

        transform.group_name = group_name
        return transform

    def _check_security_group_rewritten(self, fargate_service_urn):
        if not self.security_group_rewritten:
            raise RuntimeError(
                f"ingress={self.ingress.value!r} did not reach the security group awsx creates for "
                f"{fargate_service_urn}; the group would stay open to 0.0.0.0/0 and ::/0.")

    def _load_balancer_ingress(self):
        if not self.need_load_balancer:
            return []
        return [{
            'description': 'From the load balancer',
            'protocol': 'tcp',
            'fromPort': self.container_port,
            'toPort': self.container_port,
            'securityGroups': [self.alb.security_group.id],
        }]

    def _scoped_execution_policy(self, execution_policy):
        """The execution policy with GetSecretValue limited to the secrets this task's containers name."""
        value_froms = [Output.from_input(self.secrets or [])]
        for sidecar in self.sidecar_containers:
            value_froms.append(Output.from_input(getattr(sidecar, 'secrets', None) or []))
            value_froms.append(Output.from_input(getattr(sidecar, 'repository_credentials', None))
                               .apply(lambda credentials: [{'valueFrom': field_of(credentials, 'credentialsParameter',
                                                                                  'credentials_parameter')}]
                                      if credentials else []))
            value_froms.append(Output.from_input(getattr(sidecar, 'log_configuration', None))
                               .apply(lambda log_config: (field_of(log_config, 'secretOptions', 'secret_options')
                                                          if log_config else None) or []))

        def build(secret_lists):
            secret_arns = sorted({secret_arn_from_value_from(value_from_of(secret))
                                  for secrets in secret_lists for secret in (secrets or [])})
            statement = {**execution_policy["Statement"][0]}
            statement["Action"] = [action for action in statement["Action"]
                                   if action != "secretsmanager:GetSecretValue"]
            statements = [statement]
            if secret_arns:
                statements.append({
                    "Action": "secretsmanager:GetSecretValue",
                    "Effect": "Allow",
                    "Resource": secret_arns,
                })
            return json.dumps({**execution_policy, "Statement": statements})

        return Output.all(*value_froms).apply(build)

    def add_datadog(self):
        if any(getattr(sidecar, 'name', None) == datadog.AGENT_CONTAINER_NAME for sidecar in self.sidecar_containers):
            raise ValueError("datadog=True adds its own datadog-agent sidecar; remove the one in sidecar_containers")
        health_check_path = self.kwargs.get('custom_health_check_path', '/up')
        otel_env_vars = datadog.otel_env_vars(self.tags['app'], self.env_name, self.container_image, health_check_path)
        self.env_vars = {**otel_env_vars, **self.env_vars}
        self.sidecar_containers = [*self.sidecar_containers, datadog.agent_sidecar(self.env_name)]

    def _validate_time_format(self, time_str):
        """Validate time string is in HH:MM format."""
        try:
            hour, minute = map(int, time_str.split(":"))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError
            return True
        except ValueError:
            raise ValueError("pre_scale_time must be in 'HH:MM' format (24-hour)")

    def _validate_scheduled_scaling(self):
        if not self.scheduled_scaling:
            return

        if not all([self.pre_scale_time, self.post_scale_time, self.peak_min_capacity]):
            raise ValueError("pre_scale_time, post_scale_time, and peak_min_capacity must be provided when scheduled_scaling is enabled")

        self._validate_time_format(self.pre_scale_time)
        self._validate_time_format(self.post_scale_time)
        self._validate_time_window(self.pre_scale_time, self.post_scale_time)

    def _validate_time_window(self, start_time, end_time):
        start_hour, start_minute = map(int, start_time.split(":"))
        end_hour, end_minute = map(int, end_time.split(":"))
        start_minutes = start_hour * 60 + start_minute
        end_minutes = end_hour * 60 + end_minute
        if end_minutes <= start_minutes:
            raise ValueError("post_scale_time must be after pre_scale_time")

    def _create_scheduled_scaling(self):
        if not self.scheduled_scaling or self.env_name != 'prod':
            return

        self._validate_scheduled_scaling()
        
        start_hour, start_minute = self.pre_scale_time.split(":")
        self.peak_scale_up = aws.appautoscaling.ScheduledAction(
            qualify_component_name("pre_scale_action", self.kwargs),
            name=f"{self.namespace}-pre-scale-action",
            service_namespace=self.autoscaling_target.service_namespace,
            resource_id=self.autoscaling_target.resource_id,
            scalable_dimension=self.autoscaling_target.scalable_dimension,
            schedule=f"cron(0 {start_minute} {start_hour} ? * MON-FRI)", 
            timezone="Etc/GMT+7",  # MST is UTC-7, which is Etc/GMT+7 in IANA format
            scalable_target_action=aws.appautoscaling.ScheduledActionScalableTargetActionArgs(
                min_capacity=self.peak_min_capacity,
                max_capacity=self.max_capacity
            ),
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[self.autoscaling_target]
            )
        )

        end_hour, end_minute = self.post_scale_time.split(":")
        self.peak_scale_down = aws.appautoscaling.ScheduledAction(
            qualify_component_name("post_scale_action", self.kwargs),
            name=f"{self.namespace}-post-scale-action",
            service_namespace=self.autoscaling_target.service_namespace,
            resource_id=self.autoscaling_target.resource_id,
            scalable_dimension=self.autoscaling_target.scalable_dimension,
            schedule=f"cron(0 {end_minute} {end_hour} ? * MON-FRI)", 
            timezone="Etc/GMT+7",  # MST is UTC-7, which is Etc/GMT+7 in IANA format
            scalable_target_action=aws.appautoscaling.ScheduledActionScalableTargetActionArgs(
                min_capacity=self.min_capacity,
                max_capacity=self.max_capacity
            ),
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[self.autoscaling_target, self.peak_scale_up]
            )
        )

    def autoscaling(self):

        fargate_service_id = self.fargate_service.service.id.apply(lambda x: x.split(":")[-1])

        self.autoscaling_target = aws.appautoscaling.Target(
            qualify_component_name("autoscaling_target", self.kwargs),
            max_capacity=self.max_capacity,
            min_capacity=self.min_capacity,
            resource_id=fargate_service_id,
            scalable_dimension="ecs:service:DesiredCount",
            service_namespace="ecs",
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[self.fargate_service]
            ),
        )
        self.autoscaling_out_policy = aws.appautoscaling.Policy(
            qualify_component_name("autoscaling_out_policy", self.kwargs),
            name=f"{self.namespace}-autoscaling-out-policy",
            policy_type="StepScaling",
            resource_id=self.autoscaling_target.resource_id,
            scalable_dimension=self.autoscaling_target.scalable_dimension,
            service_namespace=self.autoscaling_target.service_namespace,
            step_scaling_policy_configuration=aws.appautoscaling.PolicyStepScalingPolicyConfigurationArgs(
                adjustment_type="ChangeInCapacity",
                cooldown=15,
                metric_aggregation_type="Maximum",
                step_adjustments=[
                    aws.appautoscaling.PolicyStepScalingPolicyConfigurationStepAdjustmentArgs(
                        metric_interval_upper_bound="10",
                        metric_interval_lower_bound="0",
                        scaling_adjustment=1,
                    ),
                    aws.appautoscaling.PolicyStepScalingPolicyConfigurationStepAdjustmentArgs(
                        metric_interval_lower_bound="10",
                        scaling_adjustment=3,
                    )
                ],
            ),
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[self.fargate_service]
            )
        )
        target_group_dimension = self.target_group.arn.apply(
            lambda arn: arn.split(":")[-1]
        )
        load_balancer_arn = self.load_balancer.arn.apply(
            lambda arn: arn.split("/", 1)[1]
        )
        self.autoscaling_out_alarm = aws.cloudwatch.MetricAlarm(
            qualify_component_name("autoscaling_alarm", self.kwargs),
            name=f"{self.namespace}-auto-scaling-out-alarm",
            comparison_operator="GreaterThanOrEqualToThreshold",
            actions_enabled=True,
            alarm_actions=[self.autoscaling_out_policy.arn],
            metric_name="TargetResponseTime",
            namespace="AWS/ApplicationELB",
            extended_statistic="p95",
            dimensions={
                "TargetGroup": target_group_dimension,
                "LoadBalancer": load_balancer_arn,
            },
            period=60,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            threshold=self.autoscale_threshold,
            treat_missing_data="missing",
            tags=self.tags,
            opts=pulumi.ResourceOptions(
                parent=self,
                ignore_changes=["Threshold"],
                depends_on=[self.fargate_service]
            )
        )

        self.autoscaling_in_policy = aws.appautoscaling.Policy(
            qualify_component_name("autoscaling_in_policy", self.kwargs),
            name=f"{self.namespace}-autoscaling-in-policy",
            policy_type="StepScaling",
            resource_id=self.autoscaling_target.resource_id,
            scalable_dimension=self.autoscaling_target.scalable_dimension,
            service_namespace=self.autoscaling_target.service_namespace,
            step_scaling_policy_configuration=aws.appautoscaling.PolicyStepScalingPolicyConfigurationArgs(
                adjustment_type="ChangeInCapacity",
                cooldown=300,
                metric_aggregation_type="Maximum",
                step_adjustments=[
                    aws.appautoscaling.PolicyStepScalingPolicyConfigurationStepAdjustmentArgs(
                        metric_interval_upper_bound="0",
                        scaling_adjustment=-1,
                    )
                ],
            ),
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[self.fargate_service]
            )
        )

        self.autoscaling_in_alarm = aws.cloudwatch.MetricAlarm(
            qualify_component_name("autoscaling_in_alarm", self.kwargs),
            name=f"{self.namespace}-auto-scaling-in-alarm",
            comparison_operator="LessThanThreshold",
            actions_enabled=True,
            alarm_actions=[self.autoscaling_in_policy.arn],
            evaluation_periods=5,
            datapoints_to_alarm=1,
            threshold=self.autoscale_threshold,
            treat_missing_data="missing",
            metric_name="TargetResponseTime",
            namespace="AWS/ApplicationELB",
            extended_statistic="p95",
            dimensions={
                "TargetGroup": target_group_dimension,
                "LoadBalancer": load_balancer_arn,
            },
            period=60,
            tags=self.tags,
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[self.fargate_service]
            )
        )

        self.running_tasks_alarm = aws.cloudwatch.MetricAlarm(
            qualify_component_name("running_tasks_alarm", self.kwargs),
            name=f"{self.namespace}-running-tasks-alarm",
            comparison_operator="GreaterThanOrEqualToThreshold",
            evaluation_periods=1,
            metric_name="RunningTaskCount",
            namespace="ECS/ContainerInsights",
            dimensions={
                "ClusterName": self.ecs_cluster.name.apply(lambda name: name),
                "ServiceName": self.namespace
            },
            period=60,
            statistic="Maximum",
            threshold=100,
            alarm_actions=[self.sns_topic_arn, self.binary_sns_topic_arn],
            ok_actions=[self.sns_topic_arn, self.binary_sns_topic_arn],
            alarm_description="Alarm when ECS service running tasks are at Max of 100",
            tags=self.tags
        )
        pulumi.log.info(f"SCHEDULED SCALING: {self.scheduled_scaling}")
        if self.scheduled_scaling:
            self._validate_scheduled_scaling()
            self._create_scheduled_scaling()

    def setup_load_balancer(self, kwargs, project, namespace, stack):
        self.certificate(project, stack)

        default_vpc = awsx.ec2.DefaultVpc(qualify_component_name("default_vpc", self.kwargs))
        health_check_path = kwargs.get('custom_health_check_path', '/up')

        self.target_group = aws.lb.TargetGroup(
            qualify_component_name("target_group", self.kwargs, truncate=True),
            name=f"{namespace}-tg"[:32],
            port=self.container_port,
            protocol="HTTP",
            target_type="ip",
            vpc_id=default_vpc.vpc_id,
            health_check=aws.lb.TargetGroupHealthCheckArgs(
                enabled=True,
                path=health_check_path,
                port=str(self.container_port),
                protocol="HTTP",
                matcher="200",
                interval=30,
                timeout=5,
                healthy_threshold=2,
                unhealthy_threshold=2,
            ),
        )
        alb_args = alb.AlbArgs(
            vpc_id=default_vpc.vpc_id,
            subnets=default_vpc.public_subnet_ids,
            placement=alb.AlbPlacement.EXTERNAL,
            certificate_arn=self.cert.arn,
            tags=self.tags,
            namespace=self.kwargs.get('namespace', None)
        )
        self.alb = alb.Alb(qualify_component_name("loadbalancer", self.kwargs), alb_args, **self.kwargs)
        self.load_balancer = self.alb.alb
        self.load_balancer_listener = self.alb.https_listener
        self.load_balancer_listener_redirect_http_to_https = self.alb.redirect_listener

        self.listener_rule = aws.lb.ListenerRule(
            qualify_component_name("service_listener_rule", self.kwargs),
            listener_arn=self.alb.https_listener.arn,
            priority=1000,
            actions=[
                aws.lb.ListenerRuleActionArgs(
                    type="forward", target_group_arn=self.target_group.arn
                )
            ],
            conditions=[
                aws.lb.ListenerRuleConditionArgs(
                    path_pattern=aws.lb.ListenerRuleConditionPathPatternArgs(
                        values=["/*"]
                    )
                )
            ],
        )

        load_balancer_dimension = self.load_balancer.arn.apply(
            lambda arn: arn.split("/")[-1]
        )
        target_group_dimension = self.target_group.arn.apply(
            lambda arn: arn.split("/")[-1]
        )
        target_group_name = self.target_group.name.apply(
            lambda name: name.split("/")[-1]
        )
        load_balancer_name = self.load_balancer.name.apply(
            lambda name: name.split("/")[-1]
        )

        self.unhealthy_host_metric_alarm = pulumi.Output.all(load_balancer_dimension, target_group_dimension,
                                                             load_balancer_name, target_group_name).apply(lambda args:
                                                                                                          aws.cloudwatch.MetricAlarm(
                                                                                                              qualify_component_name(
                                                                                                                  "unhealthy_host_metric_alarm",
                                                                                                                  self.kwargs),
                                                                                                              name=f"{namespace}-unhealthy-host-metric-alarm",
                                                                                                              actions_enabled=True,
                                                                                                              ok_actions=[
                                                                                                                  self.sns_topic_arn,
                                                                                                                  self.strongmind_service_updates_topic_arn],
                                                                                                              alarm_actions=[
                                                                                                                  self.sns_topic_arn,
                                                                                                                  self.strongmind_service_updates_topic_arn],
                                                                                                              insufficient_data_actions=[],
                                                                                                              evaluation_periods=1,
                                                                                                              datapoints_to_alarm=1,
                                                                                                              threshold=0.25,
                                                                                                              comparison_operator="GreaterThanThreshold",
                                                                                                              treat_missing_data="notBreaching",
                                                                                                              tags=self.tags,
                                                                                                              metric_queries=[
                                                                                                                  aws.cloudwatch.MetricAlarmMetricQueryArgs(
                                                                                                                      id="e1",
                                                                                                                      label="UnhealthyHostRatio",
                                                                                                                      return_data=True,
                                                                                                                      expression="IF(desired_tasks >= 5, IF(desired_tasks > 0, unhealthy_hosts / desired_tasks, 0), IF(unhealthy_hosts >= 2, 1, 0))"
                                                                                                                  ),
                                                                                                                  aws.cloudwatch.MetricAlarmMetricQueryArgs(
                                                                                                                      id="unhealthy_hosts",
                                                                                                                      return_data=False,
                                                                                                                      metric=aws.cloudwatch.MetricAlarmMetricQueryMetricArgs(
                                                                                                                          namespace="AWS/ApplicationELB",
                                                                                                                          metric_name="UnHealthyHostCount",
                                                                                                                          dimensions={
                                                                                                                              "TargetGroup": f"targetgroup/{args[3]}/{args[1]}",
                                                                                                                              "LoadBalancer": f"app/{args[2]}/{args[0]}"
                                                                                                                          },
                                                                                                                          period=60,
                                                                                                                          stat="Maximum"
                                                                                                                      )
                                                                                                                  ),
                                                                                                                  aws.cloudwatch.MetricAlarmMetricQueryArgs(
                                                                                                                      id="desired_tasks",
                                                                                                                      return_data=False,
                                                                                                                      metric=aws.cloudwatch.MetricAlarmMetricQueryMetricArgs(
                                                                                                                          namespace="ECS/ContainerInsights",
                                                                                                                          metric_name="DesiredTaskCount",
                                                                                                                          dimensions={
                                                                                                                              "ClusterName": self.ecs_cluster.name,
                                                                                                                              "ServiceName": self.namespace
                                                                                                                          },
                                                                                                                          period=60,
                                                                                                                          stat="Maximum"
                                                                                                                      )
                                                                                                                  )
                                                                                                              ]
                                                                                                          )
                                                                                                          )

        self.setup_waf(project, stack, kwargs)
        if kwargs.get('use_cloudfront', True):
            self.setup_cloudfront(project, stack)

    def setup_waf(self, project, stack, kwargs):
        """Create the ALB-attached ACL here; the CloudFront one is made in setup_cloudfront."""
        settings = self.waf_settings
        if settings["mode"] == "off":
            return
        if settings["attach"] == "cloudfront" and not kwargs.get('use_cloudfront', True):
            raise ValueError("waf_mode needs CloudFront, or waf_attach='alb' for an app without it")
        # Behind CloudFront the regional ACL sees edge IPs, not clients, so IP reputation, the
        # allowlist and the rate rule would match the wrong address. cname=False leaves the
        # app's DNS on the ALB, so its callers reach it directly.
        if settings["attach"] == "alb" and kwargs.get('use_cloudfront', True) and kwargs.get('cname', True):
            raise ValueError("waf_attach='alb' behind CloudFront sees edge IPs, not clients; "
                             "use waf_attach='cloudfront', or cname=False if callers reach the ALB directly")
        if settings["attach"] == "alb":
            self.edge_waf = edge_waf.EdgeWaf(
                qualify_component_name("alb-waf", self.kwargs),
                namespace=self._waf_namespace(project, stack),
                settings=settings,
                tags=self.tags,
                load_balancer_arn=self.load_balancer.arn,
                opts=pulumi.ResourceOptions(parent=self),
            )

    def _waf_namespace(self, project, stack):
        return self.kwargs.get('namespace', project if stack == "prod" else f"{stack}-{project}")

    def setup_nat_gateway(self, kwargs):
        """Create a NAT Gateway so ECS tasks get a static outbound IP.

        Places tasks in private subnets that route outbound traffic through
        a NAT Gateway with an Elastic IP. The ALB (in public subnets) can
        still reach the tasks because they share the same VPC.
        """
        cidrs = kwargs.get('nat_gateway_cidrs', ("172.31.128.0/20", "172.31.144.0/20"))

        default_vpc = aws.ec2.get_vpc(default=True)
        azs = aws.get_availability_zones(state="available")

        public_subnets = aws.ec2.get_subnets(
            filters=[
                aws.ec2.GetSubnetsFilterArgs(name="vpc-id", values=[default_vpc.id]),
                aws.ec2.GetSubnetsFilterArgs(name="default-for-az", values=["true"]),
            ],
        )

        self.nat_eip = aws.ec2.Eip(
            qualify_component_name("nat-eip", self.kwargs),
            tags={**self.tags, "Name": f"{self.namespace}-nat-eip"},
        )

        self.nat_gateway = aws.ec2.NatGateway(
            qualify_component_name("nat-gw", self.kwargs),
            subnet_id=public_subnets.ids[0],
            allocation_id=self.nat_eip.id,
            tags={**self.tags, "Name": f"{self.namespace}-nat-gw"},
        )

        private_subnet_a = aws.ec2.Subnet(
            qualify_component_name("private-subnet-a", self.kwargs),
            vpc_id=default_vpc.id,
            cidr_block=cidrs[0],
            availability_zone=azs.names[0],
            tags={**self.tags, "Name": f"{self.namespace}-private-a"},
        )

        private_subnet_b = aws.ec2.Subnet(
            qualify_component_name("private-subnet-b", self.kwargs),
            vpc_id=default_vpc.id,
            cidr_block=cidrs[1],
            availability_zone=azs.names[1],
            tags={**self.tags, "Name": f"{self.namespace}-private-b"},
        )

        private_rt = aws.ec2.RouteTable(
            qualify_component_name("private-rt", self.kwargs),
            vpc_id=default_vpc.id,
            routes=[aws.ec2.RouteTableRouteArgs(
                cidr_block="0.0.0.0/0",
                nat_gateway_id=self.nat_gateway.id,
            )],
            tags={**self.tags, "Name": f"{self.namespace}-private-rt"},
        )

        aws.ec2.RouteTableAssociation(
            qualify_component_name("private-rt-assoc-a", self.kwargs),
            subnet_id=private_subnet_a.id,
            route_table_id=private_rt.id,
        )

        aws.ec2.RouteTableAssociation(
            qualify_component_name("private-rt-assoc-b", self.kwargs),
            subnet_id=private_subnet_b.id,
            route_table_id=private_rt.id,
        )

        self._private_subnet_ids = [private_subnet_a.id, private_subnet_b.id]

    def setup_cloudfront(self, project, stack):
        """Set up CloudFront distribution in front of the ALB"""
        if stack != "prod":
            name = f"{stack}-{project}"
            cdn_bucket = "strongmind-cdn-stage"
        else:
            name = project
            cdn_bucket = "strongmind-cdn-prod"

        name = self.kwargs.get('namespace', name)
        domain = 'strongmind.com'
        full_name = f"{name}.{domain}"

        aws_east_1 = aws.Provider(qualify_component_name("aws-east-1", self.kwargs), region="us-east-1")

        # Get additional domain aliases
        additional_domains = self.kwargs.get('additional_domain_aliases', [])

        self.cloudfront_cert = aws.acm.Certificate(
            qualify_component_name("cloudfront-cert", self.kwargs),
            domain_name=full_name,
            subject_alternative_names=additional_domains if additional_domains else None,
            validation_method="DNS",
            tags=self.tags,
            opts=pulumi.ResourceOptions(
                provider=aws_east_1,
            )
        )

        domain_validation_options = self.cloudfront_cert.domain_validation_options
        zone_id = self.kwargs.get('zone_id', 'b4b7fec0d0aacbd55c5a259d1e64fff5')

        def remove_trailing_period(value):
            return re.sub("\\.$", "", value)

        # Create validation records for all domains
        def create_validation_records(validation_options):
            records = []
            for i, option in enumerate(validation_options):
                # Keep original resource name for primary domain to maintain existing resources
                if option['domain_name'] == full_name:
                    record_name = "cert_validation_record"
                else:
                    # Only create new records for additional domains
                    record_name = f"cert_validation_record_{option['domain_name'].replace('.', '_')}"

                records.append(Record(
                    qualify_component_name(record_name, self.kwargs),
                    name=option['resource_record_name'],
                    type=option['resource_record_type'],
                    zone_id=zone_id,
                    content=remove_trailing_period(option['resource_record_value']),
                    ttl=1,
                    opts=pulumi.ResourceOptions(
                        parent=self,
                        depends_on=[self.cloudfront_cert]
                    )
                ))
            return records

        self.cloudfront_cert_validation_records = domain_validation_options.apply(create_validation_records)

        # Ensure certificate validation completes before creating distribution
        self.cloudfront_cert_validation = aws.acm.CertificateValidation(
            qualify_component_name("cert_validation", self.kwargs),
            certificate_arn=self.cloudfront_cert.arn,
            validation_record_fqdns=self.cloudfront_cert_validation_records.apply(
                lambda records: [record.name for record in records]
            ),
            opts=pulumi.ResourceOptions(
                provider=aws_east_1,
                parent=self,
                depends_on=self.cloudfront_cert_validation_records
            )
        )

        cache_policy = aws.cloudfront.get_cache_policy(name="UseOriginCacheControlHeaders-QueryStrings")
        error_page_policy = aws.cloudfront.get_cache_policy(name="Managed-CachingOptimized")
        origin_request_policy = aws.cloudfront.get_origin_request_policy(name="Managed-AllViewer")
        response_header_policy = aws.cloudfront.get_response_headers_policy("5cc3b908-e619-4b99-88e5-2cf7f45965bd")

        # Include all domains in CloudFront aliases
        aliases = [full_name] + additional_domains

        web_acl_id = None
        if self.waf_settings["mode"] != "off" and self.waf_settings["attach"] == "cloudfront":
            self.edge_waf = edge_waf.EdgeWaf(
                qualify_component_name("edge-waf", self.kwargs),
                namespace=self._waf_namespace(project, stack),
                settings=self.waf_settings,
                tags=self.tags,
                provider=aws_east_1,
                opts=pulumi.ResourceOptions(parent=self),
            )
            web_acl_id = self.edge_waf.web_acl.arn

        self.cloudfront_distribution = aws.cloudfront.Distribution(
            qualify_component_name("cloudfront", self.kwargs),
            enabled=True,
            origins=[
                aws.cloudfront.DistributionOriginArgs(
                    domain_name=self.load_balancer.dns_name,
                    origin_id=self.load_balancer.dns_name,
                    custom_origin_config=aws.cloudfront.DistributionOriginCustomOriginConfigArgs(
                        http_port=80,
                        https_port=443,
                        origin_protocol_policy="https-only",
                        origin_ssl_protocols=["TLSv1.2"],
                    ),
                ),
                aws.cloudfront.DistributionOriginArgs(
                    domain_name=f"{cdn_bucket}.s3.us-west-2.amazonaws.com",
                    origin_id=f"{cdn_bucket}.s3.us-west-2.amazonaws.com",
                )
            ],
            default_root_object="",
            aliases=aliases,
            viewer_certificate=aws.cloudfront.DistributionViewerCertificateArgs(
                acm_certificate_arn=self.cloudfront_cert.arn,
                ssl_support_method="sni-only",
                minimum_protocol_version="TLSv1.2_2021",
            ),
            opts=pulumi.ResourceOptions(
                depends_on=[self.cloudfront_cert_validation, self.cloudfront_cert]  # Ensure CloudFront waits for certificate creation and validation
            ),
            ordered_cache_behaviors=[
                aws.cloudfront.DistributionOrderedCacheBehaviorArgs(
                    path_pattern="/504.html",
                    target_origin_id=f"{cdn_bucket}.s3.us-west-2.amazonaws.com",
                    viewer_protocol_policy="allow-all",
                    allowed_methods=["GET", "HEAD"],
                    cached_methods=["GET", "HEAD"],
                    cache_policy_id=error_page_policy.id,
                    response_headers_policy_id=response_header_policy.id,
                    compress=True,
                )
            ],
            default_cache_behavior=aws.cloudfront.DistributionDefaultCacheBehaviorArgs(
                target_origin_id=self.load_balancer.dns_name,
                viewer_protocol_policy="redirect-to-https",
                allowed_methods=["GET", "HEAD", "OPTIONS", "PUT", "PATCH", "POST", "DELETE"],
                cached_methods=["GET", "HEAD"],
                cache_policy_id=cache_policy.id,
                origin_request_policy_id=origin_request_policy.id,
                compress=True,
            ),
            custom_error_responses=[
                aws.cloudfront.DistributionCustomErrorResponseArgs(
                    error_code=504,
                    response_code=504,
                    response_page_path="/504.html",
                    error_caching_min_ttl=10
                )
            ],
            restrictions=aws.cloudfront.DistributionRestrictionsArgs(
                geo_restriction=aws.cloudfront.DistributionRestrictionsGeoRestrictionArgs(
                    restriction_type="none"
                )
            ),
            web_acl_id=web_acl_id,
            tags=self.tags,
        )

        dns_target = self.cloudfront_distribution.domain_name
        if self.kwargs.get('cname', True):
            # Create CNAME records for all domains
            def create_cname_records(distribution_domain_name):
                records = [
                    Record(
                        qualify_component_name('cname_record', self.kwargs),  # Use original name for primary domain
                        name=name,
                        type='CNAME',
                        zone_id=zone_id,
                        content=distribution_domain_name,
                        ttl=1,
                        opts=pulumi.ResourceOptions(parent=self, depends_on=[self.cloudfront_distribution])
                    )
                ]
                
                # Add records for additional domains
                for domain in additional_domains:
                    domain_prefix = domain.split('.')[0]
                    records.append(Record(
                        qualify_component_name(f'cname_record_{domain_prefix}', self.kwargs),
                        name=domain_prefix,
                        type='CNAME',
                        zone_id=zone_id,
                        content=distribution_domain_name,
                        ttl=1,
                        opts=pulumi.ResourceOptions(parent=self, depends_on=[self.cloudfront_distribution])
                    ))
                
                # Export CNAME validation information
                for record in records:
                    pulumi.export(
                        f"cname_validation_{record.name}",
                        pulumi.Output.all(record.name, record.content).apply(
                            lambda args: f"CNAME Record: {args[0]}.strongmind.com -> {args[1]}"
                        )
                    )
                
                return records

            self.cname_records = dns_target.apply(create_cname_records)

            # Export CloudFront distribution information
            if self.kwargs.get('use_cloudfront', True):
                pulumi.export("cloudfront_domain", self.cloudfront_distribution.domain_name)
                if additional_domains:
                    pulumi.export("cloudfront_aliases", pulumi.Output.format("Additional aliases: {}", ", ".join(additional_domains)))

            pulumi.export("url", Output.concat("https://", full_name))

    def certificate(self, name, stack):
        if stack != "prod":
            name = f"{stack}-{name}"
        name = self.kwargs.get('namespace', name)
        domain = 'strongmind.com'
        full_name = f"{name}.{domain}"
        self.cert = aws.acm.Certificate(
            qualify_component_name("cert", self.kwargs),
            domain_name=full_name,
            validation_method="DNS",
            tags=self.tags,
            opts=pulumi.ResourceOptions(parent=self),
        )

    def _build_task_policy_statements(self):
        """Build the task policy statements, including cross-account role assumption."""
        base_statement = {
            "Action": [
                "bedrock:InvokeModel",
                "bedrock:InvokeModelWithResponseStream",
                "bedrock:ListFoundationModels",
                "bedrock:ListInferenceProfiles",
                "ecs:UpdateTaskProtection",
                "ssmmessages:CreateControlChannel",
                "ssmmessages:CreateDataChannel",
                "ssmmessages:OpenControlChannel",
                "ssmmessages:OpenDataChannel",
                "cloudwatch:*",
                "logs:CreateLogStream",
                "logs:PutLogEvents",
                "s3:GetObject",
                "s3:PutObject*",
                "s3:DeleteObject",
                "s3:ListBucket",
                "ses:SendEmail",
                "ses:SendRawEmail",
            ],
            "Effect": "Allow",
            "Resource": "*",
        }

        statements = [base_statement]

        # Include primary cross-account role assumption if provided
        cross_account_role_arn = self.kwargs.get('cross_account_arn_role')
        if cross_account_role_arn:
            cross_account_role_statement = {
                "Effect": "Allow",
                "Action": "sts:AssumeRole",
                "Resource": cross_account_role_arn
            }
            statements.append(cross_account_role_statement)
        
        # Add additional cross-account role assumptions if specified
        cross_account_roles = self.kwargs.get('cross_account_assume_roles', [])
        if cross_account_roles:
            statements.append({
                "Effect": "Allow",
                "Action": "sts:AssumeRole",
                "Resource": cross_account_roles
            })
        
        return statements
