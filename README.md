# Kubernetes 索引作业 · 切片交付演练页

地图切片批量渲染还在进行时，值班员需要先把本批交付范围缩小，之后再扩回。
这个 Flask 页面把对应的 Indexed Job 调度规则做成可以手动操作的本地演练：
切片从 0 连续编号，随时改切片总数，模拟 Pod 交件和退出，核对成果清单与名额占用。

值班员还可以在「操作点」面板里，从**本场最近 20 次成功操作**中选一步，按该步
刚完成时的状态**另开一场独立的演练副本**，换一个退出顺序续演。两场演练可同时
操作、互不改动对方；副本一次只开一场，关闭后可另开。

## 运行

```bash
docker compose up --build
# 打开 http://localhost:5000
```

改端口或初始切片数：

```bash
DRILL_TOTAL=8 docker compose up --build   # 初始 8 片（0-7）
```

不装 Docker 也可以直接跑：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/gunicorn --bind 127.0.0.1:5000 --workers 1 --threads 4 app:app
```

注意：状态保存在进程内存里，必须单 worker 运行（`docker-compose.yml` 已经是
`--workers 1 --threads 4`）。用 `--reload` 或多 worker 会让页面看到不一致的状态。

## 页面上能做什么

| 操作 | 位置 | 效果 |
| --- | --- | --- |
| 改切片总数 | 顶部「切片总数」+「调整范围」 | 缩小：范围外任务变越界、成果撤下、Pod 开始退出；扩大：范围恢复，重新排队 |
| 交件 | Pod 卡片上的「交件」 | 成果进入成果清单；Pod 仍占名额 |
| 请求退出 | Pod 卡片上的「请求退出」 | Pod 进入「退出中」，**仍然占名额** |
| 完成退出 | 退出中 Pod 的「完成退出」 | 释放名额，立刻按空位补派 |
| 从操作点另开副本 | 「操作点」面板选一步 →「从此步另开演练副本」 | 按该成功操作刚完成时的状态开第二场独立演练 |
| 关闭副本 | 副本横幅「关闭副本后可另开」 | 关闭当前唯一副本，之后可重新选点另开 |
| 重置演练 | 「重置演练」 | 清空成果、Pod 和日志，按输入总数重开；**不影响已打开的副本** |

顶部名额条实时显示 `占用 / 2`：蓝色是运行中的 Pod，橙色是退出中的 Pod。

## 规则（实现约定）

- 切片编号 `0..N-1`，连续，没有空洞。
- **名额上限 2**。运行中和退出中的 Pod 都算占用，`occupied = 运行 + 退出中`。
- 有空位就派发：每次派发都在范围内挑编号最小的、未完成且没有存活 Pod 的切片。
- **交件不释放名额**，Pod 退出才释放。
- 缩小范围时：
  - 范围内（`0..N-1`）的任务与成果完全不动；
  - 范围外已交付的成果从清单撤下，记入「撤下记录」；
  - 范围外还在运行的 Pod 转为「退出中」，名额继续被占用。
- 扩大范围时：
  - 被撤出的切片重新排队，`epoch + 1`（第 2 轮），之前的完成状态作废；
  - 首次纳入的切片 `epoch = 1`；
  - 如果同号旧 Pod 还没退出完，**不补派**，等它退出后才派新的；
  - 派发照旧受 2 个名额限制。
- **旧 Pod 迟到的成果一律不入清单**：交件时校验 `pod.epoch == tile.epoch` 且在范围内、
  Pod 不在退出中、切片没有已完成成果。任一不满足返回 409，清单不变。
- Pod 退出后不会再交件（返回 409）。
- 尺寸限制：总数 0-100，成果名截断到 80 字符。

## 操作点与演练副本（回到某一步换个退出顺序）

- 每次**成功的写操作**（重置 / 调整范围 / 交件 / 请求退出 / 完成退出）都会在主演练
  记录一个操作点，列表只保留**最近 20 次**；被挤出或随重置清空后，再选该点另开会
  返回 `409` 与 `code=operation_unavailable`，提示「请重新选择」。
- 操作点保存的是一份**紧凑续演状态**（`simulator.Checkpoint`）：
  - 全部 `Tile`（**含越界切片**的 `epoch / attempts / in_scope / completed / artifact`），
    数量受 `MAX_TOTAL=100` 约束；
  - 仅保存仍占名额的存活 Pod（running / terminating），数量受 `MAX_SLOTS=2` 约束，
    包括「退出中」的 Pod；
  - 当前有效的成果清单。
- **已退出 Pod 历史、事件日志、撤下记录不进入操作点**：它们不影响后续派发/校验。
  因此记录一个操作点的额外时间/空间是 `O(MAX_TOTAL + MAX_SLOTS)` 的有界常数，
  **不随已退出 Pod 数量或日志条数增长**。实现上另维护 `Simulator._live` 存活 Pod
  索引，生成检查点时无需扫描不断增长的 `sim.pods` 全历史。实测 20 → 3000 次退出循环
  （`sim.pods` 22 → 3002、日志顶到 300 条）时，单个检查点 pickle 体积约 0.48 KB、
  构造耗时约 0.1 ms，基本不变。
- 副本用 `Simulator.fork_at(op_id)` 从检查点深拷贝重建，随后是**完全独立的状态机**：
  在副本里改范围、交件、退出都不会改动主演练，反之亦然；主演练重置后副本仍可继续。
  副本的事件日志从一条「副本开启」说明重新记录。
- 网页/服务端对每个主演练只持有**一个**副本（`app._rehearsals` 以主 Simulator 实例
  为弱键）：未关闭时再次另开返回 `409 code=rehearsal_conflict`；`POST /api/rehearsal/close`
  或 `DELETE /api/rehearsal` 关闭后才能再开。测试用 monkeypatch 替换 `app.simulator`
  时，弱键会让新主演练天然从「无副本」开始，互不串状态。

## API

所有写操作返回 `{ok, kind, message, state}`；`state` 是整页快照。
拒绝类操作返回 HTTP 409，参数错误 400，Pod 不存在 404。

**操作点 / 副本（本次新增）**

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/operations` | 本场最近 20 次成功操作（最新在前，不含检查点本体） |
| GET | `/api/operations/<op>` | 取单个操作点；已移出列表返回 404 |
| POST | `/api/rehearsals` | `{"operation_id":"op-3"}` 从操作点另开唯一副本 |
| GET | `/api/rehearsal` | 当前副本信息 + `state`；无副本时 `{active:false}` |
| POST | `/api/rehearsal/total` | 副本调整范围 |
| POST | `/api/rehearsal/reset` | 重置副本自身 |
| POST | `/api/rehearsal/pods/<id>/deliver` `/exit` `/finish-exit` | 副本上的交件/退出 |
| POST/DELETE | `/api/rehearsal/close`、`DELETE /api/rehearsal` | 关闭副本，之后可另开 |

为兼容不同命名习惯，同样的能力还挂了若干别名：`/api/ops`、`/api/history`、
`POST /api/fork`、`/api/copy`、`/api/clone`、`/api/operations/<op>/fork|rehearse|copy|...`、
`/api/rehearsals/current/...`、`/api/rehearsals/<id>/...`，以及扁平的
`/api/rehearsal/<deliver|exit|finish-exit>/<id>`。原有 `/api/total`、`/api/reset`、
`/api/pods/...` 还支持用 JSON 字段 `"scene":"rehearsal"`（或 `target/session/mode`、
`?scene=`、`X-Drill-Scene` 头）把操作路由到副本。

**原有接口**

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 当前快照（含 `operations`；有副本时另附 `rehearsal`） |
| POST | `/api/reset` | `{"total": 6}`，可省略 |
| POST | `/api/total` | `{"total": 3}` |
| POST | `/api/pods/<id>/deliver` | `{"name": "可选文件名"}` |
| POST | `/api/pods/<id>/exit` | 请求退出 |
| POST | `/api/pods/<id>/finish-exit` | 完成退出 |
| GET | `/healthz` | 容器健康检查 |

## 代码结构

```
app.py              Flask 路由 / 错误映射 / 单进程内存状态 + 唯一副本会话枢纽
simulator.py        纯状态机（线程安全、可单测）+ 操作点 Checkpoint / fork_at
templates/index.html
static/app.js       两个相互独立的 DrillView（原演练 + 副本）与操作点面板
static/app.css
tests/              pytest：状态机 + HTTP + 操作点/副本（共 48 项）
tools/drill_check.py   对运行中的服务做原有端到端演练核对（纯标准库）
tools/fork_check.py    操作点/副本端到端核对：退出中续演、重置、挤出重选、单副本
Dockerfile, docker-compose.yml
```

## 验证

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q                 # 48 passed

# 对运行中的服务跑完整演练：缩小 -> 扩回 -> 旧 Pod 迟到
.venv/bin/python tools/drill_check.py http://127.0.0.1:5000

# 操作点/副本：退出中 Pod 续演、两场隔离、主演练重置、挤出/重置后重选
.venv/bin/python tools/fork_check.py http://127.0.0.1:5000
```

本次收尾实测（环境无 Docker 守护进程，故用与 `Dockerfile`/`docker-compose.yml`
完全相同的 gunicorn 命令在本机 `127.0.0.1:5000` 验证，并设 `DRILL_TOTAL=6`）：

- `python -m pytest -q`：**48 passed**（含新增 `tests/test_operations.py`、
  `tests/test_rehearsal_web.py`，覆盖 20 上限/挤出、紧凑检查点体积、退出中续演、
  轮次与派发次数含越界切片、成果、双向隔离、主演练重置后续演、单副本开关）。
- `tools/drill_check.py`：**ALL CHECKS PASSED**，原功能无回归。
- `tools/fork_check.py`：**37 项断言全部 PASS**，覆盖题目要求的三种情形：
  退出中 Pod 的副本续演（先完成 0 号退出中 Pod → 补派 2；交件并退出 1 → 补派 3，
  换了退出顺序）、原演练重置到 9 后副本仍可改范围/完成退出、选中操作被 20 条上限
  挤出或被重置清空后返回 409 + `reselect:true` + “请重新选择”。
- 另用 jsdom 加载真实 `static/app.js` 跑了一遍浏览器交互（选点 → 开副本 → 点
  「完成退出」看到补派 tile-0002 → 主/副本分别操作 → 关闭 → 外部挤出后页面出现
  红色重选提示并刷新成 20 条 → 重选并再开），**30 项 UI 断言全部通过、无未捕获
  JS 错误**；用 8 线程混合并发打两场演练，无 5xx，两边 `occupied <= 2`、成果不重复。

## 已知余项

- 状态只存在单进程内存里，重启即清空；没有持久化，也没有多副本方案。
  若要多副本，需要把状态机（含操作点检查点）搬到共享存储（Redis 等）并加分布式锁。
- 页面没有安装真正的 Kubernetes 集群，也没有产生真实 Pod；这是按需求做的本地演练。
  「退出中 / 已退出」是操作员手动推进的两步，没有接真实的 grace period。
- 没有做自动轮询，其他浏览器标签页的改动要手动刷新才看得到；副本面板提供了
  「刷新副本」按钮，页面加载时也会探测是否已有打开的副本。
- 副本按题目要求只接续**影响后续调度的状态**（切片轮次/次数、有效成果、占名额 Pod），
  副本的事件日志与撤下记录从开启时重新记录，不复制已退出 Pod 历史。
- 名额上限 2、切片上限 100、操作点上限 20 是 `simulator.py` 里的常量，页面不可配置。
- 本环境没有 `docker` / `docker compose` 可执行文件与 `/var/run/docker.sock`，
  `docker compose up --build` 未能在此实际执行；已用同一份 `gunicorn --workers 1
  --threads 4 app:app` 启动命令、相同 `DRILL_TOTAL` 环境变量和 `/healthz` 检查在
  本机验证。`Dockerfile` 只 COPY `app.py`、`simulator.py`、`templates/`、`static/`，
  未新增需要进镜像的根级模块；新增的 `tools/fork_check.py` 与测试不进镜像
  （`.dockerignore` 已排除 `tests/`、`tools/`，并补充排除本地 `.pydeps/`）。
