"""Integration tests with no real account, storage or network."""

from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.backup import BackupAgentError
from homeassistant.exceptions import ServiceValidationError

from custom_components.internxt import async_refresh_token
from custom_components.internxt.aiointernxt import InternxtAuthError, InternxtConnectionError
from custom_components.internxt.health import BackupHealth

from .test_backup_robustness import OTHER, _upload
from .test_init_backup import BACKUP, DATA, _agent, setup_integration  # noqa: F401


async def test_archive_default(hass, loaded, fake_client):
    agent = _agent(hass, loaded)
    await _upload(agent, BACKUP)
    health = loaded.runtime_data.health
    assert (health.status, health.verification) == ("verified", "size_metadata")
    assert health.last_access and health.last_upload and health.last_rotation
    assert health.backup_count == 1 and health.orphans == 0
    restored = BackupHealth(hass, loaded.entry_id)
    await restored.restore()
    assert restored.records == health.records
    assert restored.last_size == BACKUP.size
    with pytest.raises(BackupAgentError, match=".*"):
        await agent.async_delete_backup(BACKUP.backup_id)
    with pytest.raises(BackupAgentError):
        await _upload(agent, BACKUP)
    assert len(fake_client.files) == 2
    assert not fake_client.trashed and not fake_client.deleted


async def test_trash(hass, loaded, fake_client):
    hass.config_entries.async_update_entry(loaded, options={"deletion_mode": "trash"})
    agent = _agent(hass, loaded)
    await _upload(agent, BACKUP)
    await agent.async_delete_backup(BACKUP.backup_id)
    assert len(fake_client.trashed) == 2 and fake_client.deleted == []


async def test_age_and_floor(hass, loaded, fake_client):
    hass.config_entries.async_update_entry(loaded, options={"archive_days": 1, "minimum_copies": 2})
    agent = _agent(hass, loaded)
    await _upload(agent, BACKUP)
    history = loaded.runtime_data.health.records
    first = next(iter(history))
    history[first]["time"] -= 300000
    await _upload(agent, OTHER)
    assert not fake_client.trashed
    await _upload(agent, replace(OTHER, backup_id="third", name="Third"))
    assert fake_client.trashed[0] == first
    assert len(fake_client.trashed) == 2 and len(fake_client.files) == 4
    assert not fake_client.deleted


@pytest.mark.parametrize("damage", ["none", "size", "metadata", "content"])
async def test_readback(hass, loaded, fake_client, damage):
    hass.config_entries.async_update_entry(loaded, options={"full_verify": True})
    agent = _agent(hass, loaded)
    original = fake_client.file_meta

    async def read(uuid):
        f = await original(uuid)
        if damage == "size" and f.type == "tar":
            return replace(f, size=1)
        if damage == "metadata" and f.type == "json":
            fake_client.data[uuid] = b"{}"
        if damage == "content" and f.type == "tar":
            fake_client.data[uuid] = b"!" * len(DATA)
        return f

    health = loaded.runtime_data.health
    with patch.object(fake_client, "file_meta", read):
        if damage == "none":
            await _upload(agent, BACKUP)
            assert health.verification == "sha256"
        else:
            with pytest.raises(BackupAgentError):
                await _upload(agent, BACKUP)
            assert health.verification == "mismatch" and health.failures == 1
            assert not health.records and not health.last_upload
            assert not fake_client.deleted and not fake_client.trashed


async def test_transient_retry_and_no_auth_retry(hass, loaded, fake_client):
    agent = _agent(hass, loaded)
    original = fake_client.upload
    calls = []

    async def send(stream, **kwargs):
        calls.append(stream)
        if len(calls) == 1:
            await anext(stream)
            await stream.aclose()
            raise InternxtConnectionError("temporary")
        return await original(stream, **kwargs)

    with patch.object(fake_client, "upload", send):
        await _upload(agent, BACKUP)
    assert calls[0] is not calls[1]
    assert loaded.runtime_data.health.retries == 1
    with patch.object(fake_client, "upload", AsyncMock(side_effect=InternxtAuthError("401"))) as fail:
        with pytest.raises(BackupAgentError):
            await _upload(agent, OTHER)
        assert fail.await_count == 1


async def test_no_repeat_on_readback_failure(hass, loaded, fake_client):
    agent = _agent(hass, loaded)
    hass.config_entries.async_update_entry(loaded, options={"upload_retries": 1})
    with patch.object(fake_client, "file_meta", AsyncMock(side_effect=InternxtConnectionError("down"))) as read:
        with pytest.raises(BackupAgentError):
            await _upload(agent, BACKUP)
        assert read.await_count == 2
    assert len(fake_client.uploaded_names) == 2
    assert loaded.runtime_data.health.verification == "unconfirmed"


async def test_archive_keeps_unpaired_tar(hass, loaded, fake_client):
    hass.config_entries.async_update_entry(loaded, options={"upload_retries": 0})
    fake_client.upload_error_for = ".json"
    with pytest.raises(BackupAgentError):
        await _upload(_agent(hass, loaded), BACKUP)
    assert [f.type for f in fake_client.files.values()] == ["tar"]
    assert not fake_client.deleted and not fake_client.trashed


async def test_health_and_options(hass, loaded, fake_client):
    health = loaded.runtime_data.health
    old = health.last_rotation
    await async_refresh_token(hass, loaded, fake_client)
    assert health.last_rotation >= old and health.refresh_status == "ok"
    fake_client.refresh_error = InternxtConnectionError("offline")
    with pytest.raises(InternxtConnectionError):
        await async_refresh_token(hass, loaded, fake_client)
    assert health.refresh_status == "failed"
    flow = await hass.config_entries.options.async_init(loaded.entry_id)
    result = await hass.config_entries.options.async_configure(flow["flow_id"], user_input={
        "deletion_mode": "trash", "archive_days": 30, "minimum_copies": 3,
        "full_verify": True, "upload_retries": 1,
    })
    assert result["data"]["deletion_mode"] == "trash"


async def test_service_cannot_replace_backup(hass, loaded, tmp_path):
    source = tmp_path / "example.tar"
    source.write_bytes(b"test")
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("internxt", "upload", {
            "config_entry_id": loaded.entry_id, "filename": str(source),
            "destination_folder": "Home Assistant Backups", "overwrite": True,
        }, blocking=True)
