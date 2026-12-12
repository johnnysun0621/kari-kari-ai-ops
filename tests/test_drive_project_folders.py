"""M4-07：交件時 Drive 路徑真的用到任務的關聯專案名稱（cog 層串接）。"""
import asyncio
from datetime import datetime

import pytest

import config
from cogs import submissions
from services import drive_api, repositories

NOW = datetime(2026, 10, 13, 15, 0, tzinfo=config.TZ)
ZONE = "https://drive.google.com/drive/folders/Zone123"


def make_task(project_ids=("p1",), drive_folder_url=""):
    return repositories.TaskItem(
        page_id="t1", name="提供稿件", status="待提交", task_type=None,
        artist_page_ids=["a1"], project_page_ids=list(project_ids),
        drive_folder_url=drive_folder_url,
        end=datetime(2026, 10, 16, tzinfo=config.TZ),
    )


ARTIST = repositories.Artist(page_id="a1", name="方晨", discord_user_id="1", drive_folder_url=ZONE)


@pytest.fixture
def drive(monkeypatch):
    calls = []

    async def ensure_folder_path(*, base_folder_id, path_segments, task_key):
        assert task_key == "t1"
        calls.append((base_folder_id, list(path_segments)))
        return {"id": "F1", "webViewLink": "https://drive.google.com/drive/folders/F1"}

    async def set_task_drive_folder(page_id, url):
        return None

    async def project_map():
        return {"p1": repositories.ProjectItem(page_id="p1", name="方晨＿哈根達斯雪酥限定",
                                                status="進行中", project_type="藝人外部商業合作")}

    monkeypatch.setattr(drive_api, "ensure_folder_path", ensure_folder_path)
    monkeypatch.setattr(repositories, "set_task_drive_folder", set_task_drive_folder)
    monkeypatch.setattr(repositories, "get_project_map", project_map)
    return calls


def run(task):
    return asyncio.run(submissions._resolve_submission_target(task, ARTIST, NOW))


def test_first_then_replacement(drive, monkeypatch):
    from unittest.mock import AsyncMock
    from services import drive_archive
    task = make_task()
    monkeypatch.setattr(repositories, "get_submissions_for_task", AsyncMock(return_value=[]))
    version = AsyncMock(return_value={"id": "v2"})
    monkeypatch.setattr(drive_api, "ensure_next_version_folder", version)
    assert asyncio.run(submissions.prepare_submission_folder(task, ARTIST, NOW))["id"] == "F1"
    version.assert_not_awaited()
    task.status = "待審核"
    assert asyncio.run(submissions.prepare_submission_folder(task, ARTIST, NOW))["id"] == "v2"
    version.assert_awaited_once_with(base_folder_id="F1", parent_path_segments=[], name_prefix="ver.")
    assert drive_archive.next_versioned_folder_name([], "ver.") == "ver.2"
    assert drive_archive.next_versioned_folder_name(["舊_2026.11.12_ver.4", "ver.2"], "ver.") == "ver.5"


def test_交件資料夾在藝人專區的專案夾底下(drive):
    target, url = run(make_task())
    assert drive == [("Zone123", ["方晨＿哈根達斯雪酥限定", "提供稿件"])]
    assert url.endswith("/F1")


def test_沒掛專案進未分專案(drive):
    run(make_task(project_ids=()))
    assert drive[0][1][0] == "未分專案"


def test_已回寫任務夾就直接用_不再查專案(drive, monkeypatch):
    async def boom(task):
        raise AssertionError("不該再查專案")

    monkeypatch.setattr(repositories, "task_project_name", boom)
    target, _ = run(make_task(drive_folder_url="https://drive.google.com/drive/folders/TaskF"))
    assert target == ("TaskF", [])
    assert drive == []


def test_讀不到專案時不建資料夾_不會放錯到未分專案(drive, monkeypatch):
    async def fail(task):
        raise RuntimeError("Notion down")

    monkeypatch.setattr(repositories, "task_project_name", fail)
    assert run(make_task()) == (None, "")
    assert drive == []


def test_既有作業夾首版補上任務標記_散檔偵測會跳過(monkeypatch):
    """舊程式開入口時建的夾、營運填的夾沒有任務標記；首版直接放進去前要補上，否則 30 分鐘後被當成散檔。"""
    from unittest.mock import AsyncMock
    from services import stray_uploads
    task = make_task(drive_folder_url="https://drive.google.com/drive/folders/Old1")
    monkeypatch.setattr(repositories, "get_submissions_for_task", AsyncMock(return_value=[]))
    tag = AsyncMock()
    monkeypatch.setattr(drive_api, "tag_task_folder", tag)
    folder = asyncio.run(submissions.prepare_submission_folder(task, ARTIST, NOW))
    assert folder["id"] == "Old1"
    tag.assert_awaited_once_with("Old1", "t1")
    # 補上標記之後，散檔偵測不會把裡面的首版檔案當成散檔
    tagged = {"id": "Old1", "name": "2026.12.20_week3 週練習", "mimeType": stray_uploads.FOLDER_MIME,
              "owners": [{"me": True}], "appProperties": {"ritsuTask": "t1"}}
    tree = {"zone": [tagged], "Old1": [{"id": "f1", "name": "demo.wav", "mimeType": "audio/wav",
                                        "owners": [{"me": False}], "createdTime": "2026-12-12T10:00:00Z"}]}
    monkeypatch.setattr(stray_uploads, "_children", lambda service, fid: tree.get(fid, []))
    assert stray_uploads.scan_zone_sync(None, "zone") == []


def test_既有作業夾補標記失敗_首版改放ver1(monkeypatch):
    from unittest.mock import AsyncMock
    from services import stray_uploads
    task = make_task(drive_folder_url="https://drive.google.com/drive/folders/Old1")
    monkeypatch.setattr(repositories, "get_submissions_for_task", AsyncMock(return_value=[]))
    monkeypatch.setattr(drive_api, "tag_task_folder", AsyncMock(side_effect=RuntimeError("403")))
    ensure = AsyncMock(return_value={"id": "V1", "webViewLink": "https://drive.google.com/drive/folders/V1"})
    monkeypatch.setattr(drive_api, "ensure_folder_path", ensure)
    assert asyncio.run(submissions.prepare_submission_folder(task, ARTIST, NOW))["id"] == "V1"
    ensure.assert_awaited_once_with(base_folder_id="Old1", path_segments=["ver.1"])
    assert stray_uploads.VER_RE.search("ver.1")


def test_新建的作業夾不另外補標記(drive, monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(repositories, "get_submissions_for_task", AsyncMock(return_value=[]))
    tag = AsyncMock()
    monkeypatch.setattr(drive_api, "tag_task_folder", tag)
    assert asyncio.run(submissions.prepare_submission_folder(make_task(), ARTIST, NOW))["id"] == "F1"
    tag.assert_not_awaited()
