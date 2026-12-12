"""M3-33：「提醒確認」寫出是哪一次提醒＋半夜按前一天的早報照樣記下來。

2026-11-26 李葳：11/26 的課設了「1 天前」，欄位只看到一排「早報｜…」，看不出 11/25 那行就是 1 天前；
同一天辰葳 02:27 按 11/25 早報的「我看完了」，被回「這是之前的早報」沒記錄。
"""
import asyncio
import dataclasses
from datetime import date, datetime
from types import SimpleNamespace

import pytest

import config
from cogs import briefing
from services import daily_briefing, notification_log, repositories, task_notifications

TZ = config.TZ
NOW = datetime(2026, 11, 25, 9, 2, tzinfo=TZ)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(notification_log, "STATE_PATH", tmp_path / "log.json")
    notification_log.reset_for_tests()
    monkeypatch.setattr(config, "TENANT", dataclasses.replace(config.TENANT, daily_briefing_enabled=True))
    yield
    notification_log.reset_for_tests()


def task(page_id, status="進行中", *, end=datetime(2026, 11, 26, 13, tzinfo=TZ), reminder_ack=""):
    return repositories.TaskItem(
        page_id=page_id, name=f"任務{page_id}", status=status, task_type=None,
        artist_page_ids=["a1"], discord_visible=True, end=end, end_has_time=True,
        discord_acknowledged_at=NOW, reminder_ack=reminder_ack,
    )


# ---------- 階段名稱 ----------

def test_快到期寫出這次的提醒階段():
    item = daily_briefing.BriefingItem(task("class"), daily_briefing.SECTION_DUE_SOON)
    assert daily_briefing.ack_stage_label(item, {"class": ["1 天前"]}) == "早報・1 天前"
    assert daily_briefing.ack_stage_label(item, {"class": ["3 天前", "1 天前"]}) == "早報・3 天前、1 天前"


def test_逾期與需修改寫區塊名稱_查不到階段就只寫早報():
    late = daily_briefing.BriefingItem(task("late", "已逾期"), daily_briefing.SECTION_OVERDUE)
    fix = daily_briefing.BriefingItem(task("fix", "需修改"), daily_briefing.SECTION_NEEDS_FIX)
    soon = daily_briefing.BriefingItem(task("soon"), daily_briefing.SECTION_DUE_SOON)
    assert daily_briefing.ack_stage_label(late, {}) == "早報・已逾期"
    assert daily_briefing.ack_stage_label(fix, {}) == "早報・需修改"
    assert daily_briefing.ack_stage_label(soon, {}) == "早報"


def test_is_briefing_stage():
    assert task_notifications.is_briefing_stage("早報")
    assert task_notifications.is_briefing_stage("早報・1 天前")
    assert not task_notifications.is_briefing_stage("1 天前")
    assert not task_notifications.is_briefing_stage("早報看完")


# ---------- 發早報與按「我看完了」 ----------

@pytest.fixture
def env(monkeypatch):
    tasks = [task("class"), task("late", "已逾期", end=datetime(2026, 11, 20, tzinfo=TZ))]
    lines = []

    async def brief(tid):
        return next(t for t in tasks if t.page_id == tid)

    monkeypatch.setattr(repositories, "get_task_brief", brief)

    async def get_active_tasks():
        return tasks

    async def get_artist_map():
        return {"a1": repositories.Artist(page_id="a1", name="采奕", discord_user_id="1")}

    async def append(page_id, line):
        lines.append((page_id, line))
        return True

    async def noop(**kwargs):
        return None

    monkeypatch.setattr(repositories, "get_active_tasks", get_active_tasks)
    monkeypatch.setattr(repositories, "get_artist_map", get_artist_map)
    monkeypatch.setattr(repositories, "append_reminder_ack_line", append)
    monkeypatch.setattr(briefing.audit, "log_event", noop)
    return SimpleNamespace(tasks=tasks, lines=lines)


class Client:
    def __init__(self):
        self.sent = []
        client = self

        class User:
            async def send(self, content, view=None):
                client.sent.append(content)
                return SimpleNamespace(id=1000 + len(client.sent), channel=SimpleNamespace(id=900))

        self.user = User()

    async def fetch_user(self, _):
        return self.user


def press_ack(day_code, when, monkeypatch):
    monkeypatch.setattr(briefing, "datetime", SimpleNamespace(now=lambda tz=None: when, strptime=datetime.strptime))
    replies, edits = [], []

    async def send_message(content, **kwargs):
        replies.append(content)

    async def edit_message(**kwargs):
        edits.append(kwargs)

    interaction = SimpleNamespace(
        user=SimpleNamespace(id=1), response=SimpleNamespace(send_message=send_message, edit_message=edit_message),
    )
    asyncio.run(briefing.BriefingAckButton(day_code).callback(interaction))
    return replies, edits


def test_早報送出與看完都寫出是哪一次提醒(env, monkeypatch):
    state = notification_log.shared()
    daily_briefing.queue_stages(state, "class", ["1 天前"], NOW)

    asyncio.run(briefing.send_daily_briefings(Client(), NOW))

    assert sorted(env.lines) == [
        ("class", "早報・1 天前｜11/25 09:02｜已發送給 1 人"),
        ("late", "早報・已逾期｜11/25 09:02｜已發送給 1 人"),
    ]
    env.lines.clear()

    replies, edits = press_ack("20261125", NOW.replace(hour=16, minute=59), monkeypatch)

    assert replies == [] and edits
    assert sorted(env.lines) == [
        ("class", "早報・1 天前｜11/25 16:59｜采奕"),
        ("late", "早報・已逾期｜11/25 16:59｜采奕"),
    ]


def test_半夜按前一天的早報_照樣記下來(env, monkeypatch):
    """新早報 9 點才發；00:00～9:00 手上最新的還是前一天那則（2026-11-26 02:27 辰葳）。"""
    state = notification_log.shared()
    daily_briefing.queue_stages(state, "class", ["1 天前"], NOW)
    asyncio.run(briefing.send_daily_briefings(Client(), NOW))
    env.lines.clear()

    replies, _ = press_ack("20261125", datetime(2026, 11, 26, 2, 27, tzinfo=TZ), monkeypatch)

    assert replies == []
    assert ("class", "早報・1 天前｜11/26 02:27｜采奕") in env.lines
    assert daily_briefing.briefing_for(state, 1)["acked_at"]  # 隔天營運早報不會列「昨天的早報沒看」


def test_已經發了新早報_舊的那則還是擋(env, monkeypatch):
    state = notification_log.shared()
    daily_briefing.remember_briefing(state, "1", {"day": "20261126", "task_ids": ["class"]})

    replies, _ = press_ack("20261125", datetime(2026, 11, 26, 10, 0, tzinfo=TZ), monkeypatch)

    assert "之前的早報" in replies[0] and env.lines == []


def test_briefing_is_stale():
    today = date(2026, 11, 26)
    assert not daily_briefing.briefing_is_stale("20261125", "20261125", today)  # 半夜，還沒發新的
    assert daily_briefing.briefing_is_stale("20261125", "20261126", today)       # 新的已經發了
    assert not daily_briefing.briefing_is_stale("20261125", None, today)         # 狀態檔沒紀錄：昨天的算數
    assert daily_briefing.briefing_is_stale("20261123", None, today)


# ---------- /任務總覽 那一行 ----------

def test_任務總覽顯示是哪一次提醒_只算最近一次送出之後按的():
    t = task("class", reminder_ack="\n".join([
        "早報｜11/21 09:02｜已發送給 2 人",          # 舊格式
        "早報｜11/21 09:10｜SOMA",
        "早報・1 天前｜11/25 09:02｜已發送給 2 人",
        "早報・1 天前｜11/25 16:59｜SOMA",
        "早報・1 天前｜11/26 02:27｜采奕",          # 半夜才按，日期是隔天
    ]))
    assert task_notifications.reminder_ack_summary(t, ["采奕", "SOMA"]) == "提醒確認（11/25 早報・1 天前）：2/2 ✓（采奕、SOMA）"


def test_任務總覽_新的早報送出後前一天按的不算():
    t = task("class", reminder_ack="\n".join([
        "早報・3 天前｜11/23 09:02｜已發送給 2 人",
        "早報・3 天前｜11/23 10:04｜SOMA",
        "早報・1 天前｜11/25 09:02｜已發送給 2 人",
    ]))
    assert task_notifications.reminder_ack_summary(t, ["采奕", "SOMA"]) == "提醒確認（11/25 早報・1 天前）：0/2 ✓"
