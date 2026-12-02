import { createContext, useContext, useEffect, useRef, useState } from "react";
import type { PropsWithChildren } from "react";

import { createUploadAttempt } from "../api/upload";
import type { UploadFailure } from "../api/upload";
import type { UploadAccepted } from "../api/generated";
import { useSession } from "../auth/SessionProvider";

type Phase = "idle" | "sending" | "unknown" | "retryable" | "rejected" | "reauthenticate" | "accepted";
type UploadContextValue = {
  file: File | null;
  phase: Phase;
  validation: string | null;
  receipt: UploadAccepted | null;
  failure: UploadFailure | null;
  requestKey: string | null;
  retryAt: number;
  wrongOperator: boolean;
  selectFiles(files: FileList | readonly File[]): void;
  submit(): Promise<void>;
  reset(): void;
};

const UploadContext = createContext<UploadContextValue | null>(null);
const supported = new Set(["application/pdf", "image/jpeg", "image/png"]);
const editable = new Set<Phase>(["idle", "rejected", "accepted"]);

/** Above the login route: reauthentication/navigation never creates a new command. */
export function UploadProvider({ children }: PropsWithChildren) {
  const { session, status, requireAuthentication, currentAuthenticationGeneration } = useSession();
  const [file, setFile] = useState<File | null>(null);
  const [phase, setPhase] = useState<Phase>("idle");
  const [validation, setValidation] = useState<string | null>(null);
  const [receipt, setReceipt] = useState<UploadAccepted | null>(null);
  const [failure, setFailure] = useState<UploadFailure | null>(null);
  const [retryAt, setRetryAt] = useState(0);
  const attempt = useRef<ReturnType<typeof createUploadAttempt> | null>(null);
  const draftOwner = useRef<string | null>(null);
  const submitting = useRef(false);
  const phaseRef = useRef<Phase>("idle");
  const operatorId = session?.operator.operator_id;
  const wrongOperator = Boolean(draftOwner.current && operatorId && draftOwner.current !== operatorId);

  function transition(next: Phase) {
    phaseRef.current = next;
    setPhase(next);
  }

  useEffect(() => {
    if (editable.has(phase)) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [phase]);

  function reset() {
    if (submitting.current || !editable.has(phaseRef.current) || wrongOperator) return;
    attempt.current = null;
    draftOwner.current = null;
    setFile(null);
    setReceipt(null);
    setFailure(null);
    setValidation(null);
    setRetryAt(0);
    transition("idle");
  }

  function selectFiles(files: FileList | readonly File[]) {
    if (submitting.current || !editable.has(phaseRef.current) || wrongOperator) return;
    reset();
    if (files.length === 0) return;
    if (files.length !== 1) { setValidation("Choose exactly one invoice document."); return; }
    const selected = files[0];
    if (!supported.has(selected.type)) { setValidation("Choose a PDF, JPEG or PNG document."); return; }
    if (selected.size === 0 || selected.size > 5 * 1024 * 1024) {
      setValidation("Choose a non-empty document no larger than 5 MiB."); return;
    }
    draftOwner.current = operatorId ?? null;
    setFile(selected);
  }

  async function submit() {
    if (submitting.current || !file || !session || status !== "authenticated" || wrongOperator ||
        phaseRef.current === "accepted" || phaseRef.current === "rejected" || Date.now() < retryAt) return;
    submitting.current = true;
    const requestGeneration = currentAuthenticationGeneration();
    attempt.current ??= createUploadAttempt(file, session.operator.operator_id);
    transition("sending");
    setFailure(null);
    setValidation(null);
    try {
      const result = await attempt.current.execute(session.csrf_token);
      transition(result.kind);
      if (result.kind === "accepted") setReceipt(result.receipt);
      else {
        setFailure(result.failure);
        setRetryAt(result.retryAt ?? 0);
        if (result.kind === "reauthenticate") requireAuthentication(requestGeneration);
      }
    } finally {
      submitting.current = false;
    }
  }

  return <UploadContext.Provider value={{
    file: wrongOperator ? null : file, phase, validation: wrongOperator ? null : validation,
    receipt: wrongOperator ? null : receipt, failure: wrongOperator ? null : failure,
    requestKey: wrongOperator ? null : attempt.current?.key ?? null,
    retryAt, wrongOperator, selectFiles, submit, reset,
  }}>{children}</UploadContext.Provider>;
}

export function useInvoiceUpload() {
  const value = useContext(UploadContext);
  if (!value) throw new Error("useInvoiceUpload must be used inside UploadProvider");
  return value;
}
