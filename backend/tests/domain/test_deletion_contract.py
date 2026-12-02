from app.domain.deletion import (DeletionBlocker, DeletionTombstone, ManagedCsvArtifact, cleanup_plan,
                                 deletion_blockers, invalidate_ready_snapshots, may_clear_membership, validate_tombstone)
from app.domain.states import CsvSnapshotState, ExternalEffectState, ProcessingState


def artifact(state, present=True, lease=False):
    return ManagedCsvArtifact("snapshot", state, True, present, lease)


def test_inv20_and_inv26_deletion_blocks_generating_artifacts_and_cleans_every_containing_state():
    assert deletion_blockers([], [], [artifact(CsvSnapshotState.GENERATING)], accept_local_only_if_remote_unknown=False) == {DeletionBlocker.ACTIVE_CSV_LEASE}
    assert deletion_blockers([ProcessingState.CLAIMED], [ExternalEffectState.CLAIMED], [artifact(CsvSnapshotState.GENERATING, lease=True)], accept_local_only_if_remote_unknown=False) == {
        DeletionBlocker.ACTIVE_PROCESSING, DeletionBlocker.ACTIVE_EXTERNAL_WRITE, DeletionBlocker.ACTIVE_CSV_LEASE}
    artifacts = [artifact(CsvSnapshotState.READY), artifact(CsvSnapshotState.EXPIRED), artifact(CsvSnapshotState.FAILED), artifact(CsvSnapshotState.INVALIDATED, present=False)]
    plan = cleanup_plan(invalidate_ready_snapshots(artifacts))
    assert len(plan) == 4 and not may_clear_membership(plan)
    assert may_clear_membership([artifact(CsvSnapshotState.INVALIDATED, present=False)])


def test_inv21_and_inv22_require_exact_tombstone_and_local_only_ambiguity_warning():
    assert DeletionBlocker.REMOTE_AMBIGUITY_ACKNOWLEDGEMENT in deletion_blockers([], [ExternalEffectState.AMBIGUOUS], [], accept_local_only_if_remote_unknown=False)
    tombstone = DeletionTombstone("invoice", "workspace", "2026-01-01T00:00:00Z", "actor", "requested", "request", True)
    validate_tombstone(tombstone)
    assert tombstone.remote_state_unknown is True
