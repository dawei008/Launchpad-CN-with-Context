"""参数库里的部署输入：位置、读、写、删、与一份变量文件比对。

位置是 ``/<COA 资源前缀>/<COA 环境名>/deploy/inputs/<变量名>``，每个变量一个 String 参数。
选这条路径是因为构建主机角色自己的语句已经能读 ``/<前缀>/*``（``platform/buildhost/buildhost.yaml``
的 ``ReadDeploymentParameters``），不用为它改任何权限；路径里带着前缀和环境名，不会碰到别的环境。

这里只放**不是密钥的东西**：变量清单里的每一项都是名字、地址、ARN 或开关。密钥的值仍然只在它们
自己的对象里，清单里只有那些对象的名字。读的时候遇到不是 String 的参数整份拒绝。
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Any, Callable

from lpcoa_preflight import envfile, guard

from . import hostenv
from .hostenv import InputError

DEFAULT_REGION = "cn-northwest-1"
DESCRIPTION = "lpcoa-deploy: deployment input (not a secret)"


@dataclass(frozen=True)
class Location:
    """一个环境的部署输入在哪。"""

    coa_prefix: str
    env: str
    region: str

    @property
    def inputs(self) -> str:
        return hostenv.inputs_path(self.coa_prefix, self.env)

    @property
    def record(self) -> str:
        """升级记录所在的路径：现在部署的是哪个标签、有没有一次升级做到一半。"""
        return f"/{self.coa_prefix}/{self.env}/deploy/record"

    def parameter(self, name: str) -> str:
        return f"{self.inputs}/{name}"


def require_location(coa_prefix: str, env: str, region: str) -> Location:
    """前缀、环境名、区域的写法对，并且不是冻结的名字；否则 ``guard.Refused``。在任何调用之前。"""
    probe = {"SCL_PREFIX": coa_prefix, "LPCOA_COA_ENV": env, "LPCOA_REGION": region}
    problems = guard.frozen_hits(probe) + guard.static_problems(probe)
    for name, value in probe.items():
        if not value:
            problems.append(f"{name} 没有给")
    location = Location(coa_prefix, env, region)
    if guard.FROZEN_GUARD.coa_ssm_path_frozen(location.inputs, guard.FROZEN):
        problems.append(f"{location.inputs} 在冻结的前缀的路径下")
    if problems:
        raise guard.Refused(problems)
    return location


class Boto3Parameters:
    """操作者机器上：用 boto3 的 ssm 客户端。只碰给它的那条路径下的参数。"""

    def __init__(self, client: Any, path: str, allowed: Callable[[str], bool] = lambda name: name in envfile.BY_NAME) -> None:
        self._client = client
        self._path = path.rstrip("/")
        self._allowed = allowed

    def _own(self, name: str) -> str:
        if "/" in name or not self._allowed(name):
            raise InputError(f"{name} 不是 {self._path} 下允许写的名字")
        return f"{self._path}/{name}"

    def fetch(self) -> list[dict]:
        rows: list[dict] = []
        arguments: dict[str, Any] = {"Path": self._path, "Recursive": False, "WithDecryption": False}
        while True:
            page = self._client.get_parameters_by_path(**arguments)
            rows.extend(page.get("Parameters") or [])
            token = page.get("NextToken")
            if not token:
                return rows
            arguments["NextToken"] = token

    def put(self, name: str, value: str) -> None:
        self._client.put_parameter(
            Name=self._own(name), Value=value, Type="String", Overwrite=True, Description=DESCRIPTION
        )

    def delete(self, name: str) -> None:
        # 清单里已经没有的名字也要删得掉，所以这里只查它确实是这条路径下的一项。
        if not name or "/" in name:
            raise InputError(f"{name!r} 不是一个变量名")
        self._client.delete_parameter(Name=f"{self._path}/{name}")


def _aws(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, check=False)  # noqa: S603


class AwsCliParameters:
    """构建主机上：用 aws 命令行读（主机上有它，不保证有 boto3）。只读。"""

    def __init__(self, path: str, region: str, run: Callable[[list[str]], subprocess.CompletedProcess] = _aws) -> None:
        self._path = path.rstrip("/")
        self._region = region
        self._run = run

    def fetch(self) -> list[dict]:
        result = self._run(
            [
                "aws", "ssm", "get-parameters-by-path", "--path", self._path, "--no-recursive",
                "--no-with-decryption", "--region", self._region, "--output", "json",
            ]
        )  # fmt: skip
        if result.returncode != 0:
            raise InputError(f"读不了参数库的 {self._path}：{result.stderr.strip() or result.returncode}")
        try:
            return list(json.loads(result.stdout).get("Parameters") or [])
        except (ValueError, AttributeError) as error:
            raise InputError(f"aws 的应答不是预期的 JSON：{error}") from error


def read(parameters: Any, location: Location) -> dict[str, str]:
    """参数库里这个环境的全部部署输入。一项都没有时是空的字典。"""
    return hostenv.from_parameters(parameters.fetch(), location.inputs)


def read_known(parameters: Any, location: Location) -> tuple[dict[str, str], list[str]]:
    """（这一版的变量清单认得的部署输入，参数库里清单之外的名字）。别的不对的地方照 ``read`` 一样整份拒绝。"""
    values, outside, problems = hostenv.sort_parameters(parameters.fetch(), location.inputs)
    if problems:
        raise InputError("；".join(problems))
    return values, outside


@dataclass(frozen=True)
class Difference:
    same: tuple[str, ...]
    changed: tuple[str, ...]
    only_in_store: tuple[str, ...]
    only_in_file: tuple[str, ...]

    @property
    def identical(self) -> bool:
        return not (self.changed or self.only_in_store or self.only_in_file)

    def as_dict(self) -> dict[str, Any]:
        return {
            "identical": self.identical,
            "same": len(self.same),
            "changed": list(self.changed),
            "only_in_store": list(self.only_in_store),
            "only_in_file": list(self.only_in_file),
        }


def compare(stored: dict[str, str], given: dict[str, str]) -> Difference:
    """参数库里的（``stored``）与变量文件里已填的（``given``）逐项比。"""
    given = envfile.filled(given)
    names = sorted(set(stored) | set(given))
    return Difference(
        same=tuple(n for n in names if n in stored and n in given and stored[n] == given[n]),
        changed=tuple(n for n in names if n in stored and n in given and stored[n] != given[n]),
        only_in_store=tuple(n for n in names if n in stored and n not in given),
        only_in_file=tuple(n for n in names if n in given and n not in stored),
    )


def require_valid(values: dict[str, str], location: Location, *, for_this_checkout: bool = True) -> None:
    """整组输入过预检的同一套静态检查，并且说的就是 ``location`` 这个环境；否则 ``guard.Refused``。

    ``for_this_checkout=False`` 用在导入：那时参数库要记下的是**现在部署着的**标签，它本来就不是手里
    这份检出的版本，所以只查标签的写法，不拿它和这份检出的 VERSION 比。
    """
    problems = [p for p in (hostenv.value_problem(n, v) for n, v in sorted(values.items())) if p]
    for name, wanted in (("SCL_PREFIX", location.coa_prefix), ("LPCOA_COA_ENV", location.env), ("LPCOA_REGION", location.region)):
        if values.get(name) != wanted:
            problems.append(f"{name} 是 {values.get(name) or '没有'}，命令行给的是 {wanted}：不是同一个环境")
    if for_this_checkout:
        problems += guard.frozen_hits(values) + guard.static_problems(values)
    else:
        without_tag = {name: value for name, value in values.items() if name != "LPCOA_RELEASE_TAG"}
        problems += guard.frozen_hits(values) + guard.static_problems(without_tag)
        tag = values.get("LPCOA_RELEASE_TAG")
        if tag is None or not guard._RELEASE_TAG.fullmatch(tag):  # noqa: SLF001 - 发布标签的写法只有这一处定义
            problems.append("LPCOA_RELEASE_TAG 要填现在部署着的发布标签（v 加 X.Y.Z）：升级命令靠它知道是从哪个版本升上来")
    if problems:
        raise guard.Refused(problems)


def write(parameters: Any, location: Location, changes: dict[str, str]) -> dict[str, str]:
    """把 ``changes`` 写进参数库，再整份读回。返回读回的全部输入；读回的与写的不一样就报错。"""
    for name, value in sorted(changes.items()):
        parameters.put(name, value)
    stored = read(parameters, location)
    wrong = sorted(name for name, value in changes.items() if stored.get(name) != value)
    if wrong:
        raise InputError("写进参数库之后读回来不一样：" + "、".join(wrong))
    return stored


# ---- 升级记录 ----------------------------------------------------------------------------

RECORD_NAME = "release"
#: 同一套环境同一时间只有一次 up 或 upgrade。
LOCK_NAME = "lock"
#: 人工放行过的只读核对：谁、什么时候、哪一步、理由、当时的差异。
OVERRIDES_NAME = "overrides"


def record_parameters(client: Any, location: Location) -> Boto3Parameters:
    return Boto3Parameters(client, location.record, allowed=lambda name: name in (RECORD_NAME, LOCK_NAME, OVERRIDES_NAME))


def _record_row(client: Any, location: Location, name: str) -> dict[str, Any] | None:
    wanted = f"{location.record}/{name}"
    for row in record_parameters(client, location).fetch():
        if row.get("Name") == wanted:
            try:
                found = json.loads(str(row.get("Value", "")))
            except ValueError as error:
                raise InputError(f"{wanted} 不是 JSON：{error}") from error
            return found if isinstance(found, dict) else {"items": found}
    return None


def acquire_lock(client: Any, location: Location, holder: dict[str, str], *, replace: bool = False) -> dict[str, Any] | None:
    """拿锁。拿到返回 ``None``；已经被拿着返回现在的持有者（没有改它）。``replace`` 是确认之后接手。"""
    value = json.dumps(holder, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    try:
        client.put_parameter(Name=f"{location.record}/{LOCK_NAME}", Value=value, Type="String", Overwrite=replace, Description=DESCRIPTION)
    except Exception as error:  # noqa: BLE001 - botocore 的错误类型只在执行时才导入
        details = getattr(error, "response", None)
        if not isinstance(details, dict) or (details.get("Error") or {}).get("Code") != "ParameterAlreadyExists":
            raise
        return _record_row(client, location, LOCK_NAME) or {}
    return None


def append_override(client: Any, location: Location, entry: dict[str, str], limit: int = 3900) -> None:
    """把一条人工放行记进部署记录（``…/deploy/record/overrides``）。放不下时缩短最早几条的"差异"，条目本身不丢。

    参数的上限按字节算（标准参数 4 KB），中文一个字三个字节：这里量的是 UTF-8 的字节数。
    """
    items = list((_record_row(client, location, OVERRIDES_NAME) or {}).get("items") or [])
    items.append({key: str(value).replace("{{", "{ {") for key, value in entry.items()})  # 参数库不收 {{

    def encoded() -> str:
        return json.dumps(items, ensure_ascii=False, separators=(",", ":"))

    def size() -> int:
        return len(encoded().encode("utf-8"))

    for item in items:
        if size() <= limit:
            break
        item["difference"] = str(item.get("difference", ""))[:120] + "…（全文在当时的工作目录里）"
    while size() > limit and any(item.get("difference") for item in items):
        next(item for item in items if item.get("difference"))["difference"] = ""
    record_parameters(client, location).put(OVERRIDES_NAME, encoded())


def release_lock(client: Any, location: Location, run_id: str) -> None:
    """放锁：只放自己的那一把。"""
    found = _record_row(client, location, LOCK_NAME)
    if found is not None and found.get("run_id") == run_id:
        client.delete_parameter(Name=f"{location.record}/{LOCK_NAME}")


def read_record(parameters: Any, location: Location) -> dict[str, str] | None:
    """升级记录，没有就是 ``None``。它不是部署输入：只有标签、提交、状态和时间。"""
    wanted = f"{location.record}/{RECORD_NAME}"
    for row in parameters.fetch():
        if row.get("Name") == wanted:
            if row.get("Type") != "String":
                raise InputError(f"{wanted} 的类型是 {row.get('Type')}，应当是 String")
            try:
                record = json.loads(str(row.get("Value", "")))
            except ValueError as error:
                raise InputError(f"{wanted} 不是 JSON：{error}") from error
            if not isinstance(record, dict):
                raise InputError(f"{wanted} 不是一条记录")
            return {str(key): str(value) for key, value in record.items()}
    return None


def write_record(parameters: Any, record: dict[str, str]) -> None:
    parameters.put(RECORD_NAME, json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
