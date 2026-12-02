from __future__ import annotations

import io
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest

from app.documents.local_volume import AssetNotFound, LocalVolume, StorageUnavailable
from app.documents.preflight import PreflightError, stream_to_temporary


def _pdf() -> bytes:
    return (
        b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 10 10] >>\nendobj\n"
        b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000061 00000 n \n0000000118 00000 n \n"
        b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n187\n%%EOF\n"
    )


def test_finalize_orders_file_sync_rename_and_directory_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    volume = LocalVolume(tmp_path, directory_sync=lambda _: events.append("directory_sync"))
    result = stream_to_temporary(io.BytesIO(_pdf()), volume.temporary_path(uuid4()))
    asset_id = uuid4()
    real_fsync = os.fsync
    real_replace = os.replace

    def capture_fsync(descriptor: int) -> None:
        events.append("file_sync")
        real_fsync(descriptor)

    def capture_replace(source: Path, destination: Path) -> None:
        events.append("rename")
        real_replace(source, destination)

    monkeypatch.setattr("app.documents.local_volume.os.fsync", capture_fsync)
    monkeypatch.setattr("app.documents.local_volume.os.replace", capture_replace)
    volume.finalize(result, asset_id)

    assert events[-3:] == ["file_sync", "rename", "directory_sync"]
    with volume.open_read(asset_id) as asset:
        assert asset.read() == _pdf()


def test_directory_sync_failure_fails_closed_after_rename(tmp_path: Path) -> None:
    volume = LocalVolume(tmp_path, directory_sync=lambda _: (_ for _ in ()).throw(OSError("unsupported")))
    asset_id = uuid4()
    result = stream_to_temporary(io.BytesIO(_pdf()), volume.temporary_path(uuid4()))

    with pytest.raises(StorageUnavailable):
        volume.finalize(result, asset_id)

    assert (tmp_path / "assets" / str(asset_id)).exists()


def test_finalization_only_accepts_own_temp_and_delete_is_idempotent(tmp_path: Path) -> None:
    volume = LocalVolume(tmp_path, directory_sync=lambda _: None)
    result = stream_to_temporary(io.BytesIO(_pdf()), tmp_path / "outside.part")
    with pytest.raises(StorageUnavailable):
        volume.finalize(result, uuid4())

    asset_id = uuid4()
    result = stream_to_temporary(io.BytesIO(_pdf()), volume.temporary_path(uuid4()))
    volume.finalize(result, asset_id)
    assert volume.delete(asset_id)
    assert not volume.delete(asset_id)
    with pytest.raises(AssetNotFound):
        volume.open_read(asset_id)


def test_orphan_cleanup_only_removes_old_unregistered_canonical_uuid_files(tmp_path: Path) -> None:
    volume = LocalVolume(tmp_path, directory_sync=lambda _: None)
    old_orphan = uuid4()
    referenced = uuid4()
    newer_orphan = uuid4()
    asset_root = tmp_path / "assets"
    for asset_id in (old_orphan, referenced, newer_orphan):
        (asset_root / str(asset_id)).write_bytes(b"asset")
    (asset_root / "not-an-asset").write_bytes(b"keep")
    now = datetime.now(UTC)
    old_timestamp = (now - timedelta(hours=24, seconds=1)).timestamp()
    os.utime(asset_root / str(old_orphan), (old_timestamp, old_timestamp))
    equal_timestamp = (now - timedelta(hours=24)).timestamp()
    os.utime(asset_root / str(newer_orphan), (equal_timestamp, equal_timestamp))

    assert volume.cleanup_orphans([referenced], now=now) == (old_orphan,)
    assert (asset_root / str(referenced)).exists()
    assert (asset_root / str(newer_orphan)).exists()
    assert (asset_root / "not-an-asset").exists()


def test_two_scanners_on_the_same_volume_remove_an_orphan_once(tmp_path: Path) -> None:
    first = LocalVolume(tmp_path, directory_sync=lambda _: None)
    second = LocalVolume(tmp_path, directory_sync=lambda _: None)
    key = uuid4()
    staged = first.temporary_path(key)
    staged.write_bytes(b"interrupted upload")
    old = (datetime.now(UTC) - timedelta(hours=25)).timestamp()
    os.utime(staged, (old, old))
    checking_registry = Event()
    release = Event()

    def no_registration(_key):
        checking_registry.set()
        assert release.wait(10)
        return False

    with ThreadPoolExecutor(max_workers=1) as executor:
        scan = executor.submit(first.cleanup_orphans, [], include_staging=True, is_registered=no_registration)
        try:
            assert checking_registry.wait(10)
            assert second.cleanup_orphans([], include_staging=True) == ()
            assert staged.exists()
        finally:
            release.set()
        assert scan.result(timeout=10) == (key,)
    assert not staged.exists()
    assert second.cleanup_orphans([], include_staging=True) == ()


def test_orphan_cleanup_preserves_live_registration_and_unmanaged_paths(tmp_path: Path) -> None:
    store = LocalVolume(tmp_path, directory_sync=lambda _: None)
    final_id = uuid4()
    final = tmp_path / "assets" / str(final_id)
    final.write_bytes(b"registered during scan")
    now = datetime.now(UTC)
    old = (now - timedelta(hours=25)).timestamp()
    os.utime(final, (old, old))
    equal = (now - timedelta(hours=24)).timestamp()
    staged_at_cutoff = store.temporary_path(uuid4())
    staged_at_cutoff.write_bytes(b"24 hours")
    os.utime(staged_at_cutoff, (equal, equal))
    outside = tmp_path / "outside"
    outside.write_bytes(b"never scan this")
    alias = store.temporary_path(uuid4())
    try:
        alias.symlink_to(outside)
    except OSError:
        # Native Windows may disallow link creation in this test process.
        alias = store.temporary_path(uuid4())
        alias.mkdir()
    os.utime(outside, (old, old))

    seen = []

    def registered(identity):
        seen.append(identity)
        return True

    assert store.cleanup_orphans([], now=now, include_staging=True, is_registered=registered) == ()
    assert seen == [final_id]
    assert final.exists() and alias.exists() and staged_at_cutoff.exists()
    assert outside.read_bytes() == b"never scan this"


def test_rejected_preflight_never_finalizes(tmp_path: Path) -> None:
    volume = LocalVolume(tmp_path, directory_sync=lambda _: None)
    with pytest.raises(PreflightError):
        stream_to_temporary(io.BytesIO(b"not a document"), volume.temporary_path(uuid4()))
    assert list((tmp_path / "assets").iterdir()) == []
