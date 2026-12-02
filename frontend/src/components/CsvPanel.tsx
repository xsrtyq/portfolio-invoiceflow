import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError, CsvService } from "../api/generated";
import type { CsvSnapshot } from "../api/generated";
import { useSession } from "../auth/SessionProvider";
import { abortableOperation, operationDiagnostics, OperationTime, useOperationCommand, useOperationResource } from "./RunTimeline";
import { ErrorState } from "./states";

const stateLabels = { generating: "Generating", ready: "Ready", failed: "Failed", expired: "Expired", invalidated: "Invalidated" };
const terminalDetails = {
  failed: "Generation failed. Create a new snapshot to try exporting again.",
  expired: "The download window ended. Create a new snapshot for a fresh download.",
  invalidated: "Deletion of a member invoice invalidated the whole shared snapshot. Check the affected invoice for deletion progress. Create a new snapshot if needed.",
};
const isGenerating = (snapshot: CsvSnapshot | null) => snapshot?.state === "generating";

export function CsvPanel() {
  const { currentAuthenticationGeneration, requireAuthentication } = useSession();
  const [receipt, setReceipt] = useState<CsvSnapshot | null>(null);
  const [downloadError, setDownloadError] = useState<unknown>(null);
  const [downloadBusy, setDownloadBusy] = useState(false);
  const [downloadRejected, setDownloadRejected] = useState(false);
  const activeDownload = useRef<AbortController | null>(null);
  const snapshotId = receipt?.csv_snapshot_id;
  const read = useCallback(async (signal: AbortSignal) => {
    if (!snapshotId) return null;
    const snapshot = await abortableOperation(CsvService.getCsvSnapshot({ csvSnapshotId: snapshotId }), signal);
    if (snapshot?.csv_snapshot_id !== snapshotId) throw new Error("Snapshot identity did not match.");
    return snapshot;
  }, [snapshotId]);
  const resource = useOperationResource(read, isGenerating);
  const command = useOperationCommand<CsvSnapshot>("csv:create", (result) => {
    setDownloadRejected(false);
    setReceipt(result);
    resource.refresh();
  }, snapshotId ? resource.refresh : undefined);
  const snapshot = resource.value?.csv_snapshot_id === snapshotId ? resource.value : receipt;
  const canDownload = snapshot?.state === "ready" && !resource.loading && !resource.error && !downloadRejected;
  const blocked = command.busy || command.unknown || downloadBusy || snapshot?.state === "generating";

  useEffect(() => () => activeDownload.current?.abort(), []);

  function createSnapshot() {
    if (blocked) return;
    setDownloadError(null);
    command.execute("Create CSV snapshot", async (key, csrfToken) => {
      const result = await CsvService.createCsvSnapshot({
        xCsrfToken: csrfToken, xIdempotencyKey: key, requestBody: { scope: "all_current_approved" },
      });
      if (!result?.csv_snapshot_id || !(result.state in stateLabels)) throw new Error("No matching snapshot receipt.");
      return result;
    });
  }

  async function download() {
    if (!canDownload || !snapshotId || activeDownload.current) return;
    const controller = new AbortController();
    activeDownload.current = controller;
    const generation = currentAuthenticationGeneration();
    const stillCurrent = () => !controller.signal.aborted && generation === currentAuthenticationGeneration();
    setDownloadBusy(true);
    setDownloadError(null);
    try {
      const artifact = await abortableOperation(CsvService.downloadCsvSnapshot({ csvSnapshotId: snapshotId }), controller.signal);
      if (!stillCurrent()) return;
      if (!(artifact instanceof Blob)) throw new Error("The server did not return a CSV artifact.");
      const url = URL.createObjectURL(artifact);
      const link = document.createElement("a");
      link.href = url;
      link.download = "invoiceflow-snapshot.csv";
      document.body.append(link);
      try { link.click(); }
      finally { link.remove(); window.setTimeout(() => URL.revokeObjectURL(url), 0); }
    } catch (error) {
      if (!stillCurrent()) return;
      if (error instanceof ApiError && error.status === 401) {
        requireAuthentication(generation);
        return;
      }
      setDownloadError(error);
      if (error instanceof ApiError && [404, 409, 410].includes(error.status)) {
        setDownloadRejected(true);
        resource.refresh();
      }
    } finally {
      activeDownload.current = null;
      if (stillCurrent()) setDownloadBusy(false);
    }
  }

  const terminal = snapshot && (snapshot.state === "failed" || snapshot.state === "expired" || snapshot.state === "invalidated") ? snapshot.state : null;
  return (
    <section className="panel min-w-0 space-y-4 wrap-anywhere" aria-labelledby="csv-heading">
      <h2 id="csv-heading" className="text-lg font-semibold">CSV snapshots</h2>
      <p>A CSV snapshot captures all current approved invoice revisions at selection time. It leaves invoice approval and Google Sheets synchronization unchanged.</p>
      <button type="button" disabled={blocked} onClick={createSnapshot}>Create CSV snapshot</button>
      {snapshot && (
        <>
          <p className="font-semibold" role="status">{stateLabels[snapshot.state]}</p>
          <dl className="safe-diagnostics">
            <div><dt>Snapshot ID</dt><dd>{snapshot.csv_snapshot_id}</dd></div>
            <div><dt>Selected</dt><dd><OperationTime value={snapshot.selection_at} /></dd></div>
            <div><dt>Rows</dt><dd>{snapshot.row_count}</dd></div>
            <div><dt>Expires</dt><dd><OperationTime value={snapshot.expires_at} /></dd></div>
          </dl>
          {snapshot.state === "generating" && <p>The snapshot is being prepared.</p>}
          {terminal && (
            <div className="state-card state-warning">
              <p>{terminalDetails[terminal]}</p>
              {snapshot.failure_code && <p>Failure code {snapshot.failure_code}</p>}
              <p>This state does not establish whether the protected artifact bytes have been removed.</p>
            </div>
          )}
          <div className="flex flex-wrap gap-2">
            {canDownload && <button type="button" onClick={() => void download()} disabled={downloadBusy || command.busy}>{downloadBusy ? "Downloading…" : "Download CSV"}</button>}
            <button type="button" disabled={resource.loading || downloadBusy || command.busy} onClick={resource.refresh}>Refresh snapshot status</button>
          </div>
        </>
      )}
      {Boolean(resource.error) && <ErrorState title="CSV snapshot status unavailable" message="Refresh the snapshot to confirm whether its artifact is downloadable." {...operationDiagnostics(resource.error)} />}
      {Boolean(downloadError) && <ErrorState title="CSV download unavailable" message={downloadRejected ? "The server rejected this download. Review the current snapshot status." : "Try downloading the current snapshot again."} {...operationDiagnostics(downloadError)} />}
      {Boolean(command.error) && <ErrorState title={command.unknown ? "CSV request outcome unknown" : "CSV request failed"}
        message={command.unknown ? "The snapshot identity may be missing from the response. Retry the original request to retrieve its receipt." : "Review the error before creating another snapshot."}
        {...operationDiagnostics(command.error)} />}
      {command.unknown && <button type="button" disabled={command.busy || resource.loading} onClick={command.replay}>Retry original CSV request</button>}
      <p aria-live="polite">{command.busy ? "Requesting a CSV snapshot…" : ""}</p>
    </section>
  );
}
