"""部署的只读预检与快照。用法见 integration/deploy/README.md。"""

TOOL = "lpcoa-preflight"

#: 退出码，与 integration/scripts/coa-wiring 一致。
EXIT_OK = 0  # 检查全部通过（演练模式：计划已列出）
EXIT_FAILED = 1  # 有检查没过，或快照比对有差异、不完整
EXIT_REFUSED = 2  # 拒绝运行：参数不合法、变量没填、互相不一致、在拒绝名单里
EXIT_ERROR = 3  # 运行出错：云上的只读调用报错
