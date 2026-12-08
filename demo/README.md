# 同传设备交接单（Device Handover Sheet）— 演示与调用示例

本目录包含端到端演示脚本 `walkthrough.py` 与一次完整运行的实录
`walkthrough-output.txt`（57 项断言全部通过）。

功能实现位于后端新应用 `src/pretalx/devicehandover/`，测试位于
`src/tests/devicehandover/test_handover.py`（21 个用例，清单见
`backend-tests-output.txt`）。

## 运行演示

演示会在 `/tmp/devicehandover-demo/demo.sqlite3` 上重建一个全新的
Pretalx 数据库、执行全部迁移、播种活动/会场/账号/议程，并**两次通过真实的
议程发布入口**（`POST /orga/event/<slug>/schedule/release`，即
`ScheduleReleaseView → Schedule.freeze → schedule_release` 信号）发布 v1、v2。

```bash
# 依赖安装见仓库根 pyproject.toml（本机已用虚拟环境 /home/node/work/venv）
PYTHONPATH=/workspace/src /home/node/work/venv/bin/python \
    /workspace/demo/walkthrough.py \
    > /workspace/demo/walkthrough-output.txt 2> /tmp/demo-stderr.log
echo $?   # 0 表示全部断言通过
```

演示覆盖题目要求的三种情形（v2 发布后现场看到的下一步 / 总控看板状态）：

| 情形 | 报告/设备 | v1 结束时状态 | v2 改动 | 发布后唯一可执行的下一步 |
|---|---|---|---|---|
| 换厅前已签收 | TALK-A / D-001，1号厅 | 库房交出 + 1号厅接收（ready） | 移到 2号厅 | **旧厅 1号厅确认交出（跨厅移交）** → 2号厅接收 |
| 换厅时设备在途 | TALK-B / D-002，1号厅 | 库房已交出，1号厅未接收 | 目的地改为 2号厅 | **库房确认回收**（旧目的地收货被拒、旧令牌 409）→ 库房重新交出 → 2号厅接收 |
| 同厅留场接续 | TALK-C1/C2 / D-003，3号厅 | C1 已签收，C2 自动建立接续链 | 不变 | **3号厅经办人确认 C2 留场接续**（单次确认，无需回库） |

另外演示了：无关报告 U 仅改时间而有效签收不失效；F1/F2 调整后时段重叠，
议程照常发布、总控标冲突、新交出被 409 暂停而回库仍可完成；总控把 F2
改派备用机后冲突消除并完成交接；重复提交、越地点确认、旧 revision/step
token 全部被拒。

## 运行后端测试

```bash
cd /workspace/src
PRETALX_CONFIG_FILE=tests/ci_sqlite.cfg \
  /home/node/work/venv/bin/python -m pytest tests/devicehandover -q
# 21 passed
```

## HTTP 调用示例

所有接口挂在现有 API 前缀下，使用活动现有组织者账号的 API Token
（`UserApiToken`，与 Pretalx 自带 API 同一套认证）：

```bash
BASE=http://localhost:8000/api/events/device-demo/device-handover
AUTH="Authorization: Token <organizer-or-handler-token>"
CT="Content-Type: application/json"
```

### 1. 总控：录入设备、指定经办人、指派设备

```bash
# 创建设备（编号在活动内唯一）
curl -s -X POST "$BASE/devices/" -H "$AUTH" -H "$CT" \
  -d '{"code": "D-001", "label": "1号厅同传主机"}'

# 指定库房经办人（现有组织者账号邮箱）
curl -s -X POST "$BASE/handlers/" -H "$AUTH" -H "$CT" \
  -d '{"user_email": "warehouse@demo.local", "location_kind": "warehouse"}'

# 指定 1 号厅经办人（room_id 为 /api/events/<e>/rooms/ 的房间 id）
curl -s -X POST "$BASE/handlers/" -H "$AUTH" -H "$CT" \
  -d '{"user_email": "hall1@demo.local", "location_kind": "room", "room_id": 1}'

# 总控给“已排入公开议程”的报告指派设备（报告用 code 或 id）
curl -s -X POST "$BASE/assignments/" -H "$AUTH" -H "$CT" \
  -d '{"submission_code": "TALK-A", "device_code": "D-001"}'
# 同一设备计划时段严格相交才冲突；首尾相接（a.end == b.start）允许。
# 指派时冲突返回 409 device_time_conflict。
```

### 2. 查询入口

```bash
# 完整交接单（每行：计划会场/时间、阶段、设备、签收腿、冲突、唯一下一步）
curl -s "$BASE/sheet/" -H "$AUTH"

# 总控看板：summary 计数 + pending_reports（已就绪 vs 仍在等待）+ 冲突
curl -s "$BASE/board/" -H "$AUTH"

# 现场工单：只返回当前 token 用户被指定的地点上“可执行的下一步”
# （库房账号看到出库/回收；厅账号看到收货/交出/留场接续）
curl -s "$BASE/my-actions/" -H "Authorization: Token <hall1-token>"

# 单行详情 / 手动按最新已发布版本重新对账（安全网）
curl -s "$BASE/orders/1/" -H "$AUTH"
curl -s -X POST "$BASE/reconcile/" -H "$AUTH"
```

`next_action` 的形状：

```json
{
  "action": "give | receive | continue | null",
  "label": "confirm_hand_over | confirm_receipt | confirm_in_place_continuation | ...",
  "location": {"kind": "warehouse|room", "room_id": 1, "room_name": "1号厅"},
  "leg_id": 2,
  "step_token": "uuid-...",
  "kind": "out|transfer|return|continue",
  "paused": false,
  "blocked_reason": null
}
```

### 3. 交接确认（只有相应地点的指定经办人能成功）

```bash
OID=1
# 库房首次交出（OUT 腿；冲突未处理时新交出返回 409）
curl -s -X POST "$BASE/orders/$OID/give/"     -H "Authorization: Token <warehouse-token>" -H "$CT" -d '{}'
# 1号厅接收（必须已有交出；可回传 step_token / revision 做旧单防护）
curl -s -X POST "$BASE/orders/$OID/receive/"  -H "Authorization: Token <hall1-token>"     -H "$CT" \
  -d '{"revision": 3, "step_token": "<next_action.step_token>"}'

# 同厅相邻两场：后一场由该厅人员单次确认留场接续
curl -s -X POST "$BASE/orders/4/continue/"   -H "Authorization: Token <hall3-token>"     -H "$CT" -d '{}'

# 无后续使用：厅方发起交出回库（give），库房确认回库（receive）
curl -s -X POST "$BASE/orders/$OID/give/"     -H "Authorization: Token <hall1-token>"     -H "$CT" -d '{}'
curl -s -X POST "$BASE/orders/$OID/receive/"  -H "Authorization: Token <warehouse-token>" -H "$CT" -d '{}'
```

错误语义：`403 location_handler_required`（不是该地点经办人）、
`409 stale_handover_sheet`（旧 revision/step token）、
`409 invalid_handover_state`（重复/越阶段提交）、
`409 device_time_conflict`（冲突期间暂停新交出）、`404 not_found`。

### 4. 浏览器入口（同一套组织者会话账号）

- 总控/现场看板页：`/orga/event/<slug>/device-handover/`
  （汇总卡片、冲突告警、管理表单、按当前登录人地点渲染的确认按钮）
- 表单 POST 到同前缀下的 `orders/<id>/give|receive|continue/`、
  `manage/`（设备/经办人/指派）、`reconcile/`，带 CSRF 与登录会话。

## 状态机与发布对账要点

- 每个报告（Submission）一行 `HandoverOrder`，跨版本稳定；每次发布
  `Schedule.freeze` 发出 `schedule_release`，接收方在**同一事务**内执行
  `reconcile_schedule`，把计划快照更新到新版本。
- 未交出：新会场/时间直接生效，原 OUT 腿目的地跟随更新。
- 已接收：设备仍归实际接收厅保管；报告换厅则开 `room→room` TRANSFER 腿，
  旧厅先 give、新厅才能 receive；撤下则开 `room→warehouse` RETURN 腿。
- 已交出未接收且目的地变更：旧腿作废，开库房回收腿（`recovery=True`），
  库房 receive 后才自动重开向新目的地的 OUT 腿；旧目的地任何收货请求被拒。
- 同厅同设备相邻场次自动建 `continuation_of` 链；前序 ready 后，
  后序由该厅单次 `continue` 确认即 ready。
- 并发：每个事件以 `HandoverBoard` 行锁串行化发布对账与签收事务
  （PostgreSQL `SELECT ... FOR UPDATE`；SQLite 上由腿/订单的条件
  `UPDATE ... WHERE status=...` 状态守卫保证重复提交只有一次生效），
  因此“签收 vs 发布”无论谁先提交，结果都对应一个一致的先后顺序，
  现场任一时刻只有一个可执行下一步。
