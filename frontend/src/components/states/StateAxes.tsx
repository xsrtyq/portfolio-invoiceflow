import type { StateAxes as StateAxesModel } from "../../api/generated";

function label(value: string): string {
  return value.replaceAll("_", " ");
}

export function StateAxes({ axes, synchronizeEligible = false }: { axes: StateAxesModel; synchronizeEligible?: boolean }) {
  const downstreamLabel = axes.external_effect_state === "not_required"
    ? "Not required"
    : axes.external_effect_state === "required_not_created"
      ? synchronizeEligible ? "Ready to synchronize" : "Synchronization required"
      : label(axes.external_effect_state);
  return (
    <dl className="state-axes" aria-label="Invoice state">
      <div>
        <dt>Processing</dt>
        <dd>{label(axes.processing_state)}</dd>
      </div>
      <div>
        <dt>Review and approval</dt>
        <dd>{label(axes.review_state)}</dd>
      </div>
      <div>
        <dt>Downstream effect</dt>
        <dd>{downstreamLabel}</dd>
      </div>
    </dl>
  );
}
