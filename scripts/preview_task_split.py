"""M4-25 上線前預覽：列出共用作業會怎麼拆，不寫入 Notion（只讀）。

    python scripts/preview_task_split.py

看完沒問題，.env 設 TASK_SPLIT_ENABLED=1 並重開 bot，下一輪（最多 REMINDER_INTERVAL_MINUTES）就會照這份清單拆。
"""
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
# 預覽一律當成功能已開啟，才算得出會拆哪些（不影響正在跑的 bot）
os.environ["TASK_SPLIT_ENABLED"] = "1"

import config  # noqa: E402
from services import repositories, task_split  # noqa: E402


async def main() -> int:
    if not config.get_tenant().task_split_enabled:
        print("無法開啟預覽模式（config 沒讀到 TASK_SPLIT_ENABLED）")
        return 1
    supported = await repositories.task_split_supported()
    print(f"任務總表有「母任務」「子任務」欄位：{'有' if supported else '沒有（要先在 Notion 開啟子項目並命名）'}")
    results = await task_split.run_once(dry_run=True, state=task_split.load_state())
    if not results:
        print("沒有要拆的共用作業。")
        return 0
    artists = await repositories.get_artist_map()

    def who(artist_id: str) -> str:
        artist = artists.get(artist_id)
        return artist.name if artist else artist_id[:8]

    for result in results:
        parent = result.parent
        print(f"\n■ {parent.name}（目前：{parent.status or '空白'}，{len(parent.artist_page_ids)} 位藝人）")
        for artist_id, status in result.created:
            print(f"   ＋ 子任務：{who(artist_id)} → {status}")
        for name, artist_id in result.relinked:
            print(f"   ↪ 交件紀錄改接到 {who(artist_id)} 的子任務：{name}")
        for artist_id in result.archived:
            print(f"   ✕ 封存子任務：{who(artist_id)}（已不在母任務的關聯藝人）")
        if result.synced:
            print(f"   ⇄ 同步欄位：{'、'.join(result.synced)}")
        if result.resent:
            print("   ↻ 重送通知轉給每份子任務")
        if result.staff_notified:
            print("   ✉ 通知相關同仁一次")
        for artist_id in result.closed:
            print(f"   ⊘ 子任務跟著母任務改成{parent.status}：{who(artist_id)}")
        for artist_id in result.restored:
            print(f"   ↺ 母任務改回來，恢復子任務：{who(artist_id)}")
        if result.parent_status:
            print(f"   母任務狀態：{parent.status or '空白'} → {result.parent_status}")
    print(f"\n共 {len(results)} 份。這是預覽，Notion 沒有任何改動。")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
