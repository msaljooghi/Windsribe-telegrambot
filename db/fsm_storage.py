from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StateType, StorageKey

from .database import Database


def _serialize_key(key: StorageKey) -> str:
    return json.dumps(
        [
            key.bot_id,
            key.chat_id,
            key.user_id,
            key.thread_id,
            key.business_connection_id,
            key.destiny,
        ],
        separators=(",", ":"),
    )


class SQLiteStorage(BaseStorage):
    """Persistent aiogram FSM storage backed by the bot's SQLite database."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        state_str = state.state if isinstance(state, State) else state
        await self._db.fsm_set_state(_serialize_key(key), state_str)

    async def get_state(self, key: StorageKey) -> str | None:
        return await self._db.fsm_get_state(_serialize_key(key))

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        await self._db.fsm_set_data(_serialize_key(key), data)

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        return await self._db.fsm_get_data(_serialize_key(key))

    async def close(self) -> None:
        # Connection lifecycle is managed by Database.close() in main.py
        return None
