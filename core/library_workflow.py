import asyncio
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from astrbot.api.event import AstrMessageEvent
from astrbot.api import logger
from astrbot.api.message_components import File

from .music_api import DownloadTooLargeError, MusicAPI
from .state import (
    LIBRARY_FILE_TIMEOUT,
    LIBRARY_METADATA_TIMEOUT,
    LibraryUploadSession,
    MAX_LIBRARY_FILE_SIZE,
)


class LibraryWorkflow:
    def _clear_library_upload(self, key: str) -> LibraryUploadSession | None:
        session = self._library_uploads.pop(key, None)
        if (
            session
            and session.timeout_task
            and session.timeout_task is not asyncio.current_task()
        ):
            session.timeout_task.cancel()
        return session

    async def _expire_library_upload(
        self,
        key: str,
        event: AstrMessageEvent,
        expected_stage: str,
    ) -> None:
        delay = (
            LIBRARY_METADATA_TIMEOUT
            if expected_stage == "metadata"
            else LIBRARY_FILE_TIMEOUT
        )
        try:
            await asyncio.sleep(delay)
            session = self._library_uploads.get(key)
            if not session or session.stage != expected_stage:
                return
            expired = self._clear_library_upload(key)
            if expired:
                await self._recall_messages(event, *expired.message_ids)
            await self._send_trackable_text(
                event,
                "曲库上传已超时，需要的话请重新发送 /曲库上传",
            )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"发送曲库上传超时提示失败: {e}")

    def _reset_library_upload_timeout(
        self,
        key: str,
        event: AstrMessageEvent,
    ) -> None:
        session = self._library_uploads.get(key)
        if not session:
            return
        if session.timeout_task:
            session.timeout_task.cancel()
        session.timeout_task = asyncio.create_task(
            self._expire_library_upload(key, event, session.stage)
        )

    @staticmethod
    def _parse_library_metadata(text: str) -> tuple[str, str] | None:
        separators = list(re.finditer(r"\s*[-－—]\s*", text.strip()))
        if not separators:
            return None
        separator = separators[-1]
        name = text[:separator.start()].strip()
        artist = text[separator.end():].strip()
        if not name or not artist or len(name) > 100 or len(artist) > 100:
            return None
        return name, artist

    @staticmethod
    def _declared_file_size(event: AstrMessageEvent, component: File) -> int | None:
        sizes = []
        for attribute in ("size", "file_size", "size_bytes"):
            value = getattr(component, attribute, None)
            try:
                if value is not None:
                    sizes.append(int(value))
            except (TypeError, ValueError):
                pass

        raw_event = getattr(getattr(event, "message_obj", None), "raw_message", None)
        raw_segments = None
        if isinstance(raw_event, dict):
            raw_segments = raw_event.get("message")
        else:
            raw_segments = getattr(raw_event, "message", None)
            if raw_segments is None and hasattr(raw_event, "get"):
                raw_segments = raw_event.get("message")
        if not isinstance(raw_segments, list):
            return max(sizes) if sizes else None
        for segment in raw_segments:
            if not isinstance(segment, dict) or segment.get("type") != "file":
                continue
            data = segment.get("data")
            if not isinstance(data, dict):
                continue
            for key in ("file_size", "size"):
                try:
                    if data.get(key) is not None:
                        sizes.append(int(data[key]))
                except (TypeError, ValueError):
                    pass
        return max(sizes) if sizes else None

    @staticmethod
    def _copy_local_file_limited(source: Path, destination: Path) -> None:
        written = 0
        with source.open("rb") as source_file, destination.open("wb") as output:
            while chunk := source_file.read(256 * 1024):
                if written + len(chunk) > MAX_LIBRARY_FILE_SIZE:
                    raise DownloadTooLargeError
                output.write(chunk)
                written += len(chunk)

    async def _store_library_file(
        self,
        component: File,
        name: str,
        artist: str,
    ) -> dict:
        original_name = str(component.name or "audio")
        source = await component.get_file(allow_return_url=True)
        if not source:
            raise ValueError("无法取得上传文件")

        source_name = original_name
        if not Path(source_name).suffix and MusicAPI._is_http_url(source):
            source_name = Path(urlsplit(source).path).name
        extension = self.library.validate_extension(source_name)
        if not extension:
            raise ValueError("仅支持 mp3、flac、m4a、aac、ogg、opus、wav、wma、ape")

        staging_path = self.library.create_staging_path(extension)
        try:
            if MusicAPI._is_http_url(source):
                downloaded = await self.music.download_audio(
                    source,
                    staging_path,
                    max_bytes=MAX_LIBRARY_FILE_SIZE,
                )
                if not downloaded:
                    raise ValueError("音频文件下载失败")
            else:
                local_source = Path(await component.get_file()).resolve(strict=True)
                if local_source.stat().st_size > MAX_LIBRARY_FILE_SIZE:
                    raise DownloadTooLargeError
                await asyncio.to_thread(
                    self._copy_local_file_limited,
                    local_source,
                    staging_path,
                )

            size_bytes = staging_path.stat().st_size
            if size_bytes <= 0:
                raise ValueError("音频文件为空")
            if size_bytes > MAX_LIBRARY_FILE_SIZE:
                raise DownloadTooLargeError
            return await asyncio.to_thread(
                self.library.add_song,
                name=name,
                artist=artist,
                original_name=original_name,
                staging_path=staging_path,
                extension=extension,
                size_bytes=size_bytes,
            )
        finally:
            staging_path.unlink(missing_ok=True)

    async def _replace_library_upload_notice(
        self,
        event: AstrMessageEvent,
        session: LibraryUploadSession,
        text: str,
        *additional_message_ids: Any,
    ) -> None:
        if session.notice_text == text:
            await self._recall_messages(event, *additional_message_ids)
            return
        await self._recall_messages(
            event,
            *session.message_ids,
            *additional_message_ids,
        )
        session.message_ids.clear()
        message_id = await self._send_trackable_text(event, text)
        session.notice_text = text
        if message_id is not None:
            session.message_ids.append(message_id)

    async def _library_menu(self, event: AstrMessageEvent, command: str) -> str | None:
        arg = self._extract_keyword(event.message_str, ("/" + command, command))
        try:
            if command == "曲库详情":
                return await asyncio.to_thread(self.library.details, arg)
            hidden = command == "曲库管理"
            if hidden:
                parts = arg.split(maxsplit=2)
                if not parts:
                    return (
                        "管理员操作（所有群共享）\n"
                        "/曲库管理 查重 [页码]\n/曲库管理 编辑 编号 歌名|歌手\n"
                        "/曲库管理 标签 编号 标签1 标签2（填 - 清空）\n"
                        "/曲库管理 下架 编号\n/曲库管理 已下架 [页码]\n"
                        "/曲库管理 恢复 编号"
                    )
                if parts[0] == "查重":
                    page_text = arg.removeprefix("查重").strip() or "1"
                    if not re.fullmatch(r"[1-9][0-9]{0,5}", page_text):
                        return "请输入正整数页码。"
                    return await asyncio.to_thread(self.library.duplicates, int(page_text))
                if parts[0] != "已下架":
                    if len(parts) < 2:
                        return "请附上歌曲编号，发送 /曲库管理 查看用法。"
                    return await asyncio.to_thread(
                        self.library.manage, parts[1], parts[0], parts[2] if len(parts) > 2 else ""
                    )
                arg = arg.removeprefix("已下架").strip()
            page = 1
            tag = ""
            if command == "曲库列表" and arg.startswith("#"):
                tag, _, arg = arg[1:].partition(" ")
                if not tag:
                    return "请在 # 后填写标签。"
            if arg:
                if not re.fullmatch(r"[1-9][0-9]{0,5}", arg.strip()):
                    return "请输入正整数页码。按标签查询示例 /曲库列表 #东方 1"
                page = int(arg)
            if command == "曲库分类":
                tags = await asyncio.to_thread(self.library.categories)
                offset = (page - 1) * 20
                lines = [f"#{label}（{count} 首）" for label, count in tags[offset:offset + 20]]
                if not lines:
                    return "本页暂无标签。"
                if len(tags) > offset + 20:
                    lines.append(f"下一页 /曲库分类 {page + 1}")
                return "曲库分类 · /曲库列表 #标签\n" + "\n".join(lines)

            rows = await asyncio.to_thread(self.library.browse, page, tag, hidden=hidden)
            if not rows:
                return "本页暂无曲库歌曲。"
            title = "已下架" if hidden else "本地曲库"
            lines = [f"{title} · 第 {page} 页" + (f" · #{tag}" if tag else "")]
            for i, song in enumerate(rows[:10], 1):
                status = "" if song["path"] else " [文件缺失]"
                lines.append(f"{i}. {song['name']} — {song['artist']}  {song['code']}{status}")
            if len(rows) > 10:
                prefix = "/曲库管理 已下架" if hidden else "/曲库列表"
                lines.append("下一页 " + prefix + (f" #{tag}" if tag else "") + f" {page + 1}")
            if hidden:
                return "\n".join(lines)
            lines.append("回复序号播放，发送 /曲库详情 编号 查看歌曲信息。")
            await self._show_choices(event, rows[:10], "\n".join(lines), "library")
        except ValueError as error:
            return str(error)
        except (OSError, sqlite3.Error) as error:
            logger.warning(f"曲库操作失败: {type(error).__name__}")
            return "曲库暂时不可用，请稍后重试。"

    async def _handle_library_upload_input(self, event: AstrMessageEvent):
        key = self._selection_key(event)
        session = self._library_uploads.get(key)
        if not session:
            return

        message = event.message_str.strip()
        if message in {"/曲库上传", "曲库上传"}:
            previous = self._clear_library_upload(key)
            if previous:
                await self._recall_messages(event, *previous.message_ids)
            return

        event.stop_event()
        input_message_id = self._event_message_id(event)
        if input_message_id is not None:
            normalized_message_id = str(input_message_id)
            if normalized_message_id in session.processed_message_ids:
                return
            session.processed_message_ids.add(normalized_message_id)
        if message in {"/取消", "取消", "/取消上传", "取消上传"}:
            cancelled = self._clear_library_upload(key)
            if cancelled:
                await self._recall_messages(
                    event,
                    *cancelled.message_ids,
                    input_message_id,
                )
            await self._send_trackable_text(
                event,
                "好吧，亚托莉已取消这次曲库上传",
            )
            return

        if session.stage == "metadata":
            metadata = ("", "") if message == "自动" else self._parse_library_metadata(message)
            if not metadata:
                self._reset_library_upload_timeout(key, event)
                await self._replace_library_upload_notice(
                    event,
                    session,
                    "格式不对哦，请按“歌名-作者”发送，例如："
                    "Grand Blue-湘南乃風\n发送 /取消 可退出上传",
                    input_message_id,
                )
                return
            session.name, session.artist = metadata
            session.stage = "file"
            self._reset_library_upload_timeout(key, event)
            await self._replace_library_upload_notice(
                event,
                session,
                (f"记下啦：《{session.name}》- {session.artist}\n" if session.name else
                 "将自动读取音频信息。\n") + "现在请上传一个音频文件，大小不能超过 50 MB",
                input_message_id,
            )
            return

        files = [
            component
            for component in event.get_messages()
            if isinstance(component, File)
        ]
        if len(files) != 1:
            if not message and not files:
                return
            self._reset_library_upload_timeout(key, event)
            await self._replace_library_upload_notice(
                event,
                session,
                "请一次上传一个音频文件，大小不能超过 50 MB",
                input_message_id,
            )
            return

        component = files[0]
        declared_size = self._declared_file_size(event, component)
        if declared_size is not None and declared_size > MAX_LIBRARY_FILE_SIZE:
            self._reset_library_upload_timeout(key, event)
            await self._replace_library_upload_notice(
                event,
                session,
                "这个文件超过 50 MB 啦，请换一个更小的音频文件",
                input_message_id,
            )
            return

        try:
            song = await self._store_library_file(
                component,
                session.name,
                session.artist,
            )
        except DownloadTooLargeError:
            self._reset_library_upload_timeout(key, event)
            await self._replace_library_upload_notice(
                event,
                session,
                "这个文件实际大小超过 50 MB，请换一个文件",
                input_message_id,
            )
            return
        except (OSError, ValueError) as e:
            detail = "文件读写失败，请重新上传" if isinstance(e, OSError) else str(e)
            self._reset_library_upload_timeout(key, event)
            await self._replace_library_upload_notice(
                event,
                session,
                f"音频没有保存成功：{detail}",
                input_message_id,
            )
            return
        except Exception as e:
            logger.exception(f"曲库音频保存失败: {e}")
            self._reset_library_upload_timeout(key, event)
            await self._replace_library_upload_notice(
                event,
                session,
                "曲库保存时出了点问题，请稍后重试",
                input_message_id,
            )
            return

        completed = self._clear_library_upload(key)
        if completed:
            await self._recall_messages(
                event,
                *completed.message_ids,
                input_message_id,
            )
        if song.get("path") and self._is_aiocqhttp_event(event):
            self._start_background_task(
                self._prepare_library_voice(song, song["path"]),
                f"预生成《{song['name']}》语音缓存",
            )
        size_mb = song["size_bytes"] / 1024 / 1024
        await self._send_trackable_text(
            event,
            f"曲库上传完成♪《{song['name']}》- {song['artist']} "
            f"({size_mb:.1f} MB) 编号 {song.get('code', '')}",
        )

    async def _handle_library_upload(self, event: AstrMessageEvent):
        key = self._selection_key(event)
        previous_selection = self._clear_pending_selection(key)
        if previous_selection and previous_selection.prompt_message_id is not None:
            await self._recall_messages(
                event,
                previous_selection.prompt_message_id,
            )
        previous_upload = self._clear_library_upload(key)
        if previous_upload:
            await self._recall_messages(event, *previous_upload.message_ids)
        previous_broadcast = self._clear_broadcast_session(key)
        if previous_broadcast:
            await self._recall_messages(event, *previous_broadcast.message_ids)
        session = LibraryUploadSession()
        command_message_id = self._event_message_id(event)
        if command_message_id is not None:
            session.message_ids.append(command_message_id)
        self._library_uploads[key] = session
        self._reset_library_upload_timeout(key, event)
        prompt_text = (
            "回复“自动”读取音频标签，或发送“歌名-作者”\n"
            "例如：皇后大道东-罗大佑\n发送 /取消 可退出上传"
        )
        prompt_message_id = await self._send_trackable_text(event, prompt_text)
        session.notice_text = prompt_text
        if prompt_message_id is not None:
            session.message_ids.append(prompt_message_id)
        event.stop_event()
