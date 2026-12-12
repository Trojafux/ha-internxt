"""Non-secret health data and a local record of verified uploads."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


@dataclass
class BackupHealth:
    """One writer lock and one state per integration entry, shared by agents."""

    hass: HomeAssistant
    entry_id: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    records: dict[str, dict[str, Any]] = field(default_factory=dict)
    status: str = "idle"
    verification: str = "unknown"
    last_upload: datetime | None = None
    last_access: datetime | None = None
    last_rotation: datetime | None = None
    last_size: int | None = None
    backup_count: int | None = None
    orphans: int | None = None
    failures: int = 0
    retries: int = 0
    refresh_status: str = "unknown"
    retention_status: str = "idle"
    last_error: str | None = None

    @property
    def signal(self) -> str:
        return f"{DOMAIN}_health_{self.entry_id}"

    def changed(self, *, accessed: bool = False) -> None:
        if accessed:
            self.last_access = dt_util.utcnow()
        async_dispatcher_send(self.hass, self.signal)

    @cached_property
    def store(self) -> Store:
        return Store(self.hass, 1, f"{DOMAIN}.verified.{self.entry_id}")

    async def restore(self) -> None:
        """A missing ledger cannot authorize deletion of existing backups."""
        try:
            data = await self.store.async_load() or {}
            self.failures = int(data.get("failures", 0))
            self.last_size = data.get("last_size")
            if data.get("last_upload"):
                self.last_upload = dt_util.parse_datetime(data["last_upload"])
            if isinstance(data.get("records"), dict):
                self.records = data["records"]
        except (OSError, ValueError, TypeError, AttributeError):
            _LOGGER.warning("Cannot restore backup history, starting without pruning rights")

    async def save(self) -> None:
        await self.store.async_save({
            "records": self.records,
            "failures": self.failures,
            "last_size": self.last_size,
            "last_upload": self.last_upload.isoformat() if self.last_upload else None,
        })
