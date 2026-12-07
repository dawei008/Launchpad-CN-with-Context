"""敏感串的识别规则：账号 ID、邮箱、公网 IP、密钥样字符串。

用这套规则的是 tools/check/scan-sensitive.py：常设检查，任何命中都算失败。

约束：这个文件和它的调用方都不写任何真实的账号 ID、IP、邮箱。真实值靠规则识别
（出现在 ARN、ECR 地址、桶名或 "account" 字样旁边，并且不像占位数字的 12 位数），
报告里只给不可逆的短标签。
"""
from __future__ import annotations

import hashlib
import re

# ───────────────────────────── 账号 ID ─────────────────────────────
# 独立的 12 位数：前后不是数字、字母、下划线、小数点。
RE_12 = re.compile(r"(?<![0-9A-Za-z_.])([0-9]{12})(?![0-9A-Za-z_])")
# 这些上下文里的 12 位数按账号 ID 认。
RE_ACCT_CTX = re.compile(
    r"arn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:([0-9]{12})(?![0-9])"      # ARN 的账号段
    r"|(?<![0-9])([0-9]{12})\.dkr\.ecr\."                              # ECR 地址
    r"|[a-z]-([0-9]{12})(?:-[a-z]|\b)"                                 # 桶名等 name-<账号>-region
    r"|(?i:account)[^0-9\n]{0,24}?(?<![0-9])([0-9]{12})(?![0-9])"     # "account … 123…"
)
# 一眼看得出是占位的顺序数字（AWS 文档和测试里惯用的）。
SEQUENCES = {"123456789012", "012345678901", "210987654321", "098765432109", "123412341234",
             "987654321098", "109876543210", "123456789123", "123123123123"}


def looks_fake_account(v: str) -> bool:
    """占位数字：用到的数字种类很少（111122223333、100000000001 之类）或是顺序数字。"""
    return len(set(v)) <= 4 or v in SEQUENCES


# 形如 YYYYMMDDhhmm 的分钟级时间戳，或 YYYYMMDD 加四位序号。
RE_STAMP_12 = re.compile(r"^20[0-9]{2}(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])[0-9]{4}$")
# UUID 的最后一段（前面是 xxxx-）。
RE_UUID_TAIL_CTX = re.compile(r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-$")


# 键名说明它是时长、大小、时间的数值字段（"durationNano": 123…）。
RE_MEASURE_KEY_CTX = re.compile(r"(?i)(nano|duration|elapsed|latency|bytes|size|timestamp|epoch|millis|micros)\w*[\"']?\s*[:=]\s*$")


def number_is_not_account(v: str, before: str) -> bool:
    """按形状或上下文就能排除的 12 位数：时间戳、UUID 的尾段、时长字段的值。before 是它前面的几十个字符。"""
    return bool(RE_STAMP_12.match(v)) or bool(RE_UUID_TAIL_CTX.search(before)) or bool(RE_MEASURE_KEY_CTX.search(before))


def tag(v: str) -> str:
    """不可逆的短标签，用来在报告里区分"哪一个"而不写出值。"""
    return hashlib.sha256(v.encode()).hexdigest()[:6]


# ───────────────────────────── 公网 IP ─────────────────────────────
OCTET = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
RE_IP = re.compile(rf"(?<![0-9A-Za-z.])({OCTET}\.{OCTET}\.{OCTET}\.{OCTET})(?![0-9.]*[0-9A-Za-z])")
RE_NON_PUBLIC = re.compile(
    r"^(10\.|127\.|0\.|169\.254\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.|192\.0\.[02]\.|198\.51\.100\."
    r"|203\.0\.113\.|198\.1[89]\.|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.|2(2[4-9]|[3-5][0-9])\.)")
# 公共 DNS、文档里惯用的示例地址。
FAKE_IPS = {"1.2.3.4", "4.3.2.1", "8.8.8.8", "8.8.4.4", "1.1.1.1", "1.0.0.1", "93.184.216.34", "93.184.215.14",
            "5.6.7.8", "9.9.9.9", "1.2.3.5", "2.3.4.5", "11.22.33.44"}
# 前面紧跟这些的四段数字是版本号，不是地址。
RE_VERSION_CTX = re.compile(r"(?i)(version|ver|v|release|chrome|firefox|safari|edg|engine|==|>=|<=|~=)\W{0,2}$")
# X.509 的标准对象标识符（2.5.4.x 属性、2.5.29.x 扩展），形状像地址。
RE_OID = re.compile(r"^2\.5\.(4|29)\.\d+$")


def looks_fake_ip(v: str) -> bool:
    """不是要保护的地址：私有/保留/文档网段、惯用示例、四段都是一位数（版本号、章节号）、标准 OID。"""
    parts = v.split(".")
    return bool(RE_NON_PUBLIC.match(v)) or v in FAKE_IPS or len(set(parts)) == 1 \
        or all(len(x) == 1 for x in parts) or bool(RE_OID.match(v))


def ip_line_is_not_address(line: str) -> bool:
    """SVG 路径数据里的小数串会被认成地址。"""
    return "<path" in line or ' d="M' in line or " d='M" in line


# ───────────────────────────── 邮箱 ─────────────────────────────
# 本地部分要以字母或数字开头：补丁里的 `+@router.get`、`-@app.post` 是装饰器，不是邮箱。
RE_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+/@-])[A-Za-z0-9][A-Za-z0-9._%+-]*@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})(?![A-Za-z0-9-])")
# 示例域名：保留域名（RFC 2606/6761）和测试里惯用的假公司。
FAKE_EMAIL_DOMAIN = re.compile(
    r"(^|\.)(example\.(com|org|net|invalid|cn|co\.uk)|example|invalid|test|localhost|local|internal)$"
    r"|^[a-z]\.(com|org|net|cn)$|(^|\.)(contoso|fabrikam|yourcompany|yourdomain)\.com$"
    r"|-corp\.com$|(^|\.)(corp|company|co|acme|acme-corp|domain|email|foo|bar|mycompany|anycompany|x|y|a|b|c|org|"
    r"partner|other|evil|attacker|test|testing|sample|demo|nowhere|nobody|fake|dummy)\.(com|org|net|io|cn|co)$"
    r"|^(x\.cn|partner\.io)$"
    r"|\.(tsx?|jsx?|py|json|ya?ml|md|png|svg|html|css|txt|toml|lock|sh|entrypoint)$")   # foo@Bar.tsx 不是邮箱
# 厂商的公开域名：只在公开文件里以角色地址出现时可以列进放行名单，这里不整体放行。
# 测试里用来验证"拦截个人邮箱域名"的输入，不是某个人的邮箱。
RE_BLOCKLIST_PROBE = re.compile(r"^(someone|user|test|foo|alice|bob)@(gmail\.com|mail\.qq\.com|qq\.com|163\.com|outlook\.com|hotmail\.com|yahoo\.com)$")
# 邮箱样但不是邮箱：git@host、ssh 地址、包名@版本。
NOT_EMAIL_LOCAL = {"git", "ssh", "hg"}


def looks_fake_email(addr: str, domain: str) -> bool:
    return bool(FAKE_EMAIL_DOMAIN.search(domain.lower())) or bool(RE_BLOCKLIST_PROBE.match(addr.lower())) \
        or addr.split("@", 1)[0].lower() in NOT_EMAIL_LOCAL


# ───────────────────────────── 主机名 ─────────────────────────────
# 一个真实部署的域名不该进仓库：公告里一句“访问域名将调整为 …”、测试里随手抄的一个链接，都是它。
# 认三种写法：URL 里的主机；带确定的顶级域的裸主机名（console.acme.com）；带“同时是普通单词的顶级域”
# （.top、.io、.app、.dev …）的裸主机名只在文档（Markdown、纯文本）的引号或反引号里、至少三段时认——代码里的
# rect.top、self.app 和文案的键 "v2.nav.online" 不是主机名。
# 只认最后一段是公网顶级域的：拼到一半的名字（<id>.execute-api.{region}…）和内网的单词（http://backend）不是。
_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_TLD_SURE = r"com|net|org|cn|edu|gov|xyz|uk|de|jp|hk|tw|sg|eu|fr|ru|au|kr|gr"
_TLD_ALSO_A_WORD = (r"top|io|ai|co|info|app|dev|cloud|tech|site|online|club|vip|work|fun|icu|shop|store|live|pro|ltd|link|me|tv|us|ca|cc"
                    r"|aws|design|sh|rs|biz|art|blog|wang|ren|asia|mobi|gg|to|ly|im|so|ws")
RE_URL_HOST = re.compile(
    rf"(?i)\b(?:https?|wss?|ftp|ssh|git|ldaps?|postgres(?:ql)?|mysql|redis|amqps?)://(?:[^\s/@\"'<>`]*@)?"
    rf"((?:{_LABEL}\.)+(?:{_TLD_SURE}|{_TLD_ALSO_A_WORD}))(?![a-z0-9-]|\.[a-z0-9{{$<%])")
RE_BARE_HOST = re.compile(rf"(?<![\w@/.%:=$^-])((?:{_LABEL}\.)+(?:{_TLD_SURE}))(?![\w-]|\.[a-z0-9{{$<%]|\()")
RE_QUOTED_HOST = re.compile(rf"(?<=[\"'`])((?:{_LABEL}\.){{2,}}(?:{_TLD_ALSO_A_WORD}))(?=[\"'`/:?#])")
PROSE_EXT = (".md", ".txt", ".rst")
# 保留的名字（RFC 2606 / 6761）、测试里惯用的假公司、明摆着编的短名字。
RE_HOST_NOT_REAL = re.compile(
    r"(^|\.)example\.(com|org|net|edu|co\.uk)$"
    r"|^[a-z0-9]{1,2}\.(com|org|net|cn|io|co)$"
    r"|(^|\.)(contoso|fabrikam|yourcompany|yourdomain|mycompany|anycompany)\.com$"
    r"|(^|\.)(corp|company|acme|domain|foo|bar|other|evil|attacker|legit|test|testing|sample|demo|nowhere|fake|dummy|ex)"
    r"\.(com|org|net|io|cn|co|info)$")
# 源码里看着像主机名的写法：Java 包名和 VPC 端点的服务名（com.amazon.…、cn.com.amazonaws.<区域>.<服务>）。
RE_NOT_A_HOST = re.compile(r"^(?:cn\.)?(com|org|net|io|software|javax?)\.")


def hosts(text: str, prose: bool = False):
    """(位置, 主机名)，小写。保留的顶级域（.example、.test、.invalid、.local …）不在认的范围里。

    ``prose``：这份文件是给人读的文档，引号里带普通单词顶级域的主机名也认。
    """
    for match in RE_URL_HOST.finditer(text):
        yield match.start(1), match.group(1).lower()
    for pattern in (RE_BARE_HOST, RE_QUOTED_HOST) if prose else (RE_BARE_HOST,):
        for match in pattern.finditer(text):
            if text[max(0, match.start(1) - 3):match.start(1)].endswith("://"):
                continue                       # 已经按 URL 算过
            yield match.start(1), match.group(1).lower()


def host_is_not_real(host: str) -> bool:
    return bool(RE_HOST_NOT_REAL.search(host)) or bool(RE_NOT_A_HOST.search(host))


def host_allowed(host: str, allowed: "set[str] | frozenset[str]") -> bool:
    """放行名单按后缀放行：名单里有 github.com，api.github.com 也过。"""
    parts = host.split(".")
    return any(".".join(parts[i:]) in allowed for i in range(len(parts)))


# ───────────────────────────── 密钥样字符串 ─────────────────────────────
# (名字, 模式, 判为假的模式或 None)
SECRET_PATTERNS = [
    ("AWS 访问密钥", re.compile(r"(?<![A-Z0-9])A[KS]IA[0-9A-Z]{16}(?![A-Z0-9])"),
     re.compile(r"EXAMPLE|FAKE|TEST|ABCDEFGHIJKLMNOP|0000|1234567890|XXXX")),
    # 紧跟着就是 END 的是测试里的假块（几个字符的内容），不算。
    ("私钥块", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?![\s\S]{0,80}?-----END)"), None),
    ("sk- 形密钥", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}"),
     re.compile(r"LEAKED|SECRET|abcd1234|0123456789|example|test|fake|x{6,}|dummy|placeholder|redact", re.I)),
    ("GitHub 令牌", re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"), None),
    ("JWT", re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}"), None),
    ("Bedrock API 密钥", re.compile(r"\b(?:ABSK[A-Za-z0-9+/=]{20,}|bedrock-api-key-[A-Za-z0-9+/=]{20,})"), None),
    ("Slack 令牌", re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{10,}"), None),
    ("Google API 密钥", re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}"), None),
    ("带引号的长密钥值",
     re.compile(r"(?i)(?:api[_-]?key|secret|token|password|passwd)[\"']?\s*[:=]\s*[\"']([A-Za-z0-9+/_=-]{32,})[\"']"),
     re.compile(r"SECRET|LEAKED|minted-for|example|test|fake|0123456789|x{8,}|dummy|placeholder|redact|a{8,}|0{8,}", re.I)),
]

# 名字里带 token 但不是凭据的：分页游标、幂等键。
RE_NOT_CREDENTIAL_KEY = re.compile(r"(?i)(next|client|page|continuation|idempotency|pagination)[_-]?$")


def secret_is_fake(name: str, value: str, before: str, fake: "re.Pattern[str] | None") -> bool:
    """value 是整个命中串，before 是它前面的十来个字符。"""
    if fake is not None and fake.search(value):
        return True
    if name == "带引号的长密钥值":
        if RE_NOT_CREDENTIAL_KEY.search(before):
            return True
        inner = re.search(r"[\"']([A-Za-z0-9+/_=-]{32,})[\"']$", value)
        if inner and inner.group(1).startswith("/"):        # 是路径，不是密钥
            return True
    return False


# ───────────────────── 资源标识与服务主机名（真实环境的具体资源）───────────────────
RE_RESOURCE_ID = re.compile(r"\b((?:i|eipalloc|vpc|subnet|sg|igw|rtb|eni|vol|ami|vpce|nat|fs)-0[0-9a-f]{16})\b")
# (文档里的占位符, 模式；第 1 组是随机的那一段)
SERVICE_HOST_PATTERNS = [
    ("<DISTRIBUTION>.cloudfront.net", re.compile(r"\b(d[a-z0-9]{12,14})\.cloudfront\.net\b")),
    ("<API_ID>.execute-api", re.compile(r"\b([a-z0-9]{10})\.execute-api(?=\.)")),
    ("<DOMAIN_ENDPOINT>.es", re.compile(r"\b((?:search|vpc)-[a-z0-9-]+\.[a-z0-9-]+)\.es(?=\.amazonaws)")),
]
_FAKE_SEQS = ("0123456789", "123456789", "abcdef", "fedcba", "987654", "deadbeef", "1234", "abc123", "a1b2c3",
              "aabbcc", "0a1b2c", "example", "xxxx", "1111", "0000")


def looks_fake_resource(v: str) -> bool:
    """示例样的标识：随机段里字符种类很少，或带顺序串。v 是整个标识或主机名的随机段。"""
    core = re.sub(r"^[a-z]+-0?", "", v.split(".")[0])
    return len(set(core)) <= 6 or any(q in core for q in _FAKE_SEQS)


# 平台生成的资源名：Agent 运行时、网关、记忆库的编号是 <名字>-<10 位随机串>（大小写字母加数字，或小写加数字）。
# 真实环境里的每个这样的名字都指得到一个具体的资源；测试里要写这种形状的名字时，后缀用一眼看得出是编的
# （AbCdEf1234、abc1234567、EXAMPLE001、target0001），不要从环境里抄一个。
# 后缀之后不再紧跟字母数字；跟着 ``___`` 的是网关工具的全名（<目标>-<后缀>___<工具>），照样算。
RE_GENERATED_SUFFIX = re.compile(r"(?<=[A-Za-z0-9_]-)([A-Za-z0-9]{10})(?![A-Za-z0-9]|_(?!__))")
_RE_NAME_RUN = re.compile(r"[A-Za-z0-9_-]+")
GENERATED_NAME_MAX = 80   # 比这长的一整串是编码过的数据（base64url），不是名字
_MADE_UP_SUFFIX_SEQS = ("abcd", "bcde", "1234", "2345", "0123", "9876", "zyxw", "example", "xxxx", "0000", "1111",
                        "test", "fake", "dummy", "sample")
_RE_HEX = re.compile(r"^[0-9a-f]+$")
_RE_WORD_AND_NUMBER = re.compile(r"^(?:[a-z]+[0-9]+|[0-9]+[a-z]+)$")      # candidate0、second0001、256withrsa
_RE_ALTERNATING = re.compile(r"^(?:(?:[a-z][0-9])+|(?:[0-9][a-z])+)$")      # a1b2c3d4e5


def looks_generated_suffix(v: str) -> bool:
    """10 位的后缀像平台随机生成的：既有字母又有数字，不带顺序串和示例字样，并且

    - 大小写混着（base62）；或者
    - 只有一种大小写时，不是十六进制的一截（提交号、哈希的片段）、不是"一个词加一个数"、不是字母数字逐个交替。
    """
    low = v.lower()
    if not any(c.isdigit() for c in v) or not any(c.isalpha() for c in v):
        return False
    if any(q in low for q in _MADE_UP_SUFFIX_SEQS) or len(set(low)) <= 5:
        return False
    if any(c.islower() for c in v) and any(c.isupper() for c in v):
        return True
    return not (_RE_HEX.match(low) or _RE_WORD_AND_NUMBER.match(low) or _RE_ALTERNATING.match(low))


def generated_names(text: str):
    """``text`` 里每个像平台生成的资源名的 (位置, 10 位后缀)：<名字>-<后缀>，后缀之后不再紧跟字母数字
    （``___`` 除外）。

    它所在的那一整串（字母、数字、``_``、``-``）超过 ``GENERATED_NAME_MAX`` 个字符的不算：那是编码过的数据。
    """
    for run in _RE_NAME_RUN.finditer(text):
        if len(run.group(0)) > GENERATED_NAME_MAX:
            continue
        for m in RE_GENERATED_SUFFIX.finditer(text, run.start(), run.end()):
            if looks_generated_suffix(m.group(1)):
                yield m.start(1), m.group(1)


def collect_needles(paths: list[str]) -> dict[str, set[str]]:
    """从别处的文档里取"已知是真实的值"，用来逐个比对（值只在内存里，不落盘、不打印）。

    用途：一套环境自己的台账和手册里写着它的账号 ID、公网 IP、资源标识、主机名；
    只靠模式的扫描会漏，拿这些值到被扫的文件里逐个找，才是真正的比对。
    """
    import os
    out: dict[str, set[str]] = {"account-id": set(), "public-ip": set(), "resource-id": set(), "service-host": set()}
    for base in paths:
        walker = [(os.path.dirname(base) or ".", [], [os.path.basename(base)])] if os.path.isfile(base) else os.walk(base)
        for cur, dirs, files in walker:
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and d != "upstream"]
            for f in files:
                s = read_text(os.path.join(cur, f))
                if s is None:
                    continue
                for m in RE_ACCT_CTX.finditer(s):
                    v = next(g for g in m.groups() if g)
                    if not looks_fake_account(v):
                        out["account-id"].add(v)
                for m in RE_IP.finditer(s):
                    v = m.group(1)
                    if not looks_fake_ip(v) and not RE_VERSION_CTX.search(s[max(0, m.start() - 16):m.start()]):
                        out["public-ip"].add(v)
                for m in RE_RESOURCE_ID.finditer(s):
                    if not looks_fake_resource(m.group(1)):
                        out["resource-id"].add(m.group(1))
                for _ph, rx in SERVICE_HOST_PATTERNS:
                    for m in rx.finditer(s):
                        if not looks_fake_resource(m.group(1)):
                            out["service-host"].add(m.group(0))
    return out


# ───────────────────────────── 冻结名单里只存哈希的值 ─────────────────────────────
# 有些资源标识（比如另一套环境的网关 ID）本身不能写进仓库，platform/guard 的冻结名单里只存它们的 sha256。
# 这里反过来查：仓库里的任何一个词，哈希落在那份名单里，就是原值又进来了。不能放行，只能改掉。
RE_WORD = re.compile(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*")
_RE_SEGMENT = re.compile(r"[A-Za-z0-9]+")
DIGEST_MAX_SEGMENTS = 8   # 一个值最多由几段（被 - _ . 隔开）组成
DIGEST_MIN_LENGTH = 8     # 比这短的值存哈希没有意义（穷举得出来），不查


def digest_candidates(word: str):
    """``word``（字母数字段用 ``-``、``_``、``.`` 连起来的一串）里可能是一个完整的值的每一截。

    值可能嵌在更长的串里：主机名 ``<值>.gateway.…``、带前后缀的名字 ``x_<值>-y``。所以不只查整个词，
    还查它每一截连续的段（分隔符照原样保留）。
    """
    spans = [(m.start(), m.end()) for m in _RE_SEGMENT.finditer(word)]
    for i, (start, _) in enumerate(spans):
        for _, end in spans[i:i + DIGEST_MAX_SEGMENTS]:
            if end - start >= DIGEST_MIN_LENGTH:
                yield word[start:end]


def frozen_digest_values(texts, digests: "frozenset[str] | set[str]") -> set[str]:
    """``texts`` 里出现过的、sha256 落在 ``digests`` 里的值。每个不同的词只算一次哈希。"""
    import hashlib
    if not digests:
        return set()
    words: set[str] = set()
    for text in texts:
        words.update(RE_WORD.findall(text))
    found: set[str] = set()
    for word in words:
        if len(word) < DIGEST_MIN_LENGTH:
            continue
        for candidate in digest_candidates(word):
            if hashlib.sha256(candidate.encode()).hexdigest() in digests:
                found.add(candidate)
    return found


def occurrences(text: str, value: str):
    """``value`` 在 ``text`` 里作为完整的一截出现的每个位置（前后不紧挨着字母数字）。"""
    pos = text.find(value)
    while pos != -1:
        before = text[pos - 1] if pos else " "
        after = text[pos + len(value)] if pos + len(value) < len(text) else " "
        if not before.isalnum() and not after.isalnum():
            yield pos
        pos = text.find(value, pos + 1)


# ───────────────────────────── 扫描范围 ─────────────────────────────
SKIP_DIRS = {".git", "node_modules", ".venv", "target", "__pycache__", "dist", ".pytest_cache",
             ".ruff_cache", ".mypy_cache", "cdk.out", ".hypothesis", "mutants", ".stryker-tmp", ".eval-cache",
             ".nx", "htmlcov", ".worktrees"}
BINARY_EXT = {".png", ".webp", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".ico", ".woff", ".woff2",
              ".ttf", ".mp4", ".webm", ".gz", ".tar", ".bin", ".db", ".jar", ".xlsx", ".docx", ".pptx"}
LOCK_NAMES = {"package-lock.json", "uv.lock", "Cargo.lock", "pnpm-lock.yaml", "yarn.lock", "poetry.lock"}


def is_scanned_name(path: str) -> bool:
    """按名字就不扫内容的：二进制的扩展名、锁文件。"""
    import os
    return os.path.splitext(path)[1].lower() not in BINARY_EXT and os.path.basename(path) not in LOCK_NAMES


def decode_text(raw: bytes) -> str | None:
    """字节当文本解；二进制、非 UTF-8 返回 None。"""
    if b"\0" in raw[:8192]:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def read_text(path: str) -> str | None:
    """文本文件的内容；二进制、锁文件、非 UTF-8 返回 None。"""
    if not is_scanned_name(path):
        return None
    try:
        raw = open(path, "rb").read()
    except OSError:
        return None
    return decode_text(raw)
