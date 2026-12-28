"""小律：藝人在 Discord 用自然語言查會議／課程紀錄（M6-06）與自己的任務（M6-03）。"""
import asyncio
import logging
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from cogs import channel_guard, ui_text
from services import (
    course_intent, course_qa, notification_log, repositories, ritsu_chat, ritsu_memory, ritsu_voice, task_query,
)
from services.permissions import is_admin
from services.notion_links import strip_notion_links

logger = logging.getLogger(__name__)
_THREAD_STATE_PATH = Path(".state/course_qa_threads.json")
_MEMORY_STATE_PATH = Path(".state/course_qa_memory.json")
_PANEL_STATE_PATH = Path(".state/xiaolu_panel.json")
START_BUTTON_ID = "xiaolu:start"
# 頻道置頂的入口說明。2026-10-18：藝人在頻道公開發問時，bot 刪除前那一兩秒（與通知預覽）
# 大家都看得到，所以入口改成按鈕，問題從頭到尾只出現在本人的私人討論串。
def _submit_channel() -> str:
    """交件的地方：有設定任務查詢入口就給可點的頻道連結。"""
    return f"<#{config.TASK_CHANNEL_ID}>" if config.TASK_CHANNEL_ID else "`任務查詢入口`"


def panel_text() -> str:
    # M6-07：小律的口吻（M3-30）
    return (
        "🤖 **小律｜查任務的地方**\n\n"
        "大家好，我是小律！在這裡可以問小律**你自己任務的細節**：\n"
        "・這週／下週有什麼任務、還有哪些沒交\n"
        "・某個任務要做什麼、要交什麼形式、什麼時候截止\n\n"
        "👉 按「💬 開始問小律」，進入**只有你和公司管理員看得到**的討論串，直接打字問。\n"
        "討論串收起來了？再按一次就能回到原本的對話。查任務或交作業請到任務查詢入口用 `/我的任務`。\n\n"
        "📤 **要交作業、按「收到任務」，不是在這裡喔**\n"
        f"請到 {_submit_channel()} 打 `/我的任務`。小律在這裡只能幫你查，不能幫你交。\n\n"
        "⚠️ 請不要直接在這個頻道打字，這裡大家都看得到。"
    )


def submit_help_text() -> str:
    """問到怎麼交件時接在回答後面（2026-11-08）：步驟和按鈕名稱照藝人實際看到的。"""
    return (
        f"📤 **交作業的方法**：到 {_submit_channel()} 打 `/我的任務` → 按「提交任務」→ 選那一筆，"
        "小律會給你一個 Drive 資料夾，檔案傳進去後按「我已上傳到 Drive」就完成了。"
    )


def thread_welcome() -> str:
    # 控方是管理員、看得到所有私人討論串，不能跟藝人說只有他看得到（2026-11-08）
    return (
        "👋 歡迎！這裡只有你和公司管理員看得到，想問小律什麼直接打字就好，例如：\n"
        "・「這週有什麼任務」「我還有哪些沒交」\n"
        "・「第 2 個的詳細內容」\n"
        "・「week4 聽力要做幾題」\n\n"
        f"📤 要交作業請到 {_submit_channel()} 打 `/我的任務`。"
    )
_DISCORD_MESSAGE_LIMIT = 1900
TASK_ONLY_HELP = (
    "🤖 **小律**\n\n"
    "小律可以幫你查自己的任務，這樣問就好：\n"
    "・「這週有什麼任務」「下週要交什麼」「11 月有什麼行程」\n"
    "・「我還有哪些沒交」\n"
    "・「第 2 個的詳細內容」，或直接講任務名稱\n"
    "・「week4 聽力要做幾題」「要用什麼格式交」\n\n"
    "要交件或按「收到任務」，請用 `/我的任務`。"
)
TASK_LIST_FOOTER = (
    "想看哪一筆的內容，跟小律說「第 2 個」或直接講任務名稱就好。"
    "要交件或按「收到任務」，請用 `/我的任務`。"
)


def _query_facts(scope: str, selected: list, now: datetime, pending_only: bool) -> ritsu_voice.QueryFacts:
    """清單上小律那一句用的數字（M6-07）：不含名字、任務名稱、藝人問的原句。"""
    def due_soon(task) -> bool:
        deadline, _ = repositories.task_action_deadline(task)
        return bool(deadline and task.status not in ("已逾期", "待審核") and 0 <= (deadline - now).total_seconds() <= 3 * 86400)

    return ritsu_voice.QueryFacts(
        scope=scope, total=len(selected), pending_only=pending_only,
        overdue=sum(1 for t in selected if t.status == "已逾期"),
        due_soon=sum(1 for t in selected if due_soon(t)),
        needs_fix=sum(1 for t in selected if t.status == "需修改"),
        in_review=sum(1 for t in selected if t.status == "待審核"),
    )


def can_artist_use_ai(artist: repositories.Artist) -> bool:
    return artist.status not in repositories.INACTIVE_ARTIST_STATUSES


def _sanitize_memory(value: dict) -> dict:
    """只保留檢索狀態，不持久化使用者問題文字。"""
    allowed = {"mode", "month", "record_ids", "attachment_names", "task_ids"}
    return {key: item for key, item in value.items() if key in allowed}


def _split_discord_message(content: str, limit: int = _DISCORD_MESSAGE_LIMIT) -> list[str]:
    """切成低於 Discord 2,000 字限制的訊息，優先在換行處切斷。"""
    chunks: list[str] = []
    remaining = content.strip()
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit + 1)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks or [""]


class AIAnswerFeedbackModal(discord.ui.Modal, title="回報小律的回答"):
    feedback = discord.ui.TextInput(
        label="問題說明",
        placeholder="例如：任務列錯、日期不對、漏了某筆任務，或內容不正確",
        style=discord.TextStyle.paragraph,
        max_length=1800,
        required=True,
    )

    def __init__(
        self,
        artist_name: str,
        expected_user_id: int,
        answer_message_url: str,
    ):
        super().__init__()
        self.artist_name = artist_name
        self.expected_user_id = expected_user_id
        self.answer_message_url = answer_message_url

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.expected_user_id:
            await interaction.response.send_message("❌ 這不是你的回答。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await repositories.create_ai_feedback(
                artist_name=self.artist_name,
                discord_user=str(interaction.user),
                discord_user_id=interaction.user.id,
                feedback=self.feedback.value,
                answer_message_url=self.answer_message_url,
            )
        except Exception:
            logger.exception("小律問題回報寫入 Notion 失敗")
            await interaction.followup.send("❌ 回報寫入失敗，請稍後再試。", ephemeral=True)
            return
        await interaction.followup.send(
            "✅ 謝謝你告訴小律！已經記到 Notion 布告欄的「🙋 使用回饋」，公司會在那裡追蹤。",
            ephemeral=True,
        )


class AIAnswerFeedbackView(discord.ui.View):
    def __init__(self, artist_name: str, expected_user_id: int, answer_message_url: str = ""):
        super().__init__(timeout=86400)
        self.artist_name = artist_name
        self.expected_user_id = expected_user_id
        self.answer_message_url = answer_message_url

    @discord.ui.button(label="回報問題", style=discord.ButtonStyle.secondary)
    async def report(self, interaction: discord.Interaction, _: discord.ui.Button):
        if interaction.user.id != self.expected_user_id:
            await interaction.response.send_message("❌ 這不是你的回答。", ephemeral=True)
            return
        await interaction.response.send_modal(AIAnswerFeedbackModal(
            self.artist_name,
            self.expected_user_id,
            self.answer_message_url,
        ))


class StartXiaolu(discord.ui.View):
    """頻道置頂的入口按鈕；timeout=None ＋固定 custom_id，bot 重啟後舊訊息上的按鈕仍可按。"""

    def __init__(self, cog: "CourseQACog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="開始問小律", emoji="💬", style=discord.ButtonStyle.primary, custom_id=START_BUTTON_ID)
    async def start(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.open_private_thread(interaction)


SUMMARY_HOUR = 3  # 每天幾點後整理小律記憶（M6-11）
WEEKLY_REPORT_HOUR = 10  # 每週一幾點後發小律週報


def memory_admin_text(entry: dict) -> str:
    lines = [f"🤖 **小律記得的：{entry.get('artist_name') or '（未知藝人）'}**"]
    if entry.get("nickname"):
        lines.append(f"・稱呼：{entry['nickname']}")
    lines += [f"・{note}" for note in entry.get("notes") or []]
    if entry.get("updated_at"):
        lines.append(f"（最後更新 {entry['updated_at'].replace('T', ' ')}）")
    return "\n".join(lines)


class RitsuMemorySelect(discord.ui.Select):
    def __init__(self, entries: list[tuple[str, dict]]):
        self.entries = dict(entries)
        super().__init__(
            placeholder="選擇要看的藝人…",
            options=[
                discord.SelectOption(
                    label=(entry.get("nickname") and f"{entry.get('artist_name', '')}（{entry['nickname']}）"
                           or entry.get("artist_name") or page_id)[:100],
                    value=page_id,
                )
                for page_id, entry in entries[:25]
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        page_id = self.values[0]
        await interaction.response.edit_message(
            content=memory_admin_text(ritsu_memory.get(page_id)),
            view=RitsuMemoryClearView(page_id),
        )


class RitsuMemoryView(discord.ui.View):
    def __init__(self, entries: list[tuple[str, dict]]):
        super().__init__(timeout=300)
        self.add_item(RitsuMemorySelect(entries))


class RitsuMemoryClearView(discord.ui.View):
    def __init__(self, artist_page_id: str):
        super().__init__(timeout=300)
        self.artist_page_id = artist_page_id

    @discord.ui.button(label="清除這位藝人的記憶", style=discord.ButtonStyle.danger)
    async def clear_memory(self, interaction: discord.Interaction, button: discord.ui.Button):
        name = ritsu_memory.get(self.artist_page_id).get("artist_name") or "這位藝人"
        ritsu_memory.clear(self.artist_page_id)
        await interaction.response.edit_message(content=f"✅ 已清除小律對 {name} 的記憶。", view=None)


class CourseQACog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._thread_by_user = self._load_thread_state()
        self._memory_by_user = self._load_memory_state()
        self._save_memory_state()
        self._records_cache: dict[int, list[repositories.CourseMeetingRecord]] = {}
        self._catalog_sent_threads: set[int] = set()
        self._answer_locks: dict[int, asyncio.Lock] = {}
        self._chat_memory = ritsu_chat.Memory()  # M6-08：每位藝人今天的對話，只放記憶體
        self._warm_task: asyncio.Task | None = None

    @property
    def _chat(self) -> ritsu_chat.Memory:
        if not hasattr(self, "_chat_memory"):
            self._chat_memory = ritsu_chat.Memory()
        return self._chat_memory

    async def cog_load(self):
        """啟動時預熱課程目錄；只讀 Notion，不呼叫 LLM。註冊入口按鈕並確保頻道有置頂說明。"""
        self._warm_task = asyncio.create_task(self._warm_course_cache())
        self.memory_loop.start()
        self.bot.add_view(StartXiaolu(self))
        self._panel_task = asyncio.create_task(self._ensure_panel())

    @tasks.loop(minutes=30)
    async def memory_loop(self):
        """小律記憶（M6-11）：每天 SUMMARY_HOUR 點後整理一次；每週一 WEEKLY_REPORT_HOUR 點後發週報。"""
        now = datetime.now(config.get_tenant().tz)
        try:
            await self._run_nightly_memory(now)
        except Exception:
            logger.exception("小律記憶整理失敗")
        try:
            await self._run_weekly_report(now)
        except Exception:
            logger.exception("小律週報失敗")

    @memory_loop.before_loop
    async def before_memory_loop(self):
        await self.bot.wait_until_ready()

    async def _thread_turns(self, since: datetime, until: datetime, *, only_user: str | None = None) -> dict[str, list[tuple[str, str]]]:
        """每位藝人私人討論串在這段時間的對話：{Discord user id: [(artist|ritsu, 文字)]}。

        對話只在 Discord（小律不另外存原文），所以從討論串讀；bot 重開過也讀得到。
        """
        result: dict[str, list[tuple[str, str]]] = {}
        for user_id, thread_id in list(self._thread_by_user.items()):
            if only_user is not None and user_id != only_user:
                continue
            thread = self.bot.get_channel(thread_id)
            if thread is None:
                try:
                    thread = await self.bot.fetch_channel(thread_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    continue
            turns: list[tuple[str, str]] = []
            try:
                async for message in thread.history(after=since, before=until, limit=300, oldest_first=True):
                    content = (message.content or "").strip()
                    if not content or content.startswith("⏳"):
                        continue
                    if message.author.bot:
                        turns.append(("ritsu", content.removeprefix("🤖 **小律**").strip()[:300]))
                    elif str(message.author.id) == user_id:
                        turns.append(("artist", content[:300]))
            except (discord.Forbidden, discord.HTTPException):
                logger.warning("讀不到小律討論串：%s", thread_id)
                continue
            if any(role == "artist" for role, _ in turns):
                result[user_id] = turns
        return result

    async def _run_nightly_memory(self, now: datetime) -> None:
        today = now.date().isoformat()
        if now.hour < SUMMARY_HOUR or ritsu_memory.meta("summary_date") == today:
            return
        last = ritsu_memory.meta("summary_until")
        since = datetime.fromisoformat(last) if last else now - timedelta(days=1)
        turns_by_user = await self._thread_turns(since, now)
        state = notification_log.shared()
        for user_id, turns in turns_by_user.items():
            artist = await repositories.find_artist_by_discord_id(user_id)
            if artist is None or not can_artist_use_ai(artist):
                continue
            cutoff = ritsu_memory.cleared_at(artist.page_id)
            if cutoff and cutoff > since:
                if cutoff >= now:
                    continue
                turns = (await self._thread_turns(cutoff, now, only_user=user_id)).get(user_id)
                if not turns:
                    continue
            transcript = "\n".join(f"{'藝人' if role == 'artist' else '小律'}：{text}" for role, text in turns)
            notes = await ritsu_memory.summarize(
                ritsu_memory.get(artist.page_id).get("notes") or [], transcript, state=state, now=now,
            )
            if notes is not None and ritsu_memory.cleared_at(artist.page_id) == cutoff:
                ritsu_memory.set_notes(artist, notes, now)
        notification_log.persist()
        ritsu_memory.set_meta("summary_until", now.isoformat())
        ritsu_memory.set_meta("summary_date", today)
        logger.info("小律記憶整理完成：%d 位藝人有新對話", len(turns_by_user))

    async def _run_weekly_report(self, now: datetime) -> None:
        week = f"{now.isocalendar().year}-W{now.isocalendar().week:02d}"
        if now.weekday() != 0 or now.hour < WEEKLY_REPORT_HOUR or ritsu_memory.meta("weekly_week") == week:
            return
        end = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=7)
        turns_by_user = await self._thread_turns(start, end)
        weeks = []
        for user_id, turns in turns_by_user.items():
            artist = await repositories.find_artist_by_discord_id(user_id)
            call = ritsu_memory.call_name_for(artist) if artist else f"使用者 {user_id[-4:]}"
            weeks.append(ritsu_memory.ArtistWeek(
                call=call,
                questions=sum(1 for role, _ in turns if role == "artist"),
                unanswered=ritsu_memory.unanswered_questions(turns),
            ))
        try:
            feedback = await repositories.count_feedback_since(start)
        except Exception:
            logger.exception("讀取使用回饋筆數失敗")
            feedback = None
        text = ritsu_memory.weekly_report_text(start, end - timedelta(days=1), weeks, feedback)
        sent = await channel_guard.try_send(channel_guard.ops_channel(self.bot), content=text)
        if sent is not None:
            ritsu_memory.set_meta("weekly_week", week)

    @app_commands.command(name="小律記憶", description="管理端：看或清除小律記得的藝人資料")
    @app_commands.default_permissions(administrator=True)
    @is_admin()
    async def ritsu_memory_command(self, interaction: discord.Interaction):
        if not await channel_guard.ensure_admin_channel(interaction):
            return
        entries = ritsu_memory.artists_with_memory()
        if not entries:
            await interaction.response.send_message("小律目前沒有記住任何藝人的事。", ephemeral=True)
            return
        await interaction.response.send_message(
            f"🤖 小律記得 {len(entries)} 位藝人的事，選一位看看：",
            view=RitsuMemoryView(entries),
            ephemeral=True,
        )

    async def cog_app_command_error(self, interaction: discord.Interaction, error):
        if isinstance(error, app_commands.CheckFailure):
            msg = "❌ 這個指令僅限管理者使用。"
        else:
            logger.exception("小律指令執行錯誤", exc_info=error)
            msg = "❌ 指令執行出錯，請稍後再試（詳見 bot log）。"
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)

    async def _ensure_panel(self) -> None:
        """頻道裡只放一則置頂入口；已存在就更新內容，被刪掉才重發。"""
        await self.bot.wait_until_ready()
        channel = self.bot.get_channel(config.AI_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            return
        try:
            state = json.loads(_PANEL_STATE_PATH.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, TypeError, ValueError):
            state = {}
        view = StartXiaolu(self)
        try:
            if state.get("channel_id") == channel.id and state.get("message_id"):
                try:
                    message = await channel.fetch_message(int(state["message_id"]))
                    if message.content != panel_text():
                        await message.edit(content=panel_text(), view=view)
                    if not message.pinned:
                        await message.pin(reason="小律入口")
                    return
                except discord.NotFound:
                    pass
            message = await channel.send(panel_text(), view=view)
            await message.pin(reason="小律入口")
        except (discord.Forbidden, discord.HTTPException):
            logger.exception("小律入口置頂訊息建立失敗（需要傳送訊息與管理訊息權限）")
            return
        _PANEL_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _PANEL_STATE_PATH.write_text(
            json.dumps({"channel_id": channel.id, "message_id": message.id}), encoding="utf-8",
        )

    async def open_private_thread(self, interaction: discord.Interaction) -> None:
        """按「開始問小律」：開（或帶回）本人的私人討論串。問題從頭到尾不經過公開頻道。"""
        await interaction.response.defer(ephemeral=True, thinking=True)
        artist = await repositories.find_artist_by_discord_id(interaction.user.id)
        if artist is None:
            await interaction.followup.send("❌ 找不到你的藝人資料，請聯絡公司確認 Discord User ID。", ephemeral=True)
            return
        if not can_artist_use_ai(artist):
            await interaction.followup.send("❌ 目前的合約狀態無法使用小律，請聯絡公司。", ephemeral=True)
            return
        parent = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None
        if parent is None:
            await interaction.followup.send("❌ 這個按鈕要在小律的頻道按喔。", ephemeral=True)
            return
        thread, created = await self._get_or_create_thread_for(interaction.user, parent)
        if thread is None:
            await interaction.followup.send(
                "❌ 無法建立私人討論串，請通知公司確認 Bot 有「建立私人討論串」權限。", ephemeral=True,
            )
            return
        if created:
            await thread.send(f"{interaction.user.mention} {thread_welcome()}")
        await interaction.followup.send(f"✅ 小律幫你準備好討論串了：{thread.mention}", ephemeral=True)

    async def _warm_course_cache(self) -> None:
        await self.bot.wait_until_ready()
        if not config.get_tenant().meeting_qa_enabled:
            return
        try:
            for artist in await repositories.get_active_artists():
                records = await repositories.get_course_meetings_for_artist(artist.page_id)
                if artist.discord_user_id:
                    self._records_cache[int(artist.discord_user_id)] = records
            logger.info("小律目錄預熱完成：%d 位藝人", len(self._records_cache))
        except Exception:
            logger.exception("小律目錄預熱失敗，改用提問時讀取")

    def cog_unload(self):
        # 只能有一個 cog_unload：以前寫了兩個，後面那個蓋掉前面，記憶整理 loop 卸載時不會停（2026-12-12 QA）
        self.memory_loop.cancel()
        if self._warm_task:
            self._warm_task.cancel()
        if getattr(self, "_panel_task", None):
            self._panel_task.cancel()

    @staticmethod
    def _load_thread_state() -> dict[str, int]:
        try:
            raw = json.loads(_THREAD_STATE_PATH.read_text(encoding="utf-8"))
            return {str(user_id): int(thread_id) for user_id, thread_id in raw.items()}
        except (FileNotFoundError, json.JSONDecodeError, TypeError, ValueError):
            return {}

    def _save_thread_state(self) -> None:
        _THREAD_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _THREAD_STATE_PATH.write_text(
            json.dumps(self._thread_by_user, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    @staticmethod
    def _load_memory_state() -> dict[str, dict]:
        try:
            raw = json.loads(_MEMORY_STATE_PATH.read_text(encoding="utf-8"))
            return {
                str(user_id): _sanitize_memory(value)
                for user_id, value in raw.items()
                if isinstance(value, dict)
            }
        except (FileNotFoundError, json.JSONDecodeError, TypeError, ValueError):
            return {}

    def _save_memory_state(self) -> None:
        _MEMORY_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _MEMORY_STATE_PATH.write_text(
            json.dumps(self._memory_by_user, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    @staticmethod
    def _is_ai_context(channel: discord.abc.GuildChannel | discord.Thread) -> bool:
        if channel_guard.is_ai_channel(getattr(channel, "id", None)):
            return True
        return isinstance(channel, discord.Thread) and channel.parent_id == config.AI_CHANNEL_ID

    async def _load_records_for_user(
        self, user: discord.abc.User
    ) -> tuple[repositories.Artist | None, list[repositories.CourseMeetingRecord] | None, str | None]:
        artist = await repositories.find_artist_by_discord_id(user.id)
        if artist is None:
            return None, None, "❌ 找不到你的藝人資料，請聯絡公司。"
        if not can_artist_use_ai(artist):
            return artist, None, "❌ 目前的合約狀態無法使用小律，請聯絡公司。"
        cached_records = self._records_cache.get(user.id)
        try:
            # Notion 是課程資料的來源；每次提問先同步，避免啟動預熱後看不到新紀錄。
            records = await repositories.get_course_meetings_for_artist(artist.page_id)
            self._records_cache[user.id] = records
        except Exception as exc:
            logger.exception("讀取藝人課程紀錄失敗")
            if cached_records is None:
                return artist, None, f"❌ 讀取課程紀錄失敗，請稍後再試。({type(exc).__name__})"
            logger.warning("改用上次成功快取的課程紀錄：%s", artist.name)
            records = cached_records
        if not records:
            return artist, [], (
                "目前沒有可供你查詢的會議紀錄。請確認公司已勾選 Notion 的「藝人可見」。\n"
                "想查自己的任務可以直接問，例如「這週有什麼任務」「還有哪些沒交」。"
            )
        return artist, records, None

    async def _answer_for_user(self, user: discord.abc.User, question: str) -> str:
        """同一位使用者同時只跑一個回答，避免重複消耗 API 額度。"""
        lock = self._answer_locks.setdefault(user.id, asyncio.Lock())
        async with lock:
            answer = await self._answer_for_user_unlocked(user, question)
            if task_query.asks_how_to_submit(question) and "交作業的方法" not in answer:
                answer = f"{answer}\n\n{submit_help_text()}"
            # 同一個討論串記得最近幾句（M6-08，只放記憶體）：下一句才接得上「那第二個呢」
            convo = self._chat.get(user.id, datetime.now(config.get_tenant().tz).date())
            convo.add("artist", question)
            convo.add("ritsu", answer.removeprefix("🤖 **小律**").strip())
            return answer

    async def _answer_for_user_unlocked(self, user: discord.abc.User, question: str) -> str:
        memory_answer = await self._memory_answer(user, question)
        if memory_answer is not None:
            return memory_answer
        return await self._answer_question(user, question)

    async def _memory_answer(self, user: discord.abc.User, question: str) -> str | None:
        """小律記憶（M6-11）：改稱呼、問記得什麼、要小律忘掉。都不是就回 None。"""
        nickname = ritsu_memory.parse_nickname_request(question)
        recall = ritsu_memory.is_recall_request(question)
        forget = ritsu_memory.is_forget_request(question)
        if not (nickname or recall or forget):
            return None
        artist = await repositories.find_artist_by_discord_id(user.id)
        if artist is None or not can_artist_use_ai(artist):
            return None
        now = datetime.now(config.get_tenant().tz)
        if forget:
            ritsu_memory.clear(artist.page_id)
            self._chat.get(user.id, now.date()).turns.clear()
            if getattr(self, "_memory_by_user", {}).pop(str(user.id), None) is not None:
                self._save_memory_state()
            call = ritsu_memory.addressed_name(artist)  # 剛清掉，沒有暱稱了＝名字＋稱謂
            return (
                f"🤖 **小律**\n\n好，小律已經把記得的都清掉了。之後會叫你{call}，"
                "想換稱呼再跟小律說「叫我○○」喔。"
            )
        if nickname:
            ritsu_memory.set_nickname(artist, nickname, now)
            return (
                f"🤖 **小律**\n\n好，之後小律都叫你{ritsu_memory.addressed_name(artist)}～每天的早報和審核結果也會這樣叫你。"
                "想換的話再說「叫我○○」就好。"
            )
        return f"🤖 **小律**\n\n{ritsu_memory.recall_text(artist.page_id, ritsu_memory.addressed_name(artist))}"

    async def _answer_question(self, user: discord.abc.User, question: str) -> str:
        if not config.get_tenant().meeting_qa_enabled:
            # 會議紀錄查詢封存中：所有問題都走任務；不是查任務的話跟小律聊（M6-08），都不行才說明可以怎麼問。
            return (
                await self._answer_task_query(user, question)
                or await self._chat_answer(user, question)
                or TASK_ONLY_HELP
            )
        if task_query.is_task_query(question) or (
            (task_query.wants_detail(question) or task_query.is_specific_question(question))
            and not task_query.is_meeting_question(question)
        ):
            answer = await self._answer_task_query(user, question)
            if answer is not None:
                return answer
        artist, records, error = await self._load_records_for_user(user)
        if error:
            return error
        memory = self._memory_by_user.get(str(user.id), {})
        try:
            intent = await course_intent.classify_query(
                question,
                records,
                memory,
                usage_key=artist.page_id,
            )
        except Exception:
            logger.exception("小律意圖判斷失敗，改用保守的本地檢索")
            intent = course_intent._fallback_intent(question, records)
        selected = course_intent.select_records(records, intent, memory)
        if not selected:
            return "可以再跟小律說月份、會議主題、負責人、附件名稱或關鍵字嗎？小律才能幫你縮小範圍。"
        intent_context = json.dumps(
            {
                "mode": intent.mode,
                "month": intent.month,
                "terms": intent.terms,
                "attachment_names": intent.attachment_names,
                "broad": intent.broad,
            },
            ensure_ascii=False,
        )
        if intent.mode == "month_overview" and intent.month:
            answer = course_qa.build_month_overview_answer(selected, intent.month)
        else:
            try:
                answer = await course_qa.answer_course_question(
                    artist.name,
                    question,
                    selected,
                    intent_context=intent_context,
                    attachment_names=intent.attachment_names,
                    usage_key=artist.page_id,
                )
            except course_qa.CourseQAError as exc:
                logger.warning("小律未能回答：%s", exc)
                return exc.user_message
            except Exception:
                logger.exception("小律回答階段發生未預期錯誤")
                return "⚠️ 小律這次沒能回答完，請稍後再問一次。"
        self._memory_by_user[str(user.id)] = {
            "mode": intent.mode,
            "month": intent.month,
            "record_ids": [record.page_id for record in selected[:8]],
            "attachment_names": list(intent.attachment_names),
        }
        self._save_memory_state()
        return f"🤖 **小律**\n\n{answer}"

    async def _answer_task_query(self, user: discord.abc.User, question: str) -> str | None:
        """M6-03：用自然語言查自己的任務。只查詢、不經 LLM，範圍與 /我的任務 相同。

        問到某一筆（名稱或「第 N 個」）且想看內容時回任務詳細；
        只是想看內容、卻對不到任何任務時回 None，交回會議紀錄流程。
        """
        artist = await repositories.find_artist_by_discord_id(user.id)
        if artist is None:
            return "❌ 找不到你的藝人資料，請聯絡公司。"
        if not can_artist_use_ai(artist):
            return "❌ 目前的合約狀態無法使用小律，請聯絡公司。"
        try:
            tasks = await repositories.get_discord_tasks_for_artist(artist.page_id)
        except Exception:
            logger.exception("小律讀取任務失敗：%s", artist.name)
            return "❌ 小律剛剛讀不到你的任務，請稍後再試，或先用 `/我的任務`。"
        now = datetime.now(config.get_tenant().tz)
        detail_targets = self._detail_targets(user, question, tasks)
        specific = task_query.is_specific_question(question) and bool(config.get_tenant().llm_api_key)
        if detail_targets and specific:
            return await self._task_llm_answer(artist, question, detail_targets, now)
        if detail_targets:
            if len(detail_targets) == 1:
                return await self._task_detail_answer(detail_targets[0], now)
            names = "\n".join(f"・{strip_notion_links(task.name)}" for task in detail_targets[:10])
            return f"🤖 **小律**\n\n小律找到 {len(detail_targets)} 筆符合的，你想看哪一筆呢？\n{names}"
        if not task_query.is_task_query(question):
            return None
        date_range = task_query.parse_range(question, now)
        pending_only = task_query.wants_pending_only(question)
        selected = task_query.select_tasks(tasks, date_range, pending_only=pending_only)
        scope = f"{date_range.label}" if date_range else "目前"
        kind = "還沒交的任務" if pending_only else "任務"
        footer = TASK_LIST_FOOTER
        if specific and selected and len(selected) <= task_query.MAX_CONTEXT_TASKS:
            return await self._task_llm_answer(artist, question, selected, now)
        lines = [
            f"・**{strip_notion_links(task.name)}**｜{task.task_type or '任務'}｜"
            f"{ui_text.deadline_text(task, now)}｜{task.status or '未填狀態'}"
            + ("｜⏳ 還沒開放交件" if repositories.awaiting_submission_open(task) else "")  # M4-24
            for task in selected[:task_query.MAX_LINES]
        ]
        lines = [f"{index}. {text.removeprefix('・')}" for index, text in enumerate(lines, start=1)]
        who = ritsu_memory.addressed_name(artist)
        # 小律看這位藝人今天的狀況＋剛剛聊過的，說清單上面那段話（M6-08）；不行就退回 M6-07 那一句
        intro = await ritsu_chat.reply(
            call_name=who, question=question, tasks=tasks, now=now,
            deadline_text=lambda task: ui_text.deadline_text(task, now),
            convo=self._chat.get(user.id, now.date()), state=notification_log.shared(),
            memory_text=ritsu_memory.memory_text(artist.page_id),
            list_text="\n".join(lines).replace("**", "") if lines else "（沒有任務）",
        )
        from_ai = intro is not None
        if intro is None:
            intro = await ritsu_voice.query_line(
                _query_facts(scope, selected, now, pending_only), state=notification_log.shared(), now=now,
            )
        notification_log.persist()
        if not selected:
            # 小律自己會說「這週沒有任務喔」，程式那句只在 AI 用不了時才補
            if from_ai:
                # 清單是空的：小律的話就是整個回答（可能根本不是在查任務，例如「下個月通告費什麼時候發」）
                return f"🤖 **小律**\n\n{intro}"
            return f"🤖 **小律**\n\n{scope}沒有{kind}喔。\n{intro}\n\n{footer}"
        self._memory_by_user[str(user.id)] = {
            **self._memory_by_user.get(str(user.id), {}),
            "task_ids": [task.page_id for task in selected[:task_query.MAX_LINES]],
        }
        self._save_memory_state()
        more = len(selected) - len(lines)
        if more > 0:
            lines.append(f"（另有 {more} 筆，完整清單請用 `/我的任務`）")
        return (
            f"🤖 **小律**\n\n📑 **{who}，{scope}{'' if pending_only else '的'}{kind}有 {len(selected)} 筆**\n"
            f"{intro}\n"
            + "\n".join(lines)
            + f"\n\n{footer}"
        )

    async def _chat_answer(self, user: discord.abc.User, question: str) -> str | None:
        """清單、任務內容以外的話（打招呼、好累、謝謝…）：小律依今天的狀況回（M6-08）。失敗回 None。"""
        artist = await repositories.find_artist_by_discord_id(user.id)
        if artist is None or not can_artist_use_ai(artist):
            return None
        try:
            tasks = await repositories.get_discord_tasks_for_artist(artist.page_id)
        except Exception:
            logger.exception("小律聊天讀取任務失敗：%s", artist.name)
            return None
        now = datetime.now(config.get_tenant().tz)
        text = await ritsu_chat.reply(
            call_name=ritsu_memory.addressed_name(artist), question=question, tasks=tasks, now=now,
            deadline_text=lambda task: ui_text.deadline_text(task, now),
            convo=self._chat.get(user.id, now.date()), state=notification_log.shared(),
            memory_text=ritsu_memory.memory_text(artist.page_id),
        )
        notification_log.persist()
        return f"🤖 **小律**\n\n{text}" if text else None

    def _detail_targets(
        self, user: discord.abc.User, question: str, tasks: list[repositories.TaskItem],
    ) -> list[repositories.TaskItem]:
        """要看內容的那筆：先看「第 N 個」（上次列出的清單），再比對任務名稱。"""
        index = task_query.index_reference(question)
        if index is not None:
            remembered = self._memory_by_user.get(str(user.id), {}).get("task_ids") or []
            by_id = {task.page_id: task for task in tasks}
            if 1 <= index <= len(remembered) and remembered[index - 1] in by_id:
                return [by_id[remembered[index - 1]]]
        # 「這週有什麼任務」這種問法名稱不會中；問題裡點名某筆任務時就給那筆的詳細。
        return task_query.match_tasks_by_name(question, tasks)

    async def _task_body(self, task: repositories.TaskItem) -> str:
        """任務內頁整頁。查詢路徑大多已讀過（task.description），沒讀過的才補讀。"""
        if task.description:
            return task.description
        try:
            return await repositories.get_task_page_body(task.page_id)
        except Exception:
            logger.exception("小律讀取任務內頁失敗：%s", task.page_id)
            return ""

    async def _task_llm_answer(
        self,
        artist: repositories.Artist,
        question: str,
        tasks: list[repositories.TaskItem],
        now: datetime,
    ) -> str:
        """具體問題（幾題、什麼格式、要準備什麼）交給模型，只給這位藝人的這幾筆任務。"""
        tasks = tasks[:task_query.MAX_CONTEXT_TASKS]
        try:
            project_map = await repositories.get_project_map()
            person_ids = sorted({pid for task in tasks for pid in [*task.teacher_page_ids, *task.reviewer_page_ids]})
            people = {person.page_id: person.name for person in await repositories.get_people_items_by_ids(person_ids)}
        except Exception:
            logger.exception("小律讀取任務的專案／人員失敗，改用較少的欄位回答")
            project_map, people = {}, {}
        contexts = []
        for task in tasks:
            project = project_map.get(task.project_page_ids[0]) if task.project_page_ids else None
            contexts.append(task_query.build_task_context(
                task,
                now=now,
                deadline_text=ui_text.deadline_text(task, now),
                project_name=project.name if project else None,
                teacher_names=[people[pid] for pid in task.teacher_page_ids if pid in people],
                reviewer_names=[people[pid] for pid in task.reviewer_page_ids if pid in people],
                body=await self._task_body(task),
            ))
        try:
            answer = await course_qa.answer_task_question(
                artist.name, question, "\n\n---\n\n".join(contexts), usage_key=artist.page_id,
            )
        except course_qa.CourseQAError as exc:
            logger.warning("小律任務問答未能回答：%s", exc)
            if len(tasks) == 1:
                return await self._task_detail_answer(tasks[0], now)
            return exc.user_message
        names = "\n".join(f"・{strip_notion_links(task.name)}" for task in tasks)
        return (
            f"🤖 **小律**\n\n{answer}\n\n**參考任務**\n{names}\n\n"
            "要交件或按「收到任務」，請用 `/我的任務`。"
        )

    async def _task_detail_answer(self, task: repositories.TaskItem, now: datetime) -> str:
        """任務詳細：基本資訊＋任務內頁內容（有「任務說明」段落就用它，沒有就讀整頁）。"""
        body = await self._task_body(task)
        detail = task_query.task_detail_text(task, deadline_text=ui_text.deadline_text(task, now), body=body)
        return f"🤖 **小律**\n\n{detail}"

    async def _attachment_catalog_for_user(self, user: discord.abc.User) -> str | None:
        artist, records, error = await self._load_records_for_user(user)
        if error:
            return error
        pages = []
        for record in records or []:
            if not record.attachments:
                continue
            files = "、".join(attachment.name for attachment in record.attachments)
            # 這份索引是藝人開 Thread 時自動送出的第一則訊息，過去帶著 Notion 連結，
            # 等於不用發問就把入口送到手上。只留頁面名稱。
            pages.append(f"・{course_qa.source_label(record)}\n  檔案：{files}")
        if not pages:
            return None
        return (
            f"📚 **{artist.name} 的會議附件索引**\n\n"
            + "\n".join(pages)
            + "\n\n請直接說明你要查哪個會議記錄或檔案，再自由提問。"
        )

    async def _get_or_create_thread_for(
        self, user: discord.abc.User, parent: discord.TextChannel,
    ) -> tuple[discord.Thread | None, bool]:
        """回傳 (討論串, 是否新建)。舊的討論串被封存時重新打開，不另開一個。"""
        thread_id = self._thread_by_user.get(str(user.id))
        if thread_id:
            thread = self.bot.get_channel(thread_id)
            if thread is None:
                try:
                    thread = await self.bot.fetch_channel(thread_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    thread = None
            if isinstance(thread, discord.Thread):
                try:
                    if thread.archived:
                        await thread.edit(archived=False)
                    if thread.name.startswith("會議秘書小律"):  # 2026-10-18 改名前開的舊討論串
                        await thread.edit(name=thread.name.replace("會議秘書小律", "小律", 1))
                    await thread.add_user(user)
                    return thread, False
                except (discord.Forbidden, discord.HTTPException):
                    logger.warning("小律無法重新打開討論串 %s，改開新的", thread_id)
        try:
            thread = await parent.create_thread(
                name=f"小律｜{getattr(user, 'display_name', user.name)}"[:100],
                type=discord.ChannelType.private_thread,
                auto_archive_duration=1440,
                invitable=False,
                reason="小律私人對話（查任務）",
            )
            await thread.add_user(user)
        except (discord.Forbidden, discord.HTTPException):
            logger.exception("建立小律私人 Thread 失敗")
            return None, False
        self._thread_by_user[str(user.id)] = thread.id
        self._save_thread_state()
        return thread, True

    async def _get_or_create_thread(self, message: discord.Message) -> discord.Thread | None:
        if not isinstance(message.channel, discord.TextChannel):
            return None
        thread, _ = await self._get_or_create_thread_for(message.author, message.channel)
        return thread

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """小律頻道的自然語言入口；每位藝人使用自己的私人 Thread。"""
        if message.author.bot or not self._is_ai_context(message.channel):
            return
        try:
            question = message.content.strip()
            if self.bot.user is not None:
                question = re.sub(
                    rf"<@!?{self.bot.user.id}>\s*", "", question
                ).strip()
            if not question or question.startswith("/"):
                return

            # Thread 內只接受該 Thread 對應的藝人，避免讀到別人的課程資料。
            if isinstance(message.channel, discord.Thread):
                owner_id = next(
                    (user_id for user_id, thread_id in self._thread_by_user.items()
                     if thread_id == message.channel.id),
                    None,
                )
                if owner_id != str(message.author.id):
                    return
                thread = message.channel
            else:
                # 先移除公開問題，避免建立私人 Thread 或 AI 回答期間曝光內容。
                try:
                    await message.delete()
                except (discord.Forbidden, discord.HTTPException):
                    logger.warning("小律無法刪除公開問題，請補上管理訊息權限")

                thread = await self._get_or_create_thread(message)
                if thread is None:
                    try:
                        await message.author.send(
                            "❌ 無法建立私人的小律對話，請確認 Bot 有「建立私人 Thread」與「管理訊息」權限。"
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        logger.exception("小律建立私人對話失敗，且無法私訊使用者")
                    return

            if not isinstance(message.channel, discord.Thread):
                await thread.send(
                    f"{message.author.mention} 你剛剛在公開頻道打的字已經收掉了。"
                    "下次請按頻道置頂的「💬 開始問小律」，或直接在這個討論串裡問，問題就不會被別人看到。"
                )
            if thread.id not in self._catalog_sent_threads and config.get_tenant().meeting_qa_enabled:
                self._catalog_sent_threads.add(thread.id)
                catalog = await self._attachment_catalog_for_user(message.author)
                if catalog:
                    await thread.send(catalog)

            waiting = await thread.send("⏳ 請稍等一下喔，我看看……")
            answer = await self._answer_for_user(message.author, question)
            chunks = _split_discord_message(answer)
            artist = await repositories.find_artist_by_discord_id(message.author.id)
            view = AIAnswerFeedbackView(
                artist.name if artist else str(message.author),
                message.author.id,
                waiting.jump_url,
            )
            await waiting.edit(content=chunks[0], view=view)
            for chunk in chunks[1:]:
                await thread.send(chunk)
        except Exception:
            logger.exception("小律訊息處理失敗")
            try:
                await message.channel.send("⚠️ 小律處理失敗，請稍後再試；Bot 仍在運作。")
            except (discord.Forbidden, discord.HTTPException):
                logger.exception("小律錯誤通知也發送失敗")

async def setup(bot: commands.Bot):
    await bot.add_cog(CourseQACog(bot))
