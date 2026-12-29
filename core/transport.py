import asyncio
import base64
import json
import re
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from astrbot.api.event import AstrMessageEvent
from astrbot.api import logger
from astrbot.api.message_components import File, Plain
from astrbot.core.message.components import Record

from .music_api import DOWNLOAD_LEVELS, DownloadSource, DownloadTooLargeError, MusicAPI
from .local_library import ALLOWED_AUDIO_EXTENSIONS
from .daily import GroupTarget
from .state import (
    DIRECT_MP3_SIZE_LIMIT,
    LIBRARY_VOICE_TRANSCODE_TIMEOUT,
    MAX_BASE64_VOICE_SIZE,
    QUALITY_DISPLAY_NAMES,
    REMOTE_VOICE_DOWNLOAD_LIMIT,
    VOICE_LOADING_ESTIMATES,
)


class MessageTransport:
    async def _send_record(self, target: AstrMessageEvent | GroupTarget, url: str) -> bool:
        try:
            await self._send_aiocqhttp_message(
                target, [{"type": "record", "data": {"file": url}}]
            )
            return True
        except Exception as error:
            logger.warning(f"群 {target.get_group_id()} 语音发送失败: {type(error).__name__}")
            return False

    @staticmethod
    def _is_aiocqhttp_event(event: AstrMessageEvent | GroupTarget) -> bool:
        if isinstance(event, GroupTarget):
            return True
        try:
            from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
                AiocqhttpMessageEvent,
            )
        except ImportError:
            return False
        return isinstance(event, AiocqhttpMessageEvent)

    @staticmethod
    def _extract_message_id(response: Any) -> Any:
        if isinstance(response, dict):
            if response.get("message_id") is not None:
                return response["message_id"]
            data = response.get("data")
            if isinstance(data, dict):
                return data.get("message_id")
        message_id = getattr(response, "message_id", None)
        if message_id is not None:
            return message_id
        data = getattr(response, "data", None)
        if isinstance(data, dict):
            return data.get("message_id")
        return getattr(data, "message_id", None)

    @staticmethod
    def _event_message_id(event: AstrMessageEvent) -> Any:
        return getattr(getattr(event, "message_obj", None), "message_id", None)

    @staticmethod
    def _ensure_onebot_success(response: Any, action: str) -> None:
        if not isinstance(response, dict):
            return
        status = response.get("status")
        retcode = response.get("retcode")
        if status not in {None, "ok", "async"} or retcode not in {None, 0}:
            raise RuntimeError(f"OneBot {action} 调用失败: {response!r}")

    async def _send_aiocqhttp_message(
        self,
        event: AstrMessageEvent | GroupTarget,
        message: list[dict],
    ) -> Any:
        payloads = {"message": message}
        if event.is_private_chat():
            action = "send_private_msg"
            payloads["user_id"] = event.get_sender_id()
        else:
            action = "send_group_msg"
            payloads["group_id"] = event.get_group_id()
        response = await event.bot.api.call_action(action, **payloads)
        self._ensure_onebot_success(response, action)
        return self._extract_message_id(response)

    async def _send_trackable_text(
        self,
        event: AstrMessageEvent,
        text: str,
    ) -> Any:
        """Send text and return its message ID when the adapter exposes one."""
        if self._is_aiocqhttp_event(event):
            try:
                return await self._send_aiocqhttp_message(
                    event,
                    [{"type": "text", "data": {"text": text}}],
                )
            except Exception as e:
                logger.warning(f"直发提示失败，将使用兼容路径: {type(e).__name__}")
        await event.send(event.plain_result(text))
        return None

    async def _recall_messages(self, event: AstrMessageEvent, *message_ids: Any) -> None:
        if not self._is_aiocqhttp_event(event):
            return
        for message_id in message_ids:
            if message_id is None:
                continue
            try:
                response = await event.bot.api.call_action(
                    "delete_msg",
                    message_id=message_id,
                )
                self._ensure_onebot_success(response, "delete_msg")
            except Exception as e:
                logger.warning(f"撤回消息 {message_id} 失败: {e}")

    @staticmethod
    def _encode_file_base64(path: str | Path) -> str:
        with Path(path).open("rb") as audio_file:
            return base64.b64encode(audio_file.read()).decode("ascii")

    @staticmethod
    async def _transcode_voice_mp3(
        source: Path,
        target: Path,
        timeout: int = LIBRARY_VOICE_TRANSCODE_TIMEOUT,
    ) -> None:
        """Transcode audio into a compact mono 64 kbps MP3 for QQ voice delivery."""
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-y",
                "-i",
                str(source),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "24000",
                "-b:a",
                "64k",
                "-f",
                "mp3",
                str(target),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=timeout,
            )
            if process.returncode != 0:
                detail = stderr.decode("utf-8", errors="replace")[-500:]
                raise RuntimeError(
                    f"ffmpeg exited with {process.returncode}: {detail}"
                )
            if not target.is_file() or target.stat().st_size <= 0:
                raise RuntimeError("ffmpeg did not create a voice file")
        except (asyncio.CancelledError, asyncio.TimeoutError):
            if process and process.returncode is None:
                process.kill()
                await process.communicate()
            raise

    async def _prepare_library_voice(self, song: dict, audio: str) -> str:
        """Create and reuse a compact MP3 rendition for QQ voice delivery."""
        source = Path(audio).resolve(strict=True)
        if (
            source.suffix.lower() == ".mp3"
            and source.stat().st_size <= DIRECT_MP3_SIZE_LIMIT
        ):
            return str(source)

        cache_path = self.library.get_voice_cache_path(song["id"])
        if cache_path.is_file() and cache_path.stat().st_size > 0:
            return str(cache_path)

        locks = getattr(self, "_library_voice_locks", None)
        if locks is None:
            locks = {}
            self._library_voice_locks = locks
        lock = locks.setdefault(str(song["id"]), asyncio.Lock())
        async with lock:
            if cache_path.is_file() and cache_path.stat().st_size > 0:
                return str(cache_path)

            temporary_path = cache_path.with_suffix(".mp3.part")
            temporary_path.unlink(missing_ok=True)
            try:
                await self._transcode_voice_mp3(source, temporary_path)
                temporary_path.replace(cache_path)
                return str(cache_path)
            except asyncio.TimeoutError:
                logger.warning(
                    f"曲库语音转码超过 {LIBRARY_VOICE_TRANSCODE_TIMEOUT} 秒，"
                    "将使用原文件"
                )
            except Exception as e:
                logger.warning(f"曲库语音缓存生成失败，将使用原文件: {e}")
            finally:
                temporary_path.unlink(missing_ok=True)
            return str(source)

    async def _send_local_voice_aiocqhttp(
        self,
        event: AstrMessageEvent,
        song: dict,
        audio: str,
    ) -> None:
        prepared_audio = await self._prepare_library_voice(song, audio)
        if Path(prepared_audio).stat().st_size > MAX_BASE64_VOICE_SIZE:
            raise ValueError("语音文件超过 Base64 发送上限")
        encoded_audio = await asyncio.to_thread(
            self._encode_file_base64,
            prepared_audio,
        )
        await self._send_aiocqhttp_message(
            event,
            [
                {
                    "type": "text",
                    "data": {
                        "text": (
                            f"亚托莉为你播放：{song['name']} - {song['artist']}"
                        )
                    },
                },
                {
                    "type": "record",
                    "data": {"file": f"base64://{encoded_audio}"},
                },
            ],
        )

    async def _send_remote_voice_fallback_aiocqhttp(
        self,
        event: AstrMessageEvent,
        song: dict,
        audio: str,
    ) -> bool:
        """Download and transcode remote audio into a bounded compact MP3 Base64 payload."""
        music = getattr(self, "music", None)
        if not music or not hasattr(music, "download_audio"):
            logger.warning("缺少音频下载客户端，跳过语音 Base64 回退")
            return False

        title = f"亚托莉为你播放：{song['name']} - {song['artist']}"
        with tempfile.TemporaryDirectory(prefix="atri_voice_") as temp_dir:
            root = Path(temp_dir)
            raw_path = root / "source.audio"
            try:
                downloaded = await music.download_audio(
                    audio,
                    raw_path,
                    max_bytes=REMOTE_VOICE_DOWNLOAD_LIMIT,
                )
            except DownloadTooLargeError:
                logger.warning("远程语音文件过大，已跳过 Base64 回退以避免断开 WebSocket")
                return False
            if not downloaded or not raw_path.is_file():
                logger.warning("远程语音下载失败，已中止 Base64 回退")
                return False

            with raw_path.open("rb") as audio_file:
                header = audio_file.read(12)
            if header.startswith(b"CTENFDAM"):
                logger.warning("远程语音为加密音频格式(ncm)，无法转码发送")
                return False

            mp3_path = root / "voice.mp3"
            try:
                await self._transcode_voice_mp3(raw_path, mp3_path)
                send_path = mp3_path
            except FileNotFoundError:
                detected = MusicAPI._detect_audio_header(header)
                raw_size = raw_path.stat().st_size
                if detected in ("mp3", "ogg") and raw_size <= MAX_BASE64_VOICE_SIZE:
                    send_path = raw_path
                else:
                    logger.warning(
                        "未安装 ffmpeg 且远程语音不适合直接 Base64 发送，已中止回退"
                    )
                    return False
            except asyncio.TimeoutError:
                logger.warning("远程语音转码超时，已中止 Base64 回退")
                return False
            except Exception as e:
                logger.warning(f"远程语音转码失败，已中止 Base64 回退: {type(e).__name__}")
                return False

            if send_path.stat().st_size > MAX_BASE64_VOICE_SIZE:
                logger.warning("转码后的语音文件仍超过 Base64 发送上限，已跳过发送")
                return False

            try:
                encoded_audio = await asyncio.to_thread(
                    self._encode_file_base64,
                    send_path,
                )
                await self._send_aiocqhttp_message(
                    event,
                    [
                        {"type": "text", "data": {"text": title}},
                        {
                            "type": "record",
                            "data": {"file": f"base64://{encoded_audio}"},
                        },
                    ],
                )
                return True
            except Exception as e:
                logger.warning(f"远程语音 Base64 发送失败: {type(e).__name__}")
                return False

    async def _send_voice(self, event: AstrMessageEvent, song: dict, audio: str) -> bool:
        title = f"亚托莉为你播放：{song['name']} - {song['artist']}"
        is_remote_audio = MusicAPI._is_http_url(audio)

        # 直接把 URL 交给 OneBot/NapCat，避免 AstrBot 先下载再转 Base64。
        if self._is_aiocqhttp_event(event) and is_remote_audio:
            try:
                await self._send_aiocqhttp_message(
                    event,
                    [
                        {"type": "text", "data": {"text": title}},
                        {"type": "record", "data": {"file": audio}},
                    ],
                )
                return True
            except Exception as e:
                logger.warning(
                    f"语音直链发送失败，将尝试本地转码 Base64 回退: {type(e).__name__}"
                )
            return await self._send_remote_voice_fallback_aiocqhttp(event, song, audio)

        if self._is_aiocqhttp_event(event) and not is_remote_audio:
            try:
                await self._send_local_voice_aiocqhttp(event, song, audio)
                return True
            except Exception as e:
                logger.warning(f"曲库语音发送失败: {e}")
                return False

        try:
            record = (
                Record.fromURL(audio)
                if is_remote_audio
                else Record.fromFileSystem(audio)
            )
            await event.send(event.chain_result([
                Plain(title),
                record,
            ]))
            return True
        except Exception as e:
            logger.warning(f"语音发送失败: {type(e).__name__}")
            return False

    async def _send_voice_loading_notice(self, event: AstrMessageEvent) -> Any:
        quality = self.music.audio_quality
        low, high = VOICE_LOADING_ESTIMATES.get(quality, (10, 30))
        quality_name = QUALITY_DISPLAY_NAMES.get(quality, quality)
        text = (
            f"语音正在加载中～{quality_name}预计需要 {low}～{high} 秒，"
            "亚托莉马上回来♪"
        )

        if self._is_aiocqhttp_event(event):
            try:
                return await self._send_aiocqhttp_message(
                    event,
                    [{"type": "text", "data": {"text": text}}],
                )
            except Exception as e:
                logger.warning(f"直发语音加载提示失败，将使用兼容路径: {e}")

        try:
            await event.send(event.plain_result(text))
        except Exception as e:
            logger.warning(f"发送语音加载提示失败: {e}")
        return None

    async def _send_library_loading_notice(
        self,
        event: AstrMessageEvent,
        song: dict,
    ) -> Any:
        text = f"亚托莉正在从曲库准备《{song['name']}》的语音，请稍等一下♪"
        if self._is_aiocqhttp_event(event):
            try:
                return await self._send_aiocqhttp_message(
                    event,
                    [{"type": "text", "data": {"text": text}}],
                )
            except Exception as e:
                logger.warning(f"直发曲库加载提示失败，将使用兼容路径: {e}")
        try:
            await event.send(event.plain_result(text))
        except Exception as e:
            logger.warning(f"发送曲库加载提示失败: {e}")
        return None

    async def _send_download_loading_notice(
        self,
        event: AstrMessageEvent,
        title: str,
        quality: str,
        requested: str,
    ) -> Any:
        quality_name = QUALITY_DISPLAY_NAMES.get(quality, quality)
        prefix = "亚托莉即将开始下载"
        if quality in DOWNLOAD_LEVELS:
            if DOWNLOAD_LEVELS.index(quality) > DOWNLOAD_LEVELS.index(requested):
                prefix = f"暂时没拿到{QUALITY_DISPLAY_NAMES[requested]}，亚托莉改为下载"
        elif requested in ("lossless", "hires"):
            prefix = f"暂时没拿到{QUALITY_DISPLAY_NAMES[requested]}，亚托莉改为下载"
        text = f"{prefix}《{title}》的{quality_name}版本，稍等哦～"
        try:
            return await self._send_trackable_text(event, text)
        except Exception as e:
            logger.warning(f"发送歌曲下载提示失败: {type(e).__name__}")
        return None

    async def _send_card(
        self,
        event: AstrMessageEvent,
        song: dict,
        audio: str,
        cover: str,
    ) -> bool:
        if not self._is_aiocqhttp_event(event):
            return False

        try:
            card = await self.signer.sign(
                url=f"https://music.163.com/song?id={song['id']}",
                audio=audio,
                title=song["name"],
                desc=song["artist"],
                image=cover,
                type_="163",
            )
            if not card:
                return False

            await self._send_aiocqhttp_message(
                event,
                [
                    {
                        "type": "json",
                        "data": {"data": json.dumps(card, ensure_ascii=False)},
                    }
                ],
            )
            return True
        except Exception as e:
            logger.warning(f"Ark 卡片发送失败，继续尝试语音: {e}")
            return False

    @staticmethod
    def _download_filename(song: dict, audio_url: str, *, extension: str = "") -> str:
        extension = extension or Path(urlsplit(audio_url).path).suffix.lower()
        if extension not in ALLOWED_AUDIO_EXTENSIONS:
            extension = ".mp3"
        name = str(song.get("name", "")).strip()
        artist = str(song.get("artist", "")).strip()
        query = str(song.get("query", "")).strip()
        if query and query.casefold() in name.casefold():
            stem = query
        elif (
            name
            and artist
            and artist != "未知歌手"
            and artist.casefold() not in name.casefold()
        ):
            stem = f"{name}-{artist}"
        else:
            stem = name or ("" if artist == "未知歌手" else artist)
        stem = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", stem)
        stem = re.sub(r"\s+", " ", stem).strip(" .")
        if not stem:
            stem = f"song-{song.get('id', 'unknown')}"
        return f"{stem[:120].rstrip(' .')}{extension}"

    async def _send_download_file(
        self,
        event: AstrMessageEvent,
        file_path: Path,
        filename: str,
        audio_url: str = "",
    ) -> bool:
        try:
            await event.send(event.chain_result([
                File(name=filename, file=str(file_path)),
            ]))
            return True
        except Exception as e:
            logger.warning(f"本地歌曲文件发送失败: {type(e).__name__}")
        if not audio_url:
            return False
        try:
            await event.send(event.chain_result([
                File(name=filename, url=audio_url),
            ]))
            return True
        except Exception as e:
            logger.warning(f"直链歌曲文件发送失败: {type(e).__name__}")
            return False

    @staticmethod
    def _log_upload_error(stage: str, error: Exception, response: Any = None) -> None:
        code = getattr(error, "retcode", None)
        if isinstance(response, dict):
            code = response.get("retcode", code)
        if not re.fullmatch(r"-?[0-9]{1,10}", str(code)):
            code = "unknown"
        logger.warning(f"NapCat {stage} 异常: {type(error).__name__}, retcode={code}")

    async def _group_file_delivered(
        self, event: AstrMessageEvent | GroupTarget, filename: str, size: int, started: int
    ) -> bool:
        response = None
        try:
            if isinstance(event, GroupTarget) and not event.self_id:
                login = await asyncio.wait_for(event.bot.api.call_action("get_login_info"), 5)
                event.self_id = str(login.get("data", login)["user_id"])
            response = await asyncio.wait_for(
                event.bot.api.call_action(
                    "get_group_root_files", group_id=event.get_group_id()
                ),
                timeout=5,
            )
            self._ensure_onebot_success(response, "get_group_root_files")
            data = response.get("data", response)
            files = data.get("files")
            if not isinstance(files, list):
                return False
            return any(
                isinstance(item, dict)
                and item.get("file_name") == filename
                and str(item.get("file_size")) == str(size)
                and str(item.get("upload_uin", item.get("uploader"))) == str(event.get_self_id())
                and type(item.get("upload_time")) is int
                and item["upload_time"] >= started
                for item in files
            )
        except Exception as error:
            self._log_upload_error("get_group_root_files", error, response)
            return False

    async def _send_aiocqhttp_download_file(
        self,
        event: AstrMessageEvent | GroupTarget,
        filename: str,
        audio_url: str,
        size: int | None = None,
    ) -> bool:
        """Check for a completed upload before retrying an ambiguous failure."""
        started = int(time.time())
        response = None
        try:
            response = await event.bot.api.call_action(
                "upload_group_file",
                group_id=event.get_group_id(),
                file=audio_url,
                name=filename,
            )
            self._ensure_onebot_success(response, "upload_group_file")
            return True
        except Exception as error:
            self._log_upload_error("upload_group_file", error, response)
        if size and await self._group_file_delivered(event, filename, size, started):
            return True
        response = None
        try:
            response = await event.bot.api.call_action(
                "send_group_msg",
                group_id=event.get_group_id(),
                message=[{
                    "type": "file",
                    "data": {"file": audio_url, "name": filename},
                }],
            )
            self._ensure_onebot_success(response, "send_group_msg")
            return True
        except Exception as error:
            self._log_upload_error("send_group_msg", error, response)
            return False

    async def _send_song_file(
        self,
        event: AstrMessageEvent,
        song: dict,
        file_task: asyncio.Future[DownloadSource | None],
        requested: str | None,
        title: str = "",
    ) -> bool:
        """Only the file branch waits for quality fallback and format validation."""
        source = await file_task
        if not source or not requested:
            return False
        audio = source.url
        filename = self._download_filename(song, audio, extension=source.extension)
        loading_message_id = await self._send_download_loading_notice(
            event, title or song["name"], source.quality, requested
        )
        try:
            if self._is_aiocqhttp_event(event):
                return await self._send_aiocqhttp_download_file(
                    event, filename, audio, source.size
                )
            with tempfile.TemporaryDirectory(prefix="atri_music_") as temp_dir:
                file_path = Path(temp_dir) / filename
                if await self.music.download_audio(audio, file_path):
                    return await self._send_download_file(event, file_path, filename, audio)
                return False
        except Exception as error:
            logger.warning(f"点歌文件上传失败: {type(error).__name__}")
            return False
        finally:
            if loading_message_id is not None:
                await self._recall_messages(event, loading_message_id)
