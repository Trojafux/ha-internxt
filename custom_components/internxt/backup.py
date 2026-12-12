"""Backup platform for Internxt."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
import contextlib
from dataclasses import dataclass
from functools import wraps
import hashlib
import json
import logging
from time import monotonic
from typing import Any, Concatenate

from homeassistant.components.backup import (
    AgentBackup,
    BackupAgent,
    BackupAgentError,
    BackupNotFound,
    OnProgressCallback,
    suggested_filename,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from . import InternxtConfigEntry, async_ensure_fresh_token
from .aiointernxt import (
    DriveFile,
    InternxtAccountError,
    InternxtAuthError,
    InternxtClient,
    InternxtConnectionError,
    InternxtConflictError,
    InternxtIntegrityError,
    InternxtError,
    InternxtNotFoundError,
    InternxtQuotaError,
)
from .policy import ARCHIVE, DEFAULTS, STANDARD, TRASH, candidates, fingerprint
from .const import DATA_BACKUP_AGENT_LISTENERS, DOMAIN, UPGRADE_URL

_LOGGER = logging.getLogger(__name__)

CACHE_TTL = 300
RECENT_TTL = 600  # keep own uploads visible while Internxt's listing catches up
# an archive without metadata younger than this may still get its metadata
# (another uploader, listing delay), so it is not reported yet
ORPHAN_GRACE = 3600
METADATA_VERSION = 1
METADATA_SUFFIX = (
    ".metadata"  # plain name suffix; Internxt stores the extension "json" separately
)
# errors that concern the whole account or connection, not one file: never skip these
ACCOUNT_WIDE_ERRORS = (
    InternxtAuthError,
    InternxtAccountError,
    InternxtConnectionError,
    InternxtQuotaError,
)


async def async_get_backup_agents(
    hass: HomeAssistant, **kwargs: Any
) -> list[BackupAgent]:
    """Return one agent per loaded config entry."""
    entries: list[InternxtConfigEntry] = hass.config_entries.async_loaded_entries(
        DOMAIN
    )
    return [InternxtBackupAgent(hass, entry) for entry in entries]


@callback
def async_register_backup_agents_listener(
    hass: HomeAssistant, *, listener: Callable[[], None], **kwargs: Any
) -> Callable[[], None]:
    """Register a listener called when agents are added or removed."""
    hass.data.setdefault(DATA_BACKUP_AGENT_LISTENERS, []).append(listener)

    @callback
    def remove_listener() -> None:
        hass.data[DATA_BACKUP_AGENT_LISTENERS].remove(listener)
        if not hass.data[DATA_BACKUP_AGENT_LISTENERS]:
            del hass.data[DATA_BACKUP_AGENT_LISTENERS]

    return remove_listener


def suggested_names(backup: AgentBackup) -> tuple[str, str]:
    """Return the names of the backup file and its metadata file."""
    base = suggested_filename(backup).removesuffix(".tar")
    return f"{base}.tar", f"{base}{METADATA_SUFFIX}.json"


def handle_backup_errors[**P, R](
    func: Callable[Concatenate[InternxtBackupAgent, P], Coroutine[Any, Any, R]],
) -> Callable[Concatenate[InternxtBackupAgent, P], Coroutine[Any, Any, R]]:
    """Turn library errors into the errors the backup manager expects."""

    @wraps(func)
    async def wrapper(
        self: InternxtBackupAgent, *args: P.args, **kwargs: P.kwargs
    ) -> R:
        try:
            return await func(self, *args, **kwargs)
        except (BackupAgentError, BackupNotFound):
            raise
        except InternxtError as err:
            raise self.translate_error(err) from err
        except TimeoutError as err:
            raise BackupAgentError(
                translation_domain=DOMAIN, translation_key="operation_failed"
            ) from err

    return wrapper


@dataclass(slots=True)
class _StoredBackup:
    backup: AgentBackup
    tar: DriveFile
    metadata: DriveFile


class InternxtBackupAgent(BackupAgent):
    """Store Home Assistant backups in Internxt Drive."""

    domain = DOMAIN

    def __init__(self, hass: HomeAssistant, entry: InternxtConfigEntry) -> None:
        """Initialize the agent."""
        super().__init__()
        self._hass = hass
        self._entry = entry
        self.name = entry.title
        self.unique_id = entry.entry_id
        self._cache: dict[str, _StoredBackup] = {}
        self._cache_expires = 0.0
        self._recent: dict[str, tuple[_StoredBackup, float]] = {}
        self._uploading: set[str] = set()  # archive names of own running uploads
        self._orphans_first_seen: dict[str, float] = {}
        self._orphans_reported: set[str] = set()

    @property
    def _client(self) -> InternxtClient:
        return self._entry.runtime_data.client

    @property
    def _folder_uuid(self) -> str:
        return self._entry.runtime_data.folder_uuid

    def translate_error(self, err: InternxtError) -> BackupAgentError:
        """Map a library error to a translated backup error."""
        if isinstance(err, InternxtNotFoundError):
            return BackupNotFound(
                translation_domain=DOMAIN, translation_key="backup_not_found"
            )
        if isinstance(err, InternxtAuthError):
            self._entry.async_start_reauth(self._hass)
            key = "auth_failed"
        elif isinstance(err, InternxtAccountError):
            key = "account_unusable"
        elif isinstance(err, InternxtQuotaError):
            key = "quota_exceeded"
        else:
            key = "operation_failed"
        _LOGGER.debug("Internxt error: %s", err, exc_info=err)
        return BackupAgentError(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={"error": str(err), "upgrade_url": UPGRADE_URL},
        )

    # ------------------------------------------------------------------ agent API

    @handle_backup_errors
    async def async_upload_backup(
        self,
        *,
        open_stream: Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]],
        backup: AgentBackup,
        on_progress: OnProgressCallback,
        **kwargs: Any,
    ) -> None:
        """Upload a backup and then its metadata file."""
        health = self._entry.runtime_data.health
        async with health.lock:
            options = {**DEFAULTS, **self._entry.options}
            tar_name, meta_name = suggested_names(backup)
            health.status = "uploading"
            health.last_error = None
            health.retries = 0
            health.verification = "pending"
            health.changed()
            self._uploading.add(tar_name)
            try:
                await async_ensure_fresh_token(self._hass, self._entry)
                await self._check_free_space(backup.size)
                stored = await self._upload_checked(
                    open_stream, backup, on_progress, tar_name, meta_name, options
                )
            except (Exception, asyncio.CancelledError) as err:
                health.status = "failed"
                health.failures += 1
                health.last_error = type(err).__name__
                if health.verification == "pending":
                    health.verification = "unconfirmed"
                health.changed()
                with contextlib.suppress(HomeAssistantError, OSError):
                    await health.save()
                raise
            finally:
                self._uploading.discard(tar_name)

            self._recent[backup.backup_id] = (stored, monotonic())
            self._cache[backup.backup_id] = stored
            self._cache_expires = 0
            health.last_upload = dt_util.utcnow()
            health.last_size = backup.size
            health.status = "verified"
            health.verification = "sha256" if options["full_verify"] else "size_metadata"
            health.retention_status = "idle"
            health.changed(accessed=True)
            try:
                await self._record_and_retire(stored, options)
            except (InternxtError, TimeoutError, HomeAssistantError, OSError,
                    TypeError, KeyError, ValueError, IndexError) as err:
                # A verified upload must never be repeated just because cleanup failed.
                health.retention_status = "failed"
                _LOGGER.warning("Backup verified, retention incomplete (%s)", type(err).__name__)
            health.changed()

    async def _retry(self, operation, retries: int):
        """Retry transient failures only. Never replay a login or a rejected request."""
        for attempt in range(retries + 1):
            try:
                return await operation()
            except (InternxtConnectionError, TimeoutError) as err:
                if attempt >= retries:
                    raise
                delay = max(2 ** attempt, getattr(err, "retry_after", None) or 0)
                if delay > 60:
                    raise
                health = self._entry.runtime_data.health
                health.retries += 1
                health.changed()
                await asyncio.sleep(delay)

    async def _upload_checked(self, open_stream, backup, on_progress, tar_name, meta_name, options):
        health = self._entry.runtime_data.health
        retries = options["upload_retries"]
        digest = hashlib.sha256()

        async def send_archive():
            nonlocal digest
            files = await self._client.list_files(self._folder_uuid)
            health.changed(accessed=True)
            if any(f.name in (tar_name, meta_name) for f in files):
                raise InternxtConflictError("Backup name already exists")
            digest = hashlib.sha256()
            source = await open_stream()

            async def measured():
                try:
                    async for chunk in source:
                        digest.update(chunk)
                        yield chunk
                finally:
                    if close := getattr(source, "aclose", None):
                        await close()

            return await self._client.upload(
                measured() if options["full_verify"] else source,
                size=backup.size, folder_uuid=self._folder_uuid, name=tar_name,
                progress=lambda sent: on_progress(bytes_uploaded=sent),
            )

        tar = await self._retry(send_archive, retries)
        metadata = json.dumps({
            "metadata_version": METADATA_VERSION,
            "backup_id": backup.backup_id,
            "backup_metadata": backup.as_dict(),
        }).encode()

        async def send_metadata():
            return await self._client.upload_bytes(
                metadata, folder_uuid=self._folder_uuid, name=meta_name
            )

        try:
            meta = await self._retry(send_metadata, retries)
        except InternxtError:
            # Keep the archive for recovery if the result of a write is uncertain.
            if options["deletion_mode"] == STANDARD:
                with contextlib.suppress(InternxtError):
                    if await self._client.find_file(self._folder_uuid, meta_name) is None:
                        await self._client.trash_file(tar.uuid)
            raise

        async def verify():
            # Query Drive again without relying on the agent cache or upload response.
            try:
                a = await self._client.file_meta(tar.uuid)
                m = await self._client.file_meta(meta.uuid)
                if (a.name != tar_name or a.size != backup.size or
                        m.name != meta_name or m.size != len(metadata) or
                        a.uuid != tar.uuid or m.uuid != meta.uuid or
                        not a.file_id or not m.file_id or
                        a.file_id != tar.file_id or m.file_id != meta.file_id or
                        a.folder_uuid != self._folder_uuid or m.folder_uuid != self._folder_uuid):
                    raise InternxtIntegrityError("Remote backup identity or size mismatch")
                if await self._client.download_bytes(m) != metadata:
                    raise InternxtIntegrityError("Backup metadata readback mismatch")
                if options["full_verify"]:
                    received = hashlib.sha256()
                    size = 0
                    async with contextlib.aclosing(await self._client.download(a)) as stream:
                        async for chunk in stream:
                            received.update(chunk)
                            size += len(chunk)
                    if size != backup.size or received.digest() != digest.digest():
                        raise InternxtIntegrityError("Backup SHA-256 mismatch")
                return _StoredBackup(backup=backup, tar=a, metadata=m)
            except InternxtNotFoundError as err:
                raise InternxtConnectionError("Uploaded pair not visible yet") from err

        try:
            return await self._retry(verify, retries)
        except InternxtIntegrityError:
            health.verification = "mismatch"
            raise

    async def _record_and_retire(self, stored, options):
        health = self._entry.runtime_data.health
        key = stored.tar.uuid
        health.records[key] = {
            "time": health.last_upload.timestamp(),
            "tar": fingerprint(stored.tar), "meta": fingerprint(stored.metadata),
            "id": stored.backup.backup_id,
        }
        await health.save()
        files = await self._client.list_files(self._folder_uuid)
        self._counts(files)
        if options["deletion_mode"] != ARCHIVE or not options["archive_days"]:
            return
        health.retention_status = "ok"
        for old in candidates(health.records, files, self._folder_uuid,
                              health.last_upload.timestamp(), options["archive_days"],
                              options["minimum_copies"], key):
            if self._entry.options.get("deletion_mode", ARCHIVE) != ARCHIVE:
                break
            record = health.records[old]
            # Do not let a stale listing authorize deletion of a replacement file.
            for field in ("tar", "meta"):
                current = await self._client.file_meta(record[field][0])
                if fingerprint(current) != record[field]:
                    raise InternxtIntegrityError("Backup changed during retention")
            await self._client.trash_file(old)
            self._forget(record["id"])
            await self._client.trash_file(record["meta"][0])
            del health.records[old]
            await health.save()
            files = [f for f in files if f.uuid not in (old, record["meta"][0])]
            self._counts(files)

    def _counts(self, files):
        health = self._entry.runtime_data.health
        names = {f.plain_name.removesuffix(METADATA_SUFFIX) for f in files
                 if f.type == "json" and f.plain_name.endswith(METADATA_SUFFIX)}
        archives = {f.plain_name for f in files if f.type == "tar"}
        health.backup_count = len(archives & names)
        health.orphans = len(archives - names)
        health.changed(accessed=True)

    def _forget(self, backup_id):
        self._cache.pop(backup_id, None)
        self._recent.pop(backup_id, None)
        self._cache_expires = 0


    @handle_backup_errors
    async def async_download_backup(
        self, backup_id: str, **kwargs: Any
    ) -> AsyncIterator[bytes]:
        """Stream a backup back from Internxt."""
        stored = await self._find(backup_id)
        stream = await self._client.download(stored.tar)

        async def iterate() -> AsyncIterator[bytes]:
            try:
                async for chunk in stream:
                    yield chunk
            except InternxtError as err:
                raise self.translate_error(err) from err
            finally:
                await stream.aclose()

        return iterate()

    @handle_backup_errors
    async def async_delete_backup(self, backup_id: str, **kwargs: Any) -> None:
        """Respect the selected policy for manual and automatic removal."""
        health = self._entry.runtime_data.health
        async with health.lock:
            mode = self._entry.options.get("deletion_mode", ARCHIVE)
            if mode not in (STANDARD, TRASH):
                raise BackupAgentError(translation_domain=DOMAIN, translation_key="archive_protected")
            remove = self._client.trash_file if mode == TRASH else self._client.delete_file
            try:
                stored = await self._find(backup_id)
            except BackupNotFound:
                if await self._delete_orphaned_metadata(backup_id, remove):
                    return
                raise
            with contextlib.suppress(InternxtNotFoundError):
                await remove(stored.tar.uuid)
            self._forget(backup_id)
            with contextlib.suppress(InternxtNotFoundError):
                await remove(stored.metadata.uuid)
            if health.records.pop(stored.tar.uuid, None):
                await health.save()
            if health.backup_count is not None:
                health.backup_count = max(0, health.backup_count - 1)
            health.changed(accessed=True)

    @handle_backup_errors
    async def async_list_backups(self, **kwargs: Any) -> list[AgentBackup]:
        """List backups."""
        return [stored.backup for stored in (await self._list_cached()).values()]

    @handle_backup_errors
    async def async_get_backup(self, backup_id: str, **kwargs: Any) -> AgentBackup:
        """Return one backup."""
        return (await self._find(backup_id)).backup

    # ------------------------------------------------------------------ helpers

    async def _check_free_space(self, size: int) -> None:
        try:
            usage = await self._client.usage()
            limit = await self._client.limit()
            used, total = int(usage["total"]), int(limit["maxSpaceBytes"])
        except (InternxtAuthError, InternxtAccountError):
            raise
        except (InternxtError, KeyError, TypeError, ValueError) as err:
            _LOGGER.debug("Could not read storage usage, uploading anyway: %s", err)
            return
        if used + size > total:
            raise InternxtQuotaError(
                f"backup needs {size / 1e9:.2f} GB, {max(total - used, 0) / 1e9:.2f} GB free"
            )

    async def _find(self, backup_id: str) -> _StoredBackup:
        if stored := (await self._list_cached()).get(backup_id):
            return stored
        raise BackupNotFound(
            translation_domain=DOMAIN, translation_key="backup_not_found"
        )

    async def _list_cached(self) -> dict[str, _StoredBackup]:
        now = monotonic()
        self._recent = {
            k: v for k, v in self._recent.items() if now - v[1] < RECENT_TTL
        }
        if now >= self._cache_expires:
            self._cache = await self._load_backups()
            self._cache_expires = now + CACHE_TTL
        for backup_id, (stored, _) in self._recent.items():
            self._cache.setdefault(backup_id, stored)
        return self._cache

    async def _load_backups(self) -> dict[str, _StoredBackup]:
        files = await self._client.list_files(self._folder_uuid)
        self._counts(files)
        tars = {f.plain_name: f for f in files if f.type == "tar"}
        metas = [
            f
            for f in files
            if f.type == "json" and f.plain_name.endswith(METADATA_SUFFIX)
        ]
        # entries whose archive and metadata are unchanged since the last listing
        # (same drive entry, stored object, size and time) need no new download
        known = {stored.metadata.uuid: stored for stored in self._cache.values()}
        semaphore = asyncio.Semaphore(4)

        async def load(meta: DriveFile) -> _StoredBackup | None:
            tar = tars.get(meta.plain_name.removesuffix(METADATA_SUFFIX))
            if tar is None:
                return None
            if (
                (previous := known.get(meta.uuid))
                and previous.metadata == meta
                and previous.tar == tar
            ):
                return previous
            try:
                async with semaphore:
                    raw = await self._client.download_bytes(meta)
            except ACCOUNT_WIDE_ERRORS:
                raise
            except InternxtError as err:
                # one broken file must not hide the healthy backups
                _LOGGER.warning("Skipping metadata %s: %s", meta.name, err)
                return None
            try:
                data = json.loads(raw)
                backup = AgentBackup.from_dict(
                    {**data["backup_metadata"], "size": tar.size}
                )
            except (ValueError, KeyError, TypeError) as err:
                _LOGGER.warning("Skipping unreadable metadata %s: %s", meta.name, err)
                return None
            return _StoredBackup(backup=backup, tar=tar, metadata=meta)

        results = await asyncio.gather(*(load(meta) for meta in metas))
        self._report_orphaned_archives(
            tars, {meta.plain_name.removesuffix(METADATA_SUFFIX) for meta in metas}
        )
        return {stored.backup.backup_id: stored for stored in results if stored}

    def _report_orphaned_archives(
        self, tars: dict[str, DriveFile], with_metadata: set[str]
    ) -> None:
        """Warn once about each archive that has no metadata file.

        Such an archive is left when Home Assistant stopped between the two
        uploads or cleaning up a failed upload failed too, or another tool put
        it there. Home Assistant cannot list it, so the owner learns about it
        from the log. It is kept for manual recovery, never deleted here.
        """
        now = monotonic()
        orphans = {
            tar.uuid: tar
            for name, tar in tars.items()
            if name not in with_metadata and tar.name not in self._uploading
        }
        self._orphans_first_seen = {
            uuid: self._orphans_first_seen.get(uuid, now) for uuid in orphans
        }
        for uuid, tar in orphans.items():
            if uuid in self._orphans_reported:
                continue
            if (stored_at := dt_util.parse_datetime(tar.modification_time or "")) and (
                stored_at.tzinfo
            ):
                age = (dt_util.utcnow() - stored_at).total_seconds()
            else:
                age = now - self._orphans_first_seen[uuid]
            if age < ORPHAN_GRACE:
                continue
            self._orphans_reported.add(uuid)
            _LOGGER.warning(
                "Found backup archive %s (%d bytes, %.1f MB) without metadata in "
                "the Internxt backup folder. Home Assistant cannot list it; it is "
                "kept so it can be restored manually or deleted in Internxt Drive",
                tar.name, tar.size, tar.size / 1e6,
            )  # fmt: skip

    async def _delete_orphaned_metadata(self, backup_id: str, remove) -> bool:
        """Delete metadata of backup_id whose archive is already gone.

        Left behind when deleting the archive worked but deleting the metadata
        failed. Such metadata is not listed, so it is looked up here.
        """
        files = await self._client.list_files(self._folder_uuid)
        tars = {f.plain_name for f in files if f.type == "tar"}
        found = False
        for meta in files:
            if (
                meta.type != "json"
                or not meta.plain_name.endswith(METADATA_SUFFIX)
                or meta.plain_name.removesuffix(METADATA_SUFFIX) in tars
            ):
                continue
            try:
                data = json.loads(await self._client.download_bytes(meta))
            except ACCOUNT_WIDE_ERRORS:
                raise
            except (InternxtError, ValueError) as err:
                _LOGGER.debug("Skipping metadata %s: %s", meta.name, err)
                continue
            if not isinstance(data, dict) or data.get("backup_id") != backup_id:
                continue
            with contextlib.suppress(InternxtNotFoundError):
                await remove(meta.uuid)
            found = True
        return found
