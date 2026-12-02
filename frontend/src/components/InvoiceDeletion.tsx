import { useEffect, useId, useRef, useState } from "react";
import type { Eligibility } from "../api/generated";

export function InvoiceDeletion({ displayIdentity, eligibility, busy, onConfirm }: {
  displayIdentity: string;
  eligibility: Eligibility;
  busy: boolean;
  onConfirm: (localOnly: boolean) => void;
}) {
  const [open, setOpen] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [localOnly, setLocalOnly] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const id = useId();
  useEffect(() => {
    if (open && dialog.current) {
      if (typeof dialog.current.showModal === "function") dialog.current.showModal();
      else dialog.current.setAttribute("open", "");
      dialog.current.focus();
    }
  }, [open]);
  function close() {
    const modal = dialog.current;
    if (modal?.open && typeof modal.close === "function") modal.close();
    else modal?.removeAttribute("open");
    setOpen(false);
    setConfirmed(false);
    setLocalOnly(false);
    trigger.current?.focus();
  }
  return <section aria-label="Delete invoice">
    <button ref={trigger} type="button" disabled={!eligibility.allowed || busy} onClick={() => setOpen(true)}>Delete invoice</button>
    {!eligibility.allowed && eligibility.reason_code ? <p>{eligibility.reason_code}</p> : null}
    {open ? <dialog ref={dialog} aria-modal="true" aria-labelledby={`${id}-title`} aria-describedby={`${id}-description`} tabIndex={-1} onCancel={event => {
      event.preventDefault();
      if (!busy) close();
    }} onKeyDown={event => {
      if (event.key === "Escape" && !busy) { event.preventDefault(); close(); }
      if (event.key === "Tab") {
        const items = Array.from(dialog.current?.querySelectorAll<HTMLButtonElement | HTMLInputElement>('button, input') ?? []).filter(item => !item.disabled);
        if (!items.length) return;
        if (event.shiftKey && document.activeElement === items[0]) { event.preventDefault(); items[items.length - 1].focus(); }
        else if (!event.shiftKey && (document.activeElement === items[items.length - 1] || document.activeElement === dialog.current)) { event.preventDefault(); items[0].focus(); }
      }
    }}>
      <h2 id={`${id}-title`}>Delete local invoice content?</h2>
      <div id={`${id}-description`}>
        <p className="wrap-anywhere">Invoice <strong>{displayIdentity}</strong></p>
        <p>This removes locally managed invoice content. External copies, including Google Sheets rows and downloaded files, are not removed.</p>
      </div>
      <label><input type="checkbox" checked={localOnly} disabled={busy} onChange={event => setLocalOnly(event.target.checked)} /> I accept local-only deletion if the remote state is unknown.</label>
      <label><input type="checkbox" checked={confirmed} disabled={busy} onChange={event => setConfirmed(event.target.checked)} /> I confirm deletion of local invoice content.</label>
      <div className="invoice-delete-actions"><button type="button" disabled={busy} onClick={close}>Cancel</button><button type="button" disabled={!confirmed || busy} onClick={() => onConfirm(localOnly)}>Confirm deletion</button></div>
    </dialog> : null}
  </section>;
}
