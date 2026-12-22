import json
import os

import boto3
import pulumi.runtime
import pulumi_awsx as awsx
import pytest
from moto import mock_aws
from pytest_describe import behaves_like

from strongmind_deployment import operations
from tests.a_pulumi_containerized_app import a_pulumi_containerized_app
from tests.shared import assert_output_equals, assert_outputs_equal


@behaves_like(a_pulumi_containerized_app)
def describe_container():
    def describe_a_container_component():
        def describe_with_no_memory_or_cpu_passed_to_kwargs():
            @pytest.fixture
            def component_kwargs(component_kwargs):
                component_kwargs.pop('memory')
                component_kwargs.pop('cpu')
                return component_kwargs

            @pulumi.runtime.test
            def it_defaults_cpu_and_memory(sut):
                def check_task_definition(args):
                    task_definition_dict = args[0]
                    container = task_definition_dict["container"]
                    assert container["memory"] == 4096
                    assert container["cpu"] == 2048

                return pulumi.Output.all(sut.fargate_service.task_definition_args).apply(check_task_definition)

        @pulumi.runtime.test
        def it_creates_an_ecs_cluster(sut):
            assert sut.ecs_cluster

        @pulumi.runtime.test
        def it_sets_the_cluster_name(sut, stack, app_name):
            def check_cluster_name(args):
                cluster_name = args[0]
                assert cluster_name == f"{app_name}-{stack}"

            return pulumi.Output.all(sut.ecs_cluster.name).apply(check_cluster_name)

        @pulumi.runtime.test
        def it_has_environment_variables(sut, app_name, env_vars):
            assert sut.env_vars == env_vars

        @pulumi.runtime.test
        def it_has_an_execution_role(sut):
            assert sut.execution_role

        @pulumi.runtime.test
        def it_has_a_task_role_named(sut, stack, app_name):
            return assert_output_equals(sut.task_role.name, f"{app_name}-{stack}-task-role")

        @pulumi.runtime.test
        def it_has_an_execution_role_named(sut, stack, app_name):
            return assert_output_equals(sut.execution_role.name, f"{app_name}-{stack}-execution-role")

        @pulumi.runtime.test
        def it_has_a_task_role_with_access_to_ecs(sut):
            return assert_output_equals(sut.task_role.assume_role_policy, json.dumps({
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
            }))

        @pulumi.runtime.test
        def it_has_a_task_policy_named(sut, stack, app_name):
            return assert_output_equals(sut.task_policy.name, f"{app_name}-{stack}-task-policy")

        @pulumi.runtime.test
        def it_has_task_policy_attached_to_task_role(sut):
            return assert_outputs_equal(sut.task_policy.role, sut.task_role.id)

        @pulumi.runtime.test
        def it_has_execution_policy_attached_to_execution_role(sut):
            return assert_outputs_equal(sut.execution_policy.role, sut.execution_role.id)

        @pulumi.runtime.test
        def it_has_an_execution_policy_named(sut, stack, app_name):
            return assert_output_equals(sut.execution_policy.name, f"{app_name}-{stack}-execution-policy")

        @pulumi.runtime.test
        def it_has_a_task_policy_with_ssmmessages_access(sut):
            return assert_output_equals(sut.task_policy.policy, json.dumps({
                    "Version": "2012-10-17",
                    "Statement": [
                        {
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
                    ],
                }))

        @pulumi.runtime.test
        def it_includes_cross_account_role_when_provided(component_kwargs):
            component_kwargs["cross_account_arn_role"] = "arn:aws:iam::123456789012:role/TestRole"
            import strongmind_deployment.container
            sut = strongmind_deployment.container.ContainerComponent("container", **component_kwargs)
            
            return assert_output_equals(sut.task_policy.policy, json.dumps({
                "Version": "2012-10-17",
                "Statement": [
                    {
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
                    },
                    {
                        "Effect": "Allow",
                        "Action": "sts:AssumeRole",
                        "Resource": "arn:aws:iam::123456789012:role/TestRole"
                    }
                ],
            }))

        @pulumi.runtime.test
        def it_creates_an_s3_policy(sut):

            @pulumi.runtime.test
            def it_has_an_s3_policy_named(sut, stack, app_name):
                return assert_output_equals(sut.s3_policy.name, f"{app_name}-{stack}-s3-policy")

            @pulumi.runtime.test
            def it_has_an_s3_policy_with_storage_access(sut):
                return assert_output_equals(sut.s3_policy.policy, json.dumps({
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
                tags=tags
                )

            @pulumi.runtime.test
            def test_s3_policy_attachment():
                def check_s3_policy_attachment(args):
                    sut, expected_role, expected_policy_arn = args
                    assert_output_equals(sut.s3_policy_attachment.role, expected_role)
                    assert_output_equals(sut.s3_policy_attachment.policy_arn, expected_policy_arn)

                return pulumi.Output.all(sut, sut.task_role.id, sut.s3_policy.arn).apply(check_s3_policy_attachment)

        @pulumi.runtime.test
        def it_enables_enable_execute_command(sut):
            return assert_output_equals(sut.fargate_service.enable_execute_command, True)

        def describe_with_execute_command_disabled():
            @pytest.fixture
            def component_kwargs(component_kwargs):
                component_kwargs['enable_execute_command'] = False
                return component_kwargs

            @pulumi.runtime.test
            def it_disables_enable_execute_command(sut):
                return assert_output_equals(sut.fargate_service.enable_execute_command, False)

        def describe_ingress():
            @pytest.fixture(autouse=True)
            def _transforms(mock_engine_accepts_transforms):
                pass

            _awsx_open_rule = {
                'fromPort': 0, 'toPort': 0, 'protocol': '-1',
                'cidrBlocks': ['0.0.0.0/0'], 'ipv6CidrBlocks': ['::/0'],
            }
            _awsx_egress_rule = {
                'fromPort': 0, 'toPort': 65535, 'protocol': 'tcp',
                'cidrBlocks': ['0.0.0.0/0'], 'ipv6CidrBlocks': ['::/0'],
            }

            def _awsx_group_args(sut, type_='aws:ec2/securityGroup:SecurityGroup', name=None):
                return pulumi.ResourceTransformArgs(
                    custom=True,
                    type_=type_,
                    name=name or f"{sut.fargate_service._name}-sg",
                    props={'vpcId': 'vpc-default', 'ingress': [_awsx_open_rule], 'egress': [_awsx_egress_rule]},
                    opts=pulumi.ResourceOptions(),
                )

            def _transform_of(sut):
                [transform] = sut.fargate_service_transforms
                return transform

            def _load_balancer_rule(sut, container_port):
                return {
                    'description': 'From the load balancer',
                    'protocol': 'tcp',
                    'fromPort': container_port,
                    'toPort': container_port,
                    'securityGroups': [sut.alb.security_group.id],
                }

            def describe_by_default():
                @pulumi.runtime.test
                def it_adds_no_transform(sut):
                    assert sut.fargate_service_transforms == []

            def describe_open():
                @pytest.fixture
                def component_kwargs(component_kwargs):
                    component_kwargs['ingress'] = 'open'
                    return component_kwargs

                @pulumi.runtime.test
                def it_adds_no_transform(sut):
                    assert sut.fargate_service_transforms == []

            def describe_open_and_restricted():
                @pytest.fixture
                def component_kwargs(component_kwargs):
                    component_kwargs['ingress'] = 'open_and_restricted'
                    return component_kwargs

                @pulumi.runtime.test
                def it_keeps_the_open_rule_and_adds_the_load_balancer_rule(sut, container_port):
                    result = _transform_of(sut)(_awsx_group_args(sut))
                    assert result.props['ingress'] == [_awsx_open_rule, _load_balancer_rule(sut, container_port)]

                @pulumi.runtime.test
                def it_leaves_the_rest_of_the_group_alone(sut):
                    result = _transform_of(sut)(_awsx_group_args(sut))
                    assert result.props['egress'] == [_awsx_egress_rule]
                    assert result.props['vpcId'] == 'vpc-default'

                def describe_with_no_load_balancer():
                    @pytest.fixture
                    def component_kwargs(component_kwargs):
                        component_kwargs['need_load_balancer'] = False
                        return component_kwargs

                    @pulumi.runtime.test
                    def it_keeps_only_the_open_rule(sut):
                        result = _transform_of(sut)(_awsx_group_args(sut))
                        assert result.props['ingress'] == [_awsx_open_rule]

            def describe_restricted():
                @pytest.fixture
                def component_kwargs(component_kwargs):
                    component_kwargs['ingress'] = 'restricted'
                    return component_kwargs

                @pulumi.runtime.test
                def it_allows_only_the_load_balancer_on_the_container_port(sut, container_port):
                    result = _transform_of(sut)(_awsx_group_args(sut))
                    assert result.props['ingress'] == [_load_balancer_rule(sut, container_port)]

                @pulumi.runtime.test
                def it_records_that_the_awsx_group_was_rewritten(sut):
                    def check(_):
                        assert sut.security_group_rewritten

                    return sut.fargate_service.urn.apply(check)

                def describe_when_the_transform_never_reaches_the_group():
                    @pytest.fixture
                    def awsx_creates_its_security_group():
                        return False

                    def it_fails_instead_of_leaving_the_group_open(component_kwargs):
                        import strongmind_deployment.container

                        def build():
                            strongmind_deployment.container.ContainerComponent("container", **component_kwargs)

                        with pytest.raises(RuntimeError, match='did not reach the security group'):
                            pulumi.runtime.test(build)()

                @pulumi.runtime.test
                def it_depends_on_the_load_balancer_group(sut):
                    result = _transform_of(sut)(_awsx_group_args(sut))
                    assert sut.alb.security_group in result.opts.depends_on

                @pulumi.runtime.test
                def it_leaves_the_rest_of_the_group_alone(sut):
                    result = _transform_of(sut)(_awsx_group_args(sut))
                    assert result.props['egress'] == [_awsx_egress_rule]
                    assert result.props['vpcId'] == 'vpc-default'

                @pulumi.runtime.test
                def it_ignores_other_resource_types(sut):
                    assert _transform_of(sut)(_awsx_group_args(sut, type_='aws:ecs/service:Service')) is None

                @pulumi.runtime.test
                def it_ignores_other_security_groups(sut):
                    assert _transform_of(sut)(_awsx_group_args(sut, name='some-other-sg')) is None

                def describe_with_no_load_balancer():
                    @pytest.fixture
                    def component_kwargs(component_kwargs):
                        component_kwargs['need_load_balancer'] = False
                        return component_kwargs

                    @pulumi.runtime.test
                    def it_removes_all_inbound_rules(sut):
                        result = _transform_of(sut)(_awsx_group_args(sut))
                        assert result.props['ingress'] == []

                def describe_with_a_nat_gateway():
                    @pytest.fixture
                    def component_kwargs(component_kwargs):
                        component_kwargs['use_nat_gateway'] = True
                        return component_kwargs

                    def it_raises(component_kwargs):
                        import strongmind_deployment.container
                        with pytest.raises(ValueError, match='use_nat_gateway'):
                            strongmind_deployment.container.ContainerComponent("container", **component_kwargs)

            def describe_unknown_value():
                @pytest.fixture
                def component_kwargs(component_kwargs):
                    component_kwargs['ingress'] = 'closed'
                    return component_kwargs

                def it_raises(component_kwargs):
                    import strongmind_deployment.container
                    with pytest.raises(ValueError, match='ingress must be one of'):
                        strongmind_deployment.container.ContainerComponent("container", **component_kwargs)

        @pulumi.runtime.test
        def its_execution_role_has_an_arn(sut):
            return assert_output_equals(sut.execution_role.arn,
                                        "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy")

        @pulumi.runtime.test
        def it_has_no_autoscaling_target(sut):
            assert not sut.autoscaling_target

        def describe_with_no_load_balancer():
            @pytest.fixture
            def sut(component_kwargs):
                component_kwargs["need_load_balancer"] = False
                import strongmind_deployment.container
                return strongmind_deployment.container.ContainerComponent("container",
                                                                          **component_kwargs
                                                                          )

            @pulumi.runtime.test
            def test_it_does_not_create_a_load_balancer(sut):
                assert not sut.load_balancer

            @pulumi.runtime.test
            def it_has_no_grace_period(sut):
                return assert_output_equals(sut.fargate_service.health_check_grace_period_seconds, None)

        def describe_load_balancer():
            @pulumi.runtime.test
            def it_creates_a_load_balancer(sut):
                assert sut.load_balancer

            @pulumi.runtime.test
            def it_sets_the_load_balancer_name(sut, stack, app_name):
                assert sut.load_balancer._name == f"{app_name}-{stack}"

            @pulumi.runtime.test
            def it_sets_the_access_log_bucket(sut, stack, app_name):
                expected = {
                    "bucket": "loadbalancer-logs-None",
                    "enabled": True,
                    "prefix": f"{app_name}-{stack}",
                }

                def compare(value):
                    try:
                        assert str(value) == str(expected)
                    except AssertionError:
                        print(f"Expected: {expected}")
                        print(f"Actual: {value}")
                        raise

                return sut.load_balancer.access_logs.apply(compare)

            def describe_target_group():
                @pulumi.runtime.test
                def it_sets_the_target_group_port(sut, container_port):
                    return assert_output_equals(sut.target_group.port, container_port)

                @pulumi.runtime.test
                def it_sets_the_target_group_target_type(sut):
                    return assert_output_equals(sut.target_group.target_type, "ip")

                @pulumi.runtime.test
                def it_sets_the_target_group_health_check_enabled(sut):
                    return assert_output_equals(sut.target_group.health_check.enabled, True)

                @pulumi.runtime.test
                def it_sets_the_target_group_health_check_healthy_threshold(sut):
                    return assert_output_equals(sut.target_group.health_check.healthy_threshold, 2)

                @pulumi.runtime.test
                def it_sets_the_target_group_health_check_unhealthy_threshold(sut):
                    return assert_output_equals(sut.target_group.health_check.unhealthy_threshold, 2)

                @pulumi.runtime.test
                def it_sets_the_target_group_health_check_interval(sut):
                    return assert_output_equals(sut.target_group.health_check.interval, 30)

                @pulumi.runtime.test
                def it_sets_the_target_group_health_check_matcher_to_200(sut):
                    return assert_output_equals(sut.target_group.health_check.matcher, "200")

                @pulumi.runtime.test
                def it_sets_the_target_group_health_check_path_to_up(sut):
                    return assert_output_equals(sut.target_group.health_check.path, "/up")

                @pulumi.runtime.test
                def it_sets_the_target_group_health_check_protocol(sut):
                    return assert_output_equals(sut.target_group.health_check.protocol, "HTTP")

                @pulumi.runtime.test
                def it_sets_the_target_group_health_check_timeout(sut):
                    return assert_output_equals(sut.target_group.health_check.timeout, 5)

            def describe_the_load_balancer_listener_for_https():
                @pytest.fixture
                def listener(sut):
                    return sut.load_balancer_listener

                @pytest.fixture
                def listener_rule(sut):
                    return sut.listener_rule

                @pulumi.runtime.test
                def it_has_load_balancer_listener_for_https(listener):
                    assert listener

                @pulumi.runtime.test
                def it_sets_the_load_balancer_arn(listener, sut):
                    return assert_outputs_equal(listener.load_balancer_arn, sut.load_balancer.arn)

                @pulumi.runtime.test
                def it_sets_the_certificate_arn(listener, sut):
                    return assert_outputs_equal(listener.certificate_arn, sut.cert.arn)

                @pulumi.runtime.test
                def it_sets_the_port(listener):
                    return assert_output_equals(listener.port, 443)

                @pulumi.runtime.test
                def it_sets_the_protocol(listener):
                    return assert_output_equals(listener.protocol, "HTTPS")

                @pulumi.runtime.test
                def it_has_a_listener_rule_connected_to_the_listener(listener_rule, listener):
                    return assert_outputs_equal(listener_rule.listener_arn, listener.arn)

                @pulumi.runtime.test
                def it_forwards_to_the_target_group_with_a_rule(listener_rule, sut):
                    return assert_outputs_equal(listener_rule.actions[0].target_group_arn, sut.target_group.arn)

                @pulumi.runtime.test
                def it_forwards(listener_rule):
                    return assert_output_equals(listener_rule.actions[0].type, "forward")

                @pulumi.runtime.test
                def it_defaults_to_fixed_response(listener):
                    return assert_output_equals(listener.default_actions[0].type, "fixed-response")

                @pulumi.runtime.test
                def it_defaults_to_404(listener):
                    return assert_output_equals(listener.default_actions[0].fixed_response.status_code, "404")

                @pulumi.runtime.test
                def it_defaults_to_text_plain(listener):
                    return assert_output_equals(listener.default_actions[0].fixed_response.content_type, "text/plain")

                @pulumi.runtime.test
                def it_defaults_to_path_not_found(listener):
                    return assert_output_equals(listener.default_actions[0].fixed_response.message_body, "Path Not Found")

            def describe_the_load_balancer_listener_for_http():
                @pytest.fixture
                def listener(sut):
                    return sut.load_balancer_listener_redirect_http_to_https

                @pulumi.runtime.test
                def it_has_load_balancer_listener_for_http(listener):
                    assert listener

                @pulumi.runtime.test
                def it_sets_the_load_balancer_arn(listener, sut):
                    return assert_outputs_equal(listener.load_balancer_arn, sut.load_balancer.arn)

                @pulumi.runtime.test
                def it_sets_the_port(listener):
                    return assert_output_equals(listener.port, 80)

                @pulumi.runtime.test
                def it_sets_the_protocol(listener):
                    return assert_output_equals(listener.protocol, "HTTP")

                @pytest.fixture
                def redirect_action(listener):
                    return listener.default_actions[0]

                @pulumi.runtime.test
                def it_redirects_to_443(redirect_action):
                    return assert_output_equals(redirect_action.redirect.port, "443")

                @pulumi.runtime.test
                def it_redirects_to_https(redirect_action):
                    return assert_output_equals(redirect_action.redirect.protocol, "HTTPS")

                @pulumi.runtime.test
                def it_redirects_with_301(redirect_action):
                    return assert_output_equals(redirect_action.redirect.status_code, "HTTP_301")

                @pulumi.runtime.test
                def it_redirects(redirect_action):
                    return assert_output_equals(redirect_action.type, "redirect")

            def describe_security_group_rules():
                @pytest.fixture
                def tls_ingress(sut):
                    return sut.alb.tls_ingress

                @pytest.fixture
                def http_ingress(sut):
                    return sut.alb.http_ingress

                @pulumi.runtime.test
                def it_allows_tls_ingress_from_anywhere(tls_ingress):
                    return assert_output_equals(tls_ingress.cidr_blocks, ["0.0.0.0/0"])

                @pulumi.runtime.test
                def it_allows_tls_ingress_on_port_443(tls_ingress):
                    return assert_output_equals(tls_ingress.from_port, 443)

                @pulumi.runtime.test
                def it_allows_http_ingress_from_anywhere(http_ingress):
                    return assert_output_equals(http_ingress.cidr_blocks, ["0.0.0.0/0"])

                @pulumi.runtime.test
                def it_allows_http_ingress_on_port_80(http_ingress):
                    return assert_output_equals(http_ingress.from_port, 80)

                @pulumi.runtime.test
                def it_allows_tls_ingress_from_sg(tls_ingress, sut):
                    return assert_outputs_equal(tls_ingress.security_group_id, sut.alb.security_group.id)

                @pulumi.runtime.test
                def it_allows_http_ingress_from_sg(http_ingress, sut):
                    return assert_outputs_equal(http_ingress.security_group_id, sut.alb.security_group.id)

                @pulumi.runtime.test
                def it_uses_tcp_for_tls_ingress(tls_ingress):
                    return assert_output_equals(tls_ingress.protocol, "tcp")

                @pulumi.runtime.test
                def it_uses_tcp_for_http_ingress(http_ingress):
                    return assert_output_equals(http_ingress.protocol, "tcp")

                @pulumi.runtime.test
                def it_uses_ingress_type_for_tls_ingress(tls_ingress):
                    return assert_output_equals(tls_ingress.type, "ingress")

                @pulumi.runtime.test
                def it_uses_ingress_type_for_http_ingress(http_ingress):
                    return assert_output_equals(http_ingress.type, "ingress")


        @pulumi.runtime.test
        def describe_the_fargate_service():
            @pulumi.runtime.test
            def it_creates_a_fargate_service(sut):
                assert sut.fargate_service

            @pulumi.runtime.test
            def it_propagate_tags(sut):
                return assert_output_equals(sut.fargate_service.propagate_tags, "SERVICE")

            @pulumi.runtime.test
            def it_has_a_ten_minute_grace_period(sut):
                return assert_output_equals(sut.fargate_service.health_check_grace_period_seconds, 600)

            @pulumi.runtime.test
            def it_has_the_cluster(sut):
                # arn is None at design time so this test doesn't really work
                def check_cluster(args):
                    service_cluster, cluster = args
                    assert service_cluster == cluster

                return pulumi.Output.all(sut.fargate_service.cluster,
                                          sut.ecs_cluster.arn).apply(check_cluster)

            @pulumi.runtime.test
            def it_has_task_definition(sut, container_port, cpu, memory, entry_point, command, stack, app_name,
                                       secrets):
                def check_task_definition(args):
                    task_definition_dict = args[0]
                    container = task_definition_dict["container"]
                    assert container["cpu"] == cpu
                    assert container["memory"] == memory
                    assert container["essential"]
                    assert container["secrets"] == secrets
                    assert container["entryPoint"] == entry_point
                    assert container["command"] == command
                    assert container["portMappings"][0]["containerPort"] == container_port
                    assert container["portMappings"][0]["hostPort"] == container_port
                    assert container["logConfiguration"]["logDriver"] == "awslogs"
                    assert container["logConfiguration"]["options"]["awslogs-group"] == f"/aws/ecs/{app_name}-{stack}"
                    assert container["logConfiguration"]["options"]["awslogs-region"] == "us-west-2"
                    assert container["logConfiguration"]["options"]["awslogs-stream-prefix"] == "container"

                return pulumi.Output.all(sut.fargate_service.task_definition_args).apply(check_task_definition)

            @pulumi.runtime.test
            def it_sends_env_vars_to_the_task_definition(sut, env_vars):
                def check_env_vars(args):
                    task_definition_dict = args[0]
                    env_var_key_value_pair_array = []
                    for var in env_vars:
                        env_var_key_value_pair_array.append({
                            "name": var,
                            "value": env_vars[var]
                        })
                    assert task_definition_dict["container"]["environment"] == env_var_key_value_pair_array

                return pulumi.Output.all(sut.fargate_service.task_definition_args).apply(check_env_vars)

            @pulumi.runtime.test
            def it_sets_the_image(sut, container_image):
                def check_image_tag(args):
                    task_definition_container_image = args[0]
                    assert task_definition_container_image == container_image

                return pulumi.Output.all(sut.fargate_service.task_definition_args["container"]["image"]).apply(
                    check_image_tag)

            @pulumi.runtime.test
            def it_sets_the_execution_role(sut):
                return assert_outputs_equal(sut.fargate_service.task_definition_args["executionRole"]["roleArn"], sut.execution_role.arn)

            @pulumi.runtime.test
            def it_sets_the_task_role(sut):
                return assert_outputs_equal(sut.fargate_service.task_definition_args["taskRole"]["roleArn"], sut.task_role.arn)

            @pulumi.runtime.test
            def it_sets_the_deployment_maximum_percent_to_200(sut):
                return assert_output_equals(sut.fargate_service.deployment_maximum_percent, 200)

            def describe_with_additional_port_mappings():
                @pytest.fixture
                def additional_target_group():
                    import pulumi_aws as aws
                    return aws.lb.TargetGroup(
                        "additional-tg",
                        name="additional-tg",
                        port=8001,
                        protocol="HTTP",
                        target_type="ip",
                    )

                @pytest.fixture
                def additional_port_mappings(additional_target_group):
                    return [
                        awsx.ecs.TaskDefinitionPortMappingArgs(
                            container_port=8001,
                            host_port=8001,
                            target_group=additional_target_group,
                        ),
                    ]

                @pytest.fixture
                def component_kwargs(component_kwargs, additional_port_mappings):
                    component_kwargs["additional_port_mappings"] = additional_port_mappings
                    return component_kwargs

                @pulumi.runtime.test
                def it_includes_the_main_container_port_mapping(sut, container_port):
                    def check_port_mappings(args):
                        task_definition_dict = args[0]
                        container = task_definition_dict["container"]
                        port_mappings = container["portMappings"]
                        
                        # Should have at least one port mapping (the main one)
                        assert len(port_mappings) >= 1
                        
                        # First port mapping should be for the main container_port
                        assert port_mappings[0]["containerPort"] == container_port
                        assert port_mappings[0]["hostPort"] == container_port

                    return pulumi.Output.all(sut.fargate_service.task_definition_args).apply(check_port_mappings)

                @pulumi.runtime.test
                def it_includes_additional_port_mappings(sut):
                    def check_additional_port_mappings(args):
                        task_definition_dict = args[0]
                        container = task_definition_dict["container"]
                        port_mappings = container["portMappings"]
                        
                        # Should have 2 port mappings: main (8000) + additional (8001)
                        assert len(port_mappings) == 2
                        
                        # Second port mapping should be for port 8001
                        assert port_mappings[1]["containerPort"] == 8001
                        assert port_mappings[1]["hostPort"] == 8001

                    return pulumi.Output.all(sut.fargate_service.task_definition_args).apply(check_additional_port_mappings)

                @pulumi.runtime.test
                def it_does_not_override_automatic_port_mapping(sut, container_port):
                    """Verifies that additional_port_mappings supplements rather than replaces automatic mapping"""
                    def check_both_mappings_exist(args):
                        task_definition_dict = args[0]
                        container = task_definition_dict["container"]
                        port_mappings = container["portMappings"]
                        
                        # Extract all container ports
                        container_ports = [pm["containerPort"] for pm in port_mappings]
                        
                        # Both the automatic port and additional port should be present
                        assert container_port in container_ports, "Automatic port mapping was overridden"
                        assert 8001 in container_ports, "Additional port mapping not added"

                    return pulumi.Output.all(sut.fargate_service.task_definition_args).apply(check_both_mappings_exist)

            def describe_desired_count():
                @pytest.fixture
                def desired_count():
                    import random
                    return random.randint(10, 100)

                @pytest.fixture
                def component_kwargs(component_kwargs, desired_count):
                    component_kwargs["desired_count"] = desired_count
                    return component_kwargs

                @pulumi.runtime.test
                def it_sets_the_desired_count(sut, desired_count):
                    return assert_output_equals(sut.fargate_service.desired_count, desired_count)

        def describe_with_custom_health_check_path():
            @pytest.fixture
            def custom_health_check_path(faker):
                return f"/{faker.word()}"

            @pytest.fixture
            def component_kwargs(component_kwargs, custom_health_check_path):
                component_kwargs["custom_health_check_path"] = custom_health_check_path
                return component_kwargs

            @pulumi.runtime.test
            def it_sets_the_target_group_health_check_path(sut, custom_health_check_path):
                return assert_output_equals(sut.target_group.health_check.path, custom_health_check_path)
            
    def describe_with_cloudfront():
        @pulumi.runtime.test
        def it_creates_a_cloudfront_distribution(sut):
            assert sut.cloudfront_distribution

        @pulumi.runtime.test
        def it_has_a_cloudfront_certificate(sut):
            assert sut.cloudfront_cert

        @pulumi.runtime.test
        def it_creates_cloudfront_certificate_in_us_east_1(sut):
            def check_region(args):
                arn = args[0]
                # ARN format: arn:aws:acm:REGION:ACCOUNT:certificate/UUID
                assert ":us-east-1:" in arn, "Certificate must be created in us-east-1 for CloudFront"

            return pulumi.Output.all(sut.cloudfront_cert.arn).apply(check_region)

        @pulumi.runtime.test
        def it_has_certificate_validation_records(sut):
            assert sut.cloudfront_cert_validation_records

        @pulumi.runtime.test
        def it_sets_certificate_validation_record_names_from_options(sut):
            def check_names(args):
                record_name, validation_options = args
                for i, option in enumerate(validation_options):
                    assert record_name == option['resource_record_name']

            return pulumi.Output.all(
                sut.cloudfront_cert_validation_records[0].name,
                sut.cloudfront_cert.domain_validation_options
            ).apply(check_names)

        @pulumi.runtime.test
        def it_sets_certificate_validation_record_types_from_options(sut):
            def check_types(args):
                record_type, validation_options = args
                for i, option in enumerate(validation_options):
                    assert record_type == option['resource_record_type']

            return pulumi.Output.all(
                sut.cloudfront_cert_validation_records[0].type,
                sut.cloudfront_cert.domain_validation_options
            ).apply(check_types)

        @pulumi.runtime.test
        def it_sets_certificate_validation_record_contents_from_options(sut):
            def check_contents(args):
                record_content, validation_options = args
                for i, option in enumerate(validation_options):
                    validation_value = option['resource_record_value']
                    # Remove trailing period if present
                    expected_content = validation_value[:-1] if validation_value.endswith('.') else validation_value
                    assert record_content == expected_content

            return pulumi.Output.all(
                sut.cloudfront_cert_validation_records[0].content,
                sut.cloudfront_cert.domain_validation_options
            ).apply(check_contents)

        @pulumi.runtime.test
        def it_sets_certificate_validation_record_ttls(sut):
            def check_ttls(args):
                record_ttl = args[0]
                assert record_ttl == 1

            return pulumi.Output.all(sut.cloudfront_cert_validation_records[0].ttl).apply(check_ttls)

        @pulumi.runtime.test
        def it_sets_certificate_validation_record_zone_ids(sut):
            def check_zone_ids(args):
                zone_id = args[0]
                assert zone_id == "b4b7fec0d0aacbd55c5a259d1e64fff5"

            return pulumi.Output.all(sut.cloudfront_cert_validation_records[0].zone_id).apply(check_zone_ids)

        @pulumi.runtime.test
        def it_has_certificate_validation(sut):
            assert sut.cloudfront_cert_validation

        @pulumi.runtime.test
        def it_sets_certificate_validation_certificate_arn(sut):
            return assert_outputs_equal(sut.cloudfront_cert_validation.certificate_arn, sut.cloudfront_cert.arn)

        @pulumi.runtime.test
        def it_sets_certificate_validation_record_fqdns(sut):
            def check_fqdns(args):
                validation_fqdns, record_name = args
                assert validation_fqdns[0] == record_name

            return pulumi.Output.all(
                sut.cloudfront_cert_validation.validation_record_fqdns,
                sut.cloudfront_cert_validation_records[0].name
            ).apply(check_fqdns)

        @pulumi.runtime.test
        def it_configures_cloudfront_with_correct_aliases(sut, stack, app_name):
            def check_aliases(args):
                aliases = args[0]
                expected_alias = f"{stack}-{app_name}.strongmind.com" if stack != "prod" else f"{app_name}.strongmind.com"
                assert expected_alias in aliases

            return pulumi.Output.all(sut.cloudfront_distribution.aliases).apply(check_aliases)

        def describe_with_additional_domain_aliases():
            @pytest.fixture
            def additional_domains():
                return ["enrollment.strongmind.com"]

            @pytest.fixture
            def component_kwargs(component_kwargs, additional_domains):
                component_kwargs["additional_domain_aliases"] = additional_domains
                return component_kwargs

            @pulumi.runtime.test
            def it_adds_domains_to_certificate_sans(sut, additional_domains):
                return assert_outputs_equal(sut.cloudfront_cert.subject_alternative_names, additional_domains)

            @pulumi.runtime.test
            def it_adds_domains_to_cloudfront_aliases(sut, additional_domains, stack, app_name):
                def check_aliases(args):
                    aliases = args[0]
                    expected_primary = f"{stack}-{app_name}.strongmind.com" if stack != "prod" else f"{app_name}.strongmind.com"
                    assert expected_primary in aliases
                    for domain in additional_domains:
                        assert domain in aliases

                return pulumi.Output.all(sut.cloudfront_distribution.aliases).apply(check_aliases)

            @pulumi.runtime.test
            def it_creates_cname_records_for_additional_domains(sut, additional_domains):
                def check_cname_records(args):
                    record_name = args[0]
                    additional_prefix = additional_domains[0].split('.')[0]
                    assert additional_prefix == record_name

                return pulumi.Output.all(sut.cname_records[1].name).apply(check_cname_records)

        @pulumi.runtime.test
        def it_has_a_viewer_certificate(sut):
            assert sut.cloudfront_distribution.viewer_certificate

        @pulumi.runtime.test
        def it_uses_the_sni_only_method_for_the_viewer_certificate(sut):
            def check_ssl_method(args):
                viewer_cert = args[0]
                assert viewer_cert.get("ssl_support_method") == "sni-only"

            return pulumi.Output.all(sut.cloudfront_distribution.viewer_certificate).apply(check_ssl_method)

        @pulumi.runtime.test
        def it_uses_the_tls_v1_2_protocol_for_the_viewer_certificate(sut):
            def check_protocol_version(args):
                viewer_cert = args[0]
                assert viewer_cert.get("minimum_protocol_version") == "TLSv1.2_2021"

            return pulumi.Output.all(sut.cloudfront_distribution.viewer_certificate).apply(check_protocol_version)

        @pulumi.runtime.test
        def it_has_a_default_root_object(sut):
            def check_root_object(args):
                root_object = args[0]
                if isinstance(root_object, list):
                    assert root_object[0] == ""
                else:
                    assert root_object == ""

            return pulumi.Output.all(sut.cloudfront_distribution.default_root_object).apply(check_root_object)
            
        @pulumi.runtime.test
        def it_has_an_ordered_cache_behavior_for_error_pages(sut):
            assert sut.cloudfront_distribution.ordered_cache_behaviors

        @pulumi.runtime.test
        def it_configures_ordered_cache_behavior_correctly(sut, stack):
            def check_cache_behavior(args):
                behaviors = args[0]
                behavior = behaviors[0]  # We only have one ordered cache behavior
                
                # Check path pattern
                assert behavior["path_pattern"] == "/504.html"
                
                # Check origin
                cdn_bucket = "strongmind-cdn-stage" if stack != "prod" else "strongmind-cdn-prod"
                expected_origin = f"{cdn_bucket}.s3.us-west-2.amazonaws.com"
                assert behavior["target_origin_id"] == expected_origin
                
                # Check methods
                assert behavior["allowed_methods"] == ["GET", "HEAD"]
                assert behavior["cached_methods"] == ["GET", "HEAD"]
                
                # Check protocol and compression
                assert behavior["viewer_protocol_policy"] == "allow-all"
                assert behavior["compress"] is True
                
                # Check policy IDs are set (we can't check exact values as they're looked up)
                assert behavior["cache_policy_id"] is not None
                assert behavior["response_headers_policy_id"] is not None

            return pulumi.Output.all(sut.cloudfront_distribution.ordered_cache_behaviors).apply(check_cache_behavior)
        
        @pulumi.runtime.test
        def it_has_a_default_cache_behavior(sut):
            assert sut.cloudfront_distribution.default_cache_behavior

        @pulumi.runtime.test
        def it_configures_default_cache_behavior_correctly(sut):
            def check_default_cache_behavior(args):
                behavior, alb_dns_name = args
                
                # Check target origin
                assert behavior["target_origin_id"] == alb_dns_name
                
                # Check protocol policy
                assert behavior["viewer_protocol_policy"] == "redirect-to-https"
                
                # Check methods
                assert set(behavior["allowed_methods"]) == {"GET", "HEAD", "OPTIONS", "PUT", "PATCH", "POST", "DELETE"}
                assert set(behavior["cached_methods"]) == {"GET", "HEAD"}
                
                # Check compression
                assert behavior["compress"] is True
                
                # Check policy IDs are set
                assert behavior["cache_policy_id"] is not None
                assert behavior["origin_request_policy_id"] is not None

            return pulumi.Output.all(
                sut.cloudfront_distribution.default_cache_behavior,
                sut.load_balancer.dns_name
            ).apply(check_default_cache_behavior)
        
        @pulumi.runtime.test
        def it_has_custom_error_responses(sut):
            assert sut.cloudfront_distribution.custom_error_responses

        @pulumi.runtime.test
        def it_configures_custom_error_responses_correctly(sut):
            def check_error_responses(args):
                error_responses = args[0]
                error_response = error_responses[0]  # We only have one error response
                
                # Check error and response codes
                assert error_response["error_code"] == 504
                assert error_response["response_code"] == 504
                
                # Check response page path
                assert error_response["response_page_path"] == "/504.html"
                
                # Check caching TTL
                assert error_response["error_caching_min_ttl"] == 10

            return pulumi.Output.all(sut.cloudfront_distribution.custom_error_responses).apply(check_error_responses)
        
        @pulumi.runtime.test
        def it_has_restrictions(sut):
            assert sut.cloudfront_distribution.restrictions

        @pulumi.runtime.test
        def it_configures_restrictions_correctly(sut):
            def check_restrictions(args):
                restrictions = args[0]
                assert restrictions["geo_restriction"]["restriction_type"] == "none"

            return pulumi.Output.all(sut.cloudfront_distribution.restrictions).apply(check_restrictions)

        @pulumi.runtime.test
        def it_has_tags(sut):
            assert sut.cloudfront_distribution.tags

        @pulumi.runtime.test
        def it_has_a_cname_record(sut):
            assert sut.cname_records[0]

        @pulumi.runtime.test
        def it_sets_cname_record_type(sut):
            return assert_output_equals(sut.cname_records[0].type, "CNAME")

        @pulumi.runtime.test
        def it_sets_cname_record_content(sut):
            return assert_outputs_equal(sut.cname_records[0].content, sut.cloudfront_distribution.domain_name)

        @pulumi.runtime.test
        def it_sets_cname_record_name(sut, stack, app_name):
            expected_name = f"{stack}-{app_name}" if stack != "prod" else app_name
            return assert_output_equals(sut.cname_records[0].name, expected_name)

        @pulumi.runtime.test
        def it_sets_cname_record_zone_id(sut):
            return assert_output_equals(sut.cname_records[0].zone_id, "b4b7fec0d0aacbd55c5a259d1e64fff5")
        
    def describe_with_repository_domain_name_certificate():
        @pulumi.runtime.test
        def it_sets_certificate_domain_name_correctly(sut, stack, app_name):
            def check_domain_name(args):
                domain_name = args[0]
                expected_domain = f"{stack}-{app_name}.strongmind.com" if stack != "prod" else f"{app_name}.strongmind.com"
                assert domain_name == expected_domain

            return pulumi.Output.all(sut.cloudfront_cert.domain_name).apply(check_domain_name)

        @pulumi.runtime.test
        def it_uses_dns_validation_method(sut):
            return assert_output_equals(sut.cloudfront_cert.validation_method, "DNS")

        def describe_with_custom_namespace():
            @pytest.fixture
            def namespace(faker):
                return faker.word()

            @pytest.fixture
            def component_kwargs(component_kwargs, namespace):
                component_kwargs["namespace"] = namespace
                return component_kwargs

            @pulumi.runtime.test
            def it_uses_namespace_for_certificate_domain(sut, namespace):
                def check_domain_name(args):
                    domain_name = args[0]
                    expected_domain = f"{namespace}.strongmind.com"
                    assert domain_name == expected_domain

                return pulumi.Output.all(sut.cloudfront_cert.domain_name).apply(check_domain_name)

        @pulumi.runtime.test
        def it_has_tags(sut):
            assert sut.cloudfront_cert.tags

    def describe_with_existing_cluster():
        @pytest.fixture
        def existing_cluster():
            import pulumi_aws as aws
            return aws.ecs.Cluster("existing-cluster")

        @pytest.fixture
        def sut(component_kwargs, existing_cluster):
            component_kwargs["need_load_balancer"] = False
            component_kwargs["ecs_cluster"] = existing_cluster
            import strongmind_deployment.container
            return strongmind_deployment.container.ContainerComponent("container",
                                                                      **component_kwargs)

        @pulumi.runtime.test
        def it_uses_existing_cluster(sut, existing_cluster):
            assert sut.ecs_cluster == existing_cluster

    def describe_logs():
        @pulumi.runtime.test
        def it_creates_a_log_group(sut, stack, app_name):
            return assert_output_equals(sut.logs.name, f"/aws/ecs/{app_name}-{stack}")

        @pulumi.runtime.test
        def it_sets_retention(sut):
            return assert_output_equals(sut.logs.retention_in_days, 365)

        @pulumi.runtime.test
        def it_has_no_filters(sut):
            return sut.log_metric_filters == []

        def describe_with_job_filters():
            @pytest.fixture
            def waiting_workers_pattern():
                return "[LETTER, DATE, LEVEL, SEP, N, I, HAVE, WAITING_JOBS, JOBS, FOR, WAITING_WORKERS, " \
                       "WAITING=waiting, WORKERS=workers]"

            @pytest.fixture
            def waiting_jobs_pattern():
                return "[LETTER, DATE, LEVEL, SEP, N, I, HAVE, WAITING_JOBS, JOBS, FOR, WAITING_WORKERS, " \
                       "WAITING=waiting, WORKERS=workers]"

            @pytest.fixture
            def waiting_workers_metric_value():
                return "$WAITING_WORKERS"

            @pytest.fixture
            def waiting_jobs_metric_value():
                return "$WAITING_JOBS"

            @pytest.fixture
            def log_metric_filters(waiting_workers_pattern, waiting_jobs_pattern,
                                   waiting_workers_metric_value, waiting_jobs_metric_value):
                return [
                    {
                        "pattern": waiting_workers_pattern,
                        "metric_transformation": {
                            "name": "waiting_workers",
                            "namespace": "Jobs",
                            "value": waiting_workers_metric_value,
                        }
                    },
                    {
                        "pattern": waiting_jobs_pattern,
                        "metric_transformation": {
                            "name": "waiting_jobs",
                            "namespace": "Jobs",
                            "value": waiting_jobs_metric_value,
                        }
                    }
                ]

            @pytest.fixture
            def component_kwargs(component_kwargs, log_metric_filters):
                component_kwargs["log_metric_filters"] = log_metric_filters
                return component_kwargs

            @pulumi.runtime.test
            def it_creates_metric_filters(sut):
                assert sut.log_metric_filters

            @pulumi.runtime.test
            def it_sets_the_workers_pattern(sut, waiting_workers_pattern):
                return assert_output_equals(sut.log_metric_filters[0].pattern, waiting_workers_pattern)

            @pulumi.runtime.test
            def it_sets_the_workers_metric_name(sut):
                return assert_output_equals(sut.log_metric_filters[0].metric_transformation.name,
                                            sut.namespace + "-waiting_workers")

            @pulumi.runtime.test
            def it_sets_the_workers_values(sut, waiting_workers_metric_value):
                return assert_output_equals(sut.log_metric_filters[0].metric_transformation.value,
                                            waiting_workers_metric_value)

            @pulumi.runtime.test
            def it_sets_the_workers_namespace(sut):
                return assert_output_equals(sut.log_metric_filters[0].metric_transformation.namespace,
                                            "Jobs")

            @pulumi.runtime.test
            def it_sets_the_jobs_pattern(sut, waiting_jobs_pattern):
                return assert_output_equals(sut.log_metric_filters[1].pattern, waiting_jobs_pattern)

            @pulumi.runtime.test
            def it_sets_the_jobs_metric_name(sut):
                return assert_output_equals(sut.log_metric_filters[1].metric_transformation.name,
                                            sut.namespace + "-waiting_jobs")

            @pulumi.runtime.test
            def it_sets_the_jobs_values(sut, waiting_jobs_metric_value):
                return assert_output_equals(sut.log_metric_filters[1].metric_transformation.value,
                                            waiting_jobs_metric_value)

            @pulumi.runtime.test
            def it_sets_the_jobs_namespace(sut):
                return assert_output_equals(sut.log_metric_filters[1].metric_transformation.namespace,
                                            "Jobs")

        def describe_with_sidecar_containers():
            @pytest.fixture
            def datadog_sidecar():
                return awsx.ecs.TaskDefinitionContainerDefinitionArgs(
                    name="datadog-agent",
                    image="gcr.io/datadoghq/agent:7",
                    cpu=100,
                    memory=256,
                    essential=False,
                    environment=[
                        {"name": "DD_SITE", "value": "datadoghq.com"},
                    ],
                    log_configuration=awsx.ecs.TaskDefinitionLogConfigurationArgs(
                        log_driver="awslogs",
                        options={
                            "awslogs-group": "/ecs/datadog-placeholder",  # Will be overridden
                            "awslogs-region": "us-west-2",
                            "awslogs-stream-prefix": "datadog-agent",
                        }
                    )
                )

            @pytest.fixture
            def component_kwargs(component_kwargs, datadog_sidecar):
                component_kwargs["sidecar_containers"] = [datadog_sidecar]
                return component_kwargs

            @pulumi.runtime.test
            def it_creates_log_groups_for_sidecars(sut, app_name, stack):
                assert len(sut.sidecar_log_groups) == 1
                # Log group name should be based on namespace and sidecar name
                expected_name = f"/ecs/{app_name}-{stack}-datadog-agent"
                return assert_output_equals(sut.sidecar_log_groups[0].name, expected_name)

            @pulumi.runtime.test
            def it_sets_retention_for_sidecar_logs(sut):
                return assert_output_equals(sut.sidecar_log_groups[0].retention_in_days, 365)
            
            @pulumi.runtime.test
            def it_updates_task_definition_with_service_specific_log_group(sut, app_name, stack):
                # Verify the task definition uses the updated log group name
                def check_log_group(args):
                    task_def = args[0]
                    containers = task_def.get('containers')
                    if containers:
                        datadog_container = containers.get('datadog-agent')
                        if datadog_container:
                            log_config = datadog_container.get('logConfiguration')
                            if log_config:
                                log_group = log_config['options']['awslogs-group']
                                expected = f"/ecs/{app_name}-{stack}-datadog-agent"
                                assert log_group == expected, f"Expected {expected}, got {log_group}"

                return pulumi.Output.all(sut.fargate_service.task_definition_args).apply(check_log_group)

        def describe_without_datadog():
            @pulumi.runtime.test
            def it_adds_no_sidecar(sut):
                assert sut.sidecar_containers == []

            @pulumi.runtime.test
            def it_adds_no_otel_env_vars(sut, env_vars):
                assert sut.env_vars == env_vars

            @pulumi.runtime.test
            def it_keeps_a_single_container_task(sut):
                def check(args):
                    task_definition = args[0]
                    assert "container" in task_definition
                    assert task_definition.get("containers") is None
                return pulumi.Output.all(sut.fargate_service.task_definition_args).apply(check)

        def describe_with_datadog():
            @pytest.fixture
            def git_sha(faker):
                return faker.sha1()

            @pytest.fixture
            def component_kwargs(component_kwargs, git_sha):
                component_kwargs["container_image"] = f"123.dkr.ecr.us-west-2.amazonaws.com/app:{git_sha}"
                component_kwargs["datadog"] = True
                return component_kwargs

            @pytest.fixture
            def agent(sut):
                return sut.sidecar_containers[-1]

            @pulumi.runtime.test
            def it_adds_the_datadog_agent_sidecar(sut, agent):
                assert len(sut.sidecar_containers) == 1
                assert agent.name == "datadog-agent"
                assert agent.image == "gcr.io/datadoghq/agent:7.86.1"

            @pulumi.runtime.test
            def it_reserves_no_cpu_for_the_agent(agent):
                assert agent.cpu == 0
                assert agent.memory == 256

            @pulumi.runtime.test
            def it_does_not_stop_the_task_when_the_agent_stops(agent):
                assert agent.essential is False

            @pulumi.runtime.test
            def it_tags_the_agent_with_the_environment(agent, environment):
                assert {"name": "DD_ENV", "value": environment} in agent.environment

            @pulumi.runtime.test
            def it_listens_for_otlp_on_localhost_only(agent):
                assert {"name": "DD_OTLP_CONFIG_RECEIVER_PROTOCOLS_HTTP_ENDPOINT", "value": "localhost:4318"} in agent.environment

            @pulumi.runtime.test
            def it_reads_the_api_key_from_the_shared_secret(agent):
                def check(arn):
                    assert ":secret:datadog/ecs-agent-api-key-" in arn
                secret = agent.secrets[0]
                assert secret["name"] == "DD_API_KEY"
                return pulumi.Output.from_input(secret["valueFrom"]).apply(check)

            @pulumi.runtime.test
            def it_names_the_service_after_the_project(sut, app_name):
                assert sut.env_vars["OTEL_SERVICE_NAME"] == app_name

            @pulumi.runtime.test
            def it_exports_to_the_agent_sidecar(sut):
                assert sut.env_vars["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://localhost:4318"
                assert sut.env_vars["OTEL_EXPORTER_OTLP_PROTOCOL"] == "http/protobuf"

            @pulumi.runtime.test
            def it_stamps_environment_and_version(sut, environment, git_sha):
                assert sut.env_vars["OTEL_RESOURCE_ATTRIBUTES"] == (
                    f"deployment.environment.name={environment},service.version={git_sha}"
                )

            @pulumi.runtime.test
            def it_keeps_the_apps_own_env_vars(sut, env_vars):
                assert env_vars.items() <= sut.env_vars.items()

            @pulumi.runtime.test
            def it_skips_tracing_the_default_health_check(sut):
                assert sut.env_vars["OTEL_RUBY_INSTRUMENTATION_RACK_CONFIG_OPTS"] == "untraced_endpoints=/up"

            @pulumi.runtime.test
            def it_puts_the_otel_env_vars_in_the_app_container(sut, app_name, stack):
                def check(args):
                    environment = args[0]["containers"][f"{app_name}-{stack}"]["environment"]
                    assert {"name": "OTEL_SERVICE_NAME", "value": app_name} in environment
                    assert {"name": "OTEL_EXPORTER_OTLP_ENDPOINT", "value": "http://localhost:4318"} in environment
                return pulumi.Output.all(sut.fargate_service.task_definition_args).apply(check)

            @pulumi.runtime.test
            def it_puts_both_containers_in_the_task(sut, app_name, stack):
                def check(args):
                    containers = args[0]["containers"]
                    assert set(containers) == {f"{app_name}-{stack}", "datadog-agent"}
                    assert containers["datadog-agent"]["cpu"] == 0
                return pulumi.Output.all(sut.fargate_service.task_definition_args).apply(check)

            @pulumi.runtime.test
            def it_gives_the_agent_its_own_log_group(sut, app_name, stack):
                return assert_output_equals(sut.sidecar_log_groups[0].name, f"/ecs/{app_name}-{stack}-datadog-agent")

            @pulumi.runtime.test
            def it_creates_no_error_monitor_outside_prod(sut):
                assert not hasattr(sut, "error_monitor")

            def it_fails_the_deploy_in_any_environment_without_a_codeowners_team(component_kwargs, monkeypatch):
                import strongmind_deployment.container

                def no_team():
                    raise ValueError("CODEOWNERS needs one team on its `*` line")
                monkeypatch.setattr(operations, "get_service_owner_team", no_team)
                with pytest.raises(ValueError, match="CODEOWNERS"):
                    strongmind_deployment.container.ContainerComponent("container", **component_kwargs)

            def describe_in_prod():
                @pytest.fixture
                def team():
                    return "steakholders"

                @pytest.fixture
                def environment(monkeypatch, team):
                    monkeypatch.setattr(operations, "get_service_owner_team", lambda: team)
                    os.environ["ENVIRONMENT_NAME"] = "prod"
                    return "prod"

                @pytest.fixture
                def monitor(sut):
                    return sut.error_monitor

                @pulumi.runtime.test
                def it_alerts_on_new_error_tracking_issues_for_the_service(monitor, app_name):
                    def check(args):
                        monitor_type, query = args
                        assert monitor_type == "error-tracking alert"
                        assert query == (
                            f'error-tracking("service:{app_name} env:prod").source("all")'
                            '.new().rollup("count").by("issue.id").last("1d") > 0'
                        )
                    return pulumi.Output.all(monitor.type, monitor.query).apply(check)

                @pulumi.runtime.test
                def it_notifies_the_codeowners_team(monitor, team):
                    return monitor.message.apply(lambda message: assertion(f"@team-{team}\n" in message))

                @pulumi.runtime.test
                def it_tags_the_service_environment_and_team(monitor, app_name, team):
                    def check(tags):
                        assert sorted(tags) == sorted([f"service:{app_name}", "env:prod", f"team:{team}"])
                    return monitor.tags.apply(check)

                def describe_when_told_not_to():
                    @pytest.fixture
                    def component_kwargs(component_kwargs):
                        component_kwargs["datadog_error_monitor"] = False
                        return component_kwargs

                    @pulumi.runtime.test
                    def it_creates_no_monitor(sut):
                        assert not hasattr(sut, "error_monitor")

            def describe_with_custom_health_check_path():
                @pytest.fixture
                def component_kwargs(component_kwargs):
                    component_kwargs["custom_health_check_path"] = "/health_check"
                    return component_kwargs

                @pulumi.runtime.test
                def it_skips_tracing_that_path(sut):
                    assert sut.env_vars["OTEL_RUBY_INSTRUMENTATION_RACK_CONFIG_OPTS"] == "untraced_endpoints=/health_check"

            def describe_when_the_app_sets_an_otel_var():
                @pytest.fixture
                def env_vars(env_vars):
                    return {**env_vars, "OTEL_SERVICE_NAME": "kong"}

                @pulumi.runtime.test
                def it_keeps_the_apps_value(sut):
                    assert sut.env_vars["OTEL_SERVICE_NAME"] == "kong"

            def describe_with_other_sidecars():
                @pytest.fixture
                def other_sidecar():
                    return awsx.ecs.TaskDefinitionContainerDefinitionArgs(name="wiz-sensor", image="wiz:1", memory=128)

                @pytest.fixture
                def component_kwargs(component_kwargs, other_sidecar):
                    component_kwargs["sidecar_containers"] = [other_sidecar]
                    return component_kwargs

                @pulumi.runtime.test
                def it_keeps_them_and_adds_the_agent(sut, other_sidecar):
                    assert [s.name for s in sut.sidecar_containers] == ["wiz-sensor", "datadog-agent"]

            def describe_with_a_datadog_agent_already_in_sidecar_containers():
                @pytest.fixture
                def component_kwargs(component_kwargs):
                    component_kwargs["sidecar_containers"] = [
                        awsx.ecs.TaskDefinitionContainerDefinitionArgs(name="datadog-agent", image="gcr.io/datadoghq/agent:7", memory=256)
                    ]
                    return component_kwargs

                def it_refuses_to_run_two_agents(component_kwargs):
                    import strongmind_deployment.container
                    with pytest.raises(ValueError, match="datadog-agent"):
                        strongmind_deployment.container.ContainerComponent("container", **component_kwargs)

            def describe_with_an_image_that_is_not_a_string():
                @pytest.fixture
                def component_kwargs(component_kwargs):
                    component_kwargs["container_image"] = pulumi.Output.from_input("app:abc123")
                    return component_kwargs

                def it_says_it_needs_a_repo_tag_string(component_kwargs):
                    import strongmind_deployment.container
                    with pytest.raises(ValueError, match="'repo:tag' string"):
                        strongmind_deployment.container.ContainerComponent("container", **component_kwargs)

            def describe_with_sidecars_off():
                @pytest.fixture
                def component_kwargs(component_kwargs):
                    component_kwargs["sidecars"] = False
                    component_kwargs["sidecar_containers"] = [
                        awsx.ecs.TaskDefinitionContainerDefinitionArgs(name="wiz-sensor", image="wiz:1", memory=128)
                    ]
                    return component_kwargs

                @pulumi.runtime.test
                def it_runs_no_sidecars(sut):
                    assert sut.sidecar_containers == []

                @pulumi.runtime.test
                def it_adds_no_otel_env_vars(sut):
                    assert not any(key.startswith("OTEL_") for key in sut.env_vars)

    def describe_unhealthy_host_metric_alarm():
        @pulumi.runtime.test
        def it_exits(sut):
            assert sut.unhealthy_host_metric_alarm

        @pulumi.runtime.test
        def it_is_named_unhealthy_host_metric_alarm(sut, app_name, stack):
            return assert_output_equals(sut.unhealthy_host_metric_alarm.name, f"{app_name}-{stack}-unhealthy-host-metric-alarm")

        @pulumi.runtime.test
        def it_triggers_when_greater_than_threshold(sut):
            return assert_output_equals(sut.unhealthy_host_metric_alarm.comparison_operator, "GreaterThanThreshold")

        @pulumi.runtime.test
        def it_evaluates_for_one_period(sut):
            return assert_output_equals(sut.unhealthy_host_metric_alarm.evaluation_periods, 1)

        @pulumi.runtime.test
        def it_triggers_based_on_mathematical_expression(sut):
            return assert_output_equals(sut.unhealthy_host_metric_alarm.metric_queries[0].expression, "IF(desired_tasks >= 5, IF(desired_tasks > 0, unhealthy_hosts / desired_tasks, 0), IF(unhealthy_hosts >= 2, 1, 0))")

        @pulumi.runtime.test
        def it_checks_the_unit_as_a_count(sut):
            return assert_output_equals(sut.unhealthy_host_metric_alarm.metric_queries[1].metric.stat, "Maximum")

        @pulumi.runtime.test
        def it_belongs_to_the_ECS_namespace(sut):
            return assert_output_equals(sut.unhealthy_host_metric_alarm.metric_queries[2].metric.namespace, "ECS/ContainerInsights")

        @pulumi.runtime.test
        def it_runs_every_minute(sut):
            return assert_output_equals(sut.unhealthy_host_metric_alarm.metric_queries[2].metric.period, 60)

        @pulumi.runtime.test
        def it_triggers_when_the_threshold_is_more_than_25percent_of_desired_count(sut):
            return assert_output_equals(sut.unhealthy_host_metric_alarm.threshold, 0.25)

        @pulumi.runtime.test
        def it_has_tags(sut):
            assert sut.unhealthy_host_metric_alarm.tags

    def it_sets_the_namespace_to_the_project_and_stack(sut, app_name, stack):
        assert sut.namespace == f"{app_name}-{stack}"

    def describe_with_a_non_container_default_name():
        @pytest.fixture
        def component_name(faker):
            return faker.word()

        @pytest.fixture
        def sut(component_kwargs, component_name):
            import strongmind_deployment.container
            return strongmind_deployment.container.ContainerComponent(component_name,
                                                                      **component_kwargs
                                                                      )

        def it_adds_the_component_name_to_the_namespace(sut, app_name, stack, component_name):
            assert sut.namespace == f"{app_name}-{stack}-{component_name}"

    def describe_with_a_custom_namespace():
        @pytest.fixture
        def namespace(faker):
            return f"{faker.word()}-{faker.word()}-namespace"

        @pytest.fixture
        def component_kwargs(component_kwargs, namespace):
            component_kwargs["namespace"] = namespace
            return component_kwargs

        @pulumi.runtime.test
        def it_has_a_namespace(sut, namespace):
            assert sut.namespace == namespace

        @pulumi.runtime.test
        def it_sets_the_alb_namespace(sut, namespace):
            assert sut.alb.namespace == namespace

        def describe_with_a_non_container_default_name():
            @pytest.fixture
            def component_name(faker):
                return faker.word()

            @pytest.fixture
            def sut(component_kwargs, component_name):
                import strongmind_deployment.container
                return strongmind_deployment.container.ContainerComponent(component_name,
                                                                          **component_kwargs
                                                                          )

            @pulumi.runtime.test
            def it_adds_the_component_name_to_the_namespace(sut, namespace, component_name):
                assert sut.namespace == f"{namespace}-{component_name}"

    def describe_with_stop_timeout():
        @pytest.fixture
        def stop_timeout(faker):
            return faker.random_int(min=1, max=120)

        @pytest.fixture
        def component_kwargs(component_kwargs, stop_timeout):
            component_kwargs["stop_timeout"] = stop_timeout
            return component_kwargs

        @pulumi.runtime.test
        def it_sets_stop_timeout_on_the_container(sut, stop_timeout):
            def check_stop_timeout(args):
                task_definition_dict = args[0]
                container = task_definition_dict["container"]
                assert container["stopTimeout"] == stop_timeout

            return pulumi.Output.all(sut.fargate_service.task_definition_args).apply(check_stop_timeout)

    def describe_without_stop_timeout():
        @pulumi.runtime.test
        def it_defaults_stop_timeout_to_none(sut):
            def check_stop_timeout(args):
                task_definition_dict = args[0]
                container = task_definition_dict["container"]
                assert container.get("stopTimeout") is None

            return pulumi.Output.all(sut.fargate_service.task_definition_args).apply(check_stop_timeout)


def assertion(condition):
    assert condition
