"""M4-25：跨輪、跨重啟的拆分與補搬。只使用記憶體 Notion。"""
import asyncio
from datetime import timedelta

import pytest

from services import repositories, task_notifications, task_split
from tests.test_task_split_simulation import NOW, _rel, make_sim


def test_partial_split_never_routes_an_uncreated_child_to_parent(monkeypatch):
    sim = make_sim(monkeypatch)
    a, b, c = sim.make_artists(3)
    parent = sim.task("partial", [a, b], notified=NOW)
    sim.split_round()
    sim.set_task(parent, {"關聯藝人": _rel([a, b, c])})
    assert sim.resolve(parent, c) is None


def test_retry_preserves_one_reviewable_version(monkeypatch):
    sim = make_sim(monkeypatch)
    a, b = sim.make_artists(2)
    parent = sim.task("retry", [a, b], notified=NOW)
    old = sim.prior_submission(parent, a, "需修改", NOW - timedelta(days=1), latest=False)
    new = sim.prior_submission(parent, a, "待審核", NOW)
    relink = repositories.relink_submission

    async def fail_newest(sub_id, *args, **kwargs):
        if sub_id == new:
            raise RuntimeError("Notion 502")
        await relink(sub_id, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(repositories, "relink_submission", fail_newest)
        sim.split_round()
    child = sim.child_of(parent, a)
    assert [s.page_id for s in asyncio.run(repositories.get_submissions_for_task(child.page_id))] == [old]
    sim.split_round()
    sim.idempotent_round()
    assert not asyncio.run(repositories.get_submissions_for_task(parent))
    versions = asyncio.run(repositories.get_submissions_for_task(child.page_id))
    assert {s.page_id: s.latest for s in versions} == {old: False, new: True}
    queue = asyncio.run(repositories.get_submissions_by_review_status(["待審核"], latest_only=True))
    assert [s.page_id for s in queue] == [new]


def test_retry_replaces_stale_latest_flag(monkeypatch):
    sim = make_sim(monkeypatch)
    a, b = sim.make_artists(2)
    parent = sim.task("versions", [a, b], notified=NOW)
    sim.split_round()
    child = sim.child_of(parent, a)
    old = sim.prior_submission(child.page_id, a, "待審核", NOW - timedelta(days=1))
    new = sim.prior_submission(parent, a, "待審核", NOW)
    sim.split_round()
    versions = asyncio.run(repositories.get_submissions_for_task(child.page_id))
    assert {s.page_id: s.latest for s in versions} == {old: False, new: True}


@pytest.mark.parametrize("abrupt", [False, True])
def test_restart_during_split_only_dispatches_to_new_artist(monkeypatch, tmp_path, abrupt):
    sim = make_sim(monkeypatch)
    a, b, c = sim.make_artists(3)
    parent = sim.task("restart", [a, b], notified=NOW)
    create = repositories.create_split_child
    path = tmp_path / "split.json"
    load, save = task_split.load_state, task_split.save_state
    monkeypatch.setattr(task_split, "load_state", lambda: load(path))
    monkeypatch.setattr(task_split, "save_state", lambda state: save(state, path))

    async def fail_second(task, artist, **kwargs):
        if artist == b:
            if abrupt:
                raise asyncio.CancelledError()
            raise RuntimeError("Notion 502")
        return await create(task, artist, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(repositories, "create_split_child", fail_second)
        if abrupt:
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(task_split.run_once())
        else:
            asyncio.run(task_split.run_once())
    assert len(sim.children(parent)) == 1
    sim.set_task(parent, {"關聯藝人": _rel([a, b, c])})
    asyncio.run(task_split.run_once())
    asyncio.run(task_split.run_once())
    assert len(sim.children(parent)) == 3
    assert sim.child_of(parent, b).discord_notified_at == NOW
    pending, _ = task_notifications.find_dispatch_tasks(sim.active(), {})
    assert [t.page_id for t in pending] == [sim.child_of(parent, c).page_id]
