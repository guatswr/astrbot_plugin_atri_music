import asyncio
import random
from datetime import date, datetime

from astrbot.api.event import AstrMessageEvent
from astrbot.api import logger

from .delivery import send_channels
from .music_api import DownloadSource
from .daily import BEIJING, DailyHistory, DailyPlan, GroupTarget, parse_plans


class DailyWorkflow:
    def _visible_plans(self, event: AstrMessageEvent) -> list[DailyPlan]:
        return [plan for plan in parse_plans(self.cfg.get("daily_music") or [])
                if plan.platform_id == event.get_platform_id()
                and (event.is_private_chat() or str(plan.group_id) == str(event.get_group_id()))]

    async def _daily_loop(self, plan: DailyPlan) -> None:
        finished = None
        while True:
            now = datetime.now(BEIJING)
            if plan.due(now) and finished != now.date():
                try:
                    if await asyncio.wait_for(self._push_daily(plan, now.date()), 300):
                        finished = now.date()
                except Exception as error:
                    logger.warning(f"群 {plan.group_id} 每日推歌失败: {type(error).__name__}")
            await asyncio.sleep(30)

    async def _push_daily(self, plan: DailyPlan, today: date) -> bool:
        finished, _ = await self._run_daily(plan, today)
        return finished

    async def _run_daily(self, plan: DailyPlan, today: date) -> tuple[bool, str]:
        if plan.group_id in self._daily_running:
            return False, "本群日推正在执行。"
        self._daily_running.add(plan.group_id)
        try:
            return await self._deliver_daily(plan, today)
        except (Exception, asyncio.CancelledError) as error:
            await self._record_delivery(plan, "日推", {}, reason=type(error).__name__)
            raise
        finally:
            self._daily_running.discard(plan.group_id)

    async def _deliver_daily(self, plan: DailyPlan, today: date) -> tuple[bool, str]:
        """Retry temporary failures only until the greeting has been delivered."""
        history = DailyHistory(self.library.root.parent, plan.group_id, today)
        if history.today in history.entries or self._daily_sent.get(plan.group_id) == today:
            return True, "本群今天已发过问候，不重复推送。"
        platform = self.context.get_platform_inst(plan.platform_id)
        if not platform or platform.meta().name != "aiocqhttp":
            logger.warning(f"群 {plan.group_id} 每日推歌未找到 aiocqhttp 实例")
            await self._record_delivery(plan, "日推", {}, reason="平台不可用")
            return False, "平台不可用"
        target = GroupTarget(platform.get_client(), plan.group_id)
        tracks, failed = await plan.load_tracks(self.music.playlist_ids)
        if not tracks:
            logger.warning(f"群 {plan.group_id} 每日推歌未读取到歌单歌曲")
            await self._record_delivery(plan, "日推", {}, reason="歌单读取失败")
            return False, "歌单读取失败"
        candidates = list(tracks.keys() - history.entries.values())
        for sid in random.sample(candidates, min(10, len(candidates))):
            source = await self.music.get_download_source(
                sid, "lossless", lossless_only=True
            )
            if not source:
                continue
            metadata = await self.music.get_song_metadata(sid)
            if not metadata:
                continue
            song = {"id": sid, "name": metadata[0], "artist": metadata[1]}
            greeting = plan.render_greeting(song, today, tracks[sid])
            await self._send_aiocqhttp_message(
                target, [{"type": "text", "data": {"text": greeting}}]
            )
            self._daily_sent[plan.group_id] = today
            try:
                history.record(sid)
            except OSError as error:
                logger.error(f"每日推歌历史写入失败: {type(error).__name__}")
            voice, file = await self._send_daily_media(target, song, source)
            await self._record_delivery(plan, "日推", song, voice, file, quality=source.quality)
            return True, f"日推完成，语音{'成功' if voice else '失败'}，文件{'成功' if file else '失败'}。"
        logger.warning(f"群 {plan.group_id} 今日未选到符合去重要求的无损歌曲")
        if failed:
            reason = "部分歌单不可用，其余无合适的无损歌曲"
            await self._record_delivery(plan, "日推", {}, reason=reason)
            return False, reason
        await self._record_delivery(plan, "日推", {}, reason="无合适的无损歌曲")
        return True, "未找到符合去重要求的无损歌曲。"

    async def _send_daily_media(
        self, target: GroupTarget, song: dict, source: DownloadSource
    ) -> tuple[bool, bool]:
        await self._send_song_info(target, song, source)
        try:
            voice = await self.music.get_song_url(song["id"], "exhigh", allow_preview=False)
        except Exception as error:
            logger.warning(f"每日推歌语音音源查询失败: {type(error).__name__}")
            voice = ""
        filename = self._download_filename(song, source.url, extension=source.extension)
        voice_sent, sent = await send_channels(
            self._send_record(target, voice or source.url),
            self._send_aiocqhttp_download_file(target, filename, source.url, source.size),
        )
        if not sent:
            try:
                await self._send_aiocqhttp_message(
                    target, [{"type": "text", "data": {"text": source.url}}]
                )
            except Exception as error:
                logger.warning(f"日推链接回退失败: {type(error).__name__}")
        return voice_sent, sent
