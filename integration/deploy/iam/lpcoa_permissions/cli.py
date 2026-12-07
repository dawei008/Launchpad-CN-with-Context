"""部署身份要的权限：清单和策略文件都从仓库里算出来。

    lpcoa-permissions write      重算 required-actions.json 和三组策略文件（不联网）
    lpcoa-permissions check      核对这些文件是最新的、合规矩的；不改任何东西
    lpcoa-permissions list       打印清单：按服务，每个动作哪几件事要、资源范围、原因
    lpcoa-permissions refresh    重新下载 AWS 公开的两份定义，改写 reference.json，再 write
    lpcoa-permissions trail …    只读地查 CloudTrail 事件历史，与策略文件对照（见 trail.py）
    lpcoa-permissions cdk-types <目录>…   从 CDK 合成的输出重写 cdk-resource-types.json（执行角色那一层）

模板加了资源类型、工具加了调用之后：先 ``refresh``（要联网，不要凭证），提交改动的文件。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from . import policy, reference, scan, trail

HERE = Path(__file__).resolve().parents[1]

REQUIRED = HERE / "required-actions.json"


def compute(data: dict) -> tuple[dict, list[str]]:
    """算一遍。返回 required-actions.json 的内容，和算不下去的原因（应当是空的）。"""
    scanner = scan.Scan()
    trouble = [f"reference.json 里没有资源类型 {kind}" for kind in scanner.run(data["handlers"])]
    trouble += [f"{path}:{line} 的 {method} 认不出是哪个服务（候选 {', '.join(services)}）" for path, line, method, services in scanner.unresolved]
    trouble += [f"reference.json 里没有资源类型 {kind}" for kind, _ in scan.IMPLIED_BY_TYPE.values() if kind not in data["handlers"]]
    actions: dict[str, dict] = {}
    excluded: dict[str, str] = {}
    for action, found in sorted(scanner.found.items()):
        if action in data["not_actions"]:
            excluded[action] = "资源类型定义里写的是接口名，不是 IAM 动作"
        elif action not in data["actions"]:
            trouble.append(f"reference.json 里没有动作 {action}：跑 integration/deploy/iam/lpcoa-permissions refresh")
        elif policy.unused(action, data["actions"][action][0]):
            excluded[action] = str(policy.unused(action, data["actions"][action][0]))
        else:
            # 来源只记到文件：行号一动就要重写这份清单的话，改工具的人会被无关的红挡住
            sources = sorted({re.sub(r":\d+( cdk)?$| (create|read|update|delete|list)$", "", item) for item in found.evidence})
            actions[action] = {"tasks": [task for task in scan.TASKS if task in found.tasks], "from": sources}
    return {"actions": actions, "excluded": excluded}, trouble


def documents(required: dict, data: dict) -> dict[str, str]:
    """文件名 → 内容。"""
    files = {REQUIRED.name: json.dumps(required, ensure_ascii=False, indent=1) + "\n"}
    for group, parts in policy.statements(required["actions"], data["actions"], data["arns"]).items():
        for number, document in enumerate(policy.pack(parts), 1):
            files[f"lpcoa-{group}-{number}.json"] = policy.render(document)
    return files


def listing() -> str:
    """清单：按服务分组，每个动作哪几件事要、放在什么资源范围上、为什么。"""
    data = reference.load()
    required, _ = compute(data)
    lines: list[str] = []
    services: dict[str, list[str]] = {}
    for action in required["actions"]:
        services.setdefault(action.partition(":")[0], []).append(action)
    for service, names in sorted(services.items()):
        lines.append(f"## {service}（{len(names)} 个）")
        rows: dict[tuple[str, str], list[str]] = {}
        for action in names:
            kind, detail = policy.placement(action, data["actions"][action][0], data["actions"][action][1:])
            tasks = "、".join(required["actions"][action]["tasks"])
            rows.setdefault((tasks, "名字范围" if kind == "named" else f"*：{detail}"), []).append(action.partition(":")[2])
        for (tasks, where), actions in sorted(rows.items()):
            lines.append(f"- {tasks}｜{where}｜{' '.join(actions)}")
    tasks = [set(entry["tasks"]) for entry in required["actions"].values()]
    counts = {name: sum(1 for item in tasks if name in item) for name in scan.TASKS}
    only = {name: sum(1 for item in tasks if item == {name}) for name in scan.TASKS}
    lines.append(f"## 合计 {len(tasks)} 个动作，{len(services)} 个服务")
    lines += [f"- {name} 要 {counts[name]} 个，只有它要的 {only[name]} 个" for name in scan.TASKS]
    lines.append(f"## 去掉的（{len(required['excluded'])} 个）")
    reasons: dict[str, list[str]] = {}
    for action, reason in required["excluded"].items():
        reasons.setdefault(reason, []).append(action)
    lines += [f"- {reason}｜{' '.join(names)}" for reason, names in sorted(reasons.items())]
    return "\n".join(lines)


CDK_TYPES = HERE / "cdk-resource-types.json"


def cdk_types(folders: list[str]) -> int:
    """CDK 合成出来的模板里的资源类型 → 哪些栈有。这些栈由 CDK 引导栈的执行角色建，不由部署身份建。"""
    kinds: dict[str, set[str]] = {}
    for folder in folders:
        for path in sorted(Path(folder).glob("*.template.json")):
            for resource in json.loads(path.read_text(encoding="utf-8")).get("Resources", {}).values():
                kinds.setdefault(resource["Type"], set()).add(path.name.removesuffix(".template.json"))
    if not kinds:
        print("这些目录里没有 *.template.json", file=sys.stderr)
        return 1
    CDK_TYPES.write_text(json.dumps({kind: sorted(stacks) for kind, stacks in sorted(kinds.items())}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{len(kinds)} 种资源类型，{len({stack for stacks in kinds.values() for stack in stacks})} 个栈")
    return 0


def policy_files() -> dict[str, list[Path]]:
    return {group: sorted(HERE.glob(f"lpcoa-{group}-*.json")) for group in policy.GROUPS}


def check() -> list[str]:
    data = reference.load()
    required, trouble = compute(data)
    if trouble:
        return trouble
    expected = documents(required, data)
    on_disk = {path.name for paths in policy_files().values() for path in paths} | {REQUIRED.name}
    trouble += [f"{name} 多出来了：重跑 lpcoa-permissions write 之后删掉它" for name in sorted(on_disk - set(expected))]
    for name, text in expected.items():
        path = HERE / name
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            trouble.append(f"{name} 不是最新的：跑 integration/deploy/iam/lpcoa-permissions write")
            continue
        if name != REQUIRED.name:
            trouble += [f"{name}: {problem}" for problem in policy.problems(json.loads(text), data["actions"], data["arns"])]
    loaded = {group: [json.loads(path.read_text(encoding="utf-8")) for path in paths] for group, paths in policy_files().items()}
    for action, entry in required["actions"].items():
        # 卸载和验收时部署那一组都挂着；验收要的动作不指望卸载那一组，反过来也一样
        for group in policy.groups_of(entry["tasks"]):
            if not policy.allows([document for name in {"deploy", group} for document in loaded.get(name, [])], action):
                trouble.append(f"{action}（{'、'.join(entry['tasks'])}）没有被 {group} 这一组策略文件覆盖")
    return trouble


def write() -> int:
    data = reference.load()
    required, trouble = compute(data)
    if trouble:
        print("\n".join(trouble), file=sys.stderr)
        return 1
    expected = documents(required, data)
    for paths in policy_files().values():
        for path in paths:
            if path.name not in expected:
                path.unlink()
    for name, text in expected.items():
        (HERE / name).write_text(text, encoding="utf-8")
    print(f"{len(required['actions'])} 个动作，{len(expected) - 1} 份策略文件")
    return 0


def refresh() -> int:
    scanner = scan.Scan()
    kinds = sorted({kind for template in scan.TEMPLATES for kind in scanner.resource_types(template)} | {kind for kind, _ in scan.IMPLIED_BY_TYPE.values()})
    handlers = reference.handlers(kinds)
    scanner.run(handlers)
    actions, arns, unknown = reference.actions(sorted(scanner.found))
    data = {"sources": [reference.SCHEMAS, reference.SERVICES], "handlers": handlers, "actions": actions, "arns": arns, "not_actions": unknown}
    reference.FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return write()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("write", "check", "refresh", "list"):
        commands.add_parser(name)
    trail.arguments(commands.add_parser("trail", help="CloudTrail 事件历史与策略文件对照（只读）"))
    commands.add_parser("cdk-types", help="从 CDK 合成的输出目录重写 cdk-resource-types.json").add_argument("folders", nargs="+")
    options = parser.parse_args(argv)
    if options.command == "cdk-types":
        return cdk_types(options.folders)
    if options.command == "write":
        return write()
    if options.command == "list":
        print(listing())
        return 0
    if options.command == "refresh":
        return refresh()
    if options.command == "trail":
        return trail.run(options)
    trouble = check()
    print("\n".join(trouble) if trouble else "策略文件是最新的，覆盖算出来的全部动作")
    return 1 if trouble else 0

