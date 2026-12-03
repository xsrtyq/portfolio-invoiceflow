import { useEffect, useId, useRef, useState } from "react";
import type { PDFDocumentProxy, RenderTask } from "pdfjs-dist";
import workerUrl from "pdfjs-dist/build/pdf.worker.min.mjs?url";

import { ApiError, InvoicesService } from "../api/generated";
import { useSession } from "../auth/SessionProvider";
import "./SourcePreview.css";

type SourceState = { status: "loading" } | { status: "unavailable" } | { status: "ready"; blob: Blob; url: string };

export function SourcePreview({ invoiceId, generation, scrollablePdf = false }: { invoiceId: string; generation: number; scrollablePdf?: boolean }) {
  const { currentAuthenticationGeneration, requireAuthentication } = useSession();
  const authentication = useRef({ currentAuthenticationGeneration, requireAuthentication });
  authentication.current = { currentAuthenticationGeneration, requireAuthentication };
  const [source, setSource] = useState<SourceState>({ status: "loading" });
  const [retry, setRetry] = useState(0);
  const [imageFailed, setImageFailed] = useState(false);
  const id = useId();

  useEffect(() => {
    let active = true;
    let url: string | undefined;
    setSource({ status: "loading" });
    setImageFailed(false);
    const request = InvoicesService.getInvoiceDocument({ invoiceId });
    request.then(blob => {
      if (!active || authentication.current.currentAuthenticationGeneration() !== generation) return;
      if (!(blob instanceof Blob) || !["application/pdf", "image/jpeg", "image/png"].includes(blob.type.toLowerCase())) {
        setSource({ status: "unavailable" });
        return;
      }
      try {
        url = URL.createObjectURL(blob);
        setSource({ status: "ready", blob, url });
      } catch { setSource({ status: "unavailable" }); }
    }, (error: unknown) => {
      if (!active || authentication.current.currentAuthenticationGeneration() !== generation) return;
      if (error instanceof ApiError && error.status === 401) { authentication.current.requireAuthentication(generation); return; }
      setSource({ status: "unavailable" });
    });
    return () => { active = false; request.cancel(); if (url) URL.revokeObjectURL(url); };
  }, [invoiceId, generation, retry]);

  return <section className="panel source-preview" aria-labelledby={`${id}-title`}>
    <h2 id={`${id}-title`}>Original document</h2>
    {source.status === "loading" ? <p role="status">Loading source preview…</p> : null}
    {source.status === "unavailable" ? <div role="alert"><p>Source preview unavailable. Invoice details remain available.</p><button type="button" onClick={() => setRetry(value => value + 1)}>Retry source</button></div> : null}
    {source.status === "ready" ? <>
      <p><a href={source.url} download={source.blob.type.toLowerCase() === "application/pdf" ? "invoice-source.pdf" : source.blob.type.toLowerCase() === "image/png" ? "invoice-source.png" : "invoice-source.jpg"}>Download source document</a></p>
      {source.blob.type.toLowerCase() === "application/pdf"
        ? <PdfPreview blob={source.blob} scrollable={scrollablePdf} />
        : imageFailed ? <p role="alert">Image preview unavailable. Download the source document to open it.</p>
        : <img className="source-preview-image" src={source.url} alt="Invoice source document" onError={() => setImageFailed(true)} />}
    </> : null}
  </section>;
}

function PdfPreview({ blob, scrollable }: { blob: Blob; scrollable: boolean }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const [pdf, setPdf] = useState<PDFDocumentProxy | null>(null);
  const [page, setPage] = useState(1);
  const [failed, setFailed] = useState(false);
  const [rendering, setRendering] = useState(true);

  useEffect(() => {
    let active = true;
    let destroy: (() => void) | undefined;
    (async () => {
      try {
        const [pdfjs, bytes] = await Promise.all([import("pdfjs-dist"), blob.arrayBuffer()]);
        if (!active) return;
        pdfjs.GlobalWorkerOptions.workerSrc = workerUrl;
        const task = pdfjs.getDocument({ data: new Uint8Array(bytes), enableXfa: false, useWorkerFetch: false });
        destroy = () => { void task.destroy().catch(() => {}); };
        const document = await task.promise;
        if (active) setPdf(document);
      } catch { if (active) { setFailed(true); setRendering(false); } }
    })();
    return () => { active = false; destroy?.(); };
  }, [blob]);

  useEffect(() => {
    if (!pdf || !canvas.current) return;
    let active = true;
    let renderTask: RenderTask | undefined;
    setRendering(true);
    (async () => {
      try {
        const pdfPage = await pdf.getPage(page);
        if (!active || !canvas.current) return;
        const viewport = pdfPage.getViewport({ scale: 1.25 });
        const target = canvas.current;
        const context = target.getContext("2d");
        if (!context) throw new Error("canvas unavailable");
        target.width = viewport.width; target.height = viewport.height;
        renderTask = pdfPage.render({ canvas: target, canvasContext: context, viewport });
        await renderTask.promise;
        if (active) setRendering(false);
      } catch { if (active) { setFailed(true); setRendering(false); } }
    })();
    return () => { active = false; renderTask?.cancel(); };
  }, [pdf, page]);

  return <div className="source-pdf">
    {failed ? <p role="alert">PDF preview unavailable. Download the source document to open it.</p> : null}
    {!failed && rendering ? <p role="status">Rendering PDF preview…</p> : null}
    <div className="source-pdf-page" role={scrollable ? "region" : undefined} aria-label={scrollable ? "PDF page viewport" : undefined}
      tabIndex={scrollable && !failed ? 0 : undefined} hidden={failed}>
      <canvas ref={canvas} aria-label={`Invoice source PDF, page ${page}`} hidden={failed} />
    </div>
    {pdf && !failed ? <div className="source-pdf-controls" aria-label="PDF page controls">
      <button type="button" disabled={page <= 1} onClick={() => setPage(value => value - 1)}>Previous page</button>
      <span>Page {page} of {pdf.numPages}</span>
      <button type="button" disabled={page >= pdf.numPages} onClick={() => setPage(value => value + 1)}>Next page</button>
    </div> : null}
  </div>;
}
