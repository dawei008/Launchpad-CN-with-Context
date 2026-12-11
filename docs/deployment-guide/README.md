# Launchpad-CN with Context 部署手册

照这本手册，在自己的 AWS 中国区账户里把平台装起来、升级、卸载。手册对应 1.0.8 和之后的版本。

| 要做什么 | 读哪一篇 |
|---|---|
| 第一次部署，从克隆仓库到第一个 Agent 答话 | [安装](install.md) |
| 升到新版本 | [升级](upgrade.md)，先读[版本说明](release-notes.md)里目标版本的那一节 |
| 把一套环境从账户里拆干净 | [卸载](uninstall.md) |
| 让 Agent 读公司的文档 | [让 Agent 读文档](agent-documents.md) |
| 在飞书里问 Agent，按提问人本人的授权回答 | [给 Agent 接飞书机器人](feishu-bot.md) |
| 命令停下了、报错了、平时要做什么、一步为什么这样做 | [常见问题](faq.md) |
| 查一个部署变量是什么 | [部署变量](appendix-a-variables.md) |

三篇正文只写一切正常时的步骤：做什么，敲什么，看到什么算对。命令照抄就能敲，没有另外说明时都在操作机上、仓库目录 `Launchpad-CN-with-Context` 里敲。

命令里用同一组示例名：资源前缀 `coa3`，环境名 `v3`，工作目录 `~/lpcoa/v3`，AWS 配置名 `lpcoa`。这四个名字你来定，换了就把命令里的一起换掉，由它们拼出来的名字跟着变，比如栈 `lpcoa-v3-buildhost` 和参数 `launchpad-console-password-v3`。区域固定是 `cn-northwest-1`。`<尖括号>` 里的换成实际值。

命令的输出和手册对不上时，到仓库的 [issue 页](https://github.com/dawei008/Launchpad-CN-with-Context/issues)提问，带上 FAQ 里[提问时带上什么](faq.md#提问时带上什么)列的那几样。
