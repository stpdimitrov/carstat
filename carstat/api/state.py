from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from carstat.config import Settings

Enqueue = Callable[[uuid.UUID], Awaitable[None]]


@dataclass
class ApiState:
    settings: Settings
    sessions: async_sessionmaker[AsyncSession]
    redis: Any  # redis.asyncio / ArqRedis
    enqueue: Enqueue
