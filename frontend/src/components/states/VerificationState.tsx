type VerificationStatus = "not_configured" | "disabled" | "mock" | "pending" | "verified" | "failed";

const presentation: Record<VerificationStatus, { label: string; detail: string }> = {
  not_configured: { label: "Not configured", detail: "No saved Google Sheets destination exists." },
  disabled: { label: "Not applicable (disabled)", detail: "Google Sheets is disabled; no new downstream effect is required." },
  mock: { label: "Mock/Demo", detail: "The deterministic adapter is active. This is not live integration evidence." },
  pending: { label: "Live verification pending", detail: "Required credentialed evidence is incomplete." },
  verified: { label: "Verified", detail: "Credentialed integration and deterministic fault evidence are complete." },
  failed: { label: "Failed", detail: "The last explicit verification failed. Review its safe failure category." },
};

export function VerificationState({ status }: { status: VerificationStatus }) {
  const state = presentation[status];
  return (
    <section className="state-card" aria-live="polite">
      <h2>Google Sheets verification</h2>
      <p className="verification-label">{state.label}</p>
      <p>{state.detail}</p>
    </section>
  );
}
