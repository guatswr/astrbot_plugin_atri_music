import asyncio
from collections import deque
from datetime import date, datetime
from pathlib import Path

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.api import logger
from astrbot.core.config.astrbot_config import AstrBotConfig

from .core.music_api import MusicAPI
from .core.cloud import CloudCatalog
from .core.sources import MusicSource, SourceRegistry
from .core.card_signer import CardSigner
from .core.local_library import LocalMusicLibrary
from .core.daily import BEIJING, DailyHistory, parse_plans
from .core.diagnostics import diagnose, login_status
from .core.statistics import MusicHistory
from .core.broadcast import BroadcastSession
from .core.state import (
    LIBRARY_SEND_CONCURRENCY,
    LibraryUploadSession,
    MAX_LIBRARY_FILE_SIZE,
    PendingSelection,
)
from .core.transport import MessageTransport
from .core.playback import Playback
from .core.library_workflow import LibraryWorkflow
from .core.broadcast_workflow import BroadcastWorkflow
from .core.daily_workflow import DailyWorkflow
from .core.selection import SelectionWorkflow
from .core.interactions import MusicInteractions


PLUGIN_ID = "astrbot_plugin_atri_music"
LEGACY_ID = "astrbot_plugin_music_pro"


def _data_namespace(install_dir: Path) -> str:
    """Match AstrBot's directory-based configuration on in-place upgrades."""
    return LEGACY_ID if install_dir.name == LEGACY_ID else PLUGIN_ID


@register(PLUGIN_ID, "一只小白", "支持网易云音乐、个人云盘和本地曲库的 AstrBot 点歌插件", "v2.1.1")
class MusicPlugin(
    MessageTransport,
    Playback,
    LibraryWorkflow,
    BroadcastWorkflow,
    DailyWorkflow,
    SelectionWorkflow,
    MusicInteractions,
    Star,
):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = config
        base_url = config.get("nodejs_base_url", "")
        audio_quality = config.get("audio_quality", "exhigh")
        download_quality = config.get("download_quality", "lossless")
        nodejs_cookie = config.get("nodejs_cookie", "")

        self.music = MusicAPI(
            base_url,
            audio_quality=audio_quality,
            download_quality=download_quality,
            cookie=nodejs_cookie,
        )
        self.cloud = CloudCatalog(self.music)
        self.signer = CardSigner()
        self.library = LocalMusicLibrary(
            StarTools.get_data_dir(_data_namespace(Path(__file__).parent))
        )
        self.history = MusicHistory(self.library.root.parent)
        self._daily_running: set[int] = set()
        self._daily_sent: dict[int, date] = {}
        self._pending_selections: dict[str, PendingSelection] = {}
        self._selection_timeouts: dict[str, asyncio.Task] = {}
        self._library_uploads: dict[str, LibraryUploadSession] = {}
        self._broadcast_sessions: dict[str, BroadcastSession] = {}
        self._broadcast_running: set[str] = set()
        self._background_tasks: set[asyncio.Task] = set()
        self._recent_cards: deque[tuple[str, str, str]] = deque(maxlen=256)
        self._card_slots = asyncio.Semaphore(2)
        self._lyrics_pending = 0
        self._recent_lyrics: deque[tuple[str, str, str]] = deque(maxlen=64)
        self._library_voice_locks: dict[str, asyncio.Lock] = {}
        self._library_send_semaphore = asyncio.Semaphore(
            LIBRARY_SEND_CONCURRENCY
        )

    @property
    def sources(self) -> SourceRegistry:
        """Per-plugin provider registry, also usable before AstrBot initialization."""
        if not hasattr(self, "_sources"):
            self._sources = SourceRegistry()
        return self._sources

    def register_source(self, key: str, provider: MusicSource) -> None:
        """Register a trusted HTTP audio provider for this plugin instance."""
        self.sources.register(key, provider)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("音乐状态")
    async def on_music_status(self, event: AstrMessageEvent):
        status = await login_status(self.music)
        enabled = "开启" if self.cfg.get("record_group_music", True) else "关闭"
        yield event.plain_result(
            f"音乐状态 · {status}\n语音目标 {self.music.audio_quality}，"
            f"文件目标 {self.music.download_quality}\n群聊记录 {enabled}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("音乐诊断")
    async def on_music_diagnosis(self, event: AstrMessageEvent):
        status, checks = await asyncio.gather(
            login_status(self.music),
            diagnose(self.signer, event, self._is_aiocqhttp_event(event)),
        )
        if event.get_group_id() and not event.is_private_chat():
            checks += "\n" + await self._history_report(event, latest=True)
        yield event.plain_result(f"音乐诊断 · {status}\n{checks}")

    @filter.command("点歌排行")
    async def on_song_ranking(self, event: AstrMessageEvent, days: str = "7"):
        yield event.plain_result(await self._history_report(
            event, command="点歌排行", argument=days
        ))

    @filter.command("点歌达人")
    async def on_member_ranking(self, event: AstrMessageEvent, days: str = "7"):
        yield event.plain_result(await self._history_report(
            event, command="点歌达人", argument=days
        ))

    @filter.command("热门歌手")
    async def on_artist_ranking(self, event: AstrMessageEvent, days: str = "7"):
        yield event.plain_result(await self._history_report(
            event, command="热门歌手", argument=days
        ))

    @filter.command("听歌记录")
    async def on_listening_history(self, event: AstrMessageEvent, page: str = "1"):
        yield event.plain_result(await self._history_report(
            event, command="听歌记录", argument=page
        ))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("音乐统计")
    async def on_music_stats(self, event: AstrMessageEvent):
        yield event.plain_result(await self._history_report(event, False))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("日推记录")
    async def on_daily_history(self, event: AstrMessageEvent):
        yield event.plain_result(await self._history_report(event, True))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("日推列表")
    async def on_daily_list(self, event: AstrMessageEvent):
        today = datetime.now(BEIJING).date()
        lines = []
        for plan in self._visible_plans(event):
            try:
                history = DailyHistory(self.library.root.parent, plan.group_id, today)
                sent = history.today in history.entries or self._daily_sent.get(plan.group_id) == today
                state = "已发问候" if sent else "未发问候"
            except (OSError, ValueError, AttributeError):
                state = "历史异常"
            if plan.group_id in self._daily_running:
                state = "执行中"
            playlists = "、".join(map(str, plan.playlist_ids))
            lines.append(f"群 {plan.group_id} {plan.minute // 60:02}:{plan.minute % 60:02}"
                         f" 歌单 {playlists} · {state}")
        yield event.plain_result("\n".join(lines) or "暂无匹配的日推计划。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("立即推歌")
    async def on_daily_now(self, event: AstrMessageEvent):
        plans = self._visible_plans(event)
        if event.is_private_chat() or not event.get_group_id() or not plans:
            yield event.plain_result("请在已配置日推的目标群中使用。")
            return
        try:
            _, message = await asyncio.wait_for(
                self._run_daily(plans[0], datetime.now(BEIJING).date()), 300
            )
        except Exception as error:
            logger.warning(f"手动日推失败: {type(error).__name__}")
            message = "日推执行异常，请检查日志及日推记录。"
        yield event.plain_result(message)

    async def initialize(self) -> None:
        for plan in parse_plans(self.cfg.get("daily_music") or []):
            self._start_background_task(self._daily_loop(plan), "每日推歌")

    async def terminate(self):
        timeout_tasks = list(self._selection_timeouts.values())
        timeout_tasks.extend(
            session.timeout_task
            for session in self._library_uploads.values()
            if session.timeout_task is not None
        )
        timeout_tasks.extend(
            session.timeout_task
            for session in self._broadcast_sessions.values()
            if session.timeout_task is not None
        )
        for task in timeout_tasks:
            task.cancel()
        if timeout_tasks:
            await asyncio.gather(*timeout_tasks, return_exceptions=True)
        background_tasks = list(self._background_tasks)
        for task in background_tasks:
            task.cancel()
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)
        self._pending_selections.clear()
        self._selection_timeouts.clear()
        self._library_uploads.clear()
        self._broadcast_sessions.clear()
        self._broadcast_running.clear()
        self._background_tasks.clear()
        self._library_voice_locks.clear()
        await self.cloud.close()
        await asyncio.gather(self.sources.close(), self.music.close(), self.signer.close())

    def _start_background_task(
        self,
        coroutine,
        description: str,
    ) -> asyncio.Task:
        tasks = getattr(self, "_background_tasks", None)
        if tasks is None:
            tasks = set()
            self._background_tasks = tasks
        task = asyncio.create_task(coroutine)
        tasks.add(task)

        def finish(completed: asyncio.Task) -> None:
            tasks.discard(completed)
            if completed.cancelled():
                return
            try:
                error = completed.exception()
            except asyncio.CancelledError:
                return
            if error:
                logger.error(f"{description}失败: {error}")

        task.add_done_callback(finish)
        return task

    @filter.command("曲库列表")
    async def on_library_list(self, event: AstrMessageEvent):
        message = await self._library_menu(event, "曲库列表")
        if message:
            yield event.plain_result(message)

    @filter.command("曲库分类")
    async def on_library_categories(self, event: AstrMessageEvent):
        yield event.plain_result(await self._library_menu(event, "曲库分类"))

    @filter.command("曲库详情")
    async def on_library_details(self, event: AstrMessageEvent):
        yield event.plain_result(await self._library_menu(event, "曲库详情"))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("曲库管理")
    async def on_library_manage(self, event: AstrMessageEvent):
        yield event.plain_result(await self._library_menu(event, "曲库管理"))

    @filter.event_message_type(filter.EventMessageType.ALL, priority=900)
    async def on_music_card(self, event: AstrMessageEvent) -> None:
        await self._handle_music_card(event)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=1100)
    async def on_library_upload_input(self, event: AstrMessageEvent):
        await self._handle_library_upload_input(event)

    @filter.command("曲库上传")
    async def on_library_upload(self, event: AstrMessageEvent):
        await self._handle_library_upload(event)

    @filter.regex(r"^\d+$", priority=1000)
    async def on_selection(self, event: AstrMessageEvent):
        await self._handle_selection(event)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=1150)
    async def on_broadcast_input(self, event: AstrMessageEvent):
        await self._handle_broadcast_input(event)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("点歌群发")
    async def on_broadcast_search(self, event: AstrMessageEvent):
        if not self._is_aiocqhttp_event(event):
            yield event.plain_result("点歌群发目前仅支持 aiocqhttp (OneBot) 平台哦")
            return
        if self.music.configuration_error:
            yield event.plain_result(
                f"点歌服务配置无效：{self.music.configuration_error}，请联系管理员"
            )
            return
        if event.get_platform_id() in self._broadcast_running:
            yield event.plain_result("当前平台已有正在进行的点歌群发任务，请稍候完成后再试")
            return

        keyword = self._extract_keyword(
            event.message_str,
            prefixes=("/点歌群发", "点歌群发"),
        )
        if not keyword:
            yield event.plain_result(
                "请告诉亚托莉要群发的歌名，例如：/点歌群发 新年快乐"
            )
            return

        key = self._selection_key(event)
        previous_upload = self._clear_library_upload(key)
        if previous_upload:
            await self._recall_messages(event, *previous_upload.message_ids)
        previous_broadcast = self._clear_broadcast_session(key)
        if previous_broadcast:
            await self._recall_messages(event, *previous_broadcast.message_ids)

        error = await self._begin_selection(event, keyword, operation="broadcast")
        if error:
            yield event.plain_result(error)

    @filter.command("收藏歌曲")
    async def on_favorite(self, event: AstrMessageEvent):
        await self._interact(event, "收藏歌曲")

    @filter.command("我的收藏")
    async def on_favorites(self, event: AstrMessageEvent):
        await self._interact(event, "我的收藏")

    @filter.command("取消收藏")
    async def on_unfavorite(self, event: AstrMessageEvent):
        await self._interact(event, "取消收藏")

    @filter.command("随机点歌")
    async def on_random_song(self, event: AstrMessageEvent):
        await self._interact(event, "随机点歌")

    @filter.command("再听一次")
    async def on_replay(self, event: AstrMessageEvent):
        await self._interact(event, "再听一次")

    @filter.command("相似歌曲")
    async def on_similar(self, event: AstrMessageEvent):
        await self._interact(event, "相似歌曲")

    @filter.command("点歌")
    async def on_search(self, event: AstrMessageEvent):
        ''' /点歌 名称'''
        kw = self._extract_keyword(event.message_str)
        if not kw:
            yield event.plain_result("请告诉亚托莉歌名，例如：/点歌 天下")
            return

        parts = kw.split(maxsplit=1)
        if parts[0] == "云盘":
            error = await self._cloud_command(event, parts[1] if len(parts) > 1 else "")
        else:
            error = await self._begin_selection(event, kw, operation="play")
        if error:
            yield event.plain_result(error)

    @filter.llm_tool()
    async def play_song(self, event: AstrMessageEvent, song_name: str):
        """当用户想听歌时，根据歌名搜索并播放音乐。

        Args:
            song_name (str): 歌曲名称，可包含歌手名
        """
        songs = await self._find_songs(song_name, "ai")
        if not songs:
            if self.music.configuration_error:
                return f"点歌服务配置无效：{self.music.configuration_error}"
            return f"亚托莉没有找到与「{song_name}」相关的歌曲……"
        return (await self._play_request(event, songs[0], ai=True)).reply
