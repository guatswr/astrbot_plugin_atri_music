import asyncio
import json
from typing import Any

from astrbot.api.event import AstrMessageEvent
from astrbot.api import logger

from .delivery import send_channels
from .music_api import DownloadSource
from .lyrics import format_lyrics_message, format_lyrics_nodes
from .daily import GroupTarget
from .broadcast import (
    BROADCAST_SESSION_TIMEOUT,
    MAX_GREETING_LENGTH,
    BroadcastGroup,
    BroadcastReport,
    BroadcastSession,
    GroupDeliveryResult,
    format_broadcast_report,
    format_confirm_prompt,
    format_greeting_prompt,
    format_group_selection_prompt,
    parse_broadcast_interval,
    parse_excluded_groups,
    parse_group_list,
    parse_group_selection,
)
from .state import LYRICS_TIMEOUT


class BroadcastWorkflow:
    def _clear_broadcast_session(self, key: str) -> BroadcastSession | None:
        sessions = getattr(self, "_broadcast_sessions", None)
        if sessions is None:
            return None
        session = sessions.pop(key, None)
        if (
            session
            and session.timeout_task
            and session.timeout_task is not asyncio.current_task()
        ):
            session.timeout_task.cancel()
        return session

    async def _expire_broadcast_session(
        self,
        key: str,
        event: AstrMessageEvent,
        expected_stage: str,
    ) -> None:
        try:
            await asyncio.sleep(BROADCAST_SESSION_TIMEOUT)
            session = self._broadcast_sessions.get(key)
            if not session or session.stage != expected_stage:
                return
            expired = self._clear_broadcast_session(key)
            if expired:
                await self._recall_messages(event, *expired.message_ids)
            await self._send_trackable_text(
                event,
                "点歌群发会话已超时，需要的话请重新发送 /点歌群发 歌名",
            )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"发送群发超时提示失败: {e}")

    def _reset_broadcast_timeout(
        self,
        key: str,
        event: AstrMessageEvent,
    ) -> None:
        session = self._broadcast_sessions.get(key)
        if not session:
            return
        if session.timeout_task:
            session.timeout_task.cancel()
        session.timeout_task = asyncio.create_task(
            self._expire_broadcast_session(key, event, session.stage)
        )

    async def _replace_broadcast_prompt(
        self,
        event: AstrMessageEvent,
        session: BroadcastSession,
        text: str,
        *additional_message_ids: Any,
    ) -> None:
        recall_ids = list(session.message_ids)
        if not event.is_private_chat():
            recall_ids.extend(additional_message_ids)
        await self._recall_messages(event, *recall_ids)
        session.message_ids.clear()
        message_id = await self._send_trackable_text(event, text)
        if message_id is not None:
            session.message_ids.append(message_id)

    async def _fetch_broadcast_groups(
        self,
        event: AstrMessageEvent,
    ) -> tuple[list[BroadcastGroup], int] | None:
        try:
            response = await asyncio.wait_for(
                event.bot.api.call_action("get_group_list"),
                timeout=10,
            )
            self._ensure_onebot_success(response, "get_group_list")
        except Exception as error:
            logger.warning(f"获取群聊列表失败: {type(error).__name__}: {error}")
            return None
        excluded = parse_excluded_groups(
            self.cfg.get("broadcast_exclude_groups", "")
        )
        return parse_group_list(response, excluded)

    async def _resolve_bot_self_id(self, event: AstrMessageEvent) -> str:
        self_id = str(event.get_self_id() or "").strip()
        if self_id.isdigit():
            return self_id
        try:
            login = await asyncio.wait_for(
                event.bot.api.call_action("get_login_info"),
                timeout=5,
            )
            self._ensure_onebot_success(login, "get_login_info")
            data = login.get("data", login) if isinstance(login, dict) else {}
            user_id = str(data.get("user_id", "")).strip()
            if user_id.isdigit():
                return user_id
        except Exception as error:
            logger.warning(f"获取机器人自身账号失败: {type(error).__name__}")
        return self_id

    async def _prepare_broadcast_lyrics(
        self,
        song_id: int,
        title: str,
    ) -> tuple[list[str], str]:
        try:
            lyrics = await asyncio.wait_for(
                self.music.get_lyrics(song_id),
                timeout=LYRICS_TIMEOUT,
            )
            if not lyrics:
                return [], ""
            try:
                max_lines = int(self.cfg.get("lyrics_max_lines", 4))
            except (TypeError, ValueError):
                max_lines = 4
            options = dict(
                max_lines=max_lines,
                full=bool(self.cfg.get("lyrics_full_text", False)),
                romaji=bool(self.cfg.get("lyrics_romaji", False)),
            )
            nodes = format_lyrics_nodes(title, song_id, lyrics, **options)
            fallback_text = format_lyrics_message(title, song_id, lyrics, **options)
            return nodes, fallback_text
        except Exception as error:
            logger.debug(f"群发跳过歌词获取: {type(error).__name__}")
            return [], ""

    async def _send_lyrics_to_target(
        self,
        target: GroupTarget,
        nodes: list[str],
        fallback_text: str,
    ) -> bool:
        if nodes:
            try:
                await self._send_lyrics_forward(target, nodes)
                return True
            except Exception as error:
                logger.warning(
                    f"群 {target.group_id} 歌词合并转发失败，改发单条消息: "
                    f"{type(error).__name__}: {error}"
                )
        if fallback_text:
            try:
                await self._send_aiocqhttp_message(
                    target,
                    [{"type": "text", "data": {"text": fallback_text}}],
                )
                return True
            except Exception as error:
                logger.warning(
                    f"群 {target.group_id} 歌词发送失败: {type(error).__name__}"
                )
        return False

    async def _start_broadcast_group_selection(
        self,
        event: AstrMessageEvent,
        song: dict,
        cleanup_message_ids: tuple[Any, ...] = (),
    ) -> None:
        recall_ids = (
            cleanup_message_ids[:1]
            if event.is_private_chat()
            else cleanup_message_ids
        )
        await self._recall_messages(event, *recall_ids)

        group_result = await self._fetch_broadcast_groups(event)
        if group_result is None:
            await self._send_trackable_text(
                event,
                "获取群聊列表失败，请检查 OneBot / NapCat 连接状态后重试",
            )
            return
        available_groups, excluded_count = group_result
        if not available_groups:
            await self._send_trackable_text(
                event,
                "没有找到可群发的目标群聊（机器人尚未加入群聊或已全部被排除）",
            )
            return

        key = self._selection_key(event)
        previous = self._clear_broadcast_session(key)
        if previous:
            await self._recall_messages(event, *previous.message_ids)

        session = BroadcastSession(
            stage="groups",
            song=song,
            available_groups=available_groups,
            excluded_count=excluded_count,
        )
        self._broadcast_sessions[key] = session
        self._reset_broadcast_timeout(key, event)
        prompt = format_group_selection_prompt(
            song,
            available_groups,
            excluded_count,
        )
        prompt_id = await self._send_trackable_text(event, prompt)
        if prompt_id is not None:
            session.message_ids.append(prompt_id)

    async def _deliver_broadcast_to_group(
        self,
        target: GroupTarget,
        group: BroadcastGroup,
        *,
        greeting: str,
        card_json: str,
        voice_url: str,
        song: dict,
        file_task: asyncio.Task[DownloadSource | None],
        lyrics_nodes: list[str],
        lyrics_text: str,
    ) -> GroupDeliveryResult:
        result = GroupDeliveryResult(
            group_id=group.group_id,
            group_name=group.group_name,
        )

        if greeting:
            try:
                await self._send_aiocqhttp_message(
                    target,
                    [{"type": "text", "data": {"text": greeting}}],
                )
                result.greeting_ok = True
            except Exception as error:
                logger.warning(
                    f"群 {group.group_id} 群发祝福语失败: {type(error).__name__}"
                )
                result.greeting_ok = False

        if card_json:
            try:
                await self._send_aiocqhttp_message(
                    target,
                    [{"type": "json", "data": {"data": card_json}}],
                )
                result.card_ok = True
            except Exception as error:
                logger.warning(
                    f"群 {group.group_id} 群发音乐卡片失败: {type(error).__name__}"
                )

        async def upload() -> bool:
            source = await file_task
            if not source:
                return False
            filename = self._download_filename(song, source.url, extension=source.extension)
            try:
                return await self._send_aiocqhttp_download_file(
                    target, filename, source.url, source.size
                )
            except Exception as error:
                logger.warning(f"群 {group.group_id} 群发音频文件失败: {type(error).__name__}")
                return False

        result.voice_ok, result.file_ok = await send_channels(
            self._send_record(target, voice_url), upload()
        )

        if lyrics_nodes or lyrics_text:
            result.lyrics_ok = await self._send_lyrics_to_target(
                target,
                lyrics_nodes,
                lyrics_text,
            )

        return result

    async def _execute_broadcast(
        self,
        event: AstrMessageEvent,
        session: BroadcastSession,
    ) -> None:
        platform_id = event.get_platform_id()
        running = getattr(self, "_broadcast_running", None)
        if running is None:
            running = set()
            self._broadcast_running = running
        running.add(platform_id)
        try:
            song = session.song
            song_id = int(song["id"])
            async with self.sources.media(
                self.music, song, self.music.download_quality
            ) as (voice_url, file_task):
                if not voice_url:
                    await self._send_trackable_text(
                        event,
                        f"呜……亚托莉暂时找不到《{song['name']}》的可用音源，已终止群发",
                    )
                    return

                cover = await self.music.get_cover(song_id)
                card = None
                try:
                    card = await self.signer.sign(
                        url=f"https://music.163.com/song?id={song_id}",
                        audio=voice_url,
                        title=song["name"],
                        desc=song["artist"],
                        image=cover,
                        type_="163",
                    )
                except Exception as error:
                    logger.warning(f"群发卡片签名失败: {type(error).__name__}")
                card_json = json.dumps(card, ensure_ascii=False) if card else ""

                lyrics_nodes, lyrics_text = await self._prepare_broadcast_lyrics(
                    song_id,
                    str(song.get("name", "")),
                )
                self_id = await self._resolve_bot_self_id(event)
                interval = parse_broadcast_interval(
                    self.cfg.get("broadcast_interval_seconds")
                )

                report = BroadcastReport(song=song)
                for index, group in enumerate(session.groups):
                    target = GroupTarget(
                        event.bot,
                        group.group_id,
                        self_id=self_id,
                    )
                    delivery = await self._deliver_broadcast_to_group(
                        target,
                        group,
                        greeting=session.greeting,
                        card_json=card_json,
                        voice_url=voice_url,
                        song=song,
                        file_task=file_task,
                        lyrics_nodes=lyrics_nodes,
                        lyrics_text=lyrics_text,
                    )
                    source = file_task.result() if delivery.file_ok else None
                    await self._record_delivery(
                        event, "群发", song, delivery.voice_ok, delivery.file_ok,
                        group_id=group.group_id, quality=source.quality if source else "",
                    )
                    report.results.append(delivery)
                    if index < len(session.groups) - 1 and interval > 0:
                        await asyncio.sleep(interval)

                await self._send_trackable_text(
                    event,
                    format_broadcast_report(report),
                )
        finally:
            running.discard(platform_id)

    async def _handle_broadcast_input(self, event: AstrMessageEvent):
        key = self._selection_key(event)
        session = self._broadcast_sessions.get(key)
        if not session:
            return

        message = event.message_str.strip()
        if message.startswith(("/点歌群发", "点歌群发")):
            previous = self._clear_broadcast_session(key)
            if previous:
                await self._recall_messages(event, *previous.message_ids)
            return

        event.stop_event()
        input_message_id = self._event_message_id(event)
        if input_message_id is not None:
            normalized_id = str(input_message_id)
            if normalized_id in session.processed_message_ids:
                return
            session.processed_message_ids.add(normalized_id)

        if not message:
            return

        if message in {"/取消", "取消", "/取消群发", "取消群发"}:
            cancelled = self._clear_broadcast_session(key)
            if cancelled:
                recall_ids = list(cancelled.message_ids)
                if not event.is_private_chat():
                    recall_ids.append(input_message_id)
                await self._recall_messages(event, *recall_ids)
            await self._send_trackable_text(
                event,
                "好吧，亚托莉已取消这次点歌群发",
            )
            return

        if session.stage == "groups":
            selected, invalid = parse_group_selection(
                message,
                session.available_groups,
            )
            if not selected:
                self._reset_broadcast_timeout(key, event)
                bad_part = (
                    f"无法识别：{', '.join(invalid[:5])}\n"
                    if invalid
                    else ""
                )
                reminder_id = await self._send_trackable_text(
                    event,
                    f"{bad_part}请回复“全部”，或输入列表中的序号（1-{len(session.available_groups)}）/ 群号"
                    "（多个用空格或逗号分隔），回复“/取消”退出。",
                )
                if reminder_id is not None:
                    session.message_ids.append(reminder_id)
                return

            session.groups = selected
            session.stage = "greeting"
            self._reset_broadcast_timeout(key, event)
            prompt = format_greeting_prompt(
                session.song,
                session.groups,
                total_available=len(session.available_groups),
                excluded_count=session.excluded_count,
            )
            await self._replace_broadcast_prompt(
                event,
                session,
                prompt,
                input_message_id,
            )
            return

        if session.stage == "greeting":
            if message in {"重选", "/重选", "重选群聊"}:
                session.stage = "groups"
                self._reset_broadcast_timeout(key, event)
                prompt = format_group_selection_prompt(
                    session.song,
                    session.available_groups,
                    session.excluded_count,
                )
                await self._replace_broadcast_prompt(
                    event,
                    session,
                    prompt,
                    input_message_id,
                )
                return
            if message in {"跳过", "/跳过", "无", "不发"}:
                session.greeting = ""
            elif len(message) > MAX_GREETING_LENGTH:
                self._reset_broadcast_timeout(key, event)
                await self._replace_broadcast_prompt(
                    event,
                    session,
                    f"祝福语太长啦（最多 {MAX_GREETING_LENGTH} 字），请精简后重新发送，或回复“/取消”退出",
                    input_message_id,
                )
                return
            else:
                session.greeting = message

            session.stage = "confirm"
            self._reset_broadcast_timeout(key, event)
            confirm_text = format_confirm_prompt(
                session.song,
                session.greeting,
                session.groups,
                total_available=len(session.available_groups),
                excluded_count=session.excluded_count,
            )
            await self._replace_broadcast_prompt(
                event,
                session,
                confirm_text,
                input_message_id,
            )
            return

        if message in {"重选", "/重选", "重选群聊"}:
            session.stage = "groups"
            self._reset_broadcast_timeout(key, event)
            prompt = format_group_selection_prompt(
                session.song,
                session.available_groups,
                session.excluded_count,
            )
            await self._replace_broadcast_prompt(
                event,
                session,
                prompt,
                input_message_id,
            )
            return

        if message in {"重填", "修改", "/重填"}:
            session.stage = "greeting"
            self._reset_broadcast_timeout(key, event)
            prompt = format_greeting_prompt(
                session.song,
                session.groups,
                total_available=len(session.available_groups),
                excluded_count=session.excluded_count,
            )
            await self._replace_broadcast_prompt(
                event,
                session,
                prompt,
                input_message_id,
            )
            return

        if message.lower() in {"确认", "确定", "/确认", "开始", "y", "yes"}:
            platform_id = event.get_platform_id()
            if platform_id in self._broadcast_running:
                await self._send_trackable_text(
                    event,
                    "当前平台已有正在进行的点歌群发任务，请等待完成后再试",
                )
                return
            confirmed = self._clear_broadcast_session(key)
            if not confirmed:
                return
            recall_ids = list(confirmed.message_ids)
            if not event.is_private_chat():
                recall_ids.append(input_message_id)
            await self._recall_messages(event, *recall_ids)
            await self._send_trackable_text(
                event,
                f"收到！正在准备音源并向 {len(confirmed.groups)} 个群聊依次群发"
                f"《{confirmed.song['name']}》，完成后亚托莉会向你汇报结果♪",
            )
            self._broadcast_running.add(platform_id)
            task = self._start_background_task(
                self._execute_broadcast(event, confirmed),
                f"群发歌曲《{confirmed.song['name']}》",
            )
            task.add_done_callback(
                lambda _completed, pid=platform_id: self._broadcast_running.discard(pid)
            )
            return

        self._reset_broadcast_timeout(key, event)
        reminder_id = await self._send_trackable_text(
            event,
            "请回复“确认”开始群发，回复“重填”修改祝福语，回复“重选”重选群聊，或回复“/取消”取消。",
        )
        if reminder_id is not None:
            session.message_ids.append(reminder_id)
