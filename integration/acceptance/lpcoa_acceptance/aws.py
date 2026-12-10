"""驱动自己发的 AWS 调用：读控制台管理员的密码参数，调身份源的管理函数，读它存下的临时密码。

经网关的那几步（六个工具、切断开关、限额）不在这里，是接线工具发的。
读到的密码只交给调用方，不打印、不落盘；函数的报错文字里只有动作名和原因。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


class AwsError(Exception):
    """云上的调用没有按预期作答。"""


# 管理函数里只读的动作：没有拿到应答时再问一次无害。
_READS = frozenset({"get-user"})


@dataclass
class Directory:
    """身份源的管理函数 ``<前缀>-<环境>-idp-init``，和它存临时密码的地方。"""

    lambda_: Any
    secrets: Any
    function: str
    user_secret_prefix: str  # <前缀>-<环境>-idp/users/
    initial_admin_secret: str  # <前缀>-<环境>-idp/initial-admin-password
    #: "申请"那个函数 ``<前缀>-<环境>-idp-applications``：控制台主机能调的窄函数，这里只让它做一次定时做的检查
    applications_function: str = ""

    def _invoke(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = payload.get("action")
        # 只有只读的动作再发一次：应答没回来时分不清函数改没改（1.0.9 见过函数 4 秒做完、调用等满 300 秒）。
        attempts = 2 if action in _READS else 1
        for attempt in range(1, attempts + 1):
            try:
                answer = self.lambda_.invoke(FunctionName=self.function, Payload=json.dumps(payload).encode("utf-8"))
                body = answer["Payload"].read()
                break
            except Exception as error:  # noqa: BLE001 - 客户端的任何报错都是“没有拿到应答”
                if attempt < attempts:
                    continue
                done = "这是只读的动作，问了两次" if action in _READS else "函数可能已经做完"
                raise AwsError(
                    f"{self.function} {action}：没有拿到应答（{type(error).__name__}）。{done}，"
                    f"先看它的日志（CloudWatch 日志组 /aws/lambda/{self.function}）再决定要不要重跑"
                ) from error
        try:
            result = json.loads(body)
        except ValueError:
            result = None
        if answer.get("FunctionError") or not isinstance(result, dict):
            shown = body[:300].decode("utf-8", "replace") if isinstance(body, bytes) else str(body)[:300]
            raise AwsError(f"{self.function} 没有做成 {payload.get('action')}：{shown}")
        return result

    def add_user(self, email: str) -> str:
        """开户（已有就重发临时密码；上一轮把它停用了就再启用），返回临时密码。账号不进任何组。

        身份源开户要登录名（不是邮箱）加可选邮箱；登录名取邮箱 @ 之前的部分，这一轮的名字本来就符合它的规则。
        重发密码不启用账号：回答里 ``"enabled": false`` 说明它还是停用的，这里明确地用 ``enable-user`` 启用。
        （回答里没有这一项的身份源函数在 ``add-user`` 里已经启用了账号，不用再启用。）
        """
        username = email.split("@", 1)[0]
        result = self._invoke(
            {"action": "add-user", "username": username, "email": email, "groups": [], "resetPassword": True}
        )
        if result.get("enabled") is False:
            self._invoke({"action": "enable-user", "username": username})
        stored = str(result.get("passwordSecretName") or "")
        if not stored.startswith(self.user_secret_prefix):
            raise AwsError(
                f"{self.function} 把临时密码存在了 {stored!r}，不在 {self.user_secret_prefix}… 之下：不是这套环境的身份源"
            )
        return self.secret(stored)

    def disable_user(self, email: str) -> dict[str, Any]:
        return self._invoke({"action": "disable-user", "email": email})

    def get_user(self, email: str) -> dict[str, Any]:
        return self._invoke({"action": "get-user", "email": email})

    def delete_user(self, email: str) -> dict[str, Any]:
        return self._invoke({"action": "delete-user", "email": email})

    # 一条申请在身份源里是个没有邮箱的账号：按登录名找它、删它

    def get_account(self, login: str) -> dict[str, Any]:
        return self._invoke({"action": "get-user", "username": login})

    def delete_account(self, login: str) -> dict[str, Any]:
        return self._invoke({"action": "delete-user", "username": login})

    def check_applications(self) -> dict[str, Any]:
        """让"申请"那个函数做一次它定时做的检查（按规矩开合申请页；不动任何账号），返回它的答复。"""
        answer = self.lambda_.invoke(FunctionName=self.applications_function, Payload=json.dumps({"action": "check-applications"}).encode("utf-8"))
        body = answer["Payload"].read()
        try:
            result = json.loads(body)
        except ValueError:
            result = None
        if answer.get("FunctionError") or not isinstance(result, dict):
            shown = body[:300].decode("utf-8", "replace") if isinstance(body, bytes) else str(body)[:300]
            raise AwsError(f"{self.applications_function} 没有做成 check-applications：{shown}")
        return result

    def secret(self, name: str) -> str:
        return str(self.secrets.get_secret_value(SecretId=name)["SecretString"])

    def initial_admin_password(self) -> str:
        return self.secret(self.initial_admin_secret)


def parameter_value(ssm: Any, name: str) -> str:
    """一个 SecureString 参数的值（控制台内置管理员的密码）。"""
    return str(ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"])


def parameter_version(ssm: Any, name: str) -> int | None:
    """一个参数现在的版本号（只读元数据，不读值）。参数不在返回 ``None``。"""
    rows = ssm.describe_parameters(ParameterFilters=[{"Key": "Name", "Option": "Equals", "Values": [name]}]).get("Parameters") or []
    version = rows[0].get("Version") if rows else None
    return int(version) if version is not None else None
