"""P0-3 作業提交：由 /我的任務 進入 Drive 提交與審核流程。"""
import json
import logging
import re
import asyncio
from functools import cached_property
from weakref import WeakValueDictionary
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from cogs import channel_guard, ui_text
from services.permissions import has_admin_access
from services import (
    audit, drive_api, drive_archive, notification_log, ops_notice, repositories, ritsu_memory, ritsu_voice,
    task_notifications,
)
from services.notion_api import NotionAPIError

logger = logging.getLogger(__name__)

LINK_PREFIXES = ("http://", "https://")
FREE_DISCORD_UPLOAD_MB = 10
MAX_UPLOAD_MB = FREE_DISCORD_UPLOAD_MB  # 標準流程假設藝人使用 Discord 免費方案
def _file_upload_wait_minutes() -> int:
    """Drive 上傳等待時間；租戶可用 FILE_UPLOAD_WAIT_MINUTES 調整。"""
    return config.get_tenant().file_upload_wait_minutes


# 向後相容別名：既有測試與文案沿用這個名稱讀當前租戶設定
FILE_UPLOAD_WAIT_MINUTES = _file_upload_wait_minutes()
REVIEW_RESULTS = ("通過", "需修改", "退回")
REVIEW_FEEDBACK_MAX_FILES = 10  # Discord 視窗傳檔的上限
FILENAME_COMPONENT_LIMIT = 60
ORIGINAL_FILENAME_LIMIT = 120
_UNSAFE_FILENAME_CHARS = re.compile(r'[\\/:*?"<>\|\r\n\t]+')
_WHITESPACE_CHARS = re.compile(r"\s+")


async def notify_submission_reviewers(
    client: discord.Client, task: repositories.TaskItem, message: str,
) -> None:
    """新提交待審核的通知對象（M4-15）：`審核人員` 有填就私訊那些人，沒填才退回控方頻道。

    不是「兩邊都發」——跟 cogs/reminders.py 的待審核催辦（_check_review_reminders）不同，
    那支會同時通知指定審核人員與控方頻道；這支是單純 fallback，有人接手就不吵控方頻道。
    不寫死人名，符合多租戶平展化原則；`審核人員` 填了人但那個人缺 Discord ID，
    視同沒有可通知對象，一樣退回控方頻道，不會讓提交默默沒人知道。
    """
    message = f"{message}\n\n{task_notifications.REVIEW_HOW_TO}"
    reviewers = await repositories.get_people_by_ids(task.reviewer_page_ids)
    notifiable = [r for r in reviewers if r.discord_user_id]
    if not notifiable:
        from cogs.ops_actions import ops_action_view

        # 頻道裡的版本是「要處理」：沒有審核人，要有人認領（M3-25）
        lines = message.splitlines()
        title = lines[0].replace("**", "").replace("📥 ", "").strip() if lines else "新提交待審核"
        body = "\n".join(lines[1:])
        await channel_guard.try_send(
            channel_guard.ops_channel(client),
            content=ops_notice.action_title(f"{title}（沒有指定審核人）") + ("\n" + body if body else ""),
            view=ops_action_view(),
        )
        return
    for reviewer in notifiable:
        try:
            user = await client.fetch_user(int(reviewer.discord_user_id))
            await user.send(message)
        except Exception:
            logger.exception("審核人員通知失敗：%s", reviewer.name)


def co_reviewer_notice(
    submission: repositories.SubmissionItem, result: str, reviewer_name: str, feedback: str = "",
    *, via_notion: bool = False,
) -> str:
    """多位審核人時，一人審完通知其他人（李葳 2026-12-21 回覆 B 表 08）：讓其他人知道這筆不用再審。

    在 Notion 審的話系統不知道是誰按的（審核者欄位常是空的），所以發給全部審核人、用中性的說法，
    審的人自己收到就當確認。
    """
    if via_notion:
        who = f"（審核者：{reviewer_name}）" if reviewer_name else ""
        head = f"📝 **這筆交件已經在 Notion 審完了{who}，不用再審。**"
    else:
        head = f"📝 **{reviewer_name or '另一位審核人'}已經審完這筆交件，你不用再審了。**"
    lines = [head, review_target_lines(submission, result)]
    if feedback:
        lines.append(f"回饋：{_clip(feedback, 280)}")
    return "\n".join(lines)


def other_reviewers(reviewers: list, actor_discord_id: int | str | None) -> list:
    """同一筆任務的其他審核人：有 Discord ID、不是剛審完的人（不知道是誰就全部），同一人只算一次。"""
    seen, out = ({str(actor_discord_id)} if actor_discord_id else set()), []
    for reviewer in reviewers:
        uid = str(getattr(reviewer, "discord_user_id", "") or "").strip()
        if uid and uid not in seen:
            seen.add(uid)
            out.append(reviewer)
    return out


# 已建好但還沒交出去的 Drive 版本資料夾：{discord_user_id: {task_page_id: {...}}}。
# 上傳入口是 ephemeral 訊息，藝人離開 Discord 去上傳、回來就不見了，只能重新進入；
# 重新進入同一筆任務要回到同一個 ver 資料夾，否則已上傳的檔案會被晾在舊夾、新夾驗證不到。
# 存檔而不是只放記憶體，bot 重啟後一樣找得回來。
DRIVE_UPLOAD_STATE_PATH = Path(".state/pending_drive_uploads.json")


def load_drive_upload_state(path: Path | None = None) -> dict:
    try:
        raw = json.loads((path or DRIVE_UPLOAD_STATE_PATH).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, TypeError, ValueError):
        return {}


def save_drive_upload_state(state: dict, path: Path | None = None) -> None:
    path = path or DRIVE_UPLOAD_STATE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


UNSUBMITTED_FOLDER_KEEP_DAYS = 30


def reusable_drive_upload(
    state: dict, user_id: int, task_page_id: str, now: datetime,
) -> dict | None:
    """同一人、同一任務、還沒交成功 → 回傳上次的資料夾（created_at 沿用，才驗證得到先前上傳的檔）。

    2026-11-10 起不再看 3 小時的入口期限：藝人上傳 1.5GB 影片、驗證失敗後入口過期，
    再進來會開新的 ver，檔案全留在舊夾。現在只要還沒交成功（交成功會 forget），
    30 天內都回到同一個資料夾。
    """
    tasks_by_id = state.get(str(user_id))
    entry = tasks_by_id.get(task_page_id) if isinstance(tasks_by_id, dict) else None
    if not isinstance(entry, dict) or not entry.get("folder_url") or not entry.get("folder_base_id"):
        return None
    try:
        created_at = datetime.fromisoformat(entry["created_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if now > created_at + timedelta(days=UNSUBMITTED_FOLDER_KEEP_DAYS):
        return None
    return {
        "created_at": created_at,
        "folder_base_id": entry["folder_base_id"],
        "folder_path": list(entry.get("folder_path") or []),
        "folder_url": entry["folder_url"],
        "previous_url": entry.get("previous_url", ""),
    }


def remember_drive_upload(
    state: dict, user_id: int, task_page_id: str, pending: "PendingFileSubmission", now: datetime,
) -> dict:
    """記下這次的資料夾，順手清掉已過期的紀錄。"""
    cleaned: dict = {}
    for uid, tasks_by_id in state.items():
        if not isinstance(tasks_by_id, dict):
            continue
        kept = {
            tid: entry for tid, entry in tasks_by_id.items()
            if isinstance(entry, dict) and _entry_not_expired(entry, now)
        }
        if kept:
            cleaned[uid] = kept
    cleaned.setdefault(str(user_id), {})[task_page_id] = {
        "created_at": pending.created_at.isoformat(),
        "expires_at": pending.expires_at.isoformat(),
        "folder_base_id": pending.folder_base_id,
        "folder_path": pending.folder_path,
        "folder_url": pending.folder_url,
        "previous_url": pending.task.latest_submission_url,
    }
    return cleaned


def forget_drive_upload(state: dict, user_id: int, task_page_id: str) -> dict:
    """提交成功後移除；下次再交同一任務才會開新的 ver。"""
    tasks_by_id = state.get(str(user_id))
    if isinstance(tasks_by_id, dict):
        tasks_by_id.pop(task_page_id, None)
        if not tasks_by_id:
            state.pop(str(user_id), None)
    return state


def _entry_not_expired(entry: dict, now: datetime) -> bool:
    """還沒交成功的資料夾留 30 天（跟 reusable_drive_upload 同一個期限）。"""
    try:
        created_at = datetime.fromisoformat(entry["created_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return now <= created_at + timedelta(days=UNSUBMITTED_FOLDER_KEEP_DAYS)


@dataclass
class PendingFileSubmission:
    task: repositories.TaskItem
    artist: repositories.Artist
    channel_id: int | None
    created_at: datetime
    expires_at: datetime
    folder_base_id: str = ""
    folder_path: list[str] = field(default_factory=list)
    folder_url: str = ""
    attachments: list[discord.Attachment] = field(default_factory=list)
    verifying: bool = False

    def is_expired(self, now: datetime) -> bool:
        return now > self.expires_at


@dataclass
class ReviewFeedbackUpload:
    """審核人在視窗裡選好、準備歸檔的批改檔。"""
    submission: repositories.SubmissionItem
    result: str
    feedback: str
    reviewer: str
    attachments: list[discord.Attachment] = field(default_factory=list)


NO_TASK_REASON = "找不到關聯任務"


def review_feedback_no_target_message(skipped: list[str]) -> str:
    """附批改檔卻沒有資料夾可放時的錯誤訊息：講出真正原因，不要一律叫人去查 Drive 設定（M4-20）。"""
    if NO_TASK_REASON in skipped:
        return "❌ 這筆提交的任務已經被刪除，找不到資料夾放批改檔。審核結果已存好，批改檔請另外傳給藝人。"
    if skipped:
        return (
            f"❌ 找不到可以放批改檔的 Drive 資料夾（{'、'.join(skipped)}）。"
            "請確認藝人的 Google Drive 資料夾有填，而且小律有權限。"
        )
    return "❌ Google Drive 目前沒有連上，批改檔存不進去。請通知工程端。"


@dataclass(frozen=True)
class ReviewFeedbackDriveTarget:
    artist_page_id: str
    artist_name: str
    folder_url: str
    base_folder_id: str
    path_segments: list[str]


def expired_pending_keys(pending_by_user: dict, now: datetime) -> list:
    """回傳已過期的 pending 項目 key；純函式，供背景清理與測試共用。

    使用者若中途放棄上傳（從沒再傳訊息），pending 項目原本只在
    「使用者下次傳訊息」時才被動清掉，長期運行下會累積無主的 dead entry。
    """
    return [key for key, value in pending_by_user.items() if value.is_expired(now)]


def disable_all_view_items(view) -> None:
    """完成一次性操作後停用整組元件，避免使用者再走互斥分支。"""
    for item in view.children:
        if hasattr(item, "disabled"):
            item.disabled = True


def parse_revision_days(value: str) -> int | None:
    """審核人設定修改期限：只接受 1～7 個完整天數。"""
    try:
        days = int(value.strip())
    except (AttributeError, TypeError, ValueError):
        return None
    return days if 1 <= days <= 7 else None


def is_valid_link(link_url: str) -> bool:
    return link_url.startswith(LINK_PREFIXES) and " " not in link_url


def direct_upload_size_error(size_bytes: int) -> str | None:
    """回傳檔案大小錯誤訊息；None 表示可走 Discord 直接上傳。

    對外 SOP 以免費 Discord 帳號為準：10MB 以上改走公司 Drive / 雲端連結。
    Nitro 可上傳更大檔，但不作為標準營運流程。
    """
    if size_bytes <= MAX_UPLOAD_MB * 1024 * 1024:
        return None
    return (
        f"❌ 檔案超過 {MAX_UPLOAD_MB}MB。標準流程假設藝人使用 Discord 免費方案，"
        "請改上傳到 Bot 已建立的指定 Google Drive 資料夾。"
    )


def file_upload_wait_label(minutes: int | None = None) -> str:
    minutes = _file_upload_wait_minutes() if minutes is None else minutes
    if minutes % 60 == 0:
        return f"{minutes // 60} 小時"
    return f"{minutes} 分鐘"


def review_task_status_for_result(result: str) -> str | None:
    if result == "通過":
        return "已完成"
    if result in ("需修改", "退回"):
        return "需修改"
    return None


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _safe_filename_part(value: str, *, fallback: str, limit: int = FILENAME_COMPONENT_LIMIT) -> str:
    text = _UNSAFE_FILENAME_CHARS.sub("_", value or "")
    text = _WHITESPACE_CHARS.sub(" ", text).strip(" ._")
    text = re.sub(r"_+", "_", text)
    text = text.replace("_.", ".")
    if not text:
        text = fallback
    return text[:limit].rstrip(" ._") or fallback


def _safe_original_filename(filename: str, *, limit: int = ORIGINAL_FILENAME_LIMIT) -> str:
    safe = _safe_filename_part(filename, fallback="file", limit=limit)
    if "." not in safe:
        return safe
    stem, ext = safe.rsplit(".", 1)
    if not stem or not ext:
        return safe[:limit].rstrip(" ._") or "file"
    suffix = f".{ext[:20]}"
    stem_limit = max(1, limit - len(suffix))
    return f"{stem[:stem_limit].rstrip(' ._') or 'file'}{suffix}"


def prefixed_submission_filename(
    *,
    artist_name: str,
    task_name: str,
    original_filename: str,
) -> str:
    """Drive 顯示檔名：藝人_任務_原檔名；Notion 另保留原始檔名。"""
    return "_".join(
        [
            _safe_filename_part(artist_name, fallback="artist"),
            _safe_filename_part(task_name, fallback="task"),
            _safe_original_filename(original_filename),
        ]
    )


def submission_folder_name(task_name: str, created_at: datetime, version: int = 1) -> str:
    """Compatibility helper; live Drive creation resolves the next version dynamically."""
    return f"{drive_archive.versioned_folder_prefix(task_name, created_at)}{version}"


async def _ensure_next_version_folder(
    *,
    base_folder_id: str,
    parent_path: list[str],
    item_name: str,
    created_at: datetime,
) -> tuple[dict, list[str]]:
    folder = await drive_api.ensure_next_version_folder(
        base_folder_id=base_folder_id,
        parent_path_segments=parent_path,
        name_prefix=drive_archive.versioned_folder_prefix(item_name, created_at),
    )
    folder_name = str(folder.get("name") or "")
    if not folder_name:
        raise RuntimeError("Drive version folder response is missing its name")
    return folder, [*parent_path, folder_name]


def prefixed_review_feedback_filename(
    *,
    submission_name: str,
    original_filename: str,
) -> str:
    return "_".join(
        [
            "老師回饋",
            _safe_filename_part(submission_name, fallback="submission"),
            _safe_original_filename(original_filename),
        ]
    )


def large_file_drive_instruction(
    *,
    task_name: str,
    folder_url: str | None,
    drive_setup_error: bool = False,
) -> str:
    lines: list[str] = []
    if folder_url:
        # M4-18 小律的口吻
        lines.append(f"📤 **「{task_name}」的資料夾準備好了！**")
        lines.append(f"把檔案上傳到這裡：{folder_url}")
        lines.append("傳好之後按「我已上傳到 Drive」，小律會去資料夾幫你確認。")
    elif drive_setup_error:
        lines.append("⚠️ 小律現在打不開公司的 Drive（授權失效或權限不足），請聯絡公司重新授權 Google Drive。")
    else:
        lines.append("⚠️ 小律這次沒辦法幫你準備資料夾，請聯絡公司檢查公司 Google Drive 設定。")
    return "\n".join(lines)


async def _resolve_submission_target(
    task: repositories.TaskItem,
    artist: repositories.Artist,
    now: datetime,
) -> tuple[tuple[str, list[str]] | None, str]:
    """只回傳精確的作業夾 ID，不靠同名路徑二次尋找，也不回退到藝人專區。"""
    if task.drive_folder_url:
        folder_id = drive_archive.extract_drive_folder_id(task.drive_folder_url)
        if not folder_id:
            return None, ""
        return (folder_id, []), task.drive_folder_url
    try:
        project_name = await repositories.task_project_name(task)
        zone_id = drive_archive.extract_drive_folder_id(artist.drive_folder_url)
        if not zone_id:
            root_id = config.get_tenant().drive_root_folder_id
            if not root_id or not drive_api.is_configured():
                return None, ""
            zone = await drive_api.ensure_folder_path(
                base_folder_id=root_id, path_segments=[artist.name.strip()],
            )
            zone_id = zone["id"]
        folder = await drive_api.ensure_folder_path(
            base_folder_id=zone_id,
            path_segments=drive_archive.archive_path_for_submission(task, now, project_name),
            task_key=task.page_id.replace("-", ""),
        )
        folder_id = folder["id"]
        folder_url = folder.get("webViewLink") or f"https://drive.google.com/drive/folders/{folder_id}"
    except Exception:
        logger.exception("建立作業 Drive 資料夾失敗：%s", task.page_id)
        return None, ""
    try:
        if len(task.artist_page_ids) == 1:
            await repositories.set_task_drive_folder(task.page_id, folder_url)
            task.drive_folder_url = folder_url
        else:
            await repositories.append_task_drive_folder_link(task.page_id, artist.name, folder_url)
    except Exception:
        logger.exception("回寫 Task Google Drive Folder 失敗：%s", task.page_id)
    return (folder_id, []), folder_url


async def prepare_submission_folder(
    task: repositories.TaskItem, artist: repositories.Artist, now: datetime,
) -> dict:
    """正常交件和散檔補登共用。只有交過才分版，僅開過入口不算。"""
    submitted = bool(task.latest_submission_url) or task.status in {"待審核", "需修改"}
    if not submitted:
        submitted = bool(await repositories.get_submissions_for_task(task.page_id))
    existing_folder = bool(task.drive_folder_url)  # 先記下：建新夾時 _resolve_submission_target 會回寫這個欄位
    target, url = await _resolve_submission_target(task, artist, now)
    if not target:
        raise RuntimeError("找不到作業資料夾")
    folder_id, _ = target
    if not submitted:
        if not existing_folder:
            return {"id": folder_id, "webViewLink": url}  # 剛用任務標記建立／找到的夾
        # 任務原本就有的夾（舊程式開入口時建的、營運填的）沒有任務標記：補上，散檔偵測才不會把首版當成散檔。
        # 補不上（權限不足等）就另開 ver.1，名稱本身會被散檔偵測跳過。
        try:
            await drive_api.tag_task_folder(folder_id, task.page_id.replace("-", ""))
            return {"id": folder_id, "webViewLink": url}
        except Exception:
            logger.warning("作業夾補任務標記失敗，首版改放 ver.1：%s", folder_id, exc_info=True)
            return await drive_api.ensure_folder_path(base_folder_id=folder_id, path_segments=["ver.1"])
    return await drive_api.ensure_next_version_folder(
        base_folder_id=folder_id, parent_path_segments=[], name_prefix="ver.",
    )



def drive_folder_submission_summary(files: list[dict]) -> tuple[str, str, float]:
    """整理 Drive 驗證到的檔案資訊：(檔名摘要, File ID 摘要, 總 MB)。"""
    names = [str(item.get("path") or item.get("name") or "未命名檔案") for item in files]
    ids = [str(item["id"]) for item in files if item.get("id")]
    total_bytes = sum(int(item.get("size") or 0) for item in files)
    return "、".join(names), "、".join(ids), round(total_bytes / 1048576, 2)


def review_feedback_drive_instruction(
    *,
    submission_name: str,
    targets: list[ReviewFeedbackDriveTarget],
    skipped_artists: list[str] | None = None,
) -> str:
    lines = [
        f"大批改檔請先上傳到 Google Drive，再用下方按鈕補到 **{submission_name}** 的審核回饋。",
    ]
    if targets:
        lines.append("指定老師回饋資料夾：")
        for target in targets[:5]:
            lines.append(f"- {target.artist_name}：{target.folder_url}")
        if len(targets) > 5:
            lines.append(f"- ...另 {len(targets) - 5} 個資料夾")
        lines.append("上傳完成後，按下方「貼 Drive 連結補回饋」。這則私訊會留著，晚點再按也可以。")
    else:
        lines.append("目前無法自動產生老師回饋資料夾，請先把檔案上傳到可分享的雲端，再按「貼 Drive 連結補回饋」。")
    if skipped_artists:
        lines.append("未產生資料夾：" + "、".join(skipped_artists))
    return "\n".join(lines)


def notion_page_url(page_id: str) -> str:
    """只給控方／老師用。藝人端一律不給 Notion 入口，見 services/notion_links。"""
    clean = (page_id or "").replace("-", "")
    return f"https://www.notion.so/{clean}" if clean else ""


def task_links_text(task_page_ids: list[str]) -> str:
    if not task_page_ids:
        return "無"
    links = []
    for idx, page_id in enumerate(task_page_ids[:5], start=1):
        links.append(f"[任務 {idx}]({notion_page_url(page_id)})")
    if len(task_page_ids) > 5:
        links.append(f"...另 {len(task_page_ids) - 5} 筆")
    return "、".join(links)


def submission_name_parts(name: str) -> tuple[str, str, str]:
    """提交名稱是「藝人｜任務｜時間」（_build_submission_props）：拆成（任務, 藝人, 時間）。"""
    parts = [part.strip() for part in (name or "").split("｜")]
    if len(parts) >= 3:
        return "｜".join(parts[1:-1]), parts[0], parts[-1]
    if len(parts) == 2:
        return parts[1], parts[0], ""
    return name or "未命名提交", "", ""


def review_target_lines(submission: repositories.SubmissionItem, result: str = "") -> str:
    """每則審核訊息開頭都用這段（M4-21）：一眼看出在審哪個任務、哪位藝人。"""
    task, artist, submitted_at = submission_name_parts(submission.name)
    lines = [f"任務：**{task}**"]
    if artist:
        lines.append(f"藝人：{artist}")
    if submitted_at:
        lines.append(f"交件時間：{submitted_at}")
    if result:
        lines.append(f"審核結果：{result}")
    return "\n".join(lines)


def review_submission_detail_text(submission: repositories.SubmissionItem) -> str:
    """審核前顯示提交內容摘要，讓老師不用先跳 Notion 才知道要審什麼。"""
    lines = [
        review_target_lines(submission),
        f"狀態：{submission.status or '待審核'}｜類型：{submission.submit_type or '提交'}",
    ]
    if submission.drive_url:
        lines.append(f"Drive：{submission.drive_url}")
    if submission.note:
        lines.append(f"文字摘要：{_clip(submission.note, 280)}")
    if submission.url:
        lines.append(f"Notion 提交頁：{submission.url}")
    lines.append(f"關聯任務：{task_links_text(submission.task_page_ids)}")
    lines.append("要重交選「需修改」；只有建議、不必重交時，選「通過」並填回饋。送出後可再附批改檔。")
    return "\n".join(lines)


def feedback_with_attachment_links(feedback: str, file_links: list[str]) -> str:
    lines = [feedback.strip()] if feedback.strip() else []
    if file_links:
        lines.append("批改檔：" + "、".join(file_links))
    return "\n".join(lines)


# 這裡原本有 submission_task_link()，會在審核結果 DM 附上藝人可點的 Notion 任務連結。
# 藝人端一律不給 Notion 入口（任務頁往上翻就是整個 Tasks），因此移除；
# DM 本身已經寫明任務名稱與回饋，要看細節請用 /我的任務。


def review_dm_text(
    submission: repositories.SubmissionItem,
    *,
    task_name: str,
    result: str,
    feedback: str = "",
    reviewer: str = "",
    name: str = "",
    ritsu_line: str = "",
    revision_deadline: datetime | None = None,
) -> str:
    """審核結果私訊（M4-18 小律的口吻）。ritsu_line 是小律依最近表現說的一句（AI 或範本句）。"""
    who = f"{name}，" if name else ""
    task = task_name or submission.name
    header = {
        "通過": f"🎉 **{who}「{task}」通過了！**",
        "需修改": f"🛠 **{who}「{task}」需修改，請修改後重交。**",
        "退回": f"↩️ **{who}「{task}」已退回，請重新交件。**",
    }.get(result, f"審核結果：{result}｜**{task}**")
    lines = [header]
    if ritsu_line:
        lines.append(ritsu_line)
    if feedback:
        lines.append(f"\n**回饋**\n{feedback}")
    if reviewer:
        lines.append(f"審核：{reviewer}")
    if result in ("需修改", "退回"):
        if revision_deadline:
            weekday = "一二三四五六日"[revision_deadline.weekday()]
            lines.append(f"修改期限：{revision_deadline.month}/{revision_deadline.day}（{weekday}）")
        lines.append("\n照回饋改好之後，到 `/我的任務` 按「提交任務」重新交就好，小律等你～")
    return "\n".join(lines)


def review_facts(result: str, submission: repositories.SubmissionItem, artist_page_id: str,
                 all_submissions: list[repositories.SubmissionItem], now: datetime) -> ritsu_voice.ReviewFacts:
    """給小律寫審核結果那一句用的數字：第幾次交、最近連續一次就過幾件、近 60 天通過／修改幾次。"""
    mine = [s for s in all_submissions if artist_page_id in s.artist_page_ids]
    tasks = set(submission.task_page_ids)
    attempt = max(1, sum(1 for s in mine if tasks & set(s.task_page_ids)))
    per_task: dict[str, int] = {}
    for s in mine:
        for tid in s.task_page_ids:
            per_task[tid] = per_task.get(tid, 0) + 1
    cutoff = now - timedelta(days=60)
    recent = [s for s in mine if s.created_at and s.created_at >= cutoff]
    streak = 1 if result == "通過" and attempt == 1 else 0
    if streak:
        reviewed = sorted((s for s in mine if s.page_id != submission.page_id and s.status in REVIEW_RESULTS),
                          key=lambda s: s.created_at or now, reverse=True)
        for s in reviewed:
            first_try = all(per_task.get(tid, 0) == 1 for tid in s.task_page_ids)
            if s.status != "通過" or not first_try:
                break
            streak += 1
    return ritsu_voice.ReviewFacts(
        result=result, attempt=attempt, pass_streak=streak,
        recent_passed=sum(1 for s in recent if s.status == "通過"),
        recent_fixed=sum(1 for s in recent if s.status in ("需修改", "退回")),
    )


def review_feedback_file_dm_text(
    submission: repositories.SubmissionItem,
    *,
    result: str,
    feedback: str,
    reviewer: str,
    file_links: list[str],
) -> str:
    file_text = "、".join(file_links) if file_links else "批改檔已補充"
    lines = [
        f"📎 老師補充了批改檔：**{submission.name}**",
        f"審核結果：{result}",
    ]
    if reviewer:
        lines.append(f"審核者：{reviewer}")
    if feedback:
        lines.append(f"回饋：{feedback}")
    lines.append(f"批改檔：{file_text}")
    return "\n".join(lines)


def submit_task_option_description(task: repositories.TaskItem, now: datetime) -> str:
    """Select option 描述：任務類型與期限。提交一律是上傳檔案到公司 Drive（M4-03）。"""
    prefix = "已交待審，可補交新版｜" if task.status == "待審核" else ""
    return f"{prefix}{task.task_type or '任務'}｜{ui_text.deadline_text(task, now)}"[:100]


def _teacher_requirement_text(task: repositories.TaskItem) -> str:
    description = _clip(task_notifications._artist_facing_description(task.description), 120)
    return f"\n  任務說明：{description}" if description else ""


def submit_task_intro_text(
    artist_name: str,
    tasks: list[repositories.TaskItem],
    now: datetime,
) -> str:
    """提交第一關文案：先讓藝人知道有哪些任務。"""
    lines = [
        f"📤 {artist_name} 可提交的任務（{len(tasks)}）：",
        "先選任務；選定後 Bot 會建立你的任務 Drive 資料夾，請把檔案上傳到那裡。",
        "",
    ]
    task_lines = [
        f"・{task.name}｜{submit_task_option_description(task, now)}"
        f"{_teacher_requirement_text(task)}"
        for task in tasks
    ]
    # 任務說明可能很長，固定筆數仍會超過 Discord 上限；改成看實際長度放得下幾筆，
    # 放不下的用下方選單查看（選單本來就列出全部可提交任務）。
    budget = ui_text.DISCORD_MESSAGE_LIMIT - len("\n".join(lines)) - 150
    shown, remaining = ui_text.fit_items(task_lines, budget)
    lines.extend(shown)
    if remaining:
        lines.append(f"...另 {remaining} 筆請用下方選單查看")
    return ui_text.trim_message("\n".join(lines))


class ReviewFeedbackDriveLinkModal(discord.ui.Modal):
    """檔案太大時，把 Drive 連結補到審核回饋（M4-21）。

    只帶提交 id、送出時才讀 Notion：這個入口在私訊裡會留很久，bot 重開過也要能用。
    """

    def __init__(self, submission_id: str):
        super().__init__(title="批改檔連結")
        self.submission_id = submission_id
        self.link_input = discord.ui.TextInput(
            label="Drive 批改檔或資料夾連結（必填）",
            placeholder="https://drive.google.com/...",
            required=True,
            max_length=500,
        )
        self.note_input = discord.ui.TextInput(
            label="補充回饋（選填）",
            style=discord.TextStyle.paragraph,
            placeholder="例如：批改檔已放在 Johnny 老師回饋資料夾",
            required=False,
            max_length=1000,
        )
        self.add_item(self.link_input)
        self.add_item(self.note_input)

    async def on_submit(self, interaction: discord.Interaction):
        link_url = (self.link_input.value or "").strip()
        note = (self.note_input.value or "").strip()
        if not is_valid_link(link_url):
            await interaction.response.send_message(
                "❌ 連結格式看起來不對（要以 http:// 或 https:// 開頭），請確認後重新提交。",
                ephemeral=True,
            )
            return
        original = interaction.message.content if interaction.message else ""
        await interaction.response.edit_message(
            content=f"{original}\n\n⏳ 正在補上連結並通知藝人…"[:2000], view=None,
        )
        finished, result_text = await interaction.client.get_cog("SubmissionsCog").add_review_feedback_link(
            self.submission_id, link_url, note, discord_user_id=interaction.user.id,
        )
        await interaction.edit_original_response(
            content=f"{original}\n\n{result_text}"[:2000],
            view=None if finished else review_drive_link_view(self.submission_id),
        )


async def record_folder_submission(
    client,
    task: repositories.TaskItem,
    artist: repositories.Artist,
    files: list[dict],
    folder_url: str,
    *,
    discord_user_id: int,
    submitted_at: datetime | None = None,
    note: str = "",
    audit_title: str = "提交任務（Drive 資料夾）",
    reviewer_title: str = "📥 **新提交待審核（Drive 資料夾）**",
) -> dict:
    """把一個 Drive 資料夾登記成交件：一般交件和小律補登（M4-23）都走這裡，Notion 寫的欄位才會一模一樣。

    Notion 寫入失敗會丟例外（呼叫端告訴藝人）；之後的 Audit、通知審核人失敗不影響交件。
    submitted_at：提交時間；補登時用藝人實際上傳的時間（Johnny 2026-11-11 定）。
    """
    names, file_ids, total_mb = drive_folder_submission_summary(files)
    file_links = "、".join(str(item["webViewLink"]) for item in files if item.get("webViewLink"))
    content = f"Drive 資料夾驗證完成，共 {len(files)} 個檔案：{names}"
    if note:
        content = f"{note}\n{content}"
    if file_links:
        content += f"\n檔案連結：{file_links}"
    submission_page = await repositories.create_submission(
        task,
        artist,
        submit_type="檔案",
        link_url=folder_url,
        content=content,
        drive_file_id=file_ids,
        original_filename=names,
        file_size_mb=total_mb,
        now=submitted_at,
    )
    submission_url = submission_page.get("url", "")
    await repositories.set_task_under_review(task.page_id, submission_url)
    await repositories.mark_previous_submissions_not_latest(task.page_id, keep_id=submission_page["id"])
    try:
        save_drive_upload_state(forget_drive_upload(load_drive_upload_state(), discord_user_id, task.page_id))
    except OSError:
        logger.exception("清除 Drive 上傳資料夾紀錄失敗")
    await audit.log_event(
        event_name=f"{audit_title}｜{artist.name}｜{task.name}",
        action_type="上傳",
        operator=artist.name,
        discord_user_id=str(discord_user_id),
        target_db="Submissions & File Index",
        target_url=submission_url,
        after=f"{len(files)} 個檔案｜{total_mb}MB｜{folder_url}",
    )
    await notify_submission_reviewers(
        client, task,
        f"{reviewer_title}\n"
        f"任務：{task.name}｜{artist.name}｜{len(files)} 個檔案（{total_mb}MB）\n"
        f"Drive：{folder_url}\nNotion：{submission_url}",
    )
    return {"url": submission_url, "names": names, "count": len(files), "total_mb": total_mb}


async def _archive_file_submission_batch(
    *,
    client: discord.Client,
    task: repositories.TaskItem,
    artist: repositories.Artist,
    attachments: list[discord.Attachment],
    discord_user_id: int,
    base_folder_id: str = "",
    folder_path: list[str] | None = None,
    folder_url: str = "",
) -> tuple[bool, str]:
    """多檔案提交核心：整批上傳到同一提交資料夾，再寫一筆 Notion。"""
    if not attachments:
        return False, "❌ 沒有收到檔案，請回到 `/我的任務` 重新進入提交流程。"
    for attachment in attachments:
        size_error = direct_upload_size_error(attachment.size)
        if size_error:
            return False, size_error
    now = datetime.now(config.get_tenant().tz)
    if not base_folder_id:
        try:
            folder = await prepare_submission_folder(task, artist, now)
            base_folder_id = folder["id"]
            folder_path = []
            folder_url = folder.get("webViewLink") or f"https://drive.google.com/drive/folders/{base_folder_id}"
        except Exception:
            logger.exception("建立提交資料夾失敗")
            return False, "❌ 無法建立提交資料夾，請稍後再試。"
    if folder_path is None:
        folder_path = [submission_folder_name(task.name, now)]
    if not folder_url:
        try:
            folder = await drive_api.ensure_folder_path(
                base_folder_id=base_folder_id,
                path_segments=folder_path,
            )
            folder_url = folder.get("webViewLink", "")
        except Exception:
            logger.exception("建立提交資料夾失敗")
            return False, "❌ 無法建立提交資料夾，請稍後再試或改用 Drive 連結提交。"

    uploaded_files: list[dict] = []
    try:
        for attachment in attachments:
            content = await attachment.read()
            drive_filename = prefixed_submission_filename(
                artist_name=artist.name,
                task_name=task.name,
                original_filename=attachment.filename,
            )
            uploaded = await drive_api.upload_submission_file(
                base_folder_id=base_folder_id,
                path_segments=folder_path,
                filename=drive_filename,
                content=content,
                mime_type=attachment.content_type or "",
            )
            uploaded_files.append({
                "drive_filename": drive_filename,
                "original_filename": attachment.filename,
                "size_mb": round(attachment.size / 1048576, 2),
                "resource": uploaded,
            })
    except Exception:
        logger.exception("Drive 上傳失敗")
        return False, (
            "❌ 檔案上傳 Google Drive 失敗（未寫入任何紀錄）。\n"
            "請稍後再試，或回到 `/我的任務` 重新提交。"
        )

    file_size_mb = round(sum(item["size_mb"] for item in uploaded_files), 2)
    file_names = "、".join(item["original_filename"] for item in uploaded_files)
    file_ids = "、".join(item["resource"].get("id", "") for item in uploaded_files if item["resource"].get("id"))
    file_summary = f"本次提交共 {len(uploaded_files)} 個檔案：{file_names}"
    try:
        submission_page = await repositories.create_submission(
            task, artist,
            submit_type="檔案",
            link_url=folder_url,
            content=file_summary,
            drive_file_id=file_ids,
            original_filename=file_names,
            file_size_mb=file_size_mb,
        )
        await repositories.set_task_under_review(
            task.page_id, submission_page.get("url", "")
        )
        replaced = await repositories.mark_previous_submissions_not_latest(task.page_id, keep_id=submission_page["id"])
    except Exception:
        logger.exception("檔案提交寫入 Notion 失敗")
        return False, f"⚠️ 檔案已上傳到 Drive（{folder_url}），但 Notion 紀錄寫入失敗，請聯絡營運補登。"

    folder_text = "／".join(folder_path)
    display_files = "、".join(item["drive_filename"] for item in uploaded_files)
    await audit.log_event(
        event_name=f"提交任務（檔案）｜{artist.name}｜{task.name}",
        action_type="上傳", operator=artist.name,
        discord_user_id=str(discord_user_id),
        target_db="Submissions & File Index",
        target_url=submission_page.get("url", ""),
        after=f"{display_files}｜{file_size_mb}MB｜{folder_text}"
              + (f"｜取代 {replaced} 筆舊版" if replaced else ""),
    )
    await notify_submission_reviewers(
        client, task,
        f"📥 **新提交待審核（檔案）**\n"
        f"任務：{task.name}｜{artist.name}｜{len(uploaded_files)} 個檔案（{file_size_mb}MB）\n"
        f"Drive：{folder_url}\nNotion：{submission_page.get('url', '')}",
    )
    resubmit_note = f"\n（之前交的 {replaced} 筆換成這次的，這筆是最新版）" if replaced else ""
    return True, (
        f"✅ **檔案收到了！「{task.name}」小律已經交給公司審核**\n"
        f"📁 {artist.name}專區／{folder_text}\n"
        f"檔案數：{len(uploaded_files)}｜{display_files}\n"
        f"審核結果出來，小律會馬上通知你。辛苦了！{resubmit_note}"
    )


async def _archive_file_submission(
    *,
    client: discord.Client,
    task: repositories.TaskItem,
    artist: repositories.Artist,
    attachment: discord.Attachment,
    discord_user_id: int,
) -> tuple[bool, str]:
    """單檔舊入口包裝；仍寫入新的提交資料夾。"""
    return await _archive_file_submission_batch(
        client=client,
        task=task,
        artist=artist,
        attachments=[attachment],
        discord_user_id=discord_user_id,
    )


async def _handle_file_submission(
    interaction: discord.Interaction,
    task: repositories.TaskItem,
    attachment: discord.Attachment,
):
    """Slash 附件 fallback：保留舊入口，但與同頻道附件共用核心提交流程。"""
    await interaction.response.defer(ephemeral=True, thinking=True)
    artist = await repositories.find_artist_by_discord_id(interaction.user.id)
    if artist is None:
        await interaction.followup.send(
            "❌ 找不到你的藝人資料，請聯絡管理者確認 Notion 上的 Discord User ID 設定。",
            ephemeral=True,
        )
        return
    _ok, message = await _archive_file_submission(
        client=interaction.client,
        task=task,
        artist=artist,
        attachment=attachment,
        discord_user_id=interaction.user.id,
    )
    await interaction.followup.send(message, ephemeral=True)


class TaskUploadButton(discord.ui.DynamicItem[discord.ui.Button], template=r"task_upload:(?P<task_id>[\w-]+)"):
    """M4-28：私訊只保留任務 ID，不把 Drive 連結或舊的交件權限放在按鈕上。"""

    def __init__(self, task_id: str):
        super().__init__(discord.ui.Button(
            label="交作業", emoji="📤", style=discord.ButtonStyle.primary, custom_id=f"task_upload:{task_id}",
        ))
        self.task_id = task_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["task_id"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("SubmissionsCog")
        if cog is None:
            await interaction.response.send_message("小律正在準備交件入口，請稍後再試。", ephemeral=True)
            return
        await cog.start_file_upload_wait(interaction, self.task_id, drive_only=True)

    @classmethod
    def add_if_open(cls, view: discord.ui.View, task: repositories.TaskItem | None) -> None:
        if task and task.discord_visible and repositories.is_task_submittable(task) and not repositories.hidden_from_task_flows(task):
            view.add_item(cls(task.page_id))


class SubmitTaskSelect(discord.ui.Select):
    def __init__(
        self,
        cog: "SubmissionsCog",
        tasks: list[repositories.TaskItem],
        now: datetime,
        attachment: discord.Attachment | None = None,
    ):
        self.cog = cog
        self.task_by_id = {t.page_id: t for t in tasks}
        self.tasks = tasks
        self.now = now
        self.attachment = attachment
        options = [
            discord.SelectOption(
                label=t.name[:100],
                value=t.page_id,
                description=submit_task_option_description(t, now),
            )
            for t in tasks[:25]
        ]
        super().__init__(placeholder="選擇要提交的任務…", options=options)

    async def callback(self, interaction: discord.Interaction):
        task = self.task_by_id[self.values[0]]
        if self.attachment is not None:
            await interaction.response.send_message(
                "此系統不接收 Discord 附件，請改上傳至指定 Google Drive 資料夾。",
                ephemeral=True,
            )
            return
        # 提交方式已全部停用（M4-03）：所有交件一律上傳到公司 Drive 的任務資料夾。
        await self.cog.start_file_upload_wait(interaction, task, drive_only=True)


class SubmitTaskView(discord.ui.View):
    def __init__(
        self,
        cog: "SubmissionsCog",
        tasks: list[repositories.TaskItem],
        now: datetime,
        attachment: discord.Attachment | None = None,
    ):
        super().__init__(timeout=600)
        self.cog = cog
        if tasks:
            self.add_item(SubmitTaskSelect(cog, tasks, now, attachment))

    @discord.ui.button(label="返回我的任務", style=discord.ButtonStyle.secondary, emoji="↩️")
    async def back_to_my_tasks(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.return_to_my_tasks(interaction)


class LargeFileSubmissionChoiceView(discord.ui.View):
    def __init__(
        self,
        cog: "SubmissionsCog",
        task: repositories.TaskItem,
        folder_url: str = "",
        target: tuple[str, list[str]] | None = None,
        owner_id: int | None = None,
        drive_only: bool = False,
    ):
        super().__init__(timeout=_file_upload_wait_minutes() * 60)
        self.cog = cog
        self.task = task
        self.folder_url = folder_url
        self.target = target
        self.owner_id = owner_id

    @discord.ui.button(label="我已上傳到 Drive", style=discord.ButtonStyle.success)
    async def verify_drive_upload(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.owner_id is not None and interaction.user.id != self.owner_id:
            await interaction.response.send_message("❌ 這個交件入口只有打開它的人能用喔。", ephemeral=True)
            return
        await self.cog.complete_drive_folder_submission(interaction, self.task.page_id, self.folder_url)

    @discord.ui.button(label="返回任務選擇", style=discord.ButtonStyle.secondary, emoji="↩️")
    async def back_to_tasks(self, interaction: discord.Interaction, _: discord.ui.Button):
        if self.owner_id is not None and interaction.user.id != self.owner_id:
            await interaction.response.send_message("❌ 這個交件入口只有打開它的人能用喔。", ephemeral=True)
            return
        await self.cog.return_to_submit_task_list(interaction, self.task.page_id, self.folder_url)

class ReviewFeedbackDriveLinkButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"review_drive_link:(?P<submission>[\w-]+)",
):
    """私訊裡的「貼 Drive 連結補回饋」（M4-21）：bot 重開後仍然按得動，狀態都在 Notion。"""

    def __init__(self, submission_id: str):
        super().__init__(discord.ui.Button(
            label="貼 Drive 連結補回饋",
            style=discord.ButtonStyle.primary,
            custom_id=f"review_drive_link:{submission_id}",
        ))
        self.label = "貼 Drive 連結補回饋"
        self.submission_id = submission_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["submission"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ReviewFeedbackDriveLinkModal(self.submission_id))


def review_drive_link_view(submission_id: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(ReviewFeedbackDriveLinkButton(submission_id))
    return view


class ReviewFeedbackUploadModal(discord.ui.Modal):
    """在視窗裡直接選批改檔（M4-21）：檔案和訊息都只有審核人看得到，不會出現在頻道。"""

    def __init__(
        self,
        cog: "SubmissionsCog",
        submission: repositories.SubmissionItem,
        *,
        result: str,
        feedback: str,
        reviewer: str,
    ):
        task, artist, _ = submission_name_parts(submission.name)
        super().__init__(title=f"附批改檔｜{task}"[:45])
        self.cog = cog
        self.submission = submission
        self.result = result
        self.feedback = feedback
        self.reviewer = reviewer
        self.files = discord.ui.FileUpload(required=True, min_values=1, max_values=REVIEW_FEEDBACK_MAX_FILES)
        self.add_item(discord.ui.Label(
            text=f"批改檔（每個 {MAX_UPLOAD_MB}MB 以下，最多 {REVIEW_FEEDBACK_MAX_FILES} 個）",
            description=f"藝人：{artist}｜審核結果：{result}"[:100] if artist else f"審核結果：{result}",
            component=self.files,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        attachments = list(self.files.values)
        for attachment in attachments:
            size_error = direct_upload_size_error(attachment.size)
            if size_error:
                await interaction.response.send_message(
                    f"`{attachment.filename}`：{size_error}\n請改按「檔案太大，用 Drive」。",
                    ephemeral=True,
                )
                return
        header = review_target_lines(self.submission, self.result)
        await interaction.response.edit_message(
            content=f"{header}\n\n⏳ 正在把 {len(attachments)} 個批改檔存到 Drive 並通知藝人…",
            view=None,
        )
        ok, result_text = await self.cog._archive_review_feedback_files(
            upload=ReviewFeedbackUpload(
                submission=self.submission,
                result=self.result,
                feedback=self.feedback,
                reviewer=self.reviewer,
                attachments=attachments,
            ),
            discord_user_id=interaction.user.id,
        )
        await interaction.edit_original_response(
            content=f"{header}\n\n{result_text}"[:2000],
            view=None if ok else PostReviewAttachmentView(
                self.cog,
                self.submission,
                result=self.result,
                feedback=self.feedback,
                reviewer=self.reviewer,
                reviewer_id=interaction.user.id,
            ),
        )


def review_option_label(submission: repositories.SubmissionItem) -> str:
    """審核清單任務名稱放最前面：同一位藝人好幾筆時，才分得出來（M4-21）。"""
    task, artist, _ = submission_name_parts(submission.name)
    return (f"{task}（{artist}）" if artist else task)[:100]


def review_option_description(submission: repositories.SubmissionItem) -> str:
    """藝人名字放第一個：標題太長時手機會把結尾的（藝人）截掉，共用作業又同名（M4-25）。"""
    _, artist, submitted_at = submission_name_parts(submission.name)
    parts = [
        artist,
        f"交件 {submitted_at}" if submitted_at else "",
        submission.submit_type or "提交",
        submission.status or "待審核",
    ]
    return "｜".join(part for part in parts if part)[:100]


class ReviewSubmissionSelect(discord.ui.Select):
    def __init__(self, cog: "SubmissionsCog", submissions: list[repositories.SubmissionItem]):
        self.cog = cog
        self.submissions = submissions
        self.submission_by_id = {submission.page_id: submission for submission in submissions}
        options = [
            discord.SelectOption(
                label=review_option_label(submission),
                value=submission.page_id,
                description=review_option_description(submission),
            )
            for submission in submissions[:25]
        ]
        super().__init__(placeholder="選擇要審核的提交…", options=options)

    async def callback(self, interaction: discord.Interaction):
        submission = self.submission_by_id[self.values[0]]
        await interaction.response.send_message(
            review_submission_detail_text(submission),
            view=ReviewActionView(
                self.cog, submission, interaction.user.id, self.submissions
            ),
            ephemeral=True,
        )


class ReviewSubmissionView(discord.ui.View):
    def __init__(self, cog: "SubmissionsCog", submissions: list[repositories.SubmissionItem]):
        super().__init__(timeout=600)
        self.add_item(ReviewSubmissionSelect(cog, submissions))

    @discord.ui.button(label="取消", style=discord.ButtonStyle.secondary, emoji="✖️")
    async def cancel(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.edit_message(content="已取消審核，提交資料未變更。", view=None)
        self.stop()


class ReviewActionView(discord.ui.View):
    def __init__(
        self,
        cog: "SubmissionsCog",
        submission: repositories.SubmissionItem,
        reviewer_id: int,
        submissions: list[repositories.SubmissionItem],
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.submission = submission
        self.reviewer_id = reviewer_id
        self.submissions = submissions

    async def _ensure_reviewer(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.reviewer_id:
            return True
        await interaction.response.send_message("❌ 這個審核按鈕只給原本操作的人使用。", ephemeral=True)
        return False

    @discord.ui.button(label="通過", style=discord.ButtonStyle.success)
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._ensure_reviewer(interaction):
            await interaction.response.send_modal(SubmissionReviewModal(self.cog, self.submission, "通過"))

    @discord.ui.button(label="需修改", style=discord.ButtonStyle.primary)
    async def needs_fix(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._ensure_reviewer(interaction):
            await interaction.response.send_modal(SubmissionReviewModal(self.cog, self.submission, "需修改"))

    # 「退回」按鈕 2026-12-28 拿掉（李葳回饋【15】）：它跟「需修改」做的事一樣，留兩個只會讓人猶豫。
    # Notion 的「退回」選項保留給舊紀錄；在 Notion 手動選退回，系統仍照需修改處理（REVIEW_RESULTS）。

    @discord.ui.button(label="返回審核清單", style=discord.ButtonStyle.secondary, emoji="↩️")
    async def back_to_review_list(self, interaction: discord.Interaction, _: discord.ui.Button):
        if not await self._ensure_reviewer(interaction):
            return
        await interaction.response.edit_message(
            content=f"📮 待審核提交（{len(self.submissions)} 筆，最多顯示 25 筆）：",
            view=ReviewSubmissionView(self.cog, self.submissions),
        )


class PostReviewAttachmentView(discord.ui.View):
    def __init__(
        self,
        cog: "SubmissionsCog",
        submission: repositories.SubmissionItem,
        *,
        result: str,
        feedback: str,
        reviewer: str,
        reviewer_id: int,
    ):
        super().__init__(timeout=_file_upload_wait_minutes() * 60)
        self.cog = cog
        self.submission = submission
        self.result = result
        self.feedback = feedback
        self.reviewer = reviewer
        self.reviewer_id = reviewer_id

    async def _ensure_reviewer(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.reviewer_id:
            return True
        await interaction.response.send_message("❌ 這個按鈕只給原本審核的人使用。", ephemeral=True)
        return False

    @discord.ui.button(label="附批改檔", style=discord.ButtonStyle.primary)
    async def attach_feedback_file(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._ensure_reviewer(interaction):
            return
        await interaction.response.send_modal(
            ReviewFeedbackUploadModal(
                self.cog,
                self.submission,
                result=self.result,
                feedback=self.feedback,
                reviewer=self.reviewer,
            )
        )

    @discord.ui.button(label="檔案太大，用 Drive", style=discord.ButtonStyle.secondary)
    async def use_drive(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._ensure_reviewer(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.start_review_drive_feedback(interaction, self.submission, self.result)

    @discord.ui.button(label="不需補批改檔", style=discord.ButtonStyle.success)
    async def no_feedback_file(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._ensure_reviewer(interaction):
            return
        self.stop()
        await interaction.response.edit_message(
            content="✅ 已確認不需補批改檔。審核流程完成。",
            view=None,
        )


class SubmissionReviewModal(discord.ui.Modal):
    def __init__(self, cog: "SubmissionsCog", submission: repositories.SubmissionItem, result: str):
        super().__init__(title=f"審核｜{result}"[:45])
        self.cog = cog
        self.submission = submission
        self.result = result
        self.feedback_input = discord.ui.TextInput(
            label="給藝人的回饋（選填）",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=1500,
            placeholder="例如：這次節奏很穩；或請重修副歌音準。",
        )
        self.add_item(self.feedback_input)
        self.revision_days_input: discord.ui.TextInput | None = None
        if result in ("需修改", "退回"):
            self.revision_days_input = discord.ui.TextInput(
                label="修改期限（天數，1～7）",
                required=True,
                max_length=1,
                placeholder="例如：2",
            )
            self.add_item(self.revision_days_input)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        revision_days = None
        if self.revision_days_input is not None:
            revision_days = parse_revision_days(self.revision_days_input.value)
            if revision_days is None:
                await interaction.followup.send(
                    "❌ 修改期限只能填 1～7 的整數天數，請重新操作審核。",
                    ephemeral=True,
                )
                return
        await self.cog.complete_discord_review(
            interaction,
            self.submission,
            self.result,
            (self.feedback_input.value or "").strip(),
            revision_days=revision_days,
        )


class SubmissionsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.pending_file_submissions: dict[int, PendingFileSubmission] = {}
        self._opening_upload: set[int] = set()
        self._review_notified: set[str] = set()
        self._reviewing: set[str] = set()
        self.review_poll_loop.start()

    def cog_unload(self):
        self.review_poll_loop.cancel()

    async def edit_submit_task_list(self, interaction: discord.Interaction) -> None:
        """在 /我的任務 的原訊息中開啟可提交任務清單。"""
        try:
            artist = await repositories.find_artist_by_discord_id(interaction.user.id)
        except Exception:
            logger.exception("開啟提交清單時讀取藝人失敗")
            await interaction.edit_original_response(
                content="❌ 讀取藝人資料失敗，請稍後再試。",
                view=None,
            )
            return
        if artist is None:
            await interaction.edit_original_response(
                content="❌ 找不到你的藝人資料，請聯絡管理者確認 Notion 上的 Discord User ID 設定。",
                view=None,
            )
            return
        try:
            tasks = await repositories.get_discord_tasks_for_artist(artist.page_id)
        except Exception:
            logger.exception("讀取可提交任務失敗")
            await interaction.edit_original_response(
                content="❌ 讀取任務失敗，請稍後再試。",
                view=None,
            )
            return
        submittable = [task for task in tasks if repositories.is_task_submittable(task)]
        if not submittable:
            await interaction.edit_original_response(
                content=(
                    "目前沒有開放提交的任務。\n"
                    "（任務需已開放交件且尚未結案，待審核期間可補交新版。）"
                ),
                view=SubmitTaskView(self, [], datetime.now(config.get_tenant().tz)),
            )
            return
        now = datetime.now(config.get_tenant().tz)
        submittable.sort(
            key=lambda task: (
                repositories.task_action_deadline(task)[0] is None,
                repositories.task_action_deadline(task)[0] or now,
            )
        )
        await interaction.edit_original_response(
            content=submit_task_intro_text(artist.name, submittable, now),
            view=SubmitTaskView(self, submittable, now),
        )

    async def return_to_my_tasks(self, interaction: discord.Interaction) -> None:
        tasks_cog = self.bot.get_cog("TasksCog")
        if tasks_cog is None:
            await interaction.response.edit_message(
                content="❌ 任務總覽尚未初始化，請稍後再試。",
                view=None,
            )
            return
        await tasks_cog.return_to_my_tasks(interaction)

    async def start_file_upload_wait(
        self,
        interaction: discord.Interaction,
        task: repositories.TaskItem | str,
        *,
        drive_only: bool = False,
    ) -> None:
        """清單和通知按鈕共用入口。先確認現在仍可交，並擋同一人連點重開資料夾。"""
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = interaction.user.id
        pending = self.pending_file_submissions.get(uid)
        if uid in self._opening_upload or (pending and pending.verifying):
            await interaction.followup.send("小律正在處理上一筆交件，請稍候。", ephemeral=True)
            return
        self._opening_upload.add(uid)
        try:
            await self._open_upload(interaction, task if isinstance(task, str) else task.page_id, drive_only)
        except Exception:
            logger.exception("開啟交件入口失敗")
            await interaction.followup.send("目前無法開啟交件入口，請稍後再試。", ephemeral=True)
        finally:
            self._opening_upload.discard(uid)

    async def _open_upload(self, interaction: discord.Interaction, task_id: str, drive_only: bool) -> None:
        artist = await repositories.find_artist_by_discord_id(interaction.user.id)
        if artist is None:
            await interaction.followup.send(
                "❌ 找不到你的藝人資料，請聯絡公司確認 Discord 帳號。",
                ephemeral=True,
            )
            return
        task = await repositories.resolve_split_task(await repositories.get_task_brief(task_id), artist.page_id)
        if not task or not task.discord_visible or artist.page_id not in task.artist_page_ids:
            await interaction.followup.send("這筆作業目前不在你的清單裡，請用 `/我的任務` 確認。", ephemeral=True)
            return
        if not repositories.is_task_submittable(task):
            if task.status in repositories.INACTIVE_TASK_STATUSES:
                reason = "這筆作業已結案，無法再交。若需要重開，請聯絡公司。"
            else:
                reason = "這筆作業尚未開放交件，請等小律通知或聯絡公司。"
            await interaction.followup.send(reason, ephemeral=True)
            return
        now = datetime.now(config.get_tenant().tz)
        expires_at = now + timedelta(minutes=_file_upload_wait_minutes())
        created_at = now
        folder_url = ""
        folder_base_id = ""
        folder_path: list[str] = []
        state = load_drive_upload_state()
        reuse = reusable_drive_upload(state, interaction.user.id, task.page_id, now)
        if reuse and reuse["previous_url"] != task.latest_submission_url:
            reuse = None
        target = None
        if reuse is not None:
            created_at = reuse["created_at"]
            folder_base_id = reuse["folder_base_id"]
            folder_path = reuse["folder_path"]
            folder_url = reuse["folder_url"]
            target = (folder_base_id, folder_path)
        elif drive_api.is_configured():
            try:
                folder = await prepare_submission_folder(task, artist, now)
                folder_base_id = folder["id"]
                target = (folder_base_id, [])
                folder_url = folder.get("webViewLink") or f"https://drive.google.com/drive/folders/{folder_base_id}"
            except Exception:
                logger.exception("產生大檔 Drive 目標資料夾失敗")
        pending = PendingFileSubmission(
            task=task,
            artist=artist,
            channel_id=interaction.channel_id,
            created_at=created_at,
            expires_at=expires_at,
            folder_base_id=folder_base_id,
            folder_path=folder_path,
            folder_url=folder_url,
        )
        self.pending_file_submissions[interaction.user.id] = pending
        if folder_url and folder_base_id:
            try:
                save_drive_upload_state(
                    remember_drive_upload(load_drive_upload_state(), interaction.user.id, task.page_id, pending, now)
                )
            except OSError:
                logger.exception("記錄 Drive 上傳資料夾失敗")

        reuse_note = "↩️ 沿用你上次開的資料夾，先前上傳的檔案都還在。\n" if reuse is not None else ""
        if task.status == "待審核":
            reuse_note += "這份已交，正在等審核。補交請放完整新版，按下驗證成功後才換版，老師只審最新版。\n"
        upload_intro = f"📁 **{task.name}**\n{reuse_note}請將檔案上傳至下方指定資料夾。\n\n"
        upload_controls = (
            "上傳完成後：\n"
            "・我已上傳到 Drive：檔案放入公司指定資料夾後按。\n"
            "・這則訊息只有你看得到，離開頻道後會消失。沒關係：回到 `/我的任務` → 提交任務 → "
            "選同一筆任務，會回到同一個資料夾。\n\n"
        )
        await interaction.followup.send(
            upload_intro
            + upload_controls
            + f"入口有效 {file_upload_wait_label()}。\n\n"
            + large_file_drive_instruction(
                task_name=task.name,
                folder_url=folder_url,
                drive_setup_error=bool(config.get_tenant().drive_root_folder_id)
                and drive_api.is_configured(),
            ),
            view=LargeFileSubmissionChoiceView(
                self, task, folder_url=folder_url, target=target,
                owner_id=interaction.user.id, drive_only=drive_only,
            ),
            ephemeral=True,
        )

    async def return_to_submit_task_list(self, interaction: discord.Interaction, task_id: str, folder_url: str) -> None:
        """取消尚未完成的 Drive 提交，回到可提交任務清單。"""
        await interaction.response.defer(ephemeral=True, thinking=True)
        pending = self.pending_file_submissions.get(interaction.user.id)
        if pending and pending.task.page_id == task_id and pending.folder_url == folder_url and not pending.verifying:
            self.pending_file_submissions.pop(interaction.user.id, None)
        await self.edit_submit_task_list(interaction)

    async def complete_drive_folder_submission(self, interaction: discord.Interaction, task_id: str, folder_url: str) -> None:
        """驗證指定資料夾的新檔案，成功後建立一筆檔案提交。"""
        await interaction.response.defer(ephemeral=True, thinking=True)
        pending = self.pending_file_submissions.get(interaction.user.id)
        if pending is None or not pending.folder_url or not pending.folder_base_id:
            await interaction.followup.send(
                "❌ 目前沒有可驗證的公司資料夾，請回到 `/我的任務` 重新進入提交流程；若仍失敗請聯絡公司。",
                ephemeral=True,
            )
            return
        if (pending.task.page_id, pending.folder_url) != (task_id, folder_url):
            await interaction.followup.send("這是舊的交件入口，請回到「我的任務」重新選擇這份作業。", ephemeral=True)
            return
        if pending.verifying or interaction.user.id in self._opening_upload:
            await interaction.followup.send("這份作業正在確認中，請稍候。", ephemeral=True)
            return
        pending.verifying = True
        try:
            async with self.task_lock(pending.task.page_id):
                await self._verify_folder(interaction, pending)
        finally:
            pending.verifying = False

    async def _verify_folder(self, interaction: discord.Interaction, pending: PendingFileSubmission) -> None:
        folder_id = drive_archive.extract_drive_folder_id(pending.folder_url)
        if not folder_id:
            await interaction.followup.send(
                "❌ 找不到公司指定 Drive 資料夾，請聯絡公司檢查設定。",
                ephemeral=True,
            )
            return
        try:
            # Drive 的檔案索引不是立即一致；短暫重試避免藝人已上傳但剛好
            # 在 Drive API 尚未列出檔案時按下驗證。
            files: list[dict] = []
            for attempt in range(3):
                files = await drive_api.list_recent_files(folder_id, pending.created_at)
                if files or attempt == 2:
                    break
                await asyncio.sleep(2)
        except Exception:
            logger.exception("驗證 Drive 資料夾檔案失敗")
            await interaction.followup.send("❌ 小律剛剛讀不到 Drive 資料夾，請稍後再按一次。", ephemeral=True)
            return
        if not files:
            await interaction.followup.send(
                "⚠️ 小律在指定資料夾裡還沒看到新檔案。\n"
                "・影片這類大檔案，要等 Drive 顯示上傳完成再按\n"
                "・檔案放在資料夾裡的子資料夾也可以，小律會往下找\n"
                "・離開也沒關係，之後回到 `/我的任務` → 提交任務 → 選同一筆，會回到同一個資料夾",
                ephemeral=True,
            )
            return
        try:
            current = await repositories.get_task_brief(pending.task.page_id)
            current = await repositories.resolve_split_task(current, pending.artist.page_id)
            if (self.pending_file_submissions.get(interaction.user.id) is not pending
                    or not current or pending.artist.page_id not in current.artist_page_ids
                    or current.page_id != pending.task.page_id
                    or current.latest_submission_url != pending.task.latest_submission_url
                    or not current.discord_visible or not repositories.is_task_submittable(current)):
                await interaction.followup.send("交件入口或任務狀態已變更，請回到「我的任務」確認。", ephemeral=True)
                return
            recorded = await record_folder_submission(
                interaction.client, current, pending.artist, files, pending.folder_url,
                discord_user_id=interaction.user.id,
            )
        except Exception:
            logger.exception("Drive 資料夾提交寫入 Notion 失敗")
            await interaction.followup.send("❌ 小律有看到你的檔案，但記到 Notion 時失敗了，請聯絡公司幫忙確認。", ephemeral=True)
            return
        if self.pending_file_submissions.get(interaction.user.id) is pending:
            self.pending_file_submissions.pop(interaction.user.id, None)
        await interaction.followup.send(
            f"✅ 已驗證 Drive 資料夾並提交：**{pending.task.name}**\n"
            f"檔案數：{len(files)}｜{recorded['names']}\n"
            f"任務狀態已轉「待審核」。",
            ephemeral=True,
        )

    async def start_review_drive_feedback(
        self,
        interaction: discord.Interaction,
        submission: repositories.SubmissionItem,
        result: str,
    ) -> None:
        """檔案太大走 Drive：資料夾和按鈕私訊給審核人。

        只有本人看得到的訊息切去 Drive 回來常會消失，已審過的提交又不會再出現在 /審核提交（2026-10-18 QA），
        私訊不會消失，也不會讓其他人看到。私訊不通才改用只有本人看得到的訊息。
        """
        targets: list[ReviewFeedbackDriveTarget] = []
        skipped: list[str] = []
        if drive_api.is_configured():
            try:
                targets, skipped = await self._review_feedback_drive_targets(
                    submission, datetime.now(config.get_tenant().tz),
                )
            except Exception:
                logger.exception("建立老師回饋資料夾失敗：%s", submission.page_id)
                skipped = ["建立資料夾失敗"]
        content = ui_text.trim_message(
            f"📎 **補批改檔**\n{review_target_lines(submission, result)}\n\n"
            + review_feedback_drive_instruction(
                submission_name=submission.name,
                targets=targets,
                skipped_artists=skipped,
            )
        )
        view = review_drive_link_view(submission.page_id)
        try:
            await interaction.user.send(content, view=view)
        except discord.HTTPException:
            logger.warning("審核人私訊不通，改用只有本人看得到的訊息：%s", interaction.user.id)
            await interaction.followup.send(content, view=view, ephemeral=True)
            return
        await interaction.followup.send("📬 資料夾連結和按鈕已經私訊給你了，上傳完再回私訊按就好。", ephemeral=True)

    async def add_review_feedback_link(
        self,
        submission_id: str,
        link_url: str,
        note: str,
        *,
        discord_user_id: int,
    ) -> tuple[bool, str]:
        """把 Drive 連結補到審核回饋並通知藝人。回傳（這個入口是否結束, 給審核人看的文字）。"""
        try:
            submission = await repositories.get_submission(submission_id)
        except NotionAPIError:
            logger.exception("讀取提交失敗：%s", submission_id)
            return False, "❌ 讀不到這筆提交，請稍後再按一次。"
        if submission is None:
            return True, "❌ 這筆提交已經不在了（任務可能被刪除），連結沒有補上。"
        feedback = "\n".join(part for part in (submission.review_feedback, note) if part)
        try:
            await repositories.update_submission_review(
                submission.page_id,
                status=submission.status or "",
                feedback=feedback_with_attachment_links(feedback, [link_url]),
                reviewer=submission.reviewer,
                source="Discord",
                notified_at=datetime.now(config.get_tenant().tz),
            )
        except NotionAPIError:
            logger.exception("批改檔 Drive 連結寫入 Notion 失敗")
            return False, "❌ 批改檔連結寫入 Notion 失敗，請稍後再按一次。"
        sent = await self._notify_review_feedback_file(
            submission,
            result=submission.status or "",
            feedback=submission.review_feedback or note,
            reviewer=submission.reviewer,
            links_by_artist_page_id={page_id: [link_url] for page_id in submission.artist_page_ids},
        )
        await audit.log_event(
            event_name=f"審核批改檔連結｜{submission.name}",
            action_type="提交",
            operator=submission.reviewer,
            discord_user_id=str(discord_user_id),
            target_db="Submissions & File Index",
            target_url=submission.url,
            after=f"{link_url}｜通知 {sent} 位藝人",
        )
        return True, f"✅ 批改檔連結已補到 Notion 並通知藝人（{sent} 位）。"

    async def _review_feedback_drive_targets(
        self,
        submission: repositories.SubmissionItem,
        now: datetime,
    ) -> tuple[list[ReviewFeedbackDriveTarget], list[str]]:
        task = (
            await repositories.get_task(submission.task_page_ids[0])
            if submission.task_page_ids
            else None
        )
        if task is None and submission.url:
            task = await repositories.find_task_by_latest_submission_url(submission.url)
        if task is None:
            return [], [NO_TASK_REASON]
        artist_map = await repositories.get_artist_map()
        targets: list[ReviewFeedbackDriveTarget] = []
        skipped: list[str] = []
        project_name = None
        if not task.drive_folder_url:
            try:
                project_name = await repositories.task_project_name(task)
            except Exception:
                logger.exception("讀取任務專案名稱失敗，暫不建立老師回饋資料夾：%s", task.page_id)
                return [], ["讀不到任務的關聯專案"]
        for artist_page_id in submission.artist_page_ids:
            artist = artist_map.get(artist_page_id)
            if not artist:
                continue
            target = drive_archive.resolve_review_feedback_target(
                artist.drive_folder_url, now, task, project_name
            )
            if target is None:
                skipped.append(artist.name)
                continue
            base_folder_id, parent_path = target
            try:
                folder, path_segments = await _ensure_next_version_folder(
                    base_folder_id=base_folder_id,
                    parent_path=parent_path,
                    item_name="老師回饋",
                    created_at=now,
                )
            except Exception:
                logger.exception("產生老師回饋 Drive 目標資料夾失敗（artist=%s）", artist.name)
                skipped.append(artist.name)
                continue
            folder_url = folder.get("webViewLink", "")
            if not folder_url:
                skipped.append(artist.name)
                continue
            targets.append(
                ReviewFeedbackDriveTarget(
                    artist_page_id=artist.page_id,
                    artist_name=artist.name,
                    folder_url=folder_url,
                    base_folder_id=base_folder_id,
                    path_segments=path_segments,
                )
            )
        return targets, skipped

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """所有 pending 附件流程的統一入口；例外全部攔在這裡，不讓使用者的檔案憑空消失。"""
        if message.author.bot:
            return
        try:
            await self._dispatch_pending_message(message)
        except Exception:
            logger.exception("提交/審核附件訊息處理失敗")
            try:
                await message.channel.send("⚠️ 處理你剛剛的訊息時發生錯誤，請重新執行指令再試一次。")
            except (discord.Forbidden, discord.HTTPException):
                logger.exception("提交/審核錯誤通知也發送失敗")

    async def _dispatch_pending_message(self, message: discord.Message) -> None:
        pending = self.pending_file_submissions.get(message.author.id)
        if pending is None:
            return
        if pending.channel_id is not None and message.channel.id != pending.channel_id:
            return
        now = datetime.now(config.get_tenant().tz)
        if pending.is_expired(now):
            self.pending_file_submissions.pop(message.author.id, None)
            await message.channel.send("❌ 這次的上傳入口過期了，請回到 `/我的任務` 重新按「提交任務」，小律再幫你準備一次。")
            return
        if message.attachments:
            folder_hint = (
                f"\n指定資料夾：{pending.folder_url}" if pending.folder_url else ""
            )
            await message.channel.send(
                "此系統不接收 Discord 附件，請改上傳至指定 Google Drive 資料夾，"
                "再按「我已上傳到 Drive」完成驗證。"
                + folder_hint
            )
            return

    async def _notify_review_result(
        self,
        submission: repositories.SubmissionItem,
        *,
        result: str,
        feedback: str = "",
        reviewer: str = "",
        revision_deadline: datetime | None = None,
    ) -> int:
        artist_map = await repositories.get_artist_map()
        sent = 0
        task_name = await self._review_task_name(submission)
        now = datetime.now(config.get_tenant().tz)
        try:
            history = await repositories.get_all_submissions()
        except Exception:
            logger.exception("讀取提交紀錄失敗，小律的那一句改用範本")
            history = []
        for artist_page_id in submission.artist_page_ids:
            artist = artist_map.get(artist_page_id)
            if not artist or not artist.discord_user_id:
                continue
            try:
                # 小律依這位藝人最近的表現說一句（M4-18）：只送數字，失敗回範本句
                facts = review_facts(result, submission, artist_page_id, history, now)
                line = await ritsu_voice.review_line(facts, state=notification_log.shared(), now=now)
                notification_log.persist()
                user = await self.bot.fetch_user(int(artist.discord_user_id))
                await user.send(
                    review_dm_text(
                        submission,
                        task_name=task_name,
                        result=result,
                        feedback=feedback,
                        reviewer=reviewer,
                        name=ritsu_memory.addressed_name(artist),
                        ritsu_line=line,
                        revision_deadline=revision_deadline,
                    )
                )
                sent += 1
            except Exception:
                logger.exception("審核結果 DM 失敗（submission=%s, artist=%s）", submission.page_id, artist.name)
        return sent

    async def _notify_review_feedback_file(
        self,
        submission: repositories.SubmissionItem,
        *,
        result: str,
        feedback: str,
        reviewer: str,
        links_by_artist_page_id: dict[str, list[str]],
    ) -> int:
        artist_map = await repositories.get_artist_map()
        sent = 0
        for artist_page_id in submission.artist_page_ids:
            artist = artist_map.get(artist_page_id)
            if not artist or not artist.discord_user_id:
                continue
            links = links_by_artist_page_id.get(artist_page_id, [])
            if not links:
                continue
            try:
                user = await self.bot.fetch_user(int(artist.discord_user_id))
                await user.send(
                    review_feedback_file_dm_text(
                        submission,
                        result=result,
                        feedback=feedback,
                        reviewer=reviewer,
                        file_links=links,
                    )
                )
                sent += 1
            except Exception:
                logger.exception("批改檔 DM 失敗（submission=%s, artist=%s）", submission.page_id, artist.name)
        return sent

    async def _archive_review_feedback_files(
        self,
        *,
        upload: ReviewFeedbackUpload,
        discord_user_id: int,
    ) -> tuple[bool, str]:
        if not upload.attachments:
            return False, "❌ 沒有收到批改檔，請重新執行 `/審核提交`。"
        for attachment in upload.attachments:
            size_error = direct_upload_size_error(attachment.size)
            if size_error:
                return False, size_error
        now = datetime.now(config.get_tenant().tz)
        links_by_artist: dict[str, list[str]] = {}
        flat_links: list[str] = []
        # 資料夾到這裡才建：按了「附批改檔」又取消，不會留下空資料夾
        targets: list[ReviewFeedbackDriveTarget] = []
        skipped: list[str] = []
        if drive_api.is_configured():
            try:
                targets, skipped = await self._review_feedback_drive_targets(upload.submission, now)
            except Exception:
                logger.exception("建立老師回饋資料夾失敗：%s", upload.submission.page_id)
                return False, "❌ 建立老師回饋資料夾失敗（未更新 Notion），請稍後再試。"
        if not targets:
            return False, review_feedback_no_target_message(skipped)
        folder_lines = [f"{target.artist_name}：{target.folder_url}" for target in targets]
        for target in targets:
            for attachment in upload.attachments:
                try:
                    content = await attachment.read()
                    drive_filename = prefixed_review_feedback_filename(
                        submission_name=upload.submission.name,
                        original_filename=attachment.filename,
                    )
                    uploaded = await drive_api.upload_submission_file(
                        base_folder_id=target.base_folder_id,
                        path_segments=target.path_segments,
                        filename=drive_filename,
                        content=content,
                        mime_type=attachment.content_type or "",
                    )
                except Exception:
                    logger.exception("批改檔 Drive 上傳失敗（artist=%s）", target.artist_name)
                    return False, (
                        "❌ 批改檔上傳 Google Drive 失敗（未更新 Notion）。\n"
                        "請稍後再試，或先上傳到 Drive 後把連結補到 Notion 審核回饋。"
                    )
                drive_url = uploaded.get("webViewLink", "")
                if drive_url:
                    links_by_artist.setdefault(target.artist_page_id, []).append(drive_url)
                    flat_links.append(drive_url)
        if not flat_links:
            return False, (
                "❌ 找不到可用的藝人專區資料夾，批改檔未上傳。\n"
                "請確認任務執行名單的「Google Drive 資料夾」，或先把檔案上傳到 Drive 後補連結。"
            )

        feedback_parts = [upload.feedback]
        if folder_lines:
            feedback_parts.append("老師回饋資料夾：\n" + "\n".join(folder_lines))
        enhanced_feedback = feedback_with_attachment_links(
            "\n".join(part for part in feedback_parts if part), flat_links,
        )
        try:
            await repositories.update_submission_review(
                upload.submission.page_id,
                status=upload.result,
                feedback=enhanced_feedback,
                reviewer=upload.reviewer,
                source="Discord",
                notified_at=now,
            )
        except NotionAPIError:
            logger.exception("批改檔連結寫入 Notion 失敗")
            return False, (
                f"⚠️ 批改檔已上傳到 Drive（{flat_links[0]}），但 Notion 回饋寫入失敗，請手動補登。"
            )

        sent = await self._notify_review_feedback_file(
            upload.submission,
            result=upload.result,
            feedback=upload.feedback,
            reviewer=upload.reviewer,
            links_by_artist_page_id=links_by_artist,
        )
        file_size_mb = round(sum(a.size for a in upload.attachments) / 1048576, 2)
        await audit.log_event(
            event_name=f"審核批改檔｜{upload.submission.name}",
            action_type="上傳", operator=upload.reviewer,
            discord_user_id=str(discord_user_id),
            target_db="Submissions & File Index",
            target_url=upload.submission.url,
            after=f"{len(upload.attachments)} 個檔案｜{file_size_mb}MB｜通知 {sent} 位藝人",
        )
        return True, (
            f"✅ {len(upload.attachments)} 個批改檔已歸檔並通知藝人：**{upload.submission.name}**\n"
            f"通知：{sent} 位藝人"
        )

    async def _update_review_task_status(
        self,
        submission: repositories.SubmissionItem,
        result: str,
        *,
        revision_days: int | None = None,
    ) -> datetime | None:
        """改任務狀態並處理修改期限；回傳給藝人看的修改期限（通過時為 None）。

        Discord 審核由審核人輸入 1～7 天。Notion 手動審核沿用任務上已填的修改期限；
        沒填就補「今天＋REVIEW_DEFAULT_REVISION_DAYS」（M4-19）——藝人交件時系統會清掉
        修改期限，不補的話這筆永遠不會有修改逾時提醒。
        """
        task_status = review_task_status_for_result(result)
        if not task_status:
            return None
        shown: datetime | None = None
        now = datetime.now(config.get_tenant().tz)
        for task_page_id in submission.task_page_ids:
            await repositories.update_task_status(task_page_id, task_status)
            if result not in ("需修改", "退回"):
                await repositories.set_task_revision_deadline(task_page_id, None)
                continue
            if revision_days is not None:
                deadline = now + timedelta(days=revision_days)
                await repositories.set_task_revision_deadline(task_page_id, deadline)
            else:
                task = await repositories.get_task_brief(task_page_id)
                deadline = task.revision_deadline if task else None
                if deadline is None:
                    days = config.get_tenant().review_default_revision_days
                    deadline = now + timedelta(days=days)
                    await repositories.set_task_revision_deadline(task_page_id, deadline)
            shown = shown or deadline
        return shown

    async def _notify_other_reviewers(
        self, submission: repositories.SubmissionItem, result: str, feedback: str,
        *, actor_id: int | None = None, actor_name: str = "",
    ) -> int:
        """通知同一筆任務的其他審核人「已經有人審完」。失敗只記 log，不影響審核本身。"""
        sent = 0
        try:
            reviewer_ids: list[str] = []
            for task_page_id in submission.task_page_ids:
                task = await repositories.get_task_brief(task_page_id)
                if task:
                    reviewer_ids += task.reviewer_page_ids
            if not reviewer_ids:
                return 0
            reviewers = other_reviewers(await repositories.get_people_by_ids(reviewer_ids), actor_id)
        except Exception:
            logger.exception("讀取其他審核人失敗：%s", submission.page_id)
            return 0
        message = co_reviewer_notice(submission, result, actor_name, feedback, via_notion=actor_id is None)
        for reviewer in reviewers:
            try:
                user = await self.bot.fetch_user(int(reviewer.discord_user_id))
                await user.send(message)
                sent += 1
            except Exception:
                logger.exception("通知其他審核人失敗：%s", reviewer.name)
        return sent

    async def _notify_other_reviewers_if_shared(self, submission, result: str, feedback: str, reviewer_name: str) -> None:
        try:
            ids: list[str] = []
            for task_page_id in submission.task_page_ids:
                task = await repositories.get_task_brief(task_page_id)
                if task:
                    ids += task.reviewer_page_ids
        except Exception:
            logger.exception("讀取審核人失敗：%s", submission.page_id)
            return
        if len(set(ids)) < 2:
            return
        await self._notify_other_reviewers(submission, result, feedback, actor_name=reviewer_name)

    async def _review_task_name(self, submission: repositories.SubmissionItem) -> str:
        """審核結果私訊用任務名稱（M4-19）；讀不到才退回提交名稱。"""
        for task_page_id in submission.task_page_ids:
            try:
                task = await repositories.get_task_brief(task_page_id)
            except Exception:
                logger.exception("讀取關聯任務名稱失敗：%s", task_page_id)
                continue
            if task and task.name:
                return task.name
        return submission.name

    @cached_property
    def _task_locks(self):
        return WeakValueDictionary()

    def task_lock(self, task_id: str) -> asyncio.Lock:
        return self._task_locks.setdefault(task_id.replace("-", ""), asyncio.Lock())

    async def _is_current(self, submission: repositories.SubmissionItem) -> bool:
        if not submission.latest or not submission.task_page_ids:
            return False
        task = await repositories.get_task_brief(submission.task_page_ids[0])
        return bool(task and (not task.latest_submission_url or task.latest_submission_url == submission.url))

    async def complete_discord_review(
        self,
        interaction: discord.Interaction,
        submission: repositories.SubmissionItem,
        result: str,
        feedback: str,
        *,
        revision_days: int | None = None,
    ) -> None:
        # 同一個 Bot 內兩位審核人同時送出，只接受第一筆。舊視窗也要再確認最新版。
        if submission.page_id in self._reviewing:
            await interaction.followup.send("這筆交件正在審核中，請稍後重新整理。", ephemeral=True)
            return
        self._reviewing.add(submission.page_id)
        try:
            async with self.task_lock(next(iter(submission.task_page_ids), "")):
                await self._review_current(interaction, submission, result, feedback, revision_days)
        finally:
            self._reviewing.discard(submission.page_id)

    async def _review_current(self, interaction, submission, result, feedback, revision_days):
        try:
            current = await repositories.get_submission(submission.page_id)
            valid = (current and current.status == "待審核" and current.task_page_ids == submission.task_page_ids
                     and await self._is_current(current))
        except NotionAPIError:
            logger.exception("審核前無法確認最新版：%s", submission.page_id)
            await interaction.followup.send("無法確認交件狀態，請稍後重新開啟審核清單。", ephemeral=True)
            return
        if not valid:
            await interaction.followup.send("這筆已審核、已移除或不是最新版，請重新開啟審核清單。", ephemeral=True)
            return
        await self._apply_review(interaction, current, result, feedback, revision_days)

    async def _apply_review(
        self, interaction: discord.Interaction, submission: repositories.SubmissionItem,
        result: str, feedback: str, revision_days: int | None,
    ) -> None:
        now = datetime.now(config.get_tenant().tz)
        reviewer = f"{interaction.user.display_name}｜{interaction.user.id}"
        try:
            await repositories.update_submission_review(
                submission.page_id,
                status=result,
                feedback=feedback,
                reviewer=reviewer,
                source="Discord",
                notified_at=now,
            )
            revision_deadline = await self._update_review_task_status(
                submission,
                result,
                revision_days=revision_days,
            )
        except NotionAPIError:
            logger.exception("審核寫入 Notion 失敗")
            await interaction.followup.send(
                "❌ 審核寫入 Notion 失敗。請確認 Submissions 已新增："
                "`審核回饋`、`審核者`、`審核來源`、`審核通知時間`。",
                ephemeral=True,
            )
            return
        sent = await self._notify_review_result(
            submission,
            result=result,
            feedback=feedback,
            reviewer=reviewer,
            revision_deadline=revision_deadline,
        )
        self._review_notified.add(submission.page_id)
        await self._notify_other_reviewers(
            submission, result, feedback, actor_id=interaction.user.id,
            actor_name=getattr(interaction.user, "display_name", ""),
        )
        await audit.log_event(
            event_name=f"審核提交｜{submission.name}",
            action_type="審核", operator=interaction.user.display_name,
            discord_user_id=str(interaction.user.id),
            target_db="Submissions & File Index", target_url=submission.url,
            after=f"{result}｜通知 {sent} 位藝人",
        )
        await interaction.followup.send(
            f"✅ 已審核\n{review_target_lines(submission, result)}\n"
            f"已通知藝人：{sent} 位\n\n"
            "要給藝人批改檔嗎？按「附批改檔」選檔案，只有你看得到，不會出現在頻道。"
            f"超過 {MAX_UPLOAD_MB}MB 按「檔案太大，用 Drive」；不用就按「不需補批改檔」。",
            view=PostReviewAttachmentView(
                self,
                submission,
                result=result,
                feedback=feedback,
                reviewer=reviewer,
                reviewer_id=interaction.user.id,
            ),
            ephemeral=True,
        )

    def _sweep_expired_pending(self) -> None:
        """清掉逾時未完成的上傳/回饋入口，避免使用者中途放棄後 dict 一直長大。"""
        now = datetime.now(config.get_tenant().tz)
        for key in expired_pending_keys(self.pending_file_submissions, now):
            self.pending_file_submissions.pop(key, None)

    @tasks.loop(minutes=1)
    async def review_poll_loop(self):
        self._sweep_expired_pending()
        try:
            submissions = await repositories.get_pending_review_notifications()
        except Exception:
            logger.exception("讀取待通知審核結果失敗")
            return
        for submission in submissions:
            if submission.page_id in self._review_notified:
                continue
            if submission.status not in REVIEW_RESULTS:
                continue
            async with self.task_lock(next(iter(submission.task_page_ids), "")):
                try:
                    current = await repositories.get_submission(submission.page_id)
                    if (not current or current.review_notified_at or current.status not in REVIEW_RESULTS
                            or current.task_page_ids != submission.task_page_ids or not await self._is_current(current)
                            or not repositories.review_submission_ready_for_auto_notify(current)):
                        continue
                    await self._send_pending_review(current)
                except Exception:
                    logger.exception("審核結果通知失敗（submission=%s）", submission.page_id)

    async def _send_pending_review(self, submission):
        feedback = submission.review_feedback
        reviewer = submission.reviewer or "老師／公司"
        revision_deadline = await self._update_review_task_status(submission, submission.status)
        sent = await self._notify_review_result(
            submission,
            result=submission.status,
            feedback=feedback,
            reviewer=reviewer,
            revision_deadline=revision_deadline,
        )
        self._review_notified.add(submission.page_id)
        # Notion 審核也通知審核人（B 表 08）；只有一位審核人時就是發給他本人當確認，所以至少要兩位才發
        await self._notify_other_reviewers_if_shared(submission, submission.status, feedback, submission.reviewer or "")
        try:
            await repositories.mark_submission_review_notified(
                submission.page_id,
                source=submission.review_source or "Notion",
                notified_at=datetime.now(config.get_tenant().tz),
            )
        except NotionAPIError:
            logger.exception("審核通知時間回寫失敗，請確認 Submissions 審核欄位已建立")
        await audit.log_event(
            event_name=f"審核結果通知｜{submission.name}",
            # 「提醒」是 Notion 操作類型既有的選項；寫沒有的值 Notion 會自動新增，
            # 會讓下拉多出未定義選項，也讓同類事件散在兩個名字下。
            action_type="提醒", operator="System", source="Notion",
            target_db="Submissions & File Index", target_url=submission.url,
            after=f"{submission.status}｜通知 {sent} 位藝人",
        )

    @review_poll_loop.before_loop
    async def before_review_poll(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name="審核提交", description="審核待審核提交並通知藝人")
    @app_commands.default_permissions(administrator=True)
    async def review_submission(self, interaction: discord.Interaction):
        # M4-29：不擋身分組。控方看全部；其他人（Discord 整合設定開放的同仁）只看自己是審核人的交件。
        if not await channel_guard.ensure_admin_task_channel(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            submissions = await repositories.get_reviewable_submissions()
            sees_all = has_admin_access(interaction.user)
            if submissions and not sees_all:
                submissions = await repositories.filter_submissions_for_reviewer(
                    submissions, interaction.user.id
                )
        except Exception:
            logger.exception("讀取待審核提交失敗")
            await interaction.followup.send("❌ 讀取待審核提交失敗，請稍後再試。", ephemeral=True)
            return
        if not submissions:
            await interaction.followup.send(
                "目前沒有待審核提交。" if sees_all else "目前沒有需要你審核的交件。", ephemeral=True
            )
            return
        await interaction.followup.send(
            f"📮 待審核提交（{len(submissions)} 筆，最多顯示 25 筆）：",
            view=ReviewSubmissionView(self, submissions),
            ephemeral=True,
        )

    async def cog_app_command_error(self, interaction: discord.Interaction, error):
        if isinstance(error, app_commands.CheckFailure):
            # 跟其他管理指令一致（M4-19）：沒權限不是錯誤，不要讓人以為系統壞了
            msg = "❌ 這個指令僅限管理者使用。"
        else:
            logger.exception("提交指令執行錯誤", exc_info=error)
            msg = "❌ 指令執行出錯，請稍後再試（詳見 bot log）。"
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(SubmissionsCog(bot))
