"""批量快进（POST /rounds/advance 的 rounds>1）自测。

覆盖：
- 1..100000 轮约束与“多轮 + 发版”互斥（409 且不推进）；
- 批量每一轮的字段值/管理方/事件与逐轮单步完全一致（随机配置差分）；
- 跨截止轮：逾期撤权记在真实截止轮；批量后可继续单步发版；
- 长稳定段 SSA 调用量 O(段数)、历史按帧压缩而不是按轮堆积；
- 老格式读取：GET /rounds、GET /rounds/{n} 与单步同源；
- API 端到端与 /metrics。
"""
from __future__ import annotations

import copy
import json
import random

import pytest
from fastapi.testclient import TestClient

from app.drill import MAX_BATCH_ROUNDS, NEW, OLD, Drill, DrillConfig
from app.main import app
from app.ssa import REPLICAS


# --------------------------------------------------------------------- 直接编排层


def test_batch_requires_no_release_and_does_not_advance():
    d = Drill(DrillConfig())
    with pytest.raises(ValueError, match="不能同时附带 old_release"):
        d.advance(old_release={"image": "app:v2"}, rounds=5)
    assert d.round == 0
    assert len(d.history) == 0
    assert d.engine.apply_calls == 1  # 仅构造时的初始 OLD apply


def test_batch_round_bounds():
    d = Drill(DrillConfig())
    with pytest.raises(ValueError):
        d.advance(rounds=0)
    with pytest.raises(ValueError):
        d.advance(rounds=MAX_BATCH_ROUNDS + 1)
    rec = d.advance(rounds=MAX_BATCH_ROUNDS)  # 不报错即可（长段占用另测）
    assert rec["round"] == MAX_BATCH_ROUNDS
    assert d.round == MAX_BATCH_ROUNDS


def test_batch_last_record_is_terminal_round_with_original_shape():
    d = Drill(DrillConfig(current_replicas=2, target_replicas=5,
                          old_exit_round=3, takeover_deadline_round=6))
    last = d.advance(rounds=10)
    assert last["round"] == 10
    assert last["timed_out"] is True
    assert [e["action"] for e in last["events"]] == []  # 逾期后无任何 actor 事件
    # 末轮记录与归档渲染一致
    assert last == d.history.round_record(10)
    # 截止轮 6 的记录里同时有顺延事件与逾期撤权事件，且文案落在第 6 轮
    r6 = d.history.round_record(6)
    actions = [e["action"] for e in r6["events"]]
    assert "takeover-timeout" in actions
    timeout = next(e for e in r6["events"] if e["action"] == "takeover-timeout")
    assert timeout["revoked_shared_ownership"] is False
    assert "第 6 轮" in timeout["detail"]
    defer = [e for e in r6["events"]
             if e["action"] == "exit-replicas-management" and e["result"] == "deferred"]
    assert defer  # 第 3 轮起每个阈值后轮次都顺延，第 6 轮也有


def test_timeout_event_sits_on_actual_deadline_round_even_inside_batch():
    """截止轮落在批量区间中部时，撤权事件必须属于截止轮而不是末轮。"""
    d = Drill(DrillConfig(current_replicas=3, target_replicas=7,
                          old_exit_round=2, takeover_deadline_round=4, force_allowed=False))
    d.advance(rounds=8)
    r4 = d.history.round_record(4)
    assert any(e["action"] == "takeover-timeout" for e in r4["events"])
    assert r4["timed_out"] is True and r4["owners"][REPLICAS] == [OLD]
    for n in (5, 6, 7, 8):
        rec = d.history.round_record(n)
        assert rec["timed_out"] is True
        assert rec["events"] == []
        assert rec["owners"][REPLICAS] == [OLD]
    assert d.takeover_summary()["timed_out"] is True


def test_batch_cross_deadline_then_continue_with_release():
    """跨截止批量后，值班员仍可单步续发；结果与纯单步参考一致。"""
    cfg = DrillConfig(current_replicas=2, target_replicas=5,
                      old_exit_round=10, takeover_deadline_round=4, force_allowed=False)

    bat = Drill(cfg)
    last = bat.advance(rounds=8)  # 第 4 轮逾期
    assert last["round"] == 8 and last["timed_out"] is True

    ref = Drill(cfg)
    for _ in range(8):
        ref.advance()

    # 批量后第 9 轮旧端只发镜像（逾期后旧端恢复独管，可照常发版）
    r9_bat = bat.advance(old_release={"image": "app:v3"})
    r9_ref = ref.advance(old_release={"image": "app:v3"})
    assert r9_bat == r9_ref
    assert r9_bat["spec"]["image"] == "app:v3"
    assert r9_bat["spec"]["replicas"] == 2
    assert r9_bat["owners"][REPLICAS] == [OLD]
    # 批量区间每一轮也与参考单步一致
    assert bat.history.to_list()[:8] == ref.history.to_list()[:8]


def test_batch_takeover_round_recorded_at_real_round_and_release_after():
    """无强制 + 旧端同值发版前缀后批量：接管发生在真实退出轮，批量后可续发。"""
    cfg = DrillConfig(current_replicas=2, target_replicas=5,
                      old_exit_round=3, takeover_deadline_round=6, force_allowed=False)
    bat = Drill(cfg)
    bat.advance()  # r1 新端冲突被拒
    bat.advance(old_release={"image": "app:v2", "replicas": 5})  # r2 同值声明
    last = bat.advance(rounds=50)  # r3 共管->退出->接管，之后全是稳定重复
    assert last["round"] == 52
    assert bat.takeover_round == 3
    assert bat.old_exit_actual_round == 3
    r3 = bat.history.round_record(3)
    assert r3["takeover_round"] == 3
    assert r3["owners"][REPLICAS] == [NEW]
    assert any(e["action"] == "takeover-complete" for e in r3["events"])
    # r4..r52 的帧与单步同源：抽查首末稳定轮
    r4 = bat.history.round_record(4)
    assert r4["events"][0]["action"] == "apply" and r4["events"][0]["result"] == "applied"
    assert r4["events"][0]["changed"] is False
    # 批量结束后接着只发镜像（旧端已退出副本数管理，发布不带 replicas）
    r53 = bat.advance(old_release={"image": "app:v4"})
    assert r53["spec"]["image"] == "app:v4"
    assert r53["owners"][REPLICAS] == [NEW]
    with pytest.raises(ValueError, match="退出副本数管理"):
        bat.advance(old_release={"image": "app:v5", "replicas": 9})


def test_long_stable_segment_uses_few_ssa_calls_and_compact_history():
    """100000 轮长稳定冲突段：SSA 调用 O(段数)，历史只存少量帧模板。"""
    d = Drill(DrillConfig(current_replicas=2, target_replicas=5,
                          old_exit_round=3, takeover_deadline_round=200_000,
                          force_allowed=False))
    calls_before = d.engine.apply_calls
    last = d.advance(rounds=100_000)
    calls = d.engine.apply_calls - calls_before

    assert last["round"] == 100_000
    assert d.engine.apply_calls <= 6  # 逐轮做会是 100000 次
    stats = d.history.storage_stats()
    assert stats["logical_rounds"] == 100_000
    assert stats["segments"] <= 5
    assert stats["stored_record_templates"] <= 5
    # 压缩后常驻 JSON 远小于逐轮堆积的全量 JSON
    expanded = d.history.expanded_json_bytes()
    assert stats["stored_json_bytes"] < expanded / 100
    assert stats["stored_json_bytes"] < 20_000  # 仅几份模板
    # 抽查远端轮记录仍可按原格式渲染且语义正确
    assert d.history.round_record(99_999)["round"] == 99_999
    assert d.history.round_record(100_000)["spec"]["replicas"] == 2


def test_long_batch_crossing_deadline_call_and_segment_counts():
    d = Drill(DrillConfig(current_replicas=2, target_replicas=5,
                          old_exit_round=3, takeover_deadline_round=50_000))
    calls_before = d.engine.apply_calls
    d.advance(rounds=100_000)
    calls = d.engine.apply_calls - calls_before
    assert calls <= 6
    stats = d.history.storage_stats(expand=True)
    assert stats["logical_rounds"] == 100_000
    assert stats["segments"] == 5  # run[1,2] / r3 / run[4,49999] / r50000超时 / run[50001,100000]
    # 朴素逐轮历史的占用量级（仅统计，证明压缩收益）
    assert stats["expanded_json_bytes"] > 50_000_000


# --------------------------------------------------------------------- 差分：批量 == 逐轮单步


def _naive_prefix(cfg: DrillConfig, steps: int, rng: random.Random) -> Drill:
    d = Drill(cfg)
    for _ in range(steps):
        rel = None
        if rng.random() < 0.5:
            rel = {"image": f"app:v{rng.randint(1, 6)}"}
            if rng.random() < 0.6:
                rel["replicas"] = rng.choice([0, 1, 2, 5, 7, 9])
        try:
            d.advance(old_release=rel)
        except ValueError:
            pass  # 被拒请求不推进
    return d


@pytest.mark.parametrize("seed", range(60))
def test_batch_records_identical_to_single_steps(seed):
    rng = random.Random(seed)
    cfg = DrillConfig(
        current_replicas=rng.choice([0, 1, 2, 3, 5]),
        target_replicas=rng.choice([0, 1, 2, 5, 7]),
        old_exit_round=rng.randint(1, 12),
        takeover_deadline_round=rng.randint(1, 12),
        force_allowed=rng.choice([True, False]),
        initial_image=f"app:v{rng.randint(1, 3)}",
    )
    prefix = rng.randint(0, 14)
    n = rng.randint(1, 60)
    base = _naive_prefix(cfg, prefix, rng)

    ref = copy.deepcopy(base)
    bat = copy.deepcopy(base)
    for _ in range(n):
        ref.advance()
    bat_last = bat.advance(rounds=n)

    ref_json = json.dumps(ref.history.to_list(), ensure_ascii=False, sort_keys=True)
    bat_json = json.dumps(bat.history.to_list(), ensure_ascii=False, sort_keys=True)
    assert bat_json == ref_json
    assert bat.snapshot() == ref.snapshot()
    assert bat.engine.values == ref.engine.values
    assert {k: set(v) for k, v in bat.engine.owners.items()} == \
        {k: set(v) for k, v in ref.engine.owners.items()}
    assert bat.engine.manifests == ref.engine.manifests
    assert bat_last == bat.history.round_record(bat.round)


# --------------------------------------------------------------------- API 端到端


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


def test_api_batch_advances_and_returns_last_record(client):
    _set_config(client, old_exit_round=3, takeover_deadline_round=6)
    resp = client.post("/rounds/advance", json={"rounds": 10})
    assert resp.status_code == 200
    last = resp.json()
    assert last["round"] == 10 and last["timed_out"] is True
    # 原格式单轮/全量查询
    r6 = client.get("/rounds/6").json()
    assert any(e["action"] == "takeover-timeout" for e in r6["events"])
    rounds = client.get("/rounds").json()
    assert rounds["total"] == 10 and len(rounds["rounds"]) == 10
    assert rounds["rounds"][5]["round"] == 6
    assert client.get("/rounds/11").status_code == 404


def test_api_batch_with_release_rejected_and_no_advance(client):
    _set_config(client)
    resp = client.post("/rounds/advance",
                       json={"rounds": 5, "old_release": {"image": "app:v2"}})
    assert resp.status_code == 409
    assert "不能同时附带 old_release" in resp.json()["detail"]
    assert client.get("/state").json()["round"] == 0
    # 被拒后仍可正常单步发版
    ok = client.post("/rounds/advance",
                      json={"old_release": {"image": "app:v2", "replicas": 5}})
    assert ok.status_code == 200 and ok.json()["round"] == 1


def test_api_batch_range_validation(client):
    _set_config(client)
    assert client.post("/rounds/advance", json={"rounds": 0}).status_code == 422
    assert client.post("/rounds/advance", json={"rounds": 100001}).status_code == 422
    assert client.post("/rounds/advance", json={"rounds": "many"}).status_code == 422
    assert client.get("/state").json()["round"] == 0


def test_api_batch_aliases_and_query_param(client):
    _set_config(client, old_exit_round=10, takeover_deadline_round=100)
    r1 = client.post("/rounds/advance", json={"count": 3})
    assert r1.status_code == 200 and r1.json()["round"] == 3
    r2 = client.post("/rounds/advance", json={"steps": 2})
    assert r2.json()["round"] == 5
    r3 = client.post("/rounds/advance?rounds=4", json={})
    assert r3.json()["round"] == 9


def test_api_batch_then_release_continues_and_metrics(client):
    _set_config(client, old_exit_round=2, takeover_deadline_round=6)
    client.post("/rounds/advance", json={})  # r1 冲突
    client.post("/rounds/advance",
                json={"old_release": {"image": "app:v2", "replicas": 5}})  # r2 同值
    batch = client.post("/rounds/advance", json={"rounds": 30}).json()
    assert batch["round"] == 32 and batch["takeover_round"] == 3
    # 批量结束后接着发版（只发镜像）
    rel = client.post("/rounds/advance", json={"old_release": {"image": "app:v3"}})
    assert rel.status_code == 200 and rel.json()["spec"]["image"] == "app:v3"
    m = client.get("/metrics").json()
    assert m["round"] == 33
    assert m["ssa_apply_calls"] >= 1
    assert m["history"]["logical_rounds"] == 33
    assert m["history"]["segments"] <= 12
    # /docs 与 openapi 暴露新参数与指标路由
    assert client.get("/docs").status_code == 200
    paths = client.get("/openapi.json").json()["paths"]
    assert "/metrics" in paths
    props = paths["/rounds/advance"]["post"]["requestBody"][
        "content"]["application/json"]["schema"]
    # $ref 指向 AdvanceIn，schema 中 rounds 约束 1..100000
    schema = client.get("/openapi.json").json()["components"]["schemas"]["AdvanceIn"]
    assert schema["properties"]["rounds"]["minimum"] == 1
    assert schema["properties"]["rounds"]["maximum"] == 100000
