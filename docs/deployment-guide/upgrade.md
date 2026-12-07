# 升级

把一套装好的环境升到新版本。升级是同一条命令敲三遍：看计划，算差异，确认后执行。这里只写一切正常时要做的步骤，别的情况都在 [FAQ](faq.md#升级) 里。

1.0.8 是第一个公开发布的版本，没有更早的公开版本可以升到它，这一篇从 1.0.9 起用得上。在 1.0.8 的检出里敲升级命令，它说的也是这一句。

升级不建栈，也不动环境的 VPC：VPC、子网、出网地址和三个固定的公网地址在升级前后是同一个，装进已有的 VPC 的环境，升级不碰那个 VPC。哪一版要动网络，写在[版本说明](release-notes.md)里它那一节。

COA 没有改动的版本实测 19 分钟。带一次性步骤的版本，十八条的实测 1 小时 41 分，十二条的实测 2 小时 3 分。命令都在操作机上、仓库目录里敲，工作目录用安装时的那一个。

## 1. 读版本说明，通知用户

读[版本说明](release-notes.md)里目标版本的那一节。跨几个版本时直接升到最新的标签，中间每个版本的那一节都读。挑一个没人在控制台里发布 Agent 的时段，提前告诉用户，他们会碰到什么见 FAQ 的[升级会中断多久，用户会碰到什么](faq.md#升级会中断多久用户会碰到什么)。

## 2. 切到新版本的标签

`<新版本>` 是发布页上的版本号。

```sh
git fetch --tags
git checkout v<新版本>
git status
```

最后一条说 `HEAD detached at v<新版本>` 和 `nothing to commit` 就对了。

## 3. 看计划

这一条不连云，列出这次升级的 37 步和每一步要执行的命令。`v$(cat VERSION)` 会变成这份检出的版本号，不用改。

```sh
integration/deploy/lpcoa-deploy upgrade --coa-prefix coa3 --env v3 \
  --tag v$(cat VERSION) --work ~/lpcoa/v3 --profile lpcoa --plan
```

## 4. 算出差异

去掉 `--plan` 再敲。它开构建主机，把新标签的代码包送进账户，算出新版本会改动 COA 的哪些资源，然后停下。停下时 COA 和控制台都还没有被改动。

```sh
integration/deploy/lpcoa-deploy upgrade --coa-prefix coa3 --env v3 \
  --tag v$(cat VERSION) --work ~/lpcoa/v3 --profile lpcoa
```

它停在 `gate-coa` 这一步，写着差异的全文在 `~/lpcoa/v3/logs/v<新版本>/coa-diff.log`。这个版本在开始之前有一次性步骤时，它先停在开始那一关，那时什么都还没有动，构建主机也没有开。照它写的逐条做完，把它给的 `--confirm <版本>:<条目>` 加到这条命令末尾再敲，才走到差异这里。

## 5. 读差异

带数据的资源被替换或删除之后无法挽回，所以这一步由你判断。打开那个文件，看末尾“删除、替换”一段里行首是 `[-] AWS::…` 或 `[~] AWS::…` 的行，一行是一个资源。

这些行只属于下面三类，或者写在版本说明里，就可以确认：

- `AWS::ECS::TaskDefinition` 的替换。
- 接口栈里 `AWS::ApiGateway::Deployment` 删一个、建一个。
- 接口栈里 `AWS::Lambda::Permission` 的替换。

有别的行时不要确认，见 FAQ 的[差异里有版本说明没写的删除或替换怎么办](faq.md#差异里有版本说明没写的删除或替换怎么办)。

## 6. 确认，执行

在第 4 步的命令末尾加上 `--confirm`，意思是差异你读过了，用户也通知了。

```sh
integration/deploy/lpcoa-deploy upgrade --coa-prefix coa3 --env v3 \
  --tag v$(cat VERSION) --work ~/lpcoa/v3 --profile lpcoa \
  --confirm $(cat VERSION):coa-diff-read
```

它更新 COA 的两个阶段，再更新控制台主机，做各项只读核对，最后关掉构建主机。最后几行里有 `[37/37] buildhost-stop` 和“参数库：v<新版本> 升级完成”，就是升完了。它中途停下时，最后几行写着停在第几步、为什么，见 FAQ 的[升级中途停下了怎么办](faq.md#升级中途停下了怎么办)。

## 7. 升完之后验两样

用一个普通账户登录控制台，打开一个数据页面，页面正常。再对着版本说明里“升级后要验的”逐条做。
