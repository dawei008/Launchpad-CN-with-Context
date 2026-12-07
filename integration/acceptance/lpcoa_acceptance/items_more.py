"""权限边界、保留策略的只读检查、平台功能和接入的检查：37 到 43。

- 37 成员之间
- 38 没有任何 COA 授权的控制台用户：平台的列表都是 403，只读得到自己的（空的）授权
- 39 保留和保护的成套只读读回
- 40 控制台主机的网络面和角色
- 41 带工具和记忆的 Agent、它的追踪、成员之间看不到对方的对话
- 42 COA 服务身份的令牌声明
- 43 两种 Harness 挂着 COA 的工具各答一遍夹具里的题

39、40 只发只读调用。41、43 要建 Agent（各一次或两次构建）。
"""

from __future__ import annotations

import ipaddress
import json
import urllib.parse
from typing import Any

from . import idp
from .console import ConsoleError
from .evidence import Item
from .http import origin_of
from .items import (
    AGENT_QUESTIONS,
    HOST_SURFACE,
    MEMBERS,
    NO_GRANT,
    PLATFORM,
    PROTECTION,
    SERVICE_TOKEN,
    Context,
    _model_row,
    delete_agent,
)

DEPLOY_PERMISSION = "agents.deploy"
#: 没有这项权限的人去建 Agent 时控制台的回答（launchpad/backend/app/routers/auth.py）。
PERMISSION_REQUIRED = "auth.permission_required"
#: 带数据的 COA 栈；Launchpad 的主机栈另外给名字。
DATA_STACKS = ("storage", "identity", "authnz", "namespace", "sources", "serve", "metric-service", "ontology")
RETENTION_DAYS = 90
SPANS_LOG_GROUP = "aws/spans"
#: 41 项挂的工具是网关上 COA 目标的只读工具（平台不自带样例工具），问的是 ``--agent-questions`` 的第一题，
#: 回答里要有那一题的值。在别人读到的东西里找对话的字时，太短的值（比如个位数）会撞上应答里无关的数字，不找。
MIN_WORD = 4
MEMORY_FACT = "teal"
SERVICE_AUDIENCE = "coa-mcp-service"
#: 替用户取的令牌才有的受众（控制台登录、数据页面、Agent 替用户调 COA）：服务身份的令牌不能带其中任何一个。
USER_AUDIENCES = frozenset({"launchpad-web", "coa-console", "coa-mcp-delegated"})
SERVICE_TOKEN_SECONDS = 300
HARNESS_TEMPLATES = ("launchpad", "deepseek")


def _pages(call: Any, key: str, **arguments: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    token = None
    while True:
        answer = call(**arguments, **({"NextToken": token} if token else {}))
        rows += answer.get(key) or []
        token = answer.get("NextToken")
        if not token:
            return rows


# ---- 37 成员之间 ---------------------------------------------------------------------------


def members(ctx: Context) -> None:
    workspace = ctx.args.console_workspace
    with ctx.item(MEMBERS) as it:
        first, first_account, first_row = ctx.ready_member("a")
        second, _, second_row = ctx.ready_member("b")
        admin = ctx.admin()

        credential = ctx.paired(it, first, first_account, f"{ctx.key_name}-a")
        mine = [row.get("id") for row in first.list_credentials()]
        theirs = [row.get("id") for row in second.list_credentials(everyone=True)]  # 成员要"所有人的"也只给自己的
        it.check("credentials.listed_to_their_owner_only", len(mine) == 1 and not set(mine) & set(theirs), {"owner sees": len(mine), "other sees": len(theirs)})
        refused = second.revoke_credential(str(mine[0])) if mine else None
        it.check("credentials.another_member_cannot_revoke_one", refused == 404 and first.v1_status(credential) == 200, {"revoke by the other member": refused})
        users = {"list": second.status_of("/api/users"), "change": second.call("PATCH", f"/api/users/{first_row['id']}", {"role": "admin"}).status,
                 "delete": second.call("DELETE", f"/api/users/{first_row['id']}").status}
        it.check("users_api.closed_to_members", set(users.values()) == {403}, users)
        it.check("users_api.the_other_account_is_untouched", (admin.find_user(first_row["email"]) or {}).get("role") == "member")

        # 撤销工作区授权：下一个请求就够不着这个工作区的东西；还回去就恢复
        admin.patch_user(second_row["id"], {"workspace_ids": []})
        try:
            without = second.call("GET", "/api/agents")
            it.check("workspace.revoked_grant_is_gone_at_the_next_request", without.status == 403, {"status": without.status, "code": without.code})
            it.check("workspace.the_other_member_is_unaffected", first.status_of("/api/agents") == 200)
        finally:
            admin.patch_user(second_row["id"], {"workspace_ids": [workspace]})
        it.check("workspace.granted_again_works_again", second.status_of("/api/agents") == 200)

        # 谁能建 Agent：管理员给谁授了这项权限谁就能建，不设名单。新批准的成员默认是业务用户：权限表里这一项
        # 是 False，真去建也被拒；请求体是空的，就算没被拒也建不出东西（控制台会答 422）
        granted = (first_row.get("permissions") or {}).get(DEPLOY_PERMISSION)
        it.check("agent_builders.a_newly_approved_member_is_not_one", granted is False, {"agents.deploy of a member approved by this run": granted})
        attempt = second.call("POST", "/api/agents", {})
        it.check("agent_builders.a_member_without_the_grant_is_refused_when_building", (attempt.status, attempt.code) == (403, PERMISSION_REQUIRED),
                 {"status": attempt.status, "code": attempt.code})

        # 跨环境：成员在控制台里看得到账号里哪些不属于这套环境的东西。只记录，不判定；不对它们做任何写的尝试
        preview = second.call("GET", "/api/registry/import-gateway/preview")
        gateways = (preview.json() or {}).get("gateways") if isinstance(preview.json(), dict) else None
        it.observe("gateways of the account a member is shown (platform = this console's own)",
                   {"status": preview.status, "platform": sum(1 for g in gateways or [] if g.get("platform")), "others": sum(1 for g in gateways or [] if not g.get("platform"))})
        it.highlight("not covered here", "writes against another environment's gateway are never attempted; members' sessions are item 41")
        it.observe("revoke the access credential", first.revoke_all_credentials())


# ---- 38 没有任何 COA 授权的控制台用户 ------------------------------------------------------


def _coa_view(ctx: Context, session: Any) -> dict[str, Any]:
    """这个会话的人经控制台地址看 COA：每个请求只带控制台的会话。"""
    base, namespace = ctx.data_base(), str(ctx.ids.namespace_id)

    def status(path: str) -> int:
        return session.data_api(base, path).status

    own = ctx.own_grants(session)
    body = own.json() if isinstance(own.json(), dict) else {}
    grants = body.get("grants")
    return {
        # 读自己的授权是 200：控制台放行了这个会话，下面的 403 是 COA 说"没有授权"，不是控制台没有转发
        "own grants": {"status": own.status, "count": len(grants) if isinstance(grants, list) else None},
        "namespaces": status("/namespaces"),
        "namespace by its address": status(f"/namespaces/{namespace}"),
        "grants of the namespace": status(f"/namespaces/{namespace}/grants"),
        "grants": status("/grants"), "roles": status("/roles"), "system health": status("/system-health"),
    }


PLATFORM_LISTINGS = ("namespaces", "grants of the namespace", "grants", "roles", "system health")


def no_grant(ctx: Context) -> None:
    with ctx.item(NO_GRANT) as it:
        session, _, row = ctx.ready_member("a")
        seen = _coa_view(ctx, session)
        it.check("no_grant.own_grants_are_readable_and_empty", seen["own grants"] == {"status": 200, "count": 0}, seen["own grants"])
        it.check("no_grant.namespace_refused_by_its_address", seen["namespace by its address"] in (403, 404), seen["namespace by its address"])
        for name in PLATFORM_LISTINGS:
            it.check(f"no_grant.{name.replace(' ', '_')}_refused", seen[name] == 403, {"status": seen[name]})

        admin = ctx.admin()
        admin.patch_user(row["id"], {"role": "admin"})
        try:
            status = session.auth_status()
            it.require("console_administrator.is_one", status.get("role") == "admin", {"role": status.get("role")})
            again = _coa_view(ctx, session)
            it.check("console_administrator.holds_no_coa_grant_either", again["own grants"] == {"status": 200, "count": 0}, again["own grants"])
            it.check("console_administrator.is_refused_the_same_listings", [again[name] for name in PLATFORM_LISTINGS] == [403] * len(PLATFORM_LISTINGS),
                     {name: again[name] for name in PLATFORM_LISTINGS})
            it.check("console_administrator.namespace_refused_by_its_address", again["namespace by its address"] in (403, 404), again["namespace by its address"])
        finally:
            _no_longer_an_administrator(ctx, it, row)


LAST_ADMIN = "users.last_admin"


def _no_longer_an_administrator(ctx: Context, it: Item, row: dict[str, Any]) -> None:
    """把临时升成控制台管理员的测试账号放回去，并读回它确实不再是管理员。

    控制台不让最后一个管理员账号被降级、停用或删除（409 ``users.last_admin``，内置管理员不算数）：用户表里没有别的
    管理员时，直接改回成员会被拒。这时走"身份源收回这个人"的那条路（它不受这条规则管）：在身份源停用这个测试账号，
    等控制台把它停掉，再删掉它在控制台里的那一行。下次用到这个账号时会重新开户。
    """
    admin, email = ctx.admin(), str(row["email"])
    answer = admin.call("PATCH", f"/api/users/{urllib.parse.quote(str(row['id']), safe='')}", {"role": "member"})
    if answer.status == 409 and answer.code == LAST_ADMIN:
        ctx.directory.disable_user(email)
        waited = ctx.poll(lambda: (ctx.admin().find_user(email) or {}).get("status") in (None, "disabled"), ctx.args.disable_wait_seconds, ctx.args.poll_seconds)
        gone = ctx.admin().find_user(email)
        if gone is not None and gone.get("status") == "disabled":
            # 控制台不删管理函数开的、身份源里还在的账号：先在身份源删掉，控制台才只删自己这一行
            ctx.directory.delete_user(email)
            ctx.admin().delete_user(gone["id"])
        it.observe("the test account was the only administrator row: withdrawn at the identity provider and its console row deleted (seconds until the console disabled it)", waited)
    left = ctx.admin().find_user(email)
    it.check("console_administrator.the_test_account_is_one_no_longer", left is None or left.get("role") == "member" and left.get("status") == "active",
             {"demotion": answer.status, "code": answer.code, "afterwards": None if left is None else {key: left.get(key) for key in ("role", "status")}})


# ---- 39 保留和保护：成套的只读读回 ---------------------------------------------------------


def _host_instance(ctx: Context) -> str | None:
    rows = _pages(ctx.deps.aws("cloudformation").list_stack_resources, "StackResourceSummaries", StackName=ctx.args.launchpad_stack_name)
    return next((row.get("PhysicalResourceId") for row in rows if row.get("ResourceType") == "AWS::EC2::Instance"), None)


def _template(ctx: Context, stack: str) -> dict[str, Any]:
    body = ctx.deps.aws("cloudformation").get_template(StackName=stack, TemplateStage="Original").get("TemplateBody")
    if isinstance(body, str):
        body = json.loads(body)
    return body if isinstance(body, dict) else {}


def protection(ctx: Context) -> None:
    ids = ctx.ids
    deployment = f"{ids.coa_prefix}-{ids.coa_env}"
    host_stack = ctx.args.launchpad_stack_name
    with ctx.item(PROTECTION) as it:
        cloudformation, ec2, logs = ctx.deps.aws("cloudformation"), ctx.deps.aws("ec2"), ctx.deps.aws("logs")

        # 带数据的栈都开了终止保护
        unprotected = {}
        for stack in [*(f"{deployment}-{name}" for name in DATA_STACKS), host_stack]:
            found = cloudformation.describe_stacks(StackName=stack).get("Stacks") or []
            if not found or found[0].get("EnableTerminationProtection") is not True:
                unprotected[stack] = "termination protection is off" if found else "no such stack"
        it.check("stacks.termination_protection_on", not unprotected, {"read": len(DATA_STACKS) + 1, "not protected": unprotected})

        # 主机实例的终止保护，和不随实例删除的数据卷
        instance = _host_instance(ctx)
        it.require("host.instance_found", bool(instance), {"stack": host_stack})
        guarded = ec2.describe_instance_attribute(InstanceId=instance, Attribute="disableApiTermination").get("DisableApiTermination", {}).get("Value")
        it.check("host.instance_termination_protection_on", guarded is True, {"disableApiTermination": guarded})
        reservations = ec2.describe_instances(InstanceIds=[instance]).get("Reservations") or []
        described = (reservations[0].get("Instances") or [{}])[0] if reservations else {}
        root = described.get("RootDeviceName")
        kept = [m.get("DeviceName") for m in described.get("BlockDeviceMappings") or []
                if m.get("DeviceName") != root and (m.get("Ebs") or {}).get("DeleteOnTermination") is False]
        it.check("host.data_volume_survives_the_instance", bool(kept),
                 {"volumes": len(described.get("BlockDeviceMappings") or []), "kept apart from the root volume": kept})

        # 两个固定的地址还在账号里、还挂着
        hosts = {name: urllib.parse.urlsplit(url).hostname or "" for name, url in (("console", ctx.console_url), ("entry", ctx.issuer))}
        literal = {}
        for name, host in hosts.items():
            try:
                literal[name] = str(ipaddress.ip_address(host))
            except ValueError:
                it.incomplete(f"the {name} address is a name, not an address: the fixed addresses cannot be read back by it")
        if len(literal) == 2:
            rows = ec2.describe_addresses(Filters=[{"Name": "public-ip", "Values": sorted(literal.values())}]).get("Addresses") or []
            held = {row.get("PublicIp"): bool(row.get("AssociationId")) for row in rows}
            it.check("addresses.both_are_this_accounts_and_in_use", all(held.get(address) is True for address in literal.values()),
                     {name: ("in use" if held.get(address) else "not associated" if address in held else "not in the account") for name, address in literal.items()})

        # 保留期
        if ctx.wired(it):
            service_group = ids.runtime_log_group
            groups = {row.get("logGroupName"): row.get("retentionInDays")
                      for row in logs.describe_log_groups(logGroupNamePrefix=service_group).get("logGroups") or []}
            it.check("logs.service_runtime_kept_90_days", groups.get(service_group) == RETENTION_DAYS, {"retentionInDays": groups.get(service_group, "no such log group")})
        spans = [row.get("retentionInDays") for row in logs.describe_log_groups(logGroupNamePrefix=SPANS_LOG_GROUP).get("logGroups") or []
                 if row.get("logGroupName") == SPANS_LOG_GROUP]
        it.observe("retention of the trace log group aws/spans (days; none = never expires)", spans[0] if spans else "no such log group")
        runtimes = logs.describe_log_groups(logGroupNamePrefix="/aws/bedrock-agentcore/runtimes/").get("logGroups") or []
        it.observe("runtime log groups of the account whose retention is not 90 days (their names carry no environment)",
                   sum(1 for row in runtimes if row.get("retentionInDays") != RETENTION_DAYS))

        # 身份源栈里的密钥、证书和数据库，删栈时保留
        resources = _template(ctx, f"{deployment}-identity").get("Resources") or {}
        stateful = {name: body for name, body in resources.items()
                    if isinstance(body, dict) and body.get("Type") in ("AWS::SecretsManager::Secret", "AWS::RDS::DBInstance", "AWS::RDS::DBCluster")}
        lost = sorted(name for name, body in stateful.items() if body.get("DeletionPolicy") not in ("Retain", "Snapshot", "RetainExceptOnCreate"))
        it.check("identity_stack.secrets_and_database_survive_the_stack", bool(stateful) and not lost, {"read": len(stateful), "deleted with the stack": lost})
        it.highlight("not covered here", "what the deployment scripts refuse")


# ---- 40 控制台主机的网络面和角色 -----------------------------------------------------------


def host_surface(ctx: Context) -> None:
    port = urllib.parse.urlsplit(ctx.console_url).port or 443
    with ctx.item(HOST_SURFACE) as it:
        ec2, iam = ctx.deps.aws("ec2"), ctx.deps.aws("iam")
        instance = _host_instance(ctx)
        it.require("host.instance_found", bool(instance), {"stack": ctx.args.launchpad_stack_name})
        reservations = ec2.describe_instances(InstanceIds=[instance]).get("Reservations") or []
        described = (reservations[0].get("Instances") or [{}])[0] if reservations else {}
        groups = [group.get("GroupId") for group in described.get("SecurityGroups") or []]
        it.require("host.security_groups_found", bool(groups))
        world = []
        for group in ec2.describe_security_groups(GroupIds=groups).get("SecurityGroups") or []:
            for rule in group.get("IpPermissions") or []:
                open_to_all = [r.get("CidrIp") for r in rule.get("IpRanges") or [] if r.get("CidrIp") == "0.0.0.0/0"]
                open_to_all += [r.get("CidrIpv6") for r in rule.get("Ipv6Ranges") or [] if r.get("CidrIpv6") == "::/0"]
                if open_to_all:
                    world.append({"from": rule.get("FromPort"), "to": rule.get("ToPort"), "protocol": rule.get("IpProtocol")})
        beyond = [rule for rule in world if (rule["from"], rule["to"], rule["protocol"]) != (port, port, "tcp")]
        it.check("host.open_to_everyone_on_the_console_port_only", not beyond, {"console port": port, "other rules open to everyone": beyond})
        it.observe("rules open to everyone", world)

        profile = (described.get("IamInstanceProfile") or {}).get("Arn", "").rsplit("/", 1)[-1]
        it.require("host.instance_profile_found", bool(profile))
        roles = [role.get("RoleName") for role in iam.get_instance_profile(InstanceProfileName=profile).get("InstanceProfile", {}).get("Roles") or []]
        attached = sorted(policy.get("PolicyName") for role in roles for policy in iam.list_attached_role_policies(RoleName=role).get("AttachedPolicies") or [])
        broad = [name for name in attached if name in ("AdministratorAccess", "PowerUserAccess", "IAMFullAccess")]
        it.check("host.role_is_not_an_administrators", bool(roles) and not broad, {"roles": len(roles), "broad managed policies": broad})
        it.observe("managed policies attached to the host's role", attached)
        it.highlight("not covered here", "a port scan from outside; inline policies of the host's role are not evaluated")


# ---- Agent：建、等、删（41、43 共用） ------------------------------------------------------


def _deploy(ctx: Context, it: Item, admin: Any, spec: dict[str, Any], label: str) -> str | None:
    """建一个 Agent 并等它部署完。成了返回它的编号；没成记一条没过的检查，返回 ``None``。"""
    old = admin.agent_by_name(spec["name"])
    if old is not None:
        admin.delete_agent(old["id"])
    created = admin.create_agent(spec)
    agent_id = created["agent"]["id"]
    ctx.remember("agents", {"id": agent_id, "name": spec["name"]})
    last: dict[str, Any] = {}

    def settled() -> bool:
        answer = admin.get_agent(agent_id)
        document = answer.json() if answer.status == 200 else None
        last.update(document if isinstance(document, dict) else {"status": f"HTTP {answer.status}"})
        return last.get("status") in ("active", "failed")

    took = ctx.poll(settled, ctx.args.agent_deploy_timeout_seconds, ctx.args.poll_seconds)
    it.highlight(f"{label}: seconds until the deployment settled", took)
    if last.get("status") != "active":
        job = admin.job(created["job_id"])
        it.save_json(f"deploy-job-{label}.json", {"status": job.get("status"), "error": job.get("error"), "events": job.get("events")})
    return agent_id if it.check(f"{label}.agent_deployed", last.get("status") == "active", {"status": last.get("status"), "error": last.get("error")}) else None


def _remove(ctx: Context, it: Item, admin: Any, agent_id: str, label: str) -> None:
    if ctx.args.keep_agent:
        it.highlight(f"{label}: left behind", "the agent (--keep-agent)")
        return
    if delete_agent(ctx, it, admin, agent_id, f"{label}.agent_deleted"):
        ctx.state.set("agents", [a for a in ctx.state.get("agents") or [] if a.get("id") != agent_id])


def _turn(session: Any, agent_id: str, prompt: str, timeout: float, session_id: str | None = None) -> tuple[int, str, str]:
    answer = session.invoke(agent_id, prompt, timeout, session_id)
    body = answer.json() if isinstance(answer.json(), dict) else {}
    return answer.status, str(body.get("text") or ""), str(body.get("session_id") or "")


# ---- 41 平台功能：网关上的工具、记忆、追踪，成员之间看不到对方的对话 -----------------------


def platform(ctx: Context) -> None:
    timeout = ctx.args.agent_turn_timeout_seconds
    with ctx.item(PLATFORM) as it:
        # COA 还没接到网关上时（分阶段验收）：Agent 不挂工具，问数据的那一轮和它的几条检查不做，这一项记 not-run；
        # 记忆、追踪、成员之间看不到对方的对话照常验
        wired = ctx.wired(it)
        question = load_questions(ctx.args.agent_questions)[0] if wired else None
        admin = ctx.admin()
        row = _model_row(admin.model_registry(), ctx.args.model_provider_name, ctx.args.model_name)
        it.require("model.in_the_catalog", row is not None and row.get("enabled") is True, f"{ctx.args.model_provider_name} / {ctx.args.model_name}")
        assert row is not None
        tool = admin.gateway_tool(ctx.ids.target_name) if wired else None
        if wired:
            it.require("gateway_tool.offered_for_mounting", tool is not None, {"gateway target": ctx.ids.target_name, "attachable record in the registry": tool is not None})
        spec = {
            "name": f"{ctx.agent_name}-tool", "method": "harness", "harness_template": "launchpad", "model_id": row["model_id"],
            "system_prompt": "You answer questions about the business data with the tools you are given. Never invent numbers. One short sentence.",
            "tools": [tool] if tool else [], "memory": {"short_term": True, "long_term": False},
        }
        agent_id = _deploy(ctx, it, admin, spec, "platform")
        if agent_id is None:
            return
        try:
            asker, _, _ = ctx.ready_member("a")
            other, _, _ = ctx.ready_member("b")
            # 走对话页的那条路（事件流）：成员在对话页用的就是它；同步的 /invoke 也记对话，但没有事件流。
            # 问数据的这一轮由身份源的第一个管理员问（与 43 项相同）：COA 按人授权，验收开的成员在 COA 里没有授权；
            # 内置管理员没有用户令牌，由它提问读不到数据（专用服务没有服务身份后备）。记忆的两轮仍由成员问。
            tool_session = ""
            data_asker = admin
            if question is not None:
                login, password, _email = ctx.first_admin()
                data_asker = ctx.new_console()
                signed = data_asker.sso_sign_in(idp.Account(login, password), ctx.issuer)
                it.require("gateway_tool.the_first_administrator_is_signed_in_to_the_console", signed.kind == "console",
                           {**signed.brief(), "hint": "the data question is asked as a person who holds a grant in COA; the first administrator needs an approved console account: item 22"})
                status, text, tool_session = data_asker.chat(agent_id, question["question"], timeout)
                missing = [value for value in question["contains"] if value not in text]
                it.check("gateway_tool.answer_has_the_values_from_the_data", status == 200 and not missing, {"status": status, "missing": missing, "text": text[:300]})

            status, _, session_id = asker.chat(agent_id, f"Hi! My favourite colour is {MEMORY_FACT}. Please remember that.", timeout)
            it.require("memory.first_turn_opened_a_session", status == 200 and bool(session_id), {"status": status})
            status, text, again = asker.chat(agent_id, "What is my favourite colour? One word.", timeout, session_id)
            it.check("memory.second_turn_recalls_the_first", status == 200 and MEMORY_FACT in text.lower() and again == session_id, {"status": status, "text": text[:200]})

            trace: dict[str, Any] = {}
            traced = tool_session or session_id  # 调过工具的那一轮：追踪里既有模型也有工具

            began, first = ctx.deps.monotonic(), []

            def categories() -> set[str]:
                return {str(span.get("category")) for span in trace.get("spans") or []}

            def complete() -> bool:
                # 跨度是陆续到的：先到的可能只有工具那几条。等到出现模型或运行时的跨度为止（或者等满）
                answer = admin.trace(traced)
                trace.update(answer.json() if answer.status == 200 and isinstance(answer.json(), dict) else {"span_count": 0, "status": answer.status})
                if int(trace.get("span_count") or 0) >= 3 and not first:
                    first.append(round(ctx.deps.monotonic() - began, 1))
                return bool(first) and bool({"model", "runtime"} & categories())

            whole = ctx.poll(complete, ctx.args.trace_wait_seconds, ctx.args.poll_seconds)
            took = first[0] if first else None
            it.check("trace.appears", took is not None, f"within {ctx.args.trace_wait_seconds} s: {trace.get('span_count')} span(s)" if took is None else f"{took} s")
            it.check("trace.has_model_activity", whole is not None, {"categories": sorted(categories()), "spans": trace.get("span_count"),
                                                                    "waited (s)": whole if whole is not None else ctx.args.trace_wait_seconds})
            it.save_json("trace.json", {"span_count": trace.get("span_count"), "log_group": trace.get("log_group"),
                                        "spans": [{key: span.get(key) for key in ("name", "category", "duration_ms")} for span in (trace.get("spans") or [])[:80]]})
            it.highlight("seconds until the trace appeared", took)

            mine, theirs = asker.sessions(agent_id), other.sessions(agent_id)
            it.check("sessions.listed_to_the_member_who_opened_them_only", session_id in mine and session_id not in theirs,
                     {"opener sees": len(mine), "other member sees": len(theirs)})
            it.check("sessions.another_member_cannot_read_one", other.history(agent_id, session_id).status == 404 and asker.history(agent_id, session_id).status == 200)
            it.observe("another member asking for the trace of that session (HTTP status)", other.trace(traced).status)
            _what_another_member_reads(it, admin, asker, other, session_id, ("favourite colour", MEMORY_FACT))
            if question is not None:
                # 调过工具的那场对话是第一个管理员开的：工具收到的问题和它返回的值，两个成员都列不到、读不到
                it.check("tool_conversation.listed_to_no_member", bool(tool_session) and tool_session not in mine and tool_session not in theirs,
                         {"opened": bool(tool_session), "members who see it": [name for name, seen in (("a", mine), ("b", theirs)) if tool_session in seen]})
                it.check("tool_conversation.a_member_cannot_read_it", bool(tool_session) and other.history(agent_id, tool_session).status == 404
                         and admin.history(agent_id, tool_session).status == 200)
                words = (question["question"], *(value for value in question["contains"] if len(value) >= MIN_WORD))
                # 对照由内置管理员来读：管理员读得到每一场对话；开这场对话的第一个管理员在控制台里可能只是成员，
                # 没有可观测页的权限，拿他做对照会让“另一个成员读不到”这条检查没有东西可比
                _what_another_member_reads(it, admin, admin, other, tool_session, words, about="tool_conversation")
        finally:
            _remove(ctx, it, admin, agent_id, "platform")
        it.highlight("not covered here", "knowledge bases and long-term memory (launchpad/tests/e2e/cn, cases 06 and 07); a tool called for a signed-in person (item 27)")


def _reads(console: Any, session_id: str, trace_id: str | None, texts: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    """一个会话经对话页的追踪栏和可观测页读一场对话时各拿到什么：状态、错误码、大小、顶层字段名、搜不搜得到对话里的字。

    只记这些，不记应答本身（里面可能就是对话）。"""
    quoted = urllib.parse.quote(session_id, safe="")
    answers = {
        "the chat page's trace rail": console.trace(session_id),
        "observability: the session": console.observability(f"/sessions/{quoted}"),
        "observability: the session's transcript": console.observability(f"/sessions/{quoted}/transcript"),
        "observability: the traces of the session": console.observability(f"/traces?session={quoted}"),
    }
    if trace_id:
        answers["observability: one trace of the session"] = console.observability(f"/traces/{trace_id}")
    read: dict[str, dict[str, Any]] = {}
    for name, answer in answers.items():
        document, text = answer.json(), answer.text.lower()
        rows = document.get("traces") if isinstance(document, dict) else None
        read[name] = {
            "status": answer.status, "code": answer.code, "bytes": len(answer.text.encode("utf-8")),
            "fields": sorted(document) if isinstance(document, dict) else [],
            **({"rows": len(rows)} if isinstance(rows, list) else {}),
            "words of the conversation found": [word for word in texts if answer.status == 200 and word.lower() in text],
        }
    return read


def _what_another_member_reads(it: Item, admin: Any, opener: Any, other: Any, session_id: str, texts: tuple[str, ...], about: str = "sessions") -> None:
    """对话是私有的：另一个成员不只是列不到、读不到对话记录，经追踪栏和可观测页也不该读到对话里的字。

    ``about``：这一场对话在检查名和证据文件名里叫什么（成员自己的那一场是 ``sessions``，调过工具的那一场另起一个）。

    对照是开这场对话的人自己在同样几个地址上读到的：他读得到字的地方，另一个成员读到了同样的字就是越权。
    只有名字和耗时（跨度）不算对话内容，记成观察。"""
    rail = opener.trace(session_id).json()
    spans = rail.get("spans") if isinstance(rail, dict) else None
    trace_id = next((str(span.get("trace_id")) for span in spans or [] if span.get("trace_id")), None)
    own, theirs = _reads(opener, session_id, trace_id, texts), _reads(other, session_id, trace_id, texts)
    visibility = admin.workspace_visibility()
    it.save_json("what-another-member-reads.json" if about == "sessions" else f"what-another-member-reads-{about}.json", {"the workspace's resource visibility": visibility, "words looked for": list(texts),
                                                    "the member who opened the conversation": own, "another member": theirs})
    leaked = {name: read["words of the conversation found"] for name, read in theirs.items() if read["words of the conversation found"]}
    it.check(f"{about}.another_member_reads_none_of_the_conversation_elsewhere", not leaked,
             leaked or {"where its opener reads the words": sorted(name for name, read in own.items() if read["words of the conversation found"])})
    it.observe(f"what another member is answered for that conversation ({about}) on the trace and observability routes, in a workspace whose resource visibility is {visibility!r}"
               " (HTTP status; names and timings alone are not conversation content)", {name: read["status"] for name, read in theirs.items()})


# ---- 42 COA 服务身份的令牌声明 -------------------------------------------------------------


def service_token(ctx: Context) -> None:
    ids = ctx.ids
    with ctx.item(SERVICE_TOKEN) as it:
        document = json.loads(ctx.directory.secret(f"{ids.coa_prefix}-{ids.coa_env}-idp/service/{ids.identity_name}"))
        for name in ("clientSecret",):
            ctx.masker.add(document.get(name))
        endpoint = str(document.get("tokenEndpoint") or "")
        it.require("credentials.name_a_token_endpoint_of_this_provider", endpoint.startswith("https://") and "/idp/realms/" in endpoint,
                   {"tokenEndpoint": endpoint.split("?")[0]})
        answer = ctx.new_console().agent.post(endpoint, cookies=False, form={
            "grant_type": "client_credentials", "client_id": str(document.get("clientId")), "client_secret": str(document.get("clientSecret"))})
        body = answer.json() if isinstance(answer.json(), dict) else {}
        token = str(body.get("access_token") or "")
        ctx.masker.add(token)
        it.require("token.issued", answer.status == 200 and bool(token), {"status": answer.status, "error": body.get("error")})
        claims = idp.claims(token)
        audience = claims.get("aud") if isinstance(claims.get("aud"), list) else [claims.get("aud")]
        it.check("token.subject_is_the_service_principal", claims.get("sub") == ids.principal, {"matches": claims.get("sub") == ids.principal})
        it.check("token.audience_is_the_service_only", SERVICE_AUDIENCE in audience and not USER_AUDIENCES & set(audience), audience)
        it.check("token.carries_no_groups_and_no_email", "groups" not in claims and "email" not in claims, sorted(set(claims) & {"groups", "email"}))
        lifetime = (claims.get("exp") or 0) - (claims.get("iat") or 0)
        it.check("token.lives_five_minutes", lifetime == SERVICE_TOKEN_SECONDS, {"seconds": lifetime})
        it.check("token.issuer_is_this_provider", origin_of(str(claims.get("iss") or "")) == origin_of(ctx.issuer) or str(claims.get("iss")) == ctx.issuer,
                 {"iss": claims.get("iss")})
        it.observe("other claims", sorted(set(claims) - {"sub", "aud", "azp", "iss", "groups", "email", "scope", "iat", "exp"}))


# ---- 43 两种 Harness 挂着 COA 的工具各答一遍夹具里的题 -------------------------------------


def load_questions(path: str) -> list[dict[str, Any]]:
    """题目文件：``{"questions": [{"question": "…", "contains": ["…"]}]}``。形状不对抛 ``ValueError``。"""
    with open(path, encoding="utf-8") as handle:
        document = json.load(handle)
    questions = document.get("questions") if isinstance(document, dict) else None
    if not isinstance(questions, list) or not questions:
        raise ValueError("顶层要有 questions（非空列表）")
    for index, entry in enumerate(questions):
        contains = entry.get("contains") if isinstance(entry, dict) else None
        if not isinstance(entry, dict) or not isinstance(entry.get("question"), str) or not entry["question"].strip():
            raise ValueError(f"questions[{index}]：要有 question（文字）")
        if not isinstance(contains, list) or not contains or not all(isinstance(value, str) and value for value in contains):
            raise ValueError(f"questions[{index}]：要有 contains（回答里必须出现的子串，至少一个）")
    return questions


def agent_questions(ctx: Context) -> None:
    """建 Agent 的是内置管理员；**提问的是身份源的第一个管理员**（在 COA 的 `Admin` 组里，有授权）。

    Agent 调 COA 的工具时带的是提问的人的令牌，专用服务按这个人的授权答（没带令牌的调用一律被拒）。内置管理员
    不在身份源里，没有令牌：由它提问，Agent 读不到任何数据。
    """
    timeout = ctx.args.agent_turn_timeout_seconds
    with ctx.item(AGENT_QUESTIONS) as it:
        questions = load_questions(ctx.args.agent_questions)
        login, password, _email = ctx.first_admin()
        asker = ctx.new_console()
        signed = asker.sso_sign_in(idp.Account(login, password), ctx.issuer)
        it.require("asker.the_first_administrator_is_signed_in_to_the_console", signed.kind == "console",
                   {**signed.brief(), "hint": "the questions are asked as a person who holds a grant in COA; the first administrator needs an approved console account: item 22"})
        admin = ctx.admin()
        row = _model_row(admin.model_registry(), ctx.args.model_provider_name, ctx.args.model_name)
        it.require("model.in_the_catalog", row is not None and row.get("enabled") is True, f"{ctx.args.model_provider_name} / {ctx.args.model_name}")
        assert row is not None
        tool = admin.gateway_tool(ctx.ids.target_name)
        it.require("coa_target.offered_for_mounting", tool is not None, {"gateway target": ctx.ids.target_name, "attachable record in the registry": tool is not None})
        for template in HARNESS_TEMPLATES:
            spec = {
                "name": f"{ctx.agent_name}-q{template[0]}", "method": "harness", "harness_template": template, "model_id": row["model_id"],
                "system_prompt": "You answer questions about the business data with the tools you are given. Never invent numbers. Be brief.",
                "tools": [tool], "memory": {"short_term": False, "long_term": False},
            }
            agent_id = _deploy(ctx, it, admin, spec, template)
            if agent_id is None:
                continue
            try:
                right = 0
                for index, entry in enumerate(questions, start=1):
                    status, text, _ = _turn(asker, agent_id, entry["question"], timeout)
                    missing = [value for value in entry["contains"] if value not in text]
                    right += it.check(f"{template}.question_{index}_answered_from_the_data", status == 200 and not missing,
                                      {"status": status, "missing": missing, "text": text[:300]})
                it.highlight(f"{template}: questions answered", f"{right} of {len(questions)}")
            except ConsoleError as error:
                it.check(f"{template}.questions_asked", False, str(error))
            finally:
                _remove(ctx, it, admin, agent_id, template)
