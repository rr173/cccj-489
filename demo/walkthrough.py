#!/usr/bin/env python3
"""
Device handover sheet — end-to-end walkthrough against a real Pretalx backend.

This script:
  1. bootstraps a fresh SQLite Pretalx database and runs all migrations;
  2. seeds an event with halls, numbered devices and existing organizer
     accounts (master control + warehouse + hall handlers);
  3. publishes agenda version v1 through Pretalx' REAL release entry point
     (POST /orga/event/<slug>/schedule/release -> ScheduleReleaseView ->
      Schedule.freeze -> schedule_release signal -> handover reconciliation);
  4. master control assigns devices to published reports via the JSON API;
  5. plays the three required situations before publishing v2:
       A. signed/received before a room change;
       B. device handed out but still in transit when the destination changes;
       C. same hall / same device adjacent sessions with in-place continuation;
  6. edits the draft agenda and publishes v2 through the same real entry;
  7. prints, for every situation, the single next step the现场 sees and the
     ready/waiting status master control sees;
  8. resolves the flows through the API (including rejected stale/wrong-location
     confirmations and the conflict pause + return-allowed rule).

Run:
    PYTHONPATH=/workspace/src \\
    /home/node/work/venv/bin/python /workspace/demo/walkthrough.py

Optional env: DEMO_DATA_DIR (default /tmp/devicehandover-demo).
The script exits non-zero if any asserted expectation fails.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

# --- Configuration must happen before importing Django/pretalx -------------
DATA_DIR = Path(os.environ.get("DEMO_DATA_DIR", "/tmp/devicehandover-demo"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "demo.sqlite3"
if DB_PATH.exists():
    DB_PATH.unlink()

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pretalx.settings")
os.environ["PRETALX_DB_TYPE"] = "sqlite3"
os.environ["PRETALX_DB_NAME"] = str(DB_PATH)
os.environ["PRETALX_DATA_DIR"] = str(DATA_DIR)
os.environ.setdefault("PRETALX_SITE_URL", "http://demo.local")

import django  # noqa: E402

django.setup()

from django.core.management import call_command  # noqa: E402
from django.test import Client as DjangoClient  # noqa: E402
from django_scopes import scopes_disabled  # noqa: E402
from rest_framework.test import APIClient  # noqa: E402

from pretalx.devicehandover.models import OrderPhase  # noqa: E402
from pretalx.event.models import Event, Organiser, Team  # noqa: E402
from pretalx.person.models import User  # noqa: E402
from pretalx.person.models.auth_token import UserApiToken  # noqa: E402
from pretalx.schedule.models import Room, TalkSlot  # noqa: E402
from pretalx.submission.models import Submission, SubmissionType  # noqa: E402

UTC = ZoneInfo("UTC")
EVENT_SLUG = "device-demo"
ANCHOR = dt.datetime(2026, 12, 8, 9, 0, tzinfo=UTC)


def at(hour: int, minute: int = 0) -> dt.datetime:
    return ANCHOR + dt.timedelta(hours=hour - 9, minutes=minute)


# --- Output helpers ---------------------------------------------------------

FAILURES: list[str] = []


def banner(title: str) -> None:
    print("\n" + "=" * 78)
    print(f"  {title}")
    print("=" * 78)


def section(title: str) -> None:
    print(f"\n--- {title}")


def check(condition: bool, message: str) -> None:
    mark = "PASS" if condition else "FAIL"
    print(f"  [{mark}] {message}")
    if not condition:
        FAILURES.append(message)


def j(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)


def chinese_next(action: dict | None, device_code: str) -> str:
    if not action or not action.get("action"):
        label = (action or {}).get("label", "")
        if label == "waiting_for_previous_session":
            return f"等待前一场 { (action or {}).get('waiting_for') } 签收后，本厅才能确认留场接续"
        if label == "device_continues_to_next_session":
            return f"设备 {device_code} 留场接续下一场 {(action or {}).get('continues_to')}（本单无需再操作）"
        return "当前没有可执行的下一步"
    loc = action.get("location") or {}
    room = loc.get("room_name") or "库房"
    kind = action.get("kind")
    if action["action"] == "give":
        if kind == "return":
            return f"【{room} 经办人】确认交出 {device_code}（交回库房）"
        if kind == "transfer":
            return f"【{room} 经办人（旧厅）】确认交出 {device_code}（跨厅移交）"
        return f"【{room} 经办人 / 库房】确认首次交出 {device_code}"
    if action["action"] == "receive":
        if kind == "return" and action.get("location", {}).get("kind") == "warehouse":
            return f"【库房经办人】确认接收 {device_code} 回库（在途改址后的回收）"
        return f"【{room} 经办人（接收厅）】确认接收 {device_code}"
    if action["action"] == "continue":
        return f"【{room} 经办人】确认 {device_code} 同厅留场接续"
    return str(action)


# --- Bootstrap database -----------------------------------------------------

banner("0. 初始化 Pretalx 后端（SQLite + 全部迁移）")
call_command("migrate", interactive=False, verbosity=0)
print(f"  数据库: {DB_PATH}")


# --- Seed domain data -------------------------------------------------------

with scopes_disabled():
    organiser = Organiser.objects.create(name="Demo Conference Org", slug="demo-org")
    event = Event.objects.create(
        name="同传设备交接演示大会",
        slug=EVENT_SLUG,
        is_public=True,
        email="orga@demo.local",
        date_from=dt.date(2026, 12, 8),
        date_to=dt.date(2026, 12, 9),
        organiser=organiser,
    )
    event.feature_flags["export_html_on_release"] = False
    event.save()

    master = User.objects.create_user(
        email="master@demo.local", password="master-pass-1!", name="总控调度员"
    )
    master_team = Team.objects.create(
        name="总控组",
        organiser=organiser,
        all_events=True,
        can_create_events=True,
        can_change_teams=True,
        can_change_organiser_settings=True,
        can_change_event_settings=True,
        can_change_submissions=True,
    )
    master_team.members.add(master)

    staff_team = Team.objects.create(name="库房与会场经办人", organiser=organiser)
    staff_team.limit_events.add(event)

    users: dict[str, User] = {}
    for key, email, name in [
        ("wh", "warehouse@demo.local", "库房经办人"),
        ("h1", "hall1@demo.local", "1号厅经办人"),
        ("h2", "hall2@demo.local", "2号厅经办人"),
        ("h3", "hall3@demo.local", "3号厅经办人"),
        ("h4", "hall4@demo.local", "4号厅经办人"),
        ("h5", "hall5@demo.local", "5号厅经办人"),
    ]:
        user = User.objects.create_user(
            email=email, password="handler-pass-1!", name=name
        )
        staff_team.members.add(user)
        users[key] = user

    rooms = {
        "r1": Room.objects.create(event=event, name="1号厅", position=1),
        "r2": Room.objects.create(event=event, name="2号厅", position=2),
        "r3": Room.objects.create(event=event, name="3号厅", position=3),
        "r4": Room.objects.create(event=event, name="4号厅", position=4),
        "r5": Room.objects.create(event=event, name="5号厅", position=5),
    }

    # Devices are created through the service/API below; here just make the
    # submission type and reports + WIP slots for v1.
    submission_type = SubmissionType.objects.create(
        event=event, name="Keynote", default_duration=60
    )

    reports: dict[str, Submission] = {}

    def add_report(key, code, title, room_key, start, minutes=60):
        sub = Submission.objects.create(
            event=event,
            title=title,
            code=code,
            submission_type=submission_type,
            content_locale="zh",
            state="confirmed",
        )
        TalkSlot.objects.create(
            schedule=event.wip_schedule,
            submission=sub,
            room=rooms[room_key],
            start=start,
            end=start + dt.timedelta(minutes=minutes),
            is_visible=True,
        )
        reports[key] = sub
        return sub

    add_report("A", "TALK-A", "AI 同传：开幕主题报告（换厅情形）", "r1", at(10))
    add_report("B", "TALK-B", "安全议题：应急更新（在途改址情形）", "r1", at(12))
    add_report("C1", "TALK-C1", "同厅接续第一场", "r3", at(9))
    add_report("C2", "TALK-C2", "同厅接续第二场（衔接）", "r3", at(10))
    add_report("U", "TALK-U", "无关报告：日程仅微调", "r4", at(14))
    add_report("F1", "TALK-F1", "冲突安排 F1", "r5", at(13))
    add_report("F2", "TALK-F2", "冲突安排 F2", "r5", at(14))

    tokens: dict[str, str] = {}
    for key, user in [("master", master), *users.items()]:
        token = UserApiToken.objects.create(name=f"demo-{key}", user=user)
        token.events.add(event)
        tokens[key] = token.token


def api_client(key: str) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {tokens[key]}")
    return client


API = f"/api/events/{EVENT_SLUG}/device-handover"
orga_client = DjangoClient()
orga_client.force_login(master)


def api_call(key: str, method: str, path: str, payload=None, expect=(200, 201, 204)):
    client = api_client(key)
    response = getattr(client, method)(f"{API}{path}", payload or {}, format="json")
    ok = response.status_code in expect
    body = response.data if hasattr(response, "data") else None
    print(
        f"    {key:7s} {method.upper():4s} {path:42s} -> {response.status_code} "
        f"{'OK' if ok else 'EXPECTED-REJECT'}"
    )
    if not ok:
        print(f"             response: {j(body)}")
    return response, ok


def board():
    return api_client("master").get(f"{API}/board/").data


def sheet_row(code: str):
    data = api_client("master").get(f"{API}/sheet/").data
    return next(o for o in data["orders"] if o["report"]["code"] == code), data


def worklist(key: str):
    return api_client(key).get(f"{API}/my-actions/").data


# --- Step 1: publish v1 through the REAL release entry ----------------------

banner("1. 从真实议程发布入口发布版本 v1")
release_url = str(event.orga_urls.release_schedule)
print(f"  POST {release_url}  (logged in as 总控 {master.email})")
response = orga_client.post(release_url, data={"version": "v1"})
check(
    response.status_code == 302,
    f"真实发布入口返回 302 重定向（实际 {response.status_code}）",
)
with scopes_disabled():
    v1 = event.schedules.get(version="v1")
    check(v1.published is not None, "Schedule v1 已标记 published")
# The HTTP request resolves its own Event instance; drop this process' cached
# wip_schedule so subsequent draft edits target the NEW WIP (not frozen v1).
event = Event.objects.get(pk=event.pk)
board_data = board()
check(
    board_data["published_version"] == "v1",
    f"交接单已随发布信号对账，当前版本={board_data['published_version']}，board rev={board_data['board_revision']}",
)


# --- Step 2: master creates devices, designates handlers, assigns -----------

banner("2. 总控录入设备、指定经办人，并给公开议程报告指派设备（API）")
for code, label in [
    ("D-001", "1号厅同传主机"),
    ("D-002", "1/2号厅机动机"),
    ("D-003", "3号厅接续机"),
    ("D-004", "4号厅同传机"),
    ("D-005", "5号厅冲突试验机"),
    ("D-006", "备用机"),
]:
    resp, ok = api_call(
        "master", "post", "/devices/", {"code": code, "label": label}, (201,)
    )
    check(ok, f"创建设备 {code}")

for key, email, kind, room_key in [
    ("wh", "warehouse@demo.local", "warehouse", None),
    ("h1", "hall1@demo.local", "room", "r1"),
    ("h2", "hall2@demo.local", "room", "r2"),
    ("h3", "hall3@demo.local", "room", "r3"),
    ("h4", "hall4@demo.local", "room", "r4"),
    ("h5", "hall5@demo.local", "room", "r5"),
]:
    payload = {"user_email": email, "location_kind": kind}
    if room_key:
        with scopes_disabled():
            payload["room_id"] = rooms[room_key].pk
    resp, ok = api_call("master", "post", "/handlers/", payload, (201,))
    check(
        ok, f"指定经办人 {email} -> {kind}{':' + room_key if room_key else '（库房）'}"
    )

assignments = [
    ("A", "D-001"),
    ("B", "D-002"),
    ("C1", "D-003"),
    ("C2", "D-003"),  # adjacent same room/device
    ("U", "D-004"),
    ("F1", "D-005"),
    ("F2", "D-005"),  # back-to-back in v1
]
order_ids: dict[str, int] = {}
for report_key, device_code in assignments:
    payload = {"submission_code": reports[report_key].code, "device_code": device_code}
    resp, ok = api_call("master", "post", "/assignments/", payload, (201,))
    check(ok, f"指派 {reports[report_key].code} -> {device_code}")
    order_ids[report_key] = resp.data["id"]

c2_row, _ = sheet_row("TALK-C2")
check(
    c2_row["phase"] == "wait_continue" and c2_row["continuation_of"] == "TALK-C1",
    "同厅相邻的 C2 自动建立留场接续关系（不再要求库房二次交出）",
)


# --- Step 3: pre-v2 sign-offs for the three situations ----------------------

banner("3. 版本 v2 发布前：完成情形一/三的签收，制造情形二的在途状态")

section("情形一 A（TALK-A / D-001 / 1号厅）：库房交出 -> 1号厅签收")
r, ok = api_call("wh", "post", f"/orders/{order_ids['A']}/give/", {})
check(ok, "库房确认交出 D-001")
r, ok = api_call("h1", "post", f"/orders/{order_ids['A']}/receive/", {})
check(ok and r.data["phase"] == OrderPhase.READY, "1号厅确认接收 D-001，A 已就绪")

section("情形二 B（TALK-B / D-002 / 1号厅）：库房已交出，1号厅尚未接收（设备在途）")
r, ok = api_call("wh", "post", f"/orders/{order_ids['B']}/give/", {})
check(ok, "库房确认交出 D-002（此后 1号厅未签收）")

section("情形三 C（TALK-C1/C2 / D-003 / 3号厅）：C1 完成签收，C2 等待留场接续")
r, ok = api_call("wh", "post", f"/orders/{order_ids['C1']}/give/", {})
check(ok, "库房确认交出 D-003（第一场 C1）")
r, ok = api_call("h3", "post", f"/orders/{order_ids['C1']}/receive/", {})
check(ok and r.data["phase"] == OrderPhase.READY, "3号厅签收 C1 的 D-003")

section("无关报告 U（TALK-U / D-004 / 4号厅）：同样已签收（用于验证改时间不失效）")
api_call("wh", "post", f"/orders/{order_ids['U']}/give/", {})
api_call("h4", "post", f"/orders/{order_ids['U']}/receive/", {})


# --- Step 4: edit draft agenda and publish v2 through the real entry ---------

banner("4. 议程草稿照常编辑，然后从真实入口发布版本 v2")
with scopes_disabled():
    # A: 1号厅 -> 2号厅
    slot_a = event.wip_schedule.talks.get(submission=reports["A"])
    slot_a.room = rooms["r2"]
    slot_a.save()
    # B: 1号厅 -> 2号厅（在途改址）
    slot_b = event.wip_schedule.talks.get(submission=reports["B"])
    slot_b.room = rooms["r2"]
    slot_b.save()
    # C: 不变（同厅留场情形保持）
    # U: 仅时间微调 14:00 -> 14:30，会场不变
    slot_u = event.wip_schedule.talks.get(submission=reports["U"])
    slot_u.start = at(14, 30)
    slot_u.end = at(15, 30)
    slot_u.save()
    # F2: 提前到 13:30-14:30，与 F1(13:00-14:00) 重叠 -> 冲突
    slot_f2 = event.wip_schedule.talks.get(submission=reports["F2"])
    slot_f2.start = at(13, 30)
    slot_f2.end = at(14, 30)
    slot_f2.save()

print(
    "  草稿改动: A 换厅 1->2；B 换厅 1->2（在途）；U 仅改时间；F2 改时间后与 F1 重叠；C 不变"
)
response = orga_client.post(release_url, data={"version": "v2"})
check(
    response.status_code == 302,
    f"真实发布入口发布 v2 返回 302（实际 {response.status_code}）",
)
with scopes_disabled():
    v2 = event.schedules.get(version="v2")
check(v2.published is not None, "Schedule v2 已发布，议程照常上线（冲突不阻止发布）")


# --- Step 5: what the现场 sees and what master sees -------------------------

banner("5. 发布 v2 后：现场的唯一下一步 与 总控的就绪状态")

rows = {
    code: sheet_row(code)[0]
    for code in [
        "TALK-A",
        "TALK-B",
        "TALK-C1",
        "TALK-C2",
        "TALK-U",
        "TALK-F1",
        "TALK-F2",
    ]
}

section("情形一：换厅前已经签收（A：D-001 实际仍在旧厅 1号厅保管）")
a = rows["TALK-A"]
print(
    f"  交接单 A: phase={a['phase']}, 计划会场={a['plan']['room_name']}, "
    f"当前保管={a['custody_room']['room_name']}"
)
print(f"  >> 1号厅现场下一步: {chinese_next(a['next_action'], 'D-001')}")
print(f"  >> 2号厅现场下一步: 暂无可执行步骤（必须等旧厅交出）")
check(
    a["next_action"]["action"] == "give"
    and a["next_action"]["location"]["room_id"] == rooms["r1"].pk,
    "A 的唯一下一步是旧厅 1号厅确认交出",
)
# 误用新厅账号尝试交出 -> 拒绝
resp, _ = api_call("h2", "post", f"/orders/{order_ids['A']}/give/", {}, (403,))
check(resp.status_code == 403, "2号厅经办人不能替旧厅确认交出（地点鉴权）")

section("情形二：换厅时设备在途（B：D-002 已交出、1号厅未接收，目的地改为 2号厅）")
b = rows["TALK-B"]
print(f"  交接单 B: phase={b['phase']}")
for leg in b["legs"]:
    if leg["status"] != "complete":
        print(
            f"    有效腿: kind={leg['kind']} status={leg['status']} recovery={leg['recovery']} "
            f"from={leg['source']['kind']}:{leg['source']['room_name']} -> "
            f"to={leg['destination']['kind']}:{leg['destination']['room_name']}"
        )
print(f"  >> 库房现场下一步: {chinese_next(b['next_action'], 'D-002')}")
print(f"  >> 旧目的地 1号厅: 旧交接单的收货步骤已作废，不能再确认")
check(
    b["next_action"]["action"] == "receive"
    and b["next_action"]["location"]["kind"] == "warehouse",
    "B 的唯一下一步是库房接收回收（旧目的地不得继续收货）",
)
resp, _ = api_call("h1", "post", f"/orders/{order_ids['B']}/receive/", {}, (403,))
check(resp.status_code == 403, "旧厅 1号厅尝试确认收货被拒绝")
# 旧单据 token 复用 -> 409
old_b_token = None
# 从 v1 流程中我们没有保存 token；这里用一个伪造/旧 token 验证陈旧令牌拒绝
resp, _ = api_call(
    "wh",
    "post",
    f"/orders/{order_ids['B']}/receive/",
    {"step_token": "11111111-1111-1111-1111-111111111111"},
    (409,),
)
check(resp.status_code == 409, "使用过期/旧交接单令牌确认被拒绝（409）")

section("情形三：同厅留场接续（C1/C2：D-003 同在 3号厅，时间首尾相接）")
c1, c2 = rows["TALK-C1"], rows["TALK-C2"]
print(
    f"  C1: phase={c1['phase']}（已签收，设备在 3号厅）；next={c1['next_action']['label']}"
)
print(f"  C2: phase={c2['phase']} continuation_of={c2['continuation_of']}")
print(f"  >> 3号厅现场下一步（C2）: {chinese_next(c2['next_action'], 'D-003')}")
check(
    c2["next_action"]["action"] == "continue"
    and c2["next_action"]["location"]["room_id"] == rooms["r3"].pk,
    "C2 的唯一下一步是 3号厅确认留场接续，无需回库",
)

section("无关报告日程变更（U：仅时间调整）")
u = rows["TALK-U"]
print(
    f"  U: phase={u['phase']}（签收记录仍然有效）；计划时间已更新为 {u['plan']['start']}"
)
check(
    u["phase"] == OrderPhase.READY
    and len([l for l in u["legs"] if l["status"] == "complete"]) == 1,
    "仅变更无关报告日程不使有效交接单/签收失效",
)

section("冲突安排（F1/F2：D-005 时段重叠，议程照常发布）")
f1, f2 = rows["TALK-F1"], rows["TALK-F2"]
print(
    f"  F1 conflict={f1['conflict']} with={[x['report_code'] for x in f1['conflict_with']]}"
)
print(
    f"  F2 conflict={f2['conflict']} with={[x['report_code'] for x in f2['conflict_with']]}"
)
print(
    f"  F1 下一步 paused={f1['next_action'].get('paused')}：{chinese_next(f1['next_action'], 'D-005')}"
)
check(f1["conflict"] and f2["conflict"], "总控处 F1/F2 被标明冲突待处理")
check(f1["next_action"].get("paused") is True, "冲突安排的新交出被暂停")

section("总控看板（/board/）就绪状态")
bd = board()
print("  summary = " + j(bd["summary"]))
print("  仍在等待的报告:")
for p in bd["pending_reports"]:
    nxt = p["next_action"] or {}
    print(
        f"    - {p['report']['code']:7s} {p['device']} @ {p['room'] or '?':6s} "
        f"phase={p['phase']:13s} next={nxt.get('action') or nxt.get('label')} "
        f"conflict={p['conflict']}"
    )
check(bd["summary"]["conflict"] == 2, "看板冲突计数=2")
not_ready_codes = {p["report"]["code"] for p in bd["pending_reports"]}
check(
    {"TALK-A", "TALK-B", "TALK-C2", "TALK-F1", "TALK-F2"} <= not_ready_codes,
    "总控能区分：A/B/C2/F1/F2 仍在等待，C1/U 已就绪",
)

section("各地点经办人调用 /my-actions/ 看到的现场工单")
for key in ["wh", "h1", "h2", "h3", "h4", "h5"]:
    wl = worklist(key)
    items = [
        (
            i["report"]["code"],
            i["device"]["code"],
            (i["next_action"] or {}).get("action")
            or (i["next_action"] or {}).get("label"),
        )
        for i in wl["actions"]
    ]
    loc_desc = (
        ", ".join(f"{loc['kind']}:{loc['room_name'] or ''}" for loc in wl["locations"])
        or "-"
    )
    print(f"  {key:3s} ({loc_desc}) -> {items}")


# --- Step 6: resolve every flow through the guarded API ---------------------

banner("6. 按现场唯一的下一步完成交接（重复/越权/旧单均无法再搬设备）")

section("情形一收尾：旧厅 1号厅交出 -> 新厅 2号厅接收")
r, ok = api_call("h1", "post", f"/orders/{order_ids['A']}/give/", {})
check(ok and r.data["phase"] == OrderPhase.WAIT_RECEIVE, "1号厅确认跨厅交出")
r, ok = api_call("h2", "post", f"/orders/{order_ids['A']}/receive/", {})
check(
    ok
    and r.data["phase"] == OrderPhase.READY
    and r.data["custody_room"]["room_id"] == rooms["r2"].pk,
    "2号厅接收 D-001，A 就绪",
)

section("情形二收尾：库房回收 -> 重新派发给 2号厅 -> 2号厅接收")
r, ok = api_call("wh", "post", f"/orders/{order_ids['B']}/receive/", {})
check(
    ok and r.data["phase"] == OrderPhase.WAIT_GIVE, "库房接收回收后，出现重新交出步骤"
)
r, ok = api_call("wh", "post", f"/orders/{order_ids['B']}/give/", {})
check(ok, "库房向新目的地 2号厅重新交出 D-002")
r, ok = api_call("h2", "post", f"/orders/{order_ids['B']}/receive/", {})
check(ok and r.data["phase"] == OrderPhase.READY, "2号厅接收 D-002，B 就绪")

section("情形三收尾：3号厅确认 C2 留场接续")
r, ok = api_call("h3", "post", f"/orders/{order_ids['C2']}/continue/", {})
check(
    ok and r.data["phase"] == OrderPhase.READY, "C2 留场接续确认完成，C2 就绪（无回库）"
)
resp, _ = api_call("h3", "post", f"/orders/{order_ids['C2']}/continue/", {}, (409,))
check(resp.status_code == 409, "重复提交接续确认被拒绝")

section("冲突规则：暂停新交出；回库仍可完成（U 走完回库）")
resp, _ = api_call("wh", "post", f"/orders/{order_ids['F1']}/give/", {}, (409,))
check(resp.status_code == 409, "冲突未处理前 F1 的库房新交出被拦截（409）")
r, ok = api_call("h4", "post", f"/orders/{order_ids['U']}/give/", {})
check(ok, "U：4号厅确认交出回库（冲突期间回库不受阻）")
r, ok = api_call("wh", "post", f"/orders/{order_ids['U']}/receive/", {})
check(ok and r.data["phase"] == OrderPhase.RETURNED, "U：库房确认回库完成")

section("总控处理冲突：把 F2 改派到备用机 D-006（F2 尚未发生交接，允许改派）")
resp, ok = api_call(
    "master",
    "post",
    "/assignments/",
    {"submission_code": "TALK-F2", "device_code": "D-006"},
    (201,),
)
check(ok, "F2 改派 D-006 成功")
bd = board()
check(
    bd["summary"]["conflict"] == 0,
    f"冲突消除（看板 conflict={bd['summary']['conflict']}）",
)
r, ok = api_call("wh", "post", f"/orders/{order_ids['F1']}/give/", {})
check(ok, "冲突消除后 F1 可正常交出 D-005")
api_call("h5", "post", f"/orders/{order_ids['F1']}/receive/", {})
r, ok = api_call("wh", "post", f"/orders/{order_ids['F2']}/give/", {})
check(ok, "F2 用 D-006 正常交出")
api_call("h5", "post", f"/orders/{order_ids['F2']}/receive/", {})


# --- Step 7: final master board ---------------------------------------------

banner("7. 最终总控看板：就绪状态一览")
bd = board()
print("  summary = " + j(bd["summary"]))
final_rows = api_client("master").get(f"{API}/sheet/").data["orders"]
print(f"  {'报告':8s} {'设备':7s} {'会场':6s} {'状态':12s} {'就绪':6s} 下一步")
for o in sorted(final_rows, key=lambda x: x["report"]["code"]):
    nxt = o["next_action"] or {}
    nxt_text = nxt.get("action") or nxt.get("label") or "—"
    print(
        f"  {o['report']['code']:8s} {o['device']['code']:7s} "
        f"{(o['plan']['room_name'] or '—'):6s} {o['phase']:12s} "
        f"{'是' if o['ready'] else '否':6s} {nxt_text}"
    )

expected_ready = {"TALK-A", "TALK-B", "TALK-C1", "TALK-C2", "TALK-F1", "TALK-F2"}
ready_codes = {o["report"]["code"] for o in final_rows if o["ready"]}
check(expected_ready <= ready_codes, "六个现场报告全部就绪（A/B/C1/C2/F1/F2）")
u_final = next(o for o in final_rows if o["report"]["code"] == "TALK-U")
check(u_final["phase"] == OrderPhase.RETURNED, "U 已完成回库")


# --- Done -------------------------------------------------------------------

banner("演示结论")
if FAILURES:
    print(f"  有 {len(FAILURES)} 项断言失败：")
    for message in FAILURES:
        print(f"   - {message}")
    print(f"\n  数据库保留在 {DB_PATH} 供检查。")
    sys.exit(1)
print("  全部断言通过：两个议程版本均经真实发布入口发布；")
print("  换厅前签收(A)、在途改址(B)、同厅留场(C) 三种情形下，")
print("  现场始终只有一个可执行下一步，总控看板的就绪/等待/冲突状态与之一致；")
print("  旧单复用、重复提交、越地点确认均被服务层拒绝，设备不会被搬动两次。")
print(f"\n  数据库保留在 {DB_PATH}；可用以下方式复查 API：")
print(f"    TOKEN=<master token from {DB_PATH}>  # UserApiToken")
print(
    f"    curl -H 'Authorization: Token <token>' "
    f"http://localhost:8000/api/events/{EVENT_SLUG}/device-handover/board/"
)
