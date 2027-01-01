"""M4-29：/審核提交 開放給同仁——沒有控方身分組的人只看得到自己是審核人的交件。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cogs import channel_guard
from cogs.submissions import ReviewSubmissionView, SubmissionsCog
from services import repositories

ADMIN = SimpleNamespace(administrator=True)
MEMBER = SimpleNamespace(administrator=False)


def _submission(n):
    return repositories.SubmissionItem(
        page_id=f"s{n}", name=f"藝人{n}｜作業{n}｜12/28 04:02", status="待審核", task_page_ids=[f"t{n}"])


@pytest.fixture
def notion(monkeypatch):
    reviewers = {"t1": ["p-weiren"], "t2": ["p-tony"], "t3": ["p-tony", "p-weiren"], "t4": []}
    people = [
        repositories.PersonItem("p-weiren", "維仁", "111", "公司成員"),
        repositories.PersonItem("p-tony", "Tony", "222", "公司成員"),
    ]

    async def brief(task_id):
        return SimpleNamespace(page_id=task_id, reviewer_page_ids=reviewers[task_id])

    async def people_by_ids(ids):
        return [p for p in people if p.page_id in ids]

    monkeypatch.setattr(repositories, "get_reviewable_submissions",
                        AsyncMock(return_value=[_submission(n) for n in (1, 2, 3, 4)]))
    monkeypatch.setattr(repositories, "get_task_brief", brief)
    monkeypatch.setattr(repositories, "get_people_by_ids", people_by_ids)
    monkeypatch.setattr(channel_guard, "ensure_admin_task_channel", AsyncMock(return_value=True))


def _run(user_id, perms):
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=user_id, guild_permissions=perms, roles=[]),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )

    async def go():
        await SubmissionsCog.review_submission.callback(SimpleNamespace(), interaction)
    asyncio.run(go())
    call = interaction.followup.send.await_args
    view = call.kwargs.get("view")
    assert call.kwargs["ephemeral"] is True
    labels = [o.label for o in view.children[-1].options] if isinstance(view, ReviewSubmissionView) and hasattr(
        view.children[-1], "options") else [
        o.label for c in (view.children if view else []) for o in getattr(c, "options", [])]
    return call.args[0], labels


def test_staff_reviewer_sees_only_own(notion):
    text, labels = _run(111, MEMBER)
    assert labels == ["作業1（藝人1）", "作業3（藝人3）"]
    assert "2 筆" in text


def test_admin_still_sees_everything(notion):
    _, labels = _run(999, ADMIN)
    assert len(labels) == 4


def test_non_reviewer_sees_nothing(notion):
    text, labels = _run(333, MEMBER)
    assert labels == [] and text == "目前沒有需要你審核的交件。"


def test_command_has_no_role_check_but_stays_hidden_by_default():
    """顯示給誰由 Discord「整合」設定決定；預設仍只有管理員看得到，藝人不會看到這個指令。"""
    assert SubmissionsCog.review_submission.checks == []
    assert SubmissionsCog.review_submission.default_permissions.administrator is True
