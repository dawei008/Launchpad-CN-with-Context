"""部署输入的两种写法之间的转换：参数库里的一组参数 ↔ ``名字='值'`` 的变量文件。

这个模块在构建主机上也要跑（``lpcoa-deploy host-env``），所以只用标准库和变量清单，不导入别的。
变量文件是**导出物**：参数库为准。它的写法就是 ``lpcoa_preflight.envfile.parse`` 认的那一种，
导出的每一份都当场读回比对过。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from lpcoa_preflight import envfile

#: 参数库的标准参数最长 4096 个字符。
MAX_VALUE = 4096

EXPORT_HEADER = """\
# 部署输入的导出物，由 lpcoa-deploy 生成。参数库为准：{path}
# 不要手改后当真——要改一项，用 lpcoa-deploy inputs set；要整份对一遍，用 lpcoa-deploy inputs diff。
# 里面有地址和带账号的 ARN，没有任何密钥的值；不进提交。
"""


class InputError(Exception):
    """部署输入读不了、写不了，或者不是允许的样子。"""


def inputs_path(coa_prefix: str, env: str) -> str:
    """这个环境的部署输入在参数库里的路径（不带结尾的斜杠）。"""
    return f"/{coa_prefix}/{env}/deploy/inputs"


def value_problem(name: str, value: str) -> str | None:
    """一个值能不能进参数库、又能原样写回变量文件。能就返回 ``None``。"""
    if name not in envfile.BY_NAME:
        return f"{name} 不在变量清单里"
    if not envfile.is_filled(value):
        return f"{name} 是空的或者还是占位符"
    if len(value) > MAX_VALUE:
        return f"{name} 超过 {MAX_VALUE} 个字符，参数库的标准参数放不下"
    if "'" in value or "\n" in value or "\r" in value:
        return f"{name} 的值里有单引号或换行，变量文件写不了"
    if "{{" in value:
        return f"{name} 的值里有 {{{{，参数库不收"
    return None


#: 参数库里有这一版的变量清单里没有的名字时说的：怎么去掉，去掉之前先看什么。
RETIRED_NAME_HINT = (
    "清单里已经没有的名字用 inputs remove 去掉；去掉之前先看这一版的升级清单和版本说明里说到它的那一条，"
    "有的值后面还要用，要先记下来"
)


def sort_parameters(rows: list[dict], path: str) -> tuple[dict[str, str], list[str], list[str]]:
    """参数库的应答分成三份：（名字到值，这一版的变量清单里没有的名字，别的不对的地方）。

    清单里没有的名字单列：升级到一个去掉了某项输入的版本时，参数库里还留着它，这不是参数库坏了，
    是升级清单的开始关口要人处理的事（``upgrade._do_inputs``）。
    """
    values: dict[str, str] = {}
    outside: list[str] = []
    problems: list[str] = []
    prefix = path.rstrip("/") + "/"
    for row in rows:
        full = str(row.get("Name", ""))
        if not full.startswith(prefix) or "/" in full[len(prefix) :]:
            problems.append(f"{full} 不是 {prefix} 下面的一项")
            continue
        name = full[len(prefix) :]
        if row.get("Type") != "String":
            problems.append(f"{name} 的类型是 {row.get('Type')}：部署输入只用明文的 String，密钥的值不放在这里")
            continue
        if name not in envfile.BY_NAME:
            outside.append(name)
            continue
        value = str(row.get("Value", ""))
        problem = value_problem(name, value)
        if problem:
            problems.append(f"{problem}（参数库里）")
            continue
        values[name] = value
    return values, sorted(outside), problems


def from_parameters(rows: list[dict], path: str) -> dict[str, str]:
    """参数库的应答 → 名字到值。任何一项不对就整份拒绝。"""
    values, outside, problems = sort_parameters(rows, path)
    problems = [f"{name} 不在变量清单里（参数库里；{RETIRED_NAME_HINT}）" for name in outside] + problems
    if problems:
        raise InputError("；".join(problems))
    return values


def render(values: dict[str, str], path: str) -> str:
    """变量文件的全文：清单的顺序，每项一行。写出来的文件读回去与 ``values`` 相同，否则报错。"""
    lines = [EXPORT_HEADER.format(path=path)]
    for variable in envfile.VARIABLES:
        if variable.name in values:
            problem = value_problem(variable.name, values[variable.name])
            if problem:
                raise InputError(problem)
            lines.append(f"{variable.name}='{values[variable.name]}'")
    extra = sorted(set(values) - set(envfile.BY_NAME))
    if extra:
        raise InputError("不在变量清单里：" + "、".join(extra))
    text = "\n".join(lines) + "\n"
    if envfile.parse(text, source="导出物") != values:
        raise InputError("导出的变量文件读回来与参数库里的不一样（不应当发生）")
    return text


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_private(path: Path, text: str, *, overwrite: bool) -> None:
    """写成只有属主能读的文件。先写临时文件再改名，不留半份。"""
    if path.exists() and not overwrite:
        raise InputError(f"{path} 已经存在；要覆盖就加 --overwrite")
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(str(temporary), 0o600)
    os.replace(str(temporary), str(path))
