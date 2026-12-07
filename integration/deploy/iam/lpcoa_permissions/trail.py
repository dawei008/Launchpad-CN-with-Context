"""CloudTrail 事件历史与策略文件对照。只读：``cloudtrail:LookupEvents`` 和 ``sts:GetCallerIdentity``。

    lpcoa-permissions trail --profile lpcoa --start 2026-01-01T00:00:00Z --end 2026-01-01T06:00:00Z \\
        --coa-prefix coa3 --env v3

查的是“这个时间窗里，当前这个身份（同一个会话名或用户名）发过的管理类调用”，包括服务拿它的身份接着发的。
每条事件当场缩成“服务:动作、是谁代发的、带不带这套环境的名字、有没有被拒绝”，事件正文不保留、不输出，
所以结果里没有账户号、地址和资源名。输出两段：

- 出现过而策略文件没放行的动作，分成带这套环境名字的和不带的（不带名字的调用分不出是哪套环境的）；
- 被拒绝的调用（用收紧的策略跑过之后看这一段）。

事件历史只有管理事件，没有数据事件（读写对象、调用函数、读日志这些不在里面），保留 90 天。
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import policy

HERE = Path(__file__).resolve().parents[1]
#: 事件来源的第一段 → IAM 动作的前缀，不一样的那些。
PREFIXES = {"monitoring": "cloudwatch", "tagging": "tag"}
#: 事件名 → IAM 动作名，不一样的那些。
NAMES = {
    "s3": {
        "HeadBucket": "ListBucket", "ListObjects": "ListBucket", "ListObjectVersions": "ListBucketVersions",
        "ListBuckets": "ListAllMyBuckets", "PutBucketEncryption": "PutEncryptionConfiguration",
        "GetBucketEncryption": "GetEncryptionConfiguration", "DeleteBucketEncryption": "PutEncryptionConfiguration",
        "PutBucketLifecycle": "PutLifecycleConfiguration", "GetBucketLifecycle": "GetLifecycleConfiguration",
        "DeleteBucketLifecycle": "PutLifecycleConfiguration", "GetBucketReplication": "GetReplicationConfiguration",
        "GetBucketCors": "GetBucketCORS", "GetBucketAnalyticsConfiguration": "GetAnalyticsConfiguration",
        "GetBucketIntelligentTieringConfiguration": "GetIntelligentTieringConfiguration",
        "GetBucketInventoryConfiguration": "GetInventoryConfiguration", "GetBucketMetricsConfiguration": "GetMetricsConfiguration",
        "GetBucketMetadataConfiguration": "GetBucketMetadataTableConfiguration", "DeleteBucketPublicAccessBlock": "PutBucketPublicAccessBlock",
    },
    "lambda": {"Invoke": "InvokeFunction"},
    "apigateway": {"GetAccount": "GET"},
}  # fmt: skip
DENIED = re.compile(r"AccessDenied|UnauthorizedOperation|Unauthorized|Forbidden", re.I)


def arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--profile")
    parser.add_argument("--region", default=policy.REGION)
    parser.add_argument("--start", required=True, help="UTC，例如 2026-01-01T00:00:00Z")
    parser.add_argument("--end", required=True)
    parser.add_argument("--coa-prefix", required=True)
    parser.add_argument("--env", required=True)
    parser.add_argument("--user", default="", help="不给就是当前身份的会话名（角色）或用户名")
    parser.add_argument("--workers", type=int, default=4)


def action(source: str, name: str) -> str:
    service = source.split(".")[0]
    name = re.sub(r"\d{8}(v\d+)?$", "", name)  # Lambda 的事件名带接口版本
    return f"{PREFIXES.get(service, service)}:{NAMES.get(service, {}).get(name, name)}"


def reduce(event: dict, mark: re.Pattern[str]) -> tuple[str, str, bool, bool]:
    body = json.loads(event["CloudTrailEvent"])
    by = str((body.get("userIdentity") or {}).get("invokedBy") or "").split(".")[0]
    rest = {key: value for key, value in body.items() if key != "userIdentity"}
    marked = bool(mark.search(json.dumps(rest, ensure_ascii=False)))
    return action(str(body.get("eventSource")), str(body.get("eventName"))), by, marked, bool(DENIED.search(str(body.get("errorCode") or "")))


def marker(coa_prefix: str, env: str) -> re.Pattern[str]:
    """这套环境的名字：``<前缀>-``、``<前缀>_``、``/<前缀>/`` 开头的，和以 ``-<环境名>`` 一类结尾或分隔的。"""
    prefix, env = re.escape(coa_prefix), re.escape(env)
    return re.compile(rf"(?<![0-9A-Za-z]){prefix}[-_/]|[-_/]{env}(?![0-9A-Za-z])")


def _when(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def run(options: argparse.Namespace) -> int:
    import boto3  # noqa: PLC0415 - 只有这条子命令连 AWS
    from botocore.config import Config  # noqa: PLC0415

    session = boto3.Session(profile_name=options.profile, region_name=options.region) if options.profile else boto3.Session(region_name=options.region)
    user = options.user or session.client("sts").get_caller_identity()["Arn"].rpartition("/")[2]
    client = session.client("cloudtrail", config=Config(retries={"max_attempts": 12, "mode": "adaptive"}))
    mark = marker(options.coa_prefix, options.env)
    start, end = _when(options.start), _when(options.end)
    step = max((end - start) / max(options.workers, 1), timedelta(minutes=1))
    slices = []
    while start < end:
        slices.append((start, min(start + step, end)))
        start += step

    def fetch(window: tuple[datetime, datetime]) -> list[tuple[str, str, bool, bool]]:
        rows, token = [], None
        while True:
            extra = {"NextToken": token} if token else {}
            page = client.lookup_events(
                LookupAttributes=[{"AttributeKey": "Username", "AttributeValue": user}],
                StartTime=window[0], EndTime=window[1] - timedelta(seconds=1), MaxResults=50, **extra,
            )  # fmt: skip
            rows.extend(reduce(event, mark) for event in page.get("Events", []))
            token = page.get("NextToken")
            if not token:
                return rows

    with ThreadPoolExecutor(max_workers=max(options.workers, 1)) as pool:
        rows = [row for part in pool.map(fetch, slices) for row in part]
    documents = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(HERE.glob("lpcoa-*.json"))]
    seen: dict[bool, Counter] = {True: Counter(), False: Counter()}
    denied: Counter = Counter()
    for name, by, marked, refused in rows:
        seen[marked][(name, by)] += 1
        if refused:
            denied[name] += 1
    print(f"{len(rows)} 条事件，{len({name for name, *_ in rows})} 个动作")
    for marked, title in ((True, "带这套环境名字的调用里，策略文件没放行的动作"), (False, "不带名字的调用里，策略文件没放行的动作")):
        missing = sorted({(name, by) for name, by in seen[marked] if not policy.allows(documents, name)})
        print(f"\n{title}：{len({name for name, _ in missing})} 个")
        for name, by in missing:
            print(f"  {name}  {seen[marked][(name, by)]} 次" + (f"  由 {by} 代发" if by else ""))
    print(f"\n被拒绝的调用：{sum(denied.values())} 次")
    for name, count in sorted(denied.items()):
        print(f"  {name}  {count} 次" + ("" if policy.allows(documents, name) else "  （策略文件没放行）"))
    return 0
