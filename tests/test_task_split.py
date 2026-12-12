"""M4-25：要交件的共用任務拆成每位藝人一份子任務。"""
import asyncio
import dataclasses
from datetime import datetime

import pytest

import config
from services import repositories, task_split

TZ = config.TZ


@pytest.fixture
def split_on(monkeypatch):
    # 名單清空：不管 .env 有沒有設 TASK_SPLIT_ONLY_TASK_IDS，測試都一樣
    monkeypatch.setattr(config, "TENANT", dataclasses.replace(
        config.TENANT, task_split_enabled=True, task_split_only_task_ids=()))


def shared_task(**overrides) -> repositories.TaskItem:
    values = dict(
        page_id="parent",
        name="12/6（日）week1 周練習",
        status="進行中",
        task_type=None,
        artist_page_ids=["a-soma", "a-fang"],
        discord_visible=True,
        open_for_submission=True,
        project_types=["週練習"],
        end=datetime(2026, 12, 7, tzinfo=TZ),
        submission_deadline=datetime(2026, 12, 6, tzinfo=TZ),
        url="https://notion.so/parent",
    )
    values.update(overrides)
    return repositories.TaskItem(**values)


def submission(page_id, artist, status, when, latest=True) -> repositories.SubmissionItem:
    return repositories.SubmissionItem(
        page_id=page_id,
        name=f"{artist}｜作業｜{when:%m/%d %H:%M}",
        status=status,
        artist_page_ids=[artist],
        task_page_ids=["parent"],
        latest=latest,
        created_at=when,
    )


# ---------- 哪些要拆 ----------

def test_split_off_keeps_old_behaviour(monkeypatch):
    monkeypatch.setattr(config, "TENANT", dataclasses.replace(config.TENANT, task_split_enabled=False))
    task = shared_task()
    assert repositories.task_needs_split(task) is False
    assert repositories.hidden_from_task_flows(task) is False


def test_shared_homework_needs_split(split_on):
    assert repositories.task_needs_split(shared_task()) is True


def test_homework_with_deadline_but_not_open_still_splits(split_on):
    # 營運常常上完課才勾開放提交；有提交期限的作業一派發就先拆，開放時每人各自收到作業卡
    task = shared_task(open_for_submission=False, project_types=["課程培訓"])
    assert repositories.task_needs_split(task) is True


@pytest.mark.parametrize("overrides", [
    {"artist_page_ids": ["a-soma"]},                                   # 只有一位
    {"discord_visible": False},                                        # 草稿
    {"status": "已完成"},                                               # 已結案
    {"open_for_submission": False, "submission_deadline": None,
     "project_types": ["課程培訓"], "name": "表演藝術課-260922"},        # 上課時段：大家一起出席
    {"child_task_page_ids": ["c1"]},                                   # 已經拆過
    {"parent_task_page_ids": ["p0"]},                                  # 本身就是子任務
])
def test_not_split(split_on, overrides):
    assert repositories.task_needs_split(shared_task(**overrides)) is False


def test_only_listed_tasks_split_when_allowlist_set(monkeypatch):
    monkeypatch.setattr(config, "TENANT", dataclasses.replace(
        config.TENANT, task_split_enabled=True, task_split_only_task_ids=("419c6f5914c2807c8d93f5c117efa559",)))
    assert repositories.task_needs_split(shared_task(page_id="419c6f59-14c2-807c-8d93-f5c117efa559")) is True
    # 真的共用作業不拆，也不會被藏起來
    real = shared_task(page_id="week1")
    assert repositories.task_needs_split(real) is False
    assert repositories.hidden_from_task_flows(real) is False


def test_parent_and_unsplit_shared_homework_hidden_from_flows(split_on):
    assert repositories.hidden_from_task_flows(shared_task(child_task_page_ids=["c1"])) is True
    assert repositories.hidden_from_task_flows(shared_task()) is True
    assert repositories.hidden_from_task_flows(shared_task(parent_task_page_ids=["parent"],
                                                           artist_page_ids=["a-soma"])) is False


# ---------- 純函式 ----------

def test_child_status_from_that_artists_latest_submission():
    parent = shared_task(status="待審核", discord_notified_at=datetime(2026, 11, 28, tzinfo=TZ))
    at = datetime(2026, 11, 29, tzinfo=TZ)
    assert task_split.child_status_for(parent, submission("s", "a", "需修改", at)) == "需修改"
    assert task_split.child_status_for(parent, submission("s", "a", "退回", at)) == "需修改"
    assert task_split.child_status_for(parent, submission("s", "a", "待審核", at)) == "待審核"
    assert task_split.child_status_for(parent, submission("s", "a", "通過", at)) == "已完成"
    # 母任務的待審核是別人交的，對沒交的人不算
    assert task_split.child_status_for(parent, None) == "進行中"
    assert task_split.child_status_for(shared_task(status="已逾期", discord_notified_at=at), None) == "已逾期"
    assert task_split.child_status_for(shared_task(status="尚未開始"), None) == "尚未開始"


def test_latest_by_artist_picks_newest():
    old = submission("s1", "a", "需修改", datetime(2026, 11, 20, tzinfo=TZ), latest=False)
    new = submission("s2", "a", "待審核", datetime(2026, 11, 25, tzinfo=TZ))
    other = submission("s3", "b", "通過", datetime(2026, 11, 21, tzinfo=TZ))
    latest = task_split.latest_by_artist([new, old, other])
    assert latest["a"].page_id == "s2" and latest["b"].page_id == "s3"


def test_changed_fields_needs_previous_snapshot():
    task = shared_task()
    assert task_split.changed_fields(None, task_split.snapshot(task)) == []
    moved = dataclasses.replace(task, end=datetime(2026, 12, 8, tzinfo=TZ))
    assert task_split.changed_fields(task_split.snapshot(task), task_split.snapshot(moved)) == ["end"]


def test_summary_status():
    assert task_split.summary_status(["已完成", "已封存"]) == "已完成"
    assert task_split.summary_status(["已完成", "需修改"]) == "進行中"


def test_sync_props_only_changed_fields():
    props = repositories.split_sync_props(shared_task(), ["end", "reminder_rules"])
    assert set(props) == {"截止日", "提醒規則"}
    assert props["截止日"] == {"date": {"start": "2026-12-07"}}


# ---------- 整個流程（假 Notion） ----------

class FakeNotion:
    def __init__(self, children=None, submissions=None):
        self.children = children or []
        self.submissions = submissions or []
        self.created = []
        self.relinked = []
        self.status = {}
        self.props = {}
        self.notified = []
        self.cleared_resend = []

    def install(self, monkeypatch):
        async def get_split_children(parent_id):
            return list(self.children)

        async def get_submissions_for_task(task_id):
            return [s for s in self.submissions if task_id in s.task_page_ids]

        async def create_split_child(parent, artist_id, **kwargs):
            self.created.append((artist_id, kwargs))
            return f"child-{artist_id}"

        async def relink_submission(sub_id, task_id, *, latest):
            self.relinked.append((sub_id, task_id, latest))

        async def update_task_status(page_id, status):
            self.status[page_id] = status

        async def update_task_props(page_id, props):
            self.props.setdefault(page_id, []).append(props)

        async def mark_task_discord_notified(page_id, notified_at=None):
            self.notified.append(page_id)

        async def clear_task_resend_flag(page_id):
            self.cleared_resend.append(page_id)

        async def log_event(**kwargs):
            return None

        for name, fn in {
            "get_split_children": get_split_children,
            "get_submissions_for_task": get_submissions_for_task,
            "create_split_child": create_split_child,
            "relink_submission": relink_submission,
            "update_task_status": update_task_status,
            "update_task_props": update_task_props,
            "mark_task_discord_notified": mark_task_discord_notified,
            "clear_task_resend_flag": clear_task_resend_flag,
        }.items():
            monkeypatch.setattr(repositories, name, fn)
        monkeypatch.setattr(task_split.audit, "log_event", log_event)


def test_first_split_of_stuck_shared_homework(monkeypatch):
    """11/30 製作課實例：方晨被審需修改，SOMA 後交把整份蓋回待審核。拆完兩人各自一份。"""
    fang = submission("sub-fang", "a-fang", "需修改", datetime(2026, 11, 29, 2, 43, tzinfo=TZ), latest=False)
    soma = submission("sub-soma", "a-soma", "待審核", datetime(2026, 11, 30, 0, 54, tzinfo=TZ))
    fake = FakeNotion(submissions=[fang, soma])
    fake.install(monkeypatch)
    parent = shared_task(status="待審核", artist_page_ids=["a-fang", "a-soma", "a-cai"],
                         discord_notified_at=datetime(2026, 11, 16, tzinfo=TZ),
                         revision_deadline=datetime(2026, 12, 2, tzinfo=TZ))
    state: dict = {}

    result = asyncio.run(task_split.process_parent(parent, state))

    created = {artist: kwargs for artist, kwargs in fake.created}
    assert created["a-fang"]["status"] == "需修改"
    assert created["a-fang"]["revision_deadline"] == parent.revision_deadline
    assert created["a-soma"]["status"] == "待審核"
    assert created["a-cai"]["status"] == "進行中"       # 沒交，現在交得了
    # 已派發過：子任務當成已派發，藝人不會再收到一張新任務卡
    assert all(k["notified_at"] == parent.discord_notified_at for k in created.values())
    # 方晨那份被標成「不是最新版」的，改接後恢復成她自己的最新版
    assert ("sub-fang", "child-a-fang", True) in fake.relinked
    assert ("sub-soma", "child-a-soma", True) in fake.relinked
    assert fake.status["parent"] == "進行中"
    assert fake.notified == []                           # 已派發過，不再通知
    assert state["parents"]["parent"]["snapshot"]["name"] == parent.name
    assert len(result.created) == 3


def test_fresh_split_notifies_staff_once_not_artists(monkeypatch):
    fake = FakeNotion()
    fake.install(monkeypatch)
    calls = []

    async def notify_staff(task):
        calls.append(task.page_id)

    parent = shared_task(staff_page_ids=["p-staff"])
    asyncio.run(task_split.process_parent(parent, {}, notify_staff=notify_staff))
    assert calls == ["parent"]
    # 子任務還沒派發（通知時間空白）→ 下一步的派發各自送給每位藝人
    assert all(kwargs["notified_at"] is None for _, kwargs in fake.created)


def test_fresh_split_without_staff_marks_parent_dispatched(monkeypatch):
    fake = FakeNotion()
    fake.install(monkeypatch)
    asyncio.run(task_split.process_parent(shared_task(), {}))
    assert fake.notified == ["parent"]


def _child(artist, status="進行中", page_id=None):
    return repositories.TaskItem(
        page_id=page_id or f"child-{artist}", name="12/6（日）week1 周練習", status=status,
        task_type=None, artist_page_ids=[artist], parent_task_page_ids=["parent"],
    )


def test_parent_edit_syncs_only_changed_field(monkeypatch):
    children = [_child("a-soma"), _child("a-fang"), _child("a-old", status="已完成")]
    fake = FakeNotion(children=children)
    fake.install(monkeypatch)
    parent = shared_task(child_task_page_ids=[c.page_id for c in children],
                         discord_notified_at=datetime(2026, 11, 28, tzinfo=TZ),
                         artist_page_ids=["a-soma", "a-fang", "a-old"])
    state = {"parents": {"parent": {"snapshot": task_split.snapshot(parent)}}}
    moved = dataclasses.replace(parent, end=datetime(2026, 12, 8, tzinfo=TZ))

    result = asyncio.run(task_split.process_parent(moved, state))

    assert result.synced == ["end"]
    assert set(fake.props) == {"child-a-soma", "child-a-fang"}   # 已結案的那份不動
    assert fake.props["child-a-soma"] == [{"截止日": {"date": {"start": "2026-12-08"}}}]
    assert fake.created == []


def test_no_snapshot_means_no_push(monkeypatch):
    """狀態檔遺失時第一次看到：只記快照，不推（不蓋掉子任務各自改過的期限）。"""
    children = [_child("a-soma"), _child("a-fang")]
    fake = FakeNotion(children=children)
    fake.install(monkeypatch)
    parent = shared_task(child_task_page_ids=["child-a-soma", "child-a-fang"],
                         discord_notified_at=datetime(2026, 11, 28, tzinfo=TZ))
    asyncio.run(task_split.process_parent(parent, {}))
    assert fake.props == {}


def test_added_and_removed_artists(monkeypatch):
    children = [_child("a-soma"), _child("a-gone")]
    fake = FakeNotion(children=children)
    fake.install(monkeypatch)
    parent = shared_task(child_task_page_ids=["child-a-soma", "child-a-gone"],
                         artist_page_ids=["a-soma", "a-new"],
                         discord_notified_at=datetime(2026, 11, 28, tzinfo=TZ))
    result = asyncio.run(task_split.process_parent(parent, {}))
    assert [artist for artist, _ in fake.created] == ["a-new"]
    assert fake.status["child-a-gone"] == "已封存"
    assert result.archived == ["a-gone"]


def test_resend_on_parent_goes_to_children(monkeypatch):
    children = [_child("a-soma"), _child("a-fang")]
    fake = FakeNotion(children=children)
    fake.install(monkeypatch)
    parent = shared_task(child_task_page_ids=["child-a-soma", "child-a-fang"],
                         discord_notified_at=datetime(2026, 11, 28, tzinfo=TZ))
    asyncio.run(task_split.process_parent(parent, {}, resend=True))
    assert fake.props["child-a-soma"] == [{"重送通知": {"checkbox": True}}]
    assert fake.cleared_resend == ["parent"]


def test_all_children_closed_completes_parent(monkeypatch):
    children = [_child("a-soma", "已完成"), _child("a-fang", "已完成")]
    fake = FakeNotion(children=children)
    fake.install(monkeypatch)
    parent = shared_task(child_task_page_ids=["child-a-soma", "child-a-fang"],
                         discord_notified_at=datetime(2026, 11, 28, tzinfo=TZ))
    asyncio.run(task_split.process_parent(parent, {}))
    assert fake.status["parent"] == "已完成"


def test_dry_run_writes_nothing(monkeypatch):
    fake = FakeNotion(submissions=[submission("s", "a-soma", "待審核", datetime(2026, 11, 30, tzinfo=TZ))])
    fake.install(monkeypatch)
    state: dict = {}
    result = asyncio.run(task_split.process_parent(shared_task(status="待審核"), state, dry_run=True))
    assert fake.created == [] and fake.relinked == [] and fake.status == {} and fake.notified == []
    assert len(result.created) == 2 and result.parent_status == "進行中"
    assert "snapshot" not in state["parents"]["parent"]


# ---------- 藝人端查詢略過母任務、舊卡導到子任務 ----------

def _page(page_id, *, artists, children=(), parent=(), open_submit=True):
    return {
        "id": page_id,
        "url": f"https://notion.so/{page_id}",
        "properties": {
            "任務名稱": {"title": [{"plain_text": "12/6（日）week1 周練習"}]},
            "任務狀態": {"select": {"name": "進行中"}},
            "Discord 顯示": {"checkbox": True},
            "是否開放提交": {"checkbox": open_submit},
            "關聯藝人": {"relation": [{"id": a} for a in artists]},
            "母任務": {"relation": [{"id": p} for p in parent]},
            "子任務": {"relation": [{"id": c} for c in children]},
        },
    }


def test_my_tasks_skip_parent_and_show_child(monkeypatch, split_on):
    pages = [
        _page("parent", artists=["a-soma", "a-fang"], children=["child-a-soma"]),
        _page("child-a-soma", artists=["a-soma"], parent=["parent"]),
    ]

    async def query(extra_filters=None):
        return pages

    async def no_body(page):
        return ""

    monkeypatch.setattr(repositories, "_query_tasks_requiring_discord_display", query)
    monkeypatch.setattr(repositories, "_task_description_from_page", no_body)
    monkeypatch.setattr(repositories, "_parent_task_description", lambda pid: no_body(None))
    tasks = asyncio.run(repositories.get_discord_tasks_for_artist("a-soma"))
    assert [t.page_id for t in tasks] == ["child-a-soma"]


def test_old_shared_card_resolves_to_own_child(monkeypatch):
    parent = shared_task(child_task_page_ids=["child-a-soma", "child-a-fang"])

    async def get_split_children(parent_id):
        return [_child("a-fang"), _child("a-soma")]

    monkeypatch.setattr(repositories, "get_split_children", get_split_children)
    resolved = asyncio.run(repositories.resolve_split_task(parent, "a-soma"))
    assert resolved.page_id == "child-a-soma"
    # 一般任務原樣回傳
    plain = shared_task(artist_page_ids=["a-soma"])
    assert asyncio.run(repositories.resolve_split_task(plain, "a-soma")) is plain


def test_review_list_puts_artist_first():
    from cogs import submissions

    item = submission("s", "SOMA", "待審核", datetime(2026, 11, 22, 23, 58, tzinfo=TZ))
    item = dataclasses.replace(item, name="SOMA｜11/22（日）week4 聽力、歌唱、舞蹈、鋼琴、運動｜11/22 23:58",
                               submit_type="檔案")
    assert submissions.review_option_description(item) == "SOMA｜交件 11/22 23:58｜檔案｜待審核"
