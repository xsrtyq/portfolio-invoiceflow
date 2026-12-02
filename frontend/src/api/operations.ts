type RunSelection = { run: string } | { effect: string };

export function runsHref(invoiceId: string, selection: RunSelection) {
  return `/runs?${new URLSearchParams({ invoice: invoiceId, ...selection })}`;
}

export function auditLabel(value: string) {
  const label = value.replace(/[._]/g, " ");
  return label.charAt(0).toUpperCase() + label.slice(1);
}
