"""aigen_gate 自检：闸门必须能真的拦下来，否则它只是个装饰。

背景：v0.1 第一次实跑就误拦了自己的负向测试（tests 里故意写 ``str(uuid)``
证明 §2.6 那个静默失效），说明"规则命中"和"该不该命中"是两件事。
这里把三件事锁住：

1. 该拦的真拦（硬编码口令、值拼接 SQL、裸 SQL 比 str(uuid)）；
2. 该放的真放（hex 写法、环境变量取值、tests/ 下的负向用例）；
3. 豁免出口只认行内显式标记，不允许悄悄静音。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

GATE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "aigen_gate.py"


def _load_gate():
    spec = importlib.util.spec_from_file_location("aigen_gate_under_test", GATE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = _load_gate()
FAIL = gate.FAIL


# ---------- 硬编码密钥 ----------


def test_secret_literal_is_flagged():
    r = gate.check_secret("app/x.py", 1, 'password = "hunter2hunter2"')  # aigen-gate: allow secret
    assert r and r[0] == FAIL


def test_secret_from_env_is_ok():
    assert gate.check_secret("app/x.py", 1, 'password = os.environ["DB_PASS"]') is None


def test_sk_style_token_is_flagged():
    r = gate.check_secret("app/x.py", 1, 'KEY = "sk-abcdefghijklmnopqrstuvwxyz"')  # aigen-gate: allow secret
    assert r and r[0] == FAIL


# ---------- SQL 拼接 ----------


def test_sql_value_interpolation_is_flagged():
    r = gate.check_sql_concat("app/x.py", 1, "sql = f\"SELECT * FROM t WHERE a='{v}'\"")
    assert r and r[0] == FAIL


def test_sql_parameter_binding_is_ok():
    assert gate.check_sql_concat("app/x.py", 1, 'text("SELECT * FROM t WHERE a=:a")') is None


# ---------- §2.6 裸 SQL 比 str(uuid) ----------


STR_UUID = 'await conn.execute(text("UPDATE t SET s=1 WHERE id=:i"), {"i": str(job.id)})'
HEX_UUID = 'await conn.execute(text("UPDATE t SET s=1 WHERE id=:i"), {"i": job.id.hex})'


def test_str_uuid_is_flagged():
    r = gate.check_uuid_text("app/services/x.py", 1, STR_UUID)
    assert r and r[0] == FAIL


def test_hex_uuid_is_ok():
    assert gate.check_uuid_text("app/services/x.py", 1, HEX_UUID) is None


def test_negative_case_allowed_in_tests_dir():
    """负向用例必须写得出现错误写法本身。"""
    assert gate.exempt("uuid_text", "tests/test_raw_sql_id_params.py", STR_UUID) is True
    # diff 里带 backend/ 前缀时同样要放行（v0.2 首个 bug 就是这里漏判）
    assert gate.exempt("uuid_text", "backend/tests/test_raw_sql_id_params.py", STR_UUID) is True


def test_negative_case_still_flagged_in_app_dir():
    assert gate.exempt("uuid_text", "app/services/analysis.py", STR_UUID) is False


# ---------- 豁免标记 ----------


def test_allow_marker_suppresses_named_check():
    line = STR_UUID + "  # aigen-gate: allow uuid_text"
    assert gate.exempt("uuid_text", "app/services/x.py", line) is True
    assert gate.exempt("secret", "app/services/x.py", line) is False


def test_allow_all_marker():
    line = "x = 1  # aigen-gate: allow all"
    assert gate.exempt("uuid_text", "app/services/x.py", line) is True
    assert gate.exempt("secret", "app/services/x.py", line) is True


def test_no_marker_no_exemption():
    assert gate.exempt("uuid_text", "app/services/x.py", STR_UUID) is False


# ---------- 外部调用超时 / 依赖声明 ----------


def test_http_call_without_timeout_warns():
    r = gate.check_http_timeout("app/x.py", 1, 'resp = requests.get(url)')
    assert r and r[0] == gate.WARN


def test_http_call_with_timeout_ok():
    assert gate.check_http_timeout("app/x.py", 1, "resp = requests.get(url, timeout=10)") is None


def test_undeclared_import_warns():
    r = gate.check_dep(
        "app/x.py", 1, "import notdeclaredpkg_xyz", {"fastapi"}, {"app"}, {"json", "os"}
    )
    assert r and r[0] == gate.WARN


def test_stdlib_import_is_ok():
    assert gate.check_dep("app/x.py", 1, "import json", set(), {"app"}, {"json"}) is None


# ---------- 回放闸门：判不了的不能判死 ----------


def test_replay_rule_fails_when_package_available(monkeypatch):
    """有 replay_guard 的环境：动了阈值文件必须拦，要求先跑回放比对。"""
    monkeypatch.setattr(gate, "replay_available", lambda: True)
    r = gate.check_replay(["backend/app/services/three_layer/validate.py"])
    assert r and r[0] == gate.FAIL
    assert "replay_baseline.py check" in r[1]


def test_replay_rule_warns_when_package_missing(monkeypatch):
    """CI / 干净环境没有本机私有包：降级为 WARN 并留下补跑要求，不阻断合并。"""
    monkeypatch.setattr(gate, "replay_available", lambda: False)
    r = gate.check_replay(["backend/app/services/three_layer/validate.py"])
    assert r and r[0] == gate.WARN
    assert "replay_guard" in r[1]


def test_replay_rule_ignores_unrelated_files():
    assert gate.check_replay(["backend/app/routers/videos.py"]) is None
