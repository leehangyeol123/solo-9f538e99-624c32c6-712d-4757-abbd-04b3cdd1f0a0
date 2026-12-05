# Deployment SSA 接管演练（ssa-handover-drill）

旧 GitOps 控制器继续负责发镜像，Deployment 的副本数（`spec.replicas`）要移交给新控制器。
本服务用 FastAPI 对**单个 Deployment** 做 Server-Side Apply（SSA）字段所有权演练：
逐轮推进交接，模拟共管、冲突原子拒绝、强制接管与逾期回滚。

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

### 本地运行

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload        # http://localhost:8000/docs
python -m pytest tests/ -v           # 自测
```

## 实现

```
app/ssa.py    极简 SSA 字段所有权引擎（单 Deployment）
app/drill.py  交接编排：每轮五个阶段
app/main.py   FastAPI 路由与请求模型（全部可在 /docs 操作）
tests/        pytest：引擎语义 + 交接/冲突/逾期三条主线 + API 端到端
```

### SSA 引擎语义（app/ssa.py）

- 每个字段记录一组管理方（manager）；**两方声明同值时共管**，值不同即冲突。
- apply 以 manager 的全量 manifest 为单位，**原子**：任一字段与他方管理的值冲突且未
  force，整次 apply 拒绝（旧端一次发布同时声明镜像和副本数时，副本数冲突则镜像也不生效）。
- **force apply 转移冲突字段**的所有权给新管理方。
- manager 的新 manifest 不再包含某字段即放弃管理；字段无人在管时被移除，有效值回落到
  apiserver 默认值（`spec.replicas` 默认为 **1**）——演练层负责防住这种情况。

### 每轮的五个阶段（app/drill.py）

1. **新端 reconcile**：apply 目标副本数（是否 force 由配置决定）。逾期后新端退出交接，不再 apply。
2. **旧端发布**（可选）：一次发布可同时声明镜像和副本数；省略副本数表示沿用旧端当前声明（只发镜像）。
3. **旧端退出副本数管理**：到达“最早退出轮次”后，仅当新端已在管副本数才退出，否则**顺延**——
   保证副本数字段始终有人在管，不会回落到默认值 1。
4. **接管判定**：新端**独管** `spec.replicas` 且**目标值生效**，记接管完成轮次。
5. **逾期处理**：到“最晚接管轮次”仍未完成，则**撤掉新端在交接中取得的共有权**，
   旧端恢复独管，**旧端已生效的发布（镜像、副本数）保留**；每轮结束做不变量检查
   （`spec.replicas` 必须有人在管）。

### API（/docs 可视化操作）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/config` | 设置当前/目标副本数、旧端最早退出轮次、最晚接管轮次、能否强制接管、初始镜像（重置演练） |
| POST | `/rounds/advance` | 推进一轮；可附带旧端发布 `{"old_release":{"image":"app:v2","replicas":5}}` |
| GET | `/state` | 当前字段值、各字段管理方、双方 manifest、退出/接管/逾期状态 |
| GET | `/rounds`、`/rounds/{n}` | 各轮字段值、管理方、发版结果、接管轮次 |
| GET | `/takeover` | 接管是否完成、接管轮次、是否逾期 |
| POST | `/reset` | 按当前配置重置 |

旧端退出副本数管理后，发布中再声明副本数会返回 **409**。

### 典型演练脚本（curl）

```bash
B=http://localhost:8000
# 1) 设置：当前2 目标5，旧端最早第2轮退出，最晚第6轮接管，不允许强制
curl -X PUT $B/config -H 'Content-Type: application/json' -d \
  '{"current_replicas":2,"target_replicas":5,"old_exit_round":2,"takeover_deadline_round":6,"force_allowed":false}'
# 2) 第1轮：新端申请5，与旧端在管的2冲突被拒
curl -X POST $B/rounds/advance -d '{}'
# 3) 第2轮：旧端发布 app:v2 并同值声明副本数5（为共管创造条件）
curl -X POST $B/rounds/advance -H 'Content-Type: application/json' -d \
  '{"old_release":{"image":"app:v2","replicas":5}}'
# 4) 第3轮：新端同值共管 -> 旧端安全退出 -> 新端独管，接管完成
curl -X POST $B/rounds/advance -d '{}'
curl $B/takeover
```

## 实测

### pytest（14 passed）

```
tests/test_drill.py::test_engine_shared_ownership_on_same_value PASSED
tests/test_drill.py::test_engine_conflict_rejects_whole_apply_atomically PASSED
tests/test_drill.py::test_engine_force_transfers_conflicting_field PASSED
tests/test_drill.py::test_engine_unmanaged_field_falls_back_to_default PASSED
tests/test_drill.py::test_graceful_handover_via_comanagement PASSED
tests/test_drill.py::test_exit_deferred_until_new_owns_replicas PASSED
tests/test_drill.py::test_force_takeover_then_old_release_conflict_rejected_atomically PASSED
tests/test_drill.py::test_old_release_with_replicas_after_exit_rejected PASSED
tests/test_drill.py::test_timeout_revokes_shared_ownership_and_keeps_old_releases PASSED
tests/test_drill.py::test_timeout_without_shared_ownership_never_falls_back_to_default PASSED
tests/test_drill.py::test_docs_available PASSED
tests/test_drill.py::test_full_graceful_flow_via_api PASSED
tests/test_drill.py::test_api_conflict_and_timeout_flow PASSED
tests/test_drill.py::test_api_release_with_replicas_after_exit_returns_409 PASSED
======================== 14 passed, 1 warning in 0.35s =========================
```

### 本地 uvicorn + curl 冒烟（三个场景）

**场景一：平滑交接（不允许强制）** —— 当前2/目标5，最早第2轮退出，最晚第6轮接管：

- 第1轮：新端 apply 5 与旧端在管的 2 冲突，整次拒绝；副本数保持 2。
- 第2轮：旧端发布 `app:v2` 并同值声明副本数 5，发布生效；新端尚未在管，旧端退出**顺延**
  （事件：`新端尚未在管副本数，旧端退出顺延；否则 spec.replicas 将无人管理并回落到默认值 1`）。
- 第3轮：新端同值 apply → 共管（`co_managed: ["spec.replicas"]`）→ 旧端安全退出 →
  `takeover-complete`，`takeover_round=3`，`owners: {"spec.replicas": ["new-replicas-controller"]}`。
- 全程副本数 2→5→5，从未回落到 1。

**场景二：强制接管 + 旧端发版冲突** —— 允许强制：

- 第1轮：新端 force apply，`transferred: ["spec.replicas"]`，第1轮即完成接管。
- 第2轮：旧端发布 `app:v2` + 副本数 2 → 副本数与新端管理的 5 冲突，**整次拒绝**，
  镜像保持 `app:v1`；本轮旧端安全退出。
- 第3轮：旧端只发镜像 `app:v2` → 成功；退出后再声明副本数 → **409**。

**场景三：逾期回滚** —— 不允许强制，最晚第4轮接管，旧端第10轮才退出：

- 第3轮进入共管（`owners: [new-replicas-controller, old-gitops]`）。
- 第4轮到最晚轮次仍未独管 → `takeover-timeout`，`revoked_shared_ownership: true`，
  新端共有权被撤、退出交接；旧端恢复独管；`spec` 保持 `{image: app:v2, replicas: 5}`
  （旧端已生效的发布保留）。
- 逾期后旧端照常发版 `app:v3` 成功；`/takeover` 显示 `timed_out: true`、
  `note: 已逾期：接管失败并回滚，旧端恢复独管副本数`。

### Docker 验证说明

本开发沙箱内没有 Docker，**`docker compose up` 未实际执行**；已做的替代验证：

- `docker-compose.yml` 通过 YAML 解析与结构检查（服务、构建、端口、健康检查）；
- `Dockerfile` 静态检查（基础镜像、依赖安装、启动命令）；
- 以与容器内相同的方式（`uvicorn app.main:app`）在本机 8000 端口完成上述冒烟。

## 待补事项

- [ ] 在有 Docker 的环境实际执行 `docker compose up --build` 做一次端到端验证。
- [ ] 状态仅存内存，重启即丢；需要时可加持久化（JSON 快照 / volume）。
- [ ] 仅建模 `spec.image` 与 `spec.replicas` 两个字段；未覆盖嵌套列表按 key 合并
      （如 `containers` 按 name）、更多字段与多 Deployment。
- [ ] 未建模 apiserver 的 dry-run、admission webhook、RBAC；force 仅由配置开关模拟。
- [ ] 旧端发布沿用“上次成功 apply 的声明”，未模拟旧端 git 仓库中声明的持续重试。
- [ ] 单线程逐轮推进，未模拟并发 reconcile 与冲突竞态。
- [ ] 逾期回滚只处理副本数共有权；更复杂的部分回滚策略（如镜像一并回滚）未实现。
- [ ] 未接 CI（建议把 `pytest` 与 `docker compose config` 加入流水线）。
