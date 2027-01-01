"""M7-11：Tasks「關聯藝人」→「執行人員」、「相關同仁」→「知會人員」；新舊名稱都要能用。"""
import asyncio

import pytest

from services import repositories, schema_check
from services.notion_api import NotionAPIError


def _page(**relations):
    return {"id": "t1", "properties": {
        "任務名稱": {"type": "title", "title": [{"plain_text": "混音"}]},
        **{name: {"type": "relation", "relation": [{"id": i} for i in ids]} for name, ids in relations.items()},
    }}


@pytest.mark.parametrize("artist,staff", [("關聯藝人", "相關同仁"), ("執行人員", "知會人員"), ("執行人員", "相關同仁")])
def test_新舊欄位名稱都讀得到人(artist, staff):
    task = repositories._to_task(_page(**{artist: ["a1"], staff: ["p1"]}))
    assert task.artist_page_ids == ["a1"] and task.staff_page_ids == ["p1"]


class Notion:
    """只認得其中一個欄位名稱的 Notion；用到另一個就像真的一樣回 400、什麼都不做。"""

    def __init__(self, artist_name):
        self.artist_name = artist_name
        self.created = []
        self.calls = 0

    def _reject_unknown(self, body):
        self.calls += 1
        for name in repositories.TASK_ARTIST_PROPERTIES:
            if name != self.artist_name and f"'{name}'" in repr(body):
                raise NotionAPIError(400, f"Could not find property with name or id: {name}")

    async def query(self, ds, filter_=None, sorts=None, limit=None):
        self._reject_unknown(filter_)
        return [_page(**{self.artist_name: ["a1"]})]

    async def create(self, ds, properties, children=None):
        self._reject_unknown(properties)
        self.created.append(properties)
        return {**_page(), "properties": {**_page()["properties"], self.artist_name: properties[self.artist_name]}}


@pytest.fixture(params=repositories.TASK_ARTIST_PROPERTIES)
def notion(request, monkeypatch):
    fake = Notion(request.param)
    monkeypatch.setattr(repositories.notion_api, "query_data_source", fake.query)
    monkeypatch.setattr(repositories.notion_api, "create_page", fake.create)

    async def no_blocks(_):
        return []
    monkeypatch.setattr(repositories.notion_api, "retrieve_block_children", no_blocks)
    return fake


def test_我的任務查得到(notion):
    tasks = asyncio.run(repositories.get_discord_tasks_for_artist("a1"))
    assert [t.artist_page_ids for t in tasks] == [["a1"]]


def test_從時間池建立任務只建一筆_人有帶到(notion):
    task = asyncio.run(repositories.create_formal_arrangement_task("團練", "排練", ["a1"], "說明"))
    assert task.artist_page_ids == ["a1"] and len(notion.created) == 1


def test_拆分子任務只建一筆_人有帶到(notion):
    parent = repositories._to_task(_page(**{notion.artist_name: ["a1", "a2"]}))
    asyncio.run(repositories.create_split_child(parent, "a2", status="進行中"))
    assert len(notion.created) == 1
    assert notion.created[0][notion.artist_name] == {"relation": [{"id": "a2"}]}


@pytest.mark.parametrize("error", [NotionAPIError(400, "別的欄位錯了"), NotionAPIError(403, "執行人員 沒有權限")])
def test_其他錯誤不吞掉也不重試(monkeypatch, error):
    calls = []

    async def fail(*args, **kwargs):
        calls.append(1)
        raise error
    monkeypatch.setattr(repositories.notion_api, "create_page", fail)
    with pytest.raises(NotionAPIError):
        asyncio.run(repositories.create_formal_arrangement_task("團練", "排練", ["a1"], "說明"))
    assert len(calls) == 1


def test_啟動檢查_兩個名稱都不在才警告():
    check = next(c for c in schema_check.checks() if c.property_name == "執行人員")
    for name in ("執行人員", "關聯藝人"):
        assert schema_check.missing_options(check, {"properties": {name: {"type": "relation", "relation": {}}}}) == []
    missing = schema_check.missing_options(check, {"properties": {"相關人士": {"type": "relation", "relation": {}}}})
    assert missing is None and "執行人員" in schema_check.warning_lines(check, missing)[0]


def test_專案的關聯藝人沒有跟著改名():
    assert repositories.PROJECT_ARTIST_PROPERTY == "關聯藝人"
