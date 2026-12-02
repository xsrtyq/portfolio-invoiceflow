from uuid import uuid4

import pytest

from app.documents.local_volume import LocalVolume, StorageUnavailable


def test_confirms_absence_only_after_both_directories_are_synced(tmp_path):
    synced = []
    store = LocalVolume(tmp_path, directory_sync=synced.append)
    asset_id = uuid4()
    staging = store.temporary_path(asset_id)
    final = tmp_path / "assets" / str(asset_id)
    staging.write_bytes(b"temporary")
    final.write_bytes(b"finalized")

    store.delete_managed_artifact(asset_id)
    store.delete_managed_artifact(asset_id)

    assert not staging.exists()
    assert not final.exists()
    assert synced == [tmp_path / "temporary", tmp_path / "assets"] * 2


@pytest.mark.parametrize("replacement", [False, True])
def test_missing_or_replaced_directory_never_proves_absence(tmp_path, replacement):
    store = LocalVolume(tmp_path, directory_sync=lambda _: None)
    asset_id = uuid4()
    assets = tmp_path / "assets"
    detached = tmp_path / "detached-assets"
    (assets / str(asset_id)).write_bytes(b"protected")
    assets.rename(detached)
    if replacement:
        assets.mkdir()

    with pytest.raises(StorageUnavailable):
        store.delete_managed_artifact(asset_id)
    assert (detached / str(asset_id)).read_bytes() == b"protected"


def test_fails_closed_until_a_directory_sync_can_be_retried(tmp_path):
    def fail_during_finalize(path):
        if path.name == "assets":
            raise OSError("simulated unavailable sync")

    store = LocalVolume(tmp_path, directory_sync=fail_during_finalize)
    asset_id = uuid4()
    (tmp_path / "assets" / str(asset_id)).write_bytes(b"protected")

    with pytest.raises(StorageUnavailable):
        store.delete_managed_artifact(asset_id)

    recovered = LocalVolume(tmp_path, directory_sync=lambda _: None)
    recovered.delete_managed_artifact(asset_id)
