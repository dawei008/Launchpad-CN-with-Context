"""COA 的数据还能不能恢复到最近的时间点：只读地读回（备份与恢复里脚本能给结论的那一半）。

查的是带数据的三种资源，从 ``<前缀>-<环境>-*`` 这些栈的资源清单里找（只读逻辑名、物理名、类型、状态，不读模板）：

- DynamoDB 表：时间点恢复是开的，最近可恢复的时间点在 ``MAX_LAG`` 之内；
- 身份源数据库（RDS 实例）和图数据库集群（Neptune）：自动备份至少留 ``MIN_RETENTION_DAYS`` 天，
  最近可恢复的时间点在 ``MAX_LAG`` 之内。

Launchpad 主机的台账没有备份（这是测试、开发环境的参考实现，出问题用代码重新部署），这里不读它。
"""

from __future__ import annotations

import datetime
from typing import Any, Callable

MIN_RETENTION_DAYS = 7
MAX_LAG = datetime.timedelta(hours=24)
KINDS = {"AWS::DynamoDB::Table": "table", "AWS::RDS::DBInstance": "database instance", "AWS::Neptune::DBCluster": "graph cluster"}


def _pages(call: Callable[..., dict[str, Any]], key: str, **arguments: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    token = None
    while True:
        answer = call(**arguments, **({"NextToken": token} if token else {}))
        rows += answer.get(key) or []
        token = answer.get("NextToken")
        if not token:
            return rows


def data_stores(cloudformation: Any, prefix: str, env: str) -> list[tuple[str, str, str]]:
    """（栈，种类，物理名）：这套部署的栈里每一个带数据的资源。"""
    stem = f"{prefix}-{env}-"
    stacks = [row["StackName"] for row in _pages(cloudformation.describe_stacks, "Stacks") if str(row.get("StackName", "")).startswith(stem)]
    found = []
    for stack in sorted(stacks):
        for row in _pages(cloudformation.list_stack_resources, "StackResourceSummaries", StackName=stack):
            if row.get("ResourceType") in KINDS and row.get("ResourceStatus") != "DELETE_COMPLETE" and row.get("PhysicalResourceId"):
                found.append((stack, row["ResourceType"], row["PhysicalResourceId"]))
    return found


def _recent(moment: Any, now: datetime.datetime) -> tuple[bool, str]:
    if not isinstance(moment, datetime.datetime):
        return False, "no restorable time"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.UTC)
    lag = now - moment
    return lag <= MAX_LAG, f"restorable to {int(lag.total_seconds() // 60)} min ago"


def problem_of(clients: Callable[[str], Any], kind: str, name: str, now: datetime.datetime) -> tuple[str | None, str]:
    """这个资源为什么不能恢复到最近的时间点（``None`` 是能），和读到的一句话。"""
    if kind == "AWS::DynamoDB::Table":
        answer = clients("dynamodb").describe_continuous_backups(TableName=name)
        recovery = (answer.get("ContinuousBackupsDescription") or {}).get("PointInTimeRecoveryDescription") or {}
        if recovery.get("PointInTimeRecoveryStatus") != "ENABLED":
            return "point-in-time recovery is not enabled", str(recovery.get("PointInTimeRecoveryStatus"))
        ok, said = _recent(recovery.get("LatestRestorableDateTime"), now)
        return (None if ok else "the latest restorable time is too old"), said
    if kind == "AWS::RDS::DBInstance":
        rows = clients("rds").describe_db_instances(DBInstanceIdentifier=name).get("DBInstances") or []
    else:
        rows = clients("neptune").describe_db_clusters(DBClusterIdentifier=name).get("DBClusters") or []
    if not rows:
        return "it is not in the account", "not found"
    retention = rows[0].get("BackupRetentionPeriod") or 0
    if retention < MIN_RETENTION_DAYS:
        return f"automated backups are kept {retention} days, fewer than {MIN_RETENTION_DAYS}", f"{retention} days"
    ok, said = _recent(rows[0].get("LatestRestorableTime"), now)
    return (None if ok else "the latest restorable time is too old"), f"{retention} days, {said}"

