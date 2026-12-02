import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

import {
  ConfirmationState,
  EmptyState,
  ErrorState,
  LoadingState,
  RemoteConflictState,
  StateAxes,
  VerificationState,
} from "../components/states";

describe("truthful shared states", () => {
  it("renders all state axes independently without a flattened completed label", () => {
    render(
      <StateAxes
        axes={{
          lifecycle: "active",
          processing_state: "succeeded",
          review_state: "review_required",
          external_effect_state: "ambiguous",
        }}
      />,
    );
    expect(screen.getByText("succeeded")).toBeInTheDocument();
    expect(screen.getByText("review required")).toBeInTheDocument();
    expect(screen.getByText("ambiguous")).toBeInTheDocument();
    expect(screen.queryByText(/^completed$/i)).not.toBeInTheDocument();
  });

  it("states that conflict recovery is Human-triggered and read-only", () => {
    const recheck = vi.fn();
    render(<RemoteConflictState onRecheck={recheck} />);
    expect(screen.getByText(/read-only lookup/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /recheck/i }));
    expect(recheck).toHaveBeenCalledOnce();
  });

  it("does not claim pending verification is verified", () => {
    render(<VerificationState status="pending" />);
    expect(screen.getByText("Live verification pending")).toBeInTheDocument();
    expect(screen.getByText(/evidence is incomplete/i)).toBeInTheDocument();
    expect(screen.queryByText(/is running/i)).not.toBeInTheDocument();
  });

  it("renders every frozen verification truth label exactly", () => {
    const states = [
      ["not_configured", "Not configured"],
      ["disabled", "Not applicable (disabled)"],
      ["mock", "Mock/Demo"],
      ["pending", "Live verification pending"],
      ["verified", "Verified"],
      ["failed", "Failed"],
    ] as const;
    const { rerender } = render(<VerificationState status="not_configured" />);
    for (const [status, label] of states) {
      rerender(<VerificationState status={status} />);
      expect(screen.getByText(label)).toBeInTheDocument();
    }
  });

  it("reserves an initial loading placeholder and keeps refresh feedback compact", () => {
    const { container, rerender } = render(<LoadingState label="Loading invoices" />);
    expect(screen.getAllByRole("status")).toHaveLength(1);
    expect(screen.getByRole("status")).toHaveTextContent("Loading invoices");
    const skeleton = container.querySelector(".loading-state-skeleton");
    expect(skeleton).toBeVisible();
    expect(skeleton).toHaveAttribute("aria-hidden", "true");

    rerender(<LoadingState label="Refreshing dashboard" variant="status" />);
    expect(screen.getAllByRole("status")).toHaveLength(1);
    expect(screen.getByRole("status")).toHaveTextContent("Refreshing dashboard");
    expect(container.querySelector(".loading-state-skeleton")).not.toBeInTheDocument();
  });

  it("exposes explicit loading, empty, error and confirmation semantics", () => {
    const confirm = vi.fn();
    const { rerender } = render(<LoadingState label="Loading invoices" />);
    expect(screen.getByRole("status")).toHaveTextContent("Loading invoices");
    rerender(<EmptyState title="No invoices" message="Upload an invoice to begin." />);
    expect(screen.getByRole("heading", { name: "No invoices" })).toBeInTheDocument();
    rerender(
      <ErrorState
        title="Could not load"
        message="Try again."
        code="DATABASE_UNAVAILABLE"
        requestId="request-safe-123"
        retryDisposition="Retry after connectivity is restored"
        actionLabel="Retry"
        onAction={() => undefined}
      />,
    );
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(screen.getByText("DATABASE_UNAVAILABLE")).toBeInTheDocument();
    expect(screen.getByText("request-safe-123")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("traps confirmation focus, handles Escape and restores the trigger", () => {
    const confirm = vi.fn();
    function Harness() {
      const [open, setOpen] = useState(false);
      return (
        <>
          <button type="button" onClick={() => setOpen(true)}>Open confirmation</button>
          {open ? (
            <ConfirmationState
              title="Delete invoice?"
              message="This removes local retained data."
              confirmLabel="Delete"
              onCancel={() => setOpen(false)}
              onConfirm={confirm}
            />
          ) : null}
        </>
      );
    }
    render(<Harness />);
    const trigger = screen.getByRole("button", { name: "Open confirmation" });
    trigger.focus();
    fireEvent.click(trigger);
    const cancel = screen.getByRole("button", { name: "Cancel" });
    const destructive = screen.getByRole("button", { name: "Delete" });
    expect(cancel).toHaveFocus();
    cancel.focus();
    fireEvent.keyDown(cancel, { key: "Tab", shiftKey: true });
    expect(destructive).toHaveFocus();
    fireEvent.click(destructive);
    expect(confirm).toHaveBeenCalledOnce();
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(screen.getByRole("button", { name: "Open confirmation" })).toHaveFocus();
  });
});
