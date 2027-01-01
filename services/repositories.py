"""五張 P0 資料庫的 CRUD。欄位名稱 → Notion API payload 的唯一對應處。

Notion 欄位名稱是中文（與正式資料庫完全一致），若 Notion 端改名，只需改這裡。
"""
import asyncio
import functools
import logging
import time
from io import BytesIO
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

import httpx
from docx import Document
from openpyxl import load_workbook
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from pptx import Presentation

import config
from services import notion_api, overlap, time_collection
from services.notion_api import NotionAPIError

logger = logging.getLogger(__name__)

_MAX_FILE_BYTES = 20 * 1024 * 1024
_MAX_FILE_TEXT_CHARS = 12000

# ---------- property payload builders ----------

def _title(text: str) -> dict:
    return {"title": [{"text": {"content": text[:2000]}}]}


def _rich_text(text: str) -> dict:
    return {"rich_text": [{"text": {"content": text[:2000]}}]}


def _select(name: str) -> dict:
    return {"select": {"name": name}}


def _number(value: float | int) -> dict:
    return {"number": value}


def _checkbox(value: bool) -> dict:
    return {"checkbox": value}


def _url(value: str) -> dict:
    return {"url": value}


def _date(start: datetime, end: datetime | None = None) -> dict:
    d: dict = {"start": start.isoformat()}
    if end is not None:
        d["end"] = end.isoformat()
    return {"date": d}


def _relation(page_ids: list[str]) -> dict:
    return {"relation": [{"id": pid} for pid in page_ids]}


# ---------- property readers ----------

def _read_title(page: dict, name: str) -> str:
    items = page["properties"].get(name, {}).get("title", [])
    # 標題前後的空白、換行一律拿掉：Notion 標題尾巴多按一個 Enter，通知裡就會被切成兩行（2026-10-22 UAT）
    return "".join(i.get("plain_text", "") for i in items).strip()


def _read_rich_text(page: dict, name: str) -> str:
    items = page["properties"].get(name, {}).get("rich_text", [])
    return "".join(i.get("plain_text", "") for i in items)


def _read_select(page: dict, name: str) -> str | None:
    sel = page["properties"].get(name, {}).get("select")
    return sel["name"] if sel else None


def _read_number(page: dict, name: str) -> float | None:
    return page["properties"].get(name, {}).get("number")


def _read_checkbox(page: dict, name: str) -> bool:
    return bool(page["properties"].get(name, {}).get("checkbox"))


def _read_first_checkbox(page: dict, names: list[str]) -> bool:
    for name in names:
        if name in page.get("properties", {}):
            return _read_checkbox(page, name)
    return False


def _read_date_start(page: dict, name: str) -> datetime | None:
    d = page["properties"].get(name, {}).get("date")
    if not d or not d.get("start"):
        return None
    dt = datetime.fromisoformat(d["start"])
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=config.TZ)
    return dt.astimezone(config.TZ)


def _read_date_end(page: dict, name: str) -> datetime | None:
    d = page["properties"].get(name, {}).get("date")
    if not d or not d.get("end"):
        return None
    dt = datetime.fromisoformat(d["end"])
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=config.TZ)
    return dt.astimezone(config.TZ)


@dataclass(frozen=True)
class DateValue:
    value: datetime | None
    has_time: bool = False


def _parse_notion_datetime(raw: str | None) -> DateValue:
    if not raw:
        return DateValue(None, False)
    has_time = "T" in raw
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=config.TZ)
    return DateValue(dt.astimezone(config.TZ), has_time)


def _read_date_value(page: dict, name: str, key: str = "start") -> DateValue:
    d = page["properties"].get(name, {}).get("date")
    if not d:
        return DateValue(None, False)
    return _parse_notion_datetime(d.get(key))


def _read_relation_ids(page: dict, name: str) -> list[str]:
    return [r["id"] for r in page["properties"].get(name, {}).get("relation", [])]


def _read_renamed_relation_ids(page: dict, names: tuple[str, ...]) -> list[str]:
    """讀改過名的關聯欄位：names 由新到舊，用頁面上第一個存在的。"""
    for name in names:
        if name in page["properties"]:
            return _read_relation_ids(page, name)
    return []


async def _with_task_artist_property(call):
    """用「執行人員」的欄位名稱呼叫 Notion；Notion 明確說找不到這一欄，才改用舊名再試一次。

    `call(欄位名稱)` 回傳 coroutine。欄位名稱不對時 Notion 整個請求回 400、什麼都不會寫入，
    所以建立任務重試也不會多建一筆。其他錯誤照樣往外丟。
    """
    for name in TASK_ARTIST_PROPERTIES[:-1]:
        try:
            return await call(name)
        except NotionAPIError as e:
            if e.status_code != 400 or name not in str(e):
                raise
    return await call(TASK_ARTIST_PROPERTIES[-1])


def _read_url(page: dict, name: str) -> str:
    return page["properties"].get(name, {}).get("url") or ""


def _read_multi_select(page: dict, name: str) -> list[str]:
    items = page["properties"].get(name, {}).get("multi_select", [])
    return [i["name"] for i in items]


def _read_rollup_select_names(page: dict, name: str) -> list[str]:
    """讀 rollup 欄位裡的 select 名稱（Tasks「專案類型」是 rollup，不是 select）。

    rollup 的 `show_unique` 會回陣列，所以一筆任務關聯到兩個不同類型的專案時會有兩個值。
    欄位不存在或 rollup 算不出來時回空 list——呼叫端要當成「沒有分類」處理，不是炸掉。
    """
    rollup = page.get("properties", {}).get(name, {}).get("rollup") or {}
    names: list[str] = []
    for entry in rollup.get("array", []):
        # 只認有 select 的 entry：rollup 被改成別的函式（number／date）時 array 裡
        # 沒有 select，自然被跳過。`get("name")` 是便宜的防炸，不是業務邏輯。
        select = entry.get("select")
        if select and select.get("name"):
            names.append(select["name"])
    return names


def _read_people_names(page: dict, name: str) -> list[str]:
    """讀取 Notion person 欄位的顯示名稱；未授權讀取時保留空值。"""
    people = page.get("properties", {}).get(name, {}).get("people", [])
    names: list[str] = []
    for person in people:
        name_text = person.get("name") or person.get("person", {}).get("email") or ""
        if name_text:
            names.append(name_text)
    return names


def _read_unique_id(page: dict, name: str) -> int | None:
    uid = page["properties"].get(name, {}).get("unique_id")
    return uid.get("number") if uid else None


# M7-07（2026-10-21 Johnny 定案）：任務說明＝任務內頁整頁。Tasks 的 `任務說明` 欄位廢除，程式不讀也不寫。
# 原本只讀 `## 任務說明` 標題底下、沒有標題就退回舊欄位；控方常直接寫在內頁不加標題，
# 結果派發通知說「尚未填寫」、小律卻念得出內容（2026-10-21 QA）。現在所有地方都讀整頁。
# `## 任務說明` 標題仍可以用（時間池建的任務會自動加），只是當記號，不再限定範圍。
TASK_DESCRIPTION_HEADING = "任務說明"
_task_description_cache: dict[tuple[str, str], str] = {}
# 切換清單、分欄、callout、表格等裡面的內容要往下讀；子頁面／子資料庫是別的頁，不讀。
_NO_DESCEND_BLOCK_TYPES = {"child_page", "child_database", "link_to_page"}
_MAX_BLOCK_DEPTH = 3


def _heading_level(block: dict) -> int | None:
    block_type = block.get("type", "")
    if block_type.startswith("heading_") and block_type[-1:] in {"1", "2", "3"}:
        return int(block_type[-1])
    return None


async def get_page_blocks(block_id: str, *, depth: int = 0) -> list[dict]:
    """頁面內所有區塊，巢狀內容（切換清單、分欄、callout、表格）攤平成閱讀順序。"""
    blocks = await notion_api.retrieve_block_children(block_id)
    flat: list[dict] = []
    for block in blocks:
        flat.append(block)
        if (
            block.get("has_children")
            and block.get("type") not in _NO_DESCEND_BLOCK_TYPES
            and depth < _MAX_BLOCK_DEPTH
            and block.get("id")
        ):
            flat.extend(await get_page_blocks(block["id"], depth=depth + 1))
    return flat


def _task_block_text(block: dict) -> str:
    """任務內容用的區塊文字：一般文字區塊、表格列、書籤／嵌入的網址。"""
    block_type = block.get("type", "")
    data = block.get(block_type, {})
    if block_type == "table_row" and isinstance(data, dict):
        cells = ["".join(item.get("plain_text", "") for item in cell).strip() for cell in data.get("cells", [])]
        return "｜".join(cell for cell in cells if cell)
    if block_type in {"bookmark", "embed", "link_preview"} and isinstance(data, dict):
        caption = "".join(item.get("plain_text", "") for item in data.get("caption", [])).strip()
        url = data.get("url", "")
        return f"{caption} {url}".strip()
    return _block_plain_text(block)


async def _task_description_from_page(page: dict) -> str:
    """任務內頁整頁的文字（略過 bot 寫的段落）；讀不到內頁就回空字串。"""
    page_id = page.get("id", "")
    edited_at = page.get("last_edited_time") or ""
    cache_key = (page_id, edited_at)
    if page_id and edited_at and cache_key in _task_description_cache:
        return _task_description_cache[cache_key]
    try:
        blocks = await get_page_blocks(page_id)
    except NotionAPIError as exc:
        logger.warning(
            "Unable to read task description from page body: page=%s status=%s",
            page_id, exc.status_code,
        )
        return ""
    description = task_page_body_text(blocks)
    if page_id and edited_at:
        _task_description_cache[cache_key] = description
    return description


# Bot 自己寫進任務內頁的段落；給藝人看任務內容時略過，避免把系統索引或藝人回報當成任務說明。
BOT_WRITTEN_TASK_SECTIONS = ("藝人回覆", "Drive 資料夾索引")


def task_page_body_text(blocks: list[dict]) -> str:
    """任務內頁的全文：派發通知、提醒、早報、交件清單、小律都用這份。

    讀整頁，只跳過 bot 自己寫的段落（藝人回覆、Drive 資料夾索引）與「任務說明」標題本身。
    """
    lines: list[str] = []
    skip_level: int | None = None
    for block in blocks:
        level = _heading_level(block)
        text = _task_block_text(block)
        if skip_level is not None:
            if level is not None and level <= skip_level:
                skip_level = None
            else:
                continue
        if level is not None and text in BOT_WRITTEN_TASK_SECTIONS:
            skip_level = level
            continue
        if level is not None and text == TASK_DESCRIPTION_HEADING:
            continue
        if text:
            lines.append(text)
    return "\n".join(lines).strip()


async def get_task_page_body(page_id: str) -> str:
    return task_page_body_text(await get_page_blocks(page_id))


async def _to_task_with_page_description(page: dict) -> "TaskItem":
    task = _to_task(page)
    description = await _task_description_from_page(page)
    if not description and task.parent_task_page_ids:
        # M4-25：子任務不複製內頁（圖片、附檔經 API 複製會壞），讀母任務的
        description = await _parent_task_description(task.parent_task_page_ids[0])
    return replace(task, description=description)


async def _parent_task_description(parent_page_id: str) -> str:
    try:
        parent = await notion_api.retrieve_page(parent_page_id)
    except NotionAPIError:
        logger.exception("讀取母任務內頁失敗：%s", parent_page_id)
        return ""
    return await _task_description_from_page(parent) if parent else ""


async def _to_tasks_with_page_descriptions(pages: list[dict]) -> list["TaskItem"]:
    return await asyncio.gather(*(_to_task_with_page_description(page) for page in pages))


# ---------- Notion Bulletin ----------

# 藝人按「回報問題」寫回布告欄的類別（M6-09）：這類不同步到公告區，只給公司在 Notion 處理
FEEDBACK_CATEGORY = "🙋 使用回饋"


@dataclass(frozen=True)
class BulletinItem:
    page_id: str
    url: str
    title: str
    category: str
    status: str
    date: datetime | None
    people: tuple[str, ...] = ()
    pinned: bool = False


def _to_bulletin(page: dict) -> BulletinItem:
    return BulletinItem(
        page_id=page["id"],
        url=page.get("url", ""),
        title=_read_title(page, "Name") or "未命名事項",
        category=_read_select(page, "類別") or "未分類",
        status=_read_select(page, "狀態") or "未處理",
        date=_read_date_start(page, "Date"),
        people=tuple(_read_people_names(page, "人員")),
        pinned=_read_first_checkbox(page, ["📌 置頂", "置頂"]),
    )


async def get_bulletin_items() -> list[BulletinItem]:
    """讀取 KariKari Testing 布告欄；排序交給 Discord 顯示層處理。"""
    pages = await notion_api.query_data_source(
        config.DS_BULLETIN,
        sorts=[{"property": "Date", "direction": "descending"}],
    )
    return [_to_bulletin(page) for page in pages if not page.get("archived")]


@dataclass(frozen=True)
class CourseAttachment:
    name: str
    extension: str
    text: str


@dataclass(frozen=True)
class CourseMeetingRecord:
    page_id: str
    url: str
    title: str
    date: datetime | None
    summary: str
    content: str
    artist_page_ids: tuple[str, ...]
    task_page_ids: tuple[str, ...]
    project_page_ids: tuple[str, ...]
    attachments: tuple[CourseAttachment, ...] = ()


def _block_plain_text(block: dict) -> str:
    data = block.get(block.get("type", ""), {})
    rich_text = data.get("rich_text", []) if isinstance(data, dict) else []
    return "".join(item.get("plain_text", "") for item in rich_text).strip()


def _file_block_url(block: dict) -> str:
    """取得 Notion file block 的 signed URL 或 external URL。"""
    if block.get("type") != "file":
        return ""
    candidates = []
    for root in (block.get("file"), block.get("external")):
        if isinstance(root, dict):
            candidates.extend([root, root.get("file"), root.get("external")])
    for data in candidates:
        if not isinstance(data, dict):
            continue
        source = data.get("url")
        if not source and isinstance(data.get("external"), dict):
            source = data["external"].get("url")
        if isinstance(source, str) and source:
            return source
    return ""


def _file_block_name(block: dict, url: str) -> str:
    candidates = [block.get("file"), block.get("external")]
    for data in candidates:
        if isinstance(data, dict) and isinstance(data.get("name"), str) and data["name"]:
            return data["name"]
    return urlparse(url).path.rsplit("/", 1)[-1]


def _file_extension(block: dict, url: str, content_type: str = "") -> str:
    name = _file_block_name(block, url).lower().split("?", 1)[0]
    if "." in name:
        return "." + name.rsplit(".", 1)[-1]
    return {
        "application/pdf": ".pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    }.get(content_type.split(";", 1)[0].lower(), "")


def _extract_file_text(data: bytes, extension: str) -> str:
    if extension == ".pdf":
        reader = PdfReader(BytesIO(data))
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    if extension == ".docx":
        document = Document(BytesIO(data))
        paragraphs = [paragraph.text for paragraph in document.paragraphs]
        paragraphs.extend(cell.text for table in document.tables for row in table.rows for cell in row.cells)
        return "\n".join(text for text in paragraphs if text.strip())
    if extension == ".pptx":
        presentation = Presentation(BytesIO(data))
        return "\n".join(
            shape.text
            for slide in presentation.slides
            for shape in slide.shapes
            if hasattr(shape, "text") and shape.text.strip()
        )
    if extension == ".xlsx":
        workbook = load_workbook(BytesIO(data), read_only=True, data_only=True)
        lines = []
        for sheet in workbook.worksheets:
            lines.append(f"【工作表：{sheet.title}】")
            for row in sheet.iter_rows(values_only=True):
                values = [str(value) for value in row if value is not None]
                if values:
                    lines.append("｜".join(values))
        return "\n".join(lines)
    if extension in {".txt", ".md", ".csv", ".json", ".yaml", ".yml"}:
        return data.decode("utf-8", errors="replace")
    return ""


async def _file_block_text(block: dict) -> str:
    """下載 Notion file block 並抽取常見文件文字；失敗時略過其他內容。"""
    url = _file_block_url(block)
    if not url:
        return ""
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(url)
            response.raise_for_status()
        if len(response.content) > _MAX_FILE_BYTES:
            logger.warning("課程檔案超過可解析大小上限：%d bytes", len(response.content))
            return ""
        extension = _file_extension(block, url, response.headers.get("content-type", ""))
        text = _extract_file_text(response.content, extension)
        if not text and extension not in {".pdf", ".docx", ".pptx", ".xlsx"}:
            logger.info("略過不支援的課程檔案格式：%s", extension or "unknown")
        return text.strip()[:_MAX_FILE_TEXT_CHARS]
    except (httpx.HTTPError, OSError, PdfReadError, ValueError, TypeError, KeyError) as exc:
        logger.warning("讀取課程檔案失敗：%s", type(exc).__name__)
        return ""


async def _page_content(
    page_id: str,
    *,
    _visited: set[str] | None = None,
    _attachments: list[CourseAttachment] | None = None,
) -> str:
    """讀取頁面正文、巢狀區塊、Synced Block 與 PDF file block。"""
    visited = _visited or set()
    if page_id in visited:
        return ""
    visited.add(page_id)
    try:
        blocks = await notion_api.retrieve_block_children(page_id)
    except notion_api.NotionAPIError as exc:
        # 同步來源頁未 share 給 integration 時，主紀錄仍可用摘要回答。
        logger.warning("無法讀取課程正文（page=%s, status=%s）", page_id, exc.status_code)
        return ""
    lines: list[str] = []
    for block in blocks:
        text = _block_plain_text(block)
        if text:
            lines.append(text)
        block_type = block.get("type")
        data = block.get(block_type, {}) if block_type else {}
        if block_type == "file":
            file_url = _file_block_url(block)
            file_name = _file_block_name(block, file_url) or "未命名附件"
            extension = _file_extension(block, file_url)
            file_text = await _file_block_text(block)
            if _attachments is not None:
                _attachments.append(CourseAttachment(file_name, extension, file_text))
        elif block_type == "synced_block":
            source = data.get("synced_from") if isinstance(data, dict) else None
            child_id = source.get("block_id") if isinstance(source, dict) else None
            if child_id:
                nested = await _page_content(child_id, _visited=visited, _attachments=_attachments)
                if nested:
                    lines.append(nested)
        elif block.get("has_children"):
            nested = await _page_content(block["id"], _visited=visited, _attachments=_attachments)
            if nested:
                lines.append(nested)
    return "\n".join(lines)


async def get_course_meetings_for_artist(artist_page_id: str) -> list[CourseMeetingRecord]:
    """只回傳已勾選藝人可見，且會議類型不在排除清單內、與該藝人有直接或間接關聯的紀錄。

    排除清單（QA_HIDDEN_MEETING_TYPES）刻意用排除清單而非允許清單：客戶在 Notion
    新增會議類型（例如以後新增的合作類型）預設就會開放，只靠「藝人可見」逐筆把關，
    不需要客戶為了新類型另外維護設定。清單裡固定寫死的幾種類型（課程、課程會議、
    公司例會、管理層會議）是產品層級的安全預設，不是客戶日常會調整的東西。

    排除在這裡做、不放進 Notion filter：select filter 只要帶到 Notion 不存在的選項，
    整個查詢就回 400。2026-10-18 正式環境已沒有「公司例會」「管理層會議」，
    小律因此每次都查詢失敗（記錄檔上線第一天就看到）。
    """
    hidden_types = set(config.get_tenant().qa_hidden_meeting_types)
    pages = await notion_api.query_data_source(
        config.DS_COURSE_MEETINGS,
        filter_={"and": [{"property": "藝人可見", "checkbox": {"equals": True}}]},
        sorts=[{"property": "Date", "direction": "descending"}],
    )
    pages = [page for page in pages if _read_select(page, "會議類型") not in hidden_types]
    project_map = await get_project_map()
    task_pages = await notion_api.query_data_source(
        config.DS_TASKS,
        filter_={"property": "課程與會議記錄", "relation": {"is_not_empty": True}},
    )
    tasks_by_meeting: dict[str, list[TaskItem]] = {}
    for task_page in task_pages:
        task = _to_task(task_page)
        for meeting_page_id in task.course_meeting_page_ids:
            tasks_by_meeting.setdefault(meeting_page_id, []).append(task)
    records: list[CourseMeetingRecord] = []
    for page in pages:
        artists = tuple(_read_relation_ids(page, "參與藝人"))
        related_tasks = tasks_by_meeting.get(page["id"], [])
        task_ids = tuple(task.page_id for task in related_tasks)
        project_ids = tuple(_read_relation_ids(page, "關聯專案"))
        related = artist_page_id in artists
        related = related or any(
            task_applies_to_artist(task, artist_page_id, project_map)
            for task in related_tasks
        )
        related = related or any(
            project_id in project_map and artist_page_id in project_map[project_id].artist_page_ids
            for project_id in project_ids
        )
        if not related:
            continue
        attachments: list[CourseAttachment] = []
        content = await _page_content(page["id"], _attachments=attachments)
        records.append(CourseMeetingRecord(
            page_id=page["id"],
            url=page.get("url", ""),
            title=_read_title(page, "Name"),
            date=_read_date_start(page, "Date"),
            summary=_read_rich_text(page, "會議摘要"),
            content=content,
            artist_page_ids=artists,
            task_page_ids=task_ids,
            project_page_ids=project_ids,
            attachments=tuple(attachments),
        ))
    return records


async def get_course_meeting_summaries() -> list[CourseMeetingRecord]:
    """管理端 AI 使用的輕量清單；不下載頁面附件或正文。"""
    pages = await notion_api.query_data_source(
        config.DS_COURSE_MEETINGS,
        sorts=[{"property": "Date", "direction": "descending"}],
    )
    return [CourseMeetingRecord(
        page_id=page["id"],
        url=page.get("url", ""),
        title=_read_title(page, "Name"),
        date=_read_date_start(page, "Date"),
        summary=_read_rich_text(page, "會議摘要"),
        content="",
        artist_page_ids=tuple(_read_relation_ids(page, "參與藝人")),
        task_page_ids=(),
        project_page_ids=tuple(_read_relation_ids(page, "關聯專案")),
    ) for page in pages if not page.get("archived")]


async def create_bulletin_feedback(
    source: BulletinItem,
    discord_user: str,
    discord_user_id: int,
    feedback: str,
    discord_message_url: str = "",
) -> dict:
    """將 Discord 公告回覆寫回同一個 Notion 布告欄資料庫。"""
    now = datetime.now(config.TZ)
    title = f"回饋｜{source.title}｜{discord_user}"[:2000]
    body_text = (
        f"回覆者：{discord_user}（Discord ID：{discord_user_id}）\n"
        f"原公告：{source.title}\n"
        f"原公告 Notion：{source.url}\n"
        f"Discord 回覆：{discord_message_url or '未提供'}\n\n"
        f"回饋內容：\n{feedback.strip()}"
    )
    children = [{
        "object": "block",
        "type": "paragraph",
        "paragraph": {
            "rich_text": [{
                "type": "text",
                "text": {"content": body_text[:2000]},
            }],
        },
    }]
    props = {
        "Name": _title(title),
        "Date": _date(now),
        "類別": _select(FEEDBACK_CATEGORY),
        "狀態": _select("未處理"),
    }
    return await notion_api.create_page(config.DS_BULLETIN, props, children=children)


def build_ai_feedback_page(
    *,
    artist_name: str,
    discord_user: str,
    discord_user_id: int,
    feedback: str,
    answer_message_url: str = "",
) -> tuple[dict, list[dict]]:
    """建立課程助教回報資料；刻意不保存原始問題與完整回答。"""
    now = datetime.now(config.TZ)
    body_text = (
        f"藝人：{artist_name}\n"
        f"回報者：{discord_user}（Discord ID：{discord_user_id}）\n"
        f"Discord 回答：{answer_message_url or '未提供'}\n\n"
        f"回報內容：\n{feedback.strip()}"
    )
    props = {
        "Name": _title(f"AI 回報｜{artist_name}｜{now:%Y-%m-%d %H:%M}"[:2000]),
        "Date": _date(now),
        "類別": _select(FEEDBACK_CATEGORY),
        "狀態": _select("未處理"),
    }
    children = [{
        "object": "block",
        "type": "paragraph",
        "paragraph": {
            "rich_text": [{
                "type": "text",
                "text": {"content": body_text[:2000]},
            }],
        },
    }]
    return props, children


async def count_feedback_since(since: datetime) -> int:
    """這段時間藝人按「回報問題」送出的使用回饋筆數（M6-11 小律週報）。"""
    pages = await notion_api.query_data_source(
        config.DS_BULLETIN,
        filter_={"and": [
            {"property": "類別", "select": {"equals": FEEDBACK_CATEGORY}},
            {"timestamp": "created_time", "created_time": {"on_or_after": since.isoformat()}},
        ]},
    )
    return len(pages)


async def create_ai_feedback(**kwargs) -> dict:
    props, children = build_ai_feedback_page(**kwargs)
    return await notion_api.create_page(config.DS_BULLETIN, props, children=children)


# ---------- Artists ----------

@dataclass
class Artist:
    page_id: str
    name: str
    discord_user_id: str
    status: str | None = None  # KariKari schema: 合約狀態
    drive_folder_url: str = ""  # 藝人專區資料夾連結（作業歸檔基底）
    role: str = "藝人"  # M7-10：Artists 的「身分」；空白＝藝人


# M7-10（李葳 2026-12-21 回覆）：同仁和老師放在 Artists 是為了接任務（收卡、按收到、早報、提醒、問小律），
# 但不是藝人——不進時間池、不算可排課藝人，小律也不叫他們「同學」。欄位空白或不存在一律當藝人，
# 現有藝人不用補填。選項名稱容許「同仁」和「公司同仁」兩種寫法。
ARTIST_ROLE_PROPERTY = "身分"
ROLE_ARTIST = "藝人"
ROLE_TEACHER = "老師"
STAFF_ROLES = {"同仁", "公司同仁"}
NON_PERFORMER_ROLES = STAFF_ROLES | {ROLE_TEACHER}


def _to_artist(page: dict) -> Artist:
    return Artist(
        page_id=page["id"],
        name=_read_title(page, "藝人名稱"),
        discord_user_id=_read_rich_text(page, "Discord User ID").strip(),
        status=_read_select(page, "合約狀態"),
        drive_folder_url=_read_url(page, "Google Drive 資料夾"),
        role=_artist_role(page),
    )


_warned_roles: set[str] = set()


def _artist_role(page: dict) -> str:
    """讀「身分」；不認得的選項（例如打成「老師兼同仁」）當藝人，但記一次警告，不然會靜默被算進時間收集。"""
    role = (_read_select(page, ARTIST_ROLE_PROPERTY) or "").strip() or ROLE_ARTIST
    if role != ROLE_ARTIST and role not in NON_PERFORMER_ROLES and role not in _warned_roles:
        _warned_roles.add(role)
        logger.warning("Artists「身分」有不認得的選項「%s」，先當成藝人。請改成：藝人／同仁／老師", role)
    return role


def is_performer(artist) -> bool:
    """真正的藝人（不是放在 Artists 接任務的同仁或老師）。"""
    return getattr(artist, "role", ROLE_ARTIST) not in NON_PERFORMER_ROLES


def artist_honorific(artist) -> str:
    """小律接在稱呼後面的稱謂：藝人「同學」、老師「老師」、同仁不加。"""
    role = getattr(artist, "role", ROLE_ARTIST)
    if role == ROLE_TEACHER:
        return "老師"
    if role in STAFF_ROLES:
        return ""
    return "同學"


INACTIVE_ARTIST_STATUSES = {"未簽", "暫停", "封存"}


def filter_schedulable_artists(artists: list[Artist]) -> list[Artist]:
    """可排課、要回報時間的藝人：有 Discord、合約有效，而且身分是藝人（M7-10）。"""
    return [
        artist for artist in artists
        if artist.discord_user_id and artist.status not in INACTIVE_ARTIST_STATUSES
        and is_performer(artist)
    ]


async def get_active_artists() -> list[Artist]:
    pages = await notion_api.query_data_source(config.DS_ARTISTS)
    return filter_schedulable_artists(list(map(_to_artist, pages)))


async def get_artists_by_ids(page_ids: list[str]) -> list[Artist]:
    """依 relation page id 取藝人（撈 Active 全表後過濾，P0 資料量小）。"""
    pages = await notion_api.query_data_source(config.DS_ARTISTS)
    wanted = set(page_ids)
    return [a for a in map(_to_artist, pages) if a.page_id in wanted]


async def get_artist_map() -> dict[str, Artist]:
    """一次撈全表回 {page_id: Artist}，供批次比對（避免逐筆重撈整張藝人表）。"""
    pages = await notion_api.query_data_source(config.DS_ARTISTS)
    return {a.page_id: a for a in map(_to_artist, pages)}


async def find_artist_by_discord_id(discord_user_id: int | str) -> Artist | None:
    pages = await notion_api.query_data_source(
        config.DS_ARTISTS,
        filter_={"property": "Discord User ID", "rich_text": {"equals": str(discord_user_id)}},
    )
    return _to_artist(pages[0]) if pages else None


async def get_teachers() -> list[str]:
    """讀 People 中身份類型為「老師」的人名，供 Discord 選單使用。"""
    return [name for _, name in await get_teacher_options()]


async def get_teacher_options() -> list[tuple[str, str]]:
    """回傳可授課 People 的 (page_id, name)，供 Task Relation 選擇使用。"""
    pages = await notion_api.query_data_source(
        config.DS_PEOPLE,
        filter_={"or": [
            {"property": "身份類型", "select": {"equals": "老師"}},
            {"property": "身份類型", "select": {"equals": "公司成員"}},
        ]},
    )
    options = [
        (page["id"], _read_title(page, "姓名 / 名稱").strip())
        for page in pages
        if _read_select(page, "身份類型") in {"老師", "公司成員"}
    ]
    return sorted({option for option in options if option[1]}, key=lambda option: option[1])


async def get_task_type_options() -> list[str]:
    """讀取 Tasks 的「任務類型」select 選項，避免把租戶分類寫死在 Bot。"""
    schema = await notion_api.retrieve_data_source(config.DS_TASKS)
    property_schema = schema.get("properties", {}).get("任務類型", {})
    options = property_schema.get("select", {}).get("options", [])
    return [option["name"].strip() for option in options if option.get("name", "").strip()]


async def get_course_type_options() -> list[str]:
    """讀取 Tasks 的「課程類別」select 選項，避免把租戶課程分類寫死在 Bot。"""
    schema = await notion_api.retrieve_data_source(config.DS_TASKS)
    property_schema = schema.get("properties", {}).get("課程類別", {})
    options = property_schema.get("select", {}).get("options", [])
    return [option["name"].strip() for option in options if option.get("name", "").strip()]


@dataclass(frozen=True)
class PersonItem:
    page_id: str
    name: str
    discord_user_id: str = ""
    identity_type: str | None = None


async def get_people_items_by_ids(page_ids: list[str]) -> list[PersonItem]:
    """讀取指定 People；沒有 Discord ID 的人仍保留名稱供人工通知。"""
    if not page_ids:
        return []
    pages = await notion_api.query_data_source(config.DS_PEOPLE)
    wanted = set(page_ids)
    return [
        PersonItem(
            page_id=page["id"],
            name=_read_title(page, "姓名 / 名稱").strip() or "未命名人員",
            discord_user_id=_read_rich_text(page, "Discord User ID").strip(),
            identity_type=_read_select(page, "身份類型"),
        )
        for page in pages
        if page["id"] in wanted
    ]


# M4-19（2026-10-26）：老師也可以當審核人員。之前只收「公司成員」，任務的審核人員
# 選了老師，老師收不到審核私訊，交件改發到營運頻道。
REVIEWER_IDENTITY_TYPES = frozenset({"公司成員", "老師"})


async def get_people_by_ids(page_ids: list[str]) -> list[PersonItem]:
    """讀取指定的審核人員（公司成員或老師），供審核通知與催辦使用。"""
    return [
        person for person in await get_people_items_by_ids(page_ids)
        if person.identity_type in REVIEWER_IDENTITY_TYPES
    ]


# ---------- Tasks / Projects formal schedule impact ----------

ACTIVE_TASK_STATUSES = {"尚未開始", "進行中", "待提交", "待審核", "需修改", "已逾期"}
# 「已完成發文」是發文類的終態（客戶自己建的選項，就是會議說的「已發布」）。
# 2026-10-04 補進來——在此之前它既不在 ACTIVE 也不在 INACTIVE，落到這個狀態的
# 任務會從 active 查詢裡靜默消失、也不算終態。
# 「已取消」即將從 Notion 選項移除（規則 M2-11），但要留在這裡才讀得懂歷史資料。
INACTIVE_TASK_STATUSES = {"已完成", "已完成發文", "已取消", "已封存"}
COURSE_TASK_TYPE = "課程時間&作業繳交"
# 無條件硬擋時段的任務類型，從 .env 的 HARD_BLOCK_TASK_TYPES 注入（跟
# PUBLIC_TASK_TYPES 同一個模式）。想讓新任務類型套用這個既有行為，改 .env 就好，
# 不用改程式碼。值必須是 Notion「任務類型」的既有選項，寫不存在的選項永遠不命中
# （曾經寫過「課程場次」，那不是有效選項，是死值）。
# 課程類不放這裡——它只在有「課程類別」時才硬擋，見 classify_task_time_impact。
HARD_BLOCK_TASK_TYPES = config.HARD_BLOCK_TASK_TYPES
INACTIVE_PROJECT_STATUSES = {"已完成", "已取消", "已封存"}

# 會被程式比對的「專案類型」（Projects 的 select 選項）。任務的分類一律看
# 關聯專案 的 專案類型，不看 Tasks 自己的 任務類型——後者管公告區與硬擋時段
# （Johnny 2026-10-03 拍板）。
#
# 這兩個發文／行程的字串是客戶手打的，**半角空格 ＋ 全角括號**：
#
#     月度排程 （發文）
#             ↑  ↑↑
#          U+0020 U+FF08 … U+FF09
#
# 差一個字元就永遠不命中，而且不報錯——跟 M1-05 那批死值同一種病。所以一律引用
# 這幾個常數，不要在各處重打字串；守門測試 tests/test_notion_option_values.py
# 會拿 Notion 實際選項核對。
PROJECT_TYPE_PUBLISHING = "月度排程 （發文）"
PROJECT_TYPE_ITINERARY = "月度排程 （行程）"
PROJECT_TYPE_COURSE_TRAINING = "課程培訓"
PROJECT_TYPE_WEEKLY = "週任務"


@dataclass
class ProjectItem:
    page_id: str
    name: str
    status: str | None
    project_type: str | None = None
    artist_page_ids: list[str] = field(default_factory=list)
    start: datetime | None = None
    end: datetime | None = None
    start_has_time: bool = False
    end_has_time: bool = False


@dataclass
class TaskItem:
    page_id: str
    name: str
    status: str | None
    task_type: str | None
    course_category: str | None = None
    course_meeting_page_ids: list[str] = field(default_factory=list)
    teacher_page_ids: list[str] = field(default_factory=list)
    reviewer_page_ids: list[str] = field(default_factory=list)
    artist_page_ids: list[str] = field(default_factory=list)
    # M6-05：知會人員（People，舊名「相關同仁」）。只拿來發 Discord 私訊，不影響藝人端查詢與時段比對。
    staff_page_ids: list[str] = field(default_factory=list)
    project_page_ids: list[str] = field(default_factory=list)
    # 關聯專案 的 專案類型，由 Notion 的 rollup（show_unique）帶進來，決定任務的分類。
    # 空 list ＝ 沒關聯專案，或 rollup 被改壞——兩種都當「沒有分類」。
    project_types: list[str] = field(default_factory=list)
    start: datetime | None = None
    end: datetime | None = None
    start_has_time: bool = False
    end_has_time: bool = False
    # P0-2 任務查詢顯示用
    url: str = ""
    description: str = ""
    open_for_submission: bool = False
    latest_submission_url: str = ""
    task_id: int | None = None
    # P0-4 任務提醒用
    discord_visible: bool = False
    reminder_rules: list[str] = field(default_factory=list)
    # P0-3 歸檔用：任務指定資料夾（優先於藝人專區）
    drive_folder_url: str = ""
    # Notion page 建立時間，用於沒有截止日的 Drive 資料夾命名
    created_at: datetime | None = None
    # 任務派發通知／收件確認
    discord_notified_at: datetime | None = None
    discord_acknowledged_at: datetime | None = None
    submission_deadline: datetime | None = None
    submission_deadline_has_time: bool = False
    revision_deadline: datetime | None = None
    # 提前交件：控方勾了就走 T-5 交件死線（提交期限沒填時＝截止日−approval_lead_days）
    needs_approval: bool = False
    # 提醒確認：Bot 逐行追加「階段｜時間｜藝人」，控方看誰確認過哪一次提醒
    reminder_ack: str = ""
    # M4-25：共用作業拆成每位藝人一份。母任務有子任務；子任務指回母任務
    parent_task_page_ids: list[str] = field(default_factory=list)
    child_task_page_ids: list[str] = field(default_factory=list)


@dataclass
class SubmissionItem:
    page_id: str
    name: str
    status: str | None
    artist_page_ids: list[str] = field(default_factory=list)
    task_page_ids: list[str] = field(default_factory=list)
    latest: bool = False
    submit_type: str | None = None
    drive_url: str = ""
    note: str = ""
    review_feedback: str = ""
    reviewer: str = ""
    review_source: str | None = None
    review_notified_at: datetime | None = None
    url: str = ""
    created_at: datetime | None = None


@dataclass(frozen=True)
class BusyInterval:
    source_id: str
    source_name: str
    source_type: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class ScheduleConflict:
    source_id: str
    source_name: str
    source_type: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class ScheduleWarning:
    source_id: str
    source_name: str
    source_type: str
    start: datetime | None = None
    end: datetime | None = None


@dataclass
class ScheduleImpactContext:
    busy_intervals: list[BusyInterval] = field(default_factory=list)
    warnings: list[ScheduleWarning] = field(default_factory=list)


def _read_start_end(page: dict, start_property: str, end_property: str) -> tuple[DateValue, DateValue]:
    """讀開始/截止兩個獨立日期欄位；截止欄位空白時，退回讀開始欄位自己內嵌的
    結束時間（Notion 原生日期範圍選擇器會把整段時間存在同一個屬性裡）。"""
    start = _read_date_value(page, start_property)
    end = _read_date_value(page, end_property)
    if end.value is None:
        end = _read_date_value(page, start_property, key="end")
    return start, end


def _to_project(page: dict) -> ProjectItem:
    start, end = _read_start_end(page, "開始日", "截止日")
    return ProjectItem(
        page_id=page["id"],
        name=_read_title(page, "專案名稱"),
        status=_read_select(page, "專案狀態"),
        project_type=_read_select(page, "專案類型"),
        artist_page_ids=_read_relation_ids(page, PROJECT_ARTIST_PROPERTY),
        start=start.value,
        end=end.value,
        start_has_time=start.has_time,
        end_has_time=end.has_time,
    )


def _to_task(page: dict) -> TaskItem:
    start, end = _read_start_end(page, "開始日", "截止日")
    submission_deadline = _read_date_value(page, "提交期限")
    created_at_raw = page.get("created_time")
    created_at = None
    if created_at_raw:
        try:
            created_at = datetime.fromisoformat(created_at_raw.replace("Z", "+00:00")).astimezone(config.TZ)
        except ValueError:
            created_at = None
    return TaskItem(
        page_id=page["id"],
        name=_read_title(page, "任務名稱"),
        status=_read_select(page, "任務狀態"),
        task_type=_read_select(page, "任務類型"),
        course_category=_read_select(page, "課程類別"),
        course_meeting_page_ids=_read_relation_ids(page, "課程與會議記錄"),
        teacher_page_ids=_read_relation_ids(page, "負責老師"),
        reviewer_page_ids=_read_relation_ids(page, "審核人員"),
        artist_page_ids=_read_renamed_relation_ids(page, TASK_ARTIST_PROPERTIES),
        staff_page_ids=_read_renamed_relation_ids(page, TASK_STAFF_PROPERTIES),
        project_page_ids=_read_relation_ids(page, "關聯專案"),
        project_types=_read_rollup_select_names(page, TASK_PROJECT_TYPE_PROPERTY),
        start=start.value,
        end=end.value,
        start_has_time=start.has_time,
        end_has_time=end.has_time,
        url=page.get("url", ""),
        description="",  # 任務說明欄位已廢除；需要內容的查詢走 _to_task_with_page_description 讀內頁
        open_for_submission=_read_checkbox(page, "是否開放提交"),
        latest_submission_url=_read_url(page, "最新提交 URL"),
        task_id=_read_unique_id(page, "Task ID"),
        discord_visible=_task_discord_visible(page),
        reminder_rules=_read_multi_select(page, "提醒規則"),
        drive_folder_url=_read_url(page, "Google Drive Folder"),
        created_at=created_at,
        discord_notified_at=_read_date_start(page, "Discord 通知時間"),
        discord_acknowledged_at=_read_date_start(page, "Discord 收到時間"),
        submission_deadline=submission_deadline.value,
        submission_deadline_has_time=submission_deadline.has_time,
        revision_deadline=_read_date_start(page, "修改期限"),
        needs_approval=_read_checkbox(page, TASK_NEEDS_APPROVAL_PROPERTY),
        reminder_ack=_read_rich_text(page, TASK_REMINDER_ACK_PROPERTY),
        parent_task_page_ids=_read_relation_ids(page, TASK_PARENT_PROPERTY),
        child_task_page_ids=_read_relation_ids(page, TASK_CHILDREN_PROPERTY),
    )


def _to_submission(page: dict) -> SubmissionItem:
    return SubmissionItem(
        page_id=page["id"],
        name=_read_title(page, "提交名稱"),
        status=_read_select(page, "審核狀態"),
        artist_page_ids=_read_relation_ids(page, "提交藝人"),
        task_page_ids=_read_relation_ids(page, "關聯任務"),
        latest=_read_checkbox(page, "是否最新版"),
        submit_type=_read_select(page, "提交類型"),
        drive_url=_read_url(page, "Drive URL"),
        note=_read_rich_text(page, "備註"),
        review_feedback=_read_rich_text(page, "審核回饋"),
        reviewer=_read_rich_text(page, "審核者"),
        review_source=_read_select(page, "審核來源"),
        review_notified_at=_read_date_start(page, "審核通知時間"),
        url=page.get("url", ""),
        created_at=_parse_notion_datetime(page.get("created_time")).value
        if page.get("created_time") else None,
    )


TASK_DISCORD_DISPLAY_PROPERTY = "Discord 顯示"
TASK_DISCORD_VISIBLE_LEGACY_PROPERTY = "Discord 可見"
# 2026-09-20 新增的兩個欄位。舊 workspace 沒有這兩欄時：提前交件一律 False（等於沒 T-5），
# 提醒確認寫入會自動降級成只留 Audit Log，都不會讓流程炸掉。
# 不叫「需審批」：系統裡「審核」已經是 /審核提交 那一整套的名字，會撞。這個勾只做一件事——把第一輪交件日往前拉。
TASK_NEEDS_APPROVAL_PROPERTY = "提前交件"
# 括號是半形、「From」後有一個半形空格——Notion 是用名稱找欄位，差一個字元就寫不進去。
TASK_REMINDER_ACK_PROPERTY = "提醒確認(From 藝人)"
# Tasks 這一欄是 rollup（經 關聯專案 取 Projects 的 專案類型），不是 select。
# Notion 欄位說明寫著「自動繼承關聯專案的專案類型，勿手動維護」。
TASK_PROJECT_TYPE_PROPERTY = "專案類型"
# M7-11（2027-01-01）：Tasks 的「關聯藝人」改名「執行人員」（同仁、老師也選這裡）、「相關同仁」改名「知會人員」。
# 由新到舊，兩個名稱都認得，Notion 什麼時候改名都不會中斷。
TASK_ARTIST_PROPERTY = "執行人員"
TASK_ARTIST_PROPERTIES = (TASK_ARTIST_PROPERTY, "關聯藝人")
# Projects 的「關聯藝人」沒有改名，分開放免得一起被改掉。
PROJECT_ARTIST_PROPERTY = "關聯藝人"
# M6-05：公司同仁收通知。執行人員指向 Artists，知會人員在 People，一個 relation 只能指向一個資料庫，
# 所以另開這欄（relation → People）。欄位不存在時讀成空清單，不影響藝人通知。
TASK_STAFF_PROPERTY = "知會人員"
TASK_STAFF_PROPERTIES = (TASK_STAFF_PROPERTY, "相關同仁")
# M4-25：任務總表開啟「子項目」後的兩個自我關聯欄位（Johnny 在 Notion 建，名稱照這裡）。
# 欄位不存在時讀成空清單：沒有母任務、也沒有子任務，行為和以前一樣。
TASK_PARENT_PROPERTY = "母任務"
TASK_CHILDREN_PROPERTY = "子任務"


def _task_discord_visible(page: dict) -> bool:
    return _read_first_checkbox(
        page,
        [TASK_DISCORD_DISPLAY_PROPERTY, TASK_DISCORD_VISIBLE_LEGACY_PROPERTY],
    )


def task_applies_to_artist(
    task: TaskItem,
    artist_page_id: str,
    project_map: dict[str, ProjectItem],
) -> bool:
    if artist_page_id in task.artist_page_ids:
        return True
    for project_page_id in task.project_page_ids:
        project = project_map.get(project_page_id)
        if project and artist_page_id in project.artist_page_ids:
            return True
    return False


def task_project_types(task: TaskItem) -> list[str]:
    """任務的分類：關聯專案 的 專案類型（Notion rollup 帶進來的）。

    回空 list 的三種情況，呼叫端都要當成「沒有分類」：沒關聯專案、關聯的專案沒填
    專案類型、Notion 的 rollup 被改壞或改名。
    """
    return list(task.project_types)


def task_project_type(task: TaskItem) -> str | None:
    """任務唯一的分類；沒有分類或同時屬於多個類型時回 None。

    rollup 用的是 `show_unique`，所以任務關聯到兩個不同類型的專案時會有兩個值。
    那種情況沒有「唯一的分類」可回，硬選一個會讓行為取決於 Notion 的回傳順序——
    要判斷「是不是某一類」請用 `task_has_project_type`，它對多值是正確的。
    """
    types = task.project_types
    return types[0] if len(types) == 1 else None


def task_has_project_type(task: TaskItem, project_type: str) -> bool:
    """任務是否屬於某個專案類型。字串必須完全相符（見 PROJECT_TYPE_* 的空格陷阱）。"""
    return project_type in task.project_types


# 不進逾期流程的專案類型（規則 M5-03，Johnny 2026-10-03 拍板），從 .env 的
# NO_OVERDUE_PROJECT_TYPES 注入。想讓新專案類型套用「不判逾期」，改 .env 就好。
# 課程任務同時有「上課時間」與「課後交付」兩個期限，混在一起判逾期會在上課日
# 隔天把所有課程任務標紅——而實際上只是老師還沒發東西。一片紅的看板等於沒有看板。
# 代價：課程任務沒有逾期這個警訊，完全靠 M5-01 的催老師機制。
NO_OVERDUE_PROJECT_TYPES = config.NO_OVERDUE_PROJECT_TYPES


def task_skips_overdue(task: TaskItem) -> bool:
    """系統要不要對這個任務跳過逾期判定（不判、不通知、也不寫「已逾期」）。

    只擋系統自己的判定。控方在 Notion 手動設成「已逾期」仍然照顯示——那是人的
    判斷，不是系統算出來的，默默隱藏一個 Notion 上看得到的狀態會更難理解。
    """
    return any(t in NO_OVERDUE_PROJECT_TYPES for t in task.project_types)


# M2-14（Johnny 2026-10-21）：不用交件的任務（沒勾「是否開放提交」）有沒有做完是控方判斷的。
# 藝人可能已經做完（例如發文已經發了），控方隔天才到 Notion 結案；中間系統若自動改「已逾期」，
# 藝人做完了還被當成逾期。所以這類任務過了截止，系統不判逾期，狀態維持原樣，
# 藝人早報列「⏳ 已過截止，等公司確認」、營運早報列「等你確認結案」。
# 控方確認做完了就結案；確認真的沒做，可以延後截止日，或自己改成「已逾期」（藝人早報才出現 🔴）。
# 要交件的任務不受影響：截止後照舊自動判逾期，藝人交件後變「待審核」。
AWAITING_CONFIRMATION_STATUSES = {"尚未開始", "進行中", None, ""}


def task_awaits_ops_confirmation(task: TaskItem, now: datetime) -> bool:
    """不用交件的任務過了截止、控方還沒結案（也還沒手動改成已逾期）。"""
    return (
        not task.open_for_submission
        and task.status in AWAITING_CONFIRMATION_STATUSES
        and not task_skips_overdue(task)
        and task_deadline_passed(task, now)
    )


def _is_active_task(task: TaskItem) -> bool:
    if task.status in INACTIVE_TASK_STATUSES:
        return False
    if task.status in ACTIVE_TASK_STATUSES:
        return True
    return task.status is None


def classify_task_time_impact(task: TaskItem) -> str | None:
    """Return 'busy', 'warning', or None for a Task's scheduling impact."""
    if not _is_active_task(task):
        return None
    has_any_date = bool(task.start or task.end)
    if (
        (
            task.task_type in HARD_BLOCK_TASK_TYPES
            or (task.task_type == COURSE_TASK_TYPE and bool(task.course_category))
        )
        and task.start
        and task.end
        and task.start_has_time
        and task.end_has_time
        and task.end > task.start
    ):
        return "busy"
    return "warning" if has_any_date else None


def _date_span_for_warning(
    start: datetime | None,
    end: datetime | None,
) -> tuple[date, date] | None:
    if not start and not end:
        return None
    start_date = (start or end).date()
    end_date = (end or start).date()
    if end_date < start_date:
        start_date, end_date = end_date, start_date
    return start_date, end_date


def _warning_overlaps_window(warning: ScheduleWarning, start: datetime, end: datetime) -> bool:
    span = _date_span_for_warning(warning.start, warning.end)
    if span is None:
        return False
    start_date, end_date = span
    return start.date() <= end_date and end.date() >= start_date


def _busy_overlaps_window(busy: BusyInterval, start: datetime, end: datetime) -> bool:
    return busy.start < end and start < busy.end


def busy_intervals_for_tasks(tasks: list[TaskItem]) -> list[BusyInterval]:
    intervals: list[BusyInterval] = []
    for task in tasks:
        if classify_task_time_impact(task) != "busy":
            continue
        intervals.append(
            BusyInterval(
                source_id=task.page_id,
                source_name=task.name,
                source_type="Task",
                start=task.start,
                end=task.end,
            )
        )
    return intervals


def warnings_for_tasks(tasks: list[TaskItem]) -> list[ScheduleWarning]:
    warnings: list[ScheduleWarning] = []
    for task in tasks:
        if classify_task_time_impact(task) != "warning":
            continue
        warnings.append(
            ScheduleWarning(
                source_id=task.page_id,
                source_name=task.name,
                source_type="Task",
                start=task.start,
                end=task.end,
            )
        )
    return warnings


def warnings_for_projects(projects: list[ProjectItem]) -> list[ScheduleWarning]:
    warnings: list[ScheduleWarning] = []
    for project in projects:
        if project.status in INACTIVE_PROJECT_STATUSES:
            continue
        if not project.start and not project.end:
            continue
        warnings.append(
            ScheduleWarning(
                source_id=project.page_id,
                source_name=project.name,
                source_type="Project",
                start=project.start,
                end=project.end,
            )
        )
    return warnings


def split_availability_by_busy_intervals(
    start: datetime,
    end: datetime,
    busy_intervals: list[BusyInterval],
) -> list[tuple[datetime, datetime]]:
    windows = [(start, end)]
    for busy in sorted(busy_intervals, key=lambda item: item.start):
        next_windows: list[tuple[datetime, datetime]] = []
        for window_start, window_end in windows:
            if not _busy_overlaps_window(busy, window_start, window_end):
                next_windows.append((window_start, window_end))
                continue
            if window_start < busy.start:
                next_windows.append((window_start, min(busy.start, window_end)))
            if busy.end < window_end:
                next_windows.append((max(busy.end, window_start), window_end))
        windows = [
            (window_start, window_end)
            for window_start, window_end in next_windows
            if window_end > window_start
        ]
        if not windows:
            break
    return windows


def split_windows_by_duration(
    windows: list[tuple[datetime, datetime]], duration_minutes: int
) -> list[tuple[datetime, datetime]]:
    """把可用長窗切成不重疊、連續的固定時長候選。"""
    if duration_minutes <= 0:
        return windows
    duration = timedelta(minutes=duration_minutes)
    result: list[tuple[datetime, datetime]] = []
    for start, end in windows:
        cursor = start
        while cursor + duration <= end:
            result.append((cursor, cursor + duration))
            cursor += duration
    return result


def conflicts_for_window(
    start: datetime,
    end: datetime,
    busy_intervals: list[BusyInterval],
) -> list[ScheduleConflict]:
    return [
        ScheduleConflict(
            source_id=busy.source_id,
            source_name=busy.source_name,
            source_type=busy.source_type,
            start=max(start, busy.start),
            end=min(end, busy.end),
        )
        for busy in busy_intervals
        if _busy_overlaps_window(busy, start, end)
    ]


def warnings_for_window(
    start: datetime,
    end: datetime,
    warnings: list[ScheduleWarning],
) -> list[ScheduleWarning]:
    return [
        warning for warning in warnings
        if _warning_overlaps_window(warning, start, end)
    ]


async def get_projects_for_artist(artist_page_id: str) -> list[ProjectItem]:
    pages = await notion_api.query_data_source(
        config.DS_PROJECTS,
        filter_={"property": PROJECT_ARTIST_PROPERTY, "relation": {"contains": artist_page_id}},
    )
    return [_to_project(page) for page in pages]


async def get_project_map() -> dict[str, ProjectItem]:
    pages = await notion_api.query_data_source(config.DS_PROJECTS)
    return {page["id"]: _to_project(page) for page in pages}


async def get_all_projects() -> list[ProjectItem]:
    pages = await notion_api.query_data_source(config.DS_PROJECTS)
    return [_to_project(page) for page in pages if not page.get("archived")]


async def get_course_training_projects() -> list[ProjectItem]:
    """供時間池課程安排選擇的進行中「課程培訓」專案。"""
    pages = await notion_api.query_data_source(config.DS_PROJECTS)
    projects = [_to_project(page) for page in pages]
    return sorted(
        [
            project for project in projects
            if project.project_type == PROJECT_TYPE_COURSE_TRAINING
            and project.status not in INACTIVE_PROJECT_STATUSES
        ],
        key=lambda project: project.name,
    )


async def _query_tasks_requiring_discord_display(
    extra_filters: list[dict] | None = None,
) -> list[dict]:
    """查已勾「Discord 顯示」的任務，順便擋掉未派發的草稿。

    舊 workspace 的欄位名是「Discord 可見」；只有在 Notion 明確回報找不到新欄位時
    才退回舊名，其他錯誤照樣往外丟，免得把真正的權限問題吞掉。
    """
    def _build(property_name: str) -> dict:
        clauses = [{"property": property_name, "checkbox": {"equals": True}}]
        clauses.extend(extra_filters or [])
        return {"and": clauses} if len(clauses) > 1 else clauses[0]

    try:
        return await notion_api.query_data_source(
            config.DS_TASKS, filter_=_build(TASK_DISCORD_DISPLAY_PROPERTY)
        )
    except NotionAPIError as e:
        if TASK_DISCORD_DISPLAY_PROPERTY not in str(e):
            raise
        return await notion_api.query_data_source(
            config.DS_TASKS, filter_=_build(TASK_DISCORD_VISIBLE_LEGACY_PROPERTY)
        )


async def get_tasks_for_artist(
    artist_page_id: str,
    *,
    discord_visible_only: bool = False,
) -> list[TaskItem]:
    """該藝人的任務，含透過「關聯專案」間接關聯的那些。

    `discord_visible_only=True` 只回傳已勾「Discord 顯示」的任務，給藝人端用：
    未勾的是控方還沒派發的草稿，藝人連它存在都不該知道（草稿的任務名稱會出現在
    撞課提示裡）。控方端維持看得到全部——比對共同空檔時要把草稿佔用的時段算進去，
    否則會把已經排掉的時間當空檔推出去。
    """
    project_map = await get_project_map()
    if discord_visible_only:
        pages = await _query_tasks_requiring_discord_display()
    else:
        pages = await notion_api.query_data_source(config.DS_TASKS)
    tasks = [_to_task(page) for page in pages]
    return [
        task for task in tasks
        if task_applies_to_artist(task, artist_page_id, project_map)
        and not hidden_from_task_flows(task)
    ]


async def get_task(task_page_id: str) -> TaskItem | None:
    """Retrieve one task for submission-linked Drive archive paths."""
    if not task_page_id:
        return None
    page = await notion_api.retrieve_page(task_page_id)
    if not page or page.get("archived") or page.get("in_trash"):
        return None
    return await _to_task_with_page_description(page)


async def get_task_brief(task_page_id: str) -> TaskItem | None:
    """只讀任務欄位、不讀內頁（快）：按鈕要在 Discord 3 秒內回應時用，例如先判斷能不能回報問題。"""
    if not task_page_id:
        return None
    page = await notion_api.retrieve_page(task_page_id)
    return _to_task(page) if page and not page.get("archived") and not page.get("in_trash") else None


async def find_task_by_latest_submission_url(submission_url: str) -> TaskItem | None:
    """舊 Submission 缺 relation 時，以 Tasks.最新提交 URL 找回原任務。"""
    if not submission_url:
        return None
    pages = await notion_api.query_data_source(
        config.DS_TASKS,
        filter_={
            "property": "最新提交 URL",
            "url": {"equals": submission_url},
        },
    )
    return await _to_task_with_page_description(pages[0]) if pages else None


# ---------- P0-2 任務查詢（Discord 顯示） ----------

TASK_DUE_SOON_DAYS = 3


async def get_discord_tasks_for_artist(artist_page_id: str) -> list[TaskItem]:
    """/我的任務：Discord 顯示＋**直接**關聯該藝人（Notion 端過濾，不撈全表）。

    只認直接關聯，不追專案。要含專案間接關聯請用
    `get_tasks_for_artist(..., discord_visible_only=True)`。
    """
    pages = await _with_task_artist_property(
        lambda name: _query_tasks_requiring_discord_display(
            [{"property": name, "relation": {"contains": artist_page_id}}]
        )
    )
    return await _to_tasks_with_page_descriptions(_drop_split_pages(pages))


async def get_active_tasks() -> list[TaskItem]:
    """管理端 /任務總覽：所有未結案任務（含狀態未填的搬移舊資料）。"""
    conditions: list[dict] = [
        {"property": "任務狀態", "select": {"equals": s}} for s in sorted(ACTIVE_TASK_STATUSES)
    ]
    conditions.append({"property": "任務狀態", "select": {"is_empty": True}})
    pages = await notion_api.query_data_source(config.DS_TASKS, filter_={"or": conditions})
    return await _to_tasks_with_page_descriptions(_drop_split_pages(pages))


async def get_all_tasks() -> list[TaskItem]:
    pages = await notion_api.query_data_source(config.DS_TASKS)
    return [_to_task(page) for page in _drop_split_pages(pages) if not page.get("archived")]


async def get_tasks_in_range(first: date, last: date) -> list[TaskItem]:
    """開始日或截止日落在區間內的任務（月度排程公告用），不撈全表。"""
    def within(prop: str) -> dict:
        return {"and": [
            {"property": prop, "date": {"on_or_after": first.isoformat()}},
            {"property": prop, "date": {"on_or_before": last.isoformat()}},
        ]}

    pages = await notion_api.query_data_source(
        config.DS_TASKS, filter_={"or": [within("開始日"), within("截止日")]}
    )
    return [_to_task(page) for page in _drop_split_pages(pages) if not page.get("archived")]


async def get_tasks_by_status(statuses: list[str]) -> list[TaskItem]:
    """依任務狀態撈任務；供不在 ACTIVE 集合內的狀態（例如已完成）使用。"""
    conditions = [{"property": "任務狀態", "select": {"equals": s}} for s in statuses]
    pages = await notion_api.query_data_source(config.DS_TASKS, filter_={"or": conditions})
    return await _to_tasks_with_page_descriptions(
        [page for page in _drop_split_pages(pages) if not page.get("archived")]
    )


def tasks_awaiting_publish_confirmation(
    tasks: list[TaskItem], now: datetime, after_days: int
) -> list[TaskItem]:
    """發文類停在「已完成」、等控方確認實際發布並改成「已完成發文」的任務（M2-05）。

    Tasks 沒有「完成時間」欄位，所以用截止日已過 after_days 天判斷「停太久」；
    沒有截止日的無從判斷新舊，一律列入（寧可多提醒也不要永遠沒人看到）。
    """
    waiting = [
        task for task in tasks
        if task.status == "已完成"
        and task_has_project_type(task, PROJECT_TYPE_PUBLISHING)
        and (task.end is None or (now.date() - task.end.date()).days >= after_days)
    ]
    far_future = datetime.max.replace(tzinfo=now.tzinfo)
    return sorted(waiting, key=lambda task: (task.end or far_future, task.name))


def approval_submission_deadline(
    task: TaskItem, lead_days: int | None = None
) -> tuple[datetime | None, bool]:
    """「提前交件」任務的交件死線：填了提交期限就用它，否則截止日往前推 lead_days。

    會議 2026-09-12 決議：發布日當天才交審批來不及，所以提前交件的任務真正的死線
    是提前的那幾天，逾期也以這一天算。上課等沒勾提前交件的任務不受影響。
    """
    if not task.needs_approval:
        return None, False
    if task.submission_deadline:
        return task.submission_deadline, task.submission_deadline_has_time
    if not task.end:
        return None, False
    if lead_days is None:
        lead_days = config.get_tenant().approval_lead_days
    return task.end - timedelta(days=lead_days), task.end_has_time


def task_action_deadline(task: TaskItem) -> tuple[datetime | None, bool]:
    """回傳目前要追蹤的期限；課程時間與作業／修改期限不可混用。

    優先順序：需修改（另有修改期限，這裡不管）→ 提前交件的交件死線 →
    開放提交且有提交期限 → 截止日。
    """
    if task.status == "需修改":
        return None, False
    approval_deadline, approval_has_time = approval_submission_deadline(task)
    if approval_deadline:
        return approval_deadline, approval_has_time
    if task.open_for_submission and task.submission_deadline:
        return task.submission_deadline, task.submission_deadline_has_time
    return task.end, task.end_has_time


def task_deadline_kind(task: TaskItem) -> str:
    """給藝人看的期限稱呼：提前交件＝「交件」，其餘＝「截止」。"""
    deadline, _ = approval_submission_deadline(task)
    if deadline:
        return "交件"
    if task.open_for_submission and task.submission_deadline:
        return "交件"
    return "截止"


def task_deadline_passed(task: TaskItem, now: datetime) -> bool:
    """目前動作期限是否已過；date-only 期限視為當天整天有效。"""
    deadline, has_time = task_action_deadline(task)
    if not deadline:
        return False
    if has_time:
        return deadline < now
    return now.date() > deadline.date()


def task_due_within(task: TaskItem, now: datetime, days: int = TASK_DUE_SOON_DAYS) -> bool:
    deadline, _ = task_action_deadline(task)
    if not deadline or task_deadline_passed(task, now):
        return False
    return (deadline.date() - now.date()).days <= days


def classify_tasks_for_display(tasks: list[TaskItem], now: datetime) -> dict[str, list[TaskItem]]:
    """把任務分到互斥顯示區，各區依截止日排序（無截止日排最後）。

    分區優先序：待審核（已交出、球在公司）→ 已過截止等公司確認（M2-14）→ 逾期 → 需修改 → 即將到期 → 未完成。
    已完成/已取消/已封存不顯示。
    """
    buckets: dict[str, list[TaskItem]] = {
        "overdue": [], "needs_fix": [], "awaiting": [], "due_soon": [], "in_review": [], "open": [],
    }
    for task in tasks:
        if task.status in INACTIVE_TASK_STATUSES:
            continue
        # 課程任務不判逾期（M5-03）：過了期限就落到「未完成」，不標紅。
        # 它也不會進「即將到期」——task_due_within 對過期的任務回 False。
        is_overdue = task.status == "已逾期" or (
            task_deadline_passed(task, now) and not task_skips_overdue(task)
        )
        if task.status == "待審核":
            buckets["in_review"].append(task)
        elif task_awaits_ops_confirmation(task, now):
            buckets["awaiting"].append(task)
        elif is_overdue:
            buckets["overdue"].append(task)
        elif task.status == "需修改":
            buckets["needs_fix"].append(task)
        elif task_due_within(task, now):
            buckets["due_soon"].append(task)
        else:
            buckets["open"].append(task)

    def _sort_key(t: TaskItem):
        deadline, _ = task_action_deadline(t)
        return (deadline is None, deadline or now)

    for items in buckets.values():
        items.sort(key=_sort_key)
    return buckets


# ---------- P0-4 任務提醒 ----------

# Tasks.提醒規則 multi-select 的合法值 → 對應「截止日前幾天」
# 由遠到近排列，compute_due_reminder_stages 的回傳順序跟著這裡走。
# 新增值時 Notion 的「提醒規則」多選欄位也要加同名選項，否則控方選不到。
REMINDER_RULE_DAYS = {"5 天前": 5, "3 天前": 3, "1 天前": 1, "當天": 0}
OVERDUE_STAGE = "逾期"


def compute_due_reminder_stages(
    task: TaskItem,
    now: datetime,
    default_rules: tuple[str, ...] | None = None,
) -> list[str]:
    """回傳此刻該觸發的提醒階段（去重由呼叫端的 _once 處理）。

    - 「5 天前 / 3 天前 / 1 天前 / 當天」的天數從 task_action_deadline() 回傳的
      **追蹤期限**往前算（勾了「提前交件」就是交件日，不是截止日），且用 <= 判斷：
      loop 每 30 分鐘跑一次，若 bot 停機錯過整點，補跑時仍會觸發一次。
      所以語意是「進入這個窗口就觸發一次」，不是「正好那天才觸發」。
    - **`default_reminder_rules` 與任務勾選的規則是聯集（Johnny 2026-10-03 拍板改為疊加）。**
      預設永遠生效，勾選只能往上加。所以每個任務至少都會收到預設的那幾次提醒，
      控方無法用留空或改勾選來減少 —— 這是刻意的取捨，不是 bug。
      （先前為替換式：勾了就完全以勾選為準。改成疊加後，「只勾逾期來關閉事前提醒」
      這個手法不再有效。）
    - 「逾期」不看規則、一律觸發（Kickoff：逾期需提醒或升級處理），
      公司沒勾規則的任務也不會默默爛掉。
    - 「待審核」不提醒：東西已經交出去了，球在公司手上，再催藝人只會被當成 bug
      （與 classify_tasks_for_display 把待審核排在逾期前面是同一個原則）。
    - **課程任務過了期限回空 list**（M5-03）：不發逾期、也不往下走規則分支。
      往下走會出事——期限已過時 `days_left` 是負的，`days_left <= days` 對每一條
      規則都成立，等於把 D-5／D-3／當天全部一次補發。所以必須在這裡就 return。
      呼叫端 `cogs/reminders.py` 的「標記已逾期」與「🚨 管理層升級」都掛在
      `OVERDUE_STAGE in stages` 上，回空的同時那兩個動作也一併不發生。
    """
    deadline, _ = task_action_deadline(task)
    if task.status in INACTIVE_TASK_STATUSES or task.status == "待審核" or not deadline:
        return []
    if task_deadline_passed(task, now):
        # 課程任務（M5-03）與不用交件的任務（M2-14）過了截止都不判逾期：不改狀態、不升級
        if task_skips_overdue(task) or task_awaits_ops_confirmation(task, now):
            return []
        return [OVERDUE_STAGE]
    if default_rules is None:
        default_rules = config.get_tenant().default_reminder_rules
    active_rules = set(task.reminder_rules) | set(default_rules)
    days_left = (deadline.date() - now.date()).days
    return [
        rule for rule, days in REMINDER_RULE_DAYS.items()
        if rule in active_rules and days_left <= days
    ]


async def update_task_status(page_id: str, status: str) -> None:
    await notion_api.update_page(page_id, {"任務狀態": _select(status)})


async def set_task_drive_folder(page_id: str, folder_url: str) -> None:
    """回寫單一藝人任務的專用 Drive 資料夾連結。"""
    if not folder_url:
        return
    await notion_api.update_page(page_id, {"Google Drive Folder": _url(folder_url)})


async def append_task_drive_folder_link(
    page_id: str,
    artist_name: str,
    folder_url: str,
) -> None:
    """Append a multi-artist Drive index to the task page, idempotently."""
    if not artist_name or not folder_url:
        return
    entry = f"・{artist_name}：{folder_url}"
    try:
        blocks = await notion_api.retrieve_block_children(page_id)
    except NotionAPIError:
        raise
    if any(_block_plain_text(block) == entry for block in blocks):
        return
    children: list[dict] = []
    if not any(_block_plain_text(block) == "Drive 資料夾索引" for block in blocks):
        children.append({
            "object": "block",
            "type": "heading_2",
            "heading_2": {"rich_text": [{"type": "text", "text": {"content": "Drive 資料夾索引"}}]},
        })
    children.append(
        {
            "object": "block",
            "type": "bulleted_list_item",
            "bulleted_list_item": {"rich_text": [{"type": "text", "text": {"content": entry}}]},
        }
    )
    await notion_api.append_block_children(page_id, children)


async def mark_task_discord_notified(
    page_id: str,
    notified_at: datetime | None = None,
) -> None:
    """記錄任務已發送 Discord 派發通知。"""
    await notion_api.update_page(
        page_id,
        {"Discord 通知時間": _date(notified_at or datetime.now(config.TZ))},
    )


async def reset_task_discord_notification(page_id: str) -> None:
    """清除通知／收到時間，供管理者要求重新派發測試或補發通知。

    提醒確認一起清：重送代表內容或時間改了，舊的確認不算數。舊 workspace 沒有
    提醒確認欄位時退回只清兩個時間欄位。
    逐一送達紀錄也一起清（M2-15）：重送＝每一位重新送一次。
    """
    from services import notification_log

    notification_log.clear_delivered(notification_log.shared(), page_id)
    notification_log.persist()
    props = {
        "Discord 通知時間": {"date": None},
        "Discord 收到時間": {"date": None},
        TASK_REMINDER_ACK_PROPERTY: {"rich_text": []},
    }
    try:
        await notion_api.update_page(page_id, props)
    except NotionAPIError as exc:
        if TASK_REMINDER_ACK_PROPERTY not in str(exc):
            raise
        props.pop(TASK_REMINDER_ACK_PROPERTY)
        await notion_api.update_page(page_id, props)


# 批次重送（M3-22）：控方在 Notion 勾這個欄位，bot 下一輪輪詢時重送並自動取消勾選。
# Notion 沒有 webhook，所以只能勾選＋輪詢，最多延遲一輪（REMINDER_INTERVAL_MINUTES）。
TASK_RESEND_PROPERTY = "重送通知"


async def get_tasks_flagged_for_resend() -> list[TaskItem] | None:
    """勾了「重送通知」的任務。回傳 None＝Notion 還沒建這個欄位（功能停用，不報錯）。"""
    try:
        pages = await notion_api.query_data_source(
            config.DS_TASKS,
            filter_={"property": TASK_RESEND_PROPERTY, "checkbox": {"equals": True}},
        )
    except NotionAPIError as exc:
        if TASK_RESEND_PROPERTY in str(exc):
            return None
        raise
    # 母任務的重送由拆分流程轉給每份子任務（task_split），這裡只回一般任務
    return await _to_tasks_with_page_descriptions(
        [page for page in _drop_split_pages(pages) if not page.get("archived")]
    )


async def clear_task_resend_flag(page_id: str) -> None:
    await notion_api.update_page(page_id, {TASK_RESEND_PROPERTY: {"checkbox": False}})


# Notion 沒有「追加一行」的原子操作，只能讀→改→寫。兩位藝人同時按確認會互相蓋掉，
# 所以同一筆任務的寫入用鎖串起來。鎖以 page id 為 key，跨租戶不會撞。
_reminder_ack_locks: dict[str, asyncio.Lock] = {}


def merge_reminder_ack_line(existing: str, line: str) -> str | None:
    """把新的一行併進既有紀錄；已經有同一行就回 None（呼叫端據此不寫 Notion）。"""
    line = line.strip()
    if not line:
        return None
    current = [item.strip() for item in existing.splitlines() if item.strip()]
    if line in current:
        return None
    return "\n".join([*current, line])


async def append_reminder_ack_line(page_id: str, line: str) -> bool:
    """在「提醒確認」追加一行。回傳 False＝欄位不存在（舊 schema），已降級不寫。

    重複的行不會再寫一次（同一位藝人連按兩下只留一筆）。
    """
    lock = _reminder_ack_locks.setdefault(page_id, asyncio.Lock())
    async with lock:
        page = await notion_api.retrieve_page(page_id)
        if not page:
            return False
        existing = _read_rich_text(page, TASK_REMINDER_ACK_PROPERTY)
        merged = merge_reminder_ack_line(existing, line)
        if merged is None:
            return True
        try:
            await notion_api.update_page(
                page_id, {TASK_REMINDER_ACK_PROPERTY: _rich_text(merged)}
            )
            return True
        except NotionAPIError as exc:
            if TASK_REMINDER_ACK_PROPERTY not in str(exc):
                raise
            # 讓還沒加欄位的租戶照樣能用按鈕；確認紀錄留在 Audit Log。
            return False


async def return_task_after_artist_concern(page_id: str) -> None:
    """藝人回報無法配合後，退回任務並準備控方修改後重新派發。

    提醒確認一起清：任務退回再派發，舊的確認不算數。舊 workspace 沒有該欄位時降級。
    """
    props = {
        "任務狀態": _select("尚未開始"),
        "Discord 顯示": _checkbox(False),
        "Discord 通知時間": {"date": None},
        "Discord 收到時間": {"date": None},
        TASK_REMINDER_ACK_PROPERTY: {"rich_text": []},
    }
    try:
        await notion_api.update_page(page_id, props)
    except NotionAPIError as exc:
        if TASK_REMINDER_ACK_PROPERTY not in str(exc):
            raise
        props.pop(TASK_REMINDER_ACK_PROPERTY)
        await notion_api.update_page(page_id, props)


async def acknowledge_task(
    page_id: str,
    acknowledged_at: datetime | None = None,
) -> bool:
    """回寫藝人收到任務；回傳 False 代表舊 schema 沒有收到時間欄位。"""
    acknowledged_at = acknowledged_at or datetime.now(config.TZ)
    props = {
        "任務狀態": _select("進行中"),
        "Discord 收到時間": _date(acknowledged_at),
    }
    try:
        await notion_api.update_page(page_id, props)
        return True
    except NotionAPIError as exc:
        if "Discord 收到時間" not in str(exc):
            raise
        # 讓既有未加欄位的租戶仍可使用按鈕；收到時間會保留在 Audit Log。
        await notion_api.update_page(page_id, {"任務狀態": _select("進行中")})
        return False


async def record_task_response(
    page_id: str,
    responded_at: datetime | None = None,
) -> bool:
    """記錄藝人已回應任務；不改變任務狀態，供有問題回饋使用。"""
    responded_at = responded_at or datetime.now(config.TZ)
    try:
        await notion_api.update_page(page_id, {"Discord 收到時間": _date(responded_at)})
        return True
    except NotionAPIError as exc:
        if "Discord 收到時間" not in str(exc):
            raise
        return False


async def append_task_feedback(page_id: str, entry: str) -> TaskItem:
    """Append artist feedback to the task page without changing its description."""
    task = await get_task(page_id)
    if task is None:
        raise ValueError(f"Task not found: {page_id}")
    text = entry.strip()
    if not text:
        return task
    await notion_api.append_block_children(page_id, [
        {
            "object": "block",
            "type": "heading_2",
            "heading_2": {"rich_text": [{"type": "text", "text": {"content": "藝人回覆"}}]},
        },
        {
            "object": "block",
            "type": "paragraph",
            "paragraph": {"rich_text": [{"type": "text", "text": {"content": text[:2000]}}]},
        },
    ])
    return await get_task(page_id) or task


# Backward-compatible alias for internal callers and older integrations.
append_task_note = append_task_feedback


def _build_formal_arrangement_task_props(
    name: str,
    task_type: str,
    artist_page_ids: list[str],
    description: str,
    start: datetime | None = None,
    end: datetime | None = None,
    course_category: str | None = None,
    teacher_page_ids: list[str] | None = None,
    project_page_ids: list[str] | None = None,
    discord_visible: bool = True,
    artist_property: str = TASK_ARTIST_PROPERTY,
) -> dict:
    props = {
        "任務名稱": _title(name),
        "任務狀態": _select("尚未開始"),
        "任務類型": _select(task_type),
        artist_property: _relation(artist_page_ids),
        "是否開放提交": _checkbox(False),
        "Discord 顯示": _checkbox(discord_visible),
    }
    if course_category:
        props["課程類別"] = _select(course_category)
    if teacher_page_ids:
        props["負責老師"] = _relation(teacher_page_ids)
    if project_page_ids:
        props["關聯專案"] = _relation(project_page_ids)
    if start:
        props["開始日"] = _date(start)
    if end:
        props["截止日"] = _date(end)
    return props


def _task_description_children(description: str) -> list[dict]:
    """Build the standard Notion page-body section for newly created tasks."""
    children = [{
        "object": "block",
        "type": "heading_2",
        "heading_2": {"rich_text": [{"type": "text", "text": {"content": TASK_DESCRIPTION_HEADING}}]},
    }]
    for line in description.splitlines():
        text = line.strip()
        if text:
            children.append({
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"type": "text", "text": {"content": text[:2000]}}]},
            })
    return children


async def create_formal_arrangement_task(
    name: str,
    task_type: str,
    artist_page_ids: list[str],
    description: str,
    start: datetime | None = None,
    end: datetime | None = None,
    course_category: str | None = None,
    teacher_page_ids: list[str] | None = None,
    project_page_ids: list[str] | None = None,
    discord_visible: bool = True,
) -> TaskItem:
    """建立由時間池確認出的正式／待確認安排 Task。"""
    build_props = functools.partial(
        _build_formal_arrangement_task_props,
        name=name,
        task_type=task_type,
        artist_page_ids=artist_page_ids,
        description=description,
        start=start,
        end=end,
        course_category=course_category,
        teacher_page_ids=teacher_page_ids,
        project_page_ids=project_page_ids,
        discord_visible=discord_visible,
    )
    page = await _with_task_artist_property(
        lambda artist_property: notion_api.create_page(
            config.DS_TASKS,
            build_props(artist_property=artist_property),
            children=_task_description_children(description),
        )
    )
    return await _to_task_with_page_description(page)


def task_description_field(description: str, *field_names: str) -> str:
    for line in description.splitlines():
        stripped = line.strip()
        for field_name in field_names:
            prefix = f"{field_name}："
            if stripped.startswith(prefix):
                return stripped[len(prefix):].strip()
    return ""


# ---------- P0-3 作業提交（Submissions & File Index） ----------

# Submissions.檔案類型（規則 M4-16，2026-10-13 改版）：先看任務類型，對不到看專案類型，都對不到 → 其他。
# key 必須是 Notion 的既有選項，value 必須是「檔案類型」的既有選項（tests/test_notion_option_values.py 釘住）。
# 任務類型排第一，是因為它比較具體（作品製作專案裡的錄音任務要標錄音檔）；但任務類型大多沒填、
# 而且客戶會把案子名稱當任務類型（方晨_哈根達斯雪酥…），所以穩定的分類靠專案類型。
# 舊的「方晨業配內容 → 業配素材」已移除：該選項 2026-10 被改名，改由專案類型「藝人外部商業合作」涵蓋。
SUBMISSION_FILE_TYPE_BY_TASK_TYPE = {
    COURSE_TASK_TYPE: "課程作業",
    "創作交付": "Demo",
    "企劃提案": "企劃書",
    "錄音": "錄音檔",
}
SUBMISSION_FILE_TYPE_BY_PROJECT_TYPE = {
    "藝人外部商業合作": "業配素材",
    "商務合作": "業配素材",
    PROJECT_TYPE_COURSE_TRAINING: "課程作業",
    "內容企劃": "企劃書",
    "作品製作": "Demo",
}


def submission_file_type_for_task(
    task_type: str | None,
    project_types: list[str] | tuple[str, ...] = (),
) -> str:
    if task_type and task_type in SUBMISSION_FILE_TYPE_BY_TASK_TYPE:
        return SUBMISSION_FILE_TYPE_BY_TASK_TYPE[task_type]
    for project_type in project_types:
        if project_type in SUBMISSION_FILE_TYPE_BY_PROJECT_TYPE:
            return SUBMISSION_FILE_TYPE_BY_PROJECT_TYPE[project_type]
    return "其他"


async def task_project_name(task: TaskItem) -> str | None:
    """任務的 Drive 專案夾名稱來源（M4-07）：第一個關聯專案的名稱；沒掛專案回 None。"""
    if not task.project_page_ids:
        return None
    project = (await get_project_map()).get(task.project_page_ids[0])
    return project.name if project and project.name.strip() else None


SUBMITTABLE_TASK_STATUSES = {"尚未開始", "進行中", "待提交", "需修改", "已逾期", "待審核"}


# M4-24：「看起來要交作業」的任務。只看這兩種專案類型或名稱有「作業」：
# 2026-11-15 實撈，有提交期限但沒開放提交的 16 筆裡，10 筆是商業合作，本來就不在小律交件，全列會變雜訊。
HOMEWORK_PROJECT_TYPES = ("課程培訓", "週練習")
_WAITING_OPEN_STATUSES = {None, "", "尚未開始", "進行中", "待提交", "已逾期"}


def expects_submission(task: TaskItem) -> bool:
    """填了提交期限，而且是課程培訓／週練習，或任務名稱有「作業」。"""
    if not task.submission_deadline:
        return False
    return "作業" in (task.name or "") or any(t in HOMEWORK_PROJECT_TYPES for t in (task.project_types or []))


def awaiting_submission_open(task: TaskItem) -> bool:
    """看起來要交作業，卻還沒勾「是否開放提交」（2026-11-15：拆成一人一筆時漏勾，三位藝人交不了）。"""
    return expects_submission(task) and not task.open_for_submission and task.status in _WAITING_OPEN_STATUSES


def is_task_submittable(task: TaskItem) -> bool:
    """開放交件且未結案，包含待審核時自願補交新版。"""
    if not task.open_for_submission:
        return False
    if task.status is None:
        return True
    return task.status in SUBMITTABLE_TASK_STATUSES


# ---------- M4-25 共用作業拆成每位藝人一份 ----------
#
# 任務總表一筆任務只有一組欄位（任務狀態、收到時間、修改期限…）。4 位藝人共用一份要交件的作業時，
# 一人交了其他人就交不了、第一個人按收到就算全部收到、一人回報問題整份被收回。所以要交件的共用任務
# 一律拆成每位藝人一份「子任務」，母任務只留給營運看與通知知會人員，不派給藝人、不進提醒與逾期。


def is_split_parent(task: TaskItem) -> bool:
    """已經拆過的母任務：底下有子任務。"""
    return bool(task.child_task_page_ids)


def task_needs_split(task: TaskItem) -> bool:
    """要交件、派給 2 位以上藝人、已派發、還沒拆過的共用任務。

    上課時段、行程這類不用交件的共用任務不拆（大家一起出席，本來就是一筆）。
    功能關閉（TASK_SPLIT_ENABLED≠1）時一律不拆，行為和以前一樣。
    """
    tenant = config.get_tenant()
    if not tenant.task_split_enabled:
        return False
    if tenant.task_split_only_task_ids and task.page_id.replace("-", "").lower() not in tenant.task_split_only_task_ids:
        return False
    if task.parent_task_page_ids or task.child_task_page_ids:
        return False
    if len(set(task.artist_page_ids)) < 2 or not task.discord_visible:
        return False
    if task.status in INACTIVE_TASK_STATUSES:
        return False
    return task.open_for_submission or expects_submission(task)


def hidden_from_task_flows(task: TaskItem) -> bool:
    """藝人端、派發、提醒、逾期、早報、/任務總覽 都略過的任務：母任務，以及還沒拆的共用作業
    （同一輪會先拆，拆完派發的是子任務；不擋的話會先用共用的那份派出去）。"""
    return is_split_parent(task) or task_needs_split(task)


def _drop_split_pages(pages: list[dict]) -> list[dict]:
    return [page for page in pages if not hidden_from_task_flows(_to_task(page))]


async def task_split_supported() -> bool:
    """任務總表有沒有「母任務」「子任務」兩個欄位。"""
    schema = await notion_api.retrieve_data_source(config.DS_TASKS)
    props = schema.get("properties", {})
    return all(
        props.get(name, {}).get("type") == "relation"
        for name in (TASK_PARENT_PROPERTY, TASK_CHILDREN_PROPERTY)
    )


async def get_split_work() -> tuple[list[TaskItem], list[TaskItem], set[str]]:
    """（要拆的共用作業, 已拆的母任務, 勾了重送通知的母任務 id）。只看未結案的；不讀內頁。"""
    conditions: list[dict] = [
        {"property": "任務狀態", "select": {"equals": s}} for s in sorted(ACTIVE_TASK_STATUSES)
    ]
    conditions.append({"property": "任務狀態", "select": {"is_empty": True}})
    pages = await notion_api.query_data_source(config.DS_TASKS, filter_={"or": conditions})
    pages = [page for page in pages if not page.get("archived")]
    tasks = [_to_task(page) for page in pages]
    resend = {page["id"] for page in pages if _read_checkbox(page, TASK_RESEND_PROPERTY)}
    return (
        [task for task in tasks if task_needs_split(task)],
        [task for task in tasks if is_split_parent(task)],
        {task.page_id for task in tasks if is_split_parent(task) and task.page_id in resend},
    )


# 營運把母任務改成這些狀態＝整份作業不做了：還開著的子任務跟著改（task_split.close_children）
SPLIT_CASCADE_STATUSES = ("已取消", "已封存")


# 任務狀態有哪些選項（以資料源為 key，bot 重開才重讀）：select 篩選帶了不存在的選項 Notion 會回 400
_task_status_options_cache: dict[str, frozenset[str]] = {}


async def task_status_options() -> frozenset[str]:
    ds = config.DS_TASKS
    if ds not in _task_status_options_cache:
        schema = await notion_api.retrieve_data_source(ds)
        prop = schema.get("properties", {}).get("任務狀態", {})
        options = (prop.get("select") or prop.get("status") or {}).get("options", [])
        _task_status_options_cache[ds] = frozenset(o.get("name") for o in options if o.get("name"))
    return _task_status_options_cache[ds]


async def get_closed_split_parents() -> list[TaskItem]:
    """被改成已取消／已封存的母任務（有子任務的）。不讀內頁。
    LURASUPA 的任務狀態沒有「已取消」（2026-12-03 實查），只查 Notion 上真的有的選項。"""
    statuses = [s for s in SPLIT_CASCADE_STATUSES if s in await task_status_options()]
    if not statuses:
        return []
    pages = await notion_api.query_data_source(config.DS_TASKS, filter_={"and": [
        {"or": [{"property": "任務狀態", "select": {"equals": s}} for s in statuses]},
        {"property": TASK_CHILDREN_PROPERTY, "relation": {"is_not_empty": True}},
    ]})
    return [_to_task(page) for page in pages if not page.get("archived")]


async def get_split_children(parent_page_id: str) -> list[TaskItem]:
    pages = await notion_api.query_data_source(
        config.DS_TASKS,
        filter_={"property": TASK_PARENT_PROPERTY, "relation": {"contains": parent_page_id}},
    )
    return [_to_task(page) for page in pages if not page.get("archived")]


async def resolve_split_task(
    task: TaskItem | None,
    artist_page_id: str,
    *,
    brief: bool = True,
) -> TaskItem | None:
    """藝人手上還有拆之前的共用任務卡時，按鈕導到他自己那份子任務。"""
    if task is None or task_needs_split(task):
        return None
    if not task.child_task_page_ids:
        return task
    if not artist_page_id or artist_page_id not in task.artist_page_ids:
        return None
    mine = [c for c in await get_split_children(task.page_id) if artist_page_id in c.artist_page_ids]
    if not mine:
        # 拆到一半／新增藝人尚未補建：舊卡不可回寫整份母任務。
        return None
    # 開著的優先；他那份已結案也導過去（不能落回母任務：在母任務上回報問題會把全部人的子任務一起收回）
    mine.sort(key=lambda c: (c.status in INACTIVE_TASK_STATUSES, c.status == "已封存"))
    return mine[0] if brief else await get_task(mine[0].page_id)


def _date_prop(value: datetime | None, has_time: bool) -> dict:
    if value is None:
        return {"date": None}
    return {"date": {"start": value.isoformat() if has_time else value.date().isoformat()}}


# 母任務改了哪個欄位，就把那個欄位同步到每份子任務（task_split.SYNC_FIELDS 的鍵）
def split_sync_props(parent: TaskItem, fields: list[str]) -> dict:
    builders = {
        "name": lambda t: {"任務名稱": _title(t.name)},
        "task_type": lambda t: {"任務類型": {"select": {"name": t.task_type} if t.task_type else None}},
        "course_category": lambda t: {"課程類別": {"select": {"name": t.course_category} if t.course_category else None}},
        "start": lambda t: {"開始日": _date_prop(t.start, t.start_has_time)},
        "end": lambda t: {"截止日": _date_prop(t.end, t.end_has_time)},
        "submission_deadline": lambda t: {"提交期限": _date_prop(t.submission_deadline, t.submission_deadline_has_time)},
        "needs_approval": lambda t: {TASK_NEEDS_APPROVAL_PROPERTY: _checkbox(t.needs_approval)},
        "open_for_submission": lambda t: {"是否開放提交": _checkbox(t.open_for_submission)},
        "reminder_rules": lambda t: {"提醒規則": {"multi_select": [{"name": r} for r in t.reminder_rules]}},
        "project_page_ids": lambda t: {"關聯專案": _relation(t.project_page_ids)},
        "reviewer_page_ids": lambda t: {"審核人員": _relation(t.reviewer_page_ids)},
        "teacher_page_ids": lambda t: {"負責老師": _relation(t.teacher_page_ids)},
        "discord_visible": lambda t: {TASK_DISCORD_DISPLAY_PROPERTY: _checkbox(t.discord_visible)},
    }
    props: dict = {}
    for name in fields:
        if name in builders:
            props.update(builders[name](parent))
    return props


async def create_split_child(
    parent: TaskItem,
    artist_page_id: str,
    *,
    status: str,
    notified_at: datetime | None = None,
    acknowledged_at: datetime | None = None,
    revision_deadline: datetime | None = None,
) -> str:
    """建一份子任務，回傳 page id。名稱和母任務一樣（Drive 資料夾照名稱找，才接得上）；
    知會人員不複製（同仁只在母任務收一次通知）；內頁不複製（讀母任務的）。"""
    from services import task_split

    props = split_sync_props(parent, list(task_split.SYNC_FIELDS))
    props.update({
        "任務狀態": _select(status),
        TASK_PARENT_PROPERTY: _relation([parent.page_id]),
    })
    if notified_at is not None:
        props["Discord 通知時間"] = _date(notified_at)
    if acknowledged_at is not None:
        props["Discord 收到時間"] = _date(acknowledged_at)
    if revision_deadline is not None:
        props["修改期限"] = _date(revision_deadline)
    page = await _with_task_artist_property(
        lambda name: notion_api.create_page(config.DS_TASKS, {**props, name: _relation([artist_page_id])})
    )
    return page["id"]


async def update_task_props(page_id: str, props: dict) -> None:
    if props:
        await notion_api.update_page(page_id, props)


async def get_submissions_for_task(task_page_id: str) -> list[SubmissionItem]:
    pages = await notion_api.query_data_source(
        config.DS_SUBMISSIONS,
        filter_={"property": "關聯任務", "relation": {"contains": task_page_id}},
    )
    return [_to_submission(page) for page in pages if not page.get("archived")]


async def set_submission_latest(submission_page_id: str, latest: bool) -> None:
    await notion_api.update_page(submission_page_id, {"是否最新版": _checkbox(latest)})


async def relink_submission(submission_page_id: str, task_page_id: str, *, latest: bool) -> None:
    """共用任務的交件紀錄改接到那位藝人的子任務。"""
    await notion_api.update_page(
        submission_page_id,
        {"關聯任務": _relation([task_page_id]), "是否最新版": _checkbox(latest)},
    )


def _build_submission_props(
    task: TaskItem,
    artist: Artist,
    *,
    submit_type: str,  # 「檔案」「Drive 連結」「文字」「混合」
    link_url: str = "",
    content: str = "",
    drive_file_id: str = "",
    original_filename: str = "",
    file_size_mb: float | None = None,
    now: datetime | None = None,
) -> dict:
    now = now or datetime.now(config.TZ)
    name = f"{artist.name}｜{task.name}"[:80] + f"｜{now.strftime('%m/%d %H:%M')}"
    props = {
        "提交名稱": _title(name),
        "提交藝人": _relation([artist.page_id]),
        "關聯任務": _relation([task.page_id]),
        "提交來源": _select("Discord"),
        "提交類型": _select(submit_type),
        "檔案類型": _select(submission_file_type_for_task(task.task_type, task.project_types)),
        "提交時間": _date(now),
        "是否最新版": _checkbox(True),
        "審核狀態": _select("待審核"),
        "權限等級": _select("藝人本人"),
    }
    if link_url:
        props["Drive URL"] = _url(link_url)
    if content:
        props["備註"] = _rich_text(content)
    if drive_file_id:
        props["Drive File ID"] = _rich_text(drive_file_id)
    if original_filename:
        props["原始檔名"] = _rich_text(original_filename)
    if file_size_mb is not None:
        props["檔案大小 MB"] = _number(file_size_mb)
    return props


async def create_submission(
    task: TaskItem,
    artist: Artist,
    *,
    submit_type: str,
    link_url: str = "",
    content: str = "",
    drive_file_id: str = "",
    original_filename: str = "",
    file_size_mb: float | None = None,
    now: datetime | None = None,
) -> dict:
    """now：提交時間（預設現在）；小律補登時用藝人實際上傳的時間（M4-23）。"""
    props = _build_submission_props(
        task, artist, submit_type=submit_type, link_url=link_url, content=content,
        drive_file_id=drive_file_id, original_filename=original_filename,
        file_size_mb=file_size_mb, now=now,
    )
    return await notion_api.create_page(config.DS_SUBMISSIONS, props)


async def mark_previous_submissions_not_latest(task_page_id: str, *, keep_id: str = "") -> int:
    """同一任務的舊提交取消「是否最新版」，回傳處理筆數。"""
    pages = await notion_api.query_data_source(
        config.DS_SUBMISSIONS,
        filter_={"and": [
            {"property": "關聯任務", "relation": {"contains": task_page_id}},
            {"property": "是否最新版", "checkbox": {"equals": True}},
        ]},
    )
    pages = [p for p in pages if p["id"].replace("-", "") != keep_id.replace("-", "")]
    for page in pages:
        await set_submission_latest(page["id"], False)
    return len(pages)


async def set_task_under_review(task_page_id: str, latest_url: str) -> None:
    """提交完成：任務轉待審核並記最新提交 URL。"""
    props: dict = {
        "任務狀態": _select("待審核"),
    }
    if latest_url:
        props["最新提交 URL"] = _url(latest_url)
    await notion_api.update_page(task_page_id, props)
    await set_task_revision_deadline(task_page_id, None)


async def set_task_revision_deadline(
    task_page_id: str,
    deadline: datetime | None,
) -> None:
    """設定或清除需修改期限；舊租戶沒有欄位時不阻斷審核結果寫入。"""
    try:
        await notion_api.update_page(
            task_page_id,
            {"修改期限": _date(deadline) if deadline else {"date": None}},
        )
    except NotionAPIError as exc:
        if "修改期限" not in str(exc):
            raise


def compute_revision_deadline_stage(task: TaskItem, now: datetime) -> str | None:
    """回傳藝人修改期限提醒階段。"""
    if task.status != "需修改" or not task.revision_deadline:
        return None
    if task.revision_deadline <= now:
        return "修改期限逾時"
    if task.revision_deadline - now <= timedelta(hours=24):
        return "修改期限將到"
    return None


# ---------- P0-5 審核通知（Submissions → Tasks → Discord DM） ----------

REVIEW_RESULT_STATUSES = ("通過", "需修改", "退回")


def review_update_props(
    *,
    status: str,
    feedback: str = "",
    reviewer: str = "",
    source: str = "",
    notified_at: datetime | None = None,
) -> dict:
    props: dict = {"審核狀態": _select(status)}
    if feedback:
        props["審核回饋"] = _rich_text(feedback)
    if reviewer:
        props["審核者"] = _rich_text(reviewer)
    if source:
        props["審核來源"] = _select(source)
    if notified_at:
        props["審核通知時間"] = _date(notified_at)
    return props


async def get_submissions_by_review_status(
    statuses: list[str] | tuple[str, ...],
    *,
    latest_only: bool = True,
) -> list[SubmissionItem]:
    status_filters = [
        {"property": "審核狀態", "select": {"equals": status}}
        for status in statuses
    ]
    filters: list[dict] = [{"or": status_filters}] if len(status_filters) > 1 else status_filters
    if latest_only:
        filters.append({"property": "是否最新版", "checkbox": {"equals": True}})
    # M4-20：任務已刪除（關聯任務空了）的提交不列：待審清單、審核提醒、早報、審核結果通知都不該再出現
    filters.append({"property": SUBMISSION_TASK_PROPERTY, "relation": {"is_not_empty": True}})
    pages = await notion_api.query_data_source(config.DS_SUBMISSIONS, filter_={"and": filters})
    return [_to_submission(page) for page in pages]


SUBMISSION_TASK_PROPERTY = "關聯任務"
ORPHAN_SUBMISSION_MIN_AGE = timedelta(hours=1)


async def get_orphan_submissions(now: datetime | None = None) -> list[SubmissionItem]:
    """任務被刪掉後留下的提交（M4-20）：Notion 刪任務時會把提交的「關聯任務」清空。

    建立不到一小時的不算：剛手動建的提交可能還沒掛上任務。
    """
    pages = await notion_api.query_data_source(
        config.DS_SUBMISSIONS,
        filter_={"property": SUBMISSION_TASK_PROPERTY, "relation": {"is_empty": True}},
    )
    now = now or datetime.now(config.TZ)
    cutoff = now - ORPHAN_SUBMISSION_MIN_AGE
    orphans = []
    for page in pages:
        if page.get("archived") or page.get("in_trash"):
            continue
        if SUBMISSION_TASK_PROPERTY not in page.get("properties", {}):
            continue  # 欄位不在就不知道有沒有掛任務，不動
        submission = _to_submission(page)
        if submission.created_at is None or submission.created_at > cutoff:
            continue
        orphans.append(submission)
    return orphans


async def trash_submission(page_id: str) -> None:
    """把提交移到 Notion 垃圾桶（30 天內可以還原）。已經在垃圾桶就當作成功。"""
    try:
        await notion_api.update_page(page_id, archived=True)
    except notion_api.NotionAPIError as e:
        if e.status_code == 400 and ("already archived" in str(e) or "is archived" in str(e)):
            return
        raise


async def get_reviewable_submissions() -> list[SubmissionItem]:
    return await get_submissions_by_review_status(["待審核"], latest_only=True)


async def filter_submissions_for_reviewer(
    submissions: list[SubmissionItem], discord_user_id: int | str,
) -> list[SubmissionItem]:
    """只留「審核人員」包含這個人的交件（M4-29）：沒有控方身分組的審核人只能審自己負責的。"""
    uid = str(discord_user_id)
    task_ids = list(dict.fromkeys(t for s in submissions for t in s.task_page_ids))
    tasks = [task for task in await asyncio.gather(*map(get_task_brief, task_ids)) if task]
    people = await get_people_by_ids([p for task in tasks for p in task.reviewer_page_ids])
    mine = {person.page_id for person in people if person.discord_user_id == uid}
    my_tasks = {task.page_id for task in tasks if mine.intersection(task.reviewer_page_ids)}
    return [s for s in submissions if my_tasks.intersection(s.task_page_ids)]


async def get_submission(page_id: str) -> SubmissionItem | None:
    """讀單筆提交；不存在或已經在垃圾桶回 None。"""
    try:
        page = await notion_api.retrieve_page(page_id)
    except notion_api.NotionAPIError as e:
        if e.status_code == 404:
            return None
        raise
    if page.get("archived") or page.get("in_trash"):
        return None
    return _to_submission(page)


async def get_all_submissions() -> list[SubmissionItem]:
    pages = await notion_api.query_data_source(config.DS_SUBMISSIONS)
    return [_to_submission(page) for page in pages if not page.get("archived")]


def review_submission_ready_for_auto_notify(submission: SubmissionItem) -> bool:
    """Notion 端手動審核通知的保護條件。

    只改 `審核狀態` 可能是歷史資料或整理資料，不一定代表老師剛審完。
    需要至少有回饋、審核者或審核來源其中一項，才由背景 loop 推送給藝人。
    Discord `/審核提交` 會直接寫 `審核來源=Discord`，不受影響。
    """
    return bool(
        submission.review_feedback.strip()
        or submission.reviewer.strip()
        or submission.review_source
    )


async def get_pending_review_notifications() -> list[SubmissionItem]:
    submissions = await get_submissions_by_review_status(REVIEW_RESULT_STATUSES, latest_only=True)
    return [
        submission for submission in submissions
        if submission.review_notified_at is None
        and review_submission_ready_for_auto_notify(submission)
    ]



async def update_submission_review(
    page_id: str,
    *,
    status: str,
    feedback: str = "",
    reviewer: str = "",
    source: str = "",
    notified_at: datetime | None = None,
) -> None:
    await notion_api.update_page(
        page_id,
        review_update_props(
            status=status,
            feedback=feedback,
            reviewer=reviewer,
            source=source,
            notified_at=notified_at,
        ),
    )


async def mark_submission_review_notified(
    page_id: str,
    *,
    source: str = "Notion",
    notified_at: datetime | None = None,
) -> None:
    notified_at = notified_at or datetime.now(config.TZ)
    await notion_api.update_page(
        page_id,
        {
            "審核來源": _select(source),
            "審核通知時間": _date(notified_at),
        },
    )


# 「撞課」情境（Tasks/Projects）每次填時段都要算，且含兩次全表掃描。
# 做短 TTL 快取，讓同一藝人連續填多筆、或一次批次多筆時只查一次 Notion。
# key 一定要含 discord_visible_only：藝人端（只看已派發）與控方端（含草稿）拿到的
# 內容不同，只用 artist page id 當 key 會在 30 秒內互相污染，藝人就會看到草稿名稱。
_IMPACT_CONTEXT_TTL = 30.0  # 秒
_impact_context_cache: dict[tuple[str, bool], tuple[float, "ScheduleImpactContext"]] = {}


def _invalidate_impact_context_cache(artist_page_id: str | None = None) -> None:
    """清掉撞課情境快取（None＝全清）。正式安排有變動時可呼叫，讓下次填寫看到最新。"""
    if artist_page_id is None:
        _impact_context_cache.clear()
        return
    for key in [key for key in _impact_context_cache if key[0] == artist_page_id]:
        _impact_context_cache.pop(key, None)


async def get_schedule_impact_context_for_artist(
    artist_page_id: str,
    use_cache: bool = True,
    *,
    discord_visible_only: bool = False,
) -> ScheduleImpactContext:
    """撞課情境。`discord_visible_only=True` 給藝人端用，只算已勾「Discord 顯示」的任務。

    未勾的任務是控方還沒派發的草稿。藝人填時段時看到它，等於知道有一筆還沒對外的
    安排，連任務名稱都會出現在「已排除與正式安排衝突的時間」裡。控方端不帶這個旗標，
    比對共同空檔時仍會把草稿算成已佔用。
    """
    cache_key = (artist_page_id, discord_visible_only)
    now = time.monotonic()
    if use_cache:
        cached = _impact_context_cache.get(cache_key)
        if cached is not None and now - cached[0] < _IMPACT_CONTEXT_TTL:
            return cached[1]
    tasks = await get_tasks_for_artist(
        artist_page_id, discord_visible_only=discord_visible_only
    )
    projects = await get_projects_for_artist(artist_page_id)
    context = ScheduleImpactContext(
        busy_intervals=busy_intervals_for_tasks(tasks),
        warnings=warnings_for_tasks(tasks) + warnings_for_projects(projects),
    )
    _impact_context_cache[cache_key] = (now, context)
    return context


# ---------- Availability Slots ----------

@dataclass
class AvailabilitySlot:
    page_id: str
    name: str
    artist_page_ids: list[str]
    start: datetime | None
    end: datetime | None
    note: str = ""


@dataclass
class MonthlyPoolMatchResult:
    participants: dict[str, list[overlap.Interval]]
    windows: list[overlap.Interval]
    missing_artist_page_ids: list[str]


@dataclass
class MonthlyPoolProgress:
    filled_artist_page_ids: list[str]
    missing_artist_page_ids: list[str]

    @property
    def is_complete(self) -> bool:
        return not self.missing_artist_page_ids


@dataclass
class AvailabilitySlotCompaction:
    visible: list[AvailabilitySlot]
    redundant: list[AvailabilitySlot]
    updates: list["AvailabilitySlotWindowUpdate"] = field(default_factory=list)


@dataclass(frozen=True)
class AvailabilitySlotWindowUpdate:
    page_id: str
    start: datetime
    end: datetime


def _to_slot(page: dict) -> AvailabilitySlot:
    return AvailabilitySlot(
        page_id=page["id"],
        name=_read_title(page, "可用時段名稱"),
        artist_page_ids=_read_relation_ids(page, "填寫藝人"),
        start=_read_date_start(page, "可用開始時間"),
        end=_read_date_start(page, "可用結束時間"),
        note=_read_rich_text(page, "備註"),
    )


def _slot_scope(slot: AvailabilitySlot) -> tuple[str, ...]:
    return tuple(sorted(slot.artist_page_ids))


def _note_field(note: str, field_name: str) -> str | None:
    prefix = f"{field_name}："
    for part in note.split("｜"):
        part = part.strip()
        if part.startswith(prefix):
            return part[len(prefix):].strip() or None
    return None


def _slot_nature_priority(slot: AvailabilitySlot) -> int:
    return 1


def _slot_nature(slot: AvailabilitySlot) -> str:
    nature = time_collection.normalize_collection_nature_label(
        _note_field(slot.note, "收集性質")
    )
    return nature or ""


def _slot_compaction_sort_key(slot: AvailabilitySlot) -> tuple:
    start = slot.start or datetime.max.replace(tzinfo=config.TZ)
    end = slot.end or datetime.min.replace(tzinfo=config.TZ)
    end_seconds = end.toordinal() * 86400 + end.hour * 3600 + end.minute * 60 + end.second
    return (_slot_scope(slot), start, -end_seconds, -_slot_nature_priority(slot), slot.page_id)


def _slot_merge_key(slot: AvailabilitySlot) -> tuple | None:
    if not slot.start or not slot.end:
        return None
    return (_slot_scope(slot), _slot_nature(slot), slot.start.date())


def _slots_overlap(left: AvailabilitySlot, right: AvailabilitySlot) -> bool:
    if not left.start or not left.end or not right.start or not right.end:
        return False
    return left.start <= right.end and right.start <= left.end


def _can_replace_slot(container: AvailabilitySlot, contained: AvailabilitySlot) -> bool:
    if not container.start or not container.end or not contained.start or not contained.end:
        return False
    if _slot_scope(container) != _slot_scope(contained):
        return False
    if container.start > contained.start or container.end < contained.end:
        return False
    if container.start == contained.start and container.end == contained.end:
        return True
    return _slot_nature_priority(container) >= _slot_nature_priority(contained)


def compact_availability_slots(slots: list[AvailabilitySlot]) -> AvailabilitySlotCompaction:
    """Remove exact duplicates and redundant contained windows from a slot list."""
    visible: list[AvailabilitySlot] = []
    redundant: list[AvailabilitySlot] = []
    for slot in sorted(slots, key=_slot_compaction_sort_key):
        if not slot.start or not slot.end:
            visible.append(slot)
            continue
        replaced_existing: list[AvailabilitySlot] = []
        is_redundant = False
        for kept in visible:
            if _can_replace_slot(kept, slot):
                redundant.append(slot)
                is_redundant = True
                break
            if _can_replace_slot(slot, kept):
                replaced_existing.append(kept)
        if is_redundant:
            continue
        for replaced in replaced_existing:
            visible.remove(replaced)
            redundant.append(replaced)
        visible.append(slot)
    visible, merged_redundant, updates = _merge_overlapping_same_nature_slots(visible)
    redundant.extend(merged_redundant)
    return AvailabilitySlotCompaction(
        visible=sorted(visible, key=_slot_compaction_sort_key),
        redundant=sorted(redundant, key=_slot_compaction_sort_key),
        updates=updates,
    )


def _merge_overlapping_same_nature_slots(
    slots: list[AvailabilitySlot],
) -> tuple[list[AvailabilitySlot], list[AvailabilitySlot], list[AvailabilitySlotWindowUpdate]]:
    sorted_slots = sorted(slots, key=_slot_compaction_sort_key)
    visible: list[AvailabilitySlot] = []
    redundant: list[AvailabilitySlot] = []
    updates: list[AvailabilitySlotWindowUpdate] = []
    while sorted_slots:
        base = sorted_slots.pop(0)
        merge_key = _slot_merge_key(base)
        if merge_key is None:
            visible.append(base)
            continue
        group = [base]
        changed = True
        while changed:
            changed = False
            merged_start = min(slot.start for slot in group if slot.start)
            merged_end = max(slot.end for slot in group if slot.end)
            remaining: list[AvailabilitySlot] = []
            merged_window = replace(base, start=merged_start, end=merged_end)
            for candidate in sorted_slots:
                if _slot_merge_key(candidate) == merge_key and _slots_overlap(merged_window, candidate):
                    group.append(candidate)
                    changed = True
                else:
                    remaining.append(candidate)
            sorted_slots = remaining
        keeper = sorted(group, key=_slot_compaction_sort_key)[0]
        merged_start = min(slot.start for slot in group if slot.start)
        merged_end = max(slot.end for slot in group if slot.end)
        merged_keeper = replace(keeper, start=merged_start, end=merged_end)
        visible.append(merged_keeper)
        redundant.extend(slot for slot in group if slot.page_id != keeper.page_id)
        if keeper.start != merged_start or keeper.end != merged_end:
            updates.append(AvailabilitySlotWindowUpdate(keeper.page_id, merged_start, merged_end))
    return visible, redundant, updates


def find_duplicate_availability_slot(
    slots: list[AvailabilitySlot],
    artist_page_id: str,
    start: datetime,
    end: datetime,
) -> AvailabilitySlot | None:
    """Find an existing active slot for the same artist and exact time window."""
    for slot in slots:
        if artist_page_id not in slot.artist_page_ids:
            continue
        if slot.start == start and slot.end == end:
            return slot
    return None


def _build_availability_slot_props(
    artist: Artist,
    start: datetime,
    end: datetime,
    is_late: bool,
    note: str = "",
) -> dict:
    name = f"{artist.name}｜{start.strftime('%m/%d %H:%M')}-{end.strftime('%H:%M')}"
    props = {
        "可用時段名稱": _title(name),
        "填寫藝人": _relation([artist.page_id]),
        "填寫人名稱": _rich_text(artist.name),
        "身份": _select("藝人"),
        "來源": _select("Discord"),
        "可用開始時間": _date(start),
        "可用結束時間": _date(end),
        "提交時間": _date(datetime.now(config.TZ)),
        "是否逾期提交": _checkbox(is_late),
    }
    if note:
        props["備註"] = _rich_text(note)
    return props


async def create_availability_slot(
    artist: Artist,
    start: datetime,
    end: datetime,
    is_late: bool,
    note: str = "",
) -> AvailabilitySlot:
    props = _build_availability_slot_props(artist, start, end, is_late, note)
    page = await notion_api.create_page(config.DS_AVAILABILITY_SLOTS, props)
    return _to_slot(page)


async def create_availability_slot_if_absent(
    artist: Artist,
    start: datetime,
    end: datetime,
    is_late: bool,
    note: str = "",
    existing_slots: list[AvailabilitySlot] | None = None,
) -> tuple[AvailabilitySlot, bool]:
    """Create a slot unless an identical active slot already exists.

    Returns (slot, created). When created is False, slot is the existing duplicate.
    """
    slots = existing_slots if existing_slots is not None else await get_slots_for_artist(artist.page_id)
    duplicate = find_duplicate_availability_slot(
        slots,
        artist_page_id=artist.page_id,
        start=start,
        end=end,
    )
    if duplicate is not None:
        return duplicate, False
    created = await create_availability_slot(artist, start, end, is_late, note)
    slots.append(created)
    return created, True


def availability_slot_month(slot: AvailabilitySlot) -> str | None:
    """Return the collection month for a pool slot.

    New monthly collection slots write `收集月份：YYYY-MM` into notes. Legacy slots
    do not have that marker, so they fall back to the slot start month.
    """
    explicit_month = _note_field(slot.note, "收集月份")
    if explicit_month:
        return time_collection.normalize_month(explicit_month)
    if slot.start:
        return slot.start.strftime("%Y-%m")
    return None


def is_monthly_pool_slot(slot: AvailabilitySlot, month: str) -> bool:
    normalized_month = time_collection.normalize_month(month)
    if normalized_month is None:
        return False
    if not slot.start or not slot.end or slot.end <= slot.start:
        return False
    return availability_slot_month(slot) == normalized_month


def candidate_start_times(
    start: datetime,
    end: datetime,
    duration_minutes: int,
    step_minutes: int = 30,
) -> list[datetime]:
    """Return valid start times inside a candidate window, stepping by 30 minutes."""
    if duration_minutes <= 0 or step_minutes <= 0 or end <= start:
        return []
    latest_start = end - timedelta(minutes=duration_minutes)
    starts: list[datetime] = []
    current = start
    while current <= latest_start:
        starts.append(current)
        current += timedelta(minutes=step_minutes)
    return starts


def format_duration_hours(duration_minutes: int) -> str:
    hours = duration_minutes / 60
    if hours.is_integer():
        return f"{int(hours)} 小時"
    text = f"{hours:.2f}".rstrip("0").rstrip(".")
    return f"{text} 小時"


def match_monthly_pool_windows(
    *,
    slots: list[AvailabilitySlot],
    artist_page_ids: list[str],
    month: str,
    duration_minutes: int,
    busy_by_artist_page_id: dict[str, list[BusyInterval]] | None = None,
) -> MonthlyPoolMatchResult:
    """Build common availability windows from monthly pool slots.

    Each selected artist's slots are split by formal busy intervals before the
    all-person intersection is calculated.
    """
    normalized_month = time_collection.normalize_month(month)
    if normalized_month is None:
        raise ValueError(f"Invalid month: {month}")

    busy_by_artist_page_id = busy_by_artist_page_id or {}
    participants: dict[str, list[overlap.Interval]] = {
        artist_page_id: [] for artist_page_id in artist_page_ids
    }
    for slot in slots:
        if not is_monthly_pool_slot(slot, normalized_month):
            continue
        for artist_page_id in slot.artist_page_ids:
            if artist_page_id not in participants:
                continue
            split_windows = split_availability_by_busy_intervals(
                slot.start,
                slot.end,
                busy_by_artist_page_id.get(artist_page_id, []),
            )
            participants[artist_page_id].extend(split_windows)

    participants = {
        artist_page_id: overlap.merge_intervals(intervals)
        for artist_page_id, intervals in participants.items()
    }
    missing_artist_page_ids = [
        artist_page_id for artist_page_id, intervals in participants.items()
        if not intervals
    ]
    windows = (
        [] if missing_artist_page_ids
        else overlap.find_common_windows(participants, duration_minutes)
    )
    return MonthlyPoolMatchResult(
        participants=participants,
        windows=windows,
        missing_artist_page_ids=missing_artist_page_ids,
    )


def monthly_pool_progress_from_slots(
    slots: list[AvailabilitySlot],
    artist_page_ids: list[str],
    month: str,
) -> MonthlyPoolProgress:
    expected_ids = list(dict.fromkeys(artist_page_ids))
    filled_ids: set[str] = set()
    for slot in slots:
        if not is_monthly_pool_slot(slot, month):
            continue
        for artist_page_id in slot.artist_page_ids:
            if artist_page_id in expected_ids:
                filled_ids.add(artist_page_id)
    filled = [artist_page_id for artist_page_id in expected_ids if artist_page_id in filled_ids]
    missing = [artist_page_id for artist_page_id in expected_ids if artist_page_id not in filled_ids]
    return MonthlyPoolProgress(filled_artist_page_ids=filled, missing_artist_page_ids=missing)


async def get_monthly_pool_progress(
    month: str,
    artist_page_ids: list[str],
) -> MonthlyPoolProgress:
    slots = await get_monthly_pool_slots_for_artists(artist_page_ids)
    return monthly_pool_progress_from_slots(slots, artist_page_ids, month)


def _future_date_filter(property_name: str) -> dict:
    """Notion 端粗篩：只撈「日期 >= 今天」的頁面（天級門檻）。

    精細的「end > now」過濾仍在 Python 端做；這層只是避免把幾個月的
    歷史時段整批撈回來（時間池會隨月份無限累積，全撈會越來越慢）。
    注意：該日期欄位為空的頁面會被 Notion 過濾掉——現有呼叫端本來就
    只處理有結束時間的時段，語意不變。
    """
    today = datetime.now(config.TZ).date().isoformat()
    return {"property": property_name, "date": {"on_or_after": today}}


async def get_slots_for_artist(
    artist_page_id: str, future_only: bool = True
) -> list[AvailabilitySlot]:
    filter_: dict = {"property": "填寫藝人", "relation": {"contains": artist_page_id}}
    if future_only:
        filter_ = {"and": [filter_, _future_date_filter("可用結束時間")]}
    pages = await notion_api.query_data_source(config.DS_AVAILABILITY_SLOTS, filter_=filter_)
    return [_to_slot(p) for p in pages]


async def get_monthly_pool_slots_for_artists(
    artist_page_ids: list[str],
    future_only: bool = True,
) -> list[AvailabilitySlot]:
    """Fetch pool candidate slots for selected artists, deduping shared pages."""
    slots_by_id: dict[str, AvailabilitySlot] = {}
    for artist_page_id in artist_page_ids:
        for slot in await get_slots_for_artist(artist_page_id, future_only=future_only):
            slots_by_id[slot.page_id] = slot
    return list(slots_by_id.values())


async def get_all_availability_slots(future_only: bool = True) -> list[AvailabilitySlot]:
    filter_ = _future_date_filter("可用結束時間") if future_only else None
    pages = await notion_api.query_data_source(config.DS_AVAILABILITY_SLOTS, filter_=filter_)
    return [_to_slot(p) for p in pages]


async def archive_slot(page_id: str) -> None:
    try:
        await notion_api.update_page(page_id, archived=True)
    except notion_api.NotionAPIError as e:
        if e.status_code == 400 and "already archived" in str(e):
            return
        if e.status_code == 400 and "is archived" in str(e):
            return
        raise


async def update_availability_slot_window(page_id: str, start: datetime, end: datetime) -> None:
    await notion_api.update_page(page_id, {
        "可用開始時間": _date(start),
        "可用結束時間": _date(end),
    })


async def apply_availability_slot_compaction(
    slots: list[AvailabilitySlot],
) -> AvailabilitySlotCompaction:
    compaction = compact_availability_slots(slots)
    for update in compaction.updates:
        await update_availability_slot_window(update.page_id, update.start, update.end)
    for slot in compaction.redundant:
        await archive_slot(slot.page_id)
    return compaction
