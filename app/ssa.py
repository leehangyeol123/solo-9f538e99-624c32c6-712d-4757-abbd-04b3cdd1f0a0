"""极简 Server-Side Apply（SSA）字段所有权引擎，建模单个 Deployment。

模拟 Kubernetes SSA 的核心语义：

- 每个字段有一组管理方（manager）。多个 manager 共管同一字段的前提是大家
  声明的值相同；值不同即冲突。
- apply 是原子的：manifest 中任一字段与他方管理的值冲突且未 force，则整次
  apply 被拒绝，已声明的其他字段也不会生效。
- force apply 会把冲突字段的所有权从其他 manager 手中转移过来。
- manager 的新 manifest 不再包含某字段，即放弃该字段的管理权；若此后无人
  在管，字段被移除，有效值回落到 apiserver 默认值（spec.replicas 默认为 1）。
  演练层（drill）负责保证副本数字段在交接期间始终有人在管。
"""
from __future__ import annotations

from dataclasses import dataclass, field as dc_field
from typing import Any

IMAGE = "spec.image"
REPLICAS = "spec.replicas"

#: spec.replicas 缺省时 apiserver 的默认值 —— 交接期间绝不允许回落到它
DEFAULT_REPLICAS = 1


@dataclass
class ApplyResult:
    applied: bool
    changed: bool = False
    conflicts: list[str] = dc_field(default_factory=list)
    transferred: list[str] = dc_field(default_factory=list)
    co_managed: list[str] = dc_field(default_factory=list)
    relinquished: list[str] = dc_field(default_factory=list)
    detail: str = ""


class SSAEngine:
    """单对象（一个 Deployment）的字段所有权状态机。"""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}             # 字段路径 -> 当前有效值
        self.owners: dict[str, set[str]] = {}        # 字段路径 -> 管理方集合
        self.manifests: dict[str, dict[str, Any]] = {}  # manager -> 最近一次成功 apply 的 manifest
        #: 实际进入 apply 状态机的调用次数（含被原子拒绝的调用）。
        #: 批量快进只在边界轮/稳定段代表轮调用，长稳定段该计数应为 O(段数)。
        self.apply_calls = 0

    # ------------------------------------------------------------------ 查询
    def effective(self, field_path: str, default: Any = None) -> Any:
        """字段有效值；无人管理时返回 default（模拟 apiserver 默认值）。"""
        return self.values.get(field_path, default)

    def owners_of(self, field_path: str) -> set[str]:
        return set(self.owners.get(field_path, set()))

    # ------------------------------------------------------------------ apply
    def apply(self, manager: str, manifest: dict[str, Any], force: bool = False) -> ApplyResult:
        """以 SSA 语义应用 manager 的全量 manifest（原子）。

        - 与他方管理值冲突且未 force -> 整次拒绝，状态不变；
        - force -> 冲突字段所有权转移给本 manager；
        - 与他方同值 -> 共管；
        - 上次声明而这次未声明的字段 -> 放弃管理权。
        """
        self.apply_calls += 1
        prev = self.manifests.get(manager, {})
        relinquished = [
            f for f in prev
            if f not in manifest and manager in self.owners.get(f, set())
        ]

        conflicts = sorted(
            f for f, v in manifest.items()
            if (self.owners.get(f, set()) - {manager}) and self.values.get(f) != v
        )
        if conflicts and not force:
            return ApplyResult(
                applied=False,
                conflicts=conflicts,
                detail=f"字段 {conflicts} 与他方管理的值冲突，整次 apply 被原子拒绝",
            )

        changed = False
        transferred: list[str] = []
        for f, v in manifest.items():
            owners = self.owners.setdefault(f, set())
            others = owners - {manager}
            if others and self.values.get(f) != v:
                # force：从他方手中夺走字段所有权
                owners -= others
                transferred.append(f)
                changed = True
            if self.values.get(f) != v:
                changed = True
            self.values[f] = v
            if manager not in owners:
                changed = True
            owners.add(manager)

        for f in relinquished:
            owners = self.owners.get(f)
            if owners is None or manager not in owners:
                continue
            owners.discard(manager)
            changed = True
            if not owners:
                # 无人在管 -> 字段被移除，有效值回落到默认值
                del self.owners[f]
                self.values.pop(f, None)

        self.manifests[manager] = dict(manifest)
        co_managed = sorted(f for f in manifest if len(self.owners.get(f, set())) > 1)
        return ApplyResult(
            applied=True,
            changed=changed,
            transferred=sorted(transferred),
            co_managed=co_managed,
            relinquished=sorted(relinquished),
            detail="applied" if changed else "applied（无变化）",
        )
