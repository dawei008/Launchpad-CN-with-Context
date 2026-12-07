"""What a CloudFormation template says once its functions are resolved — the part of that
scripts/host_stack_update.py needs to compare an inline role policy a template is about
to make with one that is already on the role.

`load` reads a template (YAML with the short `!Ref` / `!Sub` forms, or JSON); `Scope` holds
what the functions resolve against (the stack's parameter values, the pseudo parameters,
the conditions, the physical ids of the stack's resources); `resolve` gives a property's
value. Only the functions a policy of these templates uses are known — Ref, Fn::Sub,
Fn::Join, Fn::Select, Fn::Split, Fn::If and the condition functions. Anything else raises
`Unresolved`: the caller then says it cannot tell, it never guesses.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import yaml


class Unresolved(Exception):  # noqa: N818
    """The value depends on something this module does not resolve."""


class _Loader(yaml.SafeLoader):
    pass


def _short_form(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> dict:
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
        if suffix == "GetAtt":
            value = str(value).split(".", 1)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    elif isinstance(node, yaml.MappingNode):
        value = loader.construct_mapping(node, deep=True)
    else:
        raise yaml.constructor.ConstructorError(None, None, f"!{suffix} on an unknown node")
    return {suffix if suffix in ("Ref", "Condition") else f"Fn::{suffix}": value}


_Loader.add_multi_constructor("!", _short_form)


def load(text: str | dict) -> dict:
    """A template as a mapping. `text` is the file's text, or what `get_template` returned
    (a mapping already when the stack's template is JSON)."""
    if isinstance(text, dict):
        return json.loads(json.dumps(text))
    return yaml.load(text, Loader=_Loader)  # noqa: S506 - a SafeLoader subclass


_NO_VALUE = object()
_TOKEN = re.compile(r"\$\{([^}]+)\}")


@dataclass
class Scope:
    template: dict
    #: the value every parameter has in the update (a string, as CloudFormation holds it)
    parameters: dict[str, str]
    #: AWS::Region, AWS::AccountId, AWS::Partition, AWS::StackName, AWS::StackId
    pseudo: dict[str, str]
    #: logical id → physical id, for the resources the stack has now
    resources: dict[str, str] = field(default_factory=dict)

    def ref(self, name: str) -> Any:
        if name == "AWS::NoValue":
            return _NO_VALUE
        if name in self.pseudo:
            return self.pseudo[name]
        declared = (self.template.get("Parameters") or {}).get(name)
        if declared is not None:
            if name not in self.parameters:
                raise Unresolved(f"parameter {name} has no value")
            value = self.parameters[name]
            kind = str(declared.get("Type", "String"))
            if kind == "CommaDelimitedList" or kind.startswith("List<"):
                return [part.strip() for part in value.split(",")] if value else []
            return value
        if name in self.resources:
            return self.resources[name]
        if name in (self.template.get("Resources") or {}):
            raise Unresolved(f"resource {name} does not exist yet")
        raise Unresolved(f"Ref {name} is not a parameter, a pseudo parameter or a resource")

    def condition(self, name: str) -> bool:
        conditions = self.template.get("Conditions") or {}
        if name not in conditions:
            raise Unresolved(f"condition {name} is not declared")
        return bool(resolve(conditions[name], self))


def _sub(text: str, variables: dict, scope: Scope) -> str:
    def value(match: re.Match[str]) -> str:
        token = match.group(1)
        if token.startswith("!"):
            return "${" + token[1:] + "}"
        if token in variables:
            found = resolve(variables[token], scope)
        elif "." in token:
            raise Unresolved(f"${{{token}}} is an attribute of a resource")
        else:
            found = scope.ref(token)
        if not isinstance(found, str):
            raise Unresolved(f"${{{token}}} is not a string")
        return found

    return _TOKEN.sub(value, text)


def resolve(node: Any, scope: Scope) -> Any:
    """`node` with every function resolved; AWS::NoValue members are dropped."""
    if isinstance(node, list):
        return [value for value in (resolve(item, scope) for item in node)
                if value is not _NO_VALUE]
    if not isinstance(node, dict):
        return node
    if len(node) == 1:
        (key, value), = node.items()
        if key == "Ref":
            return scope.ref(str(value))
        if key == "Condition":
            return scope.condition(str(value))
        if key == "Fn::Sub":
            text, variables = value if isinstance(value, list) else (value, {})
            return _sub(str(text), dict(variables or {}), scope)
        if key == "Fn::Join":
            separator, items = value
            return str(separator).join(str(item) for item in resolve(items, scope))
        if key == "Fn::Split":
            separator, text = value
            return str(resolve(text, scope)).split(str(separator))
        if key == "Fn::Select":
            index, items = value
            return resolve(items, scope)[int(resolve(index, scope))]
        if key == "Fn::If":
            name, when_true, when_false = value
            return resolve(when_true if scope.condition(str(name)) else when_false, scope)
        if key == "Fn::Equals":
            left, right = (resolve(item, scope) for item in value)
            return str(left) == str(right)
        if key == "Fn::Not":
            return not resolve(value[0], scope)
        if key == "Fn::And":
            return all(resolve(item, scope) for item in value)
        if key == "Fn::Or":
            return any(resolve(item, scope) for item in value)
        if key.startswith("Fn::"):
            raise Unresolved(f"{key} is not resolved by this script")
    return {key: value for key, value in ((k, resolve(v, scope)) for k, v in node.items())
            if value is not _NO_VALUE}


def pseudo_parameters(stack: dict) -> dict[str, str]:
    """The pseudo parameters of a stack, read from its id (an ARN names all of them)."""
    _, partition, _, region, account, _ = stack["StackId"].split(":", 5)
    return {
        "AWS::Partition": partition, "AWS::Region": region, "AWS::AccountId": account,
        "AWS::StackName": stack["StackName"], "AWS::StackId": stack["StackId"],
    }
