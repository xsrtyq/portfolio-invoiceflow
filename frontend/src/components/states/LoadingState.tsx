import "./LoadingState.css";

type LoadingStateProps = {
  label: string;
  variant?: "skeleton" | "status";
};

export function LoadingState({ label, variant = "skeleton" }: LoadingStateProps) {
  return (
    <p className="state-card" role="status">
      {label}…
      {variant === "skeleton" ? (
        <span className="loading-state-skeleton" aria-hidden="true">
          <span />
          <span />
          <span />
        </span>
      ) : null}
    </p>
  );
}
