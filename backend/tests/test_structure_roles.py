"""结构角色推导回归：首段钩子、末段落点、唯一高潮、占比归一。"""

from app.services.structure_roles import build_roles, ribbon, summarize


def _seg(seq, seg_type, start, end, emotion=5.0, title=None, hook=0, payoff=0):
    return {
        "seq": seq,
        "seg_type": seg_type,
        "title": title or f"{seg_type}{seq}",
        "start_ms": start,
        "end_ms": end,
        "emotion_peak": emotion,
        "hook_point": hook,
        "payoff_point": payoff,
    }


def test_empty_returns_empty():
    assert build_roles([]) == []
    assert build_roles(None) == []


def test_first_is_hook_and_last_is_landing():
    segs = [
        _seg(1, "钩子", 0, 3000),
        _seg(2, "铺垫", 3000, 12000),
        _seg(3, "冲突", 12000, 20000, emotion=8.5),
        _seg(4, "干货", 20000, 30000),
        _seg(5, "CTA", 30000, 36000),
    ]
    roles = build_roles(segs)
    assert [r.role for r in roles][0] == "钩子"
    assert [r.role for r in roles][-1] == "落点"


def test_only_one_high_tide_and_it_is_the_peak():
    segs = [
        _seg(1, "钩子", 0, 3000, 6.0),
        _seg(2, "高潮", 3000, 9000, 7.2),
        _seg(3, "高潮", 9000, 15000, 9.4),
        _seg(4, "高潮", 15000, 21000, 7.5),
        _seg(5, "CTA", 21000, 27000),
    ]
    roles = build_roles(segs)
    tides = [r for r in roles if r.role == "高潮"]
    assert len(tides) == 1
    assert tides[0].seq == 3
    assert "9.4" in tides[0].hint


def test_middle_cta_is_not_a_landing():
    segs = [
        _seg(1, "钩子", 0, 3000),
        _seg(2, "CTA", 3000, 6000),
        _seg(3, "干货", 6000, 15000),
        _seg(4, "CTA", 15000, 20000),
    ]
    roles = build_roles(segs)
    landings = [r for r in roles if r.role == "落点"]
    assert len(landings) == 1
    assert landings[0].seq == 4
    assert roles[1].role == "推进"


def test_ratios_sum_to_one_and_phase_matches_role():
    segs = [_seg(1, "钩子", 0, 5000), _seg(2, "铺垫", 5000, 15000), _seg(3, "CTA", 15000, 20000)]
    roles = build_roles(segs)
    assert abs(sum(r.ratio for r in roles) - 1.0) < 1e-6
    for r in roles:
        assert r.phase in ("开场", "展开", "转折", "高潮", "收束")


def test_missing_channels_are_reported():
    segs = [
        _seg(1, "钩子", 0, 3000),
        _seg(2, "铺垫", 3000, 6000),
        _seg(3, "干货", 6000, 9000),
        _seg(4, "CTA", 9000, 12000),
    ]
    s = summarize(build_roles(segs))
    assert "高潮" in s["missing"]
    assert s["count"] == 4


def test_ribbon_is_serializable_payload():
    data = ribbon([_seg(1, "钩子", 0, 3000), _seg(2, "CTA", 3000, 6000)])
    assert data[0]["role"] == "钩子" and data[-1]["role"] == "落点"
    assert {"seq", "role", "phase", "start_ms", "end_ms", "ratio", "hint"} <= set(data[0])


def test_orm_like_objects_are_supported():
    class S:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    segs = [
        S(seq=1, seg_type="钩子", start_ms=0, end_ms=2000, emotion_peak=6, title="开场"),
        S(seq=2, seg_type="铺垫", start_ms=2000, end_ms=8000, emotion_peak=5, title="铺垫"),
        S(seq=3, seg_type="CTA", start_ms=8000, end_ms=12000, emotion_peak=6, title="收尾"),
    ]
    roles = build_roles(segs)
    assert [r.role for r in roles] == ["钩子", "铺垫", "落点"]
