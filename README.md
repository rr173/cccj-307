# 市政施工占道审批后端

基于 **Python + FastAPI + SQLite** 的事件溯源（event-sourced）后端，处理有向路网上的
施工占道许可审批、突发紧急封路、许可撤回以及封路后的协调判定。

## 核心业务规则

1. **审批条件**：一份申请可同时占用多条路、每条路可有多个半开时间窗 `[start, end)`。
   批准前必须验证：在申请窗口内的每个时间段，叠加**本次申请 + 所有已批准占用 +
   当前紧急封闭**后，每个片区的每个入口仍能沿有向边到达其认可出口集合中的**至少一个**。
2. **拒绝证据**：不能只报"某条路冲突"。返回按原子时间段合并后的违规区间，每个区间列出
   受影响的 `(片区, 入口, 认可出口列表)` 以及不可达的起止时间。
3. **紧急封路**：值班员可立即封闭/解除任意路段，**不受审批规则约束**；封闭与解除都登记
   生效时刻。同一条边同时只允许一个未解除的封闭。
4. **协调判定（不是自动撤销）**：对每份已批准许可的**未结束部分**逐时间段判断——
   - `needs_coordination`：撤去**该份许可的全部占用**就能恢复至少一个受阻入口的时段，
     记录在该许可名下；
   - `unavoidable`：即使撤去**所有**施工占用，入口仍不可达（纯封路导致）的时段；
   - `joint_action_required`：去掉全部施工占用可恢复，但单独撤任何一份许可都不够，
     必须多份联合撤除的时段。
   许可始终保持 `approved`，系统不会自动撤回。
5. **撤回**：只结束尚未发生的占用——窗口在撤回生效时刻处截断，已发生部分按原承诺保留，
   原始申请数据不变。
6. **历史可追溯**：所有变更只追加到事件日志，每条事件产生一个单调递增版本。任意
   `at_version` 查询重放该版本事件，得到当时的完整判断；当前判断永远基于最新现状。
7. **并发**：写事务使用 `BEGIN IMMEDIATE` 串行提交，每次提交恰好产生一个对外可观察版本。
   批准/驳回/撤回/解封必须携带 `expected_version`，基准过期返回 `409`，保证批准只依据
   一个完整、可观察的版本。

## 时间语义

- 所有时间必须带时区（naive datetime 返回 422），内部统一 UTC。
- 窗口全部为半开区间：占用在 `end` 时刻立即失效，边界时刻可再次通行。
- 引擎把所有相关窗口的起止时刻收集为切分点，逐原子区间做一次可达性判定，再把结论相同的
  相邻区间合并。
- 仍未解除的封闭其影响是**无界**的：协调记录的 `end` 为 `null`，直到登记解除事件。

## 目录结构

```
app/
  timeutil.py   # UTC / ISO8601 工具
  models.py     # Window / Network / Permit / Closure / Snapshot 等纯领域模型
  errors.py     # DomainError(400) / ConflictError(409)
  store.py      # SQLite 只追加事件存储与重放
  engine.py     # BFS 可达性、原子时间切片、申请评估、协调分类（纯函数）
  service.py    # 事务编排与业务校验
  schemas.py    # Pydantic 入参/出参模型
  api.py        # FastAPI 路由与异常映射，create_app(db_path) 工厂
tests/          # 22 个 pytest 用例（HTTP 端到端 + 真实线程并发）
scripts/smoke.sh
```

## 运行

```bash
pip install -r requirements.txt
# 可选：自定义数据库路径
export ROAD_DB_PATH=data/roadworks.db
python3 -m uvicorn app.api:app --host 127.0.0.1 --port 8000
# 交互式文档： http://127.0.0.1:8000/docs
```

测试与冒烟：

```bash
python3 -m pytest tests/ -q
bash scripts/smoke.sh            # 需要先启动服务器
```

## 主要接口

| 方法 & 路径 | 说明 |
| --- | --- |
| `POST /api/v1/network?expected_version=` | 定义有向路网、片区入口与认可出口 |
| `GET  /api/v1/network?at_version=` | 查询（历史版本）路网 |
| `POST /api/v1/permits?expected_version=` | 提交许可申请（可多路边、多窗口） |
| `POST /api/v1/permits/evaluate` | 干跑审批规则，不产生事件 |
| `POST /api/v1/permits/{id}/approve` | 批准；不可行时返回 200 + 完整违规证据 |
| `POST /api/v1/permits/{id}/reject` | 驳回（同样附带评估证据） |
| `POST /api/v1/permits/{id}/withdraw` | 撤回，只截断未来占用 |
| `POST /api/v1/closures` | 紧急封闭（绕过审批规则，仍做版本校验） |
| `POST /api/v1/closures/{id}/reopen` | 解除封闭，登记生效时刻 |
| `GET  /api/v1/coordination?at_version=&as_of=` | 协调/不可避免/联合撤除分类 |
| `GET  /api/v1/status/blocked?at_version=&as_of=` | 某时刻受阻入口与封闭边 |
| `GET  /api/v1/permits` / `/{id}` / `/closures` | 状态与历史版本查询 |
| `GET  /api/v1/versions/head` / `/events` | 版本头与完整事件日志 |

### 典型协调响应

```json
{
  "version": 7,
  "anchor": "2026-12-01T09:00:00Z",
  "horizon_end": "2026-12-01T12:00:00Z",
  "permits": {
    "permit_ab12": [
      {
        "start": "2026-12-01T09:00:00Z",
        "end": "2026-12-01T11:00:00Z",
        "zone_id": "Z1", "entry": "n1",
        "accepted_exits": ["n3"],
        "cause": "needs_coordination",
        "blocking_closures": ["closure_.."],
        "blocking_permits": ["permit_ab12"],
        "restoring_permits": ["permit_ab12"]
      }
    ]
  },
  "unavoidable": [],
  "joint_action_required": []
}
```

## 设计取舍

- **事件溯源而非状态覆盖**：协调状态随封路/撤回不断变化，而历史查询必须复现"当时判断"；
  只追加事件 + 纯函数重放天然满足，且避免任何就地更新造成的信息丢失。
- **可达性用 BFS 逐区间计算**：需求限定有限路网与显式时间窗，不接实时交通/地图服务，
  无需增量算法或外部依赖。
- **乐观并发而非长事务锁**：读写之间不持锁，提交时由 SQLite `BEGIN IMMEDIATE` +
  `expected_version` 双重保证，冲突方收到 409 后基于新 head 重试。
- 路网一旦存在许可或封闭即禁止整体替换，避免历史事件引用失效的边/节点。
