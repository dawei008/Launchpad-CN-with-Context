"""``python3 -m coa_wiring``（在 integration/scripts 下），或直接用旁边的 ``coa-wiring``。"""

import sys

try:
    from .cli import main
except (OSError, ValueError) as error:  # platform/guard 的名单读不了：不知道什么是冻结的，就不运行
    print(f"coa-wiring: 拒绝运行：冻结环境的名单读不了（{error}）", file=sys.stderr)
    sys.exit(2)

sys.exit(main())
