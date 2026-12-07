"""开放的数据域：在控制项里，由 set-namespaces 写、check-namespaces 核对、check-pin 验证它确实管用。"""

from __future__ import annotations

import inspect
import json
import uuid

import pytest
import wiring_fakes as fakes
from wiring_fakes import AWS_ARGS, BASE_ARGS, IDS, NAMESPACE, OTHER_NAMESPACE, PRINCIPAL, PRINCIPAL_ARGS, World, check, failed

from coa_wiring import cli, coa, guard, steps

ACTION = "set-service-identity-namespaces"
PIN = {"probe_tool": "list_metrics", "attempts": 3}
OPERATOR = "arn:aws-cn:sts::000000000000:assumed-role/operator/session"


@pytest.fixture
def world() -> World:
    world = World()
    world.add_target()
    world.granted = True
    return world


def writes(world: World) -> list[dict]:
    return [arguments for action, arguments in world.changes if action == ACTION]


# ---- 每一步共同的前置：实际开放的数据域里有 --namespace-id ----------------------------------


def test_the_pin_is_read_from_the_control_item(world, run):
    report = run(steps.precheck, execute=False)
    assert report.ok, failed(report)
    assert check(report, "runtime.namespace_pinned")["actual"] == [NAMESPACE]
    assert report.data["pin"] == {
        "controlItem": [NAMESPACE], "controlItemMalformed": False, "setAt": world.pin_set_at, "setBy": world.pin_set_by,
    }  # fmt: skip


@pytest.mark.parametrize("pin", [None, [OTHER_NAMESPACE]])
def test_a_control_item_that_does_not_list_the_namespace_fails_the_precondition_and_says_what_to_do(world, run, pin):
    world.pin = pin
    report = run(steps.precheck, execute=False)
    assert failed(report) == ["runtime.namespace_pinned"]
    assert "set-namespaces --execute" in check(report, "runtime.namespace_pinned")["detail"]


def test_without_the_principal_the_control_item_cannot_be_read_and_the_check_is_skipped_not_passed(world, run):
    ids = type(IDS)(**{**IDS.__dict__, "principal": None})
    report = run(steps.precheck, execute=False, ids=ids)
    assert report.ok
    assert "runtime.namespace_pinned" not in [item.id for item in report.checks]
    (skipped,) = [item for item in report.skipped if item["id"] == "runtime.namespace_pinned"]
    assert "--principal" in skipped["reason"]


class TestWhenTheControlPlaneReturnsNoEnvironmentVariables:
    """控制面没有返回 runtime 的环境变量：开放的数据域照样按控制项判，那是它唯一的来源。"""

    @pytest.fixture(autouse=True)
    def no_environment(self, world):
        del world.runtime["environmentVariables"]

    def test_the_precondition_is_judged_by_the_control_item(self, world, run):
        report = run(steps.precheck, execute=False)
        assert report.ok, failed(report)
        assert check(report, "runtime.namespace_pinned")["actual"] == [NAMESPACE]
        assert [item["id"] for item in report.skipped] == ["runtime.settings"]
        world.pin = [OTHER_NAMESPACE]
        assert failed(run(steps.precheck, execute=False)) == ["runtime.namespace_pinned"]

    def test_set_namespaces_writes_and_clears(self, world, run):
        world.pin = None
        report = run(steps.set_namespaces, clear=False)
        assert report.ok and world.pin == [NAMESPACE]
        report = run(steps.set_namespaces, clear=True)
        assert report.ok, failed(report)
        assert world.pin is None and [item["id"] for item in report.skipped] == ["runtime.settings"]

    def test_check_pin_runs(self, world, run):
        report = run(steps.check_pin, **PIN)
        assert report.ok, failed(report)
        assert world.mutations() == [ACTION] * 3 and world.pin == [NAMESPACE]


# ---- check-namespaces：只读 ---------------------------------------------------------------


def test_check_namespaces_passes_when_the_control_item_lists_exactly_the_namespace(world, run):
    report = run(steps.check_namespaces, execute=False)
    assert report.ok, failed(report)
    assert check(report, "pin.is_namespace_id")["actual"] == [NAMESPACE]
    assert world.mutations() == [] and world.mcp_requests == []


@pytest.mark.parametrize("pin", [None, [OTHER_NAMESPACE], [NAMESPACE, OTHER_NAMESPACE]])
def test_check_namespaces_fails_on_anything_else(world, run, pin):
    world.pin = pin
    report = run(steps.check_namespaces, execute=False)
    assert failed(report) == ["pin.is_namespace_id"]
    assert check(report, "pin.is_namespace_id")["detail"] == steps.PIN_HINT


def test_check_namespaces_reports_a_pin_somebody_edited_into_another_type(world, run):
    world.pin_item = {"S": NAMESPACE}
    report = run(steps.check_namespaces, execute=False)
    assert failed(report) == ["pin.readable"]
    assert "拒绝一切调用" in check(report, "pin.readable")["detail"]


# ---- set-namespaces -----------------------------------------------------------------------


def test_set_namespaces_writes_on_the_condition_of_what_it_read_and_reads_back(world, run):
    world.pin, world.pin_set_by = None, None
    report = run(steps.set_namespaces, clear=False)
    assert report.ok, failed(report)
    assert writes(world) == [{"namespaces": [NAMESPACE], "expected": [], "by": OPERATOR}]
    assert world.pin == [NAMESPACE] and world.pin_set_by == OPERATOR
    assert check(report, "pin.readback")["actual"] == [NAMESPACE]
    assert report.data["pin"]["before"] == [] and report.data["pin"]["after"] == [NAMESPACE] and report.data["pin"]["changed"]
    # 写数据域不经网关发任何调用，也不启用、不停用。
    assert world.mcp_requests == [] and world.mutations() == [ACTION]


def test_replacing_the_pin_states_the_one_that_is_there(world, run):
    world.pin = [OTHER_NAMESPACE]
    report = run(steps.set_namespaces, clear=False)
    assert report.ok, failed(report)
    assert writes(world) == [{"namespaces": [NAMESPACE], "expected": [OTHER_NAMESPACE], "by": OPERATOR}]
    assert check(report, "set.previous")["actual"] == [OTHER_NAMESPACE]


def test_set_namespaces_does_nothing_when_the_pin_is_already_that(world, run):
    report = run(steps.set_namespaces, clear=False)
    assert report.ok and check(report, "pin.already_set")["ok"]
    assert world.mutations() == [] and report.data["pin"]["changed"] is False


def test_dry_run_plans_the_conditional_write_and_changes_nothing(world, run):
    world.pin = None
    report = run(steps.set_namespaces, execute=False, clear=False)
    assert report.ok and world.mutations() == [] and world.pin is None
    assert len(report.planned) == 2
    assert ACTION in report.planned[0] and f"namespaces=['{NAMESPACE}']" in report.planned[0] and "expected=[]" in report.planned[0]


def test_clear_takes_the_pin_away_and_the_next_call_is_refused(world, run):
    report = run(steps.set_namespaces, clear=True)
    assert report.ok, failed(report)
    assert writes(world) == [{"namespaces": [], "expected": [NAMESPACE], "by": OPERATOR}]
    assert world.pin is None
    text, is_error = world.tool_call("list_metrics", {})
    assert is_error and coa.NO_PIN_TEXT in text


def test_a_pin_somebody_else_changed_in_between_is_not_overwritten(world, run):
    """读到之后、写入之前别人改了：初始化函数不写，本工具报错退出，表里是别人的值。"""
    world.pin = None
    world.pin_conflict_next = True
    with pytest.raises(coa.CoaError, match="are not what expected says") as refused:
        run(steps.set_namespaces, clear=False)
    assert not refused.value.uncertain
    assert world.pin == ["somebody-elses-change"]


def test_set_namespaces_will_not_touch_a_pin_it_cannot_read(world, run):
    world.pin_item = {"L": [{"S": NAMESPACE}]}
    report = run(steps.set_namespaces, clear=False)
    assert failed(report) == ["pin.readable"]
    assert world.mutations() == []


def test_a_call_without_an_answer_may_have_taken_effect_and_running_again_finds_it_done(world, run):
    world.pin = None
    world.lambda_faults = [(ACTION, 1, "after")]
    with pytest.raises(coa.CoaError) as lost:
        run(steps.set_namespaces, clear=False)
    assert lost.value.uncertain and world.pin == [NAMESPACE]
    report = run(steps.set_namespaces, clear=False)
    assert report.ok and check(report, "pin.already_set")["ok"]
    assert len(writes(world)) == 1


# ---- check-pin：控制项确实管用，而且只是第二道锁 ---------------------------------------------


def test_clearing_refuses_moving_needs_a_grant_and_restoring_serves_again(world, run):
    report = run(steps.check_pin, **PIN)
    assert report.ok, failed(report)
    nowhere = report.data["pin"]["probeNamespace"]
    assert writes(world) == [
        {"namespaces": [], "expected": [NAMESPACE], "by": OPERATOR},
        {"namespaces": [nowhere], "expected": [], "by": OPERATOR},
        {"namespaces": [NAMESPACE], "expected": [nowhere], "by": OPERATOR},
    ]
    labels = [row["label"] for row in report.data["calls"]]
    assert labels == ["baseline", "cleared 1", "cleared, named", "moved, original", "moved, nowhere", "restored 1"]
    heads = {row["label"]: row["head"] for row in report.data["calls"]}
    assert coa.NO_PIN_TEXT in heads["cleared 1"] and coa.NO_PIN_TEXT in heads["cleared, named"]
    assert coa.NOT_PINNED_TEXT in heads["moved, original"]
    assert coa.NO_USER_CODE in heads["moved, nowhere"]
    assert report.data["seconds_from_clear_to_first_refusal"] == 3.0
    assert world.pin == [NAMESPACE]
    # 每一次改动之后都没有重新部署，也没有停用：只有三次写数据域。
    assert world.mutations() == [ACTION] * 3 and world.enabled is True


def test_the_second_stage_never_points_the_endpoint_at_a_real_namespace(world, run):
    """控制项指着谁，带用户令牌的调用就按本人在那里的授权判定：指向真实的数据域，管理员此时读到的就是它。

    所以第二段用的是本工具现生成的随机 ID——一个不存在的数据域——每次都不同，操作者给不了。
    """
    seen = set()
    for _ in range(3):
        report = run(steps.check_pin, **PIN)
        assert report.ok, failed(report)
        seen.add(report.data["pin"]["probeNamespace"])
    assert len(seen) == 3
    for nowhere in seen:
        assert str(uuid.UUID(nowhere)) == nowhere and uuid.UUID(nowhere).version == 4
        assert nowhere not in (NAMESPACE, OTHER_NAMESPACE)
    pinned = {namespace for arguments in writes(world) for namespace in arguments["namespaces"]}
    assert pinned == seen | {NAMESPACE}
    assert "other_namespace_id" not in inspect.signature(steps.check_pin).parameters


def test_the_two_locks_are_seen_each_on_its_own(world, run):
    """指向别处：原来的被“没有开放”挡住；控制项指着的那个过了这一关，在下一关被挡住——这一步的调用不带用户令牌，
    下一关是“没有点名用户”。审计行里是两种原因；这个人自己的授权那道锁由
    smoke-user-token、smoke-granted 验。"""
    report = run(steps.check_pin, **PIN)
    assert report.ok
    nowhere = report.data["pin"]["probeNamespace"]
    reasons = [(line["namespace"], line["reason"]) for line in map(_line, world.audit) if line["outcome"] == "refused"]
    assert (NAMESPACE, "namespace_not_pinned") in reasons
    assert (nowhere, "user_token_missing") in reasons
    assert [reason for _, reason in reasons].count("no_namespace_pin") == 2


def _line(event: dict) -> dict:
    return json.loads(event["message"])


def test_check_pin_dry_run_changes_nothing(world, run):
    report = run(steps.check_pin, execute=False, **PIN)
    assert report.ok and world.mutations() == [] and world.mcp_requests == [] and len(report.planned) == 4


def test_a_runtime_that_does_not_look_at_the_control_item_is_caught_and_the_pin_is_restored(world, run):
    world.honours_pin = False
    report = run(steps.check_pin, **PIN)
    assert failed(report) == [
        "cleared.next_call_refused", "cleared.named_namespace_refused", "moved.original_namespace_refused",
        "moved.pinned_namespace_needs_a_grant",
    ]  # fmt: skip
    assert report.data["seconds_from_clear_to_first_refusal"] is None
    assert world.pin == [NAMESPACE] and check(report, "restore.namespaces")["ok"]


@pytest.mark.parametrize(
    ("mutate", "rule"),
    [
        (lambda w: setattr(w, "pin", None), "runtime.namespace_pinned"),
        (lambda w: setattr(w, "pin", [NAMESPACE, OTHER_NAMESPACE]), "pin.before"),
        (lambda w: setattr(w, "enabled", False), "control.enabled_before"),
    ],
)
def test_nothing_is_changed_unless_the_endpoint_is_serving_exactly_the_namespace(world, run, mutate, rule):
    mutate(world)
    report = run(steps.check_pin, **PIN)
    assert rule in failed(report)
    assert world.mutations() == [] and world.tool_calls() == []


def test_nothing_is_changed_when_the_baseline_call_fails(world, run):
    world.limit_day = 1  # 基线调用过不了限额（当天已经用完）：不动控制项
    world.counters[world.clock.now().strftime("DAY#%Y%m%d")] = 1
    report = run(steps.check_pin, **PIN)
    assert failed(report) == ["baseline.succeeded"]
    assert world.mutations() == []


@pytest.mark.parametrize("which", [1, 2])
def test_a_write_that_fails_half_way_still_ends_with_the_original_pin(world, run, which):
    """第一次（清空）或第二次（指向另一个）写入没有拿到应答但已经生效：恢复按表里读到的值做。"""
    world.lambda_faults = [(ACTION, which, "after")]
    with pytest.raises(coa.CoaError):
        run(steps.check_pin, **PIN)
    assert world.pin == [NAMESPACE]
    assert writes(world)[-1]["namespaces"] == [NAMESPACE]


def test_a_restore_that_cannot_be_made_falls_back_to_serving_nothing(world, run):
    """写不回原值：退到清空。清空是对所有人都读不到数据的状态——不留在第二段的那个值上。"""
    world.lambda_faults = [(ACTION, 3, "function_error")]
    report = run(steps.check_pin, **PIN)
    assert failed(report) == ["restore.namespaces", "restored.call_succeeds", "restored.readback"]
    assert world.pin is None
    assert [arguments["namespaces"] for arguments in writes(world)][-2:] == [[NAMESPACE], []]
    detail = check(report, "restore.namespaces")["detail"]
    assert f"--namespace-id {NAMESPACE} --execute" in detail and "拒绝一切调用" in detail
    # 没有人读得到数据：不带用户令牌的、带的，都被同一句话拒绝。
    assert coa.NO_PIN_TEXT in world.tool_call("list_metrics", {})[0]


def test_when_not_even_clearing_works_the_report_says_what_is_there_and_which_commands_to_run(world, run):
    world.lambda_faults = [(ACTION, 3, "function_error"), (ACTION, 4, "function_error")]
    report = run(steps.check_pin, **PIN)
    nowhere = report.data["pin"]["probeNamespace"]
    assert world.pin == [nowhere]
    assert {"restore.namespaces", "restore.cleared_instead"} <= set(failed(report))
    left = check(report, "restore.cleared_instead")
    assert left["actual"] == [nowhere]
    assert f"现在是：['{nowhere}']" in left["detail"]
    assert "--clear --execute" in left["detail"] and f"--namespace-id {NAMESPACE} --execute" in left["detail"]
    assert "disable-service-identity" in left["detail"]
    # 即使停在这里，指着的也是一个不存在的数据域：服务主体在那里没有授权。
    assert coa.NO_USER_CODE in world.tool_call("list_metrics", {})[0]


def test_a_restore_whose_answer_was_lost_is_found_done_and_nothing_is_cleared(world, run):
    world.lambda_faults = [(ACTION, 3, "after")]
    report = run(steps.check_pin, **PIN)
    assert report.ok, failed(report)
    assert world.pin == [NAMESPACE] and len(writes(world)) == 3


def test_the_table_becoming_unreadable_during_the_restore_is_reported_as_unknown_not_as_restored(world, run):
    deps_table_reads = {"n": 0}
    real = fakes.DynamoDb.get_item

    def get_item(self, **kwargs):
        if kwargs["Key"]["sk"]["S"] == "CONTROL" and world.pin and world.pin != [NAMESPACE]:
            deps_table_reads["n"] += 1
            raise ConnectionError("table unreachable")
        return real(self, **kwargs)

    fakes.DynamoDb.get_item = get_item
    try:
        report = run(steps.check_pin, **PIN)
    finally:
        fakes.DynamoDb.get_item = real
    assert deps_table_reads["n"] >= 1
    assert {"restore.namespaces", "restore.cleared_instead"} <= set(failed(report))
    assert check(report, "restore.cleared_instead")["actual"] == "读不到控制项"


class TestTheRestoreUndoesOnlyThisRunsOwnChanges:
    """运行期间别人改了控制项——比如有意清空——恢复不能把它盖掉。

    恢复以表里读到的现值为条件去写，这个条件只保证读和写之间没人动，保证不了读到的值是本工具写的。
    所以先认：数据域、谁改的、何时改的，三项都对得上这次运行的某一次写入，才写回。
    """

    OTHER_OPERATOR = "arn:aws-cn:sts::000000000000:assumed-role/Admin/somebody-else"

    def _someone_changes_it_after_write(self, world, monkeypatch, nth: int, change) -> None:
        real = fakes.Lambda._apply
        seen = {"n": 0}

        def apply(lambda_self, event):
            answer = real(lambda_self, event)
            if event["action"] == ACTION:
                seen["n"] += 1
                if seen["n"] == nth:
                    change(world)
            return answer

        monkeypatch.setattr(fakes.Lambda, "_apply", apply)

    def _through_the_function(self, namespaces):
        def change(world):
            world.clock.advance(1)
            world.pin = namespaces
            world.pin_set_at, world.pin_set_by = int(world.clock.now().timestamp()), self.OTHER_OPERATOR

        return change

    @pytest.mark.parametrize("nth", [1, 2])
    def test_a_deliberate_clear_by_somebody_else_stays(self, world, run, monkeypatch, nth):
        self._someone_changes_it_after_write(world, monkeypatch, nth, self._through_the_function(None))
        report = run(steps.check_pin, **PIN)
        assert world.pin is None
        assert len(writes(world)) == nth  # 之后本工具一次也没有再写
        assert {"restore.pin_untouched_by_others", "restore.namespaces"} <= set(failed(report))
        left = check(report, "restore.pin_untouched_by_others")
        assert left["actual"]["namespaces"] == [] and left["actual"]["setBy"] == self.OTHER_OPERATOR
        assert "被别人改过" in left["detail"] and "没有动它" in left["detail"]
        assert f"--namespace-id {NAMESPACE} --execute" in left["detail"]
        assert "restore.cleared_instead" not in failed(report)

    def test_a_namespace_somebody_else_pinned_meanwhile_stays_and_is_named(self, world, run, monkeypatch):
        self._someone_changes_it_after_write(world, monkeypatch, 2, self._through_the_function([OTHER_NAMESPACE]))
        report = run(steps.check_pin, **PIN)
        assert world.pin == [OTHER_NAMESPACE] and len(writes(world)) == 2
        left = check(report, "restore.pin_untouched_by_others")
        assert left["actual"]["namespaces"] == [OTHER_NAMESPACE]
        assert OTHER_NAMESPACE in left["detail"] and self.OTHER_OPERATOR in left["detail"]

    def test_a_pin_removed_by_writing_the_table_directly_is_not_taken_for_this_runs_own_clear(self, world, run, monkeypatch):
        """直接删掉那一项：表里“谁改的、何时改的”还是本工具第二次写入留下的，但那一次写的不是清空。"""
        self._someone_changes_it_after_write(world, monkeypatch, 2, lambda w: setattr(w, "pin", None))
        report = run(steps.check_pin, **PIN)
        assert world.pin is None and len(writes(world)) == 2
        assert "restore.pin_untouched_by_others" in failed(report)

    def test_this_runs_own_values_are_still_undone(self, world, run):
        """没有别人动过：照常写回，三次写入。"""
        report = run(steps.check_pin, **PIN)
        assert report.ok and world.pin == [NAMESPACE] and len(writes(world)) == 3
        assert "restore.pin_untouched_by_others" not in [item.id for item in report.checks]

    def test_which_value_counts_as_this_runs_own(self):
        nowhere = "0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11"

        def state(namespaces, by=OPERATOR, at=100):
            return {"namespaces": namespaces, "namespacesSetBy": by, "namespacesSetAt": at}

        own = steps._written_by_this_run
        confirmed = [([], 100), ([nowhere], 103)]
        assert own(state([nowhere], at=103), confirmed, OPERATOR)
        assert not own(state([nowhere], at=104), confirmed, OPERATOR)  # 同一个值，别的时间：别人又写了一次
        assert not own(state([nowhere], by=self.OTHER_OPERATOR, at=103), confirmed, OPERATOR)
        # 第二次写入确实生效过：更早的那次清空不可能还在——现在的空是别人弄的，哪怕三项都对得上第一次。
        assert not own(state([], at=100), confirmed, OPERATOR)
        # 两次写入落在同一秒里也一样。
        assert not own(state([], at=100), [([], 100), ([nowhere], 100)], OPERATOR)
        # 第二次写入没拿到应答：可能生效了（只比值和操作者），也可能没有（那就看第一次）。
        lost = [([], 100), ([nowhere], None)]
        assert own(state([nowhere], at=999), lost, OPERATOR)
        assert own(state([], at=100), lost, OPERATOR)
        assert not own(state([], at=101), lost, OPERATOR)
        assert not own(state([OTHER_NAMESPACE], at=100), lost, OPERATOR)
        assert not own(state([], at=100), [], OPERATOR)

    def test_a_write_the_function_refused_is_not_counted_as_this_runs(self, world):
        deps = fakes.make_deps(world)
        initializer = coa.Initializer(deps.lambda_, IDS.initializer_function, IDS.identity_name)
        wrote: list = []
        steps._write_pin(initializer, wrote, [], expected=[NAMESPACE], by=OPERATOR)
        assert wrote == [([], world.pin_set_at)]
        with pytest.raises(coa.CoaError):  # 条件不成立：函数明说没写
            steps._write_pin(initializer, wrote, [OTHER_NAMESPACE], expected=[NAMESPACE], by=OPERATOR)
        assert wrote == [([], world.pin_set_at)]
        world.lambda_faults = [(ACTION, 3, "after")]
        with pytest.raises(coa.CoaError):  # 没拿到应答：可能已经生效
            steps._write_pin(initializer, wrote, [OTHER_NAMESPACE], expected=[], by=OPERATOR)
        assert wrote[-1] == ([OTHER_NAMESPACE], None)

    def test_when_neither_restoring_nor_clearing_works_the_hint_says_generated_only_for_the_generated_id(self, world, run):
        world.lambda_faults = [(ACTION, 3, "function_error"), (ACTION, 4, "function_error")]
        report = run(steps.check_pin, **PIN)
        assert "本工具现生成的、不存在的数据域" in check(report, "restore.cleared_instead")["detail"]


def test_the_other_namespace_cannot_be_given_on_the_command_line(world, invoke, capsys):
    with pytest.raises(SystemExit) as stopped:
        invoke("check-pin", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--unpinned-namespace-id", OTHER_NAMESPACE)
    assert stopped.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err
    assert world.mutations() == []


# ---- 命令行 -------------------------------------------------------------------------------


def test_cli_check_namespaces_is_read_only_and_exits_1_when_the_pin_is_missing(world, invoke):
    code, document, _ = invoke("check-namespaces", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS)
    assert (code, document["mode"]) == (cli.EXIT_OK, "read-only")
    world.pin = None
    code, document, err = invoke("check-namespaces", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS)
    assert code == cli.EXIT_CHECK_FAILED and "pin.is_namespace_id" in err
    assert world.mutations() == []


def test_cli_set_namespaces_is_a_dry_run_without_execute(world, invoke):
    world.pin = None
    code, document, _ = invoke("set-namespaces", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS)
    assert (code, document["mode"]) == (cli.EXIT_OK, "dry-run") and world.pin is None
    code, document, _ = invoke("set-namespaces", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--execute")
    assert code == cli.EXIT_OK and world.pin == [NAMESPACE]


def test_cli_clear_and_namespace_id_exclude_one_another_and_one_is_required(world, invoke, capsys):
    for arguments in (["--principal", PRINCIPAL], ["--principal", PRINCIPAL, "--namespace-id", NAMESPACE, "--clear"]):
        with pytest.raises(SystemExit) as stopped:
            invoke("set-namespaces", *BASE_ARGS, *arguments, *AWS_ARGS)
        assert stopped.value.code == 2
    capsys.readouterr()
    code, _, _ = invoke("set-namespaces", *BASE_ARGS, "--principal", PRINCIPAL, "--clear", *AWS_ARGS, "--execute")
    assert code == cli.EXIT_OK and world.pin is None


def test_cli_a_conflicting_change_is_exit_3_with_the_functions_message(world, invoke):
    world.pin = None
    world.pin_conflict_next = True
    code, document, _ = invoke("set-namespaces", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--execute")
    assert code == cli.EXIT_ERROR and "are not what expected says" in document["error"]


def test_cli_check_pin_runs_and_limits_the_attempts(world, invoke):
    arguments = ["check-pin", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS]
    code, document, _ = invoke(*arguments, "--execute")
    assert code == cli.EXIT_OK, document
    code, _, _ = invoke(*arguments, "--attempts", "11")
    assert code == cli.EXIT_REFUSED


# ---- check-pin，网关上挂着拦截器：以测试账户本人经控制台发调用 ----
#
# 这一步保证的：开放哪个数据域由控制项决定——清空后全部被拒（专用服务的那句话）、指向别处后原来的数据域因“没有
# 开放”被拒、控制项指着的那个过了这一关却读不到数据、恢复后又过得去；结束时控制项是原值。挂着拦截器时这几条由
# “以一个只在原来那个数据域有授权的测试账户经控制台发的调用”担着：三种拒绝是专用服务同样的话，过了“开放”这一关
# 而读不到数据的那一次，原因从“没有点名用户”换成“这个人在那里没有授权”。

PERSON = steps.Person(
    console_url=fakes.CONSOLE_URL, ca_file="/outside/ca.pem", workspace=fakes.WORKSPACE, issuer=fakes.ISSUER,
    login=fakes.USER_LOGIN, password_parameter="smoke-analyst-password-v3", call_timeout=200,
)


@pytest.fixture
def behind(world) -> World:
    world.interceptor_attached = True
    return world


def test_behind_the_interceptor_the_pin_is_checked_with_a_persons_calls(behind, run):
    report = run(steps.check_pin, person=PERSON, **PIN)
    assert report.ok, failed(report)
    nowhere = report.data["pin"]["probeNamespace"]
    assert writes(behind) == [
        {"namespaces": [], "expected": [NAMESPACE], "by": OPERATOR},
        {"namespaces": [nowhere], "expected": [], "by": OPERATOR},
        {"namespaces": [NAMESPACE], "expected": [nowhere], "by": OPERATOR},
    ]
    rows = {row["label"]: row for row in report.data["calls"]}
    assert list(rows) == ["baseline", "cleared 1", "cleared, named", "moved, original", "moved, nowhere", "restored 1"]
    assert {row["via"] for row in rows.values()} == {"console"} and behind.tool_calls() == []
    assert rows["baseline"]["isError"] is False and rows["restored 1"]["isError"] is False  # 这个人读到了数据
    assert coa.NO_PIN_TEXT in rows["cleared 1"]["head"] and coa.NO_PIN_TEXT in rows["cleared, named"]["head"]
    assert coa.NOT_PINNED_TEXT in rows["moved, original"]["head"]
    # 过了“开放”这一关，在下一关——这个人自己的授权——被拒：控制项指过去读不到数据
    assert "coa.identity.not_authorized" in rows["moved, nowhere"]["head"]
    reasons = [(line["namespace"], line["reason"]) for line in map(_line, behind.audit) if line["outcome"] == "refused"]
    assert (NAMESPACE, "namespace_not_pinned") in reasons and (nowhere, "no_grant") in reasons
    assert behind.pin == [NAMESPACE]


def test_behind_the_interceptor_a_runtime_that_ignores_the_control_item_is_caught(behind, run):
    """变异：runtime 不看控制项——清空之后这个人照样读到数据。"""
    behind.honours_pin = False
    report = run(steps.check_pin, person=PERSON, **PIN)
    assert "cleared.next_call_refused" in failed(report) and behind.pin == [NAMESPACE]


def test_behind_the_interceptor_data_read_through_the_moved_pin_fails_the_check(behind, run):
    """控制项指过去的那一次必须被拒。成功（这里：一个到处都有授权的账户）不算“读不到数据”。"""
    answer = behind.tool_call

    def everywhere(tool, arguments, meta=None, **kw):
        if arguments.get("namespaceId") not in (None, NAMESPACE) and behind.pin and arguments["namespaceId"] in behind.pin:
            return "[]", False
        return answer(tool, arguments, meta, **kw)

    behind.tool_call = everywhere
    report = run(steps.check_pin, person=PERSON, **PIN)
    assert failed(report) == ["moved.pinned_namespace_needs_a_grant"] and behind.pin == [NAMESPACE]


def test_behind_the_interceptor_check_pin_refuses_to_run_without_an_account(behind, run):
    for execute in (False, True):
        with pytest.raises(guard.Refused, match="--user-login"):
            run(steps.check_pin, execute=execute, **PIN)
    assert behind.mutations() == [] and behind.tool_calls() == []


def test_behind_the_interceptor_nothing_is_written_when_the_person_reads_no_data(behind, run):
    behind.user_granted = False
    report = run(steps.check_pin, person=PERSON, **PIN)
    assert failed(report) == ["baseline.succeeded"] and behind.mutations() == []


def test_without_the_interceptor_check_pin_does_not_sign_anybody_in(world, run):
    report = run(steps.check_pin, person=PERSON, **PIN)
    assert report.ok, failed(report)
    assert report.data["behind_interceptor"] is False and world.sign_ins == []
    assert coa.NO_USER_CODE in {row["label"]: row["head"] for row in report.data["calls"]}["moved, nowhere"]
