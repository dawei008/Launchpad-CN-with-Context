"""Static checks on the optional console NLB template
(`infra/ec2/launchpad-console-nlb.yaml`).

Plain CloudFormation, parsed with the same multi-constructor YAML loader as
`test_ec2_template.py`. cfn-lint (in `make verify`) says whether the template is *valid*;
these assertions say whether it is *safe* for a monitored account and keeps to its
design: exactly one listener, on `ListenerPort` (never 80/443), the
`0.0.0.0/0` ingress existing ONLY under the `OpenToInternet` access mode (both modes are
evaluated through the template's own Conditions), the host security group admitting only
the NLB, and no `arn:aws:` / Global DNS-suffix literal.
"""

import re
from pathlib import Path

import yaml

TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "ec2" / "launchpad-console-nlb.yaml"

# a host stack's outputs - stand-ins for real values
LIVE_PARAMS = {
    "VpcId": "vpc-00000000000000008",
    "PublicSubnetId": "subnet-00000000000000006",
    "InstanceId": "i-00000000000000003",
    "InstanceSecurityGroupId": "sg-00000000000000005",
    # the console address of the addresses stack (platform/addresses), documentation values
    "EipAllocationId": "eipalloc-0123456789abcdef0",
    "StaticIpAddress": "203.0.113.20",
}


def _cfn_multi_constructor(loader: yaml.SafeLoader, tag_suffix: str, node):
    tag = "Ref" if tag_suffix == "Ref" else f"Fn::{tag_suffix}"
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node)
    else:
        value = loader.construct_mapping(node)
    return {tag: value}


class _CfnLoader(yaml.SafeLoader):
    pass


_CfnLoader.add_multi_constructor("!", _cfn_multi_constructor)


def _load() -> dict:
    return yaml.load(TEMPLATE_PATH.read_text(encoding="utf-8"), Loader=_CfnLoader)


def _resources_of_type(template: dict, type_: str) -> list[dict]:
    live = _Conditions(template, LIVE_PARAMS).live_resources(template)
    return [r for r in live.values() if r["Type"] == type_]


class _Conditions:
    """Evaluate the template's Conditions for a given parameter set - the subset of
    intrinsic functions the template uses (Ref, Equals, And, Or, Not, Condition,
    Select, Split, Join). Parameter defaults apply when a value is not given."""

    def __init__(self, template: dict, params: dict[str, str]):
        self.conditions = template["Conditions"]
        self.params = {}
        for name, spec in template["Parameters"].items():
            self.params[name] = params.get(name, spec.get("Default"))

    def _eval(self, expr):
        if not isinstance(expr, dict):
            return expr
        [(fn, arg)] = expr.items()
        if fn == "Ref":
            return self.params[arg]
        if fn in ("Fn::Condition", "Condition"):
            return self.active(arg)
        if fn == "Fn::Equals":
            a, b = (self._eval(x) for x in arg)
            return str(a) == str(b)
        if fn == "Fn::Not":
            return not self._eval(arg[0])
        if fn == "Fn::And":
            return all(self._eval(x) for x in arg)
        if fn == "Fn::Or":
            return any(self._eval(x) for x in arg)
        if fn == "Fn::Join":
            sep, items = arg
            return sep.join(str(self._eval(x)) for x in self._eval_list(items))
        if fn == "Fn::Split":
            sep, value = arg
            return str(self._eval(value)).split(sep)
        if fn == "Fn::Select":
            index, items = arg
            return self._eval_list(items)[int(self._eval(index))]
        raise AssertionError(f"unsupported intrinsic in a Condition: {fn}")

    def _eval_list(self, items):
        value = self._eval(items) if isinstance(items, dict) else items
        assert isinstance(value, list), items
        return value

    def active(self, name: str) -> bool:
        return bool(self._eval(self.conditions[name]))

    def live_resources(self, template: dict) -> dict[str, dict]:
        return {
            name: res for name, res in template["Resources"].items()
            if "Condition" not in res or self.active(res["Condition"])
        }


def test_no_partition_or_global_suffix_literals():
    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    assert "arn:aws:" not in text
    assert not re.search(r"\.amazonaws\.com([^.]|$)", text)


def test_exactly_one_listener_on_listener_port_tcp_passthrough():
    template = _load()
    [listener] = _resources_of_type(template, "AWS::ElasticLoadBalancingV2::Listener")
    props = listener["Properties"]
    assert "Condition" not in listener
    assert props["Protocol"] == "TCP"  # TLS passthrough: the host's self-signed cert stays
    assert props["Port"] == {"Ref": "ListenerPort"}
    assert "Certificates" not in props
    [action] = props["DefaultActions"]
    assert action == {"Type": "forward", "TargetGroupArn": {"Ref": "TargetGroup"}}
    assert template["Parameters"]["ListenerPort"]["Default"] == 8443
    # no literal 80/443 port anywhere in a listener or a security-group rule
    for res in template["Resources"].values():
        props = res.get("Properties", {})
        for key in ("Port", "FromPort", "ToPort"):
            assert props.get(key) not in (80, 443, 8080, "80", "443", "8080"), res


def test_rules_refuse_icp_gated_ports_and_use_only_rule_functions():
    """CloudFormation Rules support only Fn::And/Contains/EachMemberEquals/EachMemberIn/
    Equals/If/Not/Or/RefAll/ValueOf/ValueOfAll (+ Ref) - cfn-lint does NOT flag Select/Join/
    Split there, so this guards the deployability of the Rules block."""
    template = _load()
    rules = template["Rules"]
    text = str(rules["ListenerPortIsNotIcpGated"])
    for port in ("80", "443", "8080"):
        assert port in text
    assert set(rules) == {"ListenerPortIsNotIcpGated", "AllowlistNeedsItsCidrs"}
    allowed = {
        "Fn::And", "Fn::Contains", "Fn::EachMemberEquals", "Fn::EachMemberIn", "Fn::Equals",
        "Fn::If", "Fn::Not", "Fn::Or", "Fn::RefAll", "Fn::ValueOf", "Fn::ValueOfAll", "Ref",
    }

    def functions(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key.startswith("Fn::") or key == "Ref":
                    yield key
                yield from functions(value)
        elif isinstance(node, list):
            for value in node:
                yield from functions(value)

    assert set(functions(rules)) <= allowed, set(functions(rules)) - allowed


def test_allowed_cidrs_pattern_caps_the_list_at_four_and_refuses_any_zero_prefix():
    """A String with an AllowedPattern, not a CommaDelimitedList: Rules cannot count list
    members, so the cap and the /0 refusal both live in the pattern."""
    template = _load()
    param = template["Parameters"]["AllowedCidrs"]
    assert param["Type"] == "String"
    regex = re.compile(param["AllowedPattern"])
    assert regex.match("203.0.113.10/32")
    assert regex.match("203.0.113.10/32,10.0.0.0/8,192.168.1.0/24,172.16.0.0/12")
    assert regex.match("")           # the default: no allowlist (rule AllowlistNeedsItsCidrs)
    assert not regex.match(",") and not regex.match("203.0.113.10/32,")
    assert not regex.match("1.1.1.1/32,2.2.2.2/32,3.3.3.3/32,4.4.4.4/32,5.5.5.5/32")  # a fifth
    assert not regex.match("0.0.0.0/0")
    assert not regex.match("1.2.3.4/32,0.0.0.0/0")
    assert not regex.match("1.2.3.4/0")
    assert not regex.match("1.2.3.4/32,")
    assert param["Default"] == "" and regex.match(param["Default"])


def test_world_ingress_exists_only_in_open_to_internet_mode():
    """The 0.0.0.0/0 rule is the user's deliberate choice (AccessMode=OpenToInternet, the
    default); under AllowedCidrs it must not exist, and the CIDR rules must not exist under
    OpenToInternet. Evaluated through the template's own Conditions, both modes."""
    template = _load()
    world_rules = {
        name for name, res in template["Resources"].items()
        if res.get("Properties", {}).get("CidrIp") == "0.0.0.0/0"
    }
    assert world_rules == {"NlbIngressOpen"}
    assert template["Resources"]["NlbIngressOpen"]["Properties"]["GroupId"] == {
        "Ref": "NlbSecurityGroup"
    }
    assert template["Parameters"]["AccessMode"]["Default"] == "OpenToInternet"

    open_mode = _Conditions(template, {**LIVE_PARAMS, "AccessMode": "OpenToInternet"})
    live = open_mode.live_resources(template)
    assert "NlbIngressOpen" in live
    assert not any(name.startswith("NlbIngressCidr") for name in live)
    assert "InstanceIngressFromNlb" in live

    one_cidr = _Conditions(
        template, {**LIVE_PARAMS, "AccessMode": "AllowedCidrs", "AllowedCidrs": "203.0.113.10/32"},
    )
    live = one_cidr.live_resources(template)
    assert "NlbIngressOpen" not in live
    assert {n for n in live if n.startswith("NlbIngressCidr")} == {"NlbIngressCidr1"}

    three = _Conditions(template, {
        **LIVE_PARAMS, "AccessMode": "AllowedCidrs",
        "AllowedCidrs": "203.0.113.10/32,10.0.0.0/8,192.168.1.0/24",
    })
    live = three.live_resources(template)
    assert {n for n in live if n.startswith("NlbIngressCidr")} == {
        "NlbIngressCidr1", "NlbIngressCidr2", "NlbIngressCidr3"
    }
    cidr_rules = ("NlbIngressCidr1", "NlbIngressCidr2", "NlbIngressCidr3", "NlbIngressCidr4")
    for i, res in enumerate(cidr_rules):
        assert template["Resources"][res]["Properties"]["CidrIp"] == {
            "Fn::Select": [i, {"Fn::Split": [",", {"Ref": "AllowedCidrs"}]}]
        }


def test_the_nlb_always_carries_its_own_security_group():
    """There is no mode without a security group on the NLB: nothing else could enforce an
    allowlist, and the host admits that group only."""
    template = _load()
    assert "NlbSecurityGroupMode" not in template["Parameters"]
    assert "PublicSubnetCidr" not in template["Parameters"]
    [alb] = _resources_of_type(template, "AWS::ElasticLoadBalancingV2::LoadBalancer")
    assert alb["Properties"]["SecurityGroups"] == [{"Ref": "NlbSecurityGroup"}]
    assert "Condition" not in template["Resources"]["NlbSecurityGroup"]


def test_host_security_group_gets_only_nlb_sourced_rules_and_is_never_declared():
    template = _load()
    host_rules = [
        (name, res) for name, res in template["Resources"].items()
        if res["Type"] == "AWS::EC2::SecurityGroupIngress"
        and res["Properties"]["GroupId"] == {"Ref": "InstanceSecurityGroupId"}
    ]
    assert {name for name, _ in host_rules} == {"InstanceIngressFromNlb"}
    from_nlb = template["Resources"]["InstanceIngressFromNlb"]["Properties"]
    assert from_nlb["SourceSecurityGroupId"] == {"Ref": "NlbSecurityGroup"}
    assert from_nlb["FromPort"] == from_nlb["ToPort"] == {"Ref": "InstancePort"}
    assert "CidrIp" not in from_nlb
    # the only SecurityGroup resource is the NLB's own - the host's is never rewritten
    [sg] = _resources_of_type(template, "AWS::EC2::SecurityGroup")
    assert "Condition" not in sg
    assert "SecurityGroupIngress" not in sg["Properties"]
    [egress] = sg["Properties"]["SecurityGroupEgress"]
    assert egress["DestinationSecurityGroupId"] == {"Ref": "InstanceSecurityGroupId"}
    assert egress["FromPort"] == egress["ToPort"] == {"Ref": "InstancePort"}
    assert "CidrIp" not in egress


def test_the_console_port_is_the_only_port_the_stack_opens_in_every_mode():
    # The stack has no plaintext entry: whatever the parameters, there is exactly one
    # listener and one target group (TLS passthrough, HTTPS health check), and every
    # security-group rule the stack owns is on ListenerPort / InstancePort.
    template = _load()
    port_params = {
        name for name, param in template["Parameters"].items() if param["Type"] == "Number"
    }
    assert port_params == {"InstancePort", "ListenerPort"}
    for resource in template["Resources"].values():
        assert resource["Type"] not in (
            "AWS::ElasticLoadBalancingV2::Listener", "AWS::ElasticLoadBalancingV2::TargetGroup",
        ) or "Condition" not in resource
    for params in (
        LIVE_PARAMS,
        {**LIVE_PARAMS, "AccessMode": "AllowedCidrs", "AllowedCidrs": "198.51.100.0/24"},
    ):
        live = _Conditions(template, params).live_resources(template)
        by_type: dict[str, list[dict]] = {}
        for resource in live.values():
            by_type.setdefault(resource["Type"], []).append(resource["Properties"])
        [listener] = by_type["AWS::ElasticLoadBalancingV2::Listener"]
        assert listener["Port"] == {"Ref": "ListenerPort"}
        [group] = by_type["AWS::ElasticLoadBalancingV2::TargetGroup"]
        assert group["Port"] == {"Ref": "InstancePort"}
        assert group["HealthCheckProtocol"] == "HTTPS"
        for rule in by_type["AWS::EC2::SecurityGroupIngress"]:
            assert rule["FromPort"] == rule["ToPort"]
            assert rule["FromPort"] in ({"Ref": "ListenerPort"}, {"Ref": "InstancePort"})
        assert "AWS::EC2::SecurityGroupEgress" not in by_type


def test_static_ip_is_handed_in_never_allocated_and_mapped_onto_the_single_subnet():
    template = _load()
    # the address belongs to the addresses stack: this stack allocates none in any mode, so
    # re-creating the stack can neither move the console nor leak an Elastic IP
    for params in (LIVE_PARAMS, {**LIVE_PARAMS, "AccessMode": "AllowedCidrs",
                                 "AllowedCidrs": "203.0.113.10/32"}):
        live = _Conditions(template, params).live_resources(template)
        assert not [r for r in live.values() if r["Type"] in (
            "AWS::EC2::EIP", "AWS::EC2::EIPAssociation")]
    assert not any(r["Type"] == "AWS::EC2::EIP" for r in template["Resources"].values())
    [nlb] = _resources_of_type(template, "AWS::ElasticLoadBalancingV2::LoadBalancer")
    props = nlb["Properties"]
    assert props["Type"] == "network"
    assert props["Scheme"] == "internet-facing"
    assert props["IpAddressType"] == "ipv4"
    assert "Subnets" not in props
    assert props["SubnetMappings"] == [{
        "SubnetId": {"Ref": "PublicSubnetId"},
        "AllocationId": {"Ref": "EipAllocationId"},
    }]
    attrs = {a["Key"]: a["Value"] for a in props["LoadBalancerAttributes"]}
    assert attrs["deletion_protection.enabled"] == "false"
    assert attrs["access_logs.s3.enabled"] == "false"
    assert "Name" not in props
    # the stack creates no network it does not own
    owned_elsewhere = (
        "AWS::EC2::VPC", "AWS::EC2::Subnet", "AWS::EC2::InternetGateway", "AWS::EC2::Route",
    )
    for type_ in owned_elsewhere:
        assert _resources_of_type(template, type_) == [], type_


def test_the_existing_address_is_required_and_shape_checked():
    params = _load()["Parameters"]
    allocation, address = params["EipAllocationId"], params["StaticIpAddress"]
    # required: no Default, so a create without the address is refused by CloudFormation
    assert "Default" not in allocation and "Default" not in address
    assert allocation["Type"] == address["Type"] == "String"
    allocation_ok = re.compile(allocation["AllowedPattern"])
    for good in ("eipalloc-0123456789abcdef0", "eipalloc-01234567"):
        assert allocation_ok.fullmatch(good), good
    for bad in ("", "eipalloc-", "eipalloc-XYZ", "eni-0123456789abcdef0", "203.0.113.20",
                "eipalloc-0123456789abcdef0,eipalloc-0123456789abcdef1"):
        assert not allocation_ok.fullmatch(bad), bad
    address_ok = re.compile(address["AllowedPattern"])
    for good in ("203.0.113.20", "0.0.0.0", "255.255.255.255", "198.51.100.9"):
        assert address_ok.fullmatch(good), good
    for bad in ("", "203.0.113", "203.0.113.256", "203.0.113.20/32", "console.example.com",
                "https://203.0.113.20:8443", "203.0.113.20:8443"):
        assert not address_ok.fullmatch(bad), bad


def test_target_group_health_checks_the_console_api_without_client_ip_preservation():
    template = _load()
    [group] = _resources_of_type(template, "AWS::ElasticLoadBalancingV2::TargetGroup")
    props = group["Properties"]
    assert props["TargetType"] == "instance"
    assert props["Protocol"] == "TCP"
    assert props["Port"] == {"Ref": "InstancePort"}
    assert props["Targets"] == [{"Id": {"Ref": "InstanceId"}, "Port": {"Ref": "InstancePort"}}]
    assert props["HealthCheckProtocol"] == "HTTPS"
    assert props["HealthCheckPath"] == "/api/health"
    assert props["HealthCheckPort"] == "traffic-port"
    assert props["Matcher"] == {"HttpCode": "200"}
    attrs = {a["Key"]: a["Value"] for a in props["TargetGroupAttributes"]}
    assert attrs["preserve_client_ip.enabled"] == "false"  # so the host trusts the NLB SG only
    assert attrs["deregistration_delay.timeout_seconds"] == "30"


def test_outputs_and_parameters_carry_no_secret_and_name_the_fixed_entry():
    template = _load()
    outputs = template["Outputs"]
    for key in ("StaticIp", "EipAllocationId", "NlbDnsName", "ConsoleUrl", "SecurityGroupId",
                "TargetGroupArn"):
        assert key in outputs
    # the outputs repeat the address handed in; nothing reads it from a resource of this stack
    assert outputs["StaticIp"]["Value"] == {"Ref": "StaticIpAddress"}
    assert outputs["EipAllocationId"]["Value"] == {"Ref": "EipAllocationId"}
    assert outputs["ConsoleUrl"]["Value"] == {
        "Fn::Sub": "https://${StaticIpAddress}:${ListenerPort}",
    }
    assert not [key for key, output in outputs.items() if "http://" in str(output)]
    assert "Condition" not in outputs["SecurityGroupId"]
    for name, param in template["Parameters"].items():
        assert "NoEcho" not in param, name
        assert "Password" not in name and "Key" not in name and "Secret" not in name, name
    # no default allowlist: empty unless named, and named whenever the allowlist mode is on
    assert template["Parameters"]["AllowedCidrs"]["Default"] == ""
    rule = template["Rules"]["AllowlistNeedsItsCidrs"]
    assert rule["RuleCondition"] == {"Fn::Equals": [{"Ref": "AccessMode"}, "AllowedCidrs"]}
    assert rule["Assertions"][0]["Assert"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "AllowedCidrs"}, ""]}],
    }
