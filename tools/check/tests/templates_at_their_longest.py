"""What a template's text comes to when every name a deployment is given is as long as it may be.

A limit of an AWS API that a linter cannot see is one that depends on what a parameter holds: a bucket
name built from a prefix and an environment name fits with short names and is refused with long ones,
and the stack rolls back at that resource. The tests next to this file read every CloudFormation
template of the repository, and the templates the two CDK apps synthesize, with each name at the longest
value its own rule lets through. This module is what they share:

- ``Longest`` evaluates a template value (``Fn::Sub``, ``Fn::Join``, ``Fn::If``, ``Ref``) to the longest
  text it can be, or to None when the template does not decide it (a generated name, an imported value).
- ``deployments()`` asks the deploy tool's own checks which names it takes, and returns the longest.
- ``synthesized()`` synthesizes a CDK app for such a deployment. It needs the product's toolchain, so it
  runs only when ``SYNTHESIZE`` names the product: the whole gate does, in the sections that have installed
  it; without it the tests that read a synthesis are skipped and say so.

Nothing here calls AWS.
"""

from __future__ import annotations

import atexit
import functools
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass

import pytest
import yaml
from test_cloudformation_api_constraints import REPO, _Loader, templates

try:  # the parser of the standard library's regular expressions
    import re._parser as _regex_parser
except ImportError:  # Python 3.10 and earlier
    import sre_parse as _regex_parser

#: The variable that names the CDK apps to synthesize: ``coa``, ``launchpad`` or both, comma-separated.
SYNTHESIZE = "LPCOA_SYNTHESIZE"
#: The regions the deploy tool takes (``cn-…``), and a stand-in account id: twelve digits, as every account id.
REGIONS = ("cn-north-1", "cn-northwest-1")
ACCOUNT = "1" * 12
#: CloudFormation's own limit on a stack name (CreateStack, StackName).
STACK_NAME_LIMIT = 128
_UNBOUNDED = 1 << 16
_PLACEHOLDER = re.compile(r"\$\{(!?)([^}]+)\}")


def parse(text: str) -> dict:
    """YAML with CloudFormation's short tags (``!Ref``, ``!Sub``, …) as a mapping."""
    return yaml.load(text, Loader=_Loader)  # noqa: S506 - a SafeLoader subclass


def load(path: pathlib.Path) -> dict:
    """A template file as a mapping: YAML, or the JSON a synthesis writes."""
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else parse(text)


def width(pattern: str) -> int | None:
    """The length of the longest text ``pattern`` matches, or None when it has no upper bound."""
    longest = int(_regex_parser.parse(pattern).getwidth()[1])
    return None if longest >= _UNBOUNDED else longest


def longest_parameter(definition: dict) -> int | None:
    """How long a template parameter's value can be under its own rule; None when the rule sets no bound."""
    bounds = []
    if "AllowedValues" in definition:
        bounds.append(max(len(str(value)) for value in definition["AllowedValues"]))
    if "MaxLength" in definition:
        bounds.append(int(definition["MaxLength"]))
    if "AllowedPattern" in definition:
        bound = width(definition["AllowedPattern"])
        if bound is not None:
            bounds.append(bound)
    if definition.get("Type") == "Number" and "MaxValue" in definition:
        bounds.append(len(str(definition["MaxValue"])))
    return min(bounds) if bounds else None


class Longest:
    """One template, read with every parameter and pseudo parameter at its longest.

    ``free_text`` is the length taken for a parameter whose rule sets no bound (an address, a free name);
    None leaves a value that contains one undecided, which is right for a name and wrong for a size.
    """

    def __init__(self, template: dict, *, region: str = max(REGIONS, key=len), free_text: int | None = None) -> None:
        self.template = template
        self.resources: dict = template.get("Resources") or {}
        self.free: list[str] = []
        self.values: dict[str, str | None] = {
            "AWS::AccountId": ACCOUNT, "AWS::Region": region, "AWS::Partition": "aws-cn", "AWS::URLSuffix": "amazonaws.com.cn",
            "AWS::StackName": "s" * STACK_NAME_LIMIT, "AWS::NoValue": "",
        }  # fmt: skip
        for name, definition in (template.get("Parameters") or {}).items():
            bound = longest_parameter(definition)
            if bound is None:
                self.free.append(name)
                bound = free_text
            allowed = definition.get("AllowedValues")
            self.values[name] = max(map(str, allowed), key=len) if allowed else None if bound is None else "x" * bound

    def text(self, value: object) -> str | None:
        """``value`` as the longest text it can be; None when the template does not decide it."""
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return str(value)
        if not isinstance(value, dict) or len(value) != 1:
            return None
        function, argument = next(iter(value.items()))
        if function == "Ref":
            return self._named(argument)
        if function == "Fn::Sub":
            body, local = argument if isinstance(argument, list) else (argument, {})
            return self._substituted(body, local)
        if function == "Fn::Join":
            separator, parts = argument
            texts = [self.text(part) for part in parts] if isinstance(parts, list) else [None]
            return None if any(part is None for part in texts) else separator.join(texts)
        if function == "Fn::If":
            branches = [text for text in (self.text(branch) for branch in argument[1:]) if text is not None]
            return max(branches, key=len) if branches else None
        if function == "Fn::Base64":
            return self.text(argument)
        return None

    def _named(self, name: str) -> str | None:
        if name in self.values:
            return self.values[name]
        resource = self.resources.get(name)
        if resource is not None:  # Ref of a resource is its name, for the kinds named here
            given = _REF_IS_THE_NAME.get(resource.get("Type"))
            return self.text((resource.get("Properties") or {}).get(given)) if given else None
        return None

    def _substituted(self, body: str, local: dict) -> str | None:
        undecided = False

        def replace(match: re.Match[str]) -> str:
            nonlocal undecided
            if match[1]:  # ${!Literal} stays ${Literal}
                return "${" + match[2] + "}"
            text = self.text(local[match[2]]) if match[2] in local else self._named(match[2])
            if text is None:
                undecided = True
                return ""
            return text

        text = _PLACEHOLDER.sub(replace, body)
        return None if undecided else text


#: Kinds whose ``Ref`` is the physical name, and the property that gives it.
_REF_IS_THE_NAME = {"AWS::S3::Bucket": "BucketName", "AWS::IAM::Role": "RoleName", "AWS::IAM::InstanceProfile": "InstanceProfileName"}


def values_at(properties: object, path: str) -> list[tuple[str, object]]:
    """(where, value) for a dotted property path; ``Name[]`` steps into every item of a list."""
    found = [("", properties)]
    for step in path.split("."):
        key, many = (step[:-2], True) if step.endswith("[]") else (step, False)
        following = []
        for where, value in found:
            if not isinstance(value, dict) or key not in value:
                continue
            inner = value[key]
            here = f"{where}.{key}" if where else key
            if many:
                following += [(f"{here}[{index}]", item) for index, item in enumerate(inner if isinstance(inner, list) else [])]
            else:
                following.append((here, inner))
        found = following
    return found


# ---- the longest names the deploy tool takes -----------------------------------------------------------------


@dataclass(frozen=True)
class Deployment:
    """The names of one deployment: the data service's prefix and environment name, the console's environment
    name, the service identity, and the region."""

    region: str
    prefix: str
    env: str
    console: str
    identity: str

    @property
    def id(self) -> str:
        return f"{self.region}/prefix{len(self.prefix)}/env{len(self.env)}/console{len(self.console)}/identity{len(self.identity)}"


def name_of(length: int, first: str = "n") -> str:
    """A name of ``length`` characters the tools take: a letter, then digits."""
    return (first + "234567890" * 4)[:length]


def _deploy_tool():
    sys.path.insert(0, str(REPO / "integration" / "deploy"))
    try:
        from lpcoa_deploy import upinput
        from lpcoa_preflight import guard
    finally:
        sys.path.pop(0)
    return upinput, guard


def seed(deployment: Deployment) -> dict[str, str]:
    """The variables the deploy tool derives for ``deployment`` before it calls anything."""
    upinput, _ = _deploy_tool()
    given = {
        "SCL_PREFIX": deployment.prefix, "LPCOA_COA_ENV": deployment.env, "LPCOA_REGION": deployment.region,
        "LPCOA_LAUNCHPAD_ENV": deployment.console, "LPCOA_IDENTITY_NAME": deployment.identity,
    }  # fmt: skip
    return upinput.seed(upinput.Settings(given=given, up={}), repo=REPO, tag=None, commit=None, account=ACCOUNT)


def refusals(deployment: Deployment) -> list[str]:
    """Why the deploy tool's static checks refuse ``deployment``; empty when they take it."""
    _, guard = _deploy_tool()
    return guard.static_problems(seed(deployment))


@functools.lru_cache(maxsize=None)
def deployments() -> tuple[Deployment, ...]:
    """The longest deployments the deploy tool takes, per region.

    The prefix and the environment name limit each other, so there is no single longest pair. A name gets
    longer with each of them, so among the pairs that are taken it is longest at one of two: the longest
    prefix with the longest environment name that prefix leaves, or the other way round. With each pair go
    the longest console environment name and the longest service identity the pair leaves room for.
    """
    lengths = range(1, 25)

    def taken(**names: int) -> bool:
        return not refusals(Deployment(region, name_of(names.get("prefix", 2), "p"), name_of(names.get("env", 1), "e"),
                                       name_of(names.get("console", 1), "c"), name_of(names.get("identity", 2), "i")))  # fmt: skip

    found = []
    for region in REGIONS:
        console = max(length for length in lengths if taken(console=length))
        pairs = [(prefix, env) for prefix in lengths for env in lengths if taken(prefix=prefix, env=env)]
        ends = {max(pairs, key=lambda pair: (pair[1], pair[0])), max(pairs)}
        for prefix, env in sorted(ends):
            identity = max(length for length in lengths if taken(prefix=prefix, env=env, identity=length))
            found.append(Deployment(region, name_of(prefix, "p"), name_of(env, "e"), name_of(console, "c"), name_of(identity, "i")))
    return tuple(found)


# ---- the templates of the CDK apps ---------------------------------------------------------------------------

#: The addresses the addresses stack hands the data service: documentation ranges, as its own synthesis gate uses.
_ADDRESSES = ("entry_eip_allocation_id=eipalloc-0123456789abcdef0", "entry_ip_address=203.0.113.10", "launchpad_origin=https://203.0.113.20:8443")
_NO_CREDENTIALS = ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_ROLE_ARN",
                   "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI")  # fmt: skip


def asked(product: str) -> bool:
    return product in {name.strip() for name in os.environ.get(SYNTHESIZE, "").split(",")}


def _environment() -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if name not in _NO_CREDENTIALS}
    env.update(AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull)
    return env


def _run(argv: list[str], *, cwd: pathlib.Path, env: dict[str, str]) -> None:
    done = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True)
    if done.returncode != 0:
        pytest.fail(f"{' '.join(argv[:4])} … exited {done.returncode} in {cwd.relative_to(REPO)}:\n{(done.stdout + done.stderr)[-3000:]}")


@functools.lru_cache(maxsize=None)
def _synthesized(product: str, region: str, names: tuple[str, ...]) -> dict[str, dict]:
    scratch = pathlib.Path(tempfile.mkdtemp(prefix="lpcoa-longest-"))  # the output, and the log the script writes next to it
    atexit.register(shutil.rmtree, scratch, ignore_errors=True)  # a failed synthesis leaves them behind
    out = scratch / "out"
    env = _environment()
    if product == "coa":
        upinput, _ = _deploy_tool()
        deployment = Deployment(region, *names)
        values = seed(deployment) | {"LPCOA_SERVICE_PRINCIPAL": "00000000-0000-4000-8000-000000000000"}
        context = [f"resource_prefix={deployment.prefix}", f"env={deployment.env}", "query_trace_history=true",
                   f"mcp_service_identities={upinput.service_identities(values)}", *_ADDRESSES]  # fmt: skip
        coa = REPO / "coa"
        # esbuild is in the infra package's own bin directory when only that package's dependencies are installed
        env["PATH"] = f"{coa / 'infra' / 'node_modules' / '.bin'}{os.pathsep}{env.get('PATH', '')}"
        env.setdefault("MISE_TRUSTED_CONFIG_PATHS", str(coa))
        _run(["mise", "exec", "--", "./scripts/cn-synth.sh", "-o", str(out), region, *context], cwd=coa, env=env)
    else:
        (console,) = names
        env.update(CDK_DEFAULT_ACCOUNT=ACCOUNT, CDK_DEFAULT_REGION=region, CDK_OUTDIR=str(out), CDK_CONTEXT_JSON=json.dumps({"env_name": console}))
        env.pop("VIRTUAL_ENV", None)
        _run(["uv", "run", "--frozen", "python", "app.py"], cwd=REPO / "launchpad" / "infra", env=env)
    found = {path.name.removesuffix(".template.json"): load(path) for path in sorted(out.glob("*.template.json"))}
    shutil.rmtree(scratch, ignore_errors=True)  # the assets of one synthesis are about half a gigabyte
    return found


def synthesized(product: str, deployment: Deployment) -> dict[str, dict]:
    """The templates the CDK app of ``product`` (``coa`` or ``launchpad``) synthesizes for ``deployment``, by stack name.

    Skips the calling test unless ``SYNTHESIZE`` names the product. The data service's app is synthesized by
    its own script (``coa/scripts/cn-synth.sh``: no credentials, the region's partition checked) with the
    context the deploy tool gives it; the console's by its ``app.py``, which reads only the console's
    environment name.
    """
    if not asked(product):
        pytest.skip(f"{SYNTHESIZE} does not name {product}: the whole gate reads its synthesis, in the section that installs its toolchain")
    names = (deployment.prefix, deployment.env, deployment.console, deployment.identity) if product == "coa" else (deployment.console,)
    return _synthesized(product, deployment.region, names)
