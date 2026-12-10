"""L3 结构层契约：段落必须带叙事角色标注，且摘要随段数变化。"""

from types import SimpleNamespace

from app.services.analysis import _layer3


def _seg(seq, seg_type, start, end, emotion=5.0):
    return SimpleNamespace(
        seq=seq,
        seg_type=seg_type,
        title=f"{seg_type}{seq}",
        start_ms=start,
        end_ms=end,
        hook_point=0,
        payoff_point=0,
        emotion_peak=emotion,
        summary="",
        purpose="",
    )


def test_layer3_exposes_role_phase_ratio():
    segs = [
        _seg(1, "钩子", 0, 3000, 6.0),
        _seg(2, "铺垫", 3000, 10000, 5.0),
        _seg(3, "冲突", 10000, 16000, 9.0),
        _seg(4, "CTA", 16000, 20000, 6.0),
    ]
    layer = _layer3(segs, model="test")
    items = layer["segments"]
    assert [it["role"] for it in items] == ["钩子", "铺垫", "转折", "落点"]
    assert all(it["phase"] in ("开场", "展开", "转折", "高潮", "收束") for it in items)
    assert abs(sum(it["ratio"] for it in items) - 1.0) < 1e-3
    assert layer["content"]["structure"]["count"] == 4


def test_layer3_empty_segments_is_safe():
    layer = _layer3([], model="test")
    assert layer["segments"] == []
    assert layer["content"]["structure"]["count"] == 0
