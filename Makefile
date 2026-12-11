# 仓库顶层的入口。各段的说明、顺序和结果汇总见 tools/check/gates.py 的开头，或 CONTRIBUTING.md 的"门禁"一节。
#
#   make verify            全部门禁，按固定顺序（发布前）
#   make verify-light      轻的几段：敏感串扫描、版本号、tools / platform / integration 的测试，数据服务验收脚本的测试（提交前）
#   make <段>              单独一段：scan version tools platform integration
#                          coa-setup coa-lint coa-test coa-infra-py coa-test-repo coa-synth lp-setup lp-verify
#   make coa / launchpad   一个产品的全部段
#   make verify SKIP="coa-setup lp-setup"     依赖已经装过时跳过装依赖
#
# 重的段经排队脚本跑：HEAVY_RUN=<排队脚本>，或 PATH 上有 heavy-run；机器只有你在用时 NO_QUEUE=1。
# 结果汇总写到 $(GATES_OUT)/summary.json（默认 .gates/）。
#
#   make version           打印版本号（VERSION）
#   make version-sync      改了 VERSION 之后，把它写进各个清单和锁文件
#   make hooks-install     给这个工作树装提交钩子（只跑敏感串扫描）；hooks-uninstall 卸掉
#   make release-tag       发布标签的演练：核对干净的 main 和门禁汇总，打印要打的标签和要钉的提交
#   make release-tag EXECUTE=1   真的在本地打标签（不推送）
#   make release-tag HOTFIX_OF=v1.0.8   热修：从接在 v1.0.8 上的热修分支打（可与 EXECUTE=1 同用）

PYTHON ?= python3
GATES = $(PYTHON) tools/check/gates.py $(if $(NO_QUEUE),--no-queue) $(foreach s,$(SKIP),--skip $(s))
SECTIONS = scan tools platform integration coa-setup coa-lint coa-test coa-infra-py coa-test-repo coa-synth lp-setup lp-verify

.PHONY: verify verify-light coa launchpad version-check $(SECTIONS) version version-sync hooks-install hooks-uninstall release-tag

verify:
	@$(GATES)

verify-light:
	@$(GATES) light

coa launchpad $(SECTIONS):
	@$(GATES) $@

# "version" 这个名字留给打印版本号；门禁里核对版本号的那一段叫 version-check。
version-check:
	@$(GATES) version

version:
	@$(PYTHON) tools/release/version.py show

version-sync:
	@$(PYTHON) tools/release/version.py sync

hooks-install:
	@tools/check/install-hooks.sh

hooks-uninstall:
	@tools/check/install-hooks.sh --uninstall

release-tag:
	@$(PYTHON) tools/release/tag-release.py $(if $(EXECUTE),--execute) $(if $(HOTFIX_OF),--hotfix-of $(HOTFIX_OF))
