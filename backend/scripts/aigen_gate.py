#!/usr/bin/env python3
"""aigen_gate v0.1 — AI 改代码的合入闸门

对齐《AI 代码验收清单》里能自动判定的四条（黑盒 / 依赖配置超时 / 安全五点 / 事务幂等），
外加本仓 AGENTS.md 已经踩过坑的两条硬规则：
  §2.6  Uuid 主键不许用裸 SQL 比 str(uuid)（静默返回空，不报错）
  §4.5  改阈值 / 闸门前必须先跑回放基线

只查 diff 新增的行，不翻旧账。旧问题靠 `--all` 单独盘点，不阻塞合入。

误报的两条出口（v0.2）：
  - `tests/` 下的 `uuid_text` 不判 —— 负向用例本来就要写出"错误写法"才测得出 §2.6；
  - 行内标记 `# aigen-gate: allow <check>[,<check>]`（或 `allow all`）可豁免，
    写豁免就得在同一行交代理由，别拿它当静音键。

退出码：全 PASS=0；有 WARN=1；有 FAIL=2（可直接当 pre-commit / CI 判据）。

用法：
    backend/scripts/aigen_gate.py                  # 查工作区未提交改动（对比 HEAD）
    backend/scripts/aigen_gate.py --staged         # 只查已 git add 的部分
    backend/scripts/aigen_gate.py --base origin/main
    backend/scripts/aigen_gate.py --all            # 全量扫 app/ 与 scripts/，做基线盘点
    backend/scripts/aigen_gate.py --json           # 机器可读
    backend/scripts/aigen_gate.py --with-tests     # 附带跑一次 pytest

仅依赖标准库。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

VERSION = "0.2"

BACKEND = Path(__file__).resolve().parent.parent
SCAN_ROOTS = ("app", "scripts")

OK, WARN, FAIL = "PASS", "WARN", "FAIL"

# 检查项 —— 每项都对应清单里的一条
CHECKS = {
    "secret": "安全 · 硬编码密钥 / 口令",
    "sql_concat": "安全 · SQL 字符串拼接",
    "uuid_text": "硬规则 §2.6 · 裸 SQL 比 str(uuid)",
    "http_timeout": "依赖配置 · 外部调用无超时",
    "dep_missing": "依赖配置 · 新引三方包未声明",
    "replay_guard": "硬规则 §4.5 · 动了阈值/闸门未跑回放",
}

SECRET_PATTERNS = [
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "OpenAI 风格密钥"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS AccessKey"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "GitHub Token"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token|password|passwd)\b"
            r"\s*[:=]\s*['\"][^'\"\s]{8,}['\"]"
        ),
        "硬编码的口令/密钥字面量",
    ),
]
SECRET_ALLOW = re.compile(r"os\.(environ|getenv)|getenv\(|settings\.|config\.|placeholder|example|xxx+|test", re.I)

SQL_CONCAT = re.compile(r"(?i)\b(select|insert\s+into|update|delete\s+from)\b")
SQL_CALL = re.compile(r"\b(execute|executemany|text)\s*\(")
SQL_VALUE_INTERP = re.compile(r"'{1}\s*\{[^}]+\}\s*'{1}")
UUID_ID_STR = re.compile(r"str\s*\(\s*\w+\.id\s*\)")
UUID_PARAM_PAIR = re.compile(r"[\"'][^\"']*[\"']\s*:\s*str\s*\(\s*\w+\.id\s*\)")
UUID_HINT = re.compile(r"str\s*\(\s*[a-z_]*uuid|str\s*\(\s*\w+\.id\s*\)", re.I)
# SQL 里拿 id 种列比参数 + 参数表里对该参数做 str() → §2.6 那个静默空结果
SQL_ID_PARAM = re.compile(r"(?i)\b\w*id\s*=\s*:(\w+)")
# 负向用例必须写得出现错误写法本身，否则测不出 §2.6 —— 这几项在 tests/ 下不判
# （只放"代码形状"类规则；密钥是数据不是形状，tests 里照样查，真要用假值请写显式豁免）
TEST_EXEMPT = {"uuid_text", "sql_concat", "http_timeout"}
# 行内豁免：`# aigen-gate: allow uuid_text`，`allow all` 全豁免
ALLOW_MARK = re.compile(r"aigen[-_]gate:\s*allow\s+([\w,\s]+)", re.I)
HTTP_CALL = re.compile(
    r"\b(requests|httpx)\.(get|post|put|patch|delete|head|options|request|stream)\s*\(|"
    r"\b(client|session|sess)\.(get|post|put|patch|delete)\s*\("
)
HTTP_TIMEOUT = re.compile(r"timeout\s*=")

IMPORT_RE = re.compile(r"^\s*(?:from\s+([A-Za-z_][\w.]*)\s+import|import\s+([A-Za-z_][\w., ]*))")

# 改这些文件 = 动了规则本身，必须回放
REPLAY_TARGETS = re.compile(
    r"(services/three_layer/(thresholds|validate|quality_gate)\.py|"
    r"services/(validate|quality_gate|evidence_ledger)\.py|"
    r"replay\.contract\.yaml)"
)

# import 名 → 发行包名的常见不一致
DIST_ALIAS = {
    "yaml": "pyyaml",
    "pil": "pillow",
    "bs4": "beautifulsoup4",
    "cv2": "opencv-python",
    "sklearn": "scikit-learn",
    "jwt": "pyjwt",
    "dotenv": "python-dotenv",
    "fitz": "pymupdf",
    "docx": "python-docx",
    "multipart": "python-multipart",
    "dateutil": "python-dateutil",
    "whisper": "faster-whisper",
    "yt_dlp": "yt-dlp",
}


def run(cmd, cwd=None):
    return subprocess.run(cmd, cwd=cwd or BACKEND, capture_output=True, text=True)


def local_packages():
    names = {"app", "backend", "tests", "scripts", "migrations", "replay_guard"}
    for p in BACKEND.iterdir():
        if p.is_dir() and (p / "__init__.py").exists():
            names.add(p.name)
    return names


def declared_dists():
    dists = set()
    for fn in ("requirements.txt", "requirements-test.txt", "requirements-optional-demucs.txt"):
        path = BACKEND / fn
        if not path.exists():
            continue
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            name = re.split(r"[\s<>=!~;\[]", line, 1)[0].strip()
            if name:
                dists.add(name.lower().replace("-", "_"))
    return dists


def collect_changes(args):
    """返回 [(file, lineno, text)]，只含新增行。"""
    if args.all:
        out = []
        for root in SCAN_ROOTS:
            base = BACKEND / root
            if not base.exists():
                continue
            for path in sorted(base.rglob("*.py")):
                rel = path.relative_to(BACKEND).as_posix()
                if rel == "scripts/aigen_gate.py":  # 不自检自报
                    continue
                try:
                    lines = path.read_text(encoding="utf-8").splitlines()
                except UnicodeDecodeError:
                    continue
                out.extend((rel, i, ln) for i, ln in enumerate(lines, 1))
        return out

    cmd = ["git", "diff", "--unified=0", "--no-color"]
    if args.staged:
        cmd.append("--cached")
    elif args.base:
        cmd.append(args.base)
    cmd += ["--", "*.py", "*.yaml", "*.yml", "*.txt"]

    diff = run(cmd).stdout
    changes, cur = [], None
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            cur = line[6:]
        elif line.startswith("@@") and cur:
            m = re.search(r"\+(\d+)", line)
            if m:
                lineno = int(m.group(1))
        elif line.startswith("+") and not line.startswith("+++") and cur:
            if cur.endswith("scripts/aigen_gate.py"):  # 检测器源码天然含被禁写法，不自判
                lineno += 1
                continue
            changes.append((cur, lineno, line[1:]))
            lineno += 1
    return changes


def allow_marker(t):
    """解析行内豁免标记，返回 {check名, ...}。"""
    m = ALLOW_MARK.search(t)
    if not m:
        return set()
    return {x.strip().lower() for x in re.split(r"[,\s]+", m.group(1)) if x.strip()}


def is_test_path(file: str) -> bool:
    """diff 里路径含 backend/ 前缀，按路径段判，别只认开头。"""
    return any(part in {"tests", "test"} for part in file.replace("\\", "/").split("/"))


def exempt(check, file, line_text=""):
    """该行是否豁免。tests/ 下的负向用例放行 uuid_text；行内标记对任意检查生效。"""
    if check in TEST_EXEMPT and is_test_path(file):
        return True
    allowed = allow_marker(line_text)
    return "all" in allowed or check.lower() in allowed


def check_secret(f, n, t):
    if SECRET_ALLOW.search(t):
        return None
    for pat, label in SECRET_PATTERNS:
        if pat.search(t):
            return FAIL, f"{label}：疑似硬编码在源码里，改从环境变量读"
    return None


def check_sql_concat(f, n, t):
    """值拼接才 FAIL；拼表名/列名白名单只 WARN —— 误报多的闸门没人看。"""
    if not SQL_CONCAT.search(t):
        return None
    if SQL_VALUE_INTERP.search(t):
        return FAIL, "SQL 在引号内插值（值拼接），改 :param 参数化绑定"
    if re.search(r"\.format\(|%\s*\(|[\"']\s*\+|\+\s*[\"']", t) and ":" not in t:
        return WARN, "SQL 用拼串构造，确认拼的是白名单标识符而非用户输入"
    if re.search(r"f[\"']", t):
        return WARN, "SQL 用 f-string 插值，确认插的是表名/列名白名单，值一律走 :param"
    return None


def uuid_id_params(t):
    """取出 `xxx_id = :param` 里的参数名。"""
    return {m.group(1) for m in SQL_ID_PARAM.finditer(t)}


def param_is_str(t, name):
    return re.search(r"[\"']" + re.escape(name) + r"[\"']\s*:\s*str\s*\(", t) is not None


def check_uuid_text(f, n, t):
    if any(param_is_str(t, name) for name in uuid_id_params(t)):
        return FAIL, "SQL 按 id 比参数、参数却做了 str()：SQLite 落 32 位无横线 hex，永远匹配不上且不报错（AGENTS §2.6）"
    if UUID_HINT.search(t) and re.search(r"text\s*\(|execute\s*\(", t):
        return FAIL, "裸 SQL 里比 str(uuid)：SQLite 落库是 32 位无横线 hex，永远匹配不上且不报错（AGENTS §2.6）"
    return None


def check_http_timeout(f, n, t):
    if HTTP_CALL.search(t) and not HTTP_TIMEOUT.search(t):
        return WARN, "外部调用同屏未见 timeout，确认是否漏设（跨行调用请人工确认）"
    return None


def check_dep(f, n, t, dists, locals_, stdlib):
    m = IMPORT_RE.match(t)
    if not m:
        return None
    mods = []
    if m.group(1):
        mods.append(m.group(1).split(".")[0])
    else:
        for part in m.group(2).split(","):
            head = part.strip().split(" ")[0].split(".")[0]
            if head:
                mods.append(head)
    for mod in mods:
        low = mod.lower()
        if not mod or low in stdlib or low in locals_ or low.startswith("_"):
            continue
        dist = DIST_ALIAS.get(low, low).lower().replace("-", "_")
        if dist not in dists:
            return WARN, f"import {mod} 未在 requirements 里声明，确认是传递依赖还是漏装"
    return None


def replay_available():
    """回放工具链是否可用（replay_guard 是本机私有包，CI/干净环境没有）。"""
    try:
        return importlib.util.find_spec("replay_guard") is not None
    except Exception:  # noqa: BLE001
        return False


def check_replay(files):
    hit = sorted({f for f in files if REPLAY_TARGETS.search(f)})
    if not hit:
        return None
    head = "动了规则/阈值文件：" + "、".join(hit)
    if not replay_available():
        # 判不了的事不能判死：缺包环境下给 WARN，把"必须补跑回放"留在可见处。
        return WARN, head + "（本环境无 replay_guard，回放比对需在有包的环境补跑 scripts/replay_baseline.py check）"
    return FAIL, head + " → 先跑 .venv/bin/python scripts/replay_baseline.py check"


def uuid_window_pass(changes):
    """跨行写法：str(x.id) 与 text(/execute( 分处两行时，按邻行判。"""
    grouped = {}
    for f, n, t in changes:
        grouped.setdefault(f, []).append((n, t))
    out = []
    for f, rows in grouped.items():
        rows.sort()
        for i, (n, t) in enumerate(rows):
            if not re.search(r":\s*str\s*\(", t):
                continue
            near = rows[max(0, i - 6):i + 7]
            names = set()
            for _, tt in near:
                names |= uuid_id_params(tt)
            if any(param_is_str(t, name) for name in names):
                out.append({
                    "check": "uuid_text", "level": FAIL, "file": f, "line": n,
                    "msg": "裸 SQL 邻近行比 str(x.id)：SQLite 落库是 32 位无横线 hex，"
                           "永远匹配不上且不报错（AGENTS §2.6）",
                })
    return out


SINGLE_CHECKS = (
    ("secret", check_secret),
    ("sql_concat", check_sql_concat),
    ("uuid_text", check_uuid_text),
    ("http_timeout", check_http_timeout),
)


def main():
    ap = argparse.ArgumentParser(description="AI 改代码的合入闸门")
    ap.add_argument("--base", help="对比基线，默认 HEAD")
    ap.add_argument("--staged", action="store_true", help="只查已 git add 的内容")
    ap.add_argument("--all", action="store_true", help="全量扫描 app/ 与 scripts/")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    ap.add_argument("--with-tests", action="store_true", help="附带跑一次 pytest")
    args = ap.parse_args()

    changes = collect_changes(args)
    files = sorted({f for f, _, _ in changes})
    dists, locals_ = declared_dists(), local_packages()
    stdlib = set(sys.stdlib_module_names)

    findings = []
    for f, n, t in changes:
        if t.lstrip().startswith("#"):  # 注释不是代码，别拿它报警
            continue
        for key, fn in SINGLE_CHECKS:
            if exempt(key, f, t):
                continue
            r = fn(f, n, t)
            if r:
                findings.append({"check": key, "level": r[0], "file": f, "line": n, "msg": r[1]})
        r = check_dep(f, n, t, dists, locals_, stdlib)
        if r:
            findings.append({"check": "dep_missing", "level": r[0], "file": f, "line": n, "msg": r[1]})

    flagged = {(x["file"], x["line"]) for x in findings if x["check"] == "uuid_text"}
    findings.extend(
        x for x in uuid_window_pass(changes)
        if (x["file"], x["line"]) not in flagged and not exempt(x["check"], x["file"])
    )

    # 只在 diff 模式下查：--all 是盘点老账，必然扫到规则文件，报它没有意义
    if not args.all:
        r = check_replay(files)
        if r:
            findings.append(
                {"check": "replay_guard", "level": r[0], "file": "-", "line": 0, "msg": r[1]}
            )

    test_result = None
    if args.with_tests:
        p = run([sys.executable, "-m", "pytest", "-q"])
        tail = [ln for ln in p.stdout.strip().splitlines() if ln.strip()]
        test_result = {"exit": p.returncode, "summary": tail[-1] if tail else ""}
        if p.returncode != 0:
            findings.append(
                {"check": "tests", "level": FAIL, "file": "-", "line": 0,
                 "msg": "pytest 未通过：" + (test_result["summary"] or "见输出")}
            )

    counts = {OK: 0, WARN: 0, FAIL: 0}
    for x in findings:
        counts[x["level"]] += 1
    verdict = FAIL if counts[FAIL] else (WARN if counts[WARN] else OK)

    if args.json:
        print(json.dumps(
            {"version": VERSION, "verdict": verdict, "counts": counts,
             "files": len(files), "lines": len(changes),
             "findings": findings, "tests": test_result},
            ensure_ascii=False, indent=2))
    else:
        scope = "全量" if args.all else ("staged" if args.staged else f"对比 {args.base or 'HEAD'}")
        print(f"aigen_gate v{VERSION} · {scope} · {len(files)} 个文件 / {len(changes)} 行新增\n")
        if not findings:
            print("  PASS  没有命中任何检查项\n")
        else:
            for x in findings:
                loc = f"{x['file']}:{x['line']}" if x["line"] else x["file"]
                print(f"  {x['level']:<4} [{x['check']}] {loc}\n         {x['msg']}")
            print()
        print(f"  结论：{verdict}　PASS={counts[OK]} WARN={counts[WARN]} FAIL={counts[FAIL]}")
        if test_result:
            print(f"  pytest：exit={test_result['exit']}　{test_result['summary']}")
        print("\n  仍需人工过一遍（清单第 1、6 条，自动判定不了）：")
        print("    ① 假设清单：依赖哪些表/接口/中间件、哪里补了默认值")
        print("    ⑥ 退路：日志、告警、灰度、回滚、数据回补各在哪")

    return 0 if verdict == OK else (1 if verdict == WARN else 2)


if __name__ == "__main__":
    sys.exit(main())