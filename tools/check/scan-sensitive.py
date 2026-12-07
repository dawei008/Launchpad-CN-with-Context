#!/usr/bin/env python3
"""常设检查：仓库里不能有账号 ID、真实邮箱、公网 IP、没有人看过的主机名、密钥样字符串，也不能有冻结名单里只存哈希的值。

    tools/check/scan-sensitive.py                 # 扫整个仓库里 git 跟踪的文件
    tools/check/scan-sensitive.py coa launchpad   # 只扫这些路径
    tools/check/scan-sensitive.py --walk launchpad   # 扫磁盘上的目录（还没 git add 的树，提交前用）
    tools/check/scan-sensitive.py --staged        # 只扫这次提交暂存的内容（提交钩子用，见 hooks/pre-commit）
    tools/check/scan-sensitive.py --json out.json    # 另存一份机器可读的结果（不含值）
    tools/check/scan-sensitive.py --show-context     # 把命中行打到标准错误，值本身打码，供人工判断

路径按当前目录解析，扫的是当前目录所在的那个工作树（从别的工作树调用这份脚本也一样）。
--staged 读的是暂存区里的内容，不是磁盘上的文件：只暂存了一部分改动时，扫的就是要提交的那一部分。
它只看这次提交动到的文件，所以"同一个账号 ID 在别的文件里的出现"这种跨文件的判断要靠不带参数的整仓库扫描。
--walk 会扫到被忽略的构建产物（只跳过 node_modules、.venv、target 等目录），所以它用于提交前
检查一棵刚导出的树；跑过门禁的工作树里用不带 --walk 的形式，只扫 git 跟踪的文件。

判定：
  账号 ID   独立的 12 位数。占位数字（数字种类很少，或顺序数字）不算；其余的，
            只要出现在 ARN、ECR 地址、桶名或 "account" 字样旁边就算命中，并且同一个数
            在别处的每一次出现也都算。不在这些上下文里的 12 位数（时长、算术结果等）
            必须列在放行名单里，否则同样算命中——新出现的 12 位数要有人看过。
  邮箱      域名不是示例域名，也不在放行名单里。
  公网 IP   不是私有、保留、文档网段，不是惯用的示例地址，前面不是版本号字样。
  主机名    URL 里的主机和裸的主机名（最后一段是公网顶级域的）。保留的示例域名、测试里惯用的假公司不算；
            其余的要么在放行名单里（公共服务、标准和词汇表的站点、镜像站：按后缀放行，写 github.com 则
            api.github.com 也过），要么换成保留的示例域名。一套真实部署的域名不能放行，只能改掉。
  密钥      AWS 访问密钥、私钥块、各家令牌、带引号的长密钥值；带 EXAMPLE/FAKE 等字样的不算。
  资源标识  实例、VPC、子网、安全组、端点等的标识（i-0…、vpc-0…），以及 CloudFront、API Gateway、
            搜索域的主机名。随机段像示例的（字符种类很少或带顺序串）不算；其余要么列在放行名单里
            （测试里编的值），要么换掉。
            平台生成的资源名（Agent 运行时、网关、记忆库：<名字>-<10 位随机串>）也在这一类：后缀像随机生成的
            就算命中。测试里要写这种名字，后缀用一眼看得出是编的（AbCdEf1234、abc1234567）。
  已知真实值  加 --needles-from <目录或文件> 时：从那里的文档里取出账号 ID、公网 IP、资源标识、主机名，
            到被扫的文件里逐个找。用于拿一套环境自己的台账和手册做比对；任何命中都不能放行。
  冻结名单里的值  有些资源标识必须认得出、又不能写进仓库。操作者把它们的 sha256 写在自己的冻结名单里
            （platform/guard/README.md，hashed.sha256 一节）。被扫的文件里任何一个词——
            包括嵌在主机名、ARN 或带前后缀的名字里的那一截——只要 sha256 落在名单里就算命中。
            不能放行，只能改掉。名单读不了时不扫描，以 2 退出。--frozen-list 换一份仓库里的名单（测试用）。

放行名单 tools/check/sensitive-allowlist.tsv：每行 `类别<TAB>值或 sha256:<前 12 位><TAB>理由`。
只放公开的或本来就是假的值（公共角色邮箱、测试里的时长数字）；真实的账号 ID、密钥不能放行，只能改掉。

输出不含命中的值，只有类别、文件、次数和不可逆的短标签。退出码：0 没有命中；1 有命中；2 用法错误。
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import importlib.util
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sensitive_rules as R  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ALLOWLIST = os.path.join(HERE, "sensitive-allowlist.tsv")
# 冻结的名字：<这份脚本所在的检出>/platform/guard 读仓库里的名单和操作者自己的名单；只存哈希的值在后一份里。
GUARD_DIR = os.path.join(os.path.dirname(os.path.dirname(HERE)), "platform", "guard")
FROZEN_LIST = os.path.join(GUARD_DIR, "frozen-environments.json")


def frozen_digests(path: str) -> frozenset[str]:
    """冻结名单里只存哈希的值的 sha256。经 platform/guard/frozen_guard.py 读；读不了就抛 OSError / ValueError。"""
    source = os.path.join(GUARD_DIR, "frozen_guard.py")
    spec = importlib.util.spec_from_file_location("frozen_guard", source)
    if spec is None or spec.loader is None or not os.path.isfile(source):
        raise OSError(f"{source} 不在")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclass 按名字找自己的模块
    spec.loader.exec_module(module)
    from pathlib import Path
    return module.load(Path(path)).value_sha256


def load_allowlist(path: str) -> dict[str, set[str]]:
    allow: dict[str, set[str]] = collections.defaultdict(set)
    if not os.path.isfile(path):
        return allow
    for n, line in enumerate(open(path, encoding="utf-8"), 1):
        line = line.rstrip("\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 3 or not parts[2].strip():
            sys.exit(f"scan-sensitive: 放行名单第 {n} 行要有三列（类别、值、理由）")
        allow[parts[0].strip()].add(parts[1].strip())
    return allow


def allowed(allow: dict[str, set[str]], cat: str, value: str) -> bool:
    s = allow.get(cat, ())
    return value in s or ("sha256:" + hashlib.sha256(value.encode()).hexdigest()[:12]) in s


def tracked_files(root: str, paths: list[str]) -> list[str]:
    out = subprocess.run(["git", "-C", root, "ls-files", "-z", "--", *paths], capture_output=True, check=True).stdout
    return [p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]


def staged_files(root: str) -> list[str]:
    """这次提交暂存的文件（新增、改动、改名后的名字），不含删除的。"""
    out = subprocess.run(["git", "-C", root, "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR"],
                         capture_output=True, check=True).stdout
    return [p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]


def staged_text(root: str, rel: str) -> str | None:
    """暂存区里这个文件的内容；二进制、锁文件、非 UTF-8、读不出来（子模块等）返回 None。"""
    if not R.is_scanned_name(rel):
        return None
    out = subprocess.run(["git", "-C", root, "show", ":" + rel], capture_output=True)
    return R.decode_text(out.stdout) if out.returncode == 0 else None


def walked_files(root: str, dirs: list[str]) -> list[str]:
    res = []
    for d in dirs:
        for cur, sub, files in os.walk(os.path.join(root, d)):
            sub[:] = [x for x in sub if x not in R.SKIP_DIRS]
            for f in files:
                p = os.path.join(cur, f)
                if not os.path.islink(p):
                    res.append(os.path.relpath(p, root))
    return res


def mask(line: str, value: str) -> str:
    """命中行，值换成 sha256 的前 12 位（放行名单里可以直接用 sha256:<这 12 位>）。"""
    return line.replace(value, "‹sha256:" + hashlib.sha256(value.encode()).hexdigest()[:12] + "›").strip()[:240]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", help="仓库内的路径；不给就是整个仓库")
    ap.add_argument("--walk", action="append", default=[], metavar="DIR",
                    help="扫磁盘上的这个目录（含未跟踪的文件），可重复")
    ap.add_argument("--staged", action="store_true", help="只扫这次提交暂存的内容（读暂存区，不读磁盘）")
    ap.add_argument("--json", help="把结果写成 JSON（不含值）")
    ap.add_argument("--show-context", action="store_true", help="把命中行（值已打码）打到标准错误")
    ap.add_argument("--allowlist", default=ALLOWLIST)
    ap.add_argument("--needles-from", action="append", default=[], metavar="PATH",
                    help="从这些目录或文件的文档里取已知真实的值，逐个比对（可重复）")
    ap.add_argument("--frozen-list", default=FROZEN_LIST, metavar="JSON",
                    help="冻结名单（默认是这份脚本所在检出的 platform/guard/frozen-environments.json）")
    args = ap.parse_args()
    if args.staged and (args.paths or args.walk):
        print("scan-sensitive: --staged 扫的是暂存的内容，不能再给路径或 --walk", file=sys.stderr)
        return 2
    try:
        digests = frozen_digests(args.frozen_list)
    except (OSError, ValueError) as error:
        print(f"scan-sensitive: 冻结名单读不了（{error}），没法查只存哈希的值；没有扫描", file=sys.stderr)
        return 2

    # 扫的是"当前目录所在的那个工作树"，不是脚本所在的工作树：这样从别的工作树调用这份脚本，
    # 相对路径也按当前目录解析。当前目录不在 git 仓库里时才退回脚本所在的仓库。
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    root = top.stdout.strip() if top.returncode == 0 else subprocess.run(
        ["git", "-C", HERE, "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True).stdout.strip()

    def to_root_relative(p: str) -> str:
        rel = os.path.relpath(os.path.abspath(p), root)
        if rel.startswith(".."):
            sys.exit(f"scan-sensitive: {p} 不在仓库 {root} 里")
        return rel

    args.paths = [to_root_relative(p) for p in args.paths]
    args.walk = [to_root_relative(p) for p in args.walk]
    allow = load_allowlist(args.allowlist)
    if args.staged:
        files = sorted(set(staged_files(root)))
    else:
        files = sorted(set(walked_files(root, args.walk) if args.walk and not args.paths
                           else tracked_files(root, args.paths) + walked_files(root, args.walk)))

    texts: dict[str, str] = {}
    for rel in files:
        s = staged_text(root, rel) if args.staged else R.read_text(os.path.join(root, rel))
        if s is not None:
            texts[rel] = s

    # 第一遍：认出"按上下文是账号 ID"的数。
    ctx_accounts: set[str] = set()
    for s in texts.values():
        for m in R.RE_ACCT_CTX.finditer(s):
            v = next(g for g in m.groups() if g)
            if not R.looks_fake_account(v):
                ctx_accounts.add(v)

    # findings[类别][文件] = Counter(标签 → 次数)
    findings: dict[str, dict[str, collections.Counter]] = {
        k: collections.defaultdict(collections.Counter)
        for k in ("account-id", "number-12", "email", "public-ip", "host", "secret", "resource-id", "known-real", "frozen-digest")}
    needles = R.collect_needles(args.needles_from) if args.needles_from else {}
    frozen_values = R.frozen_digest_values(texts.values(), digests)   # 值只在内存里，不落盘、不打印
    context: list[str] = []

    def hit(cat: str, rel: str, value: str, label: str, s: str, pos: int) -> None:
        findings[cat][rel][label] += 1
        if args.show_context:
            a = s.rfind("\n", 0, pos) + 1
            b = s.find("\n", pos)
            context.append(f"[{cat}] {rel}: {mask(s[a:b if b != -1 else len(s)], value)}")

    for rel, s in texts.items():
        for m in R.RE_12.finditer(s):
            v = m.group(1)
            if R.looks_fake_account(v):
                continue
            if v in ctx_accounts:
                hit("account-id", rel, v, "#" + R.tag(v), s, m.start(1))       # 真实账号不能放行
            elif not R.number_is_not_account(v, s[max(0, m.start(1) - 40):m.start(1)]) \
                    and not allowed(allow, "number-12", v):
                hit("number-12", rel, v, "#" + R.tag(v), s, m.start(1))
        for m in R.RE_EMAIL.finditer(s):
            addr, dom = m.group(0), m.group(1)
            if R.looks_fake_email(addr, dom) or "://" in s[max(0, m.start() - 12):m.start()]:
                continue
            if not allowed(allow, "email", addr.lower()) and not allowed(allow, "email-domain", dom.lower()):
                hit("email", rel, addr, "@" + R.tag(dom.lower()), s, m.start())
        for m in R.RE_IP.finditer(s):
            v = m.group(1)
            if R.looks_fake_ip(v) or R.RE_VERSION_CTX.search(s[max(0, m.start() - 16):m.start()]):
                continue
            ls = s.rfind("\n", 0, m.start()) + 1
            le = s.find("\n", m.start())
            if R.ip_line_is_not_address(s[ls:le if le != -1 else len(s)][:400] + s[max(ls, m.start() - 200):m.start()]):
                continue
            if not allowed(allow, "public-ip", v):
                hit("public-ip", rel, v, "#" + R.tag(v), s, m.start(1))
        for pos, host in R.hosts(s, rel.lower().endswith(R.PROSE_EXT)):
            if not R.host_is_not_real(host) and not R.host_allowed(host, allow.get("host", ())):
                hit("host", rel, host, "host#" + R.tag(host), s, pos)
        for m in R.RE_RESOURCE_ID.finditer(s):
            v = m.group(1)
            if not R.looks_fake_resource(v) and not allowed(allow, "resource-id", v):
                hit("resource-id", rel, v, v.split("-")[0] + "#" + R.tag(v), s, m.start(1))
        for _ph, rx in R.SERVICE_HOST_PATTERNS:
            for m in rx.finditer(s):
                if not R.looks_fake_resource(m.group(1)) and not allowed(allow, "resource-id", m.group(1)):
                    hit("resource-id", rel, m.group(1), "host#" + R.tag(m.group(1)), s, m.start(1))
        for pos, v in R.generated_names(s):
            if not allowed(allow, "resource-id", v):
                hit("resource-id", rel, v, "name#" + R.tag(v), s, pos)
        for kind, values in needles.items():
            for v in values:
                pos = s.find(v)
                while pos != -1:
                    before = s[pos - 1] if pos else " "
                    after = s[pos + len(v)] if pos + len(v) < len(s) else " "
                    if not ((before.isdigit() or before == ".") or (after.isdigit())) or kind in ("resource-id", "service-host"):
                        hit("known-real", rel, v, kind + "#" + R.tag(v), s, pos)       # 不能放行
                    pos = s.find(v, pos + len(v))
        for v in frozen_values:
            for pos in R.occurrences(s, v):
                hit("frozen-digest", rel, v, "sha256#" + R.tag(v), s, pos)       # 不能放行
        for name, rx, fake in R.SECRET_PATTERNS:
            for m in rx.finditer(s):
                v = m.group(0)
                if R.secret_is_fake(name, v, s[max(0, m.start() - 14):m.start()], fake):
                    continue
                if not allowed(allow, "secret", v):
                    hit("secret", rel, v, name, s, m.start())

    names = {"account-id": "账号 ID", "number-12": "没看过的 12 位数", "email": "邮箱",
             "public-ip": "公网 IP", "host": "主机名", "secret": "密钥样字符串", "resource-id": "资源标识与主机名",
             "known-real": "已知真实值", "frozen-digest": "冻结名单里的值"}
    total = 0
    scope = "暂存的内容，" if args.staged else ""
    print(f"scan-sensitive：{scope}扫了 {len(texts)} 个文本文件（共 {len(files)} 个文件）；冻结名单里只存哈希的值 {len(digests)} 个")
    for cat, by_file in findings.items():
        n = sum(sum(c.values()) for c in by_file.values())
        total += n
        kinds = len({k for c in by_file.values() for k in c})
        print(f"  {names[cat]:12s} {len(by_file):4d} 个文件 {n:5d} 处" + (f"（{kinds} 种）" if n else ""))
        for rel in sorted(by_file)[:40]:
            print(f"      {rel}  " + "，".join(f"{k}×{v}" for k, v in sorted(by_file[rel].items())))
        if len(by_file) > 40:
            print(f"      …另有 {len(by_file) - 40} 个文件")
    if args.show_context:
        for line in context:
            print(line, file=sys.stderr)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump({"files_scanned": len(texts), "files_total": len(files),
                       "findings": {cat: {rel: dict(c) for rel, c in by_file.items()} for cat, by_file in findings.items()},
                       "total": total}, fh, ensure_ascii=False, indent=1, sort_keys=True)
    print(f"结果：{'通过，没有命中' if total == 0 else f'未通过，{total} 处命中'}")
    if total and args.staged and not args.show_context:
        print("看命中行（值已打码）：tools/check/scan-sensitive.py --staged --show-context。"
              "真实的值改掉；确认是假值的，按 tools/check/README.md 加进放行名单。")
    return 0 if total == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
