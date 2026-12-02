import { useId, useState } from "react";
import type { FormEvent } from "react";
import type { CandidateInvoiceFields, FieldError, InvoiceFields } from "../api/generated";

export const invoiceFieldNames = {
  vendor_name: "Vendor name",
  invoice_number: "Invoice number",
  invoice_date: "Invoice date",
  due_date: "Due date",
  currency: "Currency",
  subtotal: "Subtotal",
  tax: "Tax",
  total: "Total",
};

export type InvoiceField = keyof typeof invoiceFieldNames;
export const invoiceFieldKeys = Object.keys(invoiceFieldNames) as InvoiceField[];
export type InvoiceDraft = Record<InvoiceField, string>;
type Errors = Partial<Record<InvoiceField, string>>;

export function toInvoiceDraft(fields?: CandidateInvoiceFields): InvoiceDraft {
  return {
    vendor_name: fields?.vendor_name ?? "", invoice_number: fields?.invoice_number ?? "",
    invoice_date: fields?.invoice_date ?? "", due_date: fields?.due_date ?? "",
    currency: fields?.currency ?? "", subtotal: fields?.subtotal ?? "",
    tax: fields?.tax ?? "", total: fields?.total ?? "",
  };
}

const money = /^-?(0|[1-9][0-9]*)(\.[0-9]+)?$/;
function isDate(value: string): boolean {
  if (!/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(value)) return false;
  const date = new Date(value);
  return !Number.isNaN(date.valueOf()) && date.toISOString().slice(0, 10) === value && !value.startsWith("0000-");
}

function typedFields(draft: InvoiceDraft): { errors: Errors; fields: InvoiceFields } {
  const fields = { ...draft, due_date: draft.due_date || null, subtotal: draft.subtotal || null, tax: draft.tax || null };
  const errors: Errors = {};
  if (!fields.vendor_name.trim() || Array.from(fields.vendor_name).length > 500) errors.vendor_name = "Enter a vendor name up to 500 characters.";
  if (!fields.invoice_number.trim() || Array.from(fields.invoice_number).length > 200) errors.invoice_number = "Enter an invoice number up to 200 characters.";
  if (!isDate(fields.invoice_date)) errors.invoice_date = "Enter a valid invoice date (YYYY-MM-DD).";
  if (fields.due_date && !isDate(fields.due_date)) errors.due_date = "Enter a valid due date (YYYY-MM-DD).";
  if (!/^[A-Z]{3}$/.test(fields.currency)) errors.currency = "Enter a three-letter uppercase currency code.";
  for (const field of ["subtotal", "tax", "total"] as const) {
    const value = fields[field];
    if ((field === "total" || value !== null) && !money.test(value ?? "")) errors[field] = "Enter a decimal amount such as 42.70.";
  }
  return { errors, fields };
}

const requiredFields = new Set<InvoiceField>(["vendor_name", "invoice_number", "invoice_date", "currency", "total"]);

export function InvoiceFieldForm({ draft, disabled, canEdit, dirty, fieldErrors, onChange, onSave, onDiscard }: {
  draft: InvoiceDraft;
  disabled: boolean;
  canEdit: boolean;
  dirty: boolean;
  fieldErrors: FieldError[];
  onChange(next: InvoiceDraft): void;
  onSave(fields: InvoiceFields): void;
  onDiscard(): void;
}) {
  const id = useId();
  const [submitted, setSubmitted] = useState(false);
  const { errors, fields } = typedFields(draft);
  const displayed: Errors = submitted && canEdit ? { ...errors } : {};
  for (const error of fieldErrors) {
    const field = error.field.replace(/^fields\./, "") as InvoiceField;
    if (Object.hasOwn(invoiceFieldNames, field)) displayed[field] = error.message;
  }
  const invalid = invoiceFieldKeys.filter(field => displayed[field]);
  function submit(event: FormEvent) {
    event.preventDefault();
    if (disabled || !canEdit) return;
    setSubmitted(true);
    if (!Object.keys(errors).length && dirty) onSave(fields);
  }

  return <form className="panel review-form" noValidate onSubmit={submit} aria-labelledby={id + "-title"}>
    <h2 id={id + "-title"}>Invoice fields</h2>
    {invalid.length > 0 ? <div className="state-card state-error" role="alert">
      <p>Check these invoice fields.</p>
      <ul>{invalid.map(field => <li key={field}><a href={"#" + id + "-" + field}>{invoiceFieldNames[field]}</a></li>)}</ul>
    </div> : null}
    <div className="review-fields">{invoiceFieldKeys.map(field => <div key={field}>
      <label htmlFor={id + "-" + field}>{invoiceFieldNames[field]}</label>
      <input id={id + "-" + field} value={draft[field]} autoComplete="off" placeholder={draft[field] === "" ? "Missing" : undefined}
        inputMode={field === "subtotal" || field === "tax" || field === "total" ? "decimal" : undefined}
        required={requiredFields.has(field)} disabled={disabled} readOnly={!canEdit}
        aria-invalid={displayed[field] ? true : undefined}
        aria-describedby={displayed[field] ? id + "-" + field + "-error" : undefined}
        onChange={event => onChange({ ...draft, [field]: event.target.value })} />
      {displayed[field] ? <small id={id + "-" + field + "-error"}>{displayed[field]}</small> : null}
    </div>)}</div>
    {canEdit ? <div className="button-row">
      <button type="submit" disabled={disabled}>Save revision</button>
      {dirty ? <button type="button" disabled={disabled} onClick={() => { setSubmitted(false); onDiscard(); }}>Discard edits</button> : null}
    </div> : null}
  </form>;
}
