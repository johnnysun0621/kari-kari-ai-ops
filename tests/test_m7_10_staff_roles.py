"""M7-10：同仁和老師放在 Artists 接任務，但不是藝人（李葳 2026-12-21 回覆）。

她要的：同仁和老師能收任務卡、按收到、查自己的任務、收早報和提醒、問小律；
不進時間池、不算可排課藝人、小律不叫他們「同學」、@藝人 不會 tag 到他們。
另外兩項同一批回覆：審核畫面拿掉「退回」（【15】）、多位審核人時一人審完通知其他人（B 表 08）。
"""
import asyncio
from types import SimpleNamespace

from cogs import server_setup, submissions
from services import repositories, ritsu_memory, task_bundle, task_notifications


def page(name="Tony", role=None, discord="99", status="已簽約"):
    props = {
        "藝人名稱": {"title": [{"plain_text": name}]},
        "Discord User ID": {"rich_text": [{"plain_text": discord}]},
        "合約狀態": {"select": {"name": status} if status else None},
        "Google Drive 資料夾": {"url": None},
    }
    if role is not ...:
        props["身分"] = {"select": {"name": role} if role else None}
    return {"id": f"p-{name}", "properties": props}


def person(name, role="藝人", discord="1"):
    return repositories.Artist(page_id=f"p-{name}", name=name, discord_user_id=discord, status="已簽約", role=role)


# ---------- 讀 Notion 的「身分」 ----------

def test_身分空白或沒有這個欄位都當藝人():
    assert repositories._to_artist(page(role=None)).role == "藝人"
    assert repositories._to_artist(page(role=...)).role == "藝人"  # 欄位還沒建
    assert repositories._to_artist(page(role="老師")).role == "老師"
    assert repositories._to_artist(page(role="同仁")).role == "同仁"


def test_同仁和老師不進時間池與排課名單():
    people = [person("方晨"), person("Tony", "老師"), person("小葳", "同仁"), person("Wiki", "公司同仁")]
    assert [a.name for a in repositories.filter_schedulable_artists(people)] == ["方晨"]


def test_get_active_artists_排除同仁和老師(monkeypatch):
    async def fake_query(ds, *args, **kwargs):
        return [page("方晨"), page("Tony", role="老師"), page("小葳", role="同仁")]

    monkeypatch.setattr(repositories.notion_api, "query_data_source", fake_query)
    assert [a.name for a in asyncio.run(repositories.get_active_artists())] == ["方晨"]


# ---------- 小律怎麼叫人 ----------

def test_稱謂_藝人同學_老師老師_同仁只叫名字(monkeypatch):
    monkeypatch.setattr(ritsu_memory, "get", lambda _pid: {})
    assert ritsu_memory.addressed_name(person("方晨")) == "方晨同學"
    assert ritsu_memory.addressed_name(person("Tony", "老師")) == "Tony老師"
    assert ritsu_memory.addressed_name(person("小葳", "同仁")) == "小葳"


def test_有暱稱時接在暱稱後面(monkeypatch):
    monkeypatch.setattr(ritsu_memory, "get", lambda _pid: {"nickname": "東尼"})
    assert ritsu_memory.addressed_name(person("Tony", "老師")) == "東尼老師"


def test_派發卡和早報不會把老師叫成同學(monkeypatch):
    monkeypatch.setattr(ritsu_memory, "get", lambda _pid: {})
    name = ritsu_memory.addressed_name(person("Tony", "老師"))
    assert task_notifications.dispatch_title(name) == "📌 **Tony老師，有一筆新任務來囉！**"
    assert task_bundle.greeting_line({"name": name}).startswith("☀️ **Tony老師，早安！")
    staff = ritsu_memory.addressed_name(person("小葳", "同仁"))
    assert "同學" not in task_notifications.dispatch_title(staff)


# ---------- 審核：拿掉退回、通知其他審核人 ----------

def test_審核按鈕只剩通過和需修改():
    labels = {item.__discord_ui_model_kwargs__.get("label") for item in submissions.ReviewActionView.__view_children_items__.values()}
    assert "退回" not in labels
    assert {"通過", "需修改"} <= labels


def test_其他審核人不含剛審完的人_同一人只通知一次():
    reviewers = [SimpleNamespace(name="子喬", discord_user_id="1"),
                 SimpleNamespace(name="小葳", discord_user_id="2"),
                 SimpleNamespace(name="小葳重複", discord_user_id="2"),
                 SimpleNamespace(name="沒ID", discord_user_id="")]
    assert [r.name for r in submissions.other_reviewers(reviewers, 1)] == ["小葳"]


def test_其他審核人通知_說清楚誰審完和結果():
    sub = repositories.SubmissionItem(page_id="s", name="週練習｜方晨｜12/20 21:00", status="通過",
                                      artist_page_ids=["a"], task_page_ids=["t"])
    text = submissions.co_reviewer_notice(sub, "需修改", "子喬", "副歌再改")
    assert "子喬已經審完" in text and "不用再審" in text and "需修改" in text and "副歌再改" in text
    assert "notion.so" not in text and "notion.com" not in text


# ---------- Discord「同仁」身分組 ----------

def _spec(name):
    return next(item for item in server_setup.channel_specs() if item.name == name)


def test_同仁身分組看得到任務頻道和小律_看不到時間管理和營運頻道():
    everyone, artist, admin, bot, staff = object(), object(), object(), object(), object()
    guild = SimpleNamespace(default_role=everyone)

    def view(channel):
        return server_setup._overwrites(guild, admin, artist, bot, _spec(channel), staff)[staff].view_channel

    assert view("任務查詢入口") is True
    assert view("課程助教") is True
    assert view("公告區") is True
    assert view("時間管理") is False
    assert view("營運操作") is False
    assert view("營運內部通知") is False


def test_身分打錯字當藝人_但記一次警告(caplog):
    repositories._warned_roles.discard("老師兼同仁")
    with caplog.at_level("WARNING"):
        first = repositories._to_artist(page(role="老師兼同仁"))
        repositories._to_artist(page(name="維仁", role="老師兼同仁"))
    assert first.role == "老師兼同仁" and repositories.is_performer(first)
    assert sum("老師兼同仁" in r.message for r in caplog.records) == 1


def test_Notion審核的通知說法中性_發給全部審核人():
    sub = repositories.SubmissionItem(page_id="s", name="週練習｜方晨｜12/20 21:00", status="通過",
                                      artist_page_ids=["a"], task_page_ids=["t"])
    text = submissions.co_reviewer_notice(sub, "通過", "", via_notion=True)
    assert "已經在 Notion 審完" in text and "不用再審" in text
    reviewers = [SimpleNamespace(name="子喬", discord_user_id="1"), SimpleNamespace(name="小葳", discord_user_id="2")]
    assert len(submissions.other_reviewers(reviewers, None)) == 2


def _review_cog(monkeypatch, reviewer_ids):
    sent = []

    class User:
        def __init__(self, uid):
            self.uid = uid

        async def send(self, content):
            sent.append((self.uid, content))

    async def fetch_user(uid):
        return User(str(uid))

    async def task_brief(_tid):
        return SimpleNamespace(reviewer_page_ids=list(reviewer_ids))

    async def people(ids):
        directory = {"r1": SimpleNamespace(name="子喬", discord_user_id="1"),
                     "r2": SimpleNamespace(name="小葳", discord_user_id="2")}
        return [directory[i] for i in ids if i in directory]

    monkeypatch.setattr(repositories, "get_task_brief", task_brief)
    monkeypatch.setattr(repositories, "get_people_by_ids", people)
    cog = submissions.SubmissionsCog.__new__(submissions.SubmissionsCog)
    cog.bot = SimpleNamespace(fetch_user=fetch_user)
    return cog, sent


SUB = repositories.SubmissionItem(page_id="s", name="週練習｜方晨｜12/20 21:00", status="通過",
                                  artist_page_ids=["a"], task_page_ids=["t"])


def test_Discord審完_只通知另一位審核人(monkeypatch):
    cog, sent = _review_cog(monkeypatch, ["r1", "r2"])
    asyncio.run(cog._notify_other_reviewers(SUB, "通過", "", actor_id=1, actor_name="子喬"))
    assert [uid for uid, _ in sent] == ["2"] and "子喬已經審完" in sent[0][1]


def test_Notion審完_兩位以上審核人才發_只有一位不吵(monkeypatch):
    cog, sent = _review_cog(monkeypatch, ["r1"])
    asyncio.run(cog._notify_other_reviewers_if_shared(SUB, "通過", "", ""))
    assert sent == []
    cog, sent = _review_cog(monkeypatch, ["r1", "r2"])
    asyncio.run(cog._notify_other_reviewers_if_shared(SUB, "通過", "", ""))
    assert sorted(uid for uid, _ in sent) == ["1", "2"]
