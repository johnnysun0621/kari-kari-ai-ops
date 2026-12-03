"""M4-25 QA 模擬：54 種共用任務情境，一次帶 2～10 位藝人，全部跑在記憶體裡的假 Notion 上。

不是零件測試：拆分、/我的任務、/任務總覽、派發挑選、交件（record_folder_submission 用的那幾個
repositories 函式）、審核、逾期判斷、舊卡片導向，都是正式程式碼，只把 notion_api 換成假的。
假 Notion 會照 Notion 的規則同步雙向關聯（母任務↔子任務、關聯任務↔提交紀錄）、算專案類型 rollup、
照 filter 查詢，並記下每次讀寫，用來確認 10 人一次拆完要打幾次 API。

直接跑（印出 QA 報表）：python tests/test_task_split_simulation.py
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

import config  # noqa: E402
from services import audit, notification_log, notion_api, repositories, task_notifications, task_split  # noqa: E402

TZ = config.TZ
NOW = datetime(2026, 12, 2, 10, 0, tzinfo=TZ)
DS = {"tasks": "ds-tasks", "subs": "ds-subs", "artists": "ds-artists", "projects": "ds-projects",
      "people": "ds-people", "audit": "ds-audit"}
DUAL = {
    ("ds-tasks", "母任務"): ("ds-tasks", "子任務"),
    ("ds-tasks", "子任務"): ("ds-tasks", "母任務"),
    ("ds-subs", "關聯任務"): ("ds-tasks", "提交紀錄"),
    ("ds-tasks", "提交紀錄"): ("ds-subs", "關聯任務"),
}
TASK_SCHEMA = {
    "任務名稱": "title", "任務狀態": "select", "任務類型": "select", "課程類別": "select",
    "開始日": "date", "截止日": "date", "提交期限": "date", "修改期限": "date",
    "Discord 顯示": "checkbox", "是否開放提交": "checkbox", "提前交件": "checkbox", "重送通知": "checkbox",
    "提醒規則": "multi_select", "關聯藝人": "relation", "相關同仁": "relation", "審核人員": "relation",
    "負責老師": "relation", "關聯專案": "relation", "提交紀錄": "relation", "母任務": "relation",
    "子任務": "relation", "提醒確認(From 藝人)": "rich_text", "Discord 通知時間": "date",
    "Discord 收到時間": "date", "最新提交 URL": "url", "Google Drive Folder": "url", "專案類型": "rollup",
}


class FakeNotion:
    """夠用的 Notion：頁面、雙向關聯、rollup、filter 查詢、讀寫計數。"""

    def __init__(self) -> None:
        self.pages: dict[str, dict] = {}
        self.bodies: dict[str, list[dict]] = {}
        self.seq = 0
        self.reads = 0
        self.writes = 0
        self.write_log: list[tuple[str, str]] = []
        self.status_options = ["尚未開始", "進行中", "待提交", "待審核", "需修改", "已完成", "已逾期",
                               "已取消", "已封存", "已完成發文"]

    # ---------- 建資料 ----------
    def _id(self) -> str:
        self.seq += 1
        return f"{self.seq:08x}-0000-4000-8000-{self.seq:012x}"

    def add(self, ds: str, props: dict) -> str:
        page_id = self._id()
        self.pages[page_id] = {"id": page_id, "ds": ds, "properties": {}, "archived": False,
                               "created_time": (NOW - timedelta(days=30) + timedelta(minutes=self.seq)).isoformat()}
        self._write(self.pages[page_id], props)
        return page_id

    # ---------- 寫入格式 → 讀取格式 ----------
    @staticmethod
    def _convert(value: dict) -> dict:
        value = copy.deepcopy(value)
        for key in ("title", "rich_text"):
            if key in value:
                value[key] = [{"plain_text": t.get("text", {}).get("content", t.get("plain_text", "")),
                               "text": {"content": t.get("text", {}).get("content", t.get("plain_text", ""))}}
                              for t in value[key]]
        return value

    def _write(self, page: dict, props: dict) -> None:
        for name, value in (props or {}).items():
            key = (page["ds"], name)
            if key in DUAL and "relation" in value:
                old = {r["id"] for r in page["properties"].get(name, {}).get("relation", [])}
                new = {r["id"] for r in value["relation"]}
                other_ds, other_prop = DUAL[key]
                for removed in old - new:
                    rel = self.pages[removed]["properties"].setdefault(other_prop, {"relation": []})
                    rel["relation"] = [r for r in rel["relation"] if r["id"] != page["id"]]
                for added in new - old:
                    rel = self.pages[added]["properties"].setdefault(other_prop, {"relation": []})
                    if page["id"] not in {r["id"] for r in rel["relation"]}:
                        rel["relation"].append({"id": page["id"]})
            page["properties"][name] = self._convert(value)
        page["last_edited_time"] = f"{NOW.isoformat()}#{self.writes}"

    def _materialize(self, page: dict) -> dict:
        out = copy.deepcopy(page)
        out["url"] = f"https://www.notion.so/{page['id'].replace('-', '')}"
        out.setdefault("last_edited_time", out["created_time"])
        if page["ds"] == DS["tasks"]:
            names = []
            for rel in page["properties"].get("關聯專案", {}).get("relation", []):
                sel = self.pages[rel["id"]]["properties"].get("專案類型", {}).get("select")
                if sel and sel["name"] not in names:
                    names.append(sel["name"])
            out["properties"]["專案類型"] = {"rollup": {"type": "array", "array": [
                {"type": "select", "select": {"name": n}} for n in names]}}
        return out

    # ---------- filter ----------
    def _match(self, page: dict, flt: dict | None) -> bool:
        if not flt:
            return True
        if "or" in flt:
            return any(self._match(page, f) for f in flt["or"])
        if "and" in flt:
            return all(self._match(page, f) for f in flt["and"])
        if "timestamp" in flt:
            return True
        prop = page["properties"].get(flt["property"], {})
        if "checkbox" in flt:
            return bool(prop.get("checkbox", False)) == flt["checkbox"]["equals"]
        if "relation" in flt:
            ids = [r["id"] for r in prop.get("relation", [])]
            cond = flt["relation"]
            if "contains" in cond:
                return cond["contains"] in ids
            if cond.get("is_empty"):
                return not ids
            if cond.get("is_not_empty"):
                return bool(ids)
        if "select" in flt:
            name = (prop.get("select") or {}).get("name")
            cond = flt["select"]
            if "equals" in cond:
                return name == cond["equals"]
            if cond.get("is_empty"):
                return name is None
            if cond.get("is_not_empty"):
                return name is not None
        if "date" in flt:
            start = ((prop.get("date") or {}).get("start")) or ""
            cond = flt["date"]
            if cond.get("is_empty"):
                return not start
            if cond.get("is_not_empty"):
                return bool(start)
            if "on_or_after" in cond:
                return bool(start) and start[:len(cond["on_or_after"])] >= cond["on_or_after"]
            if "on_or_before" in cond:
                return bool(start) and start[:len(cond["on_or_before"])] <= cond["on_or_before"]
            if "before" in cond:
                return bool(start) and start < cond["before"]
        raise NotImplementedError(f"假 Notion 不支援這個 filter：{flt}")

    # ---------- notion_api 介面 ----------
    async def query_data_source(self, data_source_id, filter_=None, sorts=None, limit=None):
        self.reads += 1
        rows = [self._materialize(p) for p in self.pages.values()
                if p["ds"] == data_source_id and not p["archived"] and self._match(p, filter_)]
        return rows[:limit] if limit else rows

    async def retrieve_page(self, page_id):
        self.reads += 1
        page = self.pages.get(page_id)
        return self._materialize(page) if page else None

    async def create_page(self, data_source_id, properties, children=None):
        self.writes += 1
        page_id = self.add(data_source_id, properties)
        self.write_log.append(("create", data_source_id))
        return self._materialize(self.pages[page_id])

    async def update_page(self, page_id, properties=None, archived=None):
        self.writes += 1
        self.write_log.append(("update", page_id))
        page = self.pages[page_id]
        if archived is not None:
            page["archived"] = archived
        self._write(page, properties or {})
        return self._materialize(page)

    async def retrieve_data_source(self, data_source_id):
        self.reads += 1
        if data_source_id == DS["tasks"]:
            props = {name: {"type": t} for name, t in TASK_SCHEMA.items()}
            props["任務狀態"]["select"] = {"options": [{"name": n} for n in self.status_options]}
            return {"properties": props}
        return {"properties": {}}

    async def retrieve_block_children(self, block_id):
        self.reads += 1
        return copy.deepcopy(self.bodies.get(block_id, []))


# ---------- 寫入格式 helper ----------
def _t(text):
    return {"title": [{"text": {"content": text}}]}


def _sel(name):
    return {"select": {"name": name} if name else None}


def _rel(ids):
    return {"relation": [{"id": i} for i in ids]}


def _d(value: datetime | None, has_time=False):
    if value is None:
        return {"date": None}
    return {"date": {"start": value.isoformat() if has_time else value.date().isoformat()}}


class Sim:
    """一個情境的世界：假 Notion＋藝人、專案、任務，和一組檢查結果。"""

    def __init__(self, notion: FakeNotion):
        self.n = notion
        self.state: dict = {}
        self.results: list[tuple[str, bool, str]] = []
        self.artists: list[str] = []
        self.artist_names: dict[str, str] = {}
        self.staff_calls: list[str] = []

    # ---------- 資料 ----------
    def make_artists(self, count: int) -> list[str]:
        start = len(self.artists)
        for i in range(start, start + count):
            name = f"藝人{i + 1:02d}"
            aid = self.n.add(DS["artists"], {"藝人名稱": _t(name), "Discord User ID": {"rich_text": [{"text": {"content": str(1000 + i)}}]},
                                             "合約狀態": _sel("已簽約")})
            self.artists.append(aid)
            self.artist_names[aid] = name
        return self.artists[start:]

    def project(self, project_type: str, artists: list[str]) -> str:
        return self.n.add(DS["projects"], {"專案名稱": _t(f"{project_type}專案"), "專案類型": _sel(project_type),
                                           "專案狀態": _sel("進行中"), "關聯藝人": _rel(artists)})

    def task(self, name: str, artists: list[str], *, project_type: str | None = "週練習", status: str | None = "進行中",
             visible=True, open_submit=True, deadline: datetime | None = NOW + timedelta(days=4), has_time=False,
             notified: datetime | None = None, staff: list[str] | None = None, body: str = "練習內容：每天 30 分鐘") -> str:
        props = {
            "任務名稱": _t(name), "任務狀態": _sel(status), "Discord 顯示": {"checkbox": visible},
            "是否開放提交": {"checkbox": open_submit}, "關聯藝人": _rel(artists),
            "提交期限": _d(deadline, has_time), "截止日": _d(deadline + timedelta(days=1) if deadline else None, has_time),
            "提醒規則": {"multi_select": [{"name": "1 天前"}]},
            "審核人員": _rel([self.staff_person("審核人")]), "相關同仁": _rel(staff or []),
        }
        if project_type:
            props["關聯專案"] = _rel([self.project(project_type, artists)])
        if notified:
            props["Discord 通知時間"] = {"date": {"start": notified.isoformat()}}
        page_id = self.n.add(DS["tasks"], props)
        if body:
            self.n.bodies[page_id] = [{"id": f"b-{page_id}", "type": "paragraph", "has_children": False,
                                       "paragraph": {"rich_text": [{"plain_text": body}]}}]
        return page_id

    def staff_person(self, name: str) -> str:
        for pid, page in self.n.pages.items():
            if page["ds"] == DS["people"] and page["properties"]["姓名 / 名稱"]["title"][0]["plain_text"] == name:
                return pid
        return self.n.add(DS["people"], {"姓名 / 名稱": _t(name), "身份類型": _sel("公司成員"),
                                         "Discord User ID": {"rich_text": [{"text": {"content": "9"}}]}})

    def prior_submission(self, task_id: str, artist: str, status: str, when: datetime, latest=True) -> str:
        name = f"{self.artist_names[artist]}｜{self.n.pages[task_id]['properties']['任務名稱']['title'][0]['plain_text']}｜{when:%m/%d %H:%M}"
        return self.n.add(DS["subs"], {"提交名稱": _t(name), "審核狀態": _sel(status), "提交藝人": _rel([artist]),
                                       "關聯任務": _rel([task_id]), "是否最新版": {"checkbox": latest},
                                       "提交時間": {"date": {"start": when.isoformat()}}})

    def set_task(self, task_id: str, props: dict) -> None:
        self.n._write(self.n.pages[task_id], props)

    # ---------- 動作（正式程式碼） ----------
    async def notify_staff(self, parent):
        self.staff_calls.append(parent.page_id)
        await repositories.mark_task_discord_notified(parent.page_id)

    def split_round(self):
        return asyncio.run(task_split.run_once(notify_staff=self.notify_staff, state=self.state))

    def get_task(self, task_id):
        return repositories._to_task(self.n._materialize(self.n.pages[task_id]))

    def children(self, parent_id):
        return asyncio.run(repositories.get_split_children(parent_id))

    def my_tasks(self, artist):
        return asyncio.run(repositories.get_discord_tasks_for_artist(artist))

    def active(self):
        return asyncio.run(repositories.get_active_tasks())

    def submit(self, artist: str, task_id: str, when: datetime) -> str:
        """藝人交件：record_folder_submission 寫 Notion 的那三步。"""
        task = self.get_task(task_id)
        art = next(a for a in asyncio.run(repositories.get_artists_by_ids([artist])))

        async def go():
            await repositories.mark_previous_submissions_not_latest(task.page_id)
            page = await repositories.create_submission(task, art, submit_type="檔案", link_url="https://drive/x",
                                                        content="2 個檔案", now=when)
            await repositories.set_task_under_review(task.page_id, page.get("url", ""))
            return page["id"]
        return asyncio.run(go())

    def review(self, submission_id: str, result: str) -> None:
        """/審核提交 送出：寫提交、改任務狀態、需修改給 3 天。"""
        from cogs.submissions import review_task_status_for_result

        sub = asyncio.run(repositories.get_submission(submission_id))

        async def go():
            await repositories.update_submission_review(submission_id, status=result, feedback="回饋",
                                                        reviewer="審核人", source="Discord", notified_at=NOW)
            for task_id in sub.task_page_ids:
                await repositories.update_task_status(task_id, review_task_status_for_result(result))
                await repositories.set_task_revision_deadline(
                    task_id, NOW + timedelta(days=3) if result != "通過" else None)
        asyncio.run(go())

    def overdue_ids(self, now: datetime) -> set[str]:
        """提醒 loop 會判成逾期（要改已逾期、要催）的任務。"""
        out = set()
        for t in self.active():
            if t.status == "已逾期" or not t.discord_visible:
                continue
            if repositories.OVERDUE_STAGE in repositories.compute_due_reminder_stages(t, now):
                out.add(t.page_id)
        return out

    def reviewable(self):
        return asyncio.run(repositories.get_reviewable_submissions())

    def resolve(self, task_id, artist):
        return asyncio.run(repositories.resolve_split_task(self.get_task(task_id), artist))

    # ---------- 檢查 ----------
    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.results.append((name, bool(ok), detail))

    def child_of(self, parent_id: str, artist: str):
        return next((c for c in self.children(parent_id)
                     if c.artist_page_ids == [artist] and c.status != "已封存"), None)

    def common_split_checks(self, parent_id: str, artists: list[str], *, dispatched: bool,
                            expected_status: dict[str, str] | None = None) -> None:
        """拆完一定要成立的事。"""
        kids = [c for c in self.children(parent_id) if c.status != "已封存"]
        unique = list(dict.fromkeys(artists))
        parent = self.get_task(parent_id)
        self.check("每位藝人一份子任務", sorted(c.artist_page_ids[0] for c in kids) == sorted(unique),
                   f"{len(kids)}/{len(unique)}")
        self.check("子任務只關聯一位藝人", all(len(c.artist_page_ids) == 1 for c in kids))
        self.check("子任務名稱＝母任務", all(c.name == parent.name for c in kids))
        self.check("子任務指回母任務", all(c.parent_task_page_ids == [parent_id] for c in kids))
        self.check("子任務期限、開放提交、顯示照母任務",
                   all(c.submission_deadline == parent.submission_deadline and c.open_for_submission == parent.open_for_submission
                       and c.discord_visible == parent.discord_visible and c.reminder_rules == parent.reminder_rules
                       and c.reviewer_page_ids == parent.reviewer_page_ids for c in kids))
        self.check("相關同仁不複製到子任務", all(not c.staff_page_ids for c in kids))
        self.check("已派發→子任務不重發；未派發→子任務待派發",
                   all((c.discord_notified_at is not None) == dispatched for c in kids))
        if expected_status:
            wrong = {self.artist_names[a]: (c.status, expected_status[a]) for a in unique
                     if (c := self.child_of(parent_id, a)) and c.status != expected_status[a]}
            self.check("子任務狀態照那位藝人的交件", not wrong, str(wrong))
        self.check("子任務讀得到母任務內頁",
                   all(asyncio.run(repositories.get_task(c.page_id)).description for c in kids[:2]))
        self.check("母任務不在 /任務總覽", parent_id not in {t.page_id for t in self.active()})
        views_ok = True
        for a in unique:
            mine = [t for t in self.my_tasks(a) if t.name == parent.name]
            if len(mine) != 1 or mine[0].page_id == parent_id or mine[0].artist_page_ids != [a]:
                views_ok = False
        self.check("每位藝人的 /我的任務 只看到自己那一份", views_ok)
        stale_ok = all(self.resolve(parent_id, a).artist_page_ids == [a] for a in unique[:3])
        self.check("舊的共用任務卡按鈕導到自己那份", stale_ok)
        pending, _ = task_notifications.find_dispatch_tasks(self.active(), {})
        pending_ids = {t.page_id for t in pending}
        kid_ids = {c.page_id for c in kids}
        self.check("派發挑選：母任務不派", parent_id not in pending_ids)
        self.check("派發挑選：子任務" + ("不重發" if dispatched else "各派一次"),
                   (pending_ids & kid_ids) == (set() if dispatched else kid_ids))

    def idempotent_round(self) -> None:
        before = self.n.writes
        self.split_round()
        self.check("再跑一輪沒有任何寫入（不重複建）", self.n.writes == before, f"多寫 {self.n.writes - before} 次")


# ======================================================================
# 54 個情境
# ======================================================================

def fresh_weekly(n: int, *, lifecycle=True) -> Callable[[Sim], None]:
    def run(s: Sim):
        arts = s.make_artists(n)
        tid = s.task(f"12/6（日）week1 周練習（{n} 人）", arts)
        reads0, writes0 = s.n.reads, s.n.writes
        s.split_round()
        s.check(f"{n} 人一次拆完的 Notion 寫入次數合理", s.n.writes - writes0 <= n + 3,
                f"寫 {s.n.writes - writes0} 次、讀 {s.n.reads - reads0} 次，約 {(s.n.writes - writes0 + s.n.reads - reads0) / 3:.0f} 秒")
        s.common_split_checks(tid, arts, dispatched=False, expected_status={a: "進行中" for a in arts})
        s.check("母任務未派發→標成已派發（只通知同仁一次）", s.get_task(tid).discord_notified_at is not None)
        s.idempotent_round()
        if lifecycle:
            run_lifecycle(s, tid, arts)
    return run


def run_lifecycle(s: Sim, tid: str, arts: list[str]) -> None:
    """交件、審核、需修改重交、逾期、全部通過。"""
    order = arts[::-1]
    last = order[-1]
    subs: dict[str, str] = {}
    blocked = False
    for i, a in enumerate(order[:-1]):
        child = s.child_of(tid, a)
        subs[a] = s.submit(a, child.page_id, NOW + timedelta(hours=i))
        # 交完之後，還沒交的每一位都還能交
        for other in order[i + 1:]:
            mine = [t for t in s.my_tasks(other) if t.page_id == s.child_of(tid, other).page_id]
            if not mine or not repositories.is_task_submittable(mine[0]):
                blocked = True
    s.check("一人交件不擋其他人（逐一交件時每次檢查）", not blocked)
    s.check("交件的人自己那份變待審核", all(s.child_of(tid, a).status == "待審核" for a in order[:-1]))
    rv = s.reviewable()
    mine_rv = [x for x in rv if x.task_page_ids and s.get_task(x.task_page_ids[0]).parent_task_page_ids == [tid]]
    s.check("審核清單每人一筆最新版", len(mine_rv) == len(order) - 1, f"{len(mine_rv)} 筆")
    from cogs.submissions import review_option_description
    s.check("審核清單小字第一個是藝人名字",
            all(review_option_description(x).startswith(s.artist_names[x.artist_page_ids[0]]) for x in mine_rv))
    fixer, second = order[0], order[1]
    s.review(subs[fixer], "需修改")
    s.review(subs[second], "需修改")
    # 需修改之後，另一位被退件的人先重交（以前別人一交就把整份蓋回待審核）
    s.submit(second, s.child_of(tid, second).page_id, NOW + timedelta(hours=30))
    fixer_child = s.child_of(tid, fixer)
    s.check("需修改的人不會被別人的交件蓋掉", fixer_child.status == "需修改")
    s.check("需修改的人可以重交", repositories.is_task_submittable(fixer_child))
    s.check("需修改的人有修改期限", fixer_child.revision_deadline is not None)
    resub = s.submit(fixer, fixer_child.page_id, NOW + timedelta(hours=31))
    fixer_subs = [x for x in asyncio.run(repositories.get_submissions_for_task(fixer_child.page_id))]
    s.check("重交後只有新的那筆是最新版", [x.page_id for x in fixer_subs if x.latest] == [resub])
    others_latest = all(any(x.latest for x in asyncio.run(repositories.get_submissions_for_task(s.child_of(tid, a).page_id)))
                        for a in order[2:-1])
    s.check("重交不影響別人的最新版", others_latest)
    # 逾期：最後一位沒交
    deadline = s.get_task(tid).submission_deadline
    overdue = s.overdue_ids(deadline + timedelta(days=2))
    last_child = s.child_of(tid, last).page_id
    s.check("過期只判沒交的那一位", last_child in overdue and tid not in overdue
            and not (overdue & {s.child_of(tid, a).page_id for a in order[:-1]}), f"{len(overdue)} 份")
    # 全部通過
    for a in order[:-1]:
        latest = [x for x in asyncio.run(repositories.get_submissions_for_task(s.child_of(tid, a).page_id)) if x.latest]
        s.review(latest[0].page_id, "通過")
    late = s.submit(last, last_child, deadline + timedelta(days=2))
    s.review(late, "通過")
    s.split_round()
    s.check("全部子任務通過→母任務已完成", s.get_task(tid).status == "已完成")


def course_homework_open_later(n: int):
    def run(s: Sim):
        arts = s.make_artists(n)
        tid = s.task(f"表藝課作業（{n} 人）", arts, project_type="課程培訓", open_submit=False)
        s.split_round()
        s.common_split_checks(tid, arts, dispatched=False)
        s.check("還沒開放→子任務也還沒開放", all(not c.open_for_submission for c in s.children(tid)))
        s.set_task(tid, {"是否開放提交": {"checkbox": True}})
        s.split_round()
        s.check("母任務勾開放提交→每份子任務都開放", all(c.open_for_submission for c in s.children(tid)))
        s.check("課程作業過期不判逾期", not s.overdue_ids(NOW + timedelta(days=10)) & {c.page_id for c in s.children(tid)})
    return run


def stuck_with_prior(n: int, double: bool = False):
    def run(s: Sim):
        arts = s.make_artists(n)
        tid = s.task(f"11/30 製作課作業（{n} 人）", arts, project_type="課程培訓", status="待審核",
                     notified=NOW - timedelta(days=10))
        plan = ["待審核", "需修改", "通過", "退回"]
        expected: dict[str, str] = {}
        newest: dict[str, str] = {}
        for i, a in enumerate(arts):
            if i < len(plan):
                if double and i == 1:
                    s.prior_submission(tid, a, "需修改", NOW - timedelta(days=5), latest=False)
                newest[a] = s.prior_submission(tid, a, plan[i], NOW - timedelta(days=3 - i * 0.1), latest=(i != 1))
                expected[a] = task_split._STATUS_FROM_REVIEW[plan[i]]
            else:
                expected[a] = "進行中"
        s.split_round()
        s.common_split_checks(tid, arts, dispatched=True, expected_status=expected)
        moved = all(set(x.task_page_ids) == {s.child_of(tid, x.artist_page_ids[0]).page_id}
                    for x in asyncio.run(repositories.get_all_submissions())
                    if x.artist_page_ids and x.artist_page_ids[0] in arts)
        s.check("舊交件全部接到各自的子任務", moved)
        s.check("母任務底下不再掛交件", not asyncio.run(repositories.get_submissions_for_task(tid)))
        latest_ok = all([x.page_id for x in asyncio.run(repositories.get_submissions_for_task(s.child_of(tid, a).page_id)) if x.latest]
                        == [newest[a]] for a in newest)
        s.check("每人只有自己最新一筆是最新版（被蓋掉的恢復）", latest_ok)
        s.check("母任務 待審核→進行中", s.get_task(tid).status == "進行中")
        s.check("需修改的人可以重交", repositories.is_task_submittable(s.child_of(tid, arts[1])))
        s.check("沒交過的人可以交", all(repositories.is_task_submittable(s.child_of(tid, a)) for a in arts[4:]))
        s.idempotent_round()
    return run


def edit_scenario(kind: str, n: int = 8):
    def run(s: Sim):
        arts = s.make_artists(n)
        tid = s.task(f"週練習・{kind}（{n} 人）", arts, notified=NOW - timedelta(days=1))
        s.split_round()
        s.common_split_checks(tid, arts, dispatched=True)
        kids = {a: s.child_of(tid, a) for a in arts}
        if kind == "改期限":
            new = NOW + timedelta(days=9)
            s.set_task(tid, {"提交期限": _d(new)})
            s.split_round()
            s.check("母任務改期限→每份子任務跟著改", all(s.child_of(tid, a).submission_deadline.date() == new.date() for a in arts))
        elif kind == "單人延期不被蓋":
            special = NOW + timedelta(days=12)
            s.set_task(kids[arts[0]].page_id, {"提交期限": _d(special)})
            s.set_task(tid, {"提醒規則": {"multi_select": [{"name": "當天"}]}})
            s.split_round()
            s.check("只改一份子任務的期限，母任務改別的欄位時不會蓋回去",
                    s.child_of(tid, arts[0]).submission_deadline.date() == special.date())
            s.check("母任務改的提醒規則有同步", all(s.child_of(tid, a).reminder_rules == ["當天"] for a in arts))
        elif kind == "改名":
            s.set_task(tid, {"任務名稱": _t("週練習（改名）")})
            s.split_round()
            s.check("母任務改名→子任務同名", all(s.child_of(tid, a).name == "週練習（改名）" for a in arts))
        elif kind == "加 3 人":
            new = s.make_artists(3)
            s.set_task(tid, {"關聯藝人": _rel(arts + new)})
            s.split_round()
            added = [s.child_of(tid, a) for a in new]
            s.check("新加的人各補一份", all(added))
            s.check("新加的人沒收過卡→要派發", all(c.discord_notified_at is None for c in added if c))
            pending, _ = task_notifications.find_dispatch_tasks(s.active(), {})
            s.check("派發只送新加的人", {t.page_id for t in pending} == {c.page_id for c in added if c})
        elif kind == "拿掉 2 人":
            s.set_task(tid, {"關聯藝人": _rel(arts[2:])})
            s.split_round()
            s.check("拿掉的人那份改已封存", all(s.get_task(kids[a].page_id).status == "已封存" for a in arts[:2]))
            def shown(a):  # /我的任務 畫面上的分區（已封存不顯示）
                buckets = repositories.classify_tasks_for_display(s.my_tasks(a), NOW)
                return [t for group in buckets.values() for t in group if t.name.startswith("週練習")]
            s.check("拿掉的人 /我的任務 畫面看不到", all(not shown(a) for a in arts[:2]))
            s.check("其他人畫面照樣看得到自己那份", all(len(shown(a)) == 1 for a in arts[2:]))
            s.check("其他人不受影響", all(s.child_of(tid, a).status == "進行中" for a in arts[2:]))
        elif kind == "拿掉再加回":
            s.set_task(tid, {"關聯藝人": _rel(arts[1:])})
            s.split_round()
            s.set_task(tid, {"關聯藝人": _rel(arts)})
            s.split_round()
            back = s.child_of(tid, arts[0])
            s.check("加回來的人拿到一份新的（不是停在已封存）", back is not None and back.status == "進行中")
            s.check("加回來的人要重新派發", back is not None and back.discord_notified_at is None)
        elif kind == "重送":
            s.set_task(tid, {"重送通知": {"checkbox": True}})
            s.split_round()
            flags = [s.n.pages[kids[a].page_id]["properties"].get("重送通知", {}).get("checkbox") for a in arts]
            s.check("母任務重送→每份子任務都勾重送", all(flags))
            s.check("母任務的重送勾回去", not s.n.pages[tid]["properties"]["重送通知"]["checkbox"])
            s.check("批次重送查得到子任務、查不到母任務",
                    {t.page_id for t in asyncio.run(repositories.get_tasks_flagged_for_resend())} == {kids[a].page_id for a in arts})
        elif kind == "取消顯示":
            s.set_task(tid, {"Discord 顯示": {"checkbox": False}})
            s.split_round()
            s.check("母任務取消 Discord 顯示→子任務都收回", all(not s.child_of(tid, a).discord_visible for a in arts))
            s.check("藝人看不到了", all(not [t for t in s.my_tasks(a) if t.name.startswith("週練習")] for a in arts))
        elif kind == "狀態檔遺失":
            special = NOW + timedelta(days=12)
            s.set_task(kids[arts[0]].page_id, {"提交期限": _d(special)})
            s.state.clear()
            s.split_round()
            s.check("狀態檔遺失：第一次看到不推，不蓋掉個別期限",
                    s.child_of(tid, arts[0]).submission_deadline.date() == special.date())
            s.set_task(tid, {"截止日": _d(NOW + timedelta(days=20))})
            s.split_round()
            s.check("之後母任務改截止日照樣同步", all(s.child_of(tid, a).end.date() == (NOW + timedelta(days=20)).date() for a in arts))
        elif kind == "有時間的期限":
            when = datetime(2026, 12, 6, 23, 59, tzinfo=TZ)
            s.set_task(tid, {"提交期限": _d(when, has_time=True)})
            s.split_round()
            c = s.child_of(tid, arts[0])
            s.check("帶時間的期限照原樣同步（含幾點）", c.submission_deadline == when and c.submission_deadline_has_time)
        s.idempotent_round()
    return run


def staff_scenario(dispatched: bool, n: int = 6):
    def run(s: Sim):
        arts = s.make_artists(n)
        staff = [s.staff_person("小葳")]
        tid = s.task(f"週練習・相關同仁（{n} 人）", arts, staff=staff, notified=NOW - timedelta(days=1) if dispatched else None)
        s.split_round()
        s.common_split_checks(tid, arts, dispatched=dispatched)
        s.check("相關同仁通知次數" + ("＝0（已派發過）" if dispatched else "＝1"), len(s.staff_calls) == (0 if dispatched else 1))
        s.split_round()
        s.check("再一輪不會再通知同仁", len(s.staff_calls) == (0 if dispatched else 1))
    return run


def not_split(kind: str, n: int = 6):
    def run(s: Sim):
        arts = s.make_artists(n)
        opts = dict(
            上課時段=dict(project_type="課程培訓", open_submit=False, deadline=None),
            行程=dict(project_type="月度排程 （行程）", open_submit=False, deadline=None),
            公司人員排程=dict(project_type="公司人員排程", open_submit=False, deadline=None),
            已完成=dict(status="已完成"),
            週練習沒期限也沒開放=dict(open_submit=False, deadline=None),
        )[kind]
        tid = s.task(f"不拆・{kind}（{n} 人）", arts, **opts)
        s.split_round()
        s.check("沒有建任何子任務", not s.children(tid))
        if kind != "已完成":
            s.check("每位藝人照舊看得到這一份", all(any(t.page_id == tid for t in s.my_tasks(a)) for a in arts))
            s.check("/任務總覽 照舊列出", tid in {t.page_id for t in s.active()})
    return run


def size_scenario(n: int):
    return fresh_weekly(n, lifecycle=False)


def single_artist(s: Sim):
    a = s.make_artists(1)
    tid = s.task("只有一位藝人的作業", a)
    s.split_round()
    s.check("一位藝人不拆", not s.children(tid))
    s.check("照舊看得到", any(t.page_id == tid for t in s.my_tasks(a[0])))


def draft_then_visible(s: Sim):
    arts = s.make_artists(7)
    tid = s.task("草稿共用作業（7 人）", arts, visible=False)
    s.split_round()
    s.check("草稿（沒勾 Discord 顯示）不拆", not s.children(tid))
    s.check("草稿藝人看不到", all(not any(t.page_id == tid for t in s.my_tasks(a)) for a in arts))
    s.set_task(tid, {"Discord 顯示": {"checkbox": True}})
    s.split_round()
    s.common_split_checks(tid, arts, dispatched=False)


def duplicate_artists(s: Sim):
    arts = s.make_artists(6)
    tid = s.task("關聯藝人重複選到（6 人＋2 重複）", arts + arts[:2])
    s.split_round()
    s.common_split_checks(tid, arts, dispatched=False)


def parent_overdue(s: Sim):
    arts = s.make_artists(8)
    tid = s.task("已逾期的共用作業（8 人）", arts, status="已逾期", deadline=NOW - timedelta(days=2),
                 notified=NOW - timedelta(days=9))
    s.prior_submission(tid, arts[0], "待審核", NOW - timedelta(days=1))
    expected = {a: "已逾期" for a in arts}
    expected[arts[0]] = "待審核"
    s.split_round()
    s.common_split_checks(tid, arts, dispatched=True, expected_status=expected)
    s.check("已逾期的人照樣可以交", all(repositories.is_task_submittable(s.child_of(tid, a)) for a in arts[1:]))


def parent_status_variant(status: str, prior: str | None, n: int):
    def run(s: Sim):
        arts = s.make_artists(n)
        tid = s.task(f"母任務是{status or '空白'}（{n} 人）", arts, status=status, notified=NOW - timedelta(days=3))
        expected = {a: "進行中" for a in arts}
        if prior:
            s.prior_submission(tid, arts[0], prior, NOW - timedelta(days=1))
            expected[arts[0]] = task_split._STATUS_FROM_REVIEW[prior]
        s.split_round()
        s.common_split_checks(tid, arts, dispatched=True, expected_status=expected)
    return run


def publish_type(s: Sim):
    arts = s.make_artists(5)
    tid = s.task("12/24 聖誕合拍（發文，5 人）", arts, project_type="月度排程 （發文）")
    s.split_round()
    s.common_split_checks(tid, arts, dispatched=False)


def homework_name_no_project(s: Sim):
    arts = s.make_artists(6)
    tid = s.task("自由作業：寫一段 hook（6 人）", arts, project_type=None, open_submit=False)
    s.split_round()
    s.common_split_checks(tid, arts, dispatched=False)


def allowlist(include: bool):
    def run(s: Sim):
        arts = s.make_artists(9)
        tid = s.task("分批上線（9 人）", arts)
        other = "ffffffff00004000800000000000ffff"
        s.mp.setattr(config, "TENANT", dataclasses.replace(
            config.TENANT, task_split_only_task_ids=(tid.replace("-", ""),) if include else (other,)))
        s.split_round()
        if include:
            s.common_split_checks(tid, arts, dispatched=False)
        else:
            s.check("不在名單的不拆", not s.children(tid))
            s.check("不在名單的照舊看得到、不被藏", all(any(t.page_id == tid for t in s.my_tasks(a)) for a in arts))
    return run


def ten_people_heavy(s: Sim):
    """10 人：交件順序打亂、兩個人需修改、重交、最後一人逾期再補交。"""
    arts = s.make_artists(10)
    tid = s.task("12/13 week2 周練習（10 人，完整流程）", arts)
    s.split_round()
    s.common_split_checks(tid, arts, dispatched=False)
    run_lifecycle(s, tid, arts)


def stale_card_after_done(s: Sim):
    arts = s.make_artists(7)
    tid = s.task("舊卡片導向（7 人）", arts, notified=NOW - timedelta(days=2))
    s.prior_submission(tid, arts[0], "通過", NOW - timedelta(days=1))
    s.split_round()
    s.common_split_checks(tid, arts, dispatched=True,
                          expected_status={a: ("已完成" if a == arts[0] else "進行中") for a in arts})
    done = s.resolve(tid, arts[0])
    s.check("自己那份已結案，舊卡片還是導到自己那份（不落回母任務）",
            done.page_id != tid and done.artist_page_ids == [arts[0]] and done.status == "已完成")


def all_passed_already(s: Sim):
    arts = s.make_artists(6)
    tid = s.task("全員已通過的舊作業（6 人）", arts, status="待審核", notified=NOW - timedelta(days=5))
    for i, a in enumerate(arts):
        s.prior_submission(tid, a, "通過", NOW - timedelta(days=4, hours=-i))
    s.split_round()
    s.common_split_checks(tid, arts, dispatched=True, expected_status={a: "已完成" for a in arts})
    s.check("全部子任務已完成→母任務直接已完成", s.get_task(tid).status == "已完成")
    s.check("母任務結案後不再處理", not s.split_round())


def _kid_status(s: Sim, tid: str) -> dict[str, str | None]:
    """每位藝人那份子任務目前的狀態（含已取消、已封存）。"""
    return {c.artist_page_ids[0]: c.status for c in s.children(tid)}


def parent_closed(status: str, n: int):
    """營運把母任務改成已取消／已封存：還開著的子任務跟著改；已完成的不動；藝人那邊全部停。"""
    def run(s: Sim):
        arts = s.make_artists(n)
        tid = s.task(f"母任務{status}（{n} 人）", arts, notified=NOW - timedelta(days=1))
        s.prior_submission(tid, arts[0], "通過", NOW - timedelta(hours=5))
        s.prior_submission(tid, arts[1], "待審核", NOW - timedelta(hours=3))
        s.split_round()
        s.set_task(tid, {"任務狀態": _sel(status)})
        s.split_round()
        kids = _kid_status(s, tid)
        s.check(f"還開著的子任務跟著改{status}", all(kids[a] == status for a in arts[1:]), str(kids))
        s.check("已完成的那份不動", kids[arts[0]] == "已完成")
        s.check("藝人 /我的任務 畫面看不到", all(not [
            t for group in repositories.classify_tasks_for_display(s.my_tasks(a), NOW).values()
            for t in group if t.name.startswith("母任務")] for a in arts))
        s.check("不再判逾期", not (s.overdue_ids(NOW + timedelta(days=10)) & {c.page_id for c in s.children(tid)}))
        pending, _ = task_notifications.find_dispatch_tasks(s.active(), {})
        s.check("不再派發", not ({t.page_id for t in pending} & {c.page_id for c in s.children(tid)}))
        s.idempotent_round()
        kid = next(c for c in s.children(tid) if c.artist_page_ids == [arts[2]])
        s.set_task(kid.page_id, {"任務狀態": _sel("進行中")})
        s.split_round()
        s.check("營運之後自己打開某一份，不會被再關掉", s.get_task(kid.page_id).status == "進行中")
    return run


def no_cancel_option(s: Sim):
    """LURASUPA 的任務狀態沒有「已取消」：查詢不能帶它（Notion 會回 400），封存照樣連動。"""
    s.n.status_options.remove("已取消")
    arts = s.make_artists(5)
    tid = s.task("沒有已取消選項（5 人）", arts, notified=NOW - timedelta(days=1))
    s.split_round()
    seen = []
    real = s.n._match

    def strict(page, flt):
        if flt and "select" in flt and flt["select"].get("equals") not in (None, *s.n.status_options):
            seen.append(flt["select"]["equals"])
        return real(page, flt)
    s.mp.setattr(s.n, "_match", strict)
    s.set_task(tid, {"任務狀態": _sel("已封存")})
    s.split_round()
    s.check("查詢沒有帶 Notion 上不存在的選項", not seen, str(seen))
    s.check("母任務封存→子任務跟著封存", all(v == "已封存" for v in _kid_status(s, tid).values()))
    s.set_task(tid, {"任務狀態": _sel("進行中")})
    s.split_round()
    s.check("改回進行中→恢復", all(v == "進行中" for v in _kid_status(s, tid).values()), str(_kid_status(s, tid)))


def parent_reopened(s: Sim):
    """取消 → 改封存 → 改回進行中：跟著關掉的子任務恢復原本的狀態，之後照常運作。"""
    arts = s.make_artists(6)
    tid = s.task("母任務改回來（6 人）", arts, notified=NOW - timedelta(days=1))
    s.prior_submission(tid, arts[0], "通過", NOW - timedelta(hours=6))
    s.prior_submission(tid, arts[1], "需修改", NOW - timedelta(hours=5))
    s.prior_submission(tid, arts[2], "待審核", NOW - timedelta(hours=4))
    s.split_round()
    before = _kid_status(s, tid)
    s.set_task(tid, {"任務狀態": _sel("已取消")})
    s.split_round()
    s.set_task(tid, {"任務狀態": _sel("已封存")})
    s.split_round()
    s.check("先取消再封存：子任務維持已取消", all(
        v == "已取消" for a, v in _kid_status(s, tid).items() if a != arts[0]))
    s.set_task(tid, {"任務狀態": _sel("進行中")})
    s.split_round()
    after = _kid_status(s, tid)
    s.check("母任務改回來：每份恢復原本的狀態", after == before, f"{before} → {after}")
    s.check("恢復後母任務是進行中（不會因為全部結案被改成已完成）", s.get_task(tid).status == "進行中")
    s.common_split_checks(tid, arts, dispatched=True, expected_status=before)
    s.idempotent_round()
    s.set_task(tid, {"截止日": _d(NOW + timedelta(days=15))})
    s.split_round()
    s.check("恢復後母任務改期限照樣同步（已完成那份不動）",
            all(s.child_of(tid, a).end.date() == (NOW + timedelta(days=15)).date() for a in arts[1:]))


SCENARIOS: list[tuple[str, Callable[[Sim], None]]] = [
    *[(f"新的周練習 {n} 人：拆分＋交件＋審核＋逾期＋結案", fresh_weekly(n)) for n in (5, 6, 7, 8, 9, 10)],
    *[(f"課程作業 {n} 人：先派發、後開放", course_homework_open_later(n)) for n in (5, 8, 10)],
    *[(f"卡住的舊作業 {n} 人：已有交件、待審核／需修改／通過／退回", stuck_with_prior(n)) for n in (5, 7, 10)],
    *[(f"卡住的舊作業 {n} 人：同一人交過兩次", stuck_with_prior(n, double=True)) for n in (6, 9)],
    *[(f"拆完後{kind}", edit_scenario(kind, n)) for kind, n in (
        ("改期限", 10), ("單人延期不被蓋", 8), ("改名", 6), ("加 3 人", 7), ("拿掉 2 人", 8),
        ("拿掉再加回", 5), ("重送", 9), ("取消顯示", 6), ("狀態檔遺失", 7), ("有時間的期限", 5))],
    ("有相關同仁、新派發（6 人）", staff_scenario(False)),
    ("有相關同仁、已派發（6 人）", staff_scenario(True)),
    ("關聯藝人重複選到", duplicate_artists),
    ("草稿→勾 Discord 顯示才拆（7 人）", draft_then_visible),
    *[(f"不拆：{kind}（{n} 人）", not_split(kind, n)) for kind, n in (
        ("上課時段", 8), ("行程", 6), ("公司人員排程", 5), ("已完成", 6), ("週練習沒期限也沒開放", 7))],
    ("不拆：只有一位藝人", single_artist),
    *[(f"最少人數 {n} 人", size_scenario(n)) for n in (2, 3, 4)],
    ("母任務已逾期（8 人，1 人已交）", parent_overdue),
    ("母任務待審核（10 人，1 人待審核）", parent_status_variant("待審核", "待審核", 10)),
    ("母任務需修改（5 人，1 人需修改）", parent_status_variant("需修改", "需修改", 5)),
    ("母任務狀態空白（6 人）", parent_status_variant(None, None, 6)),
    ("母任務已通過 1 人（7 人）", parent_status_variant("進行中", "通過", 7)),
    ("發文類共用（5 人）", publish_type),
    ("沒有專案、名稱有「作業」（6 人）", homework_name_no_project),
    ("分批上線：在名單內（9 人）", allowlist(True)),
    ("分批上線：不在名單（9 人）", allowlist(False)),
    ("10 人完整流程（打亂順序）", ten_people_heavy),
    ("舊卡片：自己那份已結案（7 人）", stale_card_after_done),
    ("全員已通過的舊作業（6 人）", all_passed_already),
    ("有相關同仁、新派發（10 人）", staff_scenario(False, 10)),
    ("母任務改已取消（8 人，1 人已完成、1 人待審核）", parent_closed("已取消", 8)),
    ("母任務改已封存（5 人）", parent_closed("已封存", 5)),
    ("母任務取消→封存→改回進行中（6 人）", parent_reopened),
    ("任務狀態沒有「已取消」選項（5 人，正式環境）", no_cancel_option),
]
assert len(SCENARIOS) == 54, len(SCENARIOS)


def make_sim(mp) -> Sim:
    fake = FakeNotion()
    for name in ("query_data_source", "retrieve_page", "create_page", "update_page",
                 "retrieve_data_source", "retrieve_block_children"):
        mp.setattr(notion_api, name, getattr(fake, name))
    for key, attr in (("tasks", "DS_TASKS"), ("subs", "DS_SUBMISSIONS"), ("artists", "DS_ARTISTS"),
                      ("projects", "DS_PROJECTS"), ("people", "DS_PEOPLE"), ("audit", "DS_AUDIT_LOG")):
        mp.setattr(config, attr, DS[key])
    mp.setattr(config, "TENANT", dataclasses.replace(
        config.TENANT, task_split_enabled=True, task_split_only_task_ids=(),
        ds_tasks=DS["tasks"], ds_submissions=DS["subs"], ds_artists=DS["artists"],
        ds_projects=DS["projects"], ds_people=DS["people"], ds_audit_log=DS["audit"]))

    async def no_audit(**kwargs):
        return None
    mp.setattr(audit, "log_event", no_audit)
    repositories._task_description_cache.clear()
    repositories._task_status_options_cache.clear()
    if hasattr(repositories, "_impact_context_cache"):
        repositories._impact_context_cache.clear()
    sim = Sim(fake)
    sim.mp = mp
    return sim


@pytest.mark.parametrize("title,scenario", SCENARIOS, ids=[t for t, _ in SCENARIOS])
def test_scenario(monkeypatch, title, scenario):
    sim = make_sim(monkeypatch)
    scenario(sim)
    failed = [(name, detail) for name, ok, detail in sim.results if not ok]
    assert sim.results, "情境沒有做任何檢查"
    assert not failed, failed


def _report() -> int:
    import tempfile

    total_checks = failed_checks = 0
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        for i, (title, scenario) in enumerate(SCENARIOS, 1):
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(notification_log, "STATE_PATH", Path(tmp) / f"log{i}.json")
                mp.setattr(task_split, "STATE_PATH", Path(tmp) / f"split{i}.json")
                notification_log.reset_for_tests()
                sim = make_sim(mp)
                try:
                    scenario(sim)
                    error = ""
                except Exception as exc:  # 報表模式：情境本身炸掉也記下來
                    error = f"{type(exc).__name__}: {exc}"
                bad = [(n, d) for n, ok, d in sim.results if not ok]
                total_checks += len(sim.results)
                failed_checks += len(bad) + (1 if error else 0)
                extra = next((d for n, ok, d in sim.results if "寫入次數" in n), "")
                rows.append((i, title, len(sim.results), bad, error, extra))
    for i, title, count, bad, error, extra in rows:
        mark = "✅" if not bad and not error else "❌"
        print(f"{mark} {i:02d}. {title}｜{count} 項檢查" + (f"｜{extra}" if extra else ""))
        for name, detail in bad:
            print(f"      ✗ {name} {detail}")
        if error:
            print(f"      ✗ 例外：{error}")
    print(f"\n共 {len(rows)} 個情境、{total_checks} 項檢查，失敗 {failed_checks} 項。")
    return 1 if failed_checks else 0


if __name__ == "__main__":
    raise SystemExit(_report())
