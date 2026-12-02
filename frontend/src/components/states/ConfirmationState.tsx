import { useEffect, useRef } from "react";
import type { KeyboardEvent } from "react";

export function ConfirmationState({
  title,
  message,
  confirmLabel,
  onCancel,
  onConfirm,
}: {
  title: string;
  message: string;
  confirmLabel: string;
  onCancel(): void;
  onConfirm(): void;
}) {
  const dialogRef = useRef<HTMLElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    cancelRef.current?.focus();
    return () => previousFocus?.focus();
  }, []);

  function trapFocus(event: KeyboardEvent<HTMLElement>) {
    if (event.key === "Escape") {
      event.preventDefault();
      onCancel();
      return;
    }
    if (event.key !== "Tab") return;
    const focusable = Array.from(
      dialogRef.current?.querySelectorAll<HTMLElement>("button:not([disabled]), [href], input:not([disabled])") ?? [],
    );
    if (focusable.length === 0) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  return (
    <section
      aria-describedby="confirmation-consequence"
      aria-labelledby="confirmation-title"
      aria-modal="true"
      className="state-card"
      onKeyDown={trapFocus}
      ref={dialogRef}
      role="dialog"
    >
      <h2 id="confirmation-title">{title}</h2>
      <p id="confirmation-consequence">{message}</p>
      <div className="button-row">
        <button ref={cancelRef} type="button" onClick={onCancel}>Cancel</button>
        <button className="danger" type="button" onClick={onConfirm}>{confirmLabel}</button>
      </div>
    </section>
  );
}
