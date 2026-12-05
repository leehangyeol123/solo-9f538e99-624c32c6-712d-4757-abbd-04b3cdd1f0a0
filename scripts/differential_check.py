"""批量快进 vs 逐轮单步 的全量差分核对（可重复运行）。

用法：
    PYTHONPATH=. python scripts/differential_check.py

对随机配置与随机单步前缀（含随机旧端发版、被拒请求），分别构造：
- ref：同一初始状态后逐轮 ``advance()`` n 次；
- bat：同一初始状态后一次 ``advance(rounds=n)``。
断言两边每一轮的完整记录（字段值/管理方/事件）、终态快照与 SSA 引擎内部
状态完全一致，并统计批量路径的 SSA 调用量。末尾另跑 5 个 100000 轮定向用例。
"""
from __future__ import annotations

import copy
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.drill import Drill, DrillConfig  # noqa: E402


def naive_prefix(cfg: DrillConfig, steps: int, rng: random.Random) -> Drill:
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
            pass  # 被拒请求不推进，与 API 语义一致
    return d


def _records_json(d: Drill) -> str:
    return json.dumps(d.history.to_list(), ensure_ascii=False, sort_keys=True)


def check_case(cfg: DrillConfig, prefix: int, n: int, rng: random.Random, label: str) -> bool:
    base = naive_prefix(cfg, prefix, rng)
    ref = copy.deepcopy(base)
    bat = copy.deepcopy(base)

    for _ in range(n):
        ref.advance()
    bat_rec = bat.advance(rounds=n)

    if _records_json(ref) != _records_json(bat):
        ref_list = ref.history.to_list()
        bat_list = bat.history.to_list()
        print(f"[FAIL] {label}: record mismatch, len ref={len(ref_list)} bat={len(bat_list)}")
        for i, (a, b) in enumerate(zip(ref_list, bat_list)):
            if a != b:
                print("  first diff at round", i + 1)
                print("  ref:", json.dumps(a, ensure_ascii=False)[:800])
                print("  bat:", json.dumps(b, ensure_ascii=False)[:800])
                break
        return False

    if ref.snapshot() != bat.snapshot():
        print(f"[FAIL] {label}: snapshot mismatch")
        return False

    if (
        ref.engine.values != bat.engine.values
        or {k: set(v) for k, v in ref.engine.owners.items()}
        != {k: set(v) for k, v in bat.engine.owners.items()}
        or ref.engine.manifests != bat.engine.manifests
    ):
        print(f"[FAIL] {label}: engine state mismatch")
        return False

    if bat_rec != bat.history.round_record(bat.round):
        print(f"[FAIL] {label}: returned last record mismatch")
        return False

    ref_calls = ref.engine.apply_calls - base.engine.apply_calls
    bat_calls = bat.engine.apply_calls - base.engine.apply_calls
    if bat_calls > n + 2:
        print(f"[FAIL] {label}: batch SSA calls {bat_calls} too high for n={n}")
        return False

    print(f"[OK] {label}: prefix={prefix} n={n} rounds={bat.round} "
          f"ssa naive={ref_calls} batch={bat_calls} segments={len(bat.history._segments)}")
    return True


def main() -> int:
    rng = random.Random(20261205)
    failures = 0
    for case in range(400):
        cfg = DrillConfig(
            current_replicas=rng.choice([0, 1, 2, 3, 5]),
            target_replicas=rng.choice([0, 1, 2, 5, 7]),
            old_exit_round=rng.randint(1, 12),
            takeover_deadline_round=rng.randint(1, 12),
            force_allowed=rng.choice([True, False]),
            initial_image=f"app:v{rng.randint(1, 3)}",
        )
        if not check_case(cfg, rng.randint(0, 14), rng.randint(1, 60), rng, f"case{case}"):
            failures += 1
            if failures > 3:
                break

    big_cases = [
        (DrillConfig(2, 5, 3, 50_000, False), 0, 100_000, "long-cross-deadline"),
        (DrillConfig(2, 5, 3, 200_000, False), 0, 100_000, "long-conflict-stable"),
        (DrillConfig(2, 5, 10, 100_000, True), 0, 100_000, "long-force-takeover"),
        (DrillConfig(5, 5, 3, 6, False), 0, 100_000, "same-value-comanage"),
        (DrillConfig(2, 5, 10, 4, False), 0, 8, "short-timeout-window"),
    ]
    for cfg, prefix, n, label in big_cases:
        if not check_case(cfg, prefix, n, rng, label):
            failures += 1

    print("\n=== RESULT:", "ALL PASS" if failures == 0 else f"{failures} FAILURES", "===")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
