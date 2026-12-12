"""M4-25：要交件的共用任務自動拆成每位藝人一份子任務（Johnny 2026-12-02）。

為什麼拆：任務總表一筆任務只有一組欄位（任務狀態、Discord 收到時間、修改期限…）。4 位藝人共用一份
要交件的作業時，一人交了整份變待審核、其他人交不了；被審需修改的人只要別人一交就不能重交；第一個人按
「收到任務」就算全部收到；一人回報「有問題」整份被收回。每人一份時現有流程本來就正常。

營運照樣只建一份、勾 Discord 顯示。這一份變成「母任務」：
- 每位關聯藝人各一份子任務，名稱和母任務一樣（Drive 資料夾照名稱找，才接得上原本的位置）
- 子任務複製 SYNC_FIELDS；相關同仁不複製（同仁只在母任務收一次通知）；內頁不複製（讀母任務的）
- 母任務之後改了哪個欄位，就把那個欄位推到每份子任務；只改某份子任務的不會被蓋掉（比對上次快照）
- 母任務加藝人 → 補建；移除藝人 → 那份子任務改已封存（不刪除）
- 母任務勾重送通知 → 轉給每份子任務
- 全部子任務結案 → 母任務改已完成
- 營運把母任務改成已取消／已封存 → 還開著的子任務跟著改；母任務再改回進行中 → 那幾份恢復原本的狀態
- 拆之前已經交的紀錄，依提交藝人改接到各自的子任務；子任務狀態依那個人最新一筆交件決定

母任務不派給藝人，也不進提醒、逾期、早報、/任務總覽（repositories.hidden_from_task_flows）。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable

import config
from services import audit, repositories

logger = logging.getLogger("karikari.task_split")

STATE_PATH = Path(".state/task_split.json")

# 母任務 → 子任務同步的欄位（鍵＝TaskItem 屬性名；Notion 欄位對應在 repositories.split_sync_props）
SYNC_FIELDS = (
    "name",
    "task_type",
    "course_category",
    "start",
    "end",
    "submission_deadline",
    "needs_approval",
    "open_for_submission",
    "reminder_rules",
    "project_page_ids",
    "reviewer_page_ids",
    "teacher_page_ids",
    "discord_visible",
)

# 拆之前那位藝人最新一筆交件 → 他那份子任務的狀態
_STATUS_FROM_REVIEW = {"待審核": "待審核", "需修改": "需修改", "退回": "需修改", "通過": "已完成"}


def snapshot(task: repositories.TaskItem) -> dict:
    """可以存成 JSON、可以比對的欄位快照。"""
    out: dict = {}
    for name in SYNC_FIELDS:
        value = getattr(task, name)
        if name in ("start", "end", "submission_deadline"):
            has_time = getattr(task, f"{name}_has_time" if name != "submission_deadline" else "submission_deadline_has_time")
            value = None if value is None else (value.isoformat() if has_time else value.date().isoformat())
        elif isinstance(value, list):
            value = sorted(value)
        out[name] = value
    return out


def changed_fields(previous: dict | None, current: dict) -> list[str]:
    """上次快照之後母任務改了哪些欄位。沒有快照（第一次看到）＝不推，避免蓋掉子任務各自的修改。"""
    if not previous:
        return []
    return [name for name in SYNC_FIELDS if previous.get(name) != current.get(name)]


def latest_by_artist(submissions: list[repositories.SubmissionItem]) -> dict[str, repositories.SubmissionItem]:
    latest: dict[str, repositories.SubmissionItem] = {}
    for sub in submissions:
        when = sub.created_at or datetime.min.replace(tzinfo=config.TZ)
        for artist_id in sub.artist_page_ids:
            current = latest.get(artist_id)
            current_when = (current.created_at if current else None) or datetime.min.replace(tzinfo=config.TZ)
            if current is None or when > current_when or (when == current_when and sub.latest and not current.latest):
                latest[artist_id] = sub
    return latest


def child_status_for(parent: repositories.TaskItem, latest: repositories.SubmissionItem | None) -> str:
    """有交過：照那個人最新一筆的審核結果。沒交過：還沒派發＝尚未開始、母任務已逾期＝已逾期、其他＝進行中
    （母任務的待審核、需修改是別人造成的，對這個人不算數）。"""
    if latest is not None and latest.status in _STATUS_FROM_REVIEW:
        return _STATUS_FROM_REVIEW[latest.status]
    if parent.status in (None, "", "尚未開始") and parent.discord_notified_at is None:
        return "尚未開始"
    if parent.status == "已逾期":
        return "已逾期"
    return "進行中"


async def _acknowledged_artists(parent: repositories.TaskItem) -> set[str]:
    """共用任務上真的按過「收到任務」的藝人（看 Audit Log 的 Discord User ID）。
    查不到紀錄的人（例如紀錄已超過保留天數）當成還沒收到：寧可多問一次，不要誤記成已收到。"""
    discord_ids = await audit.successful_event_discord_ids(f"藝人收到任務｜{parent.name}", parent.url)
    if not discord_ids:
        return set()
    artists = await repositories.get_artist_map()
    return {
        artist_id for artist_id in parent.artist_page_ids
        if artist_id in artists and artists[artist_id].discord_user_id in discord_ids
    }


def summary_status(child_statuses: list[str | None]) -> str:
    """母任務：子任務全部結案＝已完成，否則進行中。"""
    if child_statuses and all(s in repositories.INACTIVE_TASK_STATUSES for s in child_statuses):
        return "已完成"
    return "進行中"


@dataclass
class ParentResult:
    parent: repositories.TaskItem
    created: list[tuple[str, str]] = field(default_factory=list)      # (藝人 id, 子任務狀態)
    relinked: list[tuple[str, str]] = field(default_factory=list)     # (提交名稱, 藝人 id)
    archived: list[str] = field(default_factory=list)                 # 藝人 id
    synced: list[str] = field(default_factory=list)                   # 欄位
    resent: bool = False
    staff_notified: bool = False
    parent_status: str | None = None
    closed: list[str] = field(default_factory=list)                   # 跟著母任務取消／封存的藝人 id
    restored: list[str] = field(default_factory=list)                 # 母任務改回來、恢復原狀態的藝人 id


def load_state(path: Path = STATE_PATH) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, TypeError, ValueError):
        return {}


def save_state(state: dict, path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    pending.replace(path)


StaffNotifier = Callable[[repositories.TaskItem], Awaitable[None]]


async def process_parent(
    parent: repositories.TaskItem,
    state: dict,
    *,
    resend: bool = False,
    notify_staff: StaffNotifier | None = None,
    dry_run: bool = False,
    checkpoint: Callable[[dict], None] | None = None,
) -> ParentResult:
    """處理一份共用作業：補建子任務、改接交件、封存移除的藝人、同步欄位、轉重送、通知同仁、更新母任務狀態。"""
    result = ParentResult(parent=parent)
    entries = state.setdefault("parents", {})
    entry = entries.setdefault(parent.page_id, {})
    children = await repositories.get_split_children(parent.page_id) if parent.child_task_page_ids else []
    # 母任務之前被取消／封存、現在改回來：跟著關掉的那幾份恢復原本的狀態（營運之後自己動過的不碰）
    closed = entry.pop("closed", None)
    if closed:
        previous = closed.get("children", {})
        for index, child in enumerate(children):
            if child.page_id in previous and child.status in repositories.SPLIT_CASCADE_STATUSES:
                restored_status = previous[child.page_id]
                result.restored.extend(child.artist_page_ids[:1])
                children[index] = replace(child, status=restored_status)
                if not dry_run:
                    await repositories.update_task_status(child.page_id, restored_status)
        if dry_run:
            entry["closed"] = closed
    # 已封存的子任務不算數：藝人被拿掉又加回來時，要給他一份新的，不是讓他停在封存那份
    by_artist = {
        child.artist_page_ids[0]: child for child in children
        if child.artist_page_ids and child.status != "已封存"
    }
    child_statuses = {artist_id: child.status for artist_id, child in by_artist.items()}
    missing = [a for a in dict.fromkeys(parent.artist_page_ids) if a not in by_artist]
    # 每輪都讀還接在母任務上的交件：建子任務時用來決定狀態，也把上一輪沒搬成功的補搬過去
    # （2026-12-12 QA：搬到一半 Notion 失敗，子任務已經建了，之後就再也不搬）
    submissions = await repositories.get_submissions_for_task(parent.page_id)
    latest = latest_by_artist(submissions)
    # 共用任務上的「Discord 收到時間」只有一格，不知道是誰按的；查操作紀錄，只有真的按過的人算收到
    # （2026-12-12 QA：一人按收到，拆完四份都變已收到）
    # 第一次寫入 Notion 前記住原本已派發的名單。中途重啟後仍可區分補建與新加入。
    original = entry.get("initial_recipients")
    if original is None and not children and parent.discord_notified_at:
        original = list(missing)
        if not dry_run:
            entry["initial_recipients"] = original
            if checkpoint:
                checkpoint(state)
    previously_notified = set(missing).intersection(original or ())
    acked = (
        await _acknowledged_artists(parent)
        if previously_notified and parent.discord_notified_at and parent.discord_acknowledged_at
        else set()
    )
    child_ids = {artist_id: child.page_id for artist_id, child in by_artist.items()}
    for artist_id in missing:
        status = child_status_for(parent, latest.get(artist_id))
        result.created.append((artist_id, status))
        child_statuses[artist_id] = status
        if dry_run:
            child_ids[artist_id] = ""
            continue
        child_ids[artist_id] = await repositories.create_split_child(
            parent,
            artist_id,
            status=status,
            # 第一次拆、而且共用任務已經派發過：每位藝人都收過卡了（M2-15 全部送到才寫通知時間），
            # 子任務當成已派發，不再收一張新卡。拆完之後才加進來的藝人沒收過，要正常派發。
            notified_at=parent.discord_notified_at if artist_id in previously_notified else None,
            acknowledged_at=parent.discord_acknowledged_at if artist_id in previously_notified and artist_id in acked else None,
            revision_deadline=parent.revision_deadline if status == "需修改" else None,
        )

    if not dry_run:
        entry.pop("initial_recipients", None)

    # 補搬前先比較兩邊的版本；子任務可能只有上一輪成功搬過去的舊版。
    for artist_id in latest.keys() & by_artist.keys():
        existing = await repositories.get_submissions_for_task(child_ids[artist_id])
        winner = latest_by_artist([*existing, latest[artist_id]])[artist_id]
        latest[artist_id] = winner
        if not dry_run:
            for sub in existing:
                if artist_id in sub.artist_page_ids and sub.latest != (sub.page_id == winner.page_id):
                    await repositories.set_submission_latest(sub.page_id, sub.page_id == winner.page_id)

    for sub in submissions:
        artist_id = next((a for a in sub.artist_page_ids if a in child_ids), None)
        if artist_id is None:
            continue  # 這位藝人已經不在母任務（子任務封存了），交件留在母任務
        newest = latest.get(artist_id)
        is_latest = newest is not None and sub.page_id == newest.page_id
        result.relinked.append((sub.name, artist_id))
        if not dry_run:
            await repositories.relink_submission(sub.page_id, child_ids[artist_id], latest=is_latest)

    removed = [
        (artist_id, child) for artist_id, child in by_artist.items()
        if artist_id not in parent.artist_page_ids
        and child.status not in repositories.INACTIVE_TASK_STATUSES
    ]
    for artist_id, child in removed:
        result.archived.append(artist_id)
        child_statuses[artist_id] = "已封存"
        if not dry_run:
            await repositories.update_task_status(child.page_id, "已封存")

    current = snapshot(parent)
    result.synced = changed_fields(entry.get("snapshot"), current)
    open_children = [
        child for artist_id, child in by_artist.items()
        if artist_id in parent.artist_page_ids and child.status not in repositories.INACTIVE_TASK_STATUSES
    ]
    if result.synced and not dry_run:
        props = repositories.split_sync_props(parent, result.synced)
        for child in open_children:
            await repositories.update_task_props(child.page_id, props)

    if resend:
        result.resent = True
        if not dry_run:
            for child in open_children:
                await repositories.update_task_props(
                    child.page_id, {repositories.TASK_RESEND_PROPERTY: {"checkbox": True}}
                )
            await repositories.clear_task_resend_flag(parent.page_id)

    if parent.discord_visible and parent.discord_notified_at is None:
        result.staff_notified = bool(parent.staff_page_ids)
        if not dry_run:
            if parent.staff_page_ids and notify_staff is not None:
                await notify_staff(parent)
            else:
                await repositories.mark_task_discord_notified(parent.page_id)

    wanted = summary_status(list(child_statuses.values()))
    if wanted != parent.status:
        result.parent_status = wanted
        if not dry_run:
            await repositories.update_task_status(parent.page_id, wanted)

    if not dry_run:
        entry["snapshot"] = current
        await _audit(result)
    return result


async def close_children(parent: repositories.TaskItem, state: dict, *, dry_run: bool = False) -> ParentResult:
    """營運把母任務改成已取消／已封存：還開著的子任務改成一樣的狀態，藝人那邊就停止提醒、不判逾期。
    每次取消只做一次（記在狀態檔），之後營運自己把某份子任務改回來不會被再關掉。"""
    result = ParentResult(parent=parent)
    entry = state.setdefault("parents", {}).setdefault(parent.page_id, {})
    if (entry.get("closed") or {}).get("as") == parent.status:
        return result
    # 先取消、又改成封存：第一次記下的原狀態要留著，母任務改回來時才恢復得了
    previous: dict[str, str] = dict((entry.get("closed") or {}).get("children", {}))
    for child in await repositories.get_split_children(parent.page_id):
        if child.status in repositories.INACTIVE_TASK_STATUSES:
            continue
        previous[child.page_id] = child.status or "進行中"
        result.closed.extend(child.artist_page_ids[:1])
        if not dry_run:
            await repositories.update_task_status(child.page_id, parent.status)
    if not dry_run:
        entry["closed"] = {"as": parent.status, "children": previous}
        await _audit(result)
    return result


async def _audit(result: ParentResult) -> None:
    parts = []
    if result.created:
        parts.append(f"建立子任務 {len(result.created)} 份")
    if result.relinked:
        parts.append(f"改接交件 {len(result.relinked)} 筆")
    if result.archived:
        parts.append(f"封存 {len(result.archived)} 份")
    if result.synced:
        parts.append("同步 " + "、".join(result.synced))
    if result.resent:
        parts.append("重送轉給子任務")
    if result.closed:
        parts.append(f"母任務{result.parent.status}，子任務跟著改 {len(result.closed)} 份")
    if result.restored:
        parts.append(f"母任務改回來，子任務恢復 {len(result.restored)} 份")
    if not parts:
        return
    await audit.log_event(
        event_name=f"共用作業拆分｜{result.parent.name}",
        action_type="建立" if result.created else "更新",
        operator="System（M4-25 共用作業拆分）",
        source="System",
        target_db="Tasks",
        target_url=result.parent.url,
        after="；".join(parts),
    )


async def run_once(
    *,
    notify_staff: StaffNotifier | None = None,
    dry_run: bool = False,
    state: dict | None = None,
) -> list[ParentResult]:
    """一輪：先拆還沒拆的共用作業，再整理已拆的母任務。每份各自 try，一份失敗不影響其他。"""
    own_state = state is None
    state = load_state() if own_state else state
    candidates, parents, resend_ids = await repositories.get_split_work()
    results: list[ParentResult] = []
    for parent in [*candidates, *parents]:
        try:
            results.append(await process_parent(
                parent, state,
                resend=parent.page_id in resend_ids,
                notify_staff=notify_staff,
                dry_run=dry_run,
                checkpoint=save_state if own_state else None,
            ))
        except Exception:
            logger.exception("共用作業拆分失敗：%s（%s）", parent.name, parent.page_id)
    try:
        closed_parents = await repositories.get_closed_split_parents()
    except Exception:
        logger.exception("讀取已取消／封存的母任務失敗，下一輪再試")
        closed_parents = []
    for parent in closed_parents:
        try:
            result = await close_children(parent, state, dry_run=dry_run)
            if result.closed:
                results.append(result)
        except Exception:
            logger.exception("母任務取消後關掉子任務失敗：%s（%s）", parent.name, parent.page_id)
    if own_state and not dry_run:
        save_state(state)
    return results
