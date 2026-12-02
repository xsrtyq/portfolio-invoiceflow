"""Protected local-volume implementation with fail-closed durability semantics."""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import sleep
from typing import BinaryIO
from uuid import UUID

from app.documents.preflight import PreflightResult


class StorageUnavailable(RuntimeError):
    """Filesystem durability or availability cannot be established safely."""

    code = "STORAGE_UNAVAILABLE"


class AssetNotFound(RuntimeError):
    """The opaque asset identity has no retained local object."""


class LocalVolume:
    """Store finalized assets by canonical UUID only, never by caller-supplied paths."""

    def __init__(
        self,
        root: Path,
        *,
        directory_sync: Callable[[Path], None] | None = None,
    ) -> None:
        self._root = root.resolve()
        self._temporary_root = self._root / "temporary"
        self._asset_root = self._root / "assets"
        self._directory_sync = directory_sync or _real_directory_sync
        try:
            self._temporary_root.mkdir(parents=True, exist_ok=True)
            self._asset_root.mkdir(parents=True, exist_ok=True)
            self._managed_directories = {
                directory: _directory_identity(directory)
                for directory in (self._root, self._temporary_root, self._asset_root)
            }
        except OSError as error:
            raise StorageUnavailable() from error

    def temporary_path(self, request_id: UUID) -> Path:
        """Return the sole allowed request-scoped temporary location."""
        return self._temporary_root / f"{_asset_name(request_id)}.part"

    @contextmanager
    def protect_upload(self, asset_id: UUID) -> Iterator[None]:
        """Keep the staging and final paths out of orphan cleanup through commit."""
        with self._upload_lock(asset_id, scanner=False):
            yield

    @contextmanager
    def _upload_lock(self, asset_id: UUID, *, scanner: bool) -> Iterator[bool]:
        # Keep a bounded set of stable lock inodes on the shared volume. Removing
        # a lock file could let two processes lock different inodes for one key.
        path = self._root / f".upload-lock-{asset_id.bytes[0]:02x}"
        descriptor = None
        try:
            try:
                self._check_managed_directories()
                descriptor = os.open(
                    path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_NONBLOCK", 0), 0o600,
                )
                info = os.fstat(descriptor)
                current = path.lstat()
                if (
                    not stat.S_ISREG(current.st_mode)
                    or info.st_nlink != 1
                    or not os.path.samestat(info, current)
                ):
                    raise StorageUnavailable()
                locked = _lock_upload_shard(descriptor, scanner=scanner)
            except OSError as error:
                raise StorageUnavailable() from error
            yield locked
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def finalize(self, preflight: PreflightResult, asset_id: UUID) -> None:
        """Fsync the validated temp asset, atomically rename, then sync its directory."""
        temporary_path = preflight.temporary_path.resolve(strict=False)
        if not _is_within(temporary_path, self._temporary_root):
            raise StorageUnavailable()
        final_path = self._asset_path(asset_id)
        if final_path.exists():
            raise StorageUnavailable()
        try:
            with temporary_path.open("r+b") as source:
                source.flush()
                os.fsync(source.fileno())
            os.replace(temporary_path, final_path)
            self._directory_sync(self._asset_root)
        except OSError as error:
            raise StorageUnavailable() from error

    def open_read(self, asset_id: UUID) -> BinaryIO:
        try:
            return self._asset_path(asset_id).open("rb")
        except FileNotFoundError as error:
            raise AssetNotFound() from error
        except OSError as error:
            raise StorageUnavailable() from error

    def delete(self, asset_id: UUID) -> bool:
        try:
            self._asset_path(asset_id).unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError as error:
            raise StorageUnavailable() from error

    def delete_managed_artifact(self, asset_id: UUID, *, include_staging: bool = True) -> None:
        """Durably remove the registered paths on the original volume."""
        try:
            self._check_managed_directories()
            if include_staging:
                self.temporary_path(asset_id).unlink(missing_ok=True)
                self._directory_sync(self._temporary_root)
            self.delete(asset_id)
            self._directory_sync(self._asset_root)
            self._check_managed_directories()
        except OSError as error:
            raise StorageUnavailable() from error

    def _check_managed_directories(self) -> None:
        for directory, expected in self._managed_directories.items():
            if _directory_identity(directory) != expected:
                raise StorageUnavailable()

    def cleanup_orphans(
        self,
        referenced_asset_ids: Iterable[UUID],
        *,
        now: datetime | None = None,
        include_staging: bool = False,
        is_registered: Callable[[UUID], bool] | None = None,
    ) -> tuple[UUID, ...]:
        """Delete old unregistered files. The worker rechecks authority under the lock."""
        reference_ids = {UUID(str(asset_id)) for asset_id in referenced_asset_ids}
        cutoff = (now or datetime.now(UTC)) - timedelta(hours=24)
        deleted = self._cleanup_old_files(self._asset_root, "", reference_ids, cutoff, is_registered)
        if include_staging:
            deleted.extend(self._cleanup_old_files(
                self._temporary_root, ".part", reference_ids, cutoff, is_registered,
            ))
        return tuple(sorted(deleted, key=str))

    def _cleanup_old_files(
        self,
        directory: Path,
        suffix: str,
        reference_ids: set[UUID],
        cutoff: datetime,
        is_registered: Callable[[UUID], bool] | None,
    ) -> list[UUID]:
        deleted: list[UUID] = []
        try:
            self._check_managed_directories()
            for candidate in directory.iterdir():
                try:
                    asset_id = UUID(candidate.name.removesuffix(suffix))
                except ValueError:
                    continue
                if candidate.name != f"{asset_id}{suffix}" or asset_id in reference_ids:
                    continue
                if not _old_regular_file(candidate, cutoff):
                    continue
                with self._upload_lock(asset_id, scanner=True) as locked:
                    if not locked or not _old_regular_file(candidate, cutoff):
                        continue
                    # A writer could have committed between the initial registry
                    # read and our lock acquisition. Query committed authority again.
                    if is_registered is not None and is_registered(asset_id):
                        continue
                    self._check_managed_directories()
                    try:
                        candidate.unlink()
                    except FileNotFoundError:
                        continue
                    deleted.append(asset_id)
            if deleted:
                self._check_managed_directories()
                self._directory_sync(directory)
        except OSError as error:
            raise StorageUnavailable() from error
        return deleted

    def _asset_path(self, asset_id: UUID) -> Path:
        return self._asset_root / _asset_name(asset_id)


def _asset_name(asset_id: UUID) -> str:
    return str(UUID(str(asset_id)))


def _old_regular_file(path: Path, cutoff: datetime) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and datetime.fromtimestamp(info.st_mtime, UTC) < cutoff


def _lock_upload_shard(descriptor: int, *, scanner: bool) -> bool:
    if os.name == "nt":
        import msvcrt

        # Native Windows local checks use a byte-range lock on the sidecar,
        # so no open lock handle interferes with moving the document itself.
        while True:
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                return True
            except OSError as error:
                if error.errno != errno.EACCES:
                    raise
                if scanner:
                    return False
                sleep(0.05)
    else:
        import fcntl

        mode = fcntl.LOCK_EX | fcntl.LOCK_NB if scanner else fcntl.LOCK_SH
        try:
            fcntl.flock(descriptor, mode)
        except BlockingIOError:
            if scanner:
                return False
            raise
        return True


def _is_within(candidate: Path, directory: Path) -> bool:
    try:
        candidate.relative_to(directory)
    except ValueError:
        return False
    return True


def _directory_identity(directory: Path) -> tuple[int, int]:
    info = directory.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise StorageUnavailable()
    return info.st_dev, info.st_ino


def _real_directory_sync(directory: Path) -> None:
    """Use the runtime directory fsync; unsupported runtimes fail closed."""
    try:
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError as error:
        raise StorageUnavailable() from error
