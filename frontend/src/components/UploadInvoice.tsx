import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { useInvoiceUpload } from '../upload/UploadProvider';
import { ErrorState } from './states/ErrorState';

const ACCEPTED_TYPES = '.pdf,application/pdf';
const samples = [
  { file: 'safe.pdf', label: 'Automatic approval' },
  { file: 'uncertain.pdf', label: 'Manual review' },
  { file: 'duplicate.pdf', label: 'Duplicate review' },
];

export function UploadInvoice({ embedded = false }: { embedded?: boolean } = {}) {
  const upload = useInvoiceUpload();
  const Title = embedded ? "h2" : "h1";
  const [now, setNow] = useState(Date.now());
  const locked = upload.phase !== 'idle';
  const retryWaiting = upload.phase === 'retryable' && now < upload.retryAt;

  useEffect(() => {
    const current = Date.now();
    setNow(current);
    if (upload.phase !== 'retryable' || upload.retryAt <= current) return;
    const timer = window.setInterval(() => {
      const tick = Date.now();
      setNow(tick);
      if (tick >= upload.retryAt) window.clearInterval(timer);
    }, 250);
    return () => window.clearInterval(timer);
  }, [upload.phase, upload.retryAt]);

  const chooseAnother = () => {
    upload.reset();
    setNow(Date.now());
  };

  const retry = () => {
    void upload.submit();
  };

  return (
    <section className="page upload-page" aria-labelledby="upload-page-title">
      <Title id="upload-page-title">Upload invoice</Title>
      <section className="panel upload-panel" aria-labelledby="upload-instructions">
        <h2 id="upload-instructions">Invoice document</h2>
        <p id="upload-sample-scope" className="upload-intro">This demo only processes these three synthetic PDFs. Download a sample and upload it unchanged.</p>
        <ul className="upload-limits">
          {samples.map(({ file, label }) => (
            <li key={file}><a href={"/samples/" + file} download={file}>{label} ({file})</a></li>
          ))}
        </ul>

        {upload.wrongOperator ? (
          <p className="state-card" role="status">This upload is available only to the operator who started it. Sign in as the original operator to continue.</p>
        ) : (
          <>
            {upload.phase === 'idle' ? (
              <label className="upload-picker">
                <span>Invoice document</span>
                <input
                  type="file"
                  accept={ACCEPTED_TYPES}
                  aria-label="Invoice document"
                  aria-describedby={upload.validation ? 'upload-sample-scope upload-validation' : 'upload-sample-scope'}
                  aria-invalid={upload.validation ? true : undefined}
                  onChange={(event) => {
                    if (event.currentTarget.files) upload.selectFiles(event.currentTarget.files);
                    event.currentTarget.value = '';
                  }}
                />
              </label>
            ) : null}

            {upload.file && !locked ? <p className="upload-filename">Selected: {upload.file.name}</p> : null}
            {upload.validation ? <p id="upload-validation" className="upload-validation" role="alert">{upload.validation}</p> : null}

            {upload.phase === 'idle' ? (
              <button type="button" disabled={!upload.file} onClick={() => void upload.submit()}>Upload invoice</button>
            ) : null}

            {upload.phase === 'sending' ? (
              <div className="state-card" role="status">
                <p>Submitting…</p>
                <button type="button" disabled>Submitting…</button>
              </div>
            ) : null}

            {upload.phase === 'unknown' ? (
              <section className="state-card state-warning" role="status" aria-labelledby="upload-unknown-title">
                <h2 id="upload-unknown-title">Upload result unknown</h2>
                <p>Keep this tab open. You can retry the same upload using the same request key.</p>
                <button type="button" onClick={retry}>Retry same upload</button>
                {upload.requestKey ? <p className="upload-request-key"><strong>Request key</strong>: <code>{upload.requestKey}</code></p> : null}
              </section>
            ) : null}

            {upload.phase === 'retryable' && upload.failure ? (
              <>
                <ErrorState title="Upload can be retried" message={upload.failure.message} code={upload.failure.code} requestId={upload.failure.requestId} />
                <button type="button" disabled={retryWaiting} onClick={retry}>
                  {retryWaiting ? `Retry same upload in ${Math.ceil((upload.retryAt - now) / 1000)}s` : 'Retry same upload'}
                </button>
                {upload.requestKey ? <p className="upload-request-key"><strong>Request key</strong>: <code>{upload.requestKey}</code></p> : null}
              </>
            ) : null}

            {upload.phase === 'rejected' && upload.failure ? (
              <>
                <ErrorState title="Upload rejected" message={upload.failure.message} code={upload.failure.code} requestId={upload.failure.requestId} />
                <button type="button" onClick={chooseAnother}>Choose another file</button>
              </>
            ) : null}

            {upload.phase === 'reauthenticate' && upload.failure ? (
              <>
                <ErrorState title="Sign in to continue" message={upload.failure.message} code={upload.failure.code} requestId={upload.failure.requestId} retryDisposition="Sign in as the original operator. When you return to this page, manually choose Retry same upload; it will not submit automatically." />
                <button type="button" onClick={retry}>Retry same upload</button>
                {upload.requestKey ? <p className="upload-request-key"><strong>Request key</strong>: <code>{upload.requestKey}</code></p> : null}
              </>
            ) : null}

            {upload.phase === 'accepted' && upload.receipt ? (
              <section className="state-card upload-receipt" role="status" aria-labelledby="upload-received-title">
                <h2 id="upload-received-title">{upload.receipt.processing_state === 'pending' ? 'Received — pending processing' : 'Received'}</h2>
                <dl className="safe-diagnostics">
                  <div><dt>Invoice ID</dt><dd>{upload.receipt.invoice_id}</dd></div>
                  <div><dt>Processing intent ID</dt><dd>{upload.receipt.processing_intent_id}</dd></div>
                  <div><dt>Run ID</dt><dd>{upload.receipt.run_id}</dd></div>
                  <div><dt>Processing state</dt><dd>{upload.receipt.processing_state}</dd></div>
                </dl>
                <p>Processing is still pending. <Link to={'/runs?invoice=' + upload.receipt.invoice_id + '&run=' + upload.receipt.run_id}>Track processing</Link></p>
                <button type="button" onClick={chooseAnother}>Choose another file</button>
              </section>
            ) : null}
          </>
        )}
      </section>
    </section>
  );
}
