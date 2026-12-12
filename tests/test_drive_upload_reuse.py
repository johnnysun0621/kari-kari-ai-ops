"""重新進入同一筆任務的交件要回到同一個 ver 資料夾。

2026-10-18 QA：上傳入口是 ephemeral 訊息，藝人離開去 Drive 上傳、回來訊息就不見，
重新進入後 bot 每次都開新的 ver（實測一筆任務開到 ver.4，ver.1～3 是空的），
先前上傳的檔案留在舊夾，「我已上傳到 Drive」去新夾驗證會找不到。
"""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
from cogs import submissions
from services import drive_api, repositories

NOW = datetime(2026, 10, 18, 11, 0, tzinfo=config.TZ)


def make_task(page_id="t1"):
    return repositories.TaskItem(
        page_id=page_id, name="提供稿件", status="待提交", task_type=None,
        artist_page_ids=["a1"], project_page_ids=["p1"], discord_visible=True, open_for_submission=True,
        end=datetime(2026, 10, 31, tzinfo=config.TZ),
    )


ARTIST = repositories.Artist(page_id="a1", name="Johnny", discord_user_id="1",
                             drive_folder_url="https://drive.google.com/drive/folders/Zone")


class FakeInteraction:
    def __init__(self, user_id=1):
        self.user = SimpleNamespace(id=user_id)
        self.channel_id = 99
        self.sent: list[str] = []

        async def defer(**kwargs):
            return None

        async def send(content="", **kwargs):
            self.sent.append(content)

        self.response = SimpleNamespace(defer=defer)
        self.followup = SimpleNamespace(send=send)


@pytest.fixture
def env(monkeypatch, tmp_path):
    state_path = tmp_path / "pending_drive_uploads.json"
    monkeypatch.setattr(submissions, "DRIVE_UPLOAD_STATE_PATH", state_path)
    created: list[str] = []

    async def find_artist(_uid):
        return ARTIST

    async def brief(tid):
        return make_task(tid)

    async def prepare(task, artist, now):
        n = len(created) + 1
        created.append(f"ver.{n}")
        return {"id": f"V{n}", "webViewLink": f"https://drive.google.com/drive/folders/V{n}"}

    monkeypatch.setattr(repositories, "find_artist_by_discord_id", find_artist)
    monkeypatch.setattr(repositories, "get_task_brief", brief)
    monkeypatch.setattr(submissions, "prepare_submission_folder", prepare)
    monkeypatch.setattr(drive_api, "is_configured", lambda: True)
    clock = {"now": NOW}

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    monkeypatch.setattr(submissions, "datetime", FakeDatetime)
    cog = submissions.SubmissionsCog.__new__(submissions.SubmissionsCog)
    cog.pending_file_submissions = {}
    cog._opening_upload = set()
    return SimpleNamespace(cog=cog, created=created, clock=clock, state_path=state_path)


def enter(env, task, user_id=1):
    interaction = FakeInteraction(user_id)
    asyncio.run(env.cog.start_file_upload_wait(interaction, task))
    return interaction


def test_assignment_button_resubmits_but_rechecks_closed_and_owner(env, monkeypatch):
    import discord
    task = make_task()
    task.status = "待審核"
    task.latest_submission_url = "first"
    monkeypatch.setattr(repositories, "get_task_brief", AsyncMock(return_value=task))
    click = FakeInteraction()
    click.client = SimpleNamespace(get_cog=lambda name: env.cog)

    async def run():
        view = discord.ui.View()
        submissions.TaskUploadButton.add_if_open(view, task)
        button, = view.children
        await button.callback(click)
        assert "只審最新版" in click.sent[-1]
        task.status = "已完成"
        await button.callback(click)
        assert "結案" in click.sent[-1]
        task.artist_page_ids = ["other"]
        await button.callback(click)
        assert "不在你的清單" in click.sent[-1]
        submissions.TaskUploadButton.add_if_open(view, task)
        assert len(view.children) == 1

    asyncio.run(run())


def test_task_button_to_verified_folder_and_review(env, monkeypatch):
    from services import audit
    click = FakeInteraction()
    click.client = SimpleNamespace(get_cog=lambda name: env.cog)
    task = make_task()
    monkeypatch.setattr(repositories, "get_task_brief", AsyncMock(return_value=task))
    monkeypatch.setattr(drive_api, "list_recent_files", AsyncMock(return_value=[{"id": "song", "name": "song.wav"}]))
    monkeypatch.setattr(repositories, "create_submission", AsyncMock(return_value={"id": "new", "url": "new-url"}))
    status, retire, notify = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(repositories, "set_task_under_review", status)
    monkeypatch.setattr(repositories, "mark_previous_submissions_not_latest", retire)
    monkeypatch.setattr(audit, "log_event", AsyncMock())
    monkeypatch.setattr(submissions, "notify_submission_reviewers", notify)

    async def run():
        await submissions.TaskUploadButton(task.page_id).callback(click)
        folder = env.cog.pending_file_submissions[1].folder_url
        await env.cog.complete_drive_folder_submission(click, task.page_id, folder)

    asyncio.run(run())
    status.assert_awaited_once_with(task.page_id, "new-url")
    retire.assert_awaited_once_with(task.page_id, keep_id="new")
    notify.assert_awaited_once()
    assert "待審核" in click.sent[-1] and not env.cog.pending_file_submissions


def test_new_submission_creation_failure_leaves_previous_latest(env, monkeypatch):
    retire = AsyncMock()
    monkeypatch.setattr(repositories, "mark_previous_submissions_not_latest", retire)
    monkeypatch.setattr(repositories, "create_submission", AsyncMock(side_effect=RuntimeError("offline")))
    with pytest.raises(RuntimeError, match="offline"):
        asyncio.run(submissions.record_folder_submission(
            None, make_task(), ARTIST, [{"name": "song"}], "folder", discord_user_id=1,
        ))
    retire.assert_not_awaited()


def test_old_button_cannot_submit_another_folder(env):
    enter(env, make_task("one"))
    old = env.cog.pending_file_submissions[1]
    enter(env, make_task("two"))
    click = FakeInteraction()
    asyncio.run(env.cog.complete_drive_folder_submission(click, "one", old.folder_url))
    assert "舊的交件入口" in click.sent[0]
    assert env.cog.pending_file_submissions[1].task.page_id == "two"


@pytest.mark.parametrize("visible", [False, True])
def test_verify_rechecks_task_and_rejects_double_click(env, monkeypatch, visible):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    enter(env, make_task())
    pending = env.cog.pending_file_submissions[1]
    pending.folder_url = "https://drive.google.com/drive/folders/abcdefghijklmnopqrstuvw"
    current = replace(pending.task, discord_visible=visible, open_for_submission=True)
    monkeypatch.setattr(repositories, "get_task_brief", AsyncMock(return_value=current))
    record = AsyncMock(return_value={"names": "a", "count": 1})
    monkeypatch.setattr(submissions, "record_folder_submission", record)
    click = FakeInteraction()
    click.client = None

    async def list_files(*args):
        await asyncio.sleep(0)
        return [{"name": "a"}]

    async def run():
        await asyncio.gather(*(env.cog.complete_drive_folder_submission(click, "t1", pending.folder_url)
                               for _ in range(2)))

    monkeypatch.setattr(drive_api, "list_recent_files", list_files)
    asyncio.run(run())
    assert record.await_count == int(visible)
    assert any("正在確認" in line for line in click.sent)


def test_重新進入同一任務沿用同一個資料夾(env):
    enter(env, make_task())
    env.clock["now"] = NOW + timedelta(minutes=20)
    again = enter(env, make_task())

    assert env.created == ["ver.1"]
    pending = env.cog.pending_file_submissions[1]
    assert pending.folder_url.endswith("/V1")
    assert pending.created_at == NOW, "要沿用第一次的時間，才驗證得到先前上傳的檔案"
    assert "沿用你上次開的資料夾" in again.sent[0]


def test_bot重啟後還找得回資料夾(env):
    enter(env, make_task())
    env.cog.pending_file_submissions.clear()  # 重啟：記憶體清空，只剩 .state

    enter(env, make_task())

    assert env.created == ["ver.1"]
    assert env.cog.pending_file_submissions[1].folder_url.endswith("/V1")


def test_入口過期後_還沒交成功就沿用同一個資料夾(env):
    """2026-11-10 辰葳：上傳 1.5GB 影片、驗證失敗後入口過期，隔天再進來不能開新的 ver。"""
    enter(env, make_task())
    env.clock["now"] = NOW + timedelta(days=1)

    again = enter(env, make_task())

    assert env.created == ["ver.1"]
    assert env.cog.pending_file_submissions[1].created_at == NOW
    assert "沿用你上次開的資料夾" in again.sent[0]


def test_還沒交成功的資料夾留30天_之後才開新版本(env):
    enter(env, make_task())
    env.clock["now"] = NOW + timedelta(days=submissions.UNSUBMITTED_FOLDER_KEEP_DAYS, minutes=1)

    enter(env, make_task())

    assert env.created == ["ver.1", "ver.2"]


def test_別人存檔時_不會清掉你還沒交的資料夾(env):
    enter(env, make_task(), user_id=1)
    env.clock["now"] = NOW + timedelta(hours=5)
    enter(env, make_task("B"), user_id=2)
    enter(env, make_task(), user_id=1)

    assert env.created == ["ver.1", "ver.2"], "第 1 位的 ver.1 要留著，只有第 2 位新開"


def test_不同任務各自一個資料夾_切回來仍沿用(env):
    enter(env, make_task("A"))
    enter(env, make_task("B"))
    enter(env, make_task("A"))

    assert env.created == ["ver.1", "ver.2"]
    assert env.cog.pending_file_submissions[1].folder_url.endswith("/V1")


def test_別人進同一任務不會拿到你的資料夾(env):
    enter(env, make_task(), user_id=1)
    enter(env, make_task(), user_id=2)

    assert env.created == ["ver.1", "ver.2"]


def test_提交成功後移除_下次再交才開新版本():
    state = {"1": {"t1": {"folder_url": "u"}, "t2": {"folder_url": "v"}}}
    assert submissions.forget_drive_upload(state, 1, "t1") == {"1": {"t2": {"folder_url": "v"}}}
    assert submissions.forget_drive_upload(state, 1, "t2") == {}


def test_壞掉的紀錄不會讓交件流程出錯():
    assert submissions.reusable_drive_upload({"1": {"t1": {"folder_url": "u"}}}, 1, "t1", NOW) is None
    assert submissions.reusable_drive_upload({"1": "亂掉"}, 1, "t1", NOW) is None
