# 卸载

把一套环境从账户里拆干净：控制台、构建主机、COA、部署新建的 VPC、三个公网地址，数据也不留。这里只写一切正常时要做的步骤，脚本没有以 0 结束时查 [FAQ](faq.md#卸载)。装进已有的 VPC 的环境，那个 VPC 和它的子网、路由、网关、端点一样都不删、不改。

卸载不可恢复。账户和密码、对话、Agent、数据域、本体、指标、授权全部丢失，三个公网地址和新建的 VPC 出网的那个公网地址释放之后拿不回来。动手之前取得环境所有者的同意，通知用户。

命令都在这套环境当前部署的那个标签的检出里敲。账户里有别的环境时，每条命令执行前看一眼名字，不带你的前缀和环境名的资源不属于这一篇。第 1 步打印的拆除方案和这一篇各自编号：方案把这一篇的一步拆成几步，先后也有一处不同，这一篇把“改成用完即弃，再部署一次”放在拆控制台之前。两边做的是同一些事，照这一篇的顺序做，不用去对步号。

构建主机栈排在拆 COA 之前、VPC 栈排在拆 COA 之后的这个顺序，在一套新建 VPC 的环境上从头走过一次：2 小时 10 分钟，其中拆控制台 23 分钟、`destroy.sh` 66 分钟、VPC 栈不到 3 分钟，环境里有 2 个数据域、1 个数据库数据源。更早的两次实测是 2 小时 24 分钟和 3 小时 40 分钟，量的是另一个顺序：构建主机栈在拆 COA 之后删，不含 VPC 栈这一步；长的那一次环境里登记着 7 个数据库数据源。

## 1. 备工具，清点，删掉所有 Agent

从第 2 步起就退不回去，所以先把后面要的两样工具备齐。第一样是登录构建主机要的 `session-manager-plugin`，照 [AWS 的安装说明](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html)装。第二样是 COA 的工具链，第 6 步的拆除脚本要用它合成一遍 CDK 应用。它是 Python 3.12、Node.js 22、pnpm、Java 17 以上，照 `coa/README.md` 的 Prerequisites 一节装。装好之后在检出的 `coa` 目录里敲下面这条，它以 0 结束才往下做。

```sh
make setup
```

回到检出根目录，把这套环境的拆除方案打出来。它不连云，不删任何东西，列出每个栈、要先解除的保护和会丢的数据。`--input` 给的是安装时填的那份输入文件，方案从它知道环境是不是装在你给的 VPC 里。命令拒绝这份文件、说其中某一行“不用给”时，文件是更早的版本写的：去掉 `--input` 再敲，方案按默认的栈名写，VPC 是哪一种由下面那条只读命令定。每一步敲什么以这一篇为准。

```sh
integration/deploy/lpcoa-deploy down --coa-prefix coa3 --env v3 --profile lpcoa \
  --input ~/lpcoa/v3/up.env --plan
```

再确认这套环境的 VPC 是哪一种，第 6、7 步按它分两种做法。下面这条只读：

```sh
aws cloudformation list-stack-resources --profile lpcoa --region cn-northwest-1 --stack-name lpcoa-v3-vpc \
  --query "StackResourceSummaries[?ResourceType=='AWS::EC2::VPC'].PhysicalResourceId" --output text
```

它打印一个 `vpc-` 开头的 ID，VPC 就是部署新建的，在栈 `lpcoa-v3-vpc` 里。它报这个栈不存在、输入文件里有 `LPCOA_GIVEN_VPC_ID`，环境就装在你给的 VPC 里，那个 VPC 的 ID 就是这一项的值，记下来。栈不存在、输入文件里也没有这一项，是每个组件各有一个 VPC 的环境，照 FAQ 的[每个组件各有一个 VPC 的环境怎么卸](faq.md#每个组件各有一个-vpc-的环境怎么卸)做。

再清点这套环境现有的栈，存成文件。最后一步拿它核对。

```sh
aws cloudformation list-stacks --profile lpcoa --region cn-northwest-1 \
  --query "StackSummaries[?StackStatus!='DELETE_COMPLETE'].[StackName,StackStatus]" --output text \
  | grep -E '^(coa3-v3-|launchpad-[a-z0-9-]+-v3[[:space:]]|lpcoa-v3-)' | sort > ~/lpcoa/v3/stacks-before.txt
```

然后在控制台里删掉所有 Agent。用管理员登录，在“Agent 中心”的列表里逐个打开、删除，别人建的 Agent 管理员也能删，实测每个 2 分钟。用过评估功能的环境，列表里一直留着评估用的系统 Agent 一行，它由第 4 步的脚本删。列表空了、或者只剩这一行之后，从账户这一侧看还剩哪些运行时：

```sh
aws bedrock-agentcore-control list-agent-runtimes --profile lpcoa --region cn-northwest-1 \
  --query "agentRuntimes[].agentRuntimeName" --output text
```

这套环境剩下 `coa3_v3_` 开头的三个，用过评估功能的环境还有一个 `launchpad_eval_` 开头的，它们由后面的脚本删。账户里别的环境的运行时也会列出来，不要动。

数据源不用先在控制台里删。登记过 MySQL、PostgreSQL、SQL Server、Redshift 这类数据库数据源的环境，每个数据源在账户里有一个联邦目录、一条 Lake Formation 登记和一个 Glue 连接，第 6 步的脚本让数据服务把它们删掉。工具目录里的登记也不用先停用：它存在控制台主机的数据卷里，随第 4 步删掉。

## 2. 切断数据通路

先停用服务身份，再删网关上的数据目标，最后删掉服务身份。下面的命令在检出的 `integration/scripts` 目录里敲。第一条打印专用运行时的 ARN，第三到第五条的 `<专用运行时的 ARN>` 用它。第三条只读，打印目标的 ID，第四、第五条的 `<目标 ID>` 用它。第四条是演练，读它列出的目标，再敲带 `--execute` 的第五条。

```sh
aws ssm get-parameter --profile lpcoa --region cn-northwest-1 \
  --name /coa3/v3/deploy/inputs/LPCOA_SERVICE_RUNTIME_ARN --query Parameter.Value --output text

aws lambda invoke --profile lpcoa --region cn-northwest-1 --function-name coa3-v3-idp-init \
  --cli-binary-format raw-in-base64-out \
  --payload '{"action":"disable-service-identity","name":"launchpad"}' /dev/stdout

./coa-wiring precheck --region cn-northwest-1 --launchpad-env v3 --gateway-name launchpad-gw-v3 \
  --target-name coa --runtime-arn <专用运行时的 ARN> --coa-prefix coa3 --coa-env v3 \
  --identity-name launchpad --profile lpcoa

./coa-wiring delete-target --region cn-northwest-1 --launchpad-env v3 --gateway-name launchpad-gw-v3 \
  --target-name coa --runtime-arn <专用运行时的 ARN> --coa-prefix coa3 --coa-env v3 \
  --identity-name launchpad --profile lpcoa --confirm-target-id <目标 ID>

./coa-wiring delete-target --region cn-northwest-1 --launchpad-env v3 --gateway-name launchpad-gw-v3 \
  --target-name coa --runtime-arn <专用运行时的 ARN> --coa-prefix coa3 --coa-env v3 \
  --identity-name launchpad --profile lpcoa --confirm-target-id <目标 ID> --execute

aws lambda invoke --profile lpcoa --region cn-northwest-1 --function-name coa3-v3-idp-init \
  --cli-binary-format raw-in-base64-out \
  --payload '{"action":"delete-service-identity","name":"launchpad"}' /dev/stdout
```

每条命令打印一段 JSON。停用的那一条里有 `"enabled": false`。第三条的最外层是 `"ok": true`，目标 ID 是 `"data"` 里 `"target"` 下的 `"targetId"`，是十个大写字母和数字。最后一条里有 `"deleted": true`。`aws lambda invoke` 在函数内部出错时照样返回 200，所以看打印出来的内容，不看退出码。要把输出存成文件，在命令后面接 `| tee -a <文件>`，不要用 `>`：这两条 `aws lambda invoke` 往 `/dev/stdout` 写，会把 `>` 指向的文件截断。哪一条的输出不是这样，就停在那一条，[带着输出去问](faq.md#提问时带上什么)。

## 3. 把 COA 改成用完即弃，再部署一次

COA 的数据默认保留。要连数据一起删，先在构建主机上用 `SCL_DATA_RETENTION=ephemeral` 把两个阶段各部署一次。这次部署关掉八个带数据的栈的终止保护和两个数据库的删除保护，同时去掉 `SCL_LAUNCHPAD_HOST_ADDRESS`，第 8 步才能放掉控制台主机的地址。

构建主机上要用 `<当前部署的提交>`，是 40 位的完整提交号。先回到操作机的检出根目录，查出来记下：

```sh
integration/deploy/lpcoa-deploy inputs show --coa-prefix coa3 --env v3 --profile lpcoa --values | grep SCL_EXPECT_COMMIT
```

开构建主机，取它的实例 ID，开一个会话。`<账户号>` 是安装时记下的那个。

```sh
AWS_PROFILE=lpcoa python3 platform/buildhost/buildhost.py start \
  --stack-name lpcoa-v3-buildhost --region cn-northwest-1 --account-id <账户号>
aws cloudformation describe-stacks --profile lpcoa --region cn-northwest-1 --stack-name lpcoa-v3-buildhost \
  --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text
aws ssm start-session --profile lpcoa --region cn-northwest-1 --target <构建主机的实例 ID>
```

在构建主机上先敲 `sudo -i`，再敲下面这些。升过级的环境在 `/opt/lpcoa/src/` 下有好几个以提交号命名的检出，用刚查到的那一个。

```sh
(umask 077; { grep -v -e '^SCL_LAUNCHPAD_HOST_ADDRESS=' -e '^SCL_DATA_RETENTION=' /root/lpcoa-v3.env
  echo "SCL_DATA_RETENTION='ephemeral'"; } > /root/lpcoa-v3-teardown.env)
set -a; . /root/lpcoa-v3-teardown.env; set +a
export AWS_REGION=cn-northwest-1
echo "$SCL_PREFIX $LPCOA_COA_ENV $SCL_DATA_RETENTION"        # 必须是 coa3 v3 ephemeral

cd /opt/lpcoa/src/<当前部署的提交>
platform/buildhost/host/fetch-build-inputs.sh && platform/buildhost/host/fetch-build-inputs.sh --check
cd coa
scripts/deploy.sh v3 --phase 1 --publish-assets-first
scripts/deploy.sh v3 --phase 2 --publish-assets-first
```

`echo` 那一行打印 `coa3 v3 ephemeral`。两条 `deploy.sh` 都以 0 结束，实测阶段一 5 分钟，阶段二 6 分钟。哪一条不是 0，不往下做，[带着它的输出去问](faq.md#提问时带上什么)。这次部署之后不要再运行 `cn_data_protection.py --enable`。

两条都做完，敲两次 `exit` 退出会话，在操作机上关掉构建主机：

```sh
AWS_PROFILE=lpcoa python3 platform/buildhost/buildhost.py stop --stack-name lpcoa-v3-buildhost --region cn-northwest-1 --account-id <账户号>
```

## 4. 拆控制台

顺序是负载均衡栈、主机栈的终止保护、`teardown.py`、主机状态栈。从负载均衡栈删掉起控制台对用户不可用。下面的命令在检出的 `launchpad/backend` 目录里敲。第二条是演练，第三条带 `--yes` 才删。

```sh
uv sync --frozen
uv run python ../scripts/delete_console_nlb.py --env v3 --stack-name launchpad-cn-console-nlb-v3 \
  --region cn-northwest-1 --profile lpcoa
uv run python ../scripts/delete_console_nlb.py --env v3 --stack-name launchpad-cn-console-nlb-v3 \
  --region cn-northwest-1 --profile lpcoa --yes
```

`teardown.py` 不替你关主机栈的终止保护。第一条打印控制台主机的实例 ID，后两条给实例和主机栈各关一次。

```sh
aws cloudformation describe-stacks --profile lpcoa --region cn-northwest-1 --stack-name launchpad-cn-ec2-v3 \
  --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text
aws ec2 modify-instance-attribute --profile lpcoa --region cn-northwest-1 \
  --instance-id <控制台主机的实例 ID> --no-disable-api-termination
aws cloudformation update-termination-protection --profile lpcoa --region cn-northwest-1 \
  --no-enable-termination-protection --stack-name launchpad-cn-ec2-v3
```

`teardown.py` 没有 `--profile`，环境名和主机栈的名字由第一行的环境变量给。第二条是演练。它的输出里每个名字都带着 `-v3` 或 `_v3_`（网关、评估运行时和日志组的名字后面还有一段生成的后缀），拦截器的网络那一行是安全组和子网的 ID，主机栈排在三个 CDK 栈之前，才敲第三条。第三条的输出追加进文件，因为里面有一行是主机栈里给令牌签名的 KMS 密钥的 ID，本步最后要用它，而栈删掉之后就查不到了。

```sh
export AWS_PROFILE=lpcoa LAUNCHPAD_ENV_NAME=v3 LAUNCHPAD_EC2_STACK_NAME=launchpad-cn-ec2-v3
uv run python ../scripts/teardown.py --env v3 --region cn-northwest-1 --dry-run
uv run python ../scripts/teardown.py --env v3 --region cn-northwest-1 --yes 2>&1 | tee -a ~/lpcoa/v3/teardown.log; echo "exit=${PIPESTATUS[0]}"
grep "keeping KMS key" ~/lpcoa/v3/teardown.log
```

第三条依次删网关和目标、凭据提供方、评估用的运行时、策略拦截器、每个 Agent 的角色、主机栈和三个 CDK 栈，两次实测是 26 分钟和 39 分钟。它以退出码 0 结束并打印 `teardown complete` 才是做完。第四条打印那把密钥的 ID。

主机状态栈里是控制台的数据卷和主机所建角色的权限边界策略，删栈时两样都保留，脚本不删这个栈。第一条列出两样的标识，后面关保护、删栈，最后两条按标识删掉它们。

```sh
aws cloudformation describe-stack-resources --profile lpcoa --region cn-northwest-1 \
  --stack-name launchpad-cn-host-state-v3 --query "StackResources[].[ResourceType,PhysicalResourceId]" --output text
aws cloudformation update-termination-protection --profile lpcoa --region cn-northwest-1 \
  --no-enable-termination-protection --stack-name launchpad-cn-host-state-v3
aws cloudformation delete-stack --profile lpcoa --region cn-northwest-1 --stack-name launchpad-cn-host-state-v3
aws cloudformation wait stack-delete-complete --profile lpcoa --region cn-northwest-1 \
  --stack-name launchpad-cn-host-state-v3
aws ec2 delete-volume --profile lpcoa --region cn-northwest-1 --volume-id <数据卷的标识>
aws iam delete-policy --profile lpcoa --region cn-northwest-1 --policy-arn <权限边界策略的 ARN>
```

最后安排签名密钥 30 天后删除，删掉安装第 5 步存进参数库的两个参数：内置管理员的密码，和控制台调模型用的那一份模型网关密钥。后一个 `teardown.py` 不删，它只删控制台自己写的参数，输出里有一行 `note: keeping SSM parameter launchpad-litellm-v3-api-key`。安装第 4 步填了 `LPCOA_MODEL_KEY_PARAMETER` 的，控制台读的是你原来就有的参数：它不属于这套环境，脚本不列它，下面最后一条也不敲。别的环境也能把 `launchpad-litellm-v3-api-key` 填进它们的 `LPCOA_MODEL_KEY_PARAMETER`。删它之前，账户管理员敲下面两条：第一条列出账户里每个环境记着这一项的参数，第二条把列出的名字都放进 `--names` 读出它们的值。有一个值是 `launchpad-litellm-v3-api-key`，那个环境还在读它，最后一条不敲。

```sh
aws ssm describe-parameters --profile lpcoa-admin --region cn-northwest-1 \
  --parameter-filters "Key=Name,Option=Contains,Values=/deploy/inputs/LPCOA_MODEL_KEY_PARAMETER" --query "Parameters[].Name" --output text
aws ssm get-parameters --profile lpcoa-admin --region cn-northwest-1 --names <上一条列出的名字> \
  --query "Parameters[].[Name,Value]" --output text
```

```sh
aws kms schedule-key-deletion --profile lpcoa --region cn-northwest-1 \
  --key-id <teardown.py 打印的密钥 ID> --pending-window-in-days 30
aws ssm delete-parameter --profile lpcoa --region cn-northwest-1 --name launchpad-console-password-v3
aws ssm delete-parameter --profile lpcoa --region cn-northwest-1 --name launchpad-litellm-v3-api-key
```

## 5. 构建主机栈和两个桶

第 3 步之后不再用构建主机，这时就删它，不等到拆完 COA。它在环境的 VPC 里：它还在时，第 6 步的脚本见到 VPC 里有 COA 之外的网卡，就不清 GuardDuty 留在那里的东西，第 7 步的 VPC 栈删不掉。第一条打印制品桶的名字，记下来。后三条关保护、删栈、等它删完。

```sh
aws cloudformation describe-stacks --profile lpcoa --region cn-northwest-1 --stack-name lpcoa-v3-buildhost \
  --query "Stacks[0].Outputs[?OutputKey=='ArtifactBucketName'].OutputValue" --output text
aws cloudformation update-termination-protection --profile lpcoa --region cn-northwest-1 \
  --no-enable-termination-protection --stack-name lpcoa-v3-buildhost
aws cloudformation delete-stack --profile lpcoa --region cn-northwest-1 --stack-name lpcoa-v3-buildhost
aws cloudformation wait stack-delete-complete --profile lpcoa --region cn-northwest-1 --stack-name lpcoa-v3-buildhost
```

制品桶开着版本管理，删栈时保留。下面这段把所有版本和删除标记一起删掉再删桶。执行前核对桶名是 `lpcoa-v3-artifacts-` 开头的那一个。

```sh
python3 - <<'EOF'
import boto3
bucket = boto3.Session(profile_name="lpcoa", region_name="cn-northwest-1").resource("s3").Bucket("<制品桶的名字>")
bucket.object_versions.delete()
bucket.delete()
EOF
```

私有发布桶 `lpcoa-v3-release-<账户号>-cn-northwest-1` 不属于任何栈，用同一段代码换上它的名字清掉。

## 6. 拆 COA

`coa/scripts/destroy.sh` 在操作机上运行，用的是第 1 步跑过 `make setup` 的那份检出。先在检出根目录里把参数库里的部署输入导出来，留一份没改过的给第 9 步拍快照用，再把导出的那一份改成 `ephemeral`：

```sh
integration/deploy/lpcoa-deploy inputs export --coa-prefix coa3 --env v3 --profile lpcoa \
  --output ~/lpcoa/v3/teardown.env
cp -p ~/lpcoa/v3/teardown.env ~/lpcoa/v3/inputs-before-teardown.env
sed -i -e '/^SCL_LAUNCHPAD_HOST_ADDRESS=/d' -e '/^SCL_DATA_RETENTION=/d' ~/lpcoa/v3/teardown.env
echo "SCL_DATA_RETENTION='ephemeral'" >> ~/lpcoa/v3/teardown.env
```

然后在 `coa` 目录里运行。第三、四行的三个开关让脚本把不属于任何栈的东西也删掉：用户的临时密码、登录客户端的凭据、Lambda 和运行时留下的日志组、参数库里 `/coa3/v3/` 下的部署输入和记录。第五行只在 VPC 是部署新建的时候敲，环境装在你给的 VPC 里时不敲：脚本不到你的 VPC 里找任何东西。`SCL_DESTROY_VPC_STACK` 说的是 VPC 在哪个栈里。账户开着 GuardDuty 的运行时监控时，GuardDuty 在这个 VPC 里建过一个端点和一个安全组，它们不属于任何栈，挡着 VPC 栈的删除；脚本删掉数据服务的网络栈之后去找它们，`SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1` 是同意它删。没开运行时监控的账户里没有这两样，这个开关不起作用。脚本自己不删 VPC。它先问 `Destroy all 'coa3-v3-*' stacks in cn-northwest-1? Type 'yes' to continue:`，输入 `yes` 回车。

```sh
set -a; . ~/lpcoa/v3/teardown.env; set +a
export AWS_PROFILE=lpcoa AWS_REGION=cn-northwest-1
export SCL_DESTROY_DELETE_IDP_USER_SECRETS=true SCL_DESTROY_DELETE_IDP_LOGIN_SECRETS=true
export SCL_DESTROY_DELETE_LEFTOVERS=true
export SCL_DESTROY_VPC_STACK=lpcoa-v3-vpc SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1
scripts/destroy.sh v3 2>&1 | tee ~/lpcoa/v3/coa-destroy.log; echo "exit=${PIPESTATUS[0]}"
```

最后一行是 `exit=0` 就是全部删完，实测 116 分钟。`exit=3` 是平台还占着运行时的网卡，隔一小时原样再跑，直到 `exit=0`；官方说最长 8 小时，实测见过一个多小时的，也见过略超过 8 小时的。等的时候，VPC 是部署新建的，它的 NAT 网关、接口端点和弹性 IP 还在计费，直到第 7、8 步删掉 VPC 栈和地址栈；第 7 步要等这些网卡放掉才做得成。这时末尾列出的安全组里有时有别的栈的，比如身份栈的 `JwksClientSG`：脚本删身份栈时把它留下，记在本机，网卡放掉之后由下一遍删掉，不要手工删。脚本在末尾逐项说明它留下的东西，照下面四条清掉。

脚本在它的第 5/7 步删数据库数据源留下的联邦目录、登记和连接，并撤掉数据服务在你自己的 Glue 库上发给查询角色的 Lake Formation 授权。这两件事只有创建它们的角色做得了，脚本调用数据服务里的那个函数去做，操作身份不用是数据湖管理员。有一项没做成它就停在这里，以 `exit=1` 结束，一个栈都不删，处理办法见 [FAQ](faq.md#destroysh-说联邦目录删不掉)。连接删掉约 20 分钟后 Glue 才放掉它的网卡，脚本在最后一步等。

查询轨迹表 `coa3-v3-query-traces` 里是用户问过什么，脚本打印关保护和删表的两条命令，照它们敲。部署配置 `/coa3/config` 不属于任何栈，用下面第一条删掉。模型网关的密钥对象 `coa3-v3-llm-api-key` 是安装第 5 步为这套环境新建的，用第二条删掉；安装时 `UP_LLM_API_KEY_SECRET` 填的是账户里已有的对象时不敲这一条，那个对象别的环境还在用。

```sh
aws ssm delete-parameter --profile lpcoa --region cn-northwest-1 --name /coa3/config
aws secretsmanager delete-secret --profile lpcoa --region cn-northwest-1 --secret-id coa3-v3-llm-api-key
```

最后清日志组。脚本的清扫扫不到每个数据域的查询服务和文档构建集群的日志组，还有一个它列为有意保留并打印了删法的。下面第一条列出名字里带 `coa3-v3` 的日志组，实测一套有 8 个数据域的环境剩 10 个。对列出来的每一个敲第二条，再敲第一条，没有输出就是清完了。

```sh
aws logs describe-log-groups --profile lpcoa --region cn-northwest-1 --log-group-name-pattern coa3-v3 \
  --query "logGroups[].logGroupName" --output text
aws logs delete-log-group --profile lpcoa --region cn-northwest-1 --log-group-name <日志组的名字>
```

## 7. VPC 栈

VPC 是部署新建的，做这一小段；环境装在你给的 VPC 里，跳到下一小段。VPC、四个子网、NAT 网关和它的弹性 IP、各个端点都只随栈 `lpcoa-v3-vpc` 删，任何一步都不单独删它们。你自己放进这个 VPC 的东西（数据库、函数）不归任何一步删，先删掉它们：子网里还有网卡时栈删不掉。三条命令关保护、删栈、等它删完，最后一条以 0 结束就是删完了：

```sh
aws cloudformation update-termination-protection --profile lpcoa --region cn-northwest-1 \
  --no-enable-termination-protection --stack-name lpcoa-v3-vpc
aws cloudformation delete-stack --profile lpcoa --region cn-northwest-1 --stack-name lpcoa-v3-vpc
aws cloudformation wait stack-delete-complete --profile lpcoa --region cn-northwest-1 --stack-name lpcoa-v3-vpc
```

最后一条报错时，见 FAQ 的[VPC 栈删不掉](faq.md#vpc-栈删不掉)。

环境装在你给的 VPC 里时没有这个栈，也没有要删的。这时看的是你的 VPC 里没有剩下这套环境的东西。下面三条只读，`<VPC 的 ID>` 是第 1 步记下的那个，依次列出这个 VPC 里的网卡、安全组和关联在它上面的私有域名：

```sh
aws ec2 describe-network-interfaces --profile lpcoa --region cn-northwest-1 \
  --filters "Name=vpc-id,Values=<VPC 的 ID>" \
  --query "NetworkInterfaces[].[NetworkInterfaceId,InterfaceType,Description,Groups[0].GroupName]" --output text
aws ec2 describe-security-groups --profile lpcoa --region cn-northwest-1 \
  --filters "Name=vpc-id,Values=<VPC 的 ID>" \
  --query "SecurityGroups[].[GroupId,GroupName,Tags[?Key=='aws:cloudformation:stack-name']|[0].Value]" --output text
aws route53 list-hosted-zones-by-vpc --profile lpcoa --region cn-northwest-1 \
  --vpc-id <VPC 的 ID> --vpc-region cn-northwest-1 --query "HostedZoneSummaries[].Name" --output text
```

| 命令 | 看到什么算对 |
|---|---|
| 列网卡的一条 | 没有哪一行的描述或安全组的名字带 `coa3-v3` 或 `-v3`。类型是 `agentic_ai` 的是运行时的网卡，平台放掉它们，官方说最长 8 小时（实测见过一个多小时的，也见过略超过 8 小时的）；Glue 连接的 20 分钟。它们还在时等，没了再看下一条 |
| 列安全组的一条 | 没有哪一行的第三列是这套环境的栈名（`coa3-v3-…`、`launchpad-…-v3`、`lpcoa-v3-…`） |
| 列私有域名的一条 | 输出里没有 `coa3-v3-services.local.` |

有剩下的，先找它属于哪个栈、哪一步没做完，重做那一步。名字不带这个前缀和环境名的不是这套环境的，不要动。

## 8. 地址栈

地址栈删掉后三个地址仍留在账户里。第一条打印三个分配 ID，记下来。然后删栈，再只对这三个 ID 逐个释放，账户里别的地址不碰。

```sh
aws cloudformation describe-stacks --profile lpcoa --region cn-northwest-1 --stack-name lpcoa-v3-addresses \
  --query "Stacks[0].Outputs[?ends_with(OutputKey,'AllocationId')].[OutputKey,OutputValue]" --output text
aws cloudformation update-termination-protection --profile lpcoa --region cn-northwest-1 \
  --no-enable-termination-protection --stack-name lpcoa-v3-addresses
aws cloudformation delete-stack --profile lpcoa --region cn-northwest-1 --stack-name lpcoa-v3-addresses
aws cloudformation wait stack-delete-complete --profile lpcoa --region cn-northwest-1 --stack-name lpcoa-v3-addresses
aws ec2 release-address --profile lpcoa --region cn-northwest-1 --allocation-id <入口地址的分配 ID>
aws ec2 release-address --profile lpcoa --region cn-northwest-1 --allocation-id <控制台地址的分配 ID>
aws ec2 release-address --profile lpcoa --region cn-northwest-1 --allocation-id <控制台主机地址的分配 ID>
```

## 9. 核对

把第 1 步的清点命令再敲一遍，没有输出就是栈都删了。然后在检出根目录里拍一张账户快照，与部署前的那一张比对。`<标签>` 是从零部署时那个版本的标签：

```sh
integration/deploy/lpcoa-preflight snapshot --env-file ~/lpcoa/v3/inputs-before-teardown.env \
  --output ~/lpcoa/v3/snapshot-after-teardown.json --execute --profile lpcoa
integration/deploy/lpcoa-preflight compare --before ~/lpcoa/v3/snapshot-<标签>-before.json \
  --after ~/lpcoa/v3/snapshot-after-teardown.json
```

第一条用的是第 6 步留下的那份没改过的输入：改过的那一份少了控制台主机的地址，快照命令拒绝它。第二条打印“原有的逐项相同；多出来的每一项都属于这套环境。”就是拆干净了。账户里别的环境在这期间有变动时，它以退出码 1 结束，不打印这一句，在输出的 JSON 里列出差别：没有一项的名字带你的前缀和环境名，`added_by_new_environment` 是空的，也是拆干净了。比对做完，删掉工作目录 `~/lpcoa/v3`。
