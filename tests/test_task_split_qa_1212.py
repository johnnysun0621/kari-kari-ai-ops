"""M4-25 2026-12-12 QA 回報的 4 個問題（人員獨立性 3 個、資料完整性 1 個）的回歸測試。"""
import asyncio
from datetime import datetime
from types import SimpleNamespace

from cogs import channel_guard, tasks_artist
from services import repositories, task_split

from tests.test_task_split import FakeNotion, shared_task, submission

import config

TZ = config.TZ
ARTIST = repositories.Artist(page_id="a-soma", name="SOMA", discord_user_id="100")


def _parent():
    return shared_task(child_task_page_ids=["child-a-soma", "child-a-fang"],
                       discord_notified_at=datetime(2026, 12, 10, tzinfo=TZ))


def _child(artist="a-soma", **overrides):
    values = dict(
        page_id=f"child-{artist}", name="12/6（日）week1 周練習", status="進行中", task_type=None,
        artist_page_ids=[artist], parent_task_page_ids=["parent"], discord_visible=True,
        discord_notified_at=datetime(2026, 12, 10, tzinfo=TZ), url=f"https://notion.so/child-{artist}",
    )
    values.update(overrides)
    return repositories.TaskItem(**values)


def _interaction():
    sent = []

    async def defer(**_kw):
        return None

    async def followup_send(content, **_kw):
        sent.append(content)

    interaction = SimpleNamespace(
        user=SimpleNamespace(id=100), client=None, message=None,
        response=SimpleNamespace(defer=defer), followup=SimpleNamespace(send=followup_send),
    )
    return interaction, sent


def _card_mocks(monkeypatch, child):
    """藝人按的是拆之前收到的共用任務卡：卡片上是母任務 ID，導過去是他自己的子任務。"""
    writes = {}

    async def get_task(task_id):
        return _parent() if task_id == "parent" else None

    async def find_artist(_uid):
        return ARTIST

    async def resolve(task, artist_page_id, *, brief=True):
        return child if task is not None and task.page_id == "parent" else task

    async def record(name):
        async def fn(page_id, *args, **kwargs):
            writes.setdefault(name, []).append(page_id)
            return True
        return fn

    async def log_event(**_kw):
        return None

    async def nothing(*_a, **_kw):
        return 0

    monkeypatch.setattr(repositories, "get_task", get_task)
    monkeypatch.setattr(repositories, "find_artist_by_discord_id", find_artist)
    monkeypatch.setattr(repositories, "resolve_split_task", resolve)
    for name in ("acknowledge_task", "append_task_feedback", "return_task_after_artist_concern"):
        monkeypatch.setattr(repositories, name, asyncio.run(record(name)))
    monkeypatch.setattr(tasks_artist.audit, "log_event", log_event)
    monkeypatch.setattr(tasks_artist, "mark_previous_notifications_received", nothing)
    monkeypatch.setattr(tasks_artist, "after_concern_reported", nothing)
    monkeypatch.setattr(channel_guard, "try_send", nothing)
    monkeypatch.setattr(channel_guard, "ops_channel", lambda _client: None)
    return writes


# ---------- BUG 01：一人按「這筆不行」，只退回他自己那份 ----------

def test_bug01_concern_on_old_shared_card_returns_only_own_child(monkeypatch):
    writes = _card_mocks(monkeypatch, _child())
    modal = tasks_artist.TaskConcernModal("parent")
    modal.choice._values = ["時間撞到"]
    modal.reason._value = ""
    interaction, _sent = _interaction()

    asyncio.run(modal.on_submit(interaction))

    assert writes["append_task_feedback"] == ["child-a-soma"]
    assert writes["return_task_after_artist_concern"] == ["child-a-soma"]
    assert "parent" not in sum(writes.values(), [])


# ---------- BUG 02：按「收到任務」，記在他自己那份 ----------

def test_bug02_receipt_on_old_shared_card_writes_own_child(monkeypatch):
    writes = _card_mocks(monkeypatch, _child())
    interaction, sent = _interaction()

    asyncio.run(tasks_artist.TaskReceiptButton("parent").callback(interaction))

    assert writes["acknowledge_task"] == ["child-a-soma"]
    assert sent == []


def test_bug02_receive_all_on_old_bundle_writes_own_child(monkeypatch):
    writes = _card_mocks(monkeypatch, _child())

    async def brief(task_id):
        return _parent() if task_id == "parent" else None

    async def nothing(*_a, **_kw):
        return None

    monkeypatch.setattr(repositories, "get_task_brief", brief)
    monkeypatch.setattr(tasks_artist.task_bundle, "bundle_for", lambda _state, _bid: {"task_ids": ["parent"]})
    monkeypatch.setattr(tasks_artist.notification_log, "persist", lambda: None)
    monkeypatch.setattr(tasks_artist, "clear_old_notifications", nothing)
    interaction, _sent = _interaction()

    async def edit(**_kw):
        return None

    message = SimpleNamespace(channel=SimpleNamespace(id=1), id=2, edit=edit)
    try:
        asyncio.run(tasks_artist.receive_bundle(interaction, "b1", message))
    except Exception:
        pass  # 收尾訊息的細節不是這裡要測的；重點是寫到哪一份
    assert writes["acknowledge_task"] == ["child-a-soma"]


# ---------- BUG 03：拆之前只有一人按過收到，拆完只有他算收到 ----------

def _run_first_split(monkeypatch, acked_discord_ids):
    fake = FakeNotion()
    fake.install(monkeypatch)
    artists = {
        "a-soma": repositories.Artist(page_id="a-soma", name="SOMA", discord_user_id="100"),
        "a-fang": repositories.Artist(page_id="a-fang", name="方晨", discord_user_id="200"),
        "a-cai": repositories.Artist(page_id="a-cai", name="采奕", discord_user_id="300"),
    }
    lookups = []

    async def acked(event_name, target_url):
        lookups.append((event_name, target_url))
        return set(acked_discord_ids)

    async def artist_map():
        return artists

    monkeypatch.setattr(task_split.audit, "successful_event_discord_ids", acked)
    monkeypatch.setattr(repositories, "get_artist_map", artist_map)
    parent = shared_task(artist_page_ids=["a-soma", "a-fang", "a-cai"],
                         discord_notified_at=datetime(2026, 12, 10, tzinfo=TZ),
                         discord_acknowledged_at=datetime(2026, 12, 10, 9, tzinfo=TZ))
    asyncio.run(task_split.process_parent(parent, {}))
    return {artist: kwargs for artist, kwargs in fake.created}, lookups, parent


def test_bug03_only_the_artist_who_pressed_is_acknowledged(monkeypatch):
    created, lookups, parent = _run_first_split(monkeypatch, {"100"})
    assert lookups == [(f"藝人收到任務｜{parent.name}", parent.url)]
    assert created["a-soma"]["acknowledged_at"] == parent.discord_acknowledged_at
    assert created["a-fang"]["acknowledged_at"] is None
    assert created["a-cai"]["acknowledged_at"] is None
    # 三人都收過卡：一樣當成已派發，不會多收一張
    assert all(k["notified_at"] == parent.discord_notified_at for k in created.values())


def test_bug03_no_record_means_nobody_acknowledged(monkeypatch):
    created, _lookups, _parent = _run_first_split(monkeypatch, set())
    assert all(k["acknowledged_at"] is None for k in created.values())


def test_bug03_nobody_pressed_skips_lookup(monkeypatch):
    fake = FakeNotion()
    fake.install(monkeypatch)
    called = []

    async def acked(*args):
        called.append(args)
        return set()

    monkeypatch.setattr(task_split.audit, "successful_event_discord_ids", acked)
    parent = shared_task(discord_notified_at=datetime(2026, 12, 10, tzinfo=TZ))
    asyncio.run(task_split.process_parent(parent, {}))
    assert called == []
    assert all(k["acknowledged_at"] is None for _, k in fake.created)


# ---------- BUG 04：上一輪沒搬成功的交件，下一輪補搬 ----------

def test_bug04_leftover_submission_is_relinked_next_round(monkeypatch):
    left = submission("sub-soma", "a-soma", "待審核", datetime(2026, 12, 9, tzinfo=TZ))
    fake = FakeNotion(children=[_child("a-soma"), _child("a-fang")], submissions=[left])
    fake.install(monkeypatch)

    result = asyncio.run(task_split.process_parent(_parent(), {}))

    assert fake.created == []
    assert fake.relinked == [("sub-soma", "child-a-soma", True)]
    assert result.relinked == [(left.name, "a-soma")]


def test_bug04_leftover_is_not_latest_when_child_has_newer(monkeypatch):
    left = submission("sub-old", "a-soma", "待審核", datetime(2026, 12, 9, tzinfo=TZ))
    newer = dataclass_replace(submission("sub-new", "a-soma", "待審核", datetime(2026, 12, 11, tzinfo=TZ)),
                              task_page_ids=["child-a-soma"])
    fake = FakeNotion(children=[_child("a-soma"), _child("a-fang")], submissions=[left, newer])
    fake.install(monkeypatch)

    asyncio.run(task_split.process_parent(_parent(), {}))

    assert fake.relinked == [("sub-old", "child-a-soma", False)]


def test_bug04_failed_relink_is_retried(monkeypatch):
    """第一輪建好子任務但改接時 Notion 失敗；第二輪子任務已存在，仍要補搬。"""
    sub = submission("sub-soma", "a-soma", "需修改", datetime(2026, 12, 9, tzinfo=TZ))
    fake = FakeNotion(submissions=[sub])
    fake.install(monkeypatch)

    async def broken(*_a, **_kw):
        raise RuntimeError("Notion 502")

    monkeypatch.setattr(repositories, "relink_submission", broken)
    parent = shared_task(discord_notified_at=datetime(2026, 12, 10, tzinfo=TZ))
    state: dict = {}
    try:
        asyncio.run(task_split.process_parent(parent, state))
    except RuntimeError:
        pass
    assert [a for a, _ in fake.created] == ["a-soma", "a-fang"]

    # 第二輪：子任務已建好，交件還在母任務上
    fake2 = FakeNotion(children=[_child("a-soma", status="需修改"), _child("a-fang")], submissions=[sub])
    fake2.install(monkeypatch)
    parent2 = shared_task(child_task_page_ids=["child-a-soma", "child-a-fang"],
                          discord_notified_at=parent.discord_notified_at)
    asyncio.run(task_split.process_parent(parent2, state))
    assert fake2.created == []
    assert fake2.relinked == [("sub-soma", "child-a-soma", True)]


def dataclass_replace(obj, **changes):
    import dataclasses
    return dataclasses.replace(obj, **changes)
