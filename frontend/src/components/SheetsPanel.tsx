import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";

import { IntegrationsService } from "../api/generated";
import type { SheetsColumnMapping, SheetsConfiguration, SheetsVerification, UpdateSheetsConfigurationRequest } from "../api/generated";
import { abortableOperation, operationDiagnostics, operationLabel, OperationTime, useOperationCommand, useOperationResource } from "./RunTimeline";
import { ConfirmationState, ErrorState, LoadingState, VerificationState } from "./states";

const verificationLabels = {
  not_configured: "not_configured", not_applicable: "disabled", mock_demo: "mock",
  live_verification_pending: "pending", verified: "verified", failed: "failed",
} as const;
const modeLabels = { not_configured: "Not configured", disabled: "Disabled", mock: "Mock", live: "Live" };
const mappingFields: Record<keyof SheetsColumnMapping, string> = {
  invoice_id: "Invoice ID", vendor_name: "Vendor name", invoice_number: "Invoice number", invoice_date: "Invoice date",
  due_date: "Due date", currency: "Currency", subtotal: "Subtotal", tax: "Tax", total: "Total", approved_at: "Approved at",
};
const columns = Object.keys(mappingFields) as (keyof SheetsColumnMapping)[];
const inputStyle = "w-full rounded-md border border-slate-400 bg-white p-2";
const policyB = "Old queued or retry-wait effects that have not been claimed are cancelled. An already claimed call may still finish. Ambiguous, conflicting and succeeded outcomes stay recorded under their original version. A new intent for the same row waits while remote-write risk remains.";
const readSheets = (signal: AbortSignal) => abortableOperation(IntegrationsService.getSheetsConfiguration(), signal);

type SheetsCommandResult = { kind: "save" } | { kind: "verify"; version: number; receipt: SheetsVerification };
type Draft = {
  version: number;
  mode: UpdateSheetsConfigurationRequest["mode"];
  spreadsheet: string;
  worksheet: string;
  mapping: Partial<SheetsColumnMapping>;
};

function evidenceStatus(verification: SheetsVerification) {
  return verificationLabels[verification.state];
}

function SheetsEvidence({ verification }: { verification: SheetsVerification }) {
  const { failure_category: failure, request_id: requestId } = verification;
  return (
    <>
      <VerificationState status={evidenceStatus(verification)} />
      <dl className="safe-diagnostics">
        {verification.verification_id && <div><dt>Verification ID</dt><dd>{verification.verification_id}</dd></div>}
        {verification.verified_at && <div><dt>Verified at</dt><dd><OperationTime value={verification.verified_at} /></dd></div>}
        <div><dt>Evidence scope</dt><dd>{verification.evidence_scopes_completed.map(operationLabel).join(", ") || "None recorded"}</dd></div>
        {verification.credentialed_checks.length > 0 && <div><dt>Credentialed checks</dt><dd>{verification.credentialed_checks.map(operationLabel).join(", ")}</dd></div>}
      </dl>
      {verification.state === "failed" && <ErrorState title="Live verification failed" message="Review the saved Sheets destination and the configured runtime permissions." code={failure ?? undefined} requestId={requestId ?? undefined} />}
      <section aria-label="Deterministic fault evidence">
        <h3 className="font-semibold">Deterministic fault evidence</h3>
        <p>These checks are recorded from CI/test results.</p>
        {verification.deterministic_fault_checks.length > 0
          ? <ul className="list-disc pl-5">{verification.deterministic_fault_checks.map((check) => <li key={check}>{operationLabel(check)}</li>)}</ul>
          : <p>No deterministic fault evidence recorded.</p>}
      </section>
    </>
  );
}

export function SheetsPanel() {
  const [draft, setDraft] = useState<Draft | null>(null);
  const [confirm, setConfirm] = useState<UpdateSheetsConfigurationRequest | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const saveButton = useRef<HTMLButtonElement>(null);
  const focusAfterConfirmation = useRef<"save" | "heading" | null>(null);
  const [wantedVerification, setWantedVerification] = useState<{ version: number; receipt: SheetsVerification } | null>(null);
  const [notice, setNotice] = useState("");
  const isActive = useCallback((configuration: SheetsConfiguration) => {
    if (!configuration.enabled || configuration.mode !== "live") return false;
    if (wantedVerification?.version === configuration.version
      && configuration.verification.verification_id !== wantedVerification.receipt.verification_id) return true;
    return configuration.verification.state === "live_verification_pending" && Boolean(configuration.verification.verification_id);
  }, [wantedVerification]);
  const resource = useOperationResource(readSheets, isActive);
  const command = useOperationCommand<SheetsCommandResult>("sheets:configuration", (result) => {
    if (result.kind === "save") {
      setDraft(null);
      setWantedVerification(null);
      setNotice("Configuration saved.");
    } else {
      setWantedVerification({ version: result.version, receipt: result.receipt });
      setNotice("Live verification requested.");
    }
    resource.refresh();
  }, resource.refresh);
  const configuration = resource.value;
  const verification = configuration && wantedVerification?.version === configuration.version
    && wantedVerification.receipt.verification_id !== configuration.verification.verification_id
    ? wantedVerification.receipt : configuration?.verification;
  const blocked = command.busy || command.unknown || resource.loading || Boolean(resource.error);
  const draftOutdated = draft && configuration && draft.version !== configuration.version;

  useEffect(() => {
    if (wantedVerification && configuration?.version === wantedVerification.version
      && configuration.verification.verification_id === wantedVerification.receipt.verification_id
      && configuration.verification.state !== "live_verification_pending") setWantedVerification(null);
  }, [configuration, wantedVerification]);

  useEffect(() => {
    if (confirm || !focusAfterConfirmation.current) return;
    const trigger = saveButton.current;
    const canRestoreTrigger = focusAfterConfirmation.current === "save" && trigger && !trigger.matches(":disabled");
    focusAfterConfirmation.current = null;
    (canRestoreTrigger ? trigger : heading.current)?.focus();
  }, [confirm]);

  function edit(value: SheetsConfiguration) {
    command.clearError();
    setDraft({
      version: value.version, mode: value.mode === "not_configured" ? "disabled" : value.mode,
      spreadsheet: value.target?.spreadsheet_id ?? "", worksheet: value.target?.worksheet_id ?? "",
      mapping: value.column_mapping ?? {},
    });
  }
  function requestSave(event: FormEvent) {
    event.preventDefault();
    if (!draft || !configuration || draft.version !== configuration.version || blocked) return;
    const enabled = draft.mode !== "disabled";
    const spreadsheet = draft.spreadsheet.trim();
    const worksheet = draft.worksheet.trim();
    if (enabled && (!spreadsheet || !worksheet || columns.some((key) => !draft.mapping[key]?.trim()))) return;
    const body: UpdateSheetsConfigurationRequest = {
      base_version: draft.version, mode: draft.mode, enabled,
      target: enabled ? { spreadsheet_id: spreadsheet, worksheet_id: worksheet } : null,
      column_mapping: enabled ? Object.fromEntries(columns.map((key) => [key, draft.mapping[key]!.trim()])) as SheetsColumnMapping : null,
    };
    if (configuration.enabled) setConfirm(body);
    else save(body);
  }
  function closeConfirmation(focus: "save" | "heading") {
    // Save is disabled while the dialog is open and may disappear after the request succeeds.
    focusAfterConfirmation.current = focus;
    setConfirm(null);
  }
  function save(body: UpdateSheetsConfigurationRequest) {
    if (!configuration || body.base_version !== configuration.version || blocked) return;
    if (confirm) closeConfirmation("heading");
    setNotice("");
    command.execute(`Save Sheets configuration from version ${body.base_version}`, async (key, csrfToken) => {
      const saved = await IntegrationsService.updateSheetsConfiguration({
        xCsrfToken: csrfToken, xIdempotencyKey: key, requestBody: body,
      });
      if (!saved || saved.version <= body.base_version) throw new Error("No matching configuration receipt.");
      return { kind: "save" };
    });
  }
  function verify(value: SheetsConfiguration) {
    if (blocked) return;
    setNotice("");
    command.execute(`Verify Sheets configuration version ${value.version}`, async (key, csrfToken) => {
      const result = await IntegrationsService.verifySheetsConfiguration({
        xCsrfToken: csrfToken, xIdempotencyKey: key, requestBody: { configuration_version: value.version },
      });
      if (!result?.verification_id || result.state !== "live_verification_pending") throw new Error("No matching verification receipt.");
      return { kind: "verify", version: value.version, receipt: result };
    });
  }
  const verifyPending = verification?.state === "live_verification_pending" && Boolean(verification.verification_id);
  return (
    <section className="panel min-w-0 space-y-4 wrap-anywhere" aria-labelledby="sheets-heading">
      <header className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="sheets-heading" ref={heading} tabIndex={-1} className="text-lg font-semibold">Google Sheets</h2>
        <button type="button" disabled={resource.loading || command.busy} onClick={resource.refresh}>Refresh Sheets status</button>
      </header>
      {resource.loading && !configuration && <LoadingState label="Loading Google Sheets configuration" />}
      {Boolean(resource.error) && <ErrorState title="Sheets configuration unavailable" message="The server could not confirm the saved configuration." {...operationDiagnostics(resource.error)} />}
      {configuration && verification && (
        <>
          <dl className="safe-diagnostics">
            {configuration.mode !== "not_configured" && <div><dt>Mode</dt><dd>{modeLabels[configuration.mode]}</dd></div>}
            {configuration.configuration_id && <div><dt>Version</dt><dd>{configuration.version}</dd></div>}
            {configuration.enabled && configuration.target && <>
              <div><dt>Spreadsheet ID</dt><dd>{configuration.target.spreadsheet_id}</dd></div>
              <div><dt>Worksheet ID</dt><dd>{configuration.target.worksheet_id}</dd></div>
            </>}
          </dl>
          {configuration.enabled && configuration.column_mapping && (
            <details>
              <summary className="cursor-pointer font-semibold">Saved column mapping</summary>
              <dl className="safe-diagnostics mt-2">{columns.map((key) => <div key={key}><dt>{mappingFields[key]}</dt><dd>{configuration.column_mapping?.[key]}</dd></div>)}</dl>
            </details>
          )}
          <SheetsEvidence verification={verification} />
          {wantedVerification && wantedVerification.version !== configuration.version &&
            <p className="state-card state-warning">The configuration version changed. The verification request belonged to version {wantedVerification.version}.</p>}
          <div className="flex flex-wrap gap-2">
            {!draft && <button type="button" disabled={blocked} onClick={() => edit(configuration)}>Edit Sheets configuration</button>}
            {configuration.enabled && configuration.mode === "live" && !verifyPending &&
              <button type="button" disabled={blocked || Boolean(draft)} onClick={() => verify(configuration)}>Verify live configuration</button>}
          </div>
        </>
      )}
      {draft && (
        <form className="state-card grid gap-4" onSubmit={requestSave} aria-label="Edit Sheets configuration">
          <fieldset className="grid gap-3" disabled={command.busy || command.unknown || Boolean(confirm)}>
            <legend className="font-semibold">Configuration draft</legend>
            <label>Mode<select className={inputStyle} value={draft.mode} onChange={(event) =>
              setDraft({ ...draft, mode: event.target.value as Draft["mode"] })}>
              <option value="disabled">Disabled</option><option value="mock">Mock</option>
              <option value="live" disabled>Live (production edition)</option>
            </select></label>
            {draft.mode !== "disabled" && (
              <>
                <label>Spreadsheet ID<input className={inputStyle} required maxLength={512} value={draft.spreadsheet}
                  onChange={(event) => setDraft({ ...draft, spreadsheet: event.target.value })} /></label>
                <label>Worksheet ID<input className={inputStyle} required maxLength={512} value={draft.worksheet}
                  onChange={(event) => setDraft({ ...draft, worksheet: event.target.value })} /></label>
                <fieldset className="grid gap-2 sm:grid-cols-2">
                  <legend className="font-semibold">Column mapping</legend>
                  {columns.map((key) => <label key={key}>{mappingFields[key]} column<input className={inputStyle} required
                    value={draft.mapping[key] ?? ""} onChange={(event) => setDraft({ ...draft, mapping: { ...draft.mapping, [key]: event.target.value } })} /></label>)}
                </fieldset>
              </>
            )}
            {draftOutdated && configuration && (
              <div>
                <p role="alert">Version {configuration.version} is current. Review the saved configuration before applying your draft.</p>
                <button type="button" onClick={() => setDraft({ ...draft, version: configuration.version })}>Reapply my edits to the current version</button>
              </div>
            )}
            <div className="button-row">
              <button type="button" onClick={() => { setDraft(null); command.clearError(); }}>Cancel editing</button>
              <button ref={saveButton} type="submit" disabled={blocked || Boolean(draftOutdated)}>Save configuration</button>
            </div>
          </fieldset>
        </form>
      )}
      {confirm && <ConfirmationState title={confirm.mode === "disabled" ? "Disable Google Sheets?" : "Replace the enabled Sheets configuration?"}
        message={policyB} confirmLabel="Confirm configuration change" onCancel={() => closeConfirmation("save")}
        onConfirm={() => { if (confirm.base_version === configuration?.version) save(confirm); else closeConfirmation("heading"); }} />}
      {Boolean(command.error) && <ErrorState title={command.unknown ? "Sheets request outcome unknown" : "Sheets request failed"}
        message={command.unknown ? `Pending request: ${command.pendingLabel}. Review the current configuration before explicitly retrying it.` : "Check the current version and configuration before trying again."}
        {...operationDiagnostics(command.error)} />}
      {command.unknown && <button type="button" disabled={command.busy || resource.loading || Boolean(resource.error)} onClick={command.replay}>Retry original Sheets request</button>}
      <p role="status">{command.busy ? "Sending Sheets request…" : notice}</p>
    </section>
  );
}
