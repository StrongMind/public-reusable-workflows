import json

import pulumi
import pytest
from pytest_describe import behaves_like

from strongmind_deployment import edge_waf
from tests.a_pulumi_containerized_app import a_pulumi_containerized_app
from tests.shared import assert_outputs_equal

ALLOWLIST_ARN = "arn:aws:wafv2:us-east-1:123456789012:global/ipset/allow/1"


class FakeConfig:
    def __init__(self, values=None):
        self.values = values or {}

    def get(self, key):
        return self.values.get(key)

    def get_object(self, key):
        return self.values.get(key)


def settings(**kwargs):
    return edge_waf.resolve_settings(kwargs, FakeConfig())


def rules_by_name(s):
    return {r["name"]: r for r in edge_waf.build_rules("app", s, ALLOWLIST_ARN)}


def overrides(rule):
    return [o["name"] for o in rule["statement"]["managed_rule_group_statement"].get("rule_action_overrides", [])]


def describe_resolve_settings():
    def it_is_off_by_default():
        assert settings()["mode"] == "off"

    def it_prefers_the_kwarg_over_config():
        s = edge_waf.resolve_settings({"waf_mode": "block"}, FakeConfig({"waf_mode": "count"}))
        assert s["mode"] == "block"

    def it_falls_back_to_config():
        s = edge_waf.resolve_settings({}, FakeConfig({"waf_mode": "count", "waf_rate_limit": "2000"}))
        assert s["mode"] == "count"
        assert s["rate_limit"] == 2000

    @pytest.mark.parametrize("bad", [
        {"waf_mode": "on"},
        {"waf_attach": "apigw"},
        {"waf_group_modes": {"linux": "block"}},
        {"waf_group_modes": {"common": "allow"}},
        {"waf_excluded_groups": ["anonymous_ip"]},
        {"waf_count_rules": ["SQLi_Body"]},
        {"waf_reblocks": {"GenericLFI_BODY": []}},
        {"waf_reblocks": {"CrossSiteScripting_BODY": ["/"]}},
        {"waf_reblocks": {"CrossSiteScripting_BODY": ["/api"]}},
        {"waf_bot_control_exempt_prefixes": ["/api/", "/api/"]},
        {"waf_body_inspection_limit": "KB_128"},
        {"waf_attach": "alb", "waf_body_inspection_limit": "KB_64"},
        {"waf_allowlist_cidrs": ["10.0.0.0/8"]},
        {"waf_allowlist_cidrs": ["2001:db8::/48"]},
    ])
    def it_rejects_invalid_settings_at_preview(bad):
        with pytest.raises(ValueError):
            settings(**bad)

    def it_turns_bare_ips_into_host_routes():
        assert edge_waf.normalize_allowlist(["192.0.2.10", " ", "198.51.100.0/24"]) == ["192.0.2.10/32", "198.51.100.0/24"]


def describe_build_rules():
    def describe_count_mode():
        @pytest.fixture
        def rules():
            return edge_waf.build_rules("app", settings(waf_mode="count"), ALLOWLIST_ARN)

        def it_counts_every_rule(rules):
            for rule in rules:
                assert rule.get("override_action", rule.get("action")) == {"count": {}}

        def it_never_blocks_with_every_option_set():
            loaded = settings(
                waf_mode="count",
                waf_count_rules=["SQLi_BODY", "GenericLFI_BODY"],
                waf_reblocks={"CrossSiteScripting_BODY": ["/api/ai_conversations/"],
                              "SQLi_QUERYARGUMENTS": ["/ims/oneroster/"]},
                waf_bot_control_exempt_prefixes=["/api/", "/lti/"],
                waf_allowlist_cidrs=["192.0.2.10", "198.51.100.0/24"],
                waf_rate_limit=2000,
            )
            rules = edge_waf.build_rules("app", loaded, ALLOWLIST_ARN)
            assert {"xss-body-reblock", "sqli-query-reblock", "rate-per-ip"} <= {r["name"] for r in rules}
            assert '"block"' not in json.dumps(rules)

        def it_orders_the_baseline(rules):
            assert [r["name"] for r in rules] == [
                "AWSManagedRulesAmazonIpReputationList",
                "rate-per-ip",
                "AWSManagedRulesKnownBadInputsRuleSet",
                "AWSManagedRulesCommonRuleSet",
                "AWSManagedRulesSQLiRuleSet",
                "AWSManagedRulesBotControlRuleSet",
                "xss-body-reblock",
            ]
            assert [r["priority"] for r in rules] == list(range(len(rules)))

    def describe_block_mode():
        @pytest.fixture
        def rules():
            return rules_by_name(settings(waf_mode="block"))

        def it_enforces_the_managed_groups(rules):
            for name in ("AWSManagedRulesAmazonIpReputationList", "AWSManagedRulesKnownBadInputsRuleSet",
                         "AWSManagedRulesCommonRuleSet", "AWSManagedRulesSQLiRuleSet",
                         "AWSManagedRulesBotControlRuleSet"):
                assert rules[name]["override_action"] == {"none": {}}

        def it_keeps_the_rate_rule_counting(rules):
            assert rules["rate-per-ip"]["action"] == {"count": {}}

        def it_keeps_the_permanent_common_counts(rules):
            assert overrides(rules["AWSManagedRulesCommonRuleSet"]) == [
                "SizeRestrictions_BODY", "NoUserAgent_HEADER", "CrossSiteScripting_BODY"]

        def it_keeps_non_browser_bot_rules_counting(rules):
            assert set(overrides(rules["AWSManagedRulesBotControlRuleSet"])) >= {
                "CategoryHttpLibrary", "SignalNonBrowserUserAgent", "SignalKnownBotDataCenter",
                "CategoryMonitoring", "CategoryContentFetcher", "CategorySocialMedia"}

        def it_reblocks_xss_bodies_by_label_everywhere(rules):
            rule = rules["xss-body-reblock"]
            assert rule["action"] == {"block": {}}
            assert rule["statement"] == {"label_match_statement": {
                "scope": "LABEL", "key": "awswaf:managed:aws:core-rule-set:CrossSiteScripting_Body"}}

        def it_pins_versions(rules):
            stmt = rules["AWSManagedRulesCommonRuleSet"]["statement"]["managed_rule_group_statement"]
            assert stmt["version"] == "Version_1.23"
            assert "version" not in rules["AWSManagedRulesAmazonIpReputationList"]["statement"]["managed_rule_group_statement"]

    def it_moves_one_group_ahead_of_the_stack_mode():
        rules = rules_by_name(settings(waf_mode="count", waf_group_modes={"ip_reputation": "block"}))
        assert rules["AWSManagedRulesAmazonIpReputationList"]["override_action"] == {"none": {}}
        assert rules["AWSManagedRulesCommonRuleSet"]["override_action"] == {"count": {}}

    def it_keeps_one_group_behind_the_stack_mode():
        rules = rules_by_name(settings(waf_mode="block", waf_group_modes={"sqli": "count"}))
        assert rules["AWSManagedRulesSQLiRuleSet"]["override_action"] == {"count": {}}

    def it_exempts_the_allowlist_from_reputation_and_rate_only():
        rules = rules_by_name(settings(waf_mode="count"))
        not_allowlisted = {"not_statement": {"statements": [{"ip_set_reference_statement": {"arn": ALLOWLIST_ARN}}]}}
        assert rules["AWSManagedRulesAmazonIpReputationList"]["statement"]["managed_rule_group_statement"]["scope_down_statement"] == not_allowlisted
        assert rules["rate-per-ip"]["statement"]["rate_based_statement"]["scope_down_statement"] == not_allowlisted
        assert "scope_down_statement" not in rules["AWSManagedRulesCommonRuleSet"]["statement"]["managed_rule_group_statement"]

    def it_uses_the_configured_rate_limit():
        rules = rules_by_name(settings(waf_mode="count", waf_rate_limit=20000))
        assert rules["rate-per-ip"]["statement"]["rate_based_statement"]["limit"] == 20000

    def it_leaves_out_excluded_groups():
        rules = rules_by_name(settings(waf_mode="count", waf_excluded_groups=["bot_control", "rate"]))
        assert "AWSManagedRulesBotControlRuleSet" not in rules
        assert "rate-per-ip" not in rules

    def it_drops_a_reblock_whose_group_is_excluded():
        rules = rules_by_name(settings(waf_mode="block", waf_excluded_groups=["common"]))
        assert "xss-body-reblock" not in rules

    def it_scopes_bot_control_away_from_exempt_paths():
        rules = rules_by_name(settings(waf_mode="count", waf_bot_control_exempt_prefixes=["/api/", "/lti/"]))
        scope = rules["AWSManagedRulesBotControlRuleSet"]["statement"]["managed_rule_group_statement"]["scope_down_statement"]
        matches = scope["not_statement"]["statements"][0]["or_statement"]["statements"]
        assert [m["byte_match_statement"]["search_string"] for m in matches] == ["/api/", "/lti/"]
        assert [t["type"] for t in matches[0]["byte_match_statement"]["text_transformations"]] == [
            "URL_DECODE", "URL_DECODE", "NORMALIZE_PATH"]

    def it_exempts_reblock_prefixes():
        rules = rules_by_name(settings(waf_mode="block", waf_reblocks={
            "CrossSiteScripting_BODY": ["/api/ai_conversations/"],
            "SQLi_QUERYARGUMENTS": ["/ims/oneroster/"],
        }))
        xss = rules["xss-body-reblock"]["statement"]["and_statement"]["statements"]
        exempt = xss[1]["not_statement"]["statements"][0]["or_statement"]["statements"]
        assert [(m["byte_match_statement"]["search_string"], m["byte_match_statement"]["positional_constraint"])
                for m in exempt] == [("/api/ai_conversations/", "STARTS_WITH"), ("/api/ai_conversations", "EXACTLY")]
        sqli = rules["sqli-query-reblock"]
        assert sqli["statement"]["and_statement"]["statements"][0]["label_match_statement"]["key"] == \
            "awswaf:managed:aws:sql-database:SQLi_QueryArguments"
        assert "SQLi_QUERYARGUMENTS" in overrides(rules["AWSManagedRulesSQLiRuleSet"])

    def it_keeps_bot_control_exemptions_to_the_prefix_only():
        rules = rules_by_name(settings(waf_mode="count", waf_bot_control_exempt_prefixes=["/api/"]))
        scope = rules["AWSManagedRulesBotControlRuleSet"]["statement"]["managed_rule_group_statement"]["scope_down_statement"]
        match = scope["not_statement"]["statements"][0]["byte_match_statement"]
        assert (match["search_string"], match["positional_constraint"]) == ("/api/", "STARTS_WITH")

    def it_adds_extra_count_rules_to_their_own_group():
        rules = rules_by_name(settings(waf_mode="block", waf_count_rules=["SQLi_BODY", "GenericLFI_BODY"]))
        assert "SQLi_BODY" in overrides(rules["AWSManagedRulesSQLiRuleSet"])
        assert "GenericLFI_BODY" in overrides(rules["AWSManagedRulesCommonRuleSet"])
        assert "SQLi_BODY" not in overrides(rules["AWSManagedRulesCommonRuleSet"])


def describe_association_config():
    def it_omits_the_default_limit():
        assert edge_waf.association_config("KB_16") is None

    def it_raises_the_cloudfront_body_limit():
        assert edge_waf.association_config("KB_64") == {
            "request_bodies": [{"cloudfronts": [{"default_size_inspection_limit": "KB_64"}]}]}


def describe_data_protection_config():
    def it_protects_the_body_and_every_redacted_header_in_match_details():
        protections = edge_waf.data_protection_config()["data_protections"]
        assert all(p["action"] == "SUBSTITUTION" for p in protections)
        assert not any(p.get("exclude_rule_match_details") for p in protections)
        fields = {p["field"]["field_type"]: p["field"].get("field_keys") for p in protections}
        assert "BODY" in fields
        assert set(fields["SINGLE_HEADER"]) == set(edge_waf.SECRET_HEADERS)

    def it_protects_only_the_secret_query_arguments():
        protections = edge_waf.data_protection_config()["data_protections"]
        fields = {p["field"]["field_type"]: p["field"].get("field_keys") for p in protections}
        assert set(fields) == {"BODY", "SINGLE_HEADER", "SINGLE_QUERY_ARGUMENT"}
        assert set(fields["SINGLE_QUERY_ARGUMENT"]) == set(edge_waf.SECRET_QUERY_ARGUMENTS)
        assert {"code", "state", "code_verifier", "access_token", "id_token", "SAMLResponse", "RelayState",
                "reset_password_token", "confirmation_token"} <= set(edge_waf.SECRET_QUERY_ARGUMENTS)

    def it_protects_the_referer_which_carries_token_links():
        assert "referer" in edge_waf.SECRET_HEADERS

    def it_stays_within_the_aws_key_limits():
        for p in edge_waf.data_protection_config()["data_protections"]:
            keys = p["field"].get("field_keys")
            if keys is not None:
                assert 1 <= len(keys) <= 100
                assert all(1 <= len(k) <= 64 and k.strip() for k in keys)


def describe_sampling():
    def it_samples_no_managed_group():
        rules = edge_waf.build_rules("app", settings(waf_mode="count"), ALLOWLIST_ARN)
        assert [r["name"] for r in rules if r["visibility_config"]["sampled_requests_enabled"]] == []


def describe_logging_filter():
    def it_logs_everything_in_count_mode():
        assert edge_waf.logging_filter(settings(waf_mode="count")) is None

    def it_logs_everything_while_one_group_still_counts():
        assert edge_waf.logging_filter(settings(waf_mode="block", waf_group_modes={"sqli": "count"})) is None

    def it_logs_everything_in_block_mode_if_a_group_is_moved_back_to_count():
        assert edge_waf.logging_filter(settings(waf_mode="block", waf_group_modes={"bot_control": "count"})) is None

    def it_ignores_a_counted_group_that_is_excluded():
        f = edge_waf.logging_filter(settings(waf_mode="block", waf_group_modes={"bot_control": "count"},
                                             waf_excluded_groups=["bot_control"]))
        assert f is not None

    def it_filters_to_matches_once_every_group_blocks():
        f = edge_waf.logging_filter(settings(waf_mode="block"))
        assert f["default_behavior"] == "DROP"
        actions = [c["action_condition"]["action"] for c in f["filters"][0]["conditions"]]
        assert actions == ["BLOCK", "COUNT", "EXCLUDED_AS_COUNT"]

    def it_keeps_filtering_while_only_the_rate_rule_counts():
        assert edge_waf.logging_filter(settings(waf_mode="block")) is not None


def describe_acl_settings():
    def it_leaves_a_single_acl_as_configured():
        s = settings(waf_mode="block", waf_group_modes={"rate": "block"})
        assert edge_waf.acl_settings(s, "cloudfront") == s

    def describe_cloudfront_and_alb():
        @pytest.fixture
        def both():
            return settings(waf_mode="block", waf_attach="cloudfront_and_alb",
                            waf_group_modes={"rate": "block"}, waf_body_inspection_limit="KB_64")

        def it_gives_the_cloudfront_acl_the_stack_settings(both):
            cf = edge_waf.acl_settings(both, "cloudfront")
            assert cf["attach"] == "cloudfront"
            assert edge_waf.group_mode(cf, "rate") == "block"
            assert edge_waf.group_mode(cf, "bot_control") == "block"
            assert cf["body_inspection_limit"] == "KB_64"

        def it_counts_the_source_address_groups_on_the_alb(both):
            alb = edge_waf.acl_settings(both, "alb")
            assert alb["attach"] == "alb"
            assert edge_waf.group_mode(alb, "rate") == "count"
            assert edge_waf.group_mode(alb, "bot_control") == "count"
            rules = {r["name"]: r for r in edge_waf.build_rules("app", alb, ALLOWLIST_ARN)}
            assert rules["rate-per-ip"]["action"] == {"count": {}}
            assert rules["AWSManagedRulesBotControlRuleSet"]["override_action"] == {"count": {}}

        def it_lets_the_alb_block_on_the_other_groups(both):
            alb = edge_waf.acl_settings(both, "alb")
            for key in ("ip_reputation", "known_bad_inputs", "common", "sqli"):
                assert edge_waf.group_mode(alb, key) == "block"

        def it_inspects_the_alb_default_body_size(both):
            assert edge_waf.acl_settings(both, "alb")["body_inspection_limit"] == "KB_16"

        def it_does_not_change_the_stack_settings(both):
            edge_waf.acl_settings(both, "alb")
            assert both["group_modes"] == {"rate": "block"}


def describe_log_group_name():
    def it_matches_the_shared_resource_policy_patterns():
        assert edge_waf.log_group_name("central", "cloudfront") == "aws-waf-logs-central-edge"
        assert edge_waf.log_group_name("di-data-pipeline-api", "alb") == "aws-waf-logs-di-data-pipeline-api-alb"


needs_data_protection = pytest.mark.skipif(
    not edge_waf._web_acl_supports_data_protection(),
    reason="installed pulumi-aws is older than 6.81.0 (no WebAcl data_protection_config)",
)


def as_plain(value):
    # Outputs come back with tuples and Pulumi's own dict and list types.
    return json.loads(json.dumps(value, default=list))


def assert_none(value):
    assert value is None


def assert_equal_pair(actual, expected, left, right):
    assert actual == expected
    assert left == right


def assert_list(actual, expected):
    assert list(actual) == expected


def assert_all_us_east_1(regions):
    assert list(regions) == ["us-east-1"] * len(regions)


@behaves_like(a_pulumi_containerized_app)
def describe_container_with_waf():
    def describe_when_off():
        @pulumi.runtime.test
        def it_creates_no_acl(sut):
            assert sut.edge_waf is None

    def describe_in_count_mode_on_cloudfront():
        @pytest.fixture
        def component_kwargs(component_kwargs):
            component_kwargs["waf_mode"] = "count"
            return component_kwargs

        @pulumi.runtime.test
        def it_creates_a_cloudfront_scope_acl(sut):
            assert sut.edge_waf is not None
            return assert_outputs_equal(sut.edge_waf.web_acl.scope, pulumi.Output.from_input("CLOUDFRONT"))

        @pulumi.runtime.test
        def it_attaches_the_acl_to_the_distribution(sut):
            return assert_outputs_equal(sut.cloudfront_distribution.web_acl_id, sut.edge_waf.web_acl.arn)

        @pulumi.runtime.test
        def it_logs_to_a_prefixed_group(sut, app_name, stack):
            return assert_outputs_equal(sut.edge_waf.log_group.name,
                                        pulumi.Output.from_input(f"aws-waf-logs-{stack}-{app_name}-edge"))

        @pulumi.runtime.test
        def it_logs_every_request_while_counting(sut):
            def check(f):
                assert not f
            return sut.edge_waf.logging.logging_filter.apply(check)

        @pulumi.runtime.test
        def it_does_not_associate_with_the_alb(sut):
            assert sut.edge_waf.association is None

        @pulumi.runtime.test
        def it_puts_every_cloudfront_scope_resource_in_us_east_1(sut):
            children = [sut.edge_waf.web_acl, sut.edge_waf.allowlist, sut.edge_waf.log_group, sut.edge_waf.logging]
            providers = [child._provider for child in children]
            assert all(p is not None for p in providers)
            return pulumi.Output.all(*[p.region for p in providers]).apply(
                lambda regions: assert_all_us_east_1(regions))

        @needs_data_protection
        @pulumi.runtime.test
        def it_keeps_matched_secrets_out_of_the_log(sut):
            def check(config):
                assert as_plain(config) == edge_waf.data_protection_config()
            return sut.edge_waf.web_acl.data_protection_config.apply(check)

        @pulumi.runtime.test
        def it_redacts_the_same_headers_it_protects(sut):
            def check(fields):
                assert sorted(f["single_header"]["name"] for f in fields) == sorted(edge_waf.SECRET_HEADERS)
            return sut.edge_waf.logging.redacted_fields.apply(check)

        @pulumi.runtime.test
        def it_samples_no_requests(sut):
            def check(config):
                assert config["sampled_requests_enabled"] is False
            return sut.edge_waf.web_acl.visibility_config.apply(check)

    def describe_attached_to_the_alb():
        @pytest.fixture
        def component_kwargs(component_kwargs):
            component_kwargs["waf_mode"] = "count"
            component_kwargs["waf_attach"] = "alb"
            # DNS on the ALB, as di-data-pipeline-api has it.
            component_kwargs["cname"] = False
            return component_kwargs

        @pulumi.runtime.test
        def it_creates_a_regional_acl(sut):
            return assert_outputs_equal(sut.edge_waf.web_acl.scope, pulumi.Output.from_input("REGIONAL"))

        @pulumi.runtime.test
        def it_associates_the_acl_with_the_load_balancer(sut):
            return assert_outputs_equal(sut.edge_waf.association.resource_arn, sut.load_balancer.arn)

        @needs_data_protection
        @pulumi.runtime.test
        def it_keeps_matched_secrets_out_of_the_log(sut):
            def check(config):
                assert as_plain(config) == edge_waf.data_protection_config()
            return sut.edge_waf.web_acl.data_protection_config.apply(check)

        def it_warns_and_omits_data_protection_on_an_older_pulumi_aws(pulumi_set_mocks, component_kwargs, monkeypatch):
            from strongmind_deployment.container import ContainerComponent
            warnings = []
            monkeypatch.setattr(edge_waf, "_web_acl_supports_data_protection", lambda: False)
            monkeypatch.setattr(edge_waf.pulumi.log, "warn", lambda msg, *a, **k: warnings.append(msg))
            sut = ContainerComponent("container", **component_kwargs)
            assert any("pulumi-aws 6.81.0" in w for w in warnings)

            # Older pulumi-aws has no such output at all; newer must leave it unset.
            if hasattr(sut.edge_waf.web_acl, "data_protection_config"):
                @pulumi.runtime.test
                def check():
                    return sut.edge_waf.web_acl.data_protection_config.apply(lambda c: assert_none(c))
                return check()

        def it_refuses_an_alb_behind_cloudfront_dns(pulumi_set_mocks, component_kwargs):
            from strongmind_deployment.container import ContainerComponent
            component_kwargs["cname"] = True
            with pytest.raises(ValueError, match="edge IPs"):
                ContainerComponent("container", **component_kwargs)

        @pulumi.runtime.test
        def it_makes_no_second_acl(sut):
            assert sut.alb_waf is None

    def describe_attached_to_cloudfront_and_the_alb():
        @pytest.fixture
        def component_kwargs(component_kwargs):
            component_kwargs["waf_mode"] = "count"
            component_kwargs["waf_attach"] = "cloudfront_and_alb"
            # CloudFront keeps its name; callers also reach the ALB on another one.
            component_kwargs["cname"] = True
            return component_kwargs

        @pulumi.runtime.test
        def it_attaches_a_cloudfront_scope_acl_to_the_distribution(sut):
            return pulumi.Output.all(sut.edge_waf.web_acl.scope, sut.cloudfront_distribution.web_acl_id,
                                     sut.edge_waf.web_acl.arn).apply(
                lambda v: assert_equal_pair(v[0], "CLOUDFRONT", v[1], v[2]))

        @pulumi.runtime.test
        def it_associates_a_regional_acl_with_the_load_balancer(sut):
            return pulumi.Output.all(sut.alb_waf.web_acl.scope, sut.alb_waf.association.resource_arn,
                                     sut.load_balancer.arn).apply(
                lambda v: assert_equal_pair(v[0], "REGIONAL", v[1], v[2]))

        @pulumi.runtime.test
        def it_gives_each_acl_its_own_name_and_log_group(sut, app_name, stack):
            return pulumi.Output.all(sut.edge_waf.web_acl.name, sut.alb_waf.web_acl.name,
                                     sut.edge_waf.log_group.name, sut.alb_waf.log_group.name).apply(
                lambda v: assert_list(v, [f"{stack}-{app_name}-edge-waf", f"{stack}-{app_name}-alb-waf",
                                          f"aws-waf-logs-{stack}-{app_name}-edge",
                                          f"aws-waf-logs-{stack}-{app_name}-alb"]))

        @pulumi.runtime.test
        def it_puts_only_the_cloudfront_acl_in_us_east_1(sut):
            assert sut.edge_waf.web_acl._provider is not None
            assert sut.alb_waf.web_acl._provider is None

        def describe_in_block_mode():
            @pytest.fixture
            def component_kwargs(component_kwargs):
                component_kwargs["waf_mode"] = "block"
                return component_kwargs

            @pulumi.runtime.test
            def it_counts_the_rate_rule_and_bot_control_on_the_alb_only(sut):
                def check(v):
                    edge, alb = ({r["name"]: as_plain(r) for r in rules} for rules in v)
                    assert edge["AWSManagedRulesBotControlRuleSet"]["override_action"] == {"none": {}}
                    assert alb["AWSManagedRulesBotControlRuleSet"]["override_action"] == {"count": {}}
                    assert alb["AWSManagedRulesKnownBadInputsRuleSet"]["override_action"] == {"none": {}}
                    assert alb["rate-per-ip"]["action"] == {"count": {}}
                return pulumi.Output.all(sut.edge_waf.web_acl.rules, sut.alb_waf.web_acl.rules).apply(check)

        def it_still_needs_cloudfront(pulumi_set_mocks, component_kwargs):
            from strongmind_deployment.container import ContainerComponent
            component_kwargs["use_cloudfront"] = False
            with pytest.raises(ValueError, match="needs CloudFront"):
                ContainerComponent("container", **component_kwargs)


from tests.test_rails import a_pulumi_rails_app  # noqa: E402


@behaves_like(a_pulumi_rails_app)
def describe_rails_with_waf():
    """RailsComponent passes kwargs to its web, worker and migration containers; only web owns the ACL."""
    def describe_in_count_mode():
        @pytest.fixture
        def component_kwargs(component_kwargs):
            component_kwargs["waf_mode"] = "count"
            component_kwargs["need_worker"] = True
            return component_kwargs

        @pulumi.runtime.test
        def it_puts_the_acl_on_the_web_container(sut):
            assert sut.web_container.edge_waf is not None
            return assert_outputs_equal(sut.web_container.cloudfront_distribution.web_acl_id,
                                        sut.web_container.edge_waf.web_acl.arn)

        @pulumi.runtime.test
        def it_creates_no_acl_for_the_worker_or_migration(sut):
            assert sut.worker_container.edge_waf is None
            assert sut.migration_container.edge_waf is None

    def describe_attached_to_the_alb():
        @pytest.fixture
        def component_kwargs(component_kwargs):
            component_kwargs["waf_mode"] = "count"
            component_kwargs["waf_attach"] = "alb"
            component_kwargs["cname"] = False
            component_kwargs["need_worker"] = True
            return component_kwargs

        @pulumi.runtime.test
        def it_associates_only_the_web_load_balancer(sut):
            assert sut.worker_container.edge_waf is None
            return assert_outputs_equal(sut.web_container.edge_waf.association.resource_arn,
                                        sut.web_container.load_balancer.arn)

    def describe_attached_to_cloudfront_and_the_alb():
        @pytest.fixture
        def component_kwargs(component_kwargs):
            component_kwargs["waf_mode"] = "count"
            component_kwargs["waf_attach"] = "cloudfront_and_alb"
            component_kwargs["need_worker"] = True
            return component_kwargs

        @pulumi.runtime.test
        def it_puts_both_acls_on_the_web_container_only(sut):
            assert sut.web_container.edge_waf is not None
            assert sut.worker_container.edge_waf is None and sut.worker_container.alb_waf is None
            assert sut.migration_container.edge_waf is None and sut.migration_container.alb_waf is None
            return assert_outputs_equal(sut.web_container.alb_waf.association.resource_arn,
                                        sut.web_container.load_balancer.arn)
