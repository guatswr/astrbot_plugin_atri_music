"""Shared media delivery policy. Each channel may succeed independently."""
import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import NamedTuple

from astrbot.api import logger


class DeliveryResult(NamedTuple):
    voice: bool
    file: bool

    @property
    def delivered(self) -> bool:
        return self.voice or self.file


@dataclass(frozen=True)
class PlaybackResult:
    delivered: bool
    reply: str = ""


async def send_channels(
    voice: Awaitable[bool], file: Awaitable[bool] | None = None,
) -> DeliveryResult:
    """Isolate ordinary errors, but cancel and drain both sends on cancellation."""
    async def send(label: str, operation: Awaitable[bool]) -> bool:
        try:
            return bool(await operation)
        except Exception as error:
            logger.warning(f"{label}发送失败: {type(error).__name__}")
            return False

    if file is None:
        return DeliveryResult(await send("语音", voice), False)
    tasks = [asyncio.create_task(send("语音", voice)), asyncio.create_task(send("文件", file))]
    try:
        return DeliveryResult(*await asyncio.gather(*tasks))
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
