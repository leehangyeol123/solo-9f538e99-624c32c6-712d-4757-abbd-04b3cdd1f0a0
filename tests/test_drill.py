"""交接演练自测：SSA 引擎语义 + 三条主线（正常交接 / 旧端发版冲突 / 逾期回滚）。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.drill import NEW, OLD, Drill, DrillConfig
from app.main import app
from app.ssa import DEFAULT_REPLICAS, IMAGE, REPLICAS, SSAEngine

# ---------------------------------------------------------------- SSA 引擎


def test_engine_shared_ownership_on_same_value():
    e = SSAEngine()
    e.apply(OLD, {REPLICAS: 3})
    res = e.apply(NEW, {REPLICAS: 3})
    assert res.applied and not res.conflicts
    assert e.owners_of(REPLICAS) == {OLD, NEW}
    assert res.co_managed == [REPLICAS]


def test_engine_conflict_rejects_whole_apply_atomically():
    e = SSAEngine()
    e.apply(OLD, {IMAGE: "app:v1", REPLICAS: 2})
    e.apply(NEW, {REPLICAS: 5}, force=True)  # new 强制接管，独管 replicas=5
    # old 一次发布同时声明镜像和副本数，副本数与 new 冲突 -> 整次拒绝，镜像也不生效
    res = e.apply(OLD, {IMAGE: "app:v2", REPLICAS: 2})
    assert not res.applied and res.conflicts == [REPLICAS]
    assert e.effective(IMAGE) == "app:v1"
    assert e.effective(REPLICAS) == 5
    assert OLD not in e.owners_of(REPLICAS)


def test_engine_force_transfers_conflicting_field():
    e = SSAEngine()
    e.apply(OLD, {REPLICAS: 2})
    res = e.apply(NEW, {REPLICAS: 5}, force=True)
    assert res.applied and res.transferred == [REPLICAS]
    assert e.owners_of(REPLICAS) == {NEW}
    assert e.effective(REPLICAS) == 5


def test_engine_unmanaged_field_falls_back_to_default():
    """演示演练必须防住的情形：唯一管理方摘字段后，replicas 回落默认值 1。"""
    e = SSAEngine()
    e.apply(OLD, {REPLICAS: 4})
    e.apply(OLD, {})  # old 摘掉 replicas，且无人在管
    assert e.owners_of(REPLICAS) == set()
    assert e.effective(REPLICAS, DEFAULT_REPLICAS) == 1


# ---------------------------------------------------------------- 演练：正常交接


def _replicas_series(drill: Drill) -> list[int]:
    return [rec["spec"]["replicas"] for rec in drill.history]


def test_graceful_handover_via_comanagement():
    """无强制：旧端发布同值副本数 -> 共管 -> 旧端退出 -> 新端独管目标值生效。"""
    d = Drill(DrillConfig(current_replicas=2, target_replicas=5,
                          old_exit_round=2, takeover_deadline_round=6, force_allowed=False))
    r1 = d.advance()
    assert r1["events"][0]["result"] == "rejected"  # new 要 5，old 在管 2，冲突
    assert r1["spec"]["replicas"] == 2

    r2 = d.advance(old_release={"image": "app:v2", "replicas": 5})  # 旧端发布同值
    assert r2["spec"]["replicas"] == 5 and r2["spec"]["image"] == "app:v2"
    assert any(e["action"] == "exit-replicas-management" and e["result"] == "deferred"
               for e in r2["events"])  # new 尚未在管，退出顺延

    r3 = d.advance()
    assert r3["owners"][REPLICAS] == [NEW]           # 共管后旧端退出，新端独管
    assert r3["takeover_round"] == 3
    assert d.old_exit_actual_round == 3               # 实际退出晚于最早退出轮次 2
    assert d.takeover_round == 3
    assert all(v != DEFAULT_REPLICAS for v in _replicas_series(d))
    assert all(rec["replicas_managed"] for rec in d.history)


def test_exit_deferred_until_new_owns_replicas():
    """最早退出轮次到达时新端未在管 -> 顺延，期间副本数绝不回落默认值 1。"""
    d = Drill(DrillConfig(current_replicas=2, target_replicas=5,
                          old_exit_round=1, takeover_deadline_round=10, force_allowed=False))
    d.advance()                                       # new 冲突；退出顺延
    d.advance(old_release={"image": "app:v2", "replicas": 5})
    r3 = d.advance()                                  # 共管 -> 退出 -> 接管
    assert d.old_exit_actual_round == 3
    assert r3["takeover_round"] == 3
    assert _replicas_series(d) == [2, 5, 5]


# ---------------------------------------------------------------- 演练：强制接管 + 旧端发版冲突


def test_force_takeover_then_old_release_conflict_rejected_atomically():
    """强制接管后，旧端一次发布同时声明镜像和副本数，副本数冲突 -> 整次拒绝。"""
    d = Drill(DrillConfig(current_replicas=2, target_replicas=5,
                          old_exit_round=2, takeover_deadline_round=6, force_allowed=True))
    r1 = d.advance()
    assert r1["events"][0]["transferred"] == [REPLICAS]
    assert r1["takeover_round"] == 1                  # 新端独管且目标值生效
    assert r1["spec"]["replicas"] == 5

    r2 = d.advance(old_release={"image": "app:v2", "replicas": 2})  # 改到 new 管理的值
    release = next(e for e in r2["events"] if e["action"] == "release")
    assert release["result"] == "rejected" and release["conflicts"] == [REPLICAS]
    assert r2["spec"]["image"] == "app:v1"            # 镜像也不生效（原子拒绝）
    assert r2["spec"]["replicas"] == 5
    assert d.old_exit_actual_round == 2               # 旧端本轮安全退出

    r3 = d.advance(old_release={"image": "app:v2"})   # 退出后只发镜像 -> 成功
    assert r3["spec"]["image"] == "app:v2"
    assert r3["owners"][REPLICAS] == [NEW]


def test_old_release_with_replicas_after_exit_rejected():
    d = Drill(DrillConfig(current_replicas=2, target_replicas=5,
                          old_exit_round=1, takeover_deadline_round=6, force_allowed=True))
    d.advance()                                       # 强制接管
    d.advance()                                       # 旧端退出
    with pytest.raises(ValueError, match="退出副本数管理"):
        d.advance(old_release={"image": "app:v3", "replicas": 2})


# ---------------------------------------------------------------- 演练：逾期


def test_timeout_revokes_shared_ownership_and_keeps_old_releases():
    """共管状态下逾期：撤掉新端共有权，旧端恢复独管，旧端已生效发布保留。"""
    d = Drill(DrillConfig(current_replicas=2, target_replicas=5,
                          old_exit_round=10, takeover_deadline_round=4, force_allowed=False))
    d.advance()
    d.advance(old_release={"image": "app:v2", "replicas": 5})
    r3 = d.advance()
    assert set(r3["owners"][REPLICAS]) == {OLD, NEW}  # 共管中

    r4 = d.advance()                                  # 到最晚接管轮次仍未独管 -> 逾期
    timeout = next(e for e in r4["events"] if e["action"] == "takeover-timeout")
    assert timeout["revoked_shared_ownership"] is True
    assert r4["timed_out"] is True and r4["takeover_round"] is None
    assert r4["owners"][REPLICAS] == [OLD]            # 旧端恢复独管
    assert r4["spec"]["replicas"] == 5                # 旧端已生效的发布保留
    assert r4["spec"]["image"] == "app:v2"
    assert NEW not in r4["manifests"]                 # 新端退出交接

    r5 = d.advance(old_release={"image": "app:v3"})   # 逾期后旧端照常发版
    assert all(e["actor"] != NEW for e in r5["events"])
    assert r5["spec"]["image"] == "app:v3"


def test_timeout_without_shared_ownership_never_falls_back_to_default():
    """始终冲突且不允许强制：逾期回滚后副本数保持当前值，全程不为 1。"""
    d = Drill(DrillConfig(current_replicas=3, target_replicas=7,
                          old_exit_round=2, takeover_deadline_round=3, force_allowed=False))
    d.advance()
    d.advance()
    r3 = d.advance()
    timeout = next(e for e in r3["events"] if e["action"] == "takeover-timeout")
    assert timeout["revoked_shared_ownership"] is False
    assert r3["owners"][REPLICAS] == [OLD]
    assert _replicas_series(d) == [3, 3, 3]
    assert all(rec["replicas_managed"] for rec in d.history)


# ---------------------------------------------------------------- API 端到端


@pytest.fixture()
def client():
    return TestClient(app)


def _set_config(client, **kw):
    payload = {"current_replicas": 2, "target_replicas": 5, "old_exit_round": 2,
               "takeover_deadline_round": 6, "force_allowed": False,
               "initial_image": "app:v1"}
    payload.update(kw)
    resp = client.put("/config", json=payload)
    assert resp.status_code == 200
    return resp


def test_docs_available(client):
    assert client.get("/docs").status_code == 200
    paths = client.get("/openapi.json").json()["paths"]
    for p in ("/config", "/rounds/advance", "/rounds", "/takeover", "/state"):
        assert p in paths


def test_full_graceful_flow_via_api(client):
    _set_config(client)
    assert client.post("/rounds/advance", json={}).json()["spec"]["replicas"] == 2
    client.post("/rounds/advance", json={"old_release": {"image": "app:v2", "replicas": 5}})
    r3 = client.post("/rounds/advance", json={}).json()
    assert r3["owners"]["spec.replicas"] == [NEW]

    takeover = client.get("/takeover").json()
    assert takeover["takeover_complete"] and takeover["takeover_round"] == 3

    rounds = client.get("/rounds").json()
    assert rounds["total"] == 3
    assert rounds["rounds"][1]["spec"]["image"] == "app:v2"
    assert client.get("/rounds/3").json()["round"] == 3
    assert client.get("/rounds/99").status_code == 404


def test_api_conflict_and_timeout_flow(client):
    _set_config(client, force_allowed=False, old_exit_round=10, takeover_deadline_round=2)
    client.post("/rounds/advance", json={})
    r2 = client.post("/rounds/advance", json={}).json()
    assert r2["timed_out"] is True
    assert client.get("/takeover").json()["note"].startswith("已逾期")


def test_api_release_with_replicas_after_exit_returns_409(client):
    _set_config(client, force_allowed=True, old_exit_round=1)
    client.post("/rounds/advance", json={})           # 强制接管
    client.post("/rounds/advance", json={})           # 旧端退出
    resp = client.post("/rounds/advance", json={"old_release": {"image": "app:v3", "replicas": 2}})
    assert resp.status_code == 409
