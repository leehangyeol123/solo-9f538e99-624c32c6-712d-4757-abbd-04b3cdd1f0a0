# Deployment SSA 接管演练（ssa-handover-drill）

旧 GitOps 控制器继续负责发镜像，Deployment 的副本数（`spec.replicas`）要移交给新控制器。
本服务用 FastAPI 对**单个 Deployment** 做 Server-Side Apply（SSA）字段所有权演练：
逐轮推进交接，模拟共管、冲突原子拒绝、强制接管与逾期回滚。

针对“旧端长时间不发版、值班员要跑过整个交接窗口”的场景，`POST /rounds/advance`
支持一次推进 **1..100000 个无发布轮**（`rounds` 参数）并直接返回**末轮记录**；
多轮与发版互斥（违反返回 409 且不推进）。批量路径与单步**同源**：每一轮的字段值、
管理方、事件都与逐轮推进完全一致，退出顺延与逾期撤权都记在实际发生的轮次；
批量内部对“只差轮号”的连续稳定轮做**段跳跃 + 帧压缩归档**，不逐轮做 SSA、
历史也不按轮堆积。老客户端的单步推进与 `/rounds`、`/rounds/{n}` 原格式查询完全不变。

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

容器启动后可直接在 Swagger UI 里操作；命令行版演示脚本：

```bash
bash scripts/demo_api.sh http://localhost:8000
```

### 本地运行

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload        # http://localhost:8000/docs
python -m pytest tests/ -v           # 自测（87 passed）
PYTHONPATH=. python scripts/measure_batch.py        # 长稳定段 SSA 调用量/历史占用实测
PYTHONPATH=. python scripts/differential_check.py   # 批量 vs 逐轮 400 组差分
```

## 实现

```
app/ssa.py       极简 SSA 字段所有权引擎（单 Deployment），带 apply 调用计数
app/history.py   RoundArchive：连续同帧轮次的 run-length 压缩归档，读时按原格式渲染
app/drill.py     交接编排：每轮五个阶段；单步 _step_once 与批量 _advance_batch 同源
app/main.py      FastAPI 路由与请求模型（rounds 批量参数、/metrics，全部可在 /docs 操作）
scripts/         demo_api.sh（HTTP 演示）、measure_batch.py（占用实测）、differential_check.py（差分）
tests/           test_drill.py 原有 14 个引擎/主线/API 测试；test_batch.py 新增 73 个批量测试
```

### SSA 引擎语义（app/ssa.py）

- 每个字段记录一组管理方（manager）；**两方声明同值时共管**，值不同即冲突。
- apply 以 manager 的全量 manifest 为单位，**原子**：任一字段与他方管理的值冲突且未
  force，整次 apply 拒绝（旧端一次发布同时声明镜像和副本数时，副本数冲突则镜像也不生效）。
- **force apply 转移冲突字段**的所有权给新管理方。
- manager 的新 manifest 不再包含某字段即放弃管理；字段无人在管时被移除，有效值回落到
  apiserver 默认值（`spec.replicas` 默认为 **1**）——演练层负责防住这种情况。
- `SSAEngine.apply_calls` 统计实际进入 apply 状态机的调用次数（含被原子拒绝的调用），
  供 `/metrics` 与实测脚本核对“SSA 调用量”。

### 每轮的五个阶段（app/drill.py）

1. **新端 reconcile**：apply 目标副本数（是否 force 由配置决定）。逾期后新端退出交接，不再 apply。
2. **旧端发布**（可选）：一次发布可同时声明镜像和副本数；省略副本数表示沿用旧端当前声明（只发镜像）。
3. **旧端退出副本数管理**：到达“最早退出轮次”后，仅当新端已在管副本数才退出，否则**顺延**——
   保证副本数字段始终有人在管，不会回落到默认值 1。
4. **接管判定**：新端**独管** `spec.replicas` 且**目标值生效**，记接管完成轮次。
5. **逾期处理**：到“最晚接管轮次”仍未完成，则**撤掉新端在交接中取得的共有权**，
   旧端恢复独管，**旧端已生效的发布（镜像、副本数）保留**；每轮结束做不变量检查
   （`spec.replicas` 必须有人在管）。

### 批量快进：同源逐轮语义 + 段跳跃 + 压缩历史

`POST /rounds/advance` 请求体新增：

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `rounds` | int | 1..100000，默认 1 | 本次连续推进的**无发布**轮数；`>1` 时禁止携带 `old_release` |
| `old_release` | object\|null | 同单步 | 旧端发布；仅 `rounds=1` 时允许 |

兼容：`count` / `steps` / `n` 作为 `rounds` 的别名；也支持查询参数
`POST /rounds/advance?rounds=N`（与请求体同约束，查询参数优先）。越界（0、100001、非整数）
由 Pydantic 返回 **422**；`rounds>1` 且带 `old_release` 在任何状态变更之前抛 `ValueError`，
路由映射 **409**，`round` 与历史均不推进。

实现要点（`app/drill.py::_advance_batch`、`app/history.py::RoundArchive`）：

- **同源**：批量的边界轮（一次性 apply、旧端退出阈值轮、逾期截止轮）与每个稳定段的
  段首轮都调用同一个 `_step_once()`（五个阶段原样执行，真实调用 SSA）。因此批量区间内
  任意一轮渲染出的记录与连续单步**逐字段相等**（60 组随机参数差分测试 + 400 组独立
  差分脚本 + 5 个 10 万轮定向用例全部通过）。
- **不逐轮做 SSA**：`_next_boundary_round()` 从当前状态预测未来仅有的三类帧边界——
  ①下一轮 NEW apply 的一次性状态变化（首次共管 / force 转移）；②`old_exit_round`
  退出判定首次执行；③`takeover_deadline_round` 接管/逾期。两个边界之间的连续轮
  events 与轮末快照除顶层 `round` 外完全相同，只让段首轮真实步进一次取得帧模板，
  其余轮只推进轮号计数器。10 万轮长稳定段的 SSA apply 调用为 **3..5 次**（逐轮为
  50000..100001 次）。
- **历史不按轮堆积**：`RoundArchive` 把连续同帧轮次合并为一个 run 段，只留存一份
  记录模板；对外仍是完整轮次序列——`len(history)` 等于总轮数，`GET /rounds/{n}`
  与 `GET /rounds` 读时按原格式深拷贝渲染任意轮（含批量跳过的稳定轮），响应结构与
  单步时代完全一致。`GET /metrics` 返回 `ssa_apply_calls` 与归档段数/字节占用
  （`?expand=true` 另算全量展开字节与压缩比）。
- **批量后可接着发版**：批量结束后 `Drill` 处于与逐轮快进完全相同的状态，
  `POST /rounds/advance`（`rounds` 默认 1）携带 `old_release` 照常工作；
  旧端已退出后再声明 `replicas` 仍返回 409。

### API（/docs 可视化操作）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/config` | 设置当前/目标副本数、旧端最早退出轮次、最晚接管轮次、能否强制接管、初始镜像（重置演练） |
| POST | `/rounds/advance` | `{"rounds":1}`（默认）单步推进，可附 `old_release`；`{"rounds":1..100000}` 批量快进无发布轮，返回**末轮记录**；`rounds>1` 带发版 → 409 不推进 |
| GET | `/state` | 当前字段值、各字段管理方、双方 manifest、退出/接管/逾期状态 |
| GET | `/rounds`、`/rounds/{n}` | 各轮字段值、管理方、发版结果、接管轮次（批量轮同样按原格式逐轮可查） |
| GET | `/takeover` | 接管是否完成、接管轮次、是否逾期 |
| GET | `/metrics` | SSA 实际调用量、历史逻辑轮数/压缩段数/留存字节（`?expand=true` 含全量展开与压缩比） |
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
# 4) 批量推进 50 个无发布轮：第3轮新端同值共管->旧端退出->接管完成（takeover_round=3）
curl -X POST $B/rounds/advance -H 'Content-Type: application/json' -d '{"rounds":50}'
curl $B/takeover
# 5) 批量结束后接着只发镜像（旧端已退出副本数管理）
curl -X POST $B/rounds/advance -H 'Content-Type: application/json' \
  -d '{"old_release":{"image":"app:v3"}}'
```

值班员长窗口排查（旧端长期不发版，一次跑过整个交接窗口）：

```bash
# 最晚第 50000 轮接管；批量 100000 轮一次返回末轮（第 100000 轮，已逾期）
curl -X PUT $B/config -H 'Content-Type: application/json' -d \
  '{"current_replicas":2,"target_replicas":5,"old_exit_round":3,"takeover_deadline_round":50000}'
curl -X POST $B/rounds/advance -H 'Content-Type: application/json' -d '{"rounds":100000}'
curl $B/rounds/50000        # 逾期撤权事件精确落在第 50000 轮
curl $B/takeover            # timed_out=true，旧端恢复独管
curl $B/metrics             # ssa_apply_calls=4（+初始1），segments=5
# 多轮与发版同时请求 -> 409 且 round 不变
curl -i -X POST $B/rounds/advance -H 'Content-Type: application/json' \
  -d '{"rounds":3,"old_release":{"image":"app:v4"}}'
```

## 实测

### pytest（87 passed）

```
python -m pytest tests/ -q
# 87 passed, 2 warnings in ~7.3s
```

- `tests/test_drill.py`：原有 **14** 个测试全部保持通过（SSA 引擎语义 4 +
  交接/冲突/逾期主线 6 + API 端到端 4），单步行为与响应格式未改。
- `tests/test_batch.py`：新增 **73** 个测试，含：
  - 互斥/边界：多轮+发版 409 且 `round=0`；`rounds=0/100001/非整数` 422；
    `rounds=100000` 可推进；别名 `count/steps/n` 与查询参数；
  - 事件落轮：逾期撤权精确在截止轮（批量区间中部用例）、顺延事件按阈值轮出现、
    接管记在真实轮、末轮记录为原格式；
  - 跨截止轮 + 批量后续发：批量 8 轮（第 4 轮逾期）后第 9 轮 `app:v3` 续发，
    且批量区间记录与 8 次单步 + 同一次发版**逐字段相等**；
  - 长段资源：100000 轮 SSA 调用 ≤ 6、压缩段 ≤ 5、常驻 JSON < 20 KB；
  - **60 组随机配置/前缀差分** `test_batch_records_identical_to_single_steps[0..59]`；
  - API 端到端、`/metrics`、`/docs` 与 OpenAPI 约束（minimum 1 / maximum 100000）。

### 批量 vs 逐轮差分（scripts/differential_check.py）

400 组随机配置（current/target 含 0 与相等、exit/deadline 1..12、force 开关、
随机单步前缀与随机发版/被拒请求）+ 5 个 10 万轮定向用例，批量与逐轮的
**全量逐轮记录 JSON、终态快照、引擎 values/owners/manifests 全部一致**：

```
=== RESULT: ALL PASS ===
long-cross-deadline:      prefix=0 n=100000 rounds=100000 ssa naive=50000  batch=4 segments=5
long-conflict-stable:     prefix=0 n=100000 rounds=100000 ssa naive=100000 batch=3 segments=3
long-force-takeover:      prefix=0 n=100000 rounds=100000 ssa naive=100001 batch=5 segments=4
same-value-comanage:      prefix=0 n=100000 rounds=100000 ssa naive=100001 batch=5 segments=4
short-timeout-window:     prefix=0 n=8     rounds=8     ssa naive=4      batch=2 segments=3
```

### 长稳定段 SSA 调用量与历史占用（scripts/measure_batch.py，真实运行结果）

环境：Python 3.12.16（uv 独立 CPython），fastapi 0.165.1 / pydantic 2.14.4；
每场景均为全新 `Drill`、`rounds=100000`；对照列为同配置逐轮 `advance()`。
机器可读结果见 `scripts/measure_results.json`。

| 场景 | SSA apply 调用（批量 / 逐轮） | 批量耗时 / 逐轮耗时 | 压缩段 | 压缩常驻 JSON | 全量展开 JSON（=朴素堆积） | tracemalloc 存活（批量归档 / 朴素历史） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A 长稳定冲突段（exit=3，deadline=200000，不跨截止） | **3 / 100000** | 0.001s / 9.369s | 3 | **2,940 B** | 102,288,493 B（≈97.6 MiB，压缩 34792×） | 5.9 KiB / 318,702 KiB（≈311 MiB） |
| B 中段跨逾期（deadline=50000） | **4 / 50000** | <0.001s / 6.868s | 5 | **4,811 B** | 77,588,747 B（≈74.0 MiB，压缩 16127×） | 8.6 KiB / 261,379 KiB（≈255 MiB） |
| C 强制接管后长稳定（force，exit=10） | **5 / 100001** | 0.001s / 10.466s | 4 | **3,534 B** | 77,889,361 B（≈74.3 MiB，压缩 22040×） | 7.7 KiB / 286,086 KiB（≈279 MiB） |

场景 B 的段区间（与单步事件落轮一致）：`[1..2]` 稳定 run（r1 模板：冲突被拒）、
`[3]` 单轮（首次顺延）、`[4..49999]` 稳定 run（冲突被拒 + 顺延）、
`[50000]` 边界单轮（冲突 apply + 顺延 + **takeover-timeout 撤权，文案“第 50000 轮”**）、
`[50001..100000]` 稳定 run（逾期后无事件）。

### 本地 uvicorn + HTTP 冒烟（与容器相同的启动命令）

以 `uvicorn app.main:app --host 0.0.0.0 --port 8000` 启动最终代码，
`bash scripts/demo_api.sh` 全流程退出码 0（输出存档于本次会话）：

- `GET /docs` → 200（Swagger UI）；`/openapi.json` 含 `/rounds/advance` 的
  `rounds`（minimum 1 / maximum 100000）、`count/steps/n` 别名说明与新 `/metrics` 路由。
- 场景一（配置 deadline=50000）：`POST /rounds/advance {"rounds":100000}`
  HTTP 200，响应体仅 **531 B、服务端耗时约 2.9 ms**，末轮 `round=100000 timed_out=true`；
  `GET /rounds/50000` 同时含 `exit-replicas-management: deferred` 与
  `takeover-timeout`（“第 50000 轮…”）；`/takeover` 显示已逾期、owners=`[old-gitops]`；
  `/metrics`：`ssa_apply_calls=5`（含构造初始 apply 1 次，批量净调用 4）、
  `segments=5 / stored_json_bytes=4811`。
- 老格式全量导出 `GET /rounds`（100000 逻辑轮）：HTTP 200，
  **77,688,774 B（≈74.1 MiB），3.73 s**，`total=100000`、首尾轮号正确、
  第 50000 轮事件正确；`GET /rounds/100000` → 200，`/rounds/100001` → 404。
- 场景二（平滑交接）：r1 冲突保持 2 → r2 旧端发 `app:v2` 同值 5 且退出顺延 →
  `{"rounds":50}` 末轮 52、`takeover_round=3`、owners=`[new-replicas-controller]`；
  `GET /rounds/3` 动作序列 `['apply','exit-replicas-management','takeover-complete']`；
  批量后 `POST advance {"old_release":{"image":"app:v3"}}` → r53 image=`app:v3`。
- 场景三：`{"rounds":3,"old_release":...}` → **409** 且 `GET /state` 的 `round` 仍为 53；
  旧端退出后单步声明 replicas → 409；`rounds=0/100001` → 422。
- 另外用**只含 `requirements.txt` 锁定依赖**的干净 Python 3.12 venv
  （fastapi 0.165.1 / uvicorn 0.55.0 / pydantic 2.14.4，与镜像一致）启动同一 CMD，
  健康检查、`/docs`、`PUT /config`、`{"rounds":10}` 批量均 200。

### Docker Compose 验证说明

本开发沙箱**没有 Docker 守护进程**（`docker info` →
`Cannot connect to the Docker daemon at unix:///var/run/docker.sock`），
且非特权用户命名空间被禁（`unshare -U` → Operation not permitted）、无 root/sudo，
无法运行 rootless dockerd，因此 **`docker compose up --build` 未在本沙箱实际执行**。
已完成的替代验证：

- 用官方 Docker CLI 27.5.1 + Compose v2.32.4 执行
  `docker compose -f docker-compose.yml config` 与 `--quiet`，**退出码 0、结构有效**
  （服务、构建上下文、端口 8000、healthcheck、restart 策略均正确解析）；
- `Dockerfile` 静态核对（python:3.12-slim、锁定依赖、仅 COPY `app/`、
  CMD 与本地实测命令一致；新增 `PYTHONUNBUFFERED` 等环境变量）；
- 以容器内相同依赖集与相同启动命令在本机完成上述全部 HTTP 冒烟与 87 个测试。

在有 Docker 的环境中执行 `docker compose up --build` 后，按
`scripts/demo_api.sh` 或本文 curl 段即可在 `/docs` 复现。

## 待补事项

- [ ] 在有 Docker 的环境实际执行 `docker compose up --build`，跑 `scripts/demo_api.sh`
      并在浏览器 `/docs` 点一遍批量参数（本沙箱无守护进程且禁 userns，已用 Compose
      config + 同依赖同命令本地验证替代）。
- [ ] 状态仅存内存（含压缩归档），重启即丢；需要时可加持久化（JSON 快照 / volume）。
- [ ] `GET /rounds` 对 10 万轮全量导出约 74 MiB / 3.7 s；可加分页/范围参数
      （`?from=&to=` 或游标）与按需渲染缓存，旧的无参全量格式保持不变。
- [ ] 批量规划器目前覆盖“无发布”的确定性时间线；若未来允许批量中穿插发布，
      需要把发布作为段边界纳入规划（当前以 409 明确拒绝该组合）。
- [ ] 仅建模 `spec.image` 与 `spec.replicas` 两个字段；未覆盖嵌套列表按 key 合并
      （如 `containers` 按 name）、更多字段与多 Deployment。
- [ ] 未建模 apiserver 的 dry-run、admission webhook、RBAC；force 仅由配置开关模拟。
- [ ] 旧端发布沿用“上次成功 apply 的声明”，未模拟旧端 git 仓库中声明的持续重试。
- [ ] 单线程推进，未模拟并发 reconcile 与冲突竞态。
- [ ] 逾期回滚只处理副本数共有权；更复杂的部分回滚策略（如镜像一并回滚）未实现。
- [ ] 未接 CI（建议把 `pytest`、`scripts/differential_check.py` 与
      `docker compose config` 加入流水线）。
