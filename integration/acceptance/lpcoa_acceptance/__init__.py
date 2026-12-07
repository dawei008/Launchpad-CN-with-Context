"""Launchpad 与整合层的验收驱动。

入口是 ``cli.main``。一条命令按序跑完全部的项（``items.ROUND``：统一登录和账号的边界、模型提供方、建 Agent、
经网关调 COA、数据页面、备份和保护的读回、切断开关、限额、内置管理员应急登录；逐项做什么见 README 的表），
每项一份 ``result.json``，全部一份 ``summary.json``，格式与 COA 12 项的（``coa/e2e-cn/run.py``）相同。

所有环境标识都必须显式传入，没有默认值；冻结环境的名字由 ``platform/guard`` 拦住；
不加 ``--execute`` 只打印计划，不发任何请求。用法见 ``integration/acceptance/README.md``。
"""

import pathlib
import sys

TOOL_NAME = "lpcoa-acceptance"

#: <检出>/integration/acceptance/lpcoa_acceptance/__init__.py
REPO = pathlib.Path(__file__).resolve().parents[3]

# 接线工具（integration/scripts/coa_wiring）是这个驱动的一部分：标识规则、拒绝名单和经网关的各步都用它的。
_WIRING = str(REPO / "integration" / "scripts")
if _WIRING not in sys.path:
    sys.path.insert(0, _WIRING)
