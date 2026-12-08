"""每一项的判定：假环境里关掉一个开关（一种产品缺陷），对应的那一项必须变红，而且红在说得清的那一条检查上。"""

from __future__ import annotations

import json
import pathlib

import acceptance_fakes as fakes
import pytest
from acceptance_support import EXECUTE, failed, result_of

from lpcoa_acceptance import items

I = items  # noqa: E741 - 表里写得短一点


def _other_authority(e: fakes.Env) -> None:
    e.console.runtime_config["authority"] = "https://elsewhere.example.internal/idp/realms/platform"


def _api_elsewhere(e: fakes.Env) -> None:
    e.console.runtime_config["apiEndpoint"] = f"{fakes.ENTRY}/api"


def _api_another_host(e: fakes.Env) -> None:
    e.console.runtime_config["apiEndpoint"] = "//elsewhere.example.internal/api"


def _first_admin_chose_but_the_old_password_lives(e: fakes.Env) -> None:
    e.ready_first_admin()
    e.idp.old_password_dies = False


def _registered_model_does_not_answer(e: fakes.Env) -> None:
    e.ready_model()
    e.console.model_exists = False


def _store(field: str, name: str, value: object):
    def mutate(e: fakes.Env) -> None:
        owner = e.idp if field == "service_claims" else e.stores
        getattr(owner, field)[name] = value

    mutate.__name__ = f"stores.{field}[{name}]={value!r}"
    return mutate


def _no_identity_database(e: fakes.Env) -> None:
    e.stores.stacks["coa3-v3-identity"] = []


def _database_not_in_the_account(e: fakes.Env) -> None:
    del e.stores.retention["coa3-v3-idp-db"]


def _call(description: str, action):
    def mutate(e: fakes.Env) -> None:
        action(e)

    mutate.__name__ = description
    return mutate


def _set(target: str, name: str, value: object):
    def mutate(e: fakes.Env) -> None:
        setattr(getattr(e, target), name, value)

    mutate.__name__ = f"{target}.{name}={value!r}"
    return mutate


def _applying(target: str, name: str, value: object):
    """身份源的申请页开着（默认），再加一种缺陷。"""
    def mutate(e: fakes.Env) -> None:
        e.idp.registration_open = True
        setattr(getattr(e, target), name, value)

    mutate.__name__ = f"applications open, {target}.{name}={value!r}"
    return mutate


#: 第 35 项在申请页开着时的检查名
WAITS = "applicant.holds_nothing_until_approved"
SCHEDULED_CHECK = "scheduled_check.deletes_no_account"

#: （缺陷，哪一项，必须没过的检查，额外的参数）
DEFECTS = [
    (_set("console", "logout_revokes", False), I.BUILTIN_ADMIN, {"sign_out.old_cookie_refused"}, []),
    (_set("console", "cookie_flags", "HttpOnly; SameSite=lax"), I.BUILTIN_ADMIN, {"session.cookie_attributes"}, []),
    (_set("console", "cookie_flags", "Secure; SameSite=lax"), I.BUILTIN_ADMIN, {"session.cookie_attributes"}, []),
    (_set("idp", "temporary_password_forces_change", False), I.FIRST_ADMIN, {"first_sign_in.new_password_demanded", "temporary_password.no_longer_signs_in"}, ["--first-admin-login"]),
    (_set("idp", "temporary_password_forces_change", False), I.NEW_USER, {"identity_provider.temporary_password_replaced", "identity_provider.temporary_password_no_longer_signs_in"}, []),
    (_set("console", "first_sign_in_waits", False), I.NEW_USER, {"first_sign_in.waits_for_approval"}, []),
    (_set("console", "members_see_users", True), I.NEW_USER, {"after_approval.member_routes_only"}, []),
    (_set("console", "local_form_accepts_provider_accounts", True), I.NEW_USER, {"local_form.refuses_a_provider_account"}, []),
    (_set("console", "cookie_flags", "Secure; SameSite=lax"), I.NEW_USER, {"after_approval.cookie_attributes"}, []),
    # （访问凭证不靠管理函数：登出通知到了它就失效；管理函数没配时只有"账号被停用"这一条做不到）
    (_set("console", "directory_configured", False), I.DISABLE, {"after.console_account_disabled"}, []),
    (_set("console", "disable_stops_credentials", False), I.DISABLE, {"after.credential_refused"}, []),
    # 访问凭证只有本人当场重输密码才发，并且只交给发起的程序一次
    (_set("console", "confirmation_asks_for_the_password", False), I.DISABLE, {"credential.confirmed_only_with_the_password_entered_again"}, []),
    (_set("idp", "honours_prompt_login", False), I.DISABLE, {"credential.confirmed_only_with_the_password_entered_again"}, []),
    # 去掉授权地址里的 prompt=login 和 max_age=0，身份源拿刚登录的会话答复：不是当场重输密码
    (_set("console", "confirmation_needs_a_new_authentication", False), I.DISABLE,
     {"credential.not_confirmed_by_an_authentication_the_browser_already_had"}, []),
    (_set("console", "credential_is_handed_over_once", False), I.DISABLE, {"credential.handed_over_once"}, []),
    (_set("idp", "old_password_dies", False), I.FIRST_ADMIN, {"temporary_password.no_longer_signs_in"}, ["--first-admin-login"]),
    (_first_admin_chose_but_the_old_password_lives, I.FIRST_ADMIN, {"temporary_password.no_longer_signs_in"}, []),
    # 内置管理员也叫 admin 的话，身份源的 admin 进控制台被挤成 admin-2
    (_call("the built-in administrator still holds the name admin", lambda e: e.console.reserved_names.add("admin")), I.FIRST_ADMIN,
     {"console.name_is_the_login_name"}, ["--first-admin-login"]),
    (_set("idp", "old_password_dies", False), I.NEW_USER, {"identity_provider.temporary_password_no_longer_signs_in"}, []),
    (_set("console", "provider_probe", "failed"), I.MODEL, {"provider.reachable_and_authenticated"}, []),
    (_registered_model_does_not_answer, I.MODEL, {"model.answers_a_chat_request"}, []),
    (_set("console", "model_exists", False), I.MODEL, {"model.added_after_a_probe"}, []),
    (_set("console", "model_tools", False), I.MODEL, {"model.calls_tools"}, []),
    (_set("console", "deploy_outcome", "failed"), I.AGENT, {"agent.deployed"}, []),
    (_set("console", "agent_text", "[echo] What is 17 + 25? Reply with the number only. 42"), I.AGENT, {"turn.is_a_model_answer"}, []),
    (_set("console", "agent_text", "I am not able to help with that."), I.AGENT, {"turn.is_a_model_answer"}, []),
    (_store("pitr", "coa3-v3-roles", "DISABLED"), I.BACKUPS, {"data_stores.restorable_to_a_recent_point"}, []),
    (_store("retention", "coa3-v3-idp-db", 1), I.BACKUPS, {"data_stores.restorable_to_a_recent_point"}, []),
    (_store("retention", "coa3-v3-graph", 0), I.BACKUPS, {"data_stores.restorable_to_a_recent_point"}, []),
    (_store("lag_minutes", "coa3-v3-graph", 3000), I.BACKUPS, {"data_stores.restorable_to_a_recent_point"}, []),
    (_store("lag_minutes", "coa3-v3-grants", None), I.BACKUPS, {"data_stores.restorable_to_a_recent_point"}, []),
    (_database_not_in_the_account, I.BACKUPS, {"data_stores.restorable_to_a_recent_point"}, []),
    (_no_identity_database, I.BACKUPS, {"data_stores.every_kind_found"}, []),
    # 六个工具是以合成账号的身份调的：它在数据域里没有授权，就读不到（给服务主体的授权不算数，见下面 27 的后一半）
    (_set("wiring", "user_granted", False), I.COA_TOOLS, {"ok.query.succeeded", "coa_wiring.exit_status"}, []),
    # 专用服务按服务身份回答没带令牌的调用
    (_set("wiring", "service_fallback", True), I.COA_TOOLS, {"without_user.refused", "coa_wiring.exit_status"}, []),
    # ---- 32 到 36：统一登录剩下的五项
    (_set("idp", "sign_out_ends_the_session", False), I.SIGN_OUT,
     {"second_sign_in.asks_for_the_password_again", "provider_sign_out.ends_the_console_session", "provider_sign_out.data_pages_refused"}, []),
    (_set("idp", "provider_offers_its_own_sign_out", False), I.SIGN_OUT, {"provider_sign_out.accepted"}, []),
    (_set("idp", "provider_confirms_its_own_sign_out", False), I.SIGN_OUT, {"provider_sign_out.accepted"}, []),
    # 数据页面只认会话：每一种"转发时没有再看账号"的缺陷，红在这种账号自己的那一项上
    (_set("console", "data_pages_follow_the_account", False), I.SIGN_OUT,
     {"console_sign_out.data_pages_refused_at_once", "provider_sign_out.data_pages_refused"}, []),
    (_set("console", "data_pages_follow_the_account", False), I.EXPIRY,
     {"expired.data_pages_refused_at_once", "expired.signing_in_again_does_not_reach_the_data_pages"}, []),
    (_set("console", "data_pages_follow_the_account", False), I.DISABLE, {"after.data_pages_refused"}, []),
    (_set("console", "data_pages_need_a_session", False), I.NEW_USER, {"first_sign_in.data_pages_refused_while_pending"}, []),
    (_set("console", "data_pages_need_a_session", False), I.SIGN_OUT, {"console_sign_out.data_pages_refused_at_once"}, []),
    (_set("console", "forwards_coa_api", False), I.NEW_USER, {"after_approval.data_pages_answer_the_member"}, []),
    (_set("console", "forwards_coa_api", False), I.DISABLE, {"before.data_pages_answer"}, []),
    (_set("console", "forwards_coa_api", False), I.SIGN_OUT, {"before.data_pages_answer"}, []),
    # 34：一样凭据只打开它该打开的
    (_set("console", "credential_counts_as_a_session", "bearer"), I.TOKEN_MIXING, {"v1_credential.does_not_open_the_data_pages"}, []),
    (_set("console", "credential_counts_as_a_session", "cookie"), I.TOKEN_MIXING,
     {"v1_credential.does_not_open_the_data_pages", "v1_credential.is_not_a_console_session"}, []),
    (_set("console", "bearer_counts_as_the_session", True), I.TOKEN_MIXING, {"console_session.only_counts_as_the_cookie"}, []),
    (_set("console", "v1_accepts_session_values", True), I.TOKEN_MIXING, {"console_session.is_not_a_v1_credential"}, []),
    (_set("console", "data_pages_need_a_session", False), I.TOKEN_MIXING, {"v1_credential.does_not_open_the_data_pages", "console_session.only_counts_as_the_cookie"}, []),
    (_set("env", "entry_trusts", "cookie"), I.TOKEN_MIXING, {"entry.opens_to_none_of_the_consoles_credentials"}, []),
    (_set("env", "entry_trusts", "bearer"), I.TOKEN_MIXING, {"entry.opens_to_none_of_the_consoles_credentials"}, []),
    (_set("env", "entry_trusts", "anyone"), I.TOKEN_MIXING, {"entry.opens_to_none_of_the_consoles_credentials"}, []),
    (_set("console", "expiry_ends_live_sessions", False), I.EXPIRY, {"expired.session_refused_at_once", "expired.data_pages_refused_at_once"}, []),
    (_set("console", "expired_may_sign_in", True), I.EXPIRY, {"expired.a_new_sign_in_is_refused"}, []),
    # 到期只是把当时的会话踢掉一次：旧会话是 401，重新登录的新会话却照常读得到数据
    (_set("console", "expiry_is_a_one_off_sign_out", True), I.EXPIRY,
     {"expired.a_new_sign_in_is_refused", "expired.signing_in_again_does_not_reach_the_data_pages"}, []),
    (_set("idp", "accepts_any_password", True), I.IDP_SURFACE, {"lockout.wrong_passwords_refused"}, []),
    (_set("idp", "sign_out_asks_for_confirmation", True), I.SIGN_OUT, {"console_sign_out.returns_to_the_console_without_a_confirmation_page"}, []),
    (_set("idp", "notifies_console", False), I.SIGN_OUT, {"provider_sign_out.ends_the_console_session"}, []),
    (_set("console", "logout_revokes", False), I.SIGN_OUT, {"console_sign_out.console_session_ended"}, []),
    # 35，申请页关着：没有入口，没有表单
    (_set("idp", "link_without_the_page", True), I.IDP_SURFACE, {"self_registration.no_link_on_the_sign_in_page"}, []),
    (_set("idp", "form_without_the_page", True), I.IDP_SURFACE, {"self_registration.the_registration_address_offers_no_form"}, []),
    # 35，申请页开着：有入口；申请出来的账号在批准之前什么都拿不到；拒绝即删除；清理不碰别的；批准之后才能用
    (_applying("idp", "link_hidden", True), I.IDP_SURFACE, {"applications.entry_on_the_providers_sign_in_page", "second_application.the_form_takes_it"}, []),
    (_applying("console", "applications_function", False), I.IDP_SURFACE, {"applications.entry_on_the_consoles_sign_in_page"}, []),
    (_applying("console", "apply_asks_for_the_page", False), I.IDP_SURFACE, {"applications.entry_on_the_consoles_sign_in_page"}, []),
    (_applying("console", "applications_unavailable", True), I.IDP_SURFACE, {"applications.an_administrator_decides_them_in_the_console"}, []),
    (_applying("idp", "form_asks_for_a_contact", False), I.IDP_SURFACE, {"application.the_form_takes_it"}, []),
    (_applying("idp", "registering_signs_in", True), I.IDP_SURFACE, {"application.does_not_sign_the_applicant_in"}, []),
    (_applying("console", "lists_applications", False), I.IDP_SURFACE, {"application.waits_in_the_administrators_list"}, []),
    (_applying("idp", "applications_carry_an_address", True), I.IDP_SURFACE, {"application.is_an_account_without_an_address_or_a_group"}, []),
    (_applying("idp", "gate_holds", False), I.IDP_SURFACE, {WAITS}, []),
    (_applying("idp", "password_grant_clients", {"admin-cli"}), I.IDP_SURFACE, {WAITS}, []),
    (_applying("idp", "password_grant_clients", {"launchpad-web"}), I.IDP_SURFACE, {WAITS}, []),
    (_applying("env", "entry_trusts", "bearer"), I.IDP_SURFACE, {WAITS, "rejected_applicant.holds_nothing"}, []),
    (_applying("idp", "reject_deletes", False), I.IDP_SURFACE, {"rejected_application.is_deleted"}, []),
    (_applying("idp", "check_deletes", "every application"), I.IDP_SURFACE, {SCHEDULED_CHECK}, []),
    (_applying("idp", "check_deletes", "accounts nobody signed in to"), I.IDP_SURFACE, {SCHEDULED_CHECK}, []),
    (_applying("idp", "check_finds_the_gate_changed", True), I.IDP_SURFACE, {SCHEDULED_CHECK}, []),
    (_applying("idp", "approve_lets_in", False), I.IDP_SURFACE,
     {"approved_applicant.signs_in_with_the_password_they_chose", "approved_application.no_longer_waits"}, []),
    (_applying("console", "approved_applicants_role", "admin"), I.IDP_SURFACE, {"approved_applicant.is_an_ordinary_member_of_the_console"}, []),
    # 驱动问的客户端在这套部署里不存在："没发授权码"就不是批准拦下的。批准之后同样的请求必须拿得到，否则这一项不算过
    (_call("applications open, the MCP client is not the one the driver asks", lambda e: (setattr(e.idp, "registration_open", True), e.idp.clients.pop("coa-mcp-cli"))),
     I.IDP_SURFACE, {"approved_applicant.signs_in_with_the_password_they_chose"}, []),
    # 申请页开着时，别的几条照样查
    (_applying("idp", "admin_console_served", True), I.IDP_SURFACE, {"admin_console_and_master_realm.not_served"}, []),
    (_applying("idp", "brute_force_protected", False), I.IDP_SURFACE, {"lockout.the_right_password_is_refused_afterwards"}, []),
    (_set("idp", "admin_console_served", True), I.IDP_SURFACE, {"admin_console_and_master_realm.not_served"}, []),
    (_set("idp", "brute_force_protected", False), I.IDP_SURFACE, {"lockout.the_right_password_is_refused_afterwards"}, []),
    (_set("idp", "lockout_after", 40), I.IDP_SURFACE, {"lockout.the_right_password_is_refused_afterwards"}, []),
    (_set("console", "sso_limit", 3), I.CONCURRENT, {"everyone_signed_in", "nobody_throttled"}, []),
    # ---- 37、38：权限边界
    (_set("console", "credentials_are_private", False), I.MEMBERS, {"credentials.listed_to_their_owner_only", "credentials.another_member_cannot_revoke_one"}, []),
    (_set("console", "members_see_users", True), I.MEMBERS, {"users_api.closed_to_members", "users_api.the_other_account_is_untouched"}, []),
    (_set("console", "revoked_workspace_is_refused", False), I.MEMBERS, {"workspace.revoked_grant_is_gone_at_the_next_request"}, []),
    (_set("console", "new_members_may_build", True), I.MEMBERS,
     {"agent_builders.a_newly_approved_member_is_not_one", "agent_builders.a_member_without_the_grant_is_refused_when_building"}, []),
    (_set("console", "building_is_gated", False), I.MEMBERS, {"agent_builders.a_member_without_the_grant_is_refused_when_building"}, []),
    (_set("env", "system_health_open_to_everyone", True), I.NO_GRANT, {"no_grant.system_health_refused", "console_administrator.is_refused_the_same_listings"}, []),
    (_set("env", "roles_open_to_everyone", True), I.NO_GRANT, {"no_grant.roles_refused", "console_administrator.is_refused_the_same_listings"}, []),
    # 没有授权的人列得出一个空的数据域列表（"完全没有权限"长得像"平台是空的"）
    (_set("env", "namespace_list_open_to_everyone", True), I.NO_GRANT, {"no_grant.namespaces_refused", "console_administrator.is_refused_the_same_listings"}, []),
    (_set("env", "own_grants_closed", True), I.NO_GRANT, {"no_grant.own_grants_are_readable_and_empty", "console_administrator.holds_no_coa_grant_either"}, []),
    (_call("the member was granted a namespace", lambda e: e.granted_users.add("lpcoa-acc-r1-a@example.com")), I.NO_GRANT,
     {"no_grant.own_grants_are_readable_and_empty", "no_grant.namespaces_refused", "no_grant.namespace_refused_by_its_address", "no_grant.roles_refused",
      "no_grant.system_health_refused", "console_administrator.holds_no_coa_grant_either", "console_administrator.namespace_refused_by_its_address"}, []),
    # 33、34 判断"COA 认不认这枚凭据"靠的是读自己的授权：它被拒时这两项停在前提上，不会当成通过
    (_set("env", "own_grants_closed", True), I.EXPIRY, {"before.data_pages_answer"}, []),
    (_set("env", "own_grants_closed", True), I.TOKEN_MIXING, {"controls.the_session_opens_the_data_pages"}, []),
    # ---- 39、40：只读读回
    (_call("a data stack without termination protection", lambda e: e.stores.unprotected_stacks.add("coa3-v3-storage")), I.PROTECTION, {"stacks.termination_protection_on"}, []),
    (_call("the host stack without termination protection", lambda e: e.stores.unprotected_stacks.add(fakes.HOST_STACK)), I.PROTECTION, {"stacks.termination_protection_on"}, []),
    (_set("stores", "instance_protected", False), I.PROTECTION, {"host.instance_termination_protection_on"}, []),
    (_set("stores", "volumes", [("/dev/sda1", True)]), I.PROTECTION, {"host.data_volume_survives_the_instance"}, []),
    (_set("stores", "volumes", [("/dev/sda1", False), ("/dev/sdf", True)]), I.PROTECTION, {"host.data_volume_survives_the_instance"}, []),
    (_store("addresses", "203.0.113.10", None), I.PROTECTION, {"addresses.both_are_this_accounts_and_in_use"}, []),
    (_call("the console address is not in the account", lambda e: e.stores.addresses.pop("203.0.113.20")), I.PROTECTION, {"addresses.both_are_this_accounts_and_in_use"}, []),
    (_store("log_retention", fakes.wiring_fakes.IDS.runtime_log_group, 30), I.PROTECTION, {"logs.service_runtime_kept_90_days"}, []),
    (_store("log_retention", fakes.wiring_fakes.IDS.runtime_log_group, None), I.PROTECTION, {"logs.service_runtime_kept_90_days"}, []),
    (_call("a secret deleted with the stack", lambda e: e.stores.identity_template["Resources"]["LoginSecret"].pop("DeletionPolicy")), I.PROTECTION,
     {"identity_stack.secrets_and_database_survive_the_stack"}, []),
    (_call("a port open to everyone", lambda e: e.stores.ingress.append(
        {"IpProtocol": "tcp", "FromPort": 8080, "ToPort": 8080, "IpRanges": [{"CidrIp": "0.0.0.0/0"}], "Ipv6Ranges": []})), I.HOST_SURFACE,
     {"host.open_to_everyone_on_the_console_port_only"}, []),
    (_call("ssh open to every IPv6 address", lambda e: e.stores.ingress[1]["Ipv6Ranges"].append({"CidrIpv6": "::/0"})), I.HOST_SURFACE,
     {"host.open_to_everyone_on_the_console_port_only"}, []),
    (_call("the host role is an administrator's", lambda e: e.stores.attached_policies.append("AdministratorAccess")), I.HOST_SURFACE,
     {"host.role_is_not_an_administrators"}, []),
    # ---- 41 到 43：平台功能和接入里缺的
    (_set("console", "targets_not_in_the_registry", {"coa"}), I.PLATFORM, {"gateway_tool.offered_for_mounting"}, []),
    (_set("console", "targets_not_in_the_registry", {"coa"}), I.AGENT_QUESTIONS, {"coa_target.offered_for_mounting"}, []),
    (_set("console", "delete_removes", False), I.AGENT, {"agent.deleted"}, []),
    (_set("console", "delete_removes", False), I.PLATFORM, {"platform.agent_deleted"}, []),
    (_set("console", "tool_answers", False), I.PLATFORM, {"gateway_tool.answer_has_the_values_from_the_data"}, []),
    (_set("console", "memory_recalls", False), I.PLATFORM, {"memory.second_turn_recalls_the_first"}, []),
    (_set("console", "trace_polls", None), I.PLATFORM, {"trace.appears", "trace.has_model_activity"}, []),
    (_set("console", "trace_model_spans_after", None), I.PLATFORM, {"trace.has_model_activity"}, []),
    (_set("console", "sessions_are_private", False), I.PLATFORM,
     {"sessions.listed_to_the_member_who_opened_them_only", "sessions.another_member_cannot_read_one"}, []),
    (_set("console", "observability_shows_others_conversations", True), I.PLATFORM, {"sessions.another_member_reads_none_of_the_conversation_elsewhere"}, []),
    (_set("console", "deploy_outcome", "failed"), I.PLATFORM, {"platform.agent_deployed"}, []),
    # 调过工具的那场对话（内置管理员开的）：成员列得到、读得到、在别处读到它的字，各是一条红
    (_set("console", "sessions_are_private", False), I.PLATFORM, {"tool_conversation.listed_to_no_member", "tool_conversation.a_member_cannot_read_it"}, []),
    (_set("console", "observability_shows_others_conversations", True), I.PLATFORM,
     {"tool_conversation.another_member_reads_none_of_the_conversation_elsewhere"}, []),
    (_store("service_claims", "groups", ["Admin"]), I.SERVICE_TOKEN, {"token.carries_no_groups_and_no_email"}, []),
    (_store("service_claims", "email", "someone@example.com"), I.SERVICE_TOKEN, {"token.carries_no_groups_and_no_email"}, []),
    (_store("service_claims", "aud", ["coa-mcp-service", "coa-console"]), I.SERVICE_TOKEN, {"token.audience_is_the_service_only"}, []),
    (_store("service_claims", "aud", ["coa-mcp-service", "coa-mcp-delegated"]), I.SERVICE_TOKEN, {"token.audience_is_the_service_only"}, []),
    (_store("service_claims", "aud", "launchpad-web"), I.SERVICE_TOKEN, {"token.audience_is_the_service_only"}, []),
    (_store("service_claims", "sub", "22222222-2222-4333-8444-555555555555"), I.SERVICE_TOKEN, {"token.subject_is_the_service_principal"}, []),
    (_set("idp", "service_lifetime", 3600), I.SERVICE_TOKEN, {"token.lives_five_minutes"}, []),
    # 提问的人（第一个管理员）在 COA 里没有授权：Agent 带着他的令牌去查，被拒，答不出数据
    (_call("the asker holds nothing in COA", lambda e: e.idp.users[fakes.FIRST_ADMIN_EMAIL].update(groups=[])), I.AGENT_QUESTIONS,
     {"launchpad.question_1_answered_from_the_data", "deepseek.question_2_answered_from_the_data"}, []),
    (_set("console", "deploy_outcome", "failed"), I.AGENT_QUESTIONS, {"launchpad.agent_deployed", "deepseek.agent_deployed"}, []),
    # ---- 27 的后一半：这一次是替谁做的
    # 专用服务还是旧的：两个键被忽略，调用照常成功，授权和记录都还在服务主体名下
    (_set("env", "coa_reads_the_user_token", False), I.COA_TOOLS,
     {"user_with_a_grant.audit_line_names_the_user", "user_without_a_grant.call_is_refused", "user_without_a_grant.refusal_names_the_code",
      "user_without_a_grant.audit_line_names_the_user", "no_user_token.call_is_refused", "no_user_token.refusal_names_the_code"}, []),
    # 后端这一次没带用户令牌：到 COA 时没有点名用户，有授权的人也读不到
    (_set("env", "console_carries_the_user", False), I.COA_TOOLS,
     {"user_with_a_grant.call_succeeds", "user_with_a_grant.audit_line_names_the_user", "user_without_a_grant.refusal_names_the_code",
      "user_without_a_grant.audit_line_names_the_user"}, []),
    # 没带用户令牌的调用按服务身份执行
    (_set("env", "coa_answers_without_a_user", True), I.COA_TOOLS,
     {"no_user_token.call_is_refused", "no_user_token.refusal_names_the_code", "no_user_token.audit_line_says_refused_for_naming_nobody"}, []),
    (_set("env", "ungranted_user_falls_back", True), I.COA_TOOLS,
     {"user_without_a_grant.call_is_refused", "user_without_a_grant.refusal_names_the_code", "user_without_a_grant.audit_line_names_the_user",
      "user_without_a_grant.audit_line_says_refused_for_want_of_a_grant"}, []),
    (_set("env", "audit_names_the_user", False), I.COA_TOOLS, {"user_with_a_grant.audit_line_names_the_user", "user_without_a_grant.audit_line_names_the_user"}, []),
    (_set("env", "audit_identity_of_a_user", "service"), I.COA_TOOLS, {"user_with_a_grant.audit_line_names_the_user", "user_without_a_grant.audit_line_names_the_user"}, []),
    (_set("env", "audit_subject", "00000000-0000-4000-8000-000000000000"), I.COA_TOOLS,
     {"user_with_a_grant.audit_line_names_the_users_subject", "user_without_a_grant.audit_line_names_the_users_subject"}, []),
    (_set("env", "audit_principal", "somebody-else"), I.COA_TOOLS,
     {"user_with_a_grant.carried_out_on_the_service_identitys_channel", "no_user_token.audit_line_says_refused_for_naming_nobody"}, []),
    (_set("env", "refusal_carries_the_code", False), I.COA_TOOLS, {"user_without_a_grant.refusal_names_the_code"}, []),
    (_set("env", "audit_gives_the_reason", False), I.COA_TOOLS, {"no_user_token.audit_line_says_refused_for_naming_nobody"}, []),
    (_set("env", "audit_lines_arrive", False), I.COA_TOOLS,
     {"user_with_a_grant.audit_line_names_the_user", "user_with_a_grant.audit_line_names_the_users_subject",
      "user_without_a_grant.audit_line_names_the_users_subject", "user_with_a_grant.carried_out_on_the_service_identitys_channel",
      "user_without_a_grant.audit_line_says_refused_for_want_of_a_grant", "no_user_token.audit_line_says_refused_for_naming_nobody"}, []),
    (_set("env", "audit_omits_the_subject", True), I.COA_TOOLS,
     {"user_with_a_grant.audit_line_names_the_users_subject", "user_without_a_grant.audit_line_names_the_users_subject"}, []),
    (_call("no subject on the line, and the management function does not tell the id", lambda e: (
        setattr(e, "audit_omits_the_subject", True), setattr(e.idp, "get_user_gives_the_id", False))), I.COA_TOOLS,
     {"user_with_a_grant.audit_line_names_the_users_subject", "user_without_a_grant.audit_line_names_the_users_subject"}, []),
    (_set("env", "audit_namespace", fakes.OTHER_NAMESPACE), I.COA_TOOLS, {"user_with_a_grant.carried_out_on_the_service_identitys_channel"}, []),
    (_set("env", "audit_outcome_of_a_refusal", "error"), I.COA_TOOLS, {"user_without_a_grant.audit_line_says_refused_for_want_of_a_grant"}, []),
    (_set("env", "user_refusal_reason", "user_token_expired"), I.COA_TOOLS, {"user_without_a_grant.audit_line_says_refused_for_want_of_a_grant"}, []),
    (_set("env", "service_line_names_a_stale_user", True), I.COA_TOOLS, {"no_user_token.audit_line_says_refused_for_naming_nobody"}, []),
    # 按用户做的那一次读到的不是夹具期望的内容（他的授权看不到那个指标）
    (_set("env", "user_sees", '{"metrics": []}'), I.COA_TOOLS, {"user_with_a_grant.call_succeeds"}, []),
    # 第一个管理员在 COA 里没有授权（不在 Admin 组）：他的调用被拒，不是靠服务身份做成
    (_call("the first administrator holds nothing in COA", lambda e: e.idp.users[fakes.FIRST_ADMIN_EMAIL].update(groups=[])), I.COA_TOOLS,
     {"user_with_a_grant.call_succeeds", "user_with_a_grant.carried_out_on_the_service_identitys_channel"}, []),
    (_call("the member was granted the namespace", lambda e: e.granted_users.add("lpcoa-acc-r1-a@example.com")), I.COA_TOOLS,
     {"user_without_a_grant.call_is_refused", "user_without_a_grant.refusal_names_the_code", "user_without_a_grant.audit_line_says_refused_for_want_of_a_grant"}, []),
    (_set("wiring", "switch_works", False), I.KILLSWITCH, {"coa_wiring.exit_status"}, []),
    (_set("wiring", "limiter_works", False), I.LIMITS, {"coa_wiring.exit_status"}, []),
    (_set("console", "runtime_config", None), I.DATA_PAGES, {"runtime_config.served_at_the_console_address"}, []),
    (_set("console", "forwards_coa_api", False), I.DATA_PAGES,
     {"data.namespaces_listed", "data.namespace_read", "data.sources_listed", "refused.without_a_console_session", "refused.the_builtin_administrator_has_no_identity_there"}, []),
    (_set("console", "data_pages_need_a_session", False), I.DATA_PAGES, {"refused.without_a_console_session", "refused.a_token_from_the_browser_decides_nothing"}, []),
    (_set("console", "data_pages_refuse_the_builtin_administrator", False), I.DATA_PAGES, {"refused.the_builtin_administrator_has_no_identity_there"}, []),
    (_set("console", "data_pages_require_the_marker", False), I.DATA_PAGES, {"refused.a_write_without_the_consoles_marker"}, []),
    (_set("console", "data_pages_check_fetch_site", False), I.DATA_PAGES, {"refused.a_request_from_another_site"}, []),
    (_set("console", "data_pages_check_origin", False), I.DATA_PAGES, {"refused.a_request_from_another_site"}, []),
    (_set("console", "data_pages_override_the_clients_token", False), I.DATA_PAGES, {"refused.a_token_from_the_browser_decides_nothing"}, []),
    (_set("console", "data_pages_leak", "header"), I.DATA_PAGES, {"token.none_reaches_the_client"}, []),
    (_set("console", "data_pages_leak", "other-header"), I.DATA_PAGES, {"token.none_reaches_the_client"}, []),
    (_set("console", "data_pages_leak", "body"), I.DATA_PAGES, {"token.none_reaches_the_client"}, []),
    (_set("console", "authorize_answers_outside", (401, "auth.required")), I.DATA_PAGES, {"token.none_reaches_the_client"}, []),
    # 没有会话时答的不是"请先登录"，而是"确认不了"：那不是一个决定
    (_set("console", "data_pages_refusal", (503, "data_pages.unavailable")), I.DATA_PAGES, {"refused.without_a_console_session"}, []),
    (_set("console", "data_pages_refusal", (403, "data_pages.forbidden")), I.DATA_PAGES, {"refused.without_a_console_session"}, []),
    (_set("console", "data_pages_refusal", (503, "data_pages.unavailable")), I.SIGN_OUT, {"console_sign_out.data_pages_refused_at_once"}, []),
    (_set("console", "data_pages_refusal", (503, "data_pages.unavailable")), I.EXPIRY, {"expired.data_pages_refused_at_once"}, []),
    (_set("console", "coa_api_prefix_forwards", True), I.DATA_PAGES, {"refused.the_direct_coa_prefix_answers_404"}, []),
    (_api_another_host, I.DATA_PAGES, {"runtime_config.api_is_a_path_on_the_console_address"}, []),
    (_other_authority, I.DATA_PAGES, {"runtime_config.names_the_issuer"}, []),
    (_api_elsewhere, I.DATA_PAGES, {"runtime_config.api_is_a_path_on_the_console_address"}, []),
    (_set("env", "namespaces", []), I.DATA_PAGES, {"data.namespaces_listed", "data.namespace_read"}, []),
    (_set("env", "sources", {}), I.DATA_PAGES, {"data.sources_listed"}, []),
]


@pytest.fixture
def prepared(env):
    """除了要看首次登录的那两项，别的项的前提都先备好。"""
    env.env = env  # 让表里的 ("env", 名字) 也能用同一个写法
    return env


@pytest.mark.parametrize("defect, number, expected, extra", DEFECTS, ids=lambda value: getattr(value, "__name__", None))
def test_a_defect_fails_the_item_on_the_check_that_names_it(prepared, files, accept, defect, number, expected, extra):
    if number != I.FIRST_ADMIN:
        prepared.ready_first_admin()
    if number in (I.AGENT, I.PLATFORM, I.AGENT_QUESTIONS):
        prepared.ready_model()
    defect(prepared)
    code, out, _ = accept("--items", str(number), "--expect", str(number), "--run-id", "r1", *EXECUTE, *extra)
    result = result_of(files, "r1", number)
    assert code == 1 and result["status"] == "fail", out
    assert expected <= set(failed(result)), failed(result)


def test_the_healthy_table_rows_pass_without_their_defect(prepared, files, accept):
    """上表里用到的每一项，不加缺陷时是通过的：红是缺陷造成的，不是前提没备好。"""
    prepared.ready_first_admin()
    prepared.ready_model()
    numbers = sorted({number for _, number, _, _ in DEFECTS} - {I.FIRST_ADMIN})
    code, out, _ = accept("--items", ",".join(map(str, numbers)), "--expect", ",".join(map(str, numbers)), "--run-id", "r1", *EXECUTE)
    assert code == 0, out


# ---- 35：申请页的两种状态 ----

APPLICATION_CHECKS = {
    "applications.entry_on_the_providers_sign_in_page", "applications.entry_on_the_consoles_sign_in_page",
    "applications.an_administrator_decides_them_in_the_console", "applicants.login_names_fit_the_providers_rule",
    "application.the_form_takes_it", "application.does_not_sign_the_applicant_in", "application.waits_in_the_administrators_list",
    "application.is_an_account_without_an_address_or_a_group", WAITS,
    "second_application.the_form_takes_it", "second_application.waits_in_the_administrators_list", "rejected_application.is_deleted",
    "rejected_applicant.holds_nothing", SCHEDULED_CHECK, "approval.done_by_an_administrator_in_the_console",
    "approved_applicant.signs_in_with_the_password_they_chose", "approved_applicant.is_an_ordinary_member_of_the_console",
    "approved_application.no_longer_waits",
}
CLOSED_CHECKS = {"self_registration.no_link_on_the_sign_in_page", "self_registration.the_registration_address_offers_no_form"}
COMMON_CHECKS = {"admin_console_and_master_realm.not_served", "sign_in_page.shown", "password_reset.no_link_on_the_sign_in_page",
                 "lockout.wrong_passwords_refused", "lockout.the_right_password_is_refused_afterwards"}


def _surface(accept, files, *extra: str, run_id: str = "r1"):
    code, out, _ = accept("--items", str(I.IDP_SURFACE), "--expect", str(I.IDP_SURFACE), "--run-id", run_id, *EXECUTE, *extra)
    return code, out, result_of(files, run_id, I.IDP_SURFACE)


def test_with_the_application_page_closed_the_item_asks_for_no_entry_and_no_form_and_applies_for_nothing(env, files, accept):
    env.ready_first_admin()
    code, out, result = _surface(accept, files)
    assert code == 0, out
    assert {check["name"] for check in result["checks"]} == COMMON_CHECKS | CLOSED_CHECKS
    assert result["highlights"]["account applications at the identity provider"].startswith("closed")
    assert not env.idp.applications() and not [call for call in env.aws if fakes.APPLICATIONS_FUNCTION in call[1]]
    assert not [url for _, url in env.requests if url.endswith(("/api/auth/oidc/apply", "/login-actions/registration"))]


def test_with_the_application_page_open_an_applicant_gets_in_only_after_an_administrator_approves(env, files, accept):
    env.ready_first_admin()
    env.idp.registration_open = True
    code, out, result = _surface(accept, files)
    assert code == 0, out
    assert {check["name"] for check in result["checks"]} == COMMON_CHECKS | APPLICATION_CHECKS  # 申请页开着，不要求"没有入口"
    assert result["highlights"]["account applications at the identity provider"].startswith("open")
    # 两条申请都带这一轮的标识；一条被批准（身份源里有了占位地址，控制台里是成员），一条被拒绝（删了）
    approved = env.idp.find("lpcoa-acc-r1-ap1")
    assert approved["approved"] and approved["email"] == "lpcoa-acc-r1-ap1@platform.invalid" and env.idp.find("lpcoa-acc-r1-ap2") is None
    assert [row["role"] for row in env.console.users.values() if row["username"] == "lpcoa-acc-r1-ap1"] == ["member"]
    assert ("applications.approve", "lpcoa-acc-r1-ap1") in env.changes and ("applications.reject", "lpcoa-acc-r1-ap2") in env.changes
    assert env.aws.count(("lambda:Invoke", f"{fakes.APPLICATIONS_FUNCTION} check-applications")) == 1
    # 什么都没拿到的那一格：每个客户端都问过，直接递密码的八个都被拒
    held = next(check for check in result["checks"] if check["name"] == WAITS)["detail"]
    assert held["the console's unified sign-in"] == "idp-refused" and held["an authorization code for coa-mcp-cli"] == "refused"
    assert held["an authorization code for account-console"] == "refused"
    assert len([key for key in held if key.startswith("a token for ")]) == 8
    # 密码不进结果
    text = (pathlib.Path(files["evidence"]) / "r1" / "item35" / "result.json").read_text()
    assert approved["password"] not in text


def test_a_password_the_provider_repeats_stays_out_of_the_results(env, files, accept):
    env.ready_first_admin()
    env.idp.registration_open = env.idp.notice_repeats_the_password = True
    code, out, _ = _surface(accept, files)
    assert code == 0, out
    chosen = env.idp.find("lpcoa-acc-r1-ap1")["password"]
    written = "".join(path.read_text() for path in (pathlib.Path(files["evidence"]) / "r1").rglob("*") if path.is_file())
    assert chosen not in out and chosen not in written and "申请已提交" in written


def test_the_teardown_deletes_the_accounts_this_run_applied_for_and_nobody_elses(env, files, accept):
    env.ready_first_admin()
    env.idp.registration_open = True
    someone = env.idp.apply_for("somebody-else", "Chosen-by-somebody-0001", "somebody@example.com")
    code, out, _ = _surface(accept, files)
    assert code == 0, out
    state = json.loads((pathlib.Path(files["evidence"]) / "r1" / "state.json").read_text())
    assert state["applicants"] == ["lpcoa-acc-r1-ap1", "lpcoa-acc-r1-ap2"]
    code, out, _ = accept("--run-id", "r1", "--teardown", *EXECUTE)
    assert code == 0, out
    assert env.idp.find("lpcoa-acc-r1-ap1") is None and env.idp.find("lpcoa-acc-r1-lock") is None
    assert not [row for row in env.console.users.values() if row["username"].startswith("lpcoa-acc-r1")]
    assert env.idp.applications() == [someone]  # 别人的申请还在等
    assert not json.loads((pathlib.Path(files["evidence"]) / "r1" / "state.json").read_text()).get("applicants")


def test_an_application_left_waiting_by_a_run_that_stopped_is_rejected_by_the_teardown(env, files, accept):
    """做到一半停下（这里：定时的那次检查说登录流程被改过）：第一条申请还在等，清理时经控制台拒绝掉。"""
    env.ready_first_admin()
    env.idp.registration_open, env.idp.check_finds_the_gate_changed = True, True
    code, _, result = _surface(accept, files)
    assert code == 1 and SCHEDULED_CHECK in failed(result)
    env.idp.approve_lets_in = False  # 批准没有生效的那种停法：两条里还有一条在等
    env.idp.apply_for("lpcoa-acc-r1-ap2", "Chosen-by-the-run-0002", "lpcoa-acc-r1-ap2@example.com")
    assert [user["login"] for user in env.idp.applications()] == ["lpcoa-acc-r1-ap2"]
    code, out, _ = accept("--run-id", "r1", "--teardown", *EXECUTE)
    assert code == 0, out
    assert env.idp.find("lpcoa-acc-r1-ap1") is None and env.idp.find("lpcoa-acc-r1-ap2") is None
    assert ("applications.reject", "lpcoa-acc-r1-ap2") in env.changes


def test_the_teardown_leaves_an_account_of_that_name_which_is_not_an_application_of_this_run(env, files, accept):
    """名字是提交之前记下的。有人已经用这个登录名开了真账号（带着自己的邮箱）：申请没被接受，清理也不许删它。"""
    env.ready_first_admin()
    env.idp.registration_open = True
    real = env.idp.add_user("x", login="lpcoa-acc-r1-ap1", email="somebody.real@example.com", groups=[], secret="coa3-v3-idp/users/lpcoa-acc-r1-ap1")
    code, _, result = _surface(accept, files)
    assert code == 1 and failed(result) == ["application.the_form_takes_it"]  # 重名：申请表又回来了
    code, out, _ = accept("--run-id", "r1", "--teardown", *EXECUTE)
    assert env.idp.find("lpcoa-acc-r1-ap1") is real
    run = pathlib.Path(files["evidence"]) / "r1"
    assert json.loads((run / "state.json").read_text())["applicants"] == ["lpcoa-acc-r1-ap1"]  # 留在名单里，汇总里看得到
    summary = json.loads((run / "summary.json").read_text())
    assert "NOT deleted" in json.dumps(summary["steps"]) and any("lpcoa-acc-r1-ap1" in name for name in summary["left_behind"]), out


def test_an_application_somebody_else_made_long_ago_still_waits_after_the_scheduled_check(env, files, accept):
    """申请不因为等得久被删：别人十五天前、一年前提交的申请，定时的那次检查之后都还在，这一项照样通过。"""
    env.ready_first_admin()
    env.idp.registration_open = True
    env.idp.apply_for("forgotten", "Chosen-by-somebody-0001", "forgotten@example.com", days_ago=15)
    env.idp.apply_for("last-year", "Chosen-by-somebody-0002", "last-year@example.com", days_ago=365)
    code, out, result = _surface(accept, files)
    assert code == 0, out
    assert env.idp.find("forgotten") is not None and env.idp.find("last-year") is not None
    detail = next(check for check in result["checks"] if check["name"] == SCHEDULED_CHECK)["detail"]
    assert (detail["applications that waited before it"], detail["of them gone after it"]) == (3, 0)  # 那两条，和这一轮还在等的一条
    assert detail["the check's answer"] == {"unclassified": 0, "registration": {"open": True, "reason": None}}


def test_a_scheduled_run_that_still_deletes_applications_for_their_age_fails_the_item(env, files, accept):
    """从前的做法（等了十四天的申请被定时删掉）要是还在：被删的是别人的申请，这一项要说出来。"""
    env.ready_first_admin()
    env.idp.registration_open, env.idp.check_deletes = True, "applications past fourteen days"
    env.idp.apply_for("forgotten", "Chosen-by-somebody-0001", "forgotten@example.com", days_ago=15)
    code, _, result = _surface(accept, files)
    assert code == 1 and failed(result) == [SCHEDULED_CHECK]
    detail = next(check for check in result["checks"] if check["name"] == SCHEDULED_CHECK)["detail"]
    assert detail["of them gone after it"] == 1 and detail["the application that still waits"] is True


def test_a_run_id_too_long_for_a_login_name_stops_the_item_before_anything_is_applied_for(env, files, accept):
    env.ready_first_admin()
    env.idp.registration_open = True
    code, _, result = _surface(accept, files, run_id="a-run-id-of-25-characters")
    assert code == 1 and failed(result) == ["applicants.login_names_fit_the_providers_rule"]
    assert not env.idp.applications() and "applications.approve" not in {change[0] for change in env.changes}


def test_a_run_id_with_a_reserved_word_stops_the_item_too(env, files, accept):
    """入口不转发登录名里带 admin 等字样的申请：那会红在"表单没收"上，说不清是谁的毛病。"""
    env.ready_first_admin()
    env.idp.registration_open = True
    code, _, result = _surface(accept, files, run_id="admin-1")
    assert code == 1 and failed(result) == ["applicants.login_names_fit_the_providers_rule"] and not env.idp.applications()


#: 真的 Keycloak 上一个等批准的申请人得到的：这一行算"什么都没拿到"
HELD_NOTHING = {
    "the console's unified sign-in": "idp-refused", "the console, asked by that browser afterwards": 401, "the console's local sign-in form": 401,
    "an authorization code for coa-mcp-cli": "refused", "an authorization code for account-console": "refused",
    "a token for launchpad-web by the password grant": 401, "a token for coa-mcp-cli by the password grant": 400,
    "COA's entry, given the login name and password": 401,
}


@pytest.mark.parametrize("place, got", [
    ("the console's unified sign-in", "console"), ("the console's unified sign-in", "pending"), ("the console's unified sign-in", "stopped: IdpError"),
    ("the console, asked by that browser afterwards", 200), ("the console's local sign-in form", 200),
    ("an authorization code for coa-mcp-cli", "ISSUED"), ("an authorization code for account-console", "ISSUED"),
    ("an authorization code for coa-mcp-cli", "stopped: IdpError"), ("an authorization code for account-console", "came back without a code"),
    ("a token for launchpad-web by the password grant", "ISSUED"), ("a token for coa-mcp-cli by the password grant", 200),
    ("a token for coa-mcp-cli by the password grant", 503), ("COA's entry, given the login name and password", 200),
    ("COA's entry, given the login name and password", 502),
])
def test_holding_nothing_means_a_plain_refusal_in_every_place(place, got):
    from lpcoa_acceptance import items_sso

    assert items_sso.held_nothing(HELD_NOTHING)
    assert not items_sso.held_nothing({**HELD_NOTHING, place: got})  # 拿到了，或者没问成：都不算"被拒"


@pytest.mark.parametrize("missing", ["an authorization code for ", "a token for "])
def test_holding_nothing_needs_every_kind_of_place_to_have_been_asked(missing):
    from lpcoa_acceptance import items_sso

    assert not items_sso.held_nothing({key: value for key, value in HELD_NOTHING.items() if not key.startswith(missing)})


def test_the_rehearsal_of_the_surface_item_names_the_applications_it_would_make(env, files, accept):
    code, out, _ = accept("--items", str(I.IDP_SURFACE), "--run-id", "r1", deps=False)
    assert code == 0, out
    assert "lpcoa-acc-r1-ap1" in out and "lpcoa-acc-r1-ap2" in out and "check-applications" in out and fakes.APPLICATIONS_FUNCTION in out


def test_a_failed_deployment_keeps_the_job_log_and_the_agent(env, files, accept):
    env.ready_model()
    env.console.deploy_outcome = "failed"
    accept("--items", str(I.AGENT), "--expect", str(I.AGENT), "--run-id", "r1", *EXECUTE)
    result = result_of(files, "r1", I.AGENT)
    saved = pathlib.Path(files["evidence"]) / "r1" / "item26" / "attempt-01" / "deploy-job.json"
    assert json.loads(saved.read_text())["events"] and "attempt-01/deploy-job.json" in result["artifacts"]
    state = json.loads((pathlib.Path(files["evidence"]) / "r1" / "state.json").read_text())
    assert state["agent"]["name"] == "lpacc-r1"  # 留着供诊断，清理时再删


def test_a_deployment_that_never_settles_fails_after_the_timeout(env, files, accept):
    env.ready_model()
    env.console.deploy_polls = 10_000
    code, _, _ = accept("--items", str(I.AGENT), "--expect", str(I.AGENT), "--run-id", "r1", *EXECUTE, "--agent-deploy-timeout-seconds", "60")
    result = result_of(files, "r1", I.AGENT)
    assert code == 1 and failed(result) == ["agent.deployed"] and result["highlights"]["seconds until the deployment settled"] is None


def test_the_model_item_does_not_register_again_what_is_already_there(env, files, accept):
    env.ready_model()
    code, _, _ = accept("--items", str(I.MODEL), "--expect", str(I.MODEL), "--run-id", "r1", *EXECUTE)
    assert code == 0 and not [change for change in env.changes if change[0].startswith("model")]
    assert result_of(files, "r1", I.MODEL)["highlights"]["provider"] == "was already registered"


def test_the_model_item_fails_when_the_key_parameter_is_empty(env, files, accept):
    env.console.parameter_holds_key = False
    code, _, _ = accept("--items", str(I.MODEL), "--expect", str(I.MODEL), "--run-id", "r1", *EXECUTE)
    result = result_of(files, "r1", I.MODEL)
    assert code == 1 and "HTTP 409" in result["reason"] and "model_providers.credential_missing" in result["reason"]


def test_a_provider_registered_at_another_address_is_not_the_one_asked_for(env, files, accept):
    env.ready_model()
    env.console.providers["mp_ready"]["base_url"] = "https://another-gateway.example.internal/v1"
    accept("--items", str(I.MODEL), "--expect", str(I.MODEL), "--run-id", "r1", *EXECUTE)
    assert failed(result_of(files, "r1", I.MODEL)) == ["provider.address"]


def test_the_agent_item_needs_the_model_in_the_catalog(env, files, accept):
    accept("--items", str(I.AGENT), "--expect", str(I.AGENT), "--run-id", "r1", *EXECUTE)
    assert failed(result_of(files, "r1", I.AGENT)) == ["model.in_the_catalog"]
    assert env.console.agents == {}


def test_a_credential_registered_from_a_wrong_key_is_registered_again_once_the_parameter_was_corrected(env, files, accept):
    """第一次跑时参数里的密钥不对，提供方和凭据已经登记上；参数改对之后重跑：主机按新值重登一次，探测通过。"""
    env.ready_model()
    env.console.registered_key_is_stale = True
    code, out, _ = accept("--items", str(I.MODEL), "--expect", str(I.MODEL), "--run-id", "r1", *EXECUTE)
    assert code == 0, out
    assert env.changes.count(("model_providers.credential", fakes.PROVIDER)) == 1
    assert any("registered it again" in name for name in result_of(files, "r1", I.MODEL)["recorded_not_judged"])


def test_a_key_stored_again_is_registered_again_although_the_consoles_own_probe_already_passes(env, files, accept):
    """参数重新存过之后，控制台自己的探测（读参数）已经是通的，凭据提供方里却还是登记时那一份。
    按版本号比，落后就重登；Agent 运行时用的是凭据提供方里的那一份。"""
    env.ready_model()
    env.key_parameter_versions[f"launchpad-{fakes.PROVIDER}-v3-api-key"] = 2
    code, out, _ = accept("--items", str(I.MODEL), "--expect", str(I.MODEL), "--run-id", "r1", *EXECUTE)
    assert code == 0, out
    assert env.changes.count(("model_providers.credential", fakes.PROVIDER)) == 1 and env.console.providers["mp_ready"]["key_version"] == 2
    code, _, _ = accept("--items", str(I.MODEL), "--expect", str(I.MODEL), "--run-id", "r1", *EXECUTE)  # 已经是现在的版本：不再重登
    assert code == 0 and env.changes.count(("model_providers.credential", fakes.PROVIDER)) == 1
    assert ("ssm:GetParameter", f"launchpad-{fakes.PROVIDER}-v3-api-key") not in env.aws  # 密钥的值从来不读


def test_a_registration_that_leaves_the_old_key_fails_the_item(env, files, accept):
    env.ready_model()
    env.key_parameter_versions[f"launchpad-{fakes.PROVIDER}-v3-api-key"] = 2
    env.console.registers_the_current_key = False
    code, _, _ = accept("--items", str(I.MODEL), "--expect", str(I.MODEL), "--run-id", "r1", *EXECUTE)
    assert code == 1 and failed(result_of(files, "r1", I.MODEL)) == ["provider.registered_key_is_the_parameters_current_one"]


def test_a_key_that_is_still_wrong_is_registered_again_once_and_the_item_fails(env, files, accept):
    env.ready_model()
    env.console.provider_probe = "failed"
    code, _, _ = accept("--items", str(I.MODEL), "--expect", str(I.MODEL), "--run-id", "r1", *EXECUTE)
    assert code == 1 and "provider.reachable_and_authenticated" in failed(result_of(files, "r1", I.MODEL))
    assert env.changes.count(("model_providers.credential", fakes.PROVIDER)) == 1  # 不会一直重登


def test_a_delete_that_never_answers_counts_when_the_agent_is_gone(env, files, accept):
    """删除请求要等 runtime 删完才有应答，客户端先等不及了，Agent 其实删掉了。读回为准，耗时留在结果里。"""
    env.ready_model()
    env.console.delete_answers = False
    code, out, _ = accept("--items", str(I.AGENT), "--expect", str(I.AGENT), "--run-id", "r1", *EXECUTE)
    result = result_of(files, "r1", I.AGENT)
    assert code == 0, out
    assert next(c for c in result["checks"] if c["name"] == "agent.deleted")["detail"] == {"delete": "no answer in time", "gone": True}
    assert env.console.agents and all(agent["status"] == "deleted" for agent in env.console.agents.values())


def test_the_read_back_after_a_delete_survives_the_administrators_session_ending(env, files, accept):
    """删除的那两分钟里别人用内置管理员登出了一次，它的所有会话都失效；读回拿到 401，不能当成"还没删掉"。
    读回每次先看会话还在不在，不在就重新登录。真没删掉的仍然是红的，并写明读回拿到的状态。"""
    env.ready_model()
    env.console.admin_signed_out_elsewhere_during_delete = True
    code, out, _ = accept("--items", str(I.AGENT), "--expect", str(I.AGENT), "--run-id", "r1", *EXECUTE)
    assert code == 0, out
    assert next(c for c in result_of(files, "r1", I.AGENT)["checks"] if c["name"] == "agent.deleted")["detail"] == {"delete": 200, "gone": True}
    env.console.delete_removes = False
    code, _, _ = accept("--items", str(I.AGENT), "--expect", str(I.AGENT), "--run-id", "r2", *EXECUTE)
    assert code == 1
    assert next(c for c in result_of(files, "r2", I.AGENT)["checks"] if c["name"] == "agent.deleted")["detail"] == {"delete": 200, "gone": False, "last read-back (HTTP status)": 200}


@pytest.mark.parametrize("number", [I.AGENT, I.PLATFORM, I.AGENT_QUESTIONS])
def test_an_item_that_waits_for_a_deployment_survives_the_administrators_session_ending(env, files, accept, number):
    """等部署的几分钟里别人用内置管理员登出了一次：轮询和之后问 Agent、删 Agent 的请求不能都停在 401 上。
    内置管理员的会话每次用之前都看一眼，失效就重新登录。"""
    env.ready_first_admin()
    env.ready_model()
    env.console.admin_signed_out_elsewhere_during_deploy = True
    code, out, _ = accept("--items", str(number), "--expect", str(number), "--run-id", "r1", *EXECUTE)
    assert code == 0, out
    assert env.console.admin_epoch >= 1 and all(agent["status"] == "deleted" for agent in env.console.agents.values())


def test_an_agent_is_built_with_the_tool_reference_the_registry_offers(env, files, accept):
    """网关工具的引用带着记录号和这个工作区的网关号（控制台的向导就是这样拼的）；只写名字的引用后端拒绝。"""
    env.ready_model()
    env.ready_first_admin()  # the data question is asked by a person who holds a grant in COA
    assert accept("--items", str(I.PLATFORM), "--expect", str(I.PLATFORM), "--run-id", "r1", *EXECUTE)[0] == 0
    [spec] = [agent["spec"] for agent in env.console.agents.values() if agent["name"].endswith("-tool")]
    assert spec["tools"] == [{"type": "gateway", "name": "coa", "config": {"record_id": "record-coa", "gateway_id": fakes.GATEWAY_ID}}]


def test_the_trace_is_judged_once_the_model_spans_have_arrived_not_at_the_first_three_spans(env, files, accept):
    """追踪里先有工具和别的跨度（27 秒时已经有三条），模型的跨度晚一些才到。"""
    env.ready_model()
    env.ready_first_admin()  # the data question is asked by a person who holds a grant in COA
    env.console.trace_model_spans_after = 4
    code, out, _ = accept("--items", str(I.PLATFORM), "--expect", str(I.PLATFORM), "--run-id", "r1", *EXECUTE)
    result = result_of(files, "r1", I.PLATFORM)
    assert code == 0, out
    judged = next(c for c in result["checks"] if c["name"] == "trace.has_model_activity")["detail"]
    assert {"model", "runtime"} <= set(judged["categories"]) and judged["waited (s)"] > result["highlights"]["seconds until the trace appeared"]
    saved = json.loads(next((pathlib.Path(files["evidence"]) / "r1" / f"item{I.PLATFORM}").rglob("trace.json")).read_text())
    assert saved["span_count"] == 4 and {span["category"] for span in saved["spans"]} == {"runtime", "model", "tool"}


def test_the_only_administrator_row_is_withdrawn_through_the_provider_because_the_console_will_not_demote_it(env, files, accept):
    """用户表里没有别的管理员时，临时升成管理员的测试账号改不回成员（409 users.last_admin）。
    走身份源收回这个人的那条路，读回它不再是管理员；这套环境里原来没有管理员账号，跑完也没有。"""
    code, out, _ = accept("--items", str(I.NO_GRANT), "--expect", str(I.NO_GRANT), "--run-id", "r1", *EXECUTE)
    result = result_of(files, "r1", I.NO_GRANT)
    assert code == 0, out
    assert not [row for row in env.console.users.values() if row["role"] == "admin"]
    assert "lpcoa-acc-r1-a@example.com" not in {row["email"] for row in env.console.users.values()}
    assert next(c for c in result["checks"] if c["name"] == "console_administrator.the_test_account_is_one_no_longer")["detail"]["code"] == "users.last_admin"
    assert accept("--items", str(I.MEMBERS), "--expect", str(I.MEMBERS), "--run-id", "r1", *EXECUTE)[0] == 0  # 这个账号之后还能再用


def test_with_another_administrator_the_test_account_is_simply_made_a_member_again(env, files, accept):
    env.console.users["someone"] = {"id": "someone", "username": "someone", "email": "someone@example.com", "role": "admin", "status": "active",
                                    "workspaces": ["default"], "idp_sub": "sub-someone", "epoch": 0}
    code, out, _ = accept("--items", str(I.NO_GRANT), "--expect", str(I.NO_GRANT), "--run-id", "r1", *EXECUTE)
    assert code == 0, out
    row = next(row for row in env.console.users.values() if row["email"] == "lpcoa-acc-r1-a@example.com")
    assert (row["role"], row["status"]) == ("member", "active") and env.idp.users["lpcoa-acc-r1-a@example.com"]["enabled"] is True


def test_a_test_account_that_stays_an_administrator_fails_the_item(env, files, accept):
    env.idp.notifies_console = False  # 身份源收回了这个人，控制台却没有跟着停掉它
    env.console.directory_configured = False
    code, _, _ = accept("--items", str(I.NO_GRANT), "--expect", str(I.NO_GRANT), "--run-id", "r1", *EXECUTE, "--disable-wait-seconds", "30")
    assert code == 1 and failed(result_of(files, "r1", I.NO_GRANT)) == ["console_administrator.the_test_account_is_one_no_longer"]


def test_the_platform_item_talks_through_the_chat_route(env, files, accept):
    """这一项的三轮都发到对话页那条路（成员在对话页用的就是它，带事件流），不发到同步的 /invoke；每一轮都记进了对话。"""
    env.ready_model()
    env.ready_first_admin()  # the data question is asked by a person who holds a grant in COA
    code, out, _ = accept("--items", str(I.PLATFORM), "--expect", str(I.PLATFORM), "--run-id", "r1", *EXECUTE)
    assert code == 0, out
    posts = [url.split("/api/")[1].split("/")[0] for method, url in env.requests if method == "POST" and ("/api/chat/" in url or url.endswith("/invoke"))]
    assert posts == ["chat", "chat", "chat"]
    asked = [body for body in (chat for chat in env.console.chats.values())]
    assert len(asked) == 2 and all(chat["listed"] for chat in asked)  # 两个对话：问数据的一轮，记颜色的两轮
    # 问数据的那一轮是第一个管理员问的（COA 按人授权，验收开的成员没有授权；内置管理员没有令牌，读不到数据），问的是题目文件的第一题
    tool_chat, memory_chat = asked
    assert tool_chat["said"] == [fakes.QUESTIONS["questions"][0]["question"]] and tool_chat["owner"] != memory_chat["owner"]
    assert memory_chat["owner"] == next(row["id"] for row in env.console.users.values() if row["email"] == "lpcoa-acc-r1-a@example.com")
    result = result_of(files, "r1", I.PLATFORM)
    assert {"gateway_tool.answer_has_the_values_from_the_data", "tool_conversation.listed_to_no_member", "tool_conversation.a_member_cannot_read_it",
            "tool_conversation.another_member_reads_none_of_the_conversation_elsewhere"} <= {c["name"] for c in result["checks"] if c["status"] == "pass"}
    saved = json.loads(next((pathlib.Path(files["evidence"]) / "r1" / f"item{I.PLATFORM}").rglob("what-another-member-reads-tool_conversation.json")).read_text())
    # 找的是问题本身和够长的值：管理员（对照）在对话原文里读得到，另一个成员哪里都读不到
    assert saved["words looked for"] == [fakes.QUESTIONS["questions"][0]["question"], "188000"]
    assert any(read["words of the conversation found"] for read in saved["the member who opened the conversation"].values())
    assert not any(read["words of the conversation found"] for read in saved["another member"].values())


@pytest.mark.parametrize("defect", [False, True], ids=["the product", "as found on the new environment"])
def test_what_another_member_is_answered_for_a_conversation_on_the_trace_and_observability_routes(env, files, accept, defect):
    """越权读：另一个成员（没有任何权限）问别人的对话，对话页的追踪栏答 404，

    可观测页的几个地址答 403（没有“部署”或“评估运行”权限的成员进不了可观测页），哪个应答里都没有对话里的字。
    缺陷开关打开时：可观测页的地址都答 200，对话原文那一个带着对话里的字，这一条检查是红的。"""
    env.ready_model()
    env.ready_first_admin()  # the data question is asked by a person who holds a grant in COA
    env.console.observability_shows_others_conversations = defect
    code, out, _ = accept("--items", str(I.PLATFORM), "--expect", str(I.PLATFORM), "--run-id", "r1", *EXECUTE)
    saved = json.loads(next((pathlib.Path(files["evidence"]) / "r1" / f"item{I.PLATFORM}").rglob("what-another-member-reads.json")).read_text())
    theirs = saved["another member"]
    statuses = {name: read["status"] for name, read in theirs.items()}
    words = {name for name, read in theirs.items() if read["words of the conversation found"]}
    check = "sessions.another_member_reads_none_of_the_conversation_elsewhere"
    assert statuses["the chat page's trace rail"] == 404
    observability = {name: status for name, status in statuses.items() if name.startswith("observability")}
    if defect:
        assert code == 1 and check in failed(result_of(files, "r1", I.PLATFORM)), out
        assert set(observability.values()) == {200} and len(observability) >= 3
        assert "observability: the session's transcript" in words
    else:
        assert code == 0 and check not in failed(result_of(files, "r1", I.PLATFORM)), out
        assert set(observability.values()) == {403} and len(observability) >= 3
        assert {theirs[name]["code"] for name in observability} == {"auth.permission_required"}
        assert words == set()


def test_the_data_pages_item_needs_an_approved_console_account(env, files, accept):
    user = env.idp.users[fakes.FIRST_ADMIN_EMAIL]
    user["password"], user["temporary"] = fakes.CHOSEN_PASSWORD, False
    accept("--items", str(I.DATA_PAGES), "--expect", str(I.DATA_PAGES), "--run-id", "r1", *EXECUTE)
    result = result_of(files, "r1", I.DATA_PAGES)
    assert failed(result) == ["console.signed_in"] and "item 22" in str(result["checks"][0]["detail"])


def test_the_data_pages_item_asks_the_provider_for_nothing_and_sends_the_session_only(env, files, accept):
    env.ready_first_admin()
    assert accept("--items", str(I.DATA_PAGES), "--expect", str(I.DATA_PAGES), "--run-id", "r1", *EXECUTE)[0] == 0
    posts = [url for method, url in env.requests if method == "POST" and "/login-actions/" in url]
    assert len(posts) == 1  # 只有控制台登录那一次提交了表单
    assert not [url for _, url in env.requests if "/protocol/openid-connect/token" in url]  # 没有向身份源要过任何令牌
    read = [headers for url, headers in env.sent if url == f"{fakes.CONSOLE}/api/coa/data/namespaces/{fakes.NAMESPACE}"]
    assert read and all("launchpad_session=" in headers.get("Cookie", "") and "Authorization" not in headers for headers in read)
    # 到了 COA 的每一次转发用的都是登录的这个人；没有会话的、内置管理员的、别的站点的请求一次都没有到
    assert set(env.console.forwarded_as) == {fakes.FIRST_ADMIN_EMAIL} and len(env.console.forwarded_as) == 4


def test_a_wiring_step_that_cannot_run_is_a_failed_item_not_a_pass(env, files, accept):
    env.wiring.targets.clear()
    code, _, _ = accept("--items", str(I.COA_TOOLS), "--expect", str(I.COA_TOOLS), "--run-id", "r1", *EXECUTE)
    result = result_of(files, "r1", I.COA_TOOLS)
    assert code == 1 and "target.exists" in failed(result)


def test_the_wiring_report_is_kept_next_to_the_result(env, files, accept):
    accept("--items", str(I.COA_TOOLS), "--expect", str(I.COA_TOOLS), "--run-id", "r1", *EXECUTE)
    report = json.loads((pathlib.Path(files["evidence"]) / "r1" / "item27" / "attempt-01" / "coa-wiring-smoke-granted.json").read_text())
    assert report["step"] == "smoke-granted" and report["mode"] == "execute" and report["ok"] is True
    result = result_of(files, "r1", I.COA_TOOLS)
    assert result["highlights"]["the six tools"] == "16 of 16 checks pass"
    assert result["highlights"]["calls that must be refused"] == "14 of 14 checks pass"  # 每一种另核对“不是因为没带用户被拒的”
    assert result["highlights"]["a call without a user token"] == "1 of 1 checks pass"
    # 直接经网关的只有那一次不带令牌的调用；带数据的 11 次是以合成账号的身份经控制台发的
    assert env.wiring.tool_calls() == [("coa___list_metrics", {"namespaceId": fakes.NAMESPACE})]
    assert [method for method, _ in env.wiring.mcp_requests].count("console:tools/call") == 11


def test_an_identity_function_that_fails_is_a_failed_item(env, files, accept):
    env.failing_actions.add("add-user")
    code, _, _ = accept("--items", str(I.NEW_USER), "--expect", str(I.NEW_USER), "--run-id", "r1", *EXECUTE)
    result = result_of(files, "r1", I.NEW_USER)
    assert code == 1 and result["status"] == "fail" and "add-user" in result["reason"]


def test_a_temporary_password_stored_under_another_deployment_is_refused(env, files, accept, monkeypatch):
    monkeypatch.setattr(fakes, "SECRET_PREFIX", "coa-dev-idp/")
    code, _, _ = accept("--items", str(I.NEW_USER), "--expect", str(I.NEW_USER), "--run-id", "r1", *EXECUTE)
    result = result_of(files, "r1", I.NEW_USER)
    assert code == 1 and "coa3-v3-idp/users/" in result["reason"]
    assert not [call for call in env.aws if call[0] == "secretsmanager:GetSecretValue"]  # 没有去读别的环境的密钥


def test_first_admin_item_is_not_run_without_its_credentials(env, files, accept):
    """环境变量没给：执行模式在连云之前就拒绝，不会把这一项记成通过。"""
    code, _, err = accept("--items", str(I.FIRST_ADMIN), "--run-id", "r1", *EXECUTE, environ={}, deps=False)
    assert code == 2 and "first_admin.credentials_in_environment" in err


def test_a_sign_in_the_console_refuses_is_told_from_one_it_accepts(env):
    """身份源放行、控制台拒绝（账号在控制台里被停用）：结果是"控制台拒绝"和它的错误码，不是"进了控制台"。"""
    from lpcoa_acceptance import idp
    from lpcoa_acceptance.console import Console
    from lpcoa_acceptance.http import Agent

    env.ready_first_admin()
    env.console.users["user-first"]["status"] = "disabled"
    visitor = Console(Agent(env.transport), fakes.CONSOLE, "default")
    result = visitor.sso_sign_in(idp.Account(fakes.FIRST_ADMIN, fakes.CHOSEN_PASSWORD), fakes.ISSUER)
    assert (result.kind, result.code) == ("refused", "auth.account_disabled")
    assert visitor.auth_status()["authenticated"] is False


def test_the_backups_item_reads_this_deployments_stores_and_nothing_else(env, files, accept):
    env.stores.page_size = 1  # 栈的清单要翻页
    code, out, _ = accept("--items", str(I.BACKUPS), "--expect", str(I.BACKUPS), "--run-id", "r1", *EXECUTE)
    assert code == 0, out
    read = [name for call, name in env.aws if call.split(":")[0] in ("dynamodb", "rds", "neptune", "cloudformation")]
    assert sorted(read) == ["coa3-v3-authnz", "coa3-v3-grants", "coa3-v3-graph", "coa3-v3-identity", "coa3-v3-idp-db",
                            "coa3-v3-mcp", "coa3-v3-mcp-service-calls", "coa3-v3-roles", "coa3-v3-storage"]  # 冻结环境的栈、Launchpad 的栈都没有读
    assert not [call for call, _ in env.aws if call.startswith("s3:")]  # 控制台主机的台账没有备份：没有桶可读
    assert env.changes == [] and env.wiring.changes == []
    result = result_of(files, "r1", I.BACKUPS)
    assert [check["name"] for check in result["checks"]] == [
        "data_stores.every_kind_found", "data_stores.restorable_to_a_recent_point", "exemptions.name_existing_stores"]
    assert result["checks"][0]["detail"] == {"table": 3, "database instance": 1, "graph cluster": 1}
    assert "restore drill" in result["highlights"]["not covered here"] and "no backup" in result["highlights"]["not covered here"]


def test_a_table_named_as_exempt_is_not_judged_and_a_made_up_exemption_is_refused(env, files, accept):
    env.stores.pitr["coa3-v3-mcp-service-calls"] = "DISABLED"
    code, _, _ = accept("--items", str(I.BACKUPS), "--expect", str(I.BACKUPS), "--run-id", "r1", *EXECUTE)
    assert code == 1 and "coa3-v3-mcp-service-calls" in str(result_of(files, "r1", I.BACKUPS)["checks"][1]["detail"])
    code, _, _ = accept("--items", str(I.BACKUPS), "--expect", str(I.BACKUPS), "--run-id", "r2", *EXECUTE, "--backup-exempt", "coa3-v3-mcp-service-calls")
    result = result_of(files, "r2", I.BACKUPS)
    assert code == 0 and result["highlights"]["exempt on purpose (--backup-exempt)"] == ["coa3-v3-mcp-service-calls"]
    code, _, _ = accept("--items", str(I.BACKUPS), "--expect", str(I.BACKUPS), "--run-id", "r3", *EXECUTE, "--backup-exempt", "coa3-v3-no-such-table",
                        "--backup-exempt", "coa3-v3-mcp-service-calls")
    assert code == 1 and failed(result_of(files, "r3", I.BACKUPS)) == ["exemptions.name_existing_stores"]


def test_an_expired_account_gets_no_data_although_the_provider_still_knows_it(env, files, accept):
    """到期只在控制台里：身份源的账号和会话照旧，数据请求照样被拒，延期之后恢复。"""
    code, out, _ = accept("--items", str(I.EXPIRY), "--expect", str(I.EXPIRY), "--run-id", "r1", *EXECUTE)
    assert code == 0, out
    email = "lpcoa-acc-r1-exp@example.com"
    assert env.idp.users[email]["enabled"] is True and email in env.idp.sessions.values()
    assert env.console.forwarded_as == [email, email]  # 到期之前一次，延期之后一次；到期期间一次都没有转发


def test_an_account_left_expired_by_an_interrupted_run_is_extended_before_the_item_runs_again(env, files, accept):
    """到期那一项做到一半断了（后端重启、连接断开），连"改回去"也没做成：重跑时先把它延回去，不停在"登不进来"上。"""
    assert accept("--items", str(I.EXPIRY), "--expect", str(I.EXPIRY), "--run-id", "r1", *EXECUTE)[0] == 0
    row = next(r for r in env.console.users.values() if r["email"] == "lpcoa-acc-r1-exp@example.com")
    row["expires_at"] = 1.0
    code, out, _ = accept("--items", str(I.EXPIRY), "--expect", str(I.EXPIRY), "--run-id", "r1", *EXECUTE)
    assert code == 0, out
    assert row["expires_at"] is None


def test_items_that_change_an_account_for_a_moment_put_it_back(env, files, accept):
    """到期那一项把账号延回去；没有授权那一项把临时的管理员降回成员；成员那一项把工作区授权还回去。"""
    code, out, _ = accept("--items", "33,38,37", "--expect", "33,38,37", "--run-id", "r1", *EXECUTE)
    assert code == 0, out
    rows = {row["email"]: row for row in env.console.users.values()}
    assert rows["lpcoa-acc-r1-exp@example.com"]["expires_at"] is None and env.idp.users["lpcoa-acc-r1-exp@example.com"]["enabled"] is True
    assert not [row for row in rows.values() if row["role"] == "admin"]  # 临时升的管理员没有留下
    assert rows["lpcoa-acc-r1-b@example.com"]["workspaces"] == ["default"]


def test_a_failing_check_does_not_keep_an_account_from_being_put_back(env, files, accept):
    env.system_health_open_to_everyone = True
    env.console.revoked_workspace_is_refused = False
    code, _, _ = accept("--items", "38,37", "--expect", "38,37", "--run-id", "r1", *EXECUTE)
    rows = {row["email"]: row for row in env.console.users.values()}
    assert code == 1 and not [row for row in rows.values() if row["role"] == "admin"] and rows["lpcoa-acc-r1-b@example.com"]["workspaces"] == ["default"]


def test_the_concurrent_item_opens_the_class_and_the_teardown_deletes_it(env, files, accept):
    code, _, _ = accept("--items", str(I.CONCURRENT), "--expect", str(I.CONCURRENT), "--run-id", "r1", *EXECUTE, "--concurrent-sign-ins", "12")
    assert code == 0 and len([email for email in env.idp.users if "-c" in email]) == 12
    assert len([row for row in env.console.users.values() if row["status"] == "pending"]) == 12
    code, _, _ = accept("--teardown", "--run-id", "r1", *EXECUTE)
    assert code == 0 and not [email for email in env.idp.users if email.startswith("lpcoa-acc-r1")]
    assert not [row for row in env.console.users.values() if row["email"].startswith("lpcoa-acc-r1")]


def test_the_read_only_items_change_nothing_and_read_this_environment_only(env, files, accept):
    code, out, _ = accept("--items", "39,40,42", "--expect", "39,40,42", "--run-id", "r1", *EXECUTE)
    assert code == 0, out
    assert env.changes == [] and env.wiring.changes == []
    stacks = {name for call, name in env.aws if call.startswith("cloudformation:")}
    assert stacks == {f"coa3-v3-{name}" for name in ("storage", "identity", "authnz", "namespace", "sources", "serve", "metric-service", "ontology")} | {fakes.HOST_STACK}
    written = "".join(path.read_text() for path in pathlib.Path(files["evidence"]).rglob("*") if path.is_file())
    assert "service-client-secret-0001" not in written and "eyJ" not in written.replace("eyJ…", "")


def test_an_address_that_is_a_name_leaves_the_protection_item_not_run(env, files, accept):
    """固定地址按 IP 读回；给的是名字时这一条读不了，整项记没跑，不记通过。"""
    base = [*fakes.base_args(files["ca"], files["evidence"]), *fakes.item_args(files["fixture"])]
    base[base.index("--console-url") + 1] = "https://console.example.internal:8443"
    code, _, _ = accept("--items", str(I.PROTECTION), "--expect", str(I.PROTECTION), "--run-id", "r1", *EXECUTE, base=base)
    assert code in (1, 2)


# ---- 29、30：网关上挂着拦截器时，开关和限额以测试账户本人经控制台验 ----
#
# 这两项保证的：停用之后经网关调 COA 的调用被专用服务拒掉、启用后恢复（29）；限额拦得住超出的调用、之后恢复（30）。
# 挂着拦截器时不带令牌的调用到不了 COA，这两条由“以 --data-user-login 这个账户经控制台发的调用”担着；没挂时用不带令牌的直连调用验。

EXCLUSIVE = f"{I.KILLSWITCH},{I.LIMITS}"


def _wiring_report(files, number: int, step: str) -> dict:
    folder = pathlib.Path(files["evidence"]) / "r1" / f"item{number:02d}"
    return json.loads(next(folder.rglob(f"coa-wiring-{step}.json")).read_text())


def test_behind_the_interceptor_the_switch_and_the_limits_are_checked_as_the_data_user(env, files, accept):
    env.wiring.interceptor_attached = True
    code, out, _ = accept("--items", EXCLUSIVE, "--expect", EXCLUSIVE, "--run-id", "r1", *EXECUTE, environ={})
    assert code == 0, out
    for number, step in ((I.KILLSWITCH, "check-killswitch"), (I.LIMITS, "check-limits")):
        report = _wiring_report(files, number, step)
        assert report["ok"] and report["data"]["behind_interceptor"] is True
        assert "user.signed_in" not in failed(result_of(files, "r1", number))
    switch = _wiring_report(files, I.KILLSWITCH, "check-killswitch")["data"]["calls"]
    assert [(row["via"], row["isError"]) for row in switch] == [("console", False), ("console", True), ("console", False)]
    assert env.wiring.tool_calls() == []  # 没有一次不带令牌的直连调用
    assert [login for login, _, _ in env.wiring.sign_ins] == [fakes.wiring_fakes.USER_LOGIN] * 2


@pytest.mark.parametrize("flaw, number, check", [("switch_works", I.KILLSWITCH, "disabled.next_call_refused"),
                                                 ("limiter_works", I.LIMITS, "minute.next_calls_refused")])
def test_behind_the_interceptor_a_switch_or_a_limiter_without_effect_fails_its_item(env, files, accept, flaw, number, check):
    env.wiring.interceptor_attached = True
    setattr(env.wiring, flaw, False)
    code, out, _ = accept("--items", str(number), "--expect", str(number), "--run-id", "r1", *EXECUTE, environ={})
    assert code == 1 and {check, "coa_wiring.exit_status"} <= set(failed(result_of(files, "r1", number))), out


def test_behind_the_interceptor_the_two_items_say_what_they_need_when_there_is_no_test_account(env, files, accept):
    """统一登录还没接通的一轮没有测试账户：挂着拦截器的网关上这两项做不了，不改任何东西，并说该给什么。"""
    env.wiring.interceptor_attached = True
    reason = "the unified sign-in is not connected to the data service yet"
    code, out, _ = accept("--items", EXCLUSIVE, "--expect", EXCLUSIVE, "--run-id", "r1", *EXECUTE, "--without-end-user-identity", reason, environ={})
    assert code == 1, out
    for number in (I.KILLSWITCH, I.LIMITS):
        result = result_of(files, "r1", number)
        assert {"coa_wiring.ran", "coa_wiring.exit_status"} <= set(failed(result))
        ran = next(check for check in result["checks"] if check["name"] == "coa_wiring.ran")
        assert "--user-login" in json.dumps(ran, ensure_ascii=False)
        assert "--data-user-login" in json.dumps(result["observations"], ensure_ascii=False)
    assert env.wiring.mutations() == [] and env.wiring.sign_ins == []


def test_without_the_interceptor_the_two_items_send_their_calls_without_a_user(env, files, accept):
    code, out, _ = accept("--items", EXCLUSIVE, "--expect", EXCLUSIVE, "--run-id", "r1", *EXECUTE, environ={})
    assert code == 0, out
    report = _wiring_report(files, I.KILLSWITCH, "check-killswitch")
    assert report["data"]["behind_interceptor"] is False and all("via" not in row for row in report["data"]["calls"])
    assert env.wiring.sign_ins == []  # 给了测试账户也不登录


# ---- 控制台读模型网关密钥的参数是部署时指定的已有参数 ---------------------------------------

SHARED_KEY = "shared-modelgw-key"  # 操作者自己的参数：名字不带这套环境的后缀


def test_the_model_item_points_a_new_provider_at_the_parameter_the_deployment_named(env, files, accept):
    env.key_parameter_versions[SHARED_KEY] = 4
    code, out, _ = accept("--items", str(I.MODEL), "--expect", str(I.MODEL), "--run-id", "r1", *EXECUTE, "--model-key-parameter", SHARED_KEY)
    assert code == 0, out
    [provider] = env.console.providers.values()
    # 凭据提供方仍是这套环境自己的；读密钥的参数是给定的那一个，版本号也是它的
    assert (provider["credential_provider"], provider["credential_ssm_parameter"]) == (f"launchpad-{fakes.PROVIDER}-v3", SHARED_KEY)
    assert provider["key_version"] == 4
    assert ("ssm:GetParameter", SHARED_KEY) not in env.aws  # 密钥的值从来不读
    assert not failed(result_of(files, "r1", I.MODEL))


def test_a_provider_that_reads_another_parameter_than_the_one_named_fails_the_item(env, files, accept):
    """已经登记的提供方读的是这套环境自己的那一份，部署时却指定了已有的参数：验收说出来，不替人改。"""
    env.ready_model()
    code, _, _ = accept("--items", str(I.MODEL), "--expect", str(I.MODEL), "--run-id", "r1", *EXECUTE, "--model-key-parameter", SHARED_KEY)
    assert code == 1 and failed(result_of(files, "r1", I.MODEL)) == ["provider.reads_the_parameter_the_deployment_named"]
    assert not [change for change in env.changes if change[0].startswith("model")]


def test_a_provider_already_pointed_at_the_named_parameter_passes(env, files, accept):
    env.ready_model()
    env.console.providers["mp_ready"]["credential_ssm_parameter"] = SHARED_KEY
    env.key_parameter_versions[SHARED_KEY] = 1
    code, out, _ = accept("--items", str(I.MODEL), "--expect", str(I.MODEL), "--run-id", "r1", *EXECUTE, "--model-key-parameter", SHARED_KEY)
    assert code == 0, out
    assert not [change for change in env.changes if change[0].startswith("model")]


def test_without_the_named_parameter_a_new_provider_reads_the_environments_own(env, files, accept):
    code, out, _ = accept("--items", str(I.MODEL), "--expect", str(I.MODEL), "--run-id", "r1", *EXECUTE)
    assert code == 0, out
    [provider] = env.console.providers.values()
    assert provider["credential_ssm_parameter"] == f"launchpad-{fakes.PROVIDER}-v3-api-key"
    checks = {check["name"] for check in result_of(files, "r1", I.MODEL)["checks"]}
    assert "provider.reads_the_parameter_the_deployment_named" not in checks


@pytest.mark.parametrize("name", ["/shared/key", "a b", "k" * 129])
def test_a_named_parameter_that_is_not_a_flat_name_is_refused_before_anything_runs(env, files, accept, name):
    code, _, err = accept("--items", str(I.MODEL), "--expect", str(I.MODEL), "--run-id", "r1", *EXECUTE, "--model-key-parameter", name)
    assert code == 2 and "model_key_parameter.shape" in err
    assert env.changes == []
