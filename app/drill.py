"""交接演练编排：把 Deployment 的 spec.replicas 从旧 GitOps 控制器移交给新控制器。

每轮（round）按固定顺序推进五个阶段：

1. 新端 reconcile：apply 目标副本数（force 与否由配置决定）。逾期后新端退出交接。
2. 旧端发布（可选）：一次发布可同时声明镜像和副本数；改到他方管理的值时整次拒绝。
3. 旧端退出副本数管理：到达配置的最早退出轮次后，仅当新端已在管副本数才退出，
   否则顺延 —— 保证字段不会无人管理而回落到默认值 1。
4. 接管判定：新端独管 spec.replicas 且目标值生效，记接管完成轮次。
5. 逾期处理：到最晚接管轮次仍未完成，则撤掉新端在交接中取得的共有权，
   旧端恢复独管，旧端已生效的发布（镜像、副本数）保留。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from .history import RoundArchive
from .ssa import DEFAULT_REPLICAS, IMAGE, REPLICAS, SSAEngine

OLD = "old-gitops"
NEW = "new-replicas-controller"
DRILL = "drill"

#: 批量快进一次允许的最大无发布轮数（与 API 约束一致）
MAX_BATCH_ROUNDS = 100_000


@dataclass
class DrillConfig:
    current_replicas: int = 2        # 当前副本数（旧端在管的起始值）
    target_replicas: int = 5         # 目标副本数（新端要接管到的值）
    old_exit_round: int = 3          # 旧端最早退出副本数管理的轮次
    takeover_deadline_round: int = 6  # 最晚接管轮次
    force_allowed: bool = False      # 是否允许新端强制接管
    initial_image: str = "app:v1"    # 初始镜像（旧端在管）


class Drill:
    def __init__(self, config: DrillConfig) -> None:
        self.config = config
        self.engine = SSAEngine()
        self.round = 0
        self.takeover_round: int | None = None
        self.timed_out = False
        self.old_exit_actual_round: int | None = None
        # 压缩归档：单步轮存完整记录；批量稳定段按帧合并，读时按原格式渲染
        self.history = RoundArchive()
        # 初始状态：旧 GitOps 控制器管理镜像和副本数
        self.engine.apply(OLD, {IMAGE: config.initial_image, REPLICAS: config.current_replicas})

    # ------------------------------------------------------------------ 属性
    @property
    def old_exited(self) -> bool:
        return self.old_exit_actual_round is not None

    # ------------------------------------------------------------------ 推进
    def advance(
        self,
        old_release: dict[str, Any] | None = None,
        rounds: int = 1,
    ) -> dict[str, Any]:
        """推进 ``rounds`` 轮并返回末轮记录。

        - ``rounds == 1``（默认）：与单步推进完全一致，可附带 ``old_release``
          （形如 ``{"image": "app:v2", "replicas": 5|None}``）；
        - ``rounds > 1``：一次推进 1..100000 个**无发布**连续轮，走批量快进，
          返回末轮记录。多轮与发版同时出现时抛 ``ValueError``（路由映射 409），
          且在任何状态变更之前拒绝。
        """
        if (
            not isinstance(rounds, int)
            or isinstance(rounds, bool)
            or not (1 <= rounds <= MAX_BATCH_ROUNDS)
        ):
            raise ValueError(
                f"推进轮数 rounds 必须是 1..{MAX_BATCH_ROUNDS} 的整数，收到 {rounds!r}"
            )
        if old_release is not None and rounds > 1:
            raise ValueError(
                f"批量推进 {rounds} 轮只支持无发布轮：多轮推进不能同时附带 old_release；"
                "请去掉 old_release 后重试，或把 rounds 设为 1 进行单步发版"
            )
        if (
            old_release is not None
            and old_release.get("replicas") is not None
            and self.old_exited
        ):
            raise ValueError(
                f"旧端已于第 {self.old_exit_actual_round} 轮退出副本数管理，"
                f"发布中不能再声明 {REPLICAS}"
            )

        if rounds == 1:
            record = self._step_once(old_release)
            self.history.add_record(record)
            return record
        return self._advance_batch(rounds)

    def _step_once(self, old_release: dict[str, Any] | None) -> dict[str, Any]:
        """推进恰好一轮（五个阶段），返回该轮原始记录；不负责写历史。

        单步路径与批量路径的边界轮/代表轮都调用本方法，因此批量中每一轮的
        字段值、管理方与事件都与逐轮调用完全同源。
        """
        self.round += 1
        r = self.round
        cfg = self.config
        events: list[dict[str, Any]] = []

        # 阶段 1：新端 reconcile（逾期后新端已退出交接，不再 apply）
        if not self.timed_out:
            res = self.engine.apply(NEW, {REPLICAS: cfg.target_replicas}, force=cfg.force_allowed)
            events.append({
                "actor": NEW,
                "action": "apply",
                "manifest": {REPLICAS: cfg.target_replicas},
                "force": cfg.force_allowed,
                "result": "applied" if res.applied else "rejected",
                "changed": res.changed,
                "conflicts": res.conflicts,
                "transferred": res.transferred,
                "co_managed": res.co_managed,
                "detail": res.detail,
            })

        # 阶段 2：旧端发布（可选）。未显式给出 replicas 时沿用旧端当前声明，
        # 即“只发镜像”不会在交接前意外摘掉副本数字段。
        if old_release is not None:
            manifest = dict(self.engine.manifests.get(OLD, {}))
            manifest[IMAGE] = old_release["image"]
            if old_release.get("replicas") is not None:
                manifest[REPLICAS] = old_release["replicas"]
            res = self.engine.apply(OLD, manifest, force=False)
            events.append({
                "actor": OLD,
                "action": "release",
                "manifest": manifest,
                "force": False,
                "result": "applied" if res.applied else "rejected",
                "changed": res.changed,
                "conflicts": res.conflicts,
                "co_managed": res.co_managed,
                "relinquished": res.relinquished,
                "detail": res.detail,
            })

        # 阶段 3：旧端退出副本数管理（新端未在管则顺延，防止回落默认值 1）
        if not self.timed_out and not self.old_exited and r >= cfg.old_exit_round:
            old_manifest = self.engine.manifests.get(OLD, {})
            if REPLICAS not in old_manifest:
                self.old_exit_actual_round = r
                events.append({
                    "actor": OLD,
                    "action": "exit-replicas-management",
                    "result": "exited",
                    "detail": "旧端声明中已不含副本数字段",
                })
            elif NEW in self.engine.owners_of(REPLICAS):
                new_manifest = {f: v for f, v in old_manifest.items() if f != REPLICAS}
                res = self.engine.apply(OLD, new_manifest)
                self.old_exit_actual_round = r
                events.append({
                    "actor": OLD,
                    "action": "exit-replicas-management",
                    "result": "exited",
                    "relinquished": res.relinquished,
                    "detail": "新端已在管副本数，旧端安全退出",
                })
            else:
                events.append({
                    "actor": OLD,
                    "action": "exit-replicas-management",
                    "result": "deferred",
                    "detail": (
                        "新端尚未在管副本数，旧端退出顺延；"
                        f"否则 {REPLICAS} 将无人管理并回落到默认值 {DEFAULT_REPLICAS}"
                    ),
                })

        # 阶段 4：接管判定 —— 新端独管且目标值生效才算接管
        if (
            self.takeover_round is None
            and self.engine.owners_of(REPLICAS) == {NEW}
            and self.engine.effective(REPLICAS) == cfg.target_replicas
        ):
            self.takeover_round = r
            events.append({
                "actor": DRILL,
                "action": "takeover-complete",
                "detail": f"新端独管 {REPLICAS}={cfg.target_replicas}（目标值已生效），接管完成",
            })

        # 阶段 5：逾期处理 —— 撤掉新端共有权，旧端恢复独管，保留旧端已生效发布
        if (
            self.takeover_round is None
            and not self.timed_out
            and r >= cfg.takeover_deadline_round
        ):
            self.timed_out = True
            had_shared = NEW in self.engine.owners_of(REPLICAS)
            self.engine.owners.get(REPLICAS, set()).discard(NEW)
            self.engine.manifests.pop(NEW, None)  # 新端退出交接
            old_manifest = self.engine.manifests.setdefault(OLD, {})
            if REPLICAS not in old_manifest:
                # 防御：旧端声明理应仍含副本数（旧端退出即意味着接管已完成）
                old_manifest[REPLICAS] = self.engine.effective(REPLICAS, cfg.current_replicas)
            self.engine.values[REPLICAS] = old_manifest[REPLICAS]
            self.engine.owners.setdefault(REPLICAS, set()).add(OLD)
            events.append({
                "actor": DRILL,
                "action": "takeover-timeout",
                "revoked_shared_ownership": had_shared,
                "detail": (
                    f"第 {r} 轮达到最晚接管轮次仍未完成接管：撤掉新端在交接中取得的共有权，"
                    "旧端恢复独管副本数，旧端已生效的发布保留"
                ),
            })

        # 不变量检查：副本数字段必须始终有人在管
        if not self.engine.owners_of(REPLICAS):
            events.append({
                "actor": DRILL,
                "action": "safety-violation",
                "detail": f"{REPLICAS} 无人管理，将回落默认值 {DEFAULT_REPLICAS} —— 不应发生",
            })

        record = {"round": r, "events": events, **self.snapshot()}
        return record

    # ------------------------------------------------------------------ 批量快进
    def _new_apply_will_change(self) -> bool:
        """预测下一轮阶段 1 的 NEW apply 是否是“一次性状态变化”。

        稳定重复轮里该 apply 的结果逐轮相同（被拒则始终被拒；同值无变化则
        始终 applied（无变化）），只有首次转移/首次共管这类轮次的帧与后续不同。
        判定与 ``SSAEngine.apply`` 的 changed/conflicts 逻辑保持一致。
        """
        if self.timed_out:
            return False  # 逾期后新端不再 apply
        target = self.config.target_replicas
        owners = self.engine.owners_of(REPLICAS)
        current = self.engine.effective(REPLICAS)
        if self.config.force_allowed:
            others = owners - {NEW}
            if others and current != target:
                return True  # force 转移冲突字段所有权
            return current != target or NEW not in owners
        others = owners - {NEW}
        if others and current != target:
            return False  # 非 force：整次原子拒绝，状态不变且后续每轮同样拒绝
        return current != target or NEW not in owners

    def _next_boundary_round(self, r: int) -> int | None:
        """返回当前轮 r（已结束）之后、第一个“帧会发生变化”的绝对轮号。

        无发布的批量时间线里，帧边界只可能来自：
        1. 下一轮 NEW reconcile 的一次性生效（首次共管/force 转移）—— r+1；
        2. 旧端退出阈值轮 ``old_exit_round``（首次执行退出判定）；
        3. 逾期截止轮 ``takeover_deadline_round``（接管判定/逾期撤权）。
        其余连续轮的 events 与轮末快照（除轮号）完全相同，可压缩为一个稳定段。
        """
        candidates: list[int] = []
        if self._new_apply_will_change():
            candidates.append(r + 1)
        if not self.timed_out and not self.old_exited and self.config.old_exit_round > r:
            candidates.append(self.config.old_exit_round)
        if (
            self.takeover_round is None
            and not self.timed_out
            and self.config.takeover_deadline_round > r
        ):
            candidates.append(self.config.takeover_deadline_round)
        return min(candidates) if candidates else None

    def _advance_batch(self, n: int) -> dict[str, Any]:
        """一次推进 n 个无发布轮，返回末轮记录。

        策略：逐段跳跃。每个边界轮调用真实的 ``_step_once``（真实执行 SSA 与
        五个阶段，退出顺延/逾期撤权落在真实轮次）；每段稳定连续轮只让段首轮
        真实步进一次以取得与单步同源的帧模板，其余轮次只推进轮号计数器并把
        帧模板登记进 ``RoundArchive``。因此 SSA 调用量与历史段数都是 O(边界)，
        而任意轮的记录仍可按原格式渲染，且与逐轮单步结果一致（见
        tests/test_batch.py 的逐轮差分测试）。
        """
        target = self.round + n
        while self.round < target:
            r = self.round
            boundary = self._next_boundary_round(r)

            if boundary == r + 1:
                # 下一轮本身就是边界（一次性 apply / 退出阈值 / 截止轮）：
                # 走完整单步逻辑，落一条不可压缩的完整记录。
                record = self._step_once(None)
                self.history.add_record(record)
                continue

            # r+1 起是一段帧相同的稳定轮；先真实步进段首轮取得模板
            # （这是本段唯一一次 SSA apply），再把 [r+1, run_end] 压缩登记。
            record = self._step_once(None)
            lo = self.round  # == r + 1
            if boundary is None or boundary > target:
                run_end = target
            else:
                run_end = min(target, boundary - 1)
            if run_end == lo:
                self.history.add_record(record)
            else:
                self.history.add_run(lo, run_end, record)
                self.round = run_end

        return self.history.round_record(target)

    # ------------------------------------------------------------------ 观测
    def metrics(self) -> dict[str, Any]:
        """批量优化的运行指标：SSA 实际调用量与历史压缩占用。"""
        return {
            "round": self.round,
            "takeover_complete": self.takeover_round is not None,
            "takeover_round": self.takeover_round,
            "timed_out": self.timed_out,
            "old_exit_actual_round": self.old_exit_actual_round,
            "ssa_apply_calls": self.engine.apply_calls,
            "history": self.history.storage_stats(),
        }

    # ------------------------------------------------------------------ 快照
    def snapshot(self) -> dict[str, Any]:
        cfg = self.config
        return {
            "round": self.round,
            "spec": {
                "image": self.engine.effective(IMAGE),
                "replicas": self.engine.effective(REPLICAS, DEFAULT_REPLICAS),
            },
            "owners": {f: sorted(o) for f, o in sorted(self.engine.owners.items())},
            "manifests": {m: dict(mf) for m, mf in sorted(self.engine.manifests.items())},
            "takeover_complete": self.takeover_round is not None,
            "takeover_round": self.takeover_round,
            "timed_out": self.timed_out,
            "new_active": not self.timed_out,
            "old_exit": {
                "earliest_round": cfg.old_exit_round,
                "actual_round": self.old_exit_actual_round,
                "exited": self.old_exited,
            },
            "replicas_managed": bool(self.engine.owners_of(REPLICAS)),
            "config": asdict(cfg),
        }

    def takeover_summary(self) -> dict[str, Any]:
        cfg = self.config
        if self.takeover_round is not None:
            note = f"接管已于第 {self.takeover_round} 轮完成"
        elif self.timed_out:
            note = "已逾期：接管失败并回滚，旧端恢复独管副本数"
        else:
            note = "交接进行中"
        return {
            "takeover_complete": self.takeover_round is not None,
            "takeover_round": self.takeover_round,
            "deadline_round": cfg.takeover_deadline_round,
            "timed_out": self.timed_out,
            "replicas": self.engine.effective(REPLICAS, DEFAULT_REPLICAS),
            "target_replicas": cfg.target_replicas,
            "replicas_owners": sorted(self.engine.owners_of(REPLICAS)),
            "note": note,
        }
