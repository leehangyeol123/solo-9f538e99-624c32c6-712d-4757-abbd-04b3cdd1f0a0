"""长稳定段实测：批量快进的 SSA 调用量与历史占用。

用法（在仓库根目录）：
    PYTHONPATH=. python scripts/measure_batch.py

输出三个 100000 轮场景的实测数据，并与逐轮单步（朴素堆积历史）对照：
  A. 长稳定冲突段（全程不跨截止轮）
  B. 批量中段跨越逾期截止轮（第 50000 轮撤权，之后 50000 轮空稳定）
  C. 强制接管后的长稳定段（第 1 轮接管，第 10 轮旧端退出）

另含一个小规模逐轮差分核对（跨截止），确保测量脚本自身的口径与单步一致。
"""
from __future__ import annotations

import json
import sys
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.drill import Drill, DrillConfig  # noqa: E402


def _measure_batch(cfg: DrillConfig, n: int) -> dict:
    d = Drill(cfg)
    calls_base = d.engine.apply_calls  # 构造时的初始 OLD apply
    tracemalloc.start()
    t0 = time.perf_counter()
    last = d.advance(rounds=n)
    elapsed = time.perf_counter() - t0
    cur_kb, peak_kb = (v / 1024 for v in tracemalloc.get_traced_memory())
    tracemalloc.stop()

    stats = d.history.storage_stats(expand=True)
    return {
        "last_round": last["round"],
        "timed_out": last["timed_out"],
        "takeover_round": d.takeover_round,
        "old_exit_actual": d.old_exit_actual_round,
        "batch_ssa_calls": d.engine.apply_calls - calls_base,
        "batch_wall_seconds": round(elapsed, 3),
        "trace_current_kib": round(cur_kb, 1),
        "trace_peak_kib": round(peak_kb, 1),
        "history": stats,
        "segment_summary": d.history.segments(),
    }


def _measure_naive(cfg: DrillConfig, n: int) -> dict:
    """逐轮单步 n 次（旧用法），统计 SSA 调用与朴素历史占用。"""
    d = Drill(cfg)
    calls_base = d.engine.apply_calls
    tracemalloc.start()
    t0 = time.perf_counter()
    for _ in range(n):
        d.advance()
    elapsed = time.perf_counter() - t0
    cur_kb, peak_kb = (v / 1024 for v in tracemalloc.get_traced_memory())
    tracemalloc.stop()
    return {
        "naive_ssa_calls": d.engine.apply_calls - calls_base,
        "naive_wall_seconds": round(elapsed, 3),
        "naive_trace_current_kib": round(cur_kb, 1),
        "naive_trace_peak_kib": round(peak_kb, 1),
        "naive_history_json_bytes": d.history.stored_json_bytes(),
        "naive_history_records": len(d.history),
    }


def _differential_check() -> None:
    """跨截止小批量：批量与逐轮的全量记录必须一致。"""
    cfg = DrillConfig(current_replicas=2, target_replicas=5,
                       old_exit_round=3, takeover_deadline_round=12)
    n = 300
    bat = Drill(cfg)
    bat.advance(rounds=n)
    ref = Drill(cfg)
    for _ in range(n):
        ref.advance()
    assert bat.history.to_list() == ref.history.to_list(), "差分不一致"
    assert bat.snapshot() == ref.snapshot()
    print(f"[differential] n={n} 跨截止（deadline=12）逐轮记录完全一致：OK")


def main() -> None:
    _differential_check()

    scenarios = [
        ("A 长稳定冲突段(不跨截止)",
         DrillConfig(current_replicas=2, target_replicas=5,
                      old_exit_round=3, takeover_deadline_round=200_000, force_allowed=False),
         100_000),
        ("B 中段跨逾期截止(deadline=50000)",
         DrillConfig(current_replicas=2, target_replicas=5,
                      old_exit_round=3, takeover_deadline_round=50_000, force_allowed=False),
         100_000),
        ("C 强制接管后长稳定(exit=10)",
         DrillConfig(current_replicas=2, target_replicas=5,
                      old_exit_round=10, takeover_deadline_round=100_000, force_allowed=True),
         100_000),
    ]

    report: dict[str, dict] = {}
    for name, cfg, n in scenarios:
        batch = _measure_batch(cfg, n)
        naive = _measure_naive(cfg, min(n, 100_000))
        report[name] = {"batch": batch, "naive_single_step": naive}
        h = batch["history"]
        print("\n" + "=" * 78)
        print(f"场景 {name}  n={n}")
        print("-" * 78)
        print(f"末轮: round={batch['last_round']} takeover_round={batch['takeover_round']} "
              f"timed_out={batch['timed_out']} old_exit_actual={batch['old_exit_actual']}")
        print(f"SSA apply 调用量: 批量={batch['batch_ssa_calls']} 次  "
              f"逐轮单步={naive['naive_ssa_calls']} 次  "
              f"(下降 {naive['naive_ssa_calls'] / max(batch['batch_ssa_calls'], 1):.0f}x)")
        print(f"耗时: 批量={batch['batch_wall_seconds']}s  逐轮={naive['naive_wall_seconds']}s")
        print(f"历史逻辑轮数={h['logical_rounds']}  压缩段数={h['segments']} "
              f"(其中 run 段 {h['compressed_runs']})  留存模板={h['stored_record_templates']}")
        print(f"历史 JSON 占用: 压缩常驻={h['stored_json_bytes']:,} B  "
              f"全量展开(=朴素堆积)={h['expanded_json_bytes']:,} B  "
              f"压缩比={h.get('compression_ratio')}x")
        print(f"tracemalloc 存活: 批量归档={batch['trace_current_kib']:.1f} KiB "
              f"朴素历史={naive['naive_trace_current_kib']:.1f} KiB")
        print("段区间:", ", ".join(
            f"[{s['lo']}..{s['hi']}{'*' if s['compressed'] else ''}]"
            for s in batch["segment_summary"]))

    out = Path(__file__).with_name("measure_results.json")
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n机器可读结果已写入 {out}")


if __name__ == "__main__":
    main()
