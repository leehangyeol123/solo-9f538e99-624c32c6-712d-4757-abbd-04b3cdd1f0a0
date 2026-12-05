"""轮次历史的压缩归档：批量推进时“只差轮号”的连续轮次只存一份帧模板。

对外仍然表现为**按轮次排列的原始记录序列**：

- ``len(archive)`` == 已推进的总轮数（含批量跳过的稳定轮）；
- ``archive[n - 1]`` / ``archive.round_record(n)`` 返回第 n 轮的完整记录，
  结构与单步 ``Drill.advance()`` 返回并写入历史的记录完全一致；
- ``iter(archive)`` / ``archive.to_list()`` 可导出全量记录（``GET /rounds`` 用）。

内部把连续且“帧相同”的轮次合并成一个段（segment）：段内所有轮次的
events 与轮末快照除顶层 ``round`` 外完全一致（由 Drill 的批量规划器保证：
只有跨越状态/事件边界时才落一个真实单步记录，稳定段只取首轮真实记录做模板）。
因此 100000 个稳定轮只占用 O(边界数 + 稳定段数) 份模板，而不是 100000 份
完整快照。
"""
from __future__ import annotations

import copy
import json
from bisect import bisect_left
from typing import Any, Iterator


class RoundArchive:
    """按绝对轮号存放记录；相同帧的连续轮次压缩为一个 run 段。"""

    def __init__(self) -> None:
        # 每段：{"lo": 首轮转号(含), "hi": 末轮转号(含), "record": 帧模板}
        # 单轮记录是 lo == hi 的段；run 段的模板取该段首轮的真实记录。
        self._segments: list[dict[str, Any]] = []
        #: 各段 hi 的有序列表，用于按轮号二分定位
        self._hi: list[int] = []

    # ------------------------------------------------------------------ 写入
    def add_record(self, record: dict[str, Any]) -> None:
        """追加一个单轮（边界轮 / 单步推进）的完整记录。"""
        r = int(record["round"])
        self._append_segment(r, r, record)

    def add_run(self, lo: int, hi: int, template: dict[str, Any]) -> None:
        """登记一个连续稳定段 [lo, hi]，所有轮次以 ``template`` 为帧模板。"""
        lo, hi = int(lo), int(hi)
        if lo > hi:
            raise ValueError(f"非法的轮次段区间: [{lo}, {hi}]")
        if int(template.get("round")) != lo:
            raise ValueError(
                f"稳定段模板轮号必须等于段首 {lo}，实际为 {template.get('round')}"
            )
        self._append_segment(lo, hi, template)

    def _append_segment(self, lo: int, hi: int, record: dict[str, Any]) -> None:
        if self._segments and lo != self._segments[-1]["hi"] + 1:
            raise ValueError(
                f"轮次段不连续：上一段止于 {self._segments[-1]['hi']}，"
                f"新段始于 {lo}"
            )
        self._segments.append({"lo": lo, "hi": hi, "record": record})
        self._hi.append(hi)

    # ------------------------------------------------------------------ 读取
    def __len__(self) -> int:
        return self._hi[-1] if self._hi else 0

    def _segment_index(self, n: int) -> int:
        if not self._hi:
            raise IndexError("历史为空")
        idx = bisect_left(self._hi, n)
        if idx >= len(self._segments) or n < self._segments[idx]["lo"]:
            raise IndexError(f"第 {n} 轮不在历史范围内（当前共 {len(self)} 轮）")
        return idx

    def round_record(self, n: int) -> dict[str, Any]:
        """渲染第 n 轮（1-based 绝对轮号）的原始格式记录。"""
        n = int(n)
        idx = self._segment_index(n)
        seg = self._segments[idx]
        record = copy.deepcopy(seg["record"])
        # 模板可能来自段首；轮号是段内唯一逐轮变化的字段（记录为扁平结构，
        # snapshot 的 round 已通过 **snapshot() 展开到顶层）。
        record["round"] = n
        return record

    def __getitem__(self, index: int | slice) -> dict[str, Any] | list[dict[str, Any]]:
        if isinstance(index, slice):
            return [self.round_record(i + 1) for i in range(index.indices(len(self)))]
        if index < 0:
            index += len(self)
        return self.round_record(index + 1)

    def __iter__(self) -> Iterator[dict[str, Any]]:
        for n in range(1, len(self) + 1):
            yield self.round_record(n)

    def to_list(self) -> list[dict[str, Any]]:
        """导出全部轮次记录（原格式 list，供 GET /rounds）。"""
        return list(self)

    # ------------------------------------------------------------------ 占用统计
    def segments(self) -> list[dict[str, Any]]:
        """压缩段的只读摘要（不含记录体）。"""
        return [
            {"lo": s["lo"], "hi": s["hi"], "rounds": s["hi"] - s["lo"] + 1,
             "compressed": s["hi"] > s["lo"]}
            for s in self._segments
        ]

    def stored_json_bytes(self) -> int:
        """常驻保留的段模板序列化字节数（压缩后历史占用的代理指标）。"""
        payload = [
            {"lo": s["lo"], "hi": s["hi"], "record": s["record"]}
            for s in self._segments
        ]
        return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def expanded_json_bytes(self) -> int:
        """若把每一轮都展开成完整记录，全量历史的序列化字节数（朴素堆积的占用）。"""
        total = 0
        for n in range(1, len(self) + 1):
            total += len(
                json.dumps(self.round_record(n), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
        return total

    def storage_stats(self, expand: bool = False) -> dict[str, Any]:
        stats: dict[str, Any] = {
            "logical_rounds": len(self),
            "segments": len(self._segments),
            "compressed_runs": sum(1 for s in self._segments if s["hi"] > s["lo"]),
            "stored_record_templates": len(self._segments),
            "stored_json_bytes": self.stored_json_bytes(),
        }
        if expand:
            stats["expanded_json_bytes"] = self.expanded_json_bytes()
            if stats["stored_json_bytes"]:
                stats["compression_ratio"] = round(
                    stats["expanded_json_bytes"] / stats["stored_json_bytes"], 2
                )
        return stats
