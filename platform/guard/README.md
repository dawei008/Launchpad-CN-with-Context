# platform/guard：工具不动的名字

同一个账号、同一个区域里的几套环境只靠名字隔离。所以每个会创建、修改、删除东西的工具先问这里：名字落在名单里，就在任何 AWS 调用之前拒绝。被拒绝的名字叫“冻结的”。

名单有两份。

- **仓库里的一份**，`frozen-environments.json`：默认部署用的名字。用上游的默认前缀 `coa` 部署的 COA，和不带环境后缀的 Launchpad，可能已经在你要部署的账号里。冻结这些名字之后，从这个仓库部署的环境永远有自己的前缀和环境名，和一套默认部署同在一个账号也碰不到它。
- **操作者自己的一份**，在仓库之外：你账号里别的要保护的环境。可以没有。

`frozen_guard.py` 读这两份（只用标准库），规则写在它的文档字符串里。它同时给出可部署的 COA 前缀和环境名的形状。

## 操作者自己的名单

把 `frozen-environments.example.json` 拷到 `~/.lpcoa/frozen-environments.json`，填上你有的。文件在别处时，用变量 `LPCOA_FROZEN_ENVIRONMENTS` 指过去。

| 一节 | 写什么 |
|---|---|
| `coa.prefixes` | 别的 COA 部署的资源前缀。前缀连同它的一族 `<前缀>-…`、`<前缀>_…` 一起冻结 |
| `launchpad.env_names`、`stack_names`、`gateway_names` | 别的 Launchpad 环境的名字和它的资源 |
| `names` | 别的任何名字。它出现在部署用的变量里就拒绝 |
| `substrings` | 一段文字，例如一个分支名。它出现在变量的值里就拒绝 |
| `hashed.sha256` | 必须认得出、又不能写下来的标识，只存它的 sha256：`printf %s '<值>' \| sha256sum`。没有就不写这一节 |

每一节都可以不写。写了的并进仓库里的那一份，不能减少它。

- 没有这个文件，就只有仓库里的名单。
- 变量指的文件不在，或者文件写错了（不是 JSON、有不认识的一节、名字前后带空格），工具拒绝运行。它不会把读不懂的名单当成“没有要保护的”。
- 预检的 `validate` 和部署的 `up` 开头会说读了哪一份、你的名单加了几项。

**这份名单只在操作者的机器上起作用。** CDK 应用、构建主机、控制台主机上跑的代码只认得仓库里的那一份。环境的名字是在操作者的机器上定的，由预检、部署、接线、验收和两个栈的工具把关。

## 谁在读

| 读的一方 | 怎么读 |
|---|---|
| COA 的部署、拆除、配置、验收脚本，`gc-cdk-assets.sh` | 经 `coa/scripts/lib/deploy_target.py`，它按路径加载 `frozen_guard.py` |
| COA 的 CDK 应用 | `coa/infra/lib/utils/deployment-name.ts` 直接读 JSON 里的 `coa.prefixes`，只读仓库里的那一份 |
| 构建主机工具 `platform/buildhost` | 经 `deploy_target.py`；模板里的 `Rules` 由测试与名单对照 |
| 上线预检 `integration/deploy/lpcoa_preflight/guard.py` | 导入时按路径加载 `frozen_guard.py` |
| Launchpad（`launchpad/scripts/env_guard.py`，以及 bash 脚本、CDK 应用、主机模板里的同一份） | **不在运行时读**：控制台主机只检出 `launchpad/` 子目录，读不到这里。它保留一份字面抄件，`launchpad/scripts/tests/test_env_guard.py` 在抄件与仓库里的名单任一方向不一致时失败 |
| 接线工具 `integration/scripts/coa_wiring/guard.py` | 导入时按路径加载 `frozen_guard.py`；自己不存名单，也不存哈希 |
| 常设扫描 `tools/check/scan-sensitive.py` | 按路径加载 `frozen_guard.py`，取 `hashed.sha256`：仓库里任何一个词的 sha256 落在里面就算命中，不能放行。名单读不了就不扫描，以 2 退出 |

## 怎么读

`platform` 与标准库的模块同名，不能 `import platform.guard`，按路径加载：

```python
source = Path(__file__).resolve().parents[3] / "platform" / "guard" / "frozen_guard.py"
spec = importlib.util.spec_from_file_location("frozen_guard", source)
frozen_guard = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = frozen_guard
spec.loader.exec_module(frozen_guard)
FROZEN = frozen_guard.load()          # 读不到就抛 OSError / ValueError：拒绝运行，不要当成“没有冻结的”
```

`load()` 读两份名单。`load(operator=None)` 只读仓库里的那一份，给不在操作者机器上跑的读者和对照抄件的测试用。

| 要判断的 | 问的是 |
|---|---|
| COA 前缀是不是冻结的 | `frozen_guard.coa_prefix_frozen(prefix, FROZEN)`，含 `<前缀>-…`、`<前缀>_…` 一族 |
| 栈、runtime、SSM 路径是不是冻结前缀下的 | `coa_stack_frozen`、`coa_runtime_name_frozen`、`coa_ssm_path_frozen` |
| Launchpad 环境名是不是冻结的 | `frozen_guard.launchpad_env_frozen(env, FROZEN)` |
| 网关（名字或 ID）是不是冻结的 | `frozen_guard.launchpad_gateway_frozen(name_or_id, FROZEN)`，按“名字加 10 位后缀”认 ID；再加 `frozen_guard.value_frozen(name_or_id, FROZEN)`，按哈希认 |
| 网关角色是不是不带环境后缀的那一个 | `frozen_guard.launchpad_gateway_role_frozen(role_name, FROZEN)` |
| COA 前缀、环境名的形状 | `frozen_guard.COA_PREFIX`、`frozen_guard.COA_ENV`，用 `fullmatch` |

测试不读操作者自己的名单：根目录的 `conftest.py` 把变量指到那份空的示例上，测试的结果就不取决于跑它的人家目录里有什么。

## 测试

```sh
python3 -m pytest platform/guard/tests -q
python3 -m pytest tools/check/tests -q       # 扫描里按哈希认的那一类
```
