"""Regression tests: unreadable metadata (#5) and retryable deletion (#7)."""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

import pytest
from homeassistant.components.backup import BackupAgentError
from homeassistant.core import HomeAssistant

from custom_components.internxt.aiointernxt import (
    DriveFile,
    InternxtAuthError,
    InternxtConnectionError,
    InternxtNotFoundError,
)

from .common import MockConfigEntry
from .conftest import FakeClient
from .test_init_backup import BACKUP, DATA, _agent, _stream, setup_integration  # noqa: F401

OTHER = dataclasses.replace(
    BACKUP,
    backup_id="def456",
    date="2026-10-21T12:00:00.000Z",
    name="Automatic backup 2026.10.3",
)


async def _upload(agent: Any, backup: Any) -> None:
    async def open_stream() -> Any:
        return _stream()

    await agent.async_upload_backup(
        open_stream=open_stream, backup=backup, on_progress=lambda **kw: None
    )


def _expire(agent: Any) -> None:
    """Forget everything the agent knows, so the next call lists Internxt again."""
    agent._cache_expires = 0
    agent._cache.clear()
    agent._recent.clear()


def _metadata_of(fake_client: FakeClient, backup_id: str) -> DriveFile:
    return next(
        f
        for f in fake_client.files.values()
        if f.type == "json" and backup_id.encode() in fake_client.data[f.uuid]
    )


def _fail_download_for(
    monkeypatch: pytest.MonkeyPatch, fake_client: FakeClient, uuid: str, error: Exception
) -> None:
    original = fake_client.download_bytes

    async def download_bytes(file: DriveFile) -> bytes:
        if file.uuid == uuid:
            raise error
        return await original(file)

    monkeypatch.setattr(fake_client, "download_bytes", download_bytes)


# ------------------------------------------------------------------ #5


async def test_unreadable_metadata_keeps_healthy_backups_available(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_client: FakeClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    agent = _agent(hass, setup_integration)
    await _upload(agent, BACKUP)
    await _upload(agent, OTHER)
    broken = _metadata_of(fake_client, OTHER.backup_id)
    _fail_download_for(
        monkeypatch, fake_client, broken.uuid, InternxtNotFoundError("not found")
    )
    _expire(agent)

    with caplog.at_level(logging.WARNING):
        assert await agent.async_list_backups() == [BACKUP]
    assert broken.name in caplog.text

    _expire(agent)
    assert await agent.async_get_backup(BACKUP.backup_id) == BACKUP
    stream = await agent.async_download_backup(BACKUP.backup_id)
    assert b"".join([c async for c in stream]) == DATA


async def test_auth_error_on_metadata_still_fails_the_listing(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_client: FakeClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = _agent(hass, setup_integration)
    await _upload(agent, BACKUP)
    await _upload(agent, OTHER)
    meta = _metadata_of(fake_client, OTHER.backup_id)
    _fail_download_for(monkeypatch, fake_client, meta.uuid, InternxtAuthError("401"))
    _expire(agent)

    with pytest.raises(BackupAgentError) as err:
        await agent.async_list_backups()
    assert err.value.translation_key == "auth_failed"
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == ["reauth"]


# ------------------------------------------------------------------ #7


def _fail_metadata_delete_once(
    monkeypatch: pytest.MonkeyPatch, fake_client: FakeClient, uuid: str
) -> None:
    original = fake_client.delete_file
    failed: list[str] = []

    async def delete_file(file_uuid: str) -> None:
        if file_uuid == uuid and not failed:
            failed.append(file_uuid)
            raise InternxtConnectionError("temporary failure")
        await original(file_uuid)

    monkeypatch.setattr(fake_client, "delete_file", delete_file)


@pytest.mark.parametrize("refresh_between", [False, True])
async def test_partially_failed_delete_can_be_retried(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_client: FakeClient,
    monkeypatch: pytest.MonkeyPatch,
    refresh_between: bool,
) -> None:
    agent = _agent(hass, setup_integration)
    await _upload(agent, BACKUP)
    await _upload(agent, OTHER)
    meta = _metadata_of(fake_client, BACKUP.backup_id)
    hass.config_entries.async_update_entry(setup_integration, options={"deletion_mode": "standard"})
    _fail_metadata_delete_once(monkeypatch, fake_client, meta.uuid)
    _expire(agent)

    with pytest.raises(BackupAgentError):
        await agent.async_delete_backup(BACKUP.backup_id)
    # the archive is gone, its metadata is left behind
    assert meta.uuid in fake_client.files
    assert not any(
        f.type == "tar" and f.plain_name in meta.plain_name
        for f in fake_client.files.values()
    )

    if refresh_between:
        _expire(agent)
    await agent.async_delete_backup(BACKUP.backup_id)

    assert meta.uuid not in fake_client.files
    assert await agent.async_list_backups() == [OTHER]
    _expire(agent)
    assert await agent.async_list_backups() == [OTHER]
    # the other backup is untouched
    assert len(fake_client.files) == 2
