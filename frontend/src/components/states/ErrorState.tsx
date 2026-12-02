export function ErrorState({
  title,
  message,
  code,
  requestId,
  retryDisposition,
  actionLabel,
  onAction,
}: {
  title: string;
  message: string;
  code?: string;
  requestId?: string;
  retryDisposition?: string;
  actionLabel?: string;
  onAction?: () => void;
}) {
  return (
    <section className="state-card state-error" role="alert">
      <h2>{title}</h2>
      <p>{message}</p>
      {code || requestId || retryDisposition ? (
        <dl className="safe-diagnostics">
          {code ? <div><dt>Code</dt><dd>{code}</dd></div> : null}
          {requestId ? <div><dt>Request ID</dt><dd>{requestId}</dd></div> : null}
          {retryDisposition ? <div><dt>Next step</dt><dd>{retryDisposition}</dd></div> : null}
        </dl>
      ) : null}
      {actionLabel && onAction ? <button type="button" onClick={onAction}>{actionLabel}</button> : null}
    </section>
  );
}
