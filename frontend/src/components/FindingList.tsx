import { useId } from "react";
import type { Evidence, Finding } from "../api/generated";
import { invoiceFieldNames, type InvoiceField } from "./InvoiceFieldForm";

const parserPrefix = "parser_warning:";
const missingEvidencePrefix = "missing_required_evidence:";
const limitedTextCode = "LOW_TEXT_COVERAGE";

function evidenceLabel(kind: Evidence["evidence_kind"]) {
  switch (kind) {
    case "source_region": return "Source region";
    case "extracted_text": return "Extracted source text";
    case "provider_signal": return "Provider signal";
    case "missing": return "Evidence unavailable";
  }
}

function warningLabel(code: string) {
  return code === limitedTextCode ? "Limited source text" : code || "Unspecified parser warning";
}

function warningParts(warning: unknown) {
  if (typeof warning === "string") return { code: warning.trim(), message: "" };
  if (warning && typeof warning === "object") {
    return {
      code: "code" in warning && typeof warning.code === "string" ? warning.code.trim() : "",
      message: "message" in warning && typeof warning.message === "string" ? warning.message.trim() : "",
    };
  }
  return { code: "", message: "" };
}

export function findingMessage(finding: Finding) {
  const resolvedDuplicate = finding.finding_type === "possible_duplicate"
    && (finding.disposition === "marked_distinct" || finding.disposition === "duplicate_confirmed");
  return resolvedDuplicate ? "Possible duplicate" : finding.message;
}

function findingTitle(finding: Finding) {
  if (finding.finding_type.startsWith(parserPrefix)) return warningLabel(finding.finding_type.slice(parserPrefix.length));
  if (finding.finding_type.startsWith(missingEvidencePrefix)) {
    const field = finding.finding_type.slice(missingEvidencePrefix.length);
    if (Object.hasOwn(invoiceFieldNames, field)) return invoiceFieldNames[field as InvoiceField] + " has no source evidence";
  }
  return findingMessage(finding);
}

function parserGuidance(type: string) {
  const code = type.slice(parserPrefix.length);
  return code === limitedTextCode
    ? "Extraction reported limited text coverage. Compare the invoice fields with the original document and save any verified corrections before deciding."
    : "Compare the invoice fields with the original document before deciding.";
}

function signalText(payload: Record<string, unknown>): string | null {
  const label = typeof payload.name === "string" ? payload.name : typeof payload.kind === "string" ? payload.kind : null;
  const value = typeof payload.value === "boolean" ? payload.value ? "Yes" : "No"
    : typeof payload.value === "string" || typeof payload.value === "number" ? String(payload.value) : null;
  const displayName = label === "ocr_used" ? "OCR used" : label?.replaceAll("_", " ");
  return [displayName, value].filter(Boolean).join(": ") || null;
}

function isAdvisory(finding: Finding) {
  return !finding.blocking && finding.severity !== "error";
}

export function FindingList({ findings, evidence, heading = "Findings", foldAdvisories = false }: {
  findings: Finding[];
  evidence?: Evidence[];
  heading?: string;
  foldAdvisories?: boolean;
}) {
  const id = useId();
  const visible = foldAdvisories ? findings.filter(finding => !isAdvisory(finding)) : findings;
  const advisories = foldAdvisories ? findings.filter(isAdvisory) : [];

  function renderRows(rows: Finding[]) {
    return <ul className="review-findings">
      {rows.map(finding => {
        const evidenceIds = new Set(finding.evidence_ids);
        const shownEvidence = evidence?.filter(item => item.payload !== null && evidenceIds.has(item.evidence_id)) ?? [];
        const unresolved = finding.disposition === "unresolved";
        const parserWarning = finding.finding_type.startsWith(parserPrefix);
        const blocking = unresolved && finding.blocking;
        const parserMessage = parserWarning && finding.message !== "parser warning requires review"
          && finding.message !== "parser warning recorded" ? finding.message : null;
        return <li key={finding.finding_id} className={blocking ? "review-finding-blocking" : undefined}>
          <div className="review-finding-heading">
            <strong>{findingTitle(finding)}</strong>
            {blocking ? <small>Blocks approval</small>
              : unresolved ? <small>{finding.severity === "error" ? "Error" : finding.severity === "warning" ? "Warning" : "Info"}</small>
              : <small>{finding.disposition.replaceAll("_", " ")}</small>}
          </div>
          {parserMessage && <p>{parserMessage}</p>}
          {parserWarning && <p>{parserGuidance(finding.finding_type)}</p>}
          <small>{shownEvidence.length ? shownEvidence.map(item => evidenceLabel(item.evidence_kind)).join(", ")
            : evidence === undefined && evidenceIds.size ? "Open review to inspect the linked evidence" : "No linked evidence"}</small>
        </li>;
      })}
    </ul>;
  }

  return <section aria-labelledby={id}>
    <h3 id={id}>{heading}</h3>
    {findings.length === 0 && <p>No findings reported.</p>}
    {visible.length > 0 && renderRows(visible)}
    {advisories.length > 0 && <details className="review-advisories">
      <summary>Non-blocking findings ({advisories.length})</summary>
      {renderRows(advisories)}
    </details>}
  </section>;
}

export function ReviewEvidence({ evidence }: { evidence: Evidence[] }) {
  const available = evidence.filter(item => item.evidence_kind !== "missing" && item.payload !== null);
  // Persisted warnings include objects even on responses using the legacy string-array schema.
  const warnings = new Map<string, { title: string; messages: Map<string, Set<string>>; fields: Set<string> }>();
  for (const item of evidence) {
    for (const value of Array.isArray(item.parser_warnings) ? item.parser_warnings : []) {
      const { code, message } = warningParts(value);
      const key = JSON.stringify(code ? ["code", code] : ["text", message]);
      const entry = warnings.get(key) ?? {
        title: code ? warningLabel(code) : message || warningLabel(""),
        messages: new Map<string, Set<string>>(),
        fields: new Set<string>(),
      };
      const field = item.field_name.replaceAll("_", " ");
      if (code && message && code !== message) {
        const fields = entry.messages.get(message) ?? new Set<string>();
        fields.add(field);
        entry.messages.set(message, fields);
      }
      entry.fields.add(field);
      warnings.set(key, entry);
    }
  }
  if (!available.length && !warnings.size) return null;
  return <section className="panel" aria-label="Source evidence">
    <details className="review-evidence">
      <summary>Source evidence</summary>
      {warnings.size ? <div className="review-parser-warnings">
        <h3>Parser warnings</h3>
        <ul className="review-findings">{[...warnings].map(([key, warning]) => <li key={key}>
          <strong>{warning.title}</strong>
          {[...warning.messages].map(([message, fields]) => <p key={message}>
            <span>{message}</span> {warning.messages.size > 1 && <small>({[...fields].join(", ")})</small>}
          </p>)}
          <small>Reported with {[...warning.fields].join(", ")}</small>
        </li>)}</ul>
      </div> : null}
      {available.length ? <ul className="review-findings">
        {available.map(item => {
          const payload: Record<string, unknown> = item.payload ?? {};
          const { page, text, excerpt } = payload;
          const sourceText = typeof text === "string" ? text : typeof excerpt === "string" ? excerpt : null;
          const signal = item.evidence_kind === "provider_signal" ? signalText(payload) : null;
          return <li key={item.evidence_id}>
            <strong>{evidenceLabel(item.evidence_kind)}</strong> · {item.field_name.replaceAll("_", " ")}
            {typeof page === "number" ? <p>Page {page}</p> : null}
            {sourceText ? <p>{sourceText}</p> : null}
            {signal ? <p>{signal}</p> : null}
          </li>;
        })}
      </ul> : <p>No field-specific source evidence was provided.</p>}
    </details>
  </section>;
}
