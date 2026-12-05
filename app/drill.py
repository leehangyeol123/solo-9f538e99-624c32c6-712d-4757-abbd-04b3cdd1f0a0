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

from .ssa import DEFAULT_REPLICAS, IMAGE, REPLICAS, SSAEngine

OLD = "old-gitops"
NEW = "new-replicas-controller"
DRILL = "drill"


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
        self.history: list[dict[str, Any]] = []
        # 初始状态：旧 GitOps 控制器管理镜像和副本数
        self.engine.apply(OLD, {IMAGE: config.initial_image, REPLICAS: config.current_replicas})

    # ------------------------------------------------------------------ 属性
    @property
    def old_exited(self) -> bool:
        return self.old_exit_actual_round is not None

    # ------------------------------------------------------------------ 推进
    def advance(self, old_release: dict[str, Any] | None = None) -> dict[str, Any]:
        """推进一轮。old_release 形如 {"image": "app:v2", "replicas": 5|None}。"""
        if (
            old_release is not None
            and old_release.get("replicas") is not None
            and self.old_exited
        ):
            raise ValueError(
                f"旧端已于第 {self.old_exit_actual_round} 轮退出副本数管理，"
                f"发布中不能再声明 {REPLICAS}"
            )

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
        self.history.append(record)
        return record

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
