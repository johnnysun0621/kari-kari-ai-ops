"""Discord slash command channel routing helpers."""
import logging

import discord

import config

logger = logging.getLogger(__name__)


def ops_channel(client):
    """控方通知唯一出口：只發到「營運內部通知」（M3-25／M7-09，2026-10-20）。

    原本各處各自備援：沒設定時逾期、派發失敗、藝人回報問題會改發到「任務查詢入口」，
    時間池與排課進度會改發到「時間管理」——這兩個頻道藝人都看得到，排課進度還帶 Notion 連結。
    現在找不到就回 None，呼叫端（try_send）只寫記錄檔，絕不改發到藝人看得到的頻道。
    """
    channel = client.get_channel(config.ADMIN_NOTIFY_CHANNEL_ID) if config.ADMIN_NOTIFY_CHANNEL_ID else None
    if channel is None:
        logger.warning("找不到「營運內部通知」頻道（ADMIN_NOTIFY_CHANNEL_ID），控方通知只寫記錄檔")
    return channel


async def try_send(channel, **kwargs) -> discord.Message | None:
    """發訊息到頻道，權限不足或頻道不存在時記 log 不拋例外。

    附帶通知（控方通知、升級訊息）用這個：通知失敗不該毀掉主流程
    （例如藝人提交成功後的確認回覆）。
    """
    if channel is None:
        return None
    try:
        return await channel.send(**kwargs)
    except discord.Forbidden:
        logger.warning(
            "無權發送訊息到頻道 %s（請確認 bot 有檢視＋發送權限）",
            getattr(channel, "id", "?"),
        )
        return None
    except discord.HTTPException:
        logger.exception("發送頻道訊息失敗（channel=%s）", getattr(channel, "id", "?"))
        return None


def _is_allowed_channel(expected_channel_id: int, actual_channel_id: int | None) -> bool:
    return not expected_channel_id or actual_channel_id == expected_channel_id


def _channel_message(expected_channel_id: int, command_kind: str) -> str:
    if not expected_channel_id:
        return ""
    return f"請到 <#{expected_channel_id}> 使用這個{command_kind}指令。"


def announce_channel_id() -> int:
    """公告發送目標：公開類型 Task 與收集/排課公告。

    有設定 ANNOUNCE_CHANNEL_ID 就發公告區（唯讀頻道也能點按鈕）；
    未設定時 fallback 回時間管理（SCHEDULE_CHANNEL_ID），行為與舊版相同。

    刻意讀模組別名而非 config.get_tenant()：TenantConfig 是 frozen dataclass，
    測試無法 monkeypatch 它的欄位，可變的模組別名才是測試會換值的介面
    （見 tests/test_command_permissions.py）。TenantConfig.resolved_announce_channel_id
    這個 property 目前沒人呼叫，是同樣邏輯的備份實作，不是忘記接的死碼。
    """
    return config.ANNOUNCE_CHANNEL_ID or config.SCHEDULE_CHANNEL_ID


def is_schedule_channel(channel_id: int | None) -> bool:
    """藝人時間管理指令：有設定 SCHEDULE_CHANNEL_ID 時，只允許在時間管理使用。"""
    return _is_allowed_channel(config.SCHEDULE_CHANNEL_ID, channel_id)


def is_task_channel(channel_id: int | None) -> bool:
    """任務指令：有設定 TASK_CHANNEL_ID 時，只允許在任務查詢入口使用。"""
    return _is_allowed_channel(config.TASK_CHANNEL_ID, channel_id)


def is_ai_channel(channel_id: int | None) -> bool:
    """小律（查任務）：有設定 AI_CHANNEL_ID 時只允許在該頻道使用。"""
    return _is_allowed_channel(config.AI_CHANNEL_ID, channel_id)


def is_admin_channel(channel_id: int | None) -> bool:
    """營運管理指令只允許在營運操作頻道；未設定時沿用通知頻道。"""
    return _is_allowed_channel(config.ADMIN_COMMAND_CHANNEL_ID, channel_id)


def schedule_channel_message() -> str:
    return _channel_message(config.SCHEDULE_CHANNEL_ID, "時間 / 排課")


def task_channel_message() -> str:
    return _channel_message(config.TASK_CHANNEL_ID, "任務")


def ai_channel_message() -> str:
    return _channel_message(config.AI_CHANNEL_ID, "問小律查任務")


def admin_channel_message() -> str:
    return _channel_message(config.ADMIN_COMMAND_CHANNEL_ID, "營運管理")


async def ensure_schedule_channel(interaction: discord.Interaction) -> bool:
    if is_schedule_channel(interaction.channel_id):
        return True
    await interaction.response.send_message(schedule_channel_message(), ephemeral=True)
    return False


async def ensure_task_channel(interaction: discord.Interaction) -> bool:
    if is_task_channel(interaction.channel_id):
        return True
    await interaction.response.send_message(task_channel_message(), ephemeral=True)
    return False


async def ensure_ai_channel(interaction: discord.Interaction) -> bool:
    if is_ai_channel(interaction.channel_id):
        return True
    await interaction.response.send_message(ai_channel_message(), ephemeral=True)
    return False


async def ensure_admin_task_channel(interaction: discord.Interaction) -> bool:
    """只有已通過身分檢查的任務總覽、審核提交可多用任務入口。"""
    if config.TASK_CHANNEL_ID and is_task_channel(interaction.channel_id):
        return True
    return await ensure_admin_channel(interaction)


async def ensure_admin_channel(interaction: discord.Interaction) -> bool:
    if is_admin_channel(interaction.channel_id):
        return True
    await interaction.response.send_message(admin_channel_message(), ephemeral=True)
    return False
