"""Opt-in AWS WAF web ACL for the apps ContainerComponent builds.

Off unless a stack opts in, because this package publishes on every push to main and apps
install it unpinned: a default-on ACL would reach every app on its next deploy.

Settings, per stack: a ContainerComponent/RailsComponent kwarg wins, else Pulumi config of
the same name, else the default.
  waf_mode            off (default) | count | block. count: every rule counts, nothing is
                      blocked. block: groups enforce, except permanent count overrides.
  waf_group_modes     {group: count|block}. Moves one group ahead of or behind waf_mode, so
                      a rollout blocks one group at a time and rolls back one group.
                      Groups: ip_reputation, rate, known_bad_inputs, common, sqli, bot_control.
  waf_attach          cloudfront (default): CLOUDFRONT-scope ACL in us-east-1 on the
                      distribution. alb: REGIONAL ACL on the app's ALB, for an app whose
                      callers reach the ALB without CloudFront.
  waf_excluded_groups groups to leave out, e.g. ["bot_control"] for machine-only APIs.
  waf_count_rules     extra managed sub-rules to keep counted, e.g. ["SQLi_BODY"].
  waf_reblocks        {sub-rule: [exempt path prefixes]}. The sub-rule is counted inside
                      its group and a later rule blocks on its label everywhere except the
                      prefixes, each also matching its collection path exactly ('/x/' also
                      exempts '/x'). Default {"CrossSiteScripting_BODY": []}.
  waf_bot_control_exempt_prefixes  paths Bot Control never inspects (APIs, LTI, webhooks).
  waf_rate_limit      requests per source IP per 5 minutes (default 10000). The rate rule
                      counts unless waf_group_modes sets rate to block.
  waf_allowlist_cidrs CIDRs exempt from IP reputation and the rate rule. Stack config only:
                      this is a public repository.
  waf_body_inspection_limit  KB_16 (default) .. KB_64; CloudFront only; above KB_16 needs
                             pulumi-aws 6+ in the app.
  waf_log_retention_days     default 365.
  waf_log_query_strings_until  YYYY-MM-DD, at most 90 days ahead. Unset (the default) masks
                      the whole query string in the log. While an app is being tuned, this
                      keeps query strings readable through that date; the first deploy after
                      it masks them again.

Log data protection: any app can put personal data or a token in a URL, so the log's request
record masks the whole query string, along with SECRET_HEADERS (redacted_fields, on every
pulumi-aws). ruleMatchDetails, where SQL injection and XSS rules record the text they matched,
counted or not, is masked too when the rule inspects one of those fields. redacted_fields
can't name the body, so a body match still shows its text. On pulumi-aws 6.81.0 or later the
web ACL also gets data protection, which replaces the body, the query string and those
headers' values with REDACTED there and in request samples. On older pulumi-aws the preview
warns and the ACL has no data protection. The path is never masked, so keep personal data and
tokens out of it.

The cost is that a match in the query string shows the rule and path but not the text. With
waf_log_query_strings_until set, the log keeps query strings except, on pulumi-aws 6.81.0 or
later, the values of SECRET_QUERY_ARGUMENTS (OAuth codes and state, tokens, SAML messages,
Devise token links). Rule match details can show query text during that time, on every
pulumi-aws. AWS documents that protecting any single argument masks the whole query string
there, but a stage test (2026-12-23) still showed the text SQLi_QUERYARGUMENTS matched.

A masking change reaches a running web ACL gradually: allow 15 minutes on a busy app, and
longer on a quiet one. In the same test, a web ACL left idle for over an hour still applied
the old setting to about half its requests, until steady traffic reached it.
No managed group samples requests: samples keep every header, unredacted, for 3 hours.

Why these defaults (DEVOPS-16642):
  * SizeRestrictions_BODY, NoUserAgent_HEADER and CrossSiteScripting_BODY are the managed
    rules most likely to match legitimate traffic for these apps: content and event bodies
    over 8 KB, server-to-server callers without a User-Agent, and markup in authored
    content. They stay counted; XSS is re-blocked by label outside exempt paths.
  * Bot Control's non-browser, fetcher and link-preview rules count, because API callers
    and chat link previews are expected traffic.
  * The rate rule counts by default: one integration or school NAT can send thousands of
    requests per 5 minutes.

Version pins: when a pin expires AWS falls back to the default version and refuses ACL
updates that keep the expired pin. Bump pins before expiry. A bump can rename labels and a
renamed label fails open, so re-check _REBLOCK_LABELS with
  aws wafv2 describe-managed-rule-group --vendor-name AWS --name <group> \
    --scope CLOUDFRONT --version-name <pin> --region us-east-1 --query 'AvailableLabels[].Name'
Labels below were checked at the pinned versions, both scopes, on 2026-12-12.

Expected preview noise on pulumi-aws 5 (DEVOPS-16654): every deploy shows the web ACL with
[diff: ~rules] and updates it, even when nothing changed. pulumi-aws 5 reads an empty
action block (count: {}, block: {}, none: {}) back as null, so state never matches the
code. The rules written are identical, so traffic is unaffected. The preview cannot tell
you whether rules really changed: check the app's code and stack config, and the changes
to this file since the app's last deploy. Do not add ignore_changes on rules: it would
also hide real changes, such as a switch to block. Upgrading the app to pulumi-aws 6.36.0
or later should remove the noise.
"""

import datetime
import ipaddress

import pulumi
import pulumi_aws as aws

MODES = ("off", "count", "block")
GROUP_MODES = ("count", "block")
ATTACH = ("cloudfront", "alb")
BODY_INSPECTION_LIMITS = ("KB_16", "KB_32", "KB_48", "KB_64")
_MIN_ALLOWLIST_PREFIXLEN = 16
# Long enough to tune an app, short enough that an opt-out can't be forgotten for a year.
MAX_QUERY_STRING_LOGGING_DAYS = 90

# Ordered as evaluated (the rate rule goes right after ip_reputation).
MANAGED_GROUPS = [
    {
        "key": "ip_reputation",
        "name": "AWSManagedRulesAmazonIpReputationList",
        "version": None,  # unversioned dynamic list
        "count_overrides": [],
        "allowlist_exempt": True,
        # Unsampled: console samples keep headers (cookies, bearer tokens) for 3 hours, with no
        # redaction, and a signed-in user behind a listed address matches too.
        "sampled": False,
    },
    {
        "key": "known_bad_inputs",
        "name": "AWSManagedRulesKnownBadInputsRuleSet",
        "version": "Version_1.26",
        "count_overrides": [],
        "sampled": False,  # as ip_reputation
    },
    {
        "key": "common",
        "name": "AWSManagedRulesCommonRuleSet",
        "version": "Version_1.23",
        # SizeRestrictions_BODY: content and event POSTs exceed 8 KB.
        # NoUserAgent_HEADER: integrations send no User-Agent.
        # CrossSiteScripting_BODY is counted through waf_reblocks, not here.
        "count_overrides": ["SizeRestrictions_BODY", "NoUserAgent_HEADER"],
        # Unsampled: authenticated requests match counted sub-rules, and console samples keep
        # headers (cookies, bearer tokens) for 3 hours. The redacted log is the record.
        "sampled": False,
    },
    {
        "key": "sqli",
        "name": "AWSManagedRulesSQLiRuleSet",
        "version": "Version_2.5",
        "count_overrides": [],
        "sampled": False,
    },
    {
        "key": "bot_control",
        "name": "AWSManagedRulesBotControlRuleSet",
        "version": "Version_2.1",
        "config": {"aws_managed_rules_bot_control_rule_set": {"inspection_level": "COMMON"}},
        "count_overrides": [
            # Server-to-server callers.
            "CategoryHttpLibrary",
            "SignalNonBrowserUserAgent",
            "SignalKnownBotDataCenter",
            "CategoryMonitoring",
            # Course-file fetchers and chat link previews (iMessage, Slack): expected
            # traffic, and blocking them gains nothing.
            "CategoryContentFetcher",
            "CategorySocialMedia",
        ],
        "sampled": False,
    },
]

GROUP_KEYS = ("ip_reputation", "rate", "known_bad_inputs", "common", "sqli", "bot_control")

# Sub-rule names per group at the pinned versions, so a typo fails at preview instead of
# shipping an override that matches nothing.
KNOWN_RULES = {
    "ip_reputation": ("AWSManagedIPReputationList", "AWSManagedReconnaissanceList", "AWSManagedIPDDoSList"),
    "known_bad_inputs": (
        "JavaDeserializationRCE_BODY", "JavaDeserializationRCE_URIPATH", "JavaDeserializationRCE_QUERYSTRING",
        "JavaDeserializationRCE_HEADER", "Host_localhost_HEADER", "PROPFIND_METHOD", "ExploitablePaths_URIPATH",
        "Log4JRCE_QUERYSTRING", "Log4JRCE_BODY", "Log4JRCE_URIPATH", "Log4JRCE_HEADER", "ReactJSRCE_BODY",
    ),
    "common": (
        "NoUserAgent_HEADER", "UserAgent_BadBots_HEADER", "SizeRestrictions_QUERYSTRING",
        "SizeRestrictions_Cookie_HEADER", "SizeRestrictions_BODY", "SizeRestrictions_URIPATH",
        "EC2MetaDataSSRF_BODY", "EC2MetaDataSSRF_COOKIE", "EC2MetaDataSSRF_URIPATH",
        "EC2MetaDataSSRF_QUERYARGUMENTS", "GenericLFI_QUERYARGUMENTS", "GenericLFI_URIPATH", "GenericLFI_BODY",
        "RestrictedExtensions_URIPATH", "RestrictedExtensions_QUERYARGUMENTS", "GenericRFI_QUERYARGUMENTS",
        "GenericRFI_BODY", "GenericRFI_URIPATH", "CrossSiteScripting_COOKIE",
        "CrossSiteScripting_QUERYARGUMENTS", "CrossSiteScripting_BODY", "CrossSiteScripting_URIPATH",
    ),
    "sqli": (
        "SQLi_QUERYARGUMENTS", "SQLi_BODY", "SQLi_COOKIE", "SQLi_URIPATH", "SQLiExtendedPatterns_QUERYARGUMENTS",
        "SQLiExtendedPatterns_BODY", "SQLiExtendedPatterns_URIPATH", "SQLiExtendedPatterns_HEADER",
    ),
    "bot_control": (
        "CategoryAdvertising", "CategoryArchiver", "CategoryContentFetcher", "CategoryEmailClient",
        "CategoryHttpLibrary", "CategoryLinkChecker", "CategoryMiscellaneous", "CategoryMonitoring",
        "CategoryScrapingFramework", "CategorySearchEngine", "CategorySecurity", "CategorySeo",
        "CategorySocialMedia", "CategoryAI", "SignalAutomatedBrowser", "SignalKnownBotDataCenter",
        "SignalNonBrowserUserAgent",
    ),
}

# Sub-rules that may be re-blocked by label: group key and the label the sub-rule adds.
# The label casing differs from the rule name (BODY vs Body), and a wrong label fails open.
_REBLOCK_LABELS = {
    "CrossSiteScripting_BODY": ("common", "awswaf:managed:aws:core-rule-set:CrossSiteScripting_Body"),
    "SQLi_QUERYARGUMENTS": ("sqli", "awswaf:managed:aws:sql-database:SQLi_QueryArguments"),
}
_REBLOCK_RULE_NAMES = {
    "CrossSiteScripting_BODY": "xss-body-reblock",
    "SQLi_QUERYARGUMENTS": "sqli-query-reblock",
}


def normalize_allowlist(cidrs):
    """WAF rejects bare IPs, and a wide mask inside a not_statement would switch the IP
    reputation and rate rules off for everyone, so both fail at preview."""
    out = []
    for raw in cidrs or ():
        entry = str(raw).strip()
        if not entry:
            continue
        if "/" not in entry:
            entry = f"{entry}/32"
        net = ipaddress.ip_network(entry, strict=False)
        if net.version != 4:
            raise ValueError(f"waf_allowlist_cidrs entry {entry!r} is IPv6; the ip set is IPv4 only")
        if net.prefixlen < _MIN_ALLOWLIST_PREFIXLEN:
            raise ValueError(
                f"waf_allowlist_cidrs entry {entry!r} is broader than /{_MIN_ALLOWLIST_PREFIXLEN}; "
                "a wide mask turns the exemption into an off switch"
            )
        out.append(str(net))
    return out


def _validate_prefixes(name, prefixes):
    seen = set()
    for prefix in prefixes:
        if not isinstance(prefix, str) or not prefix.startswith("/") or not prefix.endswith("/") or len(prefix) < 3:
            raise ValueError(
                f"{name} entry {prefix!r} must be a slash-wrapped, non-root path prefix like '/api/': "
                "'/' covers every path and a missing trailing slash also matches sibling routes"
            )
        if prefix in seen:
            raise ValueError(f"{name} entry {prefix!r} is duplicated")
        seen.add(prefix)


def resolve_settings(kwargs, config=None):
    """Settings for a stack: kwarg first, then Pulumi config, then the default."""
    config = config if config is not None else pulumi.Config()

    def pick(key, default, getter="get"):
        if kwargs.get(key) is not None:
            return kwargs[key]
        value = getattr(config, getter)(key)
        return default if value is None else value

    settings = {
        "mode": pick("waf_mode", "off"),
        "attach": pick("waf_attach", "cloudfront"),
        "group_modes": dict(pick("waf_group_modes", {}, "get_object")),
        "excluded_groups": list(pick("waf_excluded_groups", [], "get_object")),
        "count_rules": list(pick("waf_count_rules", [], "get_object")),
        "reblocks": dict(pick("waf_reblocks", {"CrossSiteScripting_BODY": []}, "get_object")),
        "bot_control_exempt_prefixes": list(pick("waf_bot_control_exempt_prefixes", [], "get_object")),
        "rate_limit": int(pick("waf_rate_limit", 10000)),
        "allowlist_cidrs": list(pick("waf_allowlist_cidrs", [], "get_object")),
        "body_inspection_limit": pick("waf_body_inspection_limit", "KB_16"),
        "log_retention_days": int(pick("waf_log_retention_days", 365)),
        "log_query_strings_until": pick("waf_log_query_strings_until", None),
    }
    validate_settings(settings)
    # Decided once, so the web ACL and its logging agree even if a deploy crosses midnight UTC.
    settings["mask_query_strings"] = masks_query_strings(settings)
    return settings


def validate_settings(s):
    if s["mode"] not in MODES:
        raise ValueError(f"waf_mode must be one of {MODES}, got {s['mode']!r}")
    if s["attach"] not in ATTACH:
        raise ValueError(f"waf_attach must be one of {ATTACH}, got {s['attach']!r}")
    for key, mode in s["group_modes"].items():
        if key not in GROUP_KEYS:
            raise ValueError(f"waf_group_modes key {key!r} is not one of {GROUP_KEYS}")
        if mode not in GROUP_MODES:
            raise ValueError(f"waf_group_modes[{key!r}] must be one of {GROUP_MODES}, got {mode!r}")
    for key in s["excluded_groups"]:
        if key not in GROUP_KEYS:
            raise ValueError(f"waf_excluded_groups entry {key!r} is not one of {GROUP_KEYS}")
    known = {r for rules in KNOWN_RULES.values() for r in rules}
    unknown = [r for r in s["count_rules"] if r not in known]
    if unknown:
        raise ValueError(f"waf_count_rules names no managed group defines at its pinned version: {unknown}")
    for rule, prefixes in s["reblocks"].items():
        if rule not in _REBLOCK_LABELS:
            raise ValueError(f"waf_reblocks supports {tuple(_REBLOCK_LABELS)}, got {rule!r}")
        _validate_prefixes(f"waf_reblocks[{rule!r}]", prefixes)
    _validate_prefixes("waf_bot_control_exempt_prefixes", s["bot_control_exempt_prefixes"])
    if s["body_inspection_limit"] not in BODY_INSPECTION_LIMITS:
        raise ValueError(f"waf_body_inspection_limit must be one of {BODY_INSPECTION_LIMITS}")
    if s["attach"] == "alb" and s["body_inspection_limit"] != "KB_16":
        raise ValueError("waf_body_inspection_limit applies to CloudFront only; an ALB inspects the first 8 KB")
    if not 10 <= s["rate_limit"] <= 2_000_000_000:
        raise ValueError("waf_rate_limit must be between 10 and 2,000,000,000 requests per 5 minutes")
    normalize_allowlist(s["allowlist_cidrs"])
    until = _query_string_logging_end(s)
    if until is not None and until > _today() + datetime.timedelta(days=MAX_QUERY_STRING_LOGGING_DAYS):
        raise ValueError(f"waf_log_query_strings_until {until} is more than "
                         f"{MAX_QUERY_STRING_LOGGING_DAYS} days ahead; pick a nearer end date")


def _today():
    return datetime.datetime.now(datetime.timezone.utc).date()


def _query_string_logging_end(settings):
    value = settings.get("log_query_strings_until")
    if value is None:
        return None
    try:
        return datetime.datetime.strptime(str(value), "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"waf_log_query_strings_until must be a date like 2027-01-31, got {value!r}") from None


def masks_query_strings(settings):
    """True unless the stack opted out and its end date has not passed. A past date masks again
    rather than failing, so an expired opt-out never stops a deploy."""
    until = _query_string_logging_end(settings)
    return until is None or _today() > until


def group_mode(settings, key):
    if key in settings["group_modes"]:
        return settings["group_modes"][key]
    if key == "rate":
        return "count"  # blocks only when a stack says so for its own traffic
    return "block" if settings["mode"] == "block" else "count"


def _path_match(search_string, constraint):
    return {
        "byte_match_statement": {
            "search_string": search_string,
            "field_to_match": {"uri_path": {}},
            "positional_constraint": constraint,
            "text_transformations": [
                {"priority": 0, "type": "URL_DECODE"},
                {"priority": 1, "type": "URL_DECODE"},
                {"priority": 2, "type": "NORMALIZE_PATH"},
            ],
        }
    }


def _path_prefix_statement(prefixes, include_collection=False):
    """Normalized path starts with any prefix. Decoded twice then normalized, so traversal
    spellings such as /api/../admin and /api/%252e%252e/admin do not inherit a match.

    include_collection also matches each prefix without its trailing slash, exactly, so
    '/api/messages/' covers the create route POST /api/messages and still not the sibling
    /api/messages_archive. Used for re-block exemptions, where create bodies matter."""
    matches = []
    for prefix in prefixes:
        matches.append(_path_match(prefix, "STARTS_WITH"))
        if include_collection:
            matches.append(_path_match(prefix.rstrip("/"), "EXACTLY"))
    return matches[0] if len(matches) == 1 else {"or_statement": {"statements": matches}}


def _action(mode):
    return {"block": {}} if mode == "block" else {"count": {}}


def _override_action(mode):
    return {"none": {}} if mode == "block" else {"count": {}}


def build_rules(namespace, settings, allowlist_arn):
    """Ordered rules as plain dicts (the provider accepts them; nested *Args names are long
    and unstable across provider versions). Pure, so tests assert on it directly."""
    excluded = set(settings["excluded_groups"])
    reblocks = {r: p for r, p in settings["reblocks"].items() if _REBLOCK_LABELS[r][0] not in excluded}
    not_allowlisted = {"not_statement": {"statements": [{"ip_set_reference_statement": {"arn": allowlist_arn}}]}}
    rules = []

    def add(rule):
        rule["priority"] = len(rules)
        rules.append(rule)

    def visibility(name, sampled):
        return {
            "cloudwatch_metrics_enabled": True,
            "metric_name": f"{namespace}-{name}"[:128],
            "sampled_requests_enabled": sampled,
        }

    for grp in MANAGED_GROUPS:
        key = grp["key"]
        if key not in excluded:
            overrides = list(grp["count_overrides"])
            overrides += [r for r in settings["count_rules"] if r in KNOWN_RULES[key] and r not in overrides]
            overrides += [r for r in reblocks if _REBLOCK_LABELS[r][0] == key and r not in overrides]
            statement = {"name": grp["name"], "vendor_name": "AWS"}
            if grp["version"]:
                statement["version"] = grp["version"]
            if grp.get("config"):
                statement["managed_rule_group_configs"] = [grp["config"]]
            if overrides:
                statement["rule_action_overrides"] = [{"name": n, "action_to_use": {"count": {}}} for n in overrides]
            scope = []
            if grp.get("allowlist_exempt"):
                scope.append(not_allowlisted)
            if key == "bot_control" and settings["bot_control_exempt_prefixes"]:
                scope.append({"not_statement": {"statements": [
                    _path_prefix_statement(settings["bot_control_exempt_prefixes"])]}})
            if len(scope) == 1:
                statement["scope_down_statement"] = scope[0]
            elif scope:
                statement["scope_down_statement"] = {"and_statement": {"statements": scope}}
            add({
                "name": grp["name"],
                "override_action": _override_action(group_mode(settings, key)),
                "statement": {"managed_rule_group_statement": statement},
                "visibility_config": visibility(grp["name"], grp.get("sampled", False)),
            })
        if key == "ip_reputation" and "rate" not in excluded:
            add({
                "name": "rate-per-ip",
                "action": _action(group_mode(settings, "rate")),
                "statement": {"rate_based_statement": {
                    "limit": settings["rate_limit"],
                    "aggregate_key_type": "IP",
                    "scope_down_statement": not_allowlisted,
                }},
                # Unsampled: in count mode this matches heavy legitimate callers too.
                "visibility_config": visibility("rate-per-ip", False),
            })

    # WAF cannot path-scope a managed sub-rule, but a counted sub-rule still adds its label,
    # and a later rule can block on that label outside the exempt prefixes. Each re-block
    # follows its group's mode, so it counts until the group blocks.
    for rule, prefixes in reblocks.items():
        group_key, label = _REBLOCK_LABELS[rule]
        match = {"label_match_statement": {"scope": "LABEL", "key": label}}
        statement = (
            {"and_statement": {"statements": [
                match, {"not_statement": {"statements": [_path_prefix_statement(prefixes, include_collection=True)]}}]}}
            if prefixes else match
        )
        add({
            "name": _REBLOCK_RULE_NAMES[rule],
            "action": _action(group_mode(settings, group_key)),
            "statement": statement,
            "visibility_config": visibility(_REBLOCK_RULE_NAMES[rule], False),
        })
    return rules


def _web_acl_supports_association_config():
    import inspect
    return "association_config" in inspect.signature(aws.wafv2.WebAcl._internal_init).parameters


# Header values kept out of the log, both in the request record and in rule match details.
# referer: a page opened from a token link (a Devise reset or confirmation email) sends its
# full URL, token included, on the requests it makes next.
SECRET_HEADERS = ["authorization", "cookie", "x-api-key", "proxy-authorization", "referer"]

# Query arguments that carry sign-in or session secrets (OAuth codes and state, tokens). Used
# only while waf_log_query_strings_until keeps the rest of the query string in the log.
# AWS limits data protection to 30 items, which its docs don't mention: it rejected 3 entries
# with 30 keys and accepted 3 with 27. data_protection_config() counts entries plus keys, the
# strictest reading, and stays one below the limit (DATA_PROTECTION_ITEM_BUDGET).
# code_verifier, refresh_token and client_assertion are left out because OAuth and PKCE send
# them only in the token request's POST body, which BODY already protects. client_secret
# belongs there too but is kept, because clients do put it in a query string by mistake.
# RelayState is left out because it is an opaque return value, not a credential.
SECRET_QUERY_ARGUMENTS = [
    # OAuth 2.0 and OpenID Connect
    "code", "state", "token", "access_token", "id_token", "id_token_hint",
    "client_secret",
    # SAML redirect binding
    "SAMLRequest", "SAMLResponse",
    # Devise token links
    "reset_password_token", "confirmation_token", "unlock_token", "invitation_token",
    # Generic credentials and signed links
    "password", "secret", "api_key", "key", "signature", "sig", "jwt", "session",
]


DATA_PROTECTION_ITEM_BUDGET = 29


def _web_acl_supports_data_protection():
    import inspect
    return "data_protection_config" in inspect.signature(aws.wafv2.WebAcl._internal_init).parameters


def redacted_fields(settings):
    """What the log's request record leaves out. Works on every pulumi-aws the apps use."""
    fields = [{"single_header": {"name": h}} for h in SECRET_HEADERS]
    return [{"query_string": {}}, *fields] if settings["mask_query_strings"] else fields


def data_protection_config(settings):
    """Web ACL data protection: the body, SECRET_HEADERS and the query string (or, while the
    stack logs query strings, SECRET_QUERY_ARGUMENTS) read REDACTED in WAF logs and samples."""
    query = ({"field_type": "QUERY_STRING"} if settings["mask_query_strings"]
             else {"field_type": "SINGLE_QUERY_ARGUMENT", "field_keys": list(SECRET_QUERY_ARGUMENTS)})
    protections = [
        {"field": {"field_type": "BODY"}, "action": "SUBSTITUTION"},
        {"field": {"field_type": "SINGLE_HEADER", "field_keys": list(SECRET_HEADERS)}, "action": "SUBSTITUTION"},
        {"field": query, "action": "SUBSTITUTION"},
    ]
    items = len(protections) + sum(len(p["field"].get("field_keys") or []) for p in protections)
    if items > DATA_PROTECTION_ITEM_BUDGET:
        raise ValueError(f"WAF data protection has {items} items (entries plus keys); keep it to "
                         f"{DATA_PROTECTION_ITEM_BUDGET} or fewer. AWS rejected 33 and reports the limit as 30")
    return {"data_protections": protections}


def association_config(limit):
    """Body bytes CloudFront forwards to WAF. KB_16 is the default and is omitted."""
    if limit == "KB_16":
        return None
    return {"request_bodies": [{"cloudfronts": [{"default_size_inspection_limit": limit}]}]}


def log_group_name(namespace, attach):
    # WAF requires the aws-waf-logs- prefix. The suffix keeps every group under the one shared
    # CloudWatch Logs resource policy per region (aws-waf-logs-*-edge, aws-waf-logs-*-alb),
    # which the platform account baseline owns: accounts may hold only 10 such policies per
    # region, so apps must not create their own.
    return f"aws-waf-logs-{namespace}-{'edge' if attach == 'cloudfront' else 'alb'}"


def logging_filter(settings):
    """Log filter for the ACL, or None to log every request.

    While any managed group is counted as a whole (override action Count), log everything:
    AWS documents that a COUNT action condition matches Count rules and rule-level Count
    overrides, but not whether it matches a rule inside a group whose override action is
    Count. The count window is when those records matter most, so it must not depend on that.
    Once every included group blocks, keep only blocked or counted requests, so log volume
    tracks matches rather than total traffic (allowed traffic stays in the AllowedRequests
    metric). The rate rule is a plain Count rule, which COUNT is documented to match.
    """
    excluded = set(settings["excluded_groups"])
    included = [g["key"] for g in MANAGED_GROUPS if g["key"] not in excluded]
    if any(group_mode(settings, key) == "count" for key in included):
        return None
    return {
        "default_behavior": "DROP",
        "filters": [{
            "behavior": "KEEP",
            "requirement": "MEETS_ANY",
            "conditions": [
                {"action_condition": {"action": "BLOCK"}},
                {"action_condition": {"action": "COUNT"}},
                {"action_condition": {"action": "EXCLUDED_AS_COUNT"}},
            ],
        }],
    }


class EdgeWaf(pulumi.ComponentResource):
    """Web ACL, allowlist ip set and redacted CloudWatch logging for one app.

    cloudfront: pass ``web_acl.arn`` as the distribution's ``web_acl_id``; resources go to
    us-east-1 through ``provider``. alb: pass ``load_balancer_arn`` and the ACL is associated
    with it in the stack's own region.
    """

    def __init__(self, name, namespace, settings, tags, provider=None, load_balancer_arn=None, opts=None):
        super().__init__("strongmind:global_build:commons:edge_waf", name, None, opts)
        cloudfront = settings["attach"] == "cloudfront"
        scope = "CLOUDFRONT" if cloudfront else "REGIONAL"
        child = pulumi.ResourceOptions(parent=self, provider=provider) if provider else pulumi.ResourceOptions(parent=self)
        suffix = "edge" if cloudfront else "alb"

        self.allowlist = aws.wafv2.IpSet(
            f"{name}-allowlist",
            name=f"{namespace}-{suffix}-waf-allowlist"[:128],
            description=f"IP reputation and rate rule exemptions for {namespace}",
            scope=scope,
            ip_address_version="IPV4",
            addresses=normalize_allowlist(settings["allowlist_cidrs"]),
            tags=tags,
            opts=child,
        )

        # Apps pin pulumi-aws 5.x, whose WebAcl has no association_config argument at all,
        # so pass it only when a stack raises the body limit (validated as 6.x-only below).
        acl_extra = {}
        assoc = association_config(settings["body_inspection_limit"]) if cloudfront else None
        if assoc is not None:
            if not _web_acl_supports_association_config():
                raise ValueError(
                    "waf_body_inspection_limit above KB_16 needs pulumi-aws 6 or later "
                    "(WebAcl association_config); this stack installs an older pulumi-aws"
                )
            acl_extra["association_config"] = assoc
        if _web_acl_supports_data_protection():
            acl_extra["data_protection_config"] = data_protection_config(settings)
        else:
            pulumi.log.warn(
                f"WAF {namespace}: no log data protection. It needs pulumi-aws 6.81.0 or later; "
                "until then, text a SQL injection or XSS rule matches in the request body can "
                "appear in the WAF log's rule match details"
                + ("." if settings["mask_query_strings"] else
                   ", and query strings are logged in full, sign-in codes and tokens included."),
                resource=self,
            )

        self.web_acl = aws.wafv2.WebAcl(
            f"{name}-acl",
            name=f"{namespace}-{suffix}-waf"[:128],
            description=f"{scope} WAF for {namespace}, mode {settings['mode']}",
            scope=scope,
            default_action={"allow": {}},
            rules=self.allowlist.arn.apply(lambda arn: build_rules(namespace, settings, arn)),
            **acl_extra,
            visibility_config={
                "cloudwatch_metrics_enabled": True,
                "metric_name": f"{namespace}-{suffix}-waf"[:128],
                # Unsampled: ACL-level sampling covers default-action requests, most of them
                # authenticated, and log redaction does not apply to samples.
                "sampled_requests_enabled": False,
            },
            tags=tags,
            opts=child,
        )

        self.log_group = aws.cloudwatch.LogGroup(
            f"{name}-logs",
            name=log_group_name(namespace, settings["attach"]),
            retention_in_days=settings["log_retention_days"],
            tags=tags,
            opts=child,
        )

        self.logging = aws.wafv2.WebAclLoggingConfiguration(
            f"{name}-logging",
            resource_arn=self.web_acl.arn,
            log_destination_configs=[self.log_group.arn],
            redacted_fields=redacted_fields(settings),
            logging_filter=logging_filter(settings),
            opts=pulumi.ResourceOptions.merge(child, pulumi.ResourceOptions(depends_on=[self.log_group])),
        )

        self.association = None
        if not cloudfront:
            if load_balancer_arn is None:
                raise ValueError("waf_attach 'alb' needs the app's load balancer")
            self.association = aws.wafv2.WebAclAssociation(
                f"{name}-association",
                resource_arn=load_balancer_arn,
                web_acl_arn=self.web_acl.arn,
                opts=child,
            )

        self.register_outputs({"web_acl_arn": self.web_acl.arn})
