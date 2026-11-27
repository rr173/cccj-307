# 市政施工占道审批后端

基于 **Python + FastAPI + SQLite** 的事件溯源（event-sourced）后端，处理有向路网上的
施工占道许可审批、突发紧急封路、许可撤回、封路后的协调判定，以及**抢修车通行预约**
（含封路中断与从停靠点续订）。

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

## 抢修车通行预约

在**已登记**的路网上一次性配置参与预约的有向路段及其正整数分钟通行时长；配置前原
接口照常使用，配置后该路网与这些时长都被冻结（`POST /api/v1/network` 再次替换会 400）。

- **行程规则**：调度员给出起点、不同的终点、最早出发时刻、最晚到达时刻。可在节点等待，
  每段在**整分钟**进入，占用其半开区间 `[进入, 驶出)`；`驶出 = 进入 + 通行时长`。
  全程的每一段都不得与**已批准施工、紧急封闭或其它车辆的有效预约**重叠。返回**最早到达**
  的行程，列出各段进入/驶出时刻。
- **时间边界**：不得早于本次办理时刻（`requested_at`，缺省为服务器时钟）出发，也不得晚于
  `latest_arrival` 到达。全部时间带时区（naive 时间返回 422）。
- **无可行行程不占路**：没有行程时返回 `confirmed=false`，不写任何事件、不占用任何路段。
- **新批施工**：在原有审批规则之外，还不得与**尚未驶完**的有效预约（`exit_at > processed_at`）
  重叠；`approve` 返回 `approved=false` 并在 `reservation_conflicts` 中指出冲突预约、
  相交路段与时段（`evaluate` 干跑同样返回该字段）。
- **紧急封路**：仍可直接登记。对每趟受影响的车，从「办理封路时尚未进入、且与这次封闭相交
  的第一段」起，释放该段及整段后续行程；保留此前各段（含办理时**已进入**的路段）。
  记录停靠节点与抵达时刻（`stop_node` / `stop_arrival`）；若第一段就中断，停靠点为起点，
  就绪时刻为办理时刻。封闭、全部释放与停靠记录在**同一个版本**的一个事件里提交，绝不
  半途而废。
- **续订**：用原预约号从停靠点续订，出发不早于 `max(stop_arrival, requested_at, 原最早出发时刻)`，仍须在
  原 `latest_arrival` 前抵达原终点。续订失败不写事件，原中断状态原样保留。
- **解封不自动恢复**：重开封闭只影响未来的可达性判定，已释放的路段不会自动回来；需要时由
  调度员按原预约号续订。
- 预约、续订、施工审批、紧急封闭共用同一事件日志与单调版本；可用 `at_version` 查询预约在
  当时的行程与状态（如中断前的完整行程），重启后由事件重放继续调度。
- 纯路网计算，不接车辆定位或地图服务。

## 施工现场交还管理

许可窗口结束只表示许可时间结束，**不证明现场已经清场**。值班员须在实际开工时登记现场占用，
并在清场后按登记号确认交还。

### 业务规则

1. **开工登记**：`POST /api/v1/site-works`（兼容 `/api/v1/work-registrations`、
   `/api/v1/site-registrations` 等别名）必须携带已批准 `permit_id`、有向 `edge_id` 与
   `due_at`（也接受 `latest_return_at` / `return_deadline`）。服务端以受理时刻作为
   `started_at`，不接受客户端补填开工时刻；`[started_at, due_at)` 必须由该许可在该边上的
   一段连续有效占用覆盖。
2. **同边唯一未交还**：同一有向路段同时只能有一笔 `returned_at == null` 的开工登记；逾期
   未交还仍算未交还。
3. **期限前可预测通行**：未到 `due_at` 时，现场占用窗口为 `[started_at, due_at)`，因此
   整分钟进入、恰在 `due_at` 开始的后续行程可按预计交还时刻规划。
4. **逾期自动封闭并原子放车**：当前查询或新办理到达服务端时，会先按服务端时钟补齐所有已到
   期但未处理的期限，无需值班员再点“处理”。每个不同期限产生一个事件/版本；同一期限的全部
   现场、道路状态和车辆释放放在同一个事件中。停机错过多个期限时，按期限从早到晚重放，结果与
   当时逐笔处理一致。
5. **释放边界**：对每趟 `confirmed` 或先前 `interrupted` 的预约，找到当前保留行程中第一段
   `enter_at >= due_at` 且驶入逾期现场路段的腿，释放该段及其后全部当前腿。`enter_at == due_at`
   也释放；`enter_at < due_at` 的已进入路段保留。首段即被释放时，停靠点为当前行程起点
   （普通预约即原起点，续订行程可能是前次停靠点），可续订时刻为 `due_at`。
6. **清场不恢复行程**：`POST /api/v1/site-works/{registration_id}/return`
   （兼容 `/handover`、`/clear`）以服务端受理时刻登记交还。交还只结束这笔现场占用；已释放
   行程不会自动恢复，仍按既有续订规则办理。原许可窗口、其他许可/预约和紧急封闭仍照常生效，
   财务计费单位也不因现场开工/交还登记而改变。
7. **撤回、到期、解封均不等于清场**：许可撤回或许可窗口结束只改变许可占用；紧急封路解封只
   改变该紧急封闭。只要现场登记未确认交还，现场窗口在逾期后仍无界封闭。
8. **完整版本与历史**：逾期事件同时保存现场状态和每趟车的 `kept_legs` /
   `released_legs` / 停靠点。道路封闭边、受影响预约和现场状态在同一版本一致；旧的
   `at_version` 仍重放出当时记录，不会被后来的清场改写。

### 现场接口

| 方法 & 路径 | 说明 |
| --- | --- |
| `POST /api/v1/site-works` | 凭已批准许可登记实际开工与最迟交还时刻 |
| `POST /api/v1/site-works/{registration_id}/return` | 清场后按登记号确认交还（`/handover`、`/clear` 为别名） |
| `GET  /api/v1/site-works` | 现场登记列表；支持 `at_version/status/edge_id/permit_id` |
| `GET  /api/v1/site-works/{registration_id}` | 单笔现场状态（可查历史版本） |
| `GET  /api/v1/site/status` 或 `/api/v1/site-status` | 现场状态查询；带 `registration_id` 时查单笔 |
| `GET  /api/v1/roads/status` | 每条有向边的道路状态与封闭原因 |
| `GET  /api/v1/status/blocked` | 原有受阻入口接口，现同时返回 `site_edges` |

### 使用示例（curl）

```bash
BASE=http://127.0.0.1:8000
head() { curl -sS "$BASE/api/v1/versions/head" | python3 -c 'import sys,json;print(json.load(sys.stdin)["head_version"])'; }

# 1) 值班员登记 e3 实际开工，最迟交还时刻
curl -sS -X POST "$BASE/api/v1/site-works" -H 'Content-Type: application/json' -d '{
  "expected_version": '"$(head)"',
  "permit_id": "permit_ab12",
  "edge_id": "e3",
  "due_at": "2026-12-01T08:10:00Z"}'

# 2) 停机后恢复：任意当前查询/办理都会自动补齐逾期；head 会前进到完整版本
curl -sS "$BASE/api/v1/site/status"

# 3) 查看某笔登记和被释放行程
curl -sS "$BASE/api/v1/site-works/site_xxx"
curl -sS "$BASE/api/v1/reservations/reservation_yyy"

# 4) 现场清场，按登记号确认交还；已释放行程仍需调度员续订
curl -sS -X POST "$BASE/api/v1/site-works/site_xxx/return" \
  -H 'Content-Type: application/json' \
  -d '{"expected_version": '"$(head)"'}'
```

## 抢修车预约接口

| 方法 & 路径 | 说明 |
| --- | --- |
| `POST /api/v1/network/reservations` | 一次性配置可预约有向路段与整数分钟通行时长 |
| `POST /api/v1/reservations/plan` | 干跑：返回最早到达行程，不预约、不写事件 |
| `POST /api/v1/reservations` | 办理预约：成功 201；无可行行程 200 + `confirmed=false` 且不占路 |
| `GET  /api/v1/reservations?at_version=` | 预约列表（可查历史版本） |
| `GET  /api/v1/reservations/{id}?at_version=` | 单个预约的行程、状态、停靠点（可查历史） |
| `POST /api/v1/reservations/{id}/renew` | 从中断停靠点续订：成功 201；失败 200，原状态不变 |

`POST /api/v1/network` 的请求体新增可选 `reserve_edges: [{edge_id, minutes}]`，便于在建网
时直接配置；`approve` / `reject` / `POST /api/v1/closures` 新增可选 `processed_at`
（审批/封路的办理时刻，缺省为服务器时钟），用于判断哪些路段「已进入」、哪些预约「尚未驶完」。

### 使用示例（curl）

```bash
BASE=http://127.0.0.1:8000
head() { curl -sS "$BASE/api/v1/versions/head" | python3 -c 'import sys,json;print(json.load(sys.stdin)["head_version"])'; }

# 0) 配置可预约路段（一次性；之后路网冻结）
curl -sS -X POST "$BASE/api/v1/network/reservations" -H 'Content-Type: application/json' -d '{
  "expected_version": '"$(head)"',
  "reserve_edges": [{"edge_id":"e1","minutes":5},{"edge_id":"e3","minutes":2}]
}'

# 1) 干跑：查看最早到达行程
curl -sS -X POST "$BASE/api/v1/reservations/plan" -H 'Content-Type: application/json' -d '{
  "origin":"n1","destination":"n3",
  "earliest_departure":"2026-12-01T08:00:00Z","latest_arrival":"2026-12-01T09:00:00Z",
  "requested_at":"2026-11-26T10:00:00Z"}'

# 2) 正式预约（成功 201；无可行行程 200 且不写事件）
curl -sS -X POST "$BASE/api/v1/reservations" -H 'Content-Type: application/json' -d '{
  "expected_version": '"$(head)"', "vehicle_id":"medic-1",
  "origin":"n1","destination":"n3",
  "earliest_departure":"2026-12-01T08:00:00Z","latest_arrival":"2026-12-01T09:00:00Z",
  "requested_at":"2026-11-26T10:00:00Z"}'

# 3) 紧急封路（会中断受影响行程并返回停靠点）
curl -sS -X POST "$BASE/api/v1/closures" -H 'Content-Type: application/json' -d '{
  "edge_id":"e3","expected_version": '"$(head)"',
  "effective_at":"2026-12-01T08:06:00Z","processed_at":"2026-12-01T08:06:00Z"}'

# 4) 解封后，用原预约号从停靠点续订
curl -sS -X POST "$BASE/api/v1/reservations/reservation_xxx/renew" -H 'Content-Type: application/json' -d '{
  "expected_version": '"$(head)"', "requested_at":"2026-12-01T08:10:00Z"}'

# 5) 历史查询：该预约在某个历史版本的行程与状态
curl -sS "$BASE/api/v1/reservations/reservation_xxx?at_version=8"
```

### 典型预约响应

```json
{
  "version": 6,
  "confirmed": true,
  "reservation": {
    "reservation_id": "reservation_ab12",
    "vehicle_id": "medic-1",
    "origin": "n1",
    "destination": "n3",
    "status": "confirmed",
    "effective_from": "2026-12-01T08:00:00Z",
    "departure_at": "2026-12-01T08:00:00Z",
    "arrival_at": "2026-12-01T08:09:00Z",
    "legs": [
      {"edge_id": "e1", "from_node": "n1", "to_node": "n2",
       "enter_at": "2026-12-01T08:00:00Z", "exit_at": "2026-12-01T08:05:00Z"},
      {"edge_id": "e3", "from_node": "n2", "to_node": "n4",
       "enter_at": "2026-12-01T08:05:00Z", "exit_at": "2026-12-01T08:07:00Z"}
    ],
    "released_legs": []
  },
  "itinerary": {"feasible": true, "arrival_at": "2026-12-01T08:09:00Z", "...": "..."}
}
```

封路中断时，`POST /api/v1/closures` 的响应带 `interrupted_reservations`：

```json
[{"reservation_id": "reservation_ab12", "vehicle_id": "medic-1",
  "stop_node": "n2", "stop_arrival": "2026-12-01T08:05:00Z",
  "released_legs": [{"edge_id": "e3", "enter_at": "2026-12-01T08:05:00Z",
                     "exit_at": "2026-12-01T08:07:00Z"}]}]
```

## 施工占道费用担保与核销（财务）

许可获批时账上必须已有足额担保；提前撤回只释放不再计费的部分，已发生但未入账的费用仍留有
担保；财务可把某申请人核销到指定已结束日期，把费用从合格资金中实扣入账。

### 费用标准与计费单位

- **一次性统一费率**：`POST /api/v1/finance/enable` 一次性设定"每条路段、每个 UTC 日期"
  同一个正整数金额 `daily_rate`。启用后不可更改。
- **不追收**：启用前已批准的许可永不产生费用；启用后按**申请人**分别记账。
- **计费单位**：同一许可的**一个路段 + 一个 UTC 日期**为一个单位，金额恰为 `daily_rate`，
  与当天占用几个窗口、多少分钟无关。半开窗口 `[start, end)` 与当天有实际交集才计费，结束于
  午夜整点的窗口不计入次日。**同一许可同路段同日只计一次；不同许可各自计费。**

### 资金与凭单

所有入金、补贴发放与退现都通过财务凭单 `POST /api/v1/finance/vouchers` 完成，不接支付渠道。

| 凭单类型 `kind` | 入账形式 | 使用范围 |
| --- | --- | --- |
| `deposit` | 现金资金 | 无范围限制，可用于任意路段与日期 |
| `subsidy` | 补贴资金 | 只能用于 `edges` 指定路段（空 = 全部）与 `coverage_start_day`..`coverage_end_day`（含首尾） |
| `refund` | 退现 | 只能退现金，且退款后账上仍须足额覆盖全部未入账费用 |

- **原样重试幂等**：同一 `voucher_id` 内容完全相同 → 返回 200 `duplicate=true`，不重复记账。
  同一 `voucher_id` 内容不同 → 400 拒绝。
- **补贴不得退款**：可退金额只来自现金。
- **费用可由多笔资金分担**：一个计费单位可同时由补贴与现金按分位承担。

### 批准与撤回的担保校验

- **批准前**：除现有道路可达性检查与车辆预约冲突检查外，还要求——计入本次申请的单位后，该
  申请人账上资金仍能**同时覆盖其所有尚未入账的费用**（旧单位 + 本次）。不足则 `approved=false`
  且 `reason=insufficient_funds`，不写事件、不产生许可变更。
- **撤回**：沿用原有"只截断未来占用"语义，`active_windows` 在撤回时刻截断，因此未来不再计费
  的部分随之释放；已发生但尚未入账的部分仍留在未入账集合中，担保不受影响。

### 结算（核销）

`POST /api/v1/finance/settlements`：把某申请人结算到指定 UTC 日期（含当天）。

- 只能结算**已经结束**的日期（`through_day < 今天`），且**不能倒退**（不得早于上次结算截止日）。
- 结算按水印推进：一旦某日结算，该日及之前永久封闭，后续**新批准或撤回都不会改动已结算日期的
  计费结果**；同一天重复结算为幂等空操作（200，`created=false`）。
- **来源优先级**：尽量用补贴核销本期费用，但不让仍待入账的费用失去足额覆盖；补贴实扣总额
  相同时，按登记顺序优先多扣较早登记的补贴；不足部分由现金承担。
- 账单列出本次入账的每个 `(许可, 路段, 日期, 金额)`，以及各资金来源（`sources`）实扣金额。
  已入账费用与来源此后不再变更。

### 财务接口

| 方法 & 路径 | 说明 |
| --- | --- |
| `POST /api/v1/finance/enable` | 一次性设定统一日费率（启用前许可不追收） |
| `POST /api/v1/finance/vouchers` | 入金 / 发放补贴 / 退现凭单（幂等，同号异容拒绝） |
| `GET  /api/v1/finance/vouchers?applicant=&at_version=` | 凭单列表（可查历史） |
| `POST /api/v1/finance/settlements` | 结算到指定已结束 UTC 日期（含当天，不倒退） |
| `GET  /api/v1/finance/bills?applicant=&at_version=` | 已出账单列表 |
| `GET  /api/v1/finance/bills/{id}?applicant=&at_version=` | 单个账单明细 |
| `GET  /api/v1/finance/status?applicant=&at_version=` | 账面余额、各资金来源余额、未入账金额、最多可退现金 |

### 使用示例（curl）

```bash
BASE=http://127.0.0.1:8000
head() { curl -sS "$BASE/api/v1/versions/head" | python3 -c 'import sys,json;print(json.load(sys.stdin)["head_version"])'; }

# 1) 启用财务：每条路每天 100
curl -sS -X POST "$BASE/api/v1/finance/enable" -H 'Content-Type: application/json' \
  -d "{\"expected_version\":$(head),\"daily_rate\":100}"

# 2) 预缴现金 + 发放补贴（仅 e2，2026-11-01..2026-11-30）
curl -sS -X POST "$BASE/api/v1/finance/vouchers" -H 'Content-Type: application/json' -d "{
  \"expected_version\":$(head),\"voucher_id\":\"dep-1\",\"kind\":\"deposit\",
  \"applicant\":\"acme\",\"amount\":1000}"
curl -sS -X POST "$BASE/api/v1/finance/vouchers" -H 'Content-Type: application/json' -d "{
  \"expected_version\":$(head),\"voucher_id\":\"sub-1\",\"kind\":\"subsidy\",
  \"applicant\":\"acme\",\"amount\":500,\"edges\":[\"e2\"],
  \"coverage_start_day\":\"2026-11-01\",\"coverage_end_day\":\"2026-11-30\"}"

# 3) 提交并批准许可（资金不足则 approved=false, reason=insufficient_funds）
# ... POST /api/v1/permits, POST /api/v1/permits/{id}/approve

# 4) 结算到某个已结束的 UTC 日期（含当天）
curl -sS -X POST "$BASE/api/v1/finance/settlements" -H 'Content-Type: application/json' -d "{
  \"expected_version\":$(head),\"applicant\":\"acme\",\"through_day\":\"2026-11-15\"}"

# 5) 账面余额与最多可退现金
curl -sS "$BASE/api/v1/finance/status?applicant=acme"
```

### 典型账单响应

```json
{
  "version": 20,
  "created": true,
  "applicant": "acme",
  "through_day": "2026-11-15",
  "bill": {
    "bill_id": "bill_ab12",
    "through_day": "2026-11-15",
    "total_charged": 200,
    "total_subsidy": 100,
    "total_cash": 100,
    "lines": [
      {"permit_id": "permit_..", "edge_id": "e2", "day": "2026-11-14",
       "rate": 100, "charges": [{"fund_id": "fund_..", "amount": 100}]},
      {"permit_id": "permit_..", "edge_id": "e3", "day": "2026-11-15",
       "rate": 100, "charges": [{"fund_id": "fund_..", "amount": 100}]}
    ],
    "sources": [
      {"fund_id": "fund_..", "fund_kind": "subsidy", "amount": 100, "registered_version": 13},
      {"fund_id": "fund_..", "fund_kind": "cash", "amount": 100, "registered_version": 12}
    ]
  }
}
```

### 一致性

- 财务操作复用同一事件日志与单调版本，全部写入走 `BEGIN IMMEDIATE` 且携带
  `expected_version`；拒绝不留下任何账款或许可的半变更。
- 并发批准、退现、结算都不会多批、多退或重复扣款（版本冲突 409）。
- 服务重启后由事件重放重建资金、账单与可退金额，结果不变。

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
  engine.py     # BFS 可达性、原子时间切片、申请评估、协调分类、行程规划、财务分配（纯函数）
  service.py    # 事务编排与业务校验
  schemas.py    # Pydantic 入参/出参模型
  api.py        # FastAPI 路由与异常映射，create_app(db_path) 工厂
tests/          # 88 个 pytest 用例（HTTP 端到端 + 真实线程并发 + 预约/中断/续订 + 财务担保/核销）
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
| `POST /api/v1/permits/{id}/approve` | 批准；不可行或与有效预约冲突时返回 200 + 证据 |
| `POST /api/v1/permits/{id}/reject` | 驳回（同样附带评估证据） |
| `POST /api/v1/permits/{id}/withdraw` | 撤回，只截断未来占用 |
| `POST /api/v1/closures` | 紧急封闭（绕过审批规则，仍做版本校验） |
| `POST /api/v1/closures/{id}/reopen` | 解除封闭，登记生效时刻 |
| `POST /api/v1/site-works` | 凭已批准许可登记实际开工与最迟交还时刻 |
| `POST /api/v1/site-works/{id}/return` | 清场后按开工登记号确认交还 |
| `GET  /api/v1/site-works` / `/{id}` / `/api/v1/site/status` | 现场占用、逾期与交还状态（可查历史版本） |
| `GET  /api/v1/roads/status` | 有向道路通行/封闭状态及原因 |
| `GET  /api/v1/coordination?at_version=&as_of=` | 协调/不可避免/联合撤除分类 |
| `GET  /api/v1/status/blocked?at_version=&as_of=` | 某时刻受阻入口与封闭边 |
| `GET  /api/v1/permits` / `/{id}` / `/closures` | 状态与历史版本查询 |
| `GET  /api/v1/versions/head` / `/events` | 版本头与完整事件日志 |
| `POST /api/v1/network/reservations` | 一次性配置可预约路段与通行时长 |
| `POST /api/v1/reservations/plan` / `POST /api/v1/reservations` | 行程干跑 / 办理预约 |
| `GET  /api/v1/reservations` / `/{id}` / `POST /{id}/renew` | 预约查询与停靠点续订 |
| `POST /api/v1/finance/enable` | 一次性设定统一日费率 |
| `POST /api/v1/finance/vouchers` | 入金 / 补贴 / 退现凭单（幂等） |
| `POST /api/v1/finance/settlements` | 结算到指定已结束 UTC 日期 |
| `GET  /api/v1/finance/bills` / `/bills/{id}` | 已出账单与明细 |
| `GET  /api/v1/finance/status` | 账面余额与最多可退现金 |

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
- 路网一旦存在许可或封闭即禁止整体替换，避免历史事件引用失效的边/节点；一旦配置了
  抢修预约通行时长，路网与时长都冻结，保证历史行程的时刻表永远可复现。
- **时变最短路**：等待只发生在节点、且允许任意等待，因此节点的最早到达标签即可支配所有更晚
  的标签，单标签 Dijkstra 已能得到最早到达行程；每段入口从可用时刻向上取整到整分钟。
- **中断与释放原子化**：封路事件本身携带受影响的行程与停靠记录，一次追加即完成「封闭 +
  释放 + 停靠」，不会出现只释放半条行程的中间状态。
