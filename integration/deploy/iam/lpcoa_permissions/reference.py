"""``reference.json``：AWS 公开的两份定义里，本目录用到的那一部分。

- CloudFormation 的资源类型定义（每个类型的建、读、改、删、列各要哪些动作）；
- IAM 的服务授权参考（每个动作作用在哪些资源类型上、ARN 是什么格式）。

两份都是不用凭证就能下载的公开文件。``refresh`` 重新下载并改写 ``reference.json``；
平时的计算和测试只读这个文件，不联网。
"""

from __future__ import annotations

import io
import json
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
FILE = HERE / "reference.json"
SCHEMAS = "https://schema.cloudformation.cn-northwest-1.amazonaws.com.cn/CloudformationSchema.zip"
SERVICES = "https://servicereference.us-east-1.amazonaws.com/v1/{service}/{service}.json"


#: 服务授权参考里的标记 → 这里用的访问级别。都不是的算只读。
LEVELS = (("IsPermissionManagement", "permissions"), ("IsWrite", "write"), ("IsTaggingOnly", "tagging"), ("IsList", "list"))


def load() -> dict:
    return json.loads(FILE.read_text(encoding="utf-8"))


def _get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310 - 固定的 https 地址
        return response.read()


def handlers(types: list[str]) -> dict[str, dict[str, list[str]]]:
    """资源类型 → 阶段 → 动作。类型定义里没有的类型不出现在结果里。"""
    wanted = set(types)
    found: dict[str, dict[str, list[str]]] = {}
    with zipfile.ZipFile(io.BytesIO(_get(SCHEMAS))) as archive:
        for name in archive.namelist():
            schema = json.loads(archive.read(name))
            if schema.get("typeName") in wanted:
                found[schema["typeName"]] = {
                    stage: sorted(set(body.get("permissions") or []))
                    for stage, body in sorted((schema.get("handlers") or {}).items())
                }
    return dict(sorted(found.items()))


def actions(names: list[str]) -> tuple[dict[str, list[str]], dict[str, dict[str, list[str]]], list[str]]:
    """动作 → [访问级别, 它作用的资源类型…]；服务 → 资源类型 → ARN 格式；参考里查不到的动作。"""
    by_service: dict[str, list[str]] = {}
    for name in names:
        service, _, action = name.partition(":")
        by_service.setdefault(service, []).append(action)
    resources: dict[str, list[str]] = {}
    arns: dict[str, dict[str, list[str]]] = {}
    unknown: list[str] = []
    for service, wanted in sorted(by_service.items()):
        try:
            reference = json.loads(_get(SERVICES.format(service=service)))
        except Exception:  # noqa: BLE001 - 没有这个服务前缀
            unknown.extend(f"{service}:{action}" for action in wanted)
            continue
        known = {entry["Name"]: entry for entry in reference.get("Actions", [])}
        formats = {entry["Name"]: entry.get("ARNFormats", []) for entry in reference.get("Resources", [])}
        for action in sorted(set(wanted)):
            if action not in known:
                unknown.append(f"{service}:{action}")
                continue
            kinds = sorted(item["Name"] for item in known[action].get("Resources") or [])
            flags = (known[action].get("Annotations") or {}).get("Properties") or {}
            level = next((name for flag, name in LEVELS if flags.get(flag)), "read")
            resources[f"{service}:{action}"] = [level, *kinds]
            for kind in kinds:
                arns.setdefault(service, {})[kind] = formats.get(kind, [])
    return resources, {service: dict(sorted(kinds.items())) for service, kinds in sorted(arns.items())}, sorted(unknown)
