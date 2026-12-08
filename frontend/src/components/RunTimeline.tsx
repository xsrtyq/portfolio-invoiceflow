import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";

import { ApiFailure } from "../api/client";
import { ApiError } from "../api/generated";
import type { Attempt, AutomationRun, CancelablePromise, ExternalEffect } from "../api/generated";
import { useSession } from "../auth/SessionProvider";

const pollDelays = [2, 4, 8, 16, 30, 30, 30, 30, 30, 30, 30];
export const operationLabel = (value: string) => value.replaceAll("_", " ");
const safeDiagnostic = (value: unknown) =>
  typeof value === "string" && /^[a-zA-Z0-9_-]{1,100}$/.test(value) ? value : undefined;

export function operationDiagnostics(error: unknown) {
  const envelope = error instanceof ApiError ? error.body : error instanceof ApiFailure ? error.envelope : null;
  return {
    code: safeDiagnostic(envelope?.code),
    requestId: safeDiagnostic(envelope?.request_id),
    retryDisposition: safeDiagnostic(envelope?.retry?.disposition),
  };
}

export function abortableOperation<T>(request: CancelablePromise<T>, signal: AbortSignal): PromiseLike<T> {
  const cancel = () => request.cancel();
  if (signal.aborted) cancel();
  else signal.addEventListener("abort", cancel, { once: true });
  return request.finally(() => signal.removeEventListener("abort", cancel));
}

export function useOperationResource<T>(
  read: (signal: AbortSignal) => PromiseLike<T>,
  isActive?: (value: T) => boolean,
) {
  const { currentAuthenticationGeneration, requireAuthentication } = useSession();
  const [version, setVersion] = useState(0);
  const [value, setValue] = useState<T>();
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);

  function refresh() {
    setLoading(true);
    setVersion((previous) => previous + 1);
  }

  useEffect(() => {
    const controller = new AbortController();
    const generation = currentAuthenticationGeneration();
    const isCurrent = () => !controller.signal.aborted && generation === currentAuthenticationGeneration();
    let round = 0;
    let timer: number | undefined;
    let inFlight = false;
    let active = false;
    let started = false;

    function schedule() {
      if (!isCurrent() || !active || inFlight || document.hidden || timer !== undefined || round >= pollDelays.length) return;
      timer = window.setTimeout(() => {
        timer = undefined;
        if (document.hidden || !isCurrent()) return;
        round += 1;
        void load();
      }, pollDelays[round] * 1000);
    }

    async function load() {
      started = true;
      inFlight = true;
      try {
        const response = await read(controller.signal);
        if (!isCurrent()) return;
        setValue(response);
        setError(null);
        active = isActive?.(response) ?? false;
      } catch (failure) {
        if (!isCurrent()) return;
        if ((failure instanceof ApiError || failure instanceof ApiFailure) && failure.status === 401) {
          requireAuthentication(generation);
          active = false;
        } else {
          setError(failure);
        }
      } finally {
        inFlight = false;
        if (isCurrent()) {
          setLoading(false);
          schedule();
        }
      }
    }

    function visibilityChanged() {
      if (document.hidden) {
        window.clearTimeout(timer);
        timer = undefined;
      } else if (!started && isCurrent()) {
        void load();
      } else {
        schedule();
      }
    }

    document.addEventListener("visibilitychange", visibilityChanged);
    visibilityChanged();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", visibilityChanged);
    };
  }, [read, isActive, version, currentAuthenticationGeneration, requireAuthentication]);

  return { value, error, loading, refresh };
}

type PendingOperation = {
  key: string;
  label: string;
  request: (key: string, csrfToken: string) => PromiseLike<unknown>;
  busy: boolean;
  unknown: boolean;
  error: unknown;
};

type CommandSuccess = { identity: string; generation: number; result: unknown };

// Only unresolved attempts leave their route. The map never stores CSRF tokens.
const pendingOperations = new Map<string, PendingOperation>();
const commandListeners = new Set<() => void>();
const successListeners = new Set<(success: CommandSuccess) => void>();
const maximumPendingOperations = 32;
let commandVersion = 0;

function subscribeCommands(listener: () => void) {
  commandListeners.add(listener);
  return () => { commandListeners.delete(listener); };
}

function getCommandVersion() { return commandVersion; }

function publishCommands(success?: CommandSuccess) {
  if (success) successListeners.forEach((receive) => receive(success));
  commandVersion += 1;
  commandListeners.forEach((listener) => listener());
}

export function useOperationCommand<T>(
  scope: string,
  onSuccess: (result: T) => void,
  refresh?: () => void,
  { shareSuccess = false }: { shareSuccess?: boolean } = {},
) {
  const { status, session, currentAuthenticationGeneration, requireAuthentication, refresh: refreshSession } = useSession();
  const version = useSyncExternalStore(subscribeCommands, getCommandVersion);
  const identity = JSON.stringify([session?.operator.operator_id, scope]);
  const generation = currentAuthenticationGeneration();
  const operation = session ? pendingOperations.get(identity) : undefined;
  const [error, setError] = useState<unknown>(null);
  const mounted = useRef(false);
  const callbacks = useRef({ onSuccess, refresh });
  const confirmation = useRef<CommandSuccess | undefined>(undefined);
  useLayoutEffect(() => { callbacks.current = { onSuccess, refresh }; }, [onSuccess, refresh]);
  useLayoutEffect(() => {
    if (!shareSuccess || status !== "authenticated") return;
    function receive(success: CommandSuccess) {
      if (success.identity === identity && success.generation === generation) confirmation.current = success;
    }
    successListeners.add(receive);
    return () => { successListeners.delete(receive); };
  }, [shareSuccess, status, identity, generation]);
  // Consume before paint so the old invoice stays blocked until its refresh completes.
  useLayoutEffect(() => {
    const success = confirmation.current;
    confirmation.current = undefined;
    if (success?.identity === identity && status === "authenticated"
        && success.generation === currentAuthenticationGeneration()) {
      callbacks.current.onSuccess(success.result as T);
    }
  }, [version, identity, status, currentAuthenticationGeneration]);

  const busy = operation?.busy ?? false;
  const unknown = operation?.unknown ?? false;
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useEffect(() => {
    if (unknown && !busy) callbacks.current.refresh?.();
  }, [unknown, busy]);

  async function send(original: PendingOperation) {
    if (!session || original.busy || pendingOperations.get(identity) !== original) return;
    const generation = currentAuthenticationGeneration();
    const stillCurrent = () => mounted.current && generation === currentAuthenticationGeneration();
    original.busy = true;
    original.error = null;
    setError(null);
    publishCommands();
    let result: unknown;
    let success: CommandSuccess | undefined;
    try {
      result = await original.request(original.key, session.csrf_token);
      pendingOperations.delete(identity);
      if (shareSuccess && generation === currentAuthenticationGeneration()) success = { identity, generation, result };
    } catch (failure) {
      const status = failure instanceof ApiError || failure instanceof ApiFailure ? failure.status : null;
      const csrfRejected = original.unknown && status === 403 && operationDiagnostics(failure).code === "CSRF_INVALID";
      // An authentication rejection before receipt lookup leaves the earlier write unresolved.
      if (status === null || status >= 500 || (status === 401 && original.unknown) || csrfRejected) {
        original.unknown = true;
        original.error = failure;
      } else {
        pendingOperations.delete(identity);
        if (stillCurrent()) {
          setError(failure);
          if (status === 409 || status === 412) callbacks.current.refresh?.();
        }
      }
      if (status === 401 && stillCurrent()) requireAuthentication(generation);
      if (csrfRejected && stillCurrent()) void refreshSession();
      return;
    } finally {
      original.busy = false;
      publishCommands(success);
    }
    if (!shareSuccess && stillCurrent()) callbacks.current.onSuccess(result as T);
  }

  return {
    busy, unknown, error: operation?.error ?? error,
    pendingLabel: operation?.label,
    clearError: () => setError(null),
    replay: () => { if (operation?.unknown) void send(operation); },
    execute: (label: string, request: (key: string, csrfToken: string) => PromiseLike<T>) => {
      if (!session || pendingOperations.has(identity)) return;
      if (pendingOperations.size >= maximumPendingOperations) {
        setError(new Error("Pending operation capacity reached."));
        return;
      }
      const pending = { key: crypto.randomUUID(), label, request, busy: false, unknown: false, error: null };
      pendingOperations.set(identity, pending);
      void send(pending);
    },
  };
}


export function isActiveRun(run: AutomationRun) {
  return run.state === "pending" || run.state === "claimed" || run.state === "retry_wait";
}

export function hasRemoteRisk(state: string) {
  return state === "claimed" || state === "ambiguous" || state === "reconciling" || state === "conflict";
}

export function isActiveEffect(effect: ExternalEffect) {
  return ["intended", "claimed", "retry_wait", "reconciling"].includes(effect.state);
}

export function OperationTime({ value }: { value?: string | null }) {
  return value ? <time dateTime={value}>{new Date(value).toLocaleString()}</time> : <>—</>;
}

function AttemptTimeline({ attempts, resourceActive }: { attempts: Attempt[]; resourceActive: boolean }) {
  if (!attempts.length) return <p>No attempts have been recorded.</p>;
  const latest = Math.max(...attempts.map((attempt) => attempt.attempt_no));
  return (
    <ol aria-label="Attempt history" className="space-y-3">
      {attempts.map((attempt) => {
        const historical = !resourceActive || attempt.attempt_no !== latest || Boolean(attempt.ended_at)
          || ["stale", "obsolete", "cancelled"].includes(attempt.state);
        return (
          <li className="state-card" key={attempt.attempt_id}>
            <h3 className="font-semibold">Attempt {attempt.attempt_no} · {historical ? "History" : "Active"}</h3>
            <dl className="safe-diagnostics">
              <div><dt>State</dt><dd>{operationLabel(attempt.state)}</dd></div>
              <div><dt>Started</dt><dd><OperationTime value={attempt.started_at} /></dd></div>
              <div><dt>Ended</dt><dd><OperationTime value={attempt.ended_at} /></dd></div>
              <div><dt>Disposition</dt><dd>{operationLabel(attempt.retry_disposition)}</dd></div>
              {attempt.failure_category && <div><dt>Failure</dt><dd>{attempt.failure_category}</dd></div>}
              {attempt.recovery_event && <div><dt>Recovery</dt><dd>{attempt.recovery_event}</dd></div>}
            </dl>
          </li>
        );
      })}
    </ol>
  );
}

type TimelineResource = { kind: "processing"; run: AutomationRun } | { kind: "external_effect"; effect: ExternalEffect };

export function RunTimeline({ resource }: { resource: TimelineResource }) {
  if (resource.kind === "processing") {
    const { run } = resource;
    return (
      <section aria-labelledby="processing-details">
        <h2 id="processing-details" className="font-semibold">Processing run details</h2>
        <dl className="safe-diagnostics">
          <div><dt>Run ID</dt><dd>{run.run_id}</dd></div>
          <div><dt>Invoice ID</dt><dd>{run.invoice_id}</dd></div>
          <div><dt>State</dt><dd>{operationLabel(run.state)}</dd></div>
          <div><dt>Created</dt><dd><OperationTime value={run.created_at} /></dd></div>
          <div><dt>Ended</dt><dd><OperationTime value={run.ended_at} /></dd></div>
        </dl>
        <AttemptTimeline attempts={run.attempts} resourceActive={isActiveRun(run)} />
      </section>
    );
  }
  const { effect } = resource;
  const oldRemoteRisk = effect.configuration_status !== "current_enabled" && hasRemoteRisk(effect.state);
  return (
    <section aria-labelledby="sheets-effect-details">
      <h2 id="sheets-effect-details" className="font-semibold">Sheets effect details</h2>
      <dl className="safe-diagnostics">
        <div><dt>Effect ID</dt><dd>{effect.effect_id}</dd></div>
        <div><dt>Invoice ID</dt><dd>{effect.invoice_id}</dd></div>
        <div><dt>State</dt><dd>{operationLabel(effect.state)}</dd></div>
        <div><dt>Version</dt><dd>{effect.configuration_version} ({operationLabel(effect.configuration_status)})</dd></div>
        <div><dt>Mapping</dt><dd>Version {effect.mapping_version}</dd></div>
        {effect.last_failure_category && <div><dt>Failure</dt><dd>{effect.last_failure_category}</dd></div>}
      </dl>
      {oldRemoteRisk && <p className="state-card state-warning">This older configuration can still have a remote write in progress or an unresolved Sheets outcome.</p>}
      {effect.state === "ambiguous" && <p>The Sheets outcome is unknown. A read-only lookup can confirm a matching row, find a conflict, or leave the outcome unknown.</p>}
      {effect.state === "conflict" && <p>Correct the remote row before rechecking. A mismatch, missing row, or unknown result keeps the conflict open.</p>}
      {effect.state === "reconciling" && <p>Read-only recovery is in progress{effect.active_reconciliation_intent === "conflict_recheck" ? " for the conflict" : ""}.</p>}
      <AttemptTimeline attempts={effect.attempts} resourceActive={isActiveEffect(effect)} />
    </section>
  );
}
