"""Launchpad 网关接 COA 专用 MCP 服务的接线工具。

入口是 ``cli.main``；每个子命令对应上线顺序里的一步，输出一份可断言的 JSON 结果。
所有环境标识都必须显式传入，没有默认值；冻结的标识在 ``guard`` 的拒绝名单里。
"""

TOOL_NAME = "coa-wiring"
