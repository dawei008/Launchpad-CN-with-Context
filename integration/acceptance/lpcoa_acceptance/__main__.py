"""``python3 -m lpcoa_acceptance``（在 integration/acceptance 下），或直接用旁边的 ``lpcoa-acceptance``。"""

import sys

try:
    from .cli import main
except (OSError, ValueError) as error:  # platform/guard 的名单读不了：不知道什么是冻结的，就不运行
    print(f"lpcoa-acceptance: 拒绝运行：冻结环境的名单或结果格式的来源读不了（{error}）", file=sys.stderr)
    sys.exit(2)

sys.exit(main())
