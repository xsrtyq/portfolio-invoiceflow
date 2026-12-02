import { useId } from "react";
import type { Evidence, Finding } from "../api/generated";

function evidenceLabel(kind: Evidence["evidence_kind"]) {
  switch (kind) {
    case "source_region": return "Source region";
    case "extracted_text": return "Extracted source text";
    case "provider_signal": return "Provider signal";
    case "missing": return "Evidence unavailable";
  }
}

export function FindingList({ findings, evidence, heading = "Findings" }: { findings: Finding[]; evidence?: Evidence[]; heading?: string }) {
  const id = useId();
  return <section aria-labelledby={id}>
    <h3 id={id}>{heading}</h3>
    {findings.length === 0 ? <p>No findings reported.</p> : <ul className="review-findings">
      {findings.map(finding => {
        const evidenceIds = new Set(finding.evidence_ids);
        const shownEvidence = evidence?.filter(item => item.payload !== null && evidenceIds.has(item.evidence_id)) ?? [];
        const unresolved = finding.disposition === "unresolved";
        return <li key={finding.finding_id}>
          <strong>{finding.severity === "error" ? "Error" : finding.severity === "warning" ? "Warning" : "Info"}</strong>
          {" · "}{finding.blocking ? "Blocking finding" : "Non-blocking finding"}
          <p>{finding.message}</p>
          <small>{unresolved ? finding.blocking ? "Action required before approval" : "Open for review" : finding.disposition.replaceAll("_", " ")}</small>
          <small>{shownEvidence.length ? shownEvidence.map(item => evidenceLabel(item.evidence_kind)).join(", ") : "No linked evidence"}</small>
        </li>;
      })}
    </ul>}
  </section>;
}

export function ReviewEvidence({ evidence }: { evidence: Evidence[] }) {
  const available = evidence.filter(item => item.evidence_kind !== "missing" && item.payload !== null);
  if (!available.length) return null;
  return <section className="panel" aria-label="Source evidence">
    <h2>Source evidence</h2>
    <ul className="review-findings">
      {available.map(item => {
        const { page, text, excerpt, kind, value, name } = item.payload!;
        const sourceText = typeof text === "string" ? text : typeof excerpt === "string" ? excerpt : null;
        const signal = typeof name === "string" ? name : typeof kind === "string" ? kind : null;
        return <li key={item.evidence_id}>
          <strong>{evidenceLabel(item.evidence_kind)}</strong> · {item.field_name.replaceAll("_", " ")}
          {typeof page === "number" ? <p>Page {page}</p> : null}
          {sourceText ? <p>{sourceText}</p> : null}
          {item.evidence_kind === "provider_signal" ? <p>{signal ? signal.replaceAll("_", " ") + ": " : null}{typeof value === "number" || typeof value === "string" ? String(value) : null}</p> : null}
          {item.parser_warnings.length ? <p>Parser warnings: {item.parser_warnings.join(", ")}</p> : null}
        </li>;
      })}
    </ul>
  </section>;
}
