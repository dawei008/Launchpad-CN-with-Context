# platform/addresses：一套环境的三个公网地址

部署顺序的第 1 步：在一切之前（部署手册 `docs/deployment-guide/install.md`）。

## 这是什么

一个只有三个弹性 IP 的栈：一个给 COA 的入口，一个给 Launchpad 的控制台（NLB），一个给 Launchpad 主机自己（控制台后端和数据页面的请求从这个地址到 COA 入口；入口只认从它来的控制台令牌，控制台那张证书里也写着它）。签发者地址、回调地址、两张证书、入口信任的来源都以地址为依据，所以地址先定下来，之后的栈都只接收它们、不自己分配——COA 第一次阶段一就带着全部三个，不用等 Launchpad 主机建好再重做。删栈和替换时地址保留；创建失败回滚时释放，不留孤儿（`RetainExceptOnCreate`）。

| 文件 | 做什么 |
|---|---|
| `addresses.yaml` | 栈模板 |
| `addresses.py` | `plan`、`deploy`、`verify`、`vars`、`add-host-address` |
| `tests/` | 108 项，不访问 AWS |

## 规矩

1. 栈名、区域、账号都必须给出，没有默认值；凭证必须属于给出的账号。栈名必须是 `lpcoa-<环境>-addresses`。
2. 下面这些在任何 AWS 调用之前被拒，规则取自仓库里已有的拒绝规则（`integration/scripts/coa_wiring/guard.py`，按检查的 id 取用；与 `platform/buildhost` 共用同一段代码），没有另造名单：环境名 `default`（默认部署的 Launchpad，冻结的名字）；区域不是 `cn-…`；环境名不是小写字母开头（它同时是 COA 的环境名）。
3. `deploy` 只创建，不更新、不删除；已存在的栈端口不同就拒绝。`plan`、`verify`、`vars` 只读。唯一会更新栈的命令是 `add-host-address`，而且只做一件事（见"没有主机地址的地址栈"）。
   - **不是完成状态的栈一律不接管**（`ROLLBACK_COMPLETE`、还在创建中的等）：不给它开终止保护，否则失败的栈就删不掉了。
   - **建栈不带任何关掉回滚的参数**：创建失败时靠默认的回滚释放地址。测试对 `create-stack` 的整条命令行做完全相等的断言。
   - **等待建成失败不等于建栈失败**（凭证过期、限流、等待超时都会让等待失败）。工具会再读一次栈的状态，按状态说话：已建成就继续开终止保护；`ROLLBACK_COMPLETE` 才说"地址已释放，删掉这个失败的栈再重来"；其余状态说"不要删，先跑 `plan`"。已建成的栈这时被删掉的话，它的地址会被保留成没人管的地址。
4. 每条 AWS 调用都带 `--region`（中国区不带区域的调用会失败）；测试替身拒绝不带区域的调用。

## 命令

```bash
cd platform/addresses
export AWS_PROFILE=<配置名>
T="--stack-name lpcoa-v3-addresses --region cn-northwest-1 --account-id <ACCOUNT_ID>"
./addresses.py plan   $T                          # 只读："does not exist … would create"，或已存在时等于 verify
./addresses.py deploy $T                          # 创建，完成后开终止保护，再 verify
./addresses.py verify $T --expect-unassociated    # 产品还没部署时：三个地址存在、未关联、名字标签正确、终止保护已开
./addresses.py vars   $T --output <仓库之外的文件>  # 写出两个产品读的八个变量；文件里有公网地址，不进提交
```

`vars` 写出的名字：`SCL_ENTRY_EIP_ALLOCATION_ID`、`SCL_ENTRY_IP_ADDRESS`、`SCL_LAUNCHPAD_ORIGIN`（COA 的阶段一要这三个，缺了应用拒绝合成）；`SCL_LAUNCHPAD_HOST_ADDRESS`（主机自己的地址：COA 的阶段一带上它，Launchpad 配置的 `host_address.ip_address` 也是它）；`LPCOA_CONSOLE_EIP_ALLOCATION_ID`、`LPCOA_CONSOLE_IP_ADDRESS`、`LPCOA_ENTRY_ORIGIN`（Launchpad 的 NLB 栈和部署配置用）；`LPCOA_HOST_EIP_ALLOCATION_ID`（Launchpad 配置的 `host_address.allocation_id`，主机栈把这个地址关联到实例上）。

**要撤的时候**：建议留着这个栈。真要撤：记下栈输出的分配 ID（三个，没有主机地址的地址栈是两个），关终止保护，删栈（地址留在账号里），再只对这几个 ID 释放地址；账号里别的地址不碰。

## 没有主机地址的地址栈

这种栈只有入口和控制台两个地址，主机的地址由 Launchpad 主机栈自己分配。

- **升级不用动它。** `plan`、`verify`、`vars`、`deploy` 都认这种栈：`verify` 在主机那一行写明"不在这个栈里"，`vars` 写出的还是原来的六行（文件不变）。这套环境的 `SCL_LAUNCHPAD_HOST_ADDRESS` 仍然是主机栈的输出 `PublicIp`，没有 `LPCOA_HOST_EIP_ALLOCATION_ID`。
- **要把这套环境的主机挪到地址栈的地址上时**（重建主机，或者有计划地换一次地址）先跑：

  ```bash
  ./addresses.py add-host-address $T    # 给这种栈加上第三个地址；之后 vars 多写两行
  ```

  它先查弹性 IP 配额还有没有余量（没有就在更新之前拒绝），再建一个变更集并读它：变更必须恰好是"新增 `HostAddress`"这一项，多一项、少一项、动到入口或控制台的地址都不执行并删掉变更集。更新失败回滚后栈是 `UPDATE_ROLLBACK_COMPLETE`，新地址已释放、原来两个地址没动，各条命令照常认它。
- 模板和工具里"主机的两个输出可以没有"这一处只为这种栈留着，和主机模板里主机栈自己分配地址的那一段是一对。

## 测试

```bash
python3 -m pytest platform/addresses/tests -q -p no:cacheprovider
```

## 限制

- `add-host-address` 只对测试替身验证过，没有对真实的这种栈跑过。要用时先在一个用完即弃的栈上演练。
- 未关联的弹性 IP 也计费：地址栈建好之后、产品部署之前，三个地址按未关联的单价收费。
