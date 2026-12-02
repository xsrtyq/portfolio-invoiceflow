import { useState } from "react";
import type { FormEvent } from "react";
import { Navigate, useLocation, useNavigate } from "react-router-dom";

import { ApiFailure } from "../api/client";
import { useSession } from "../auth/SessionProvider";
import { ErrorState, LoadingState } from "../components/states";

const allowedReturnPaths = new Set(["/", "/invoices", "/review", "/runs", "/integrations"]);
const invoiceWorkspacePath = /^\/(?:invoices|review)\/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const effectId = /^[0-9a-f]{64}$/;

function allowsRunReturn(path: string): boolean {
  if (!path.startsWith("/runs?")) return false;
  const query = new URLSearchParams(path.slice("/runs?".length));
  if (query.size !== 2 || !uuid.test(query.get("invoice") ?? "")) return false;
  return uuid.test(query.get("run") ?? "") || effectId.test(query.get("effect") ?? "");
}

export function safeReturnTo(value: string | null): string {
  if (!value || value.startsWith("//") || value.includes("\\") || /[\u0000-\u001f]/.test(value)) return "/";
  try {
    const decoded = decodeURIComponent(value);
    if (decoded.includes("\\") || /[\u0000-\u001f]/.test(decoded)) return "/";
    return allowedReturnPaths.has(decoded) || invoiceWorkspacePath.test(decoded) || allowsRunReturn(decoded)
      ? decoded
      : "/";
  } catch {
    return "/";
  }
}

export function LoginPage() {
  const { login, status } = useSession();
  const location = useLocation();
  const navigate = useNavigate();
  const [identifier, setIdentifier] = useState("");
  const [password, setPassword] = useState("");
  const [pending, setPending] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);

  if (status === "authenticated") {
    return <Navigate replace to={safeReturnTo(new URLSearchParams(location.search).get("returnTo"))} />;
  }
  if (status === "checking") {
    return <main className="login-page"><LoadingState label="Checking session" /></main>;
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    setFailure(null);
    setPending(true);
    try {
      await login({ operator_identifier: identifier, password });
      navigate(safeReturnTo(new URLSearchParams(location.search).get("returnTo")), { replace: true });
    } catch (error) {
      setFailure(error instanceof ApiFailure ? error.message : "Sign in could not be completed. Try again.");
    } finally {
      setPending(false);
    }
  }

  return (
    <main className="login-page" aria-labelledby="login-title">
      <section className="panel login-panel">
        <p className="eyebrow">InvoiceFlow</p>
        <h1 id="login-title">Sign in</h1>
        <p>Use the local operator account configured for this environment.</p>
        {failure ? <ErrorState title="Sign in failed" message={failure} /> : null}
        <form onSubmit={(event) => void submit(event)}>
          <label>
            Operator identifier
            <input autoComplete="username" required value={identifier} onChange={(event) => setIdentifier(event.target.value)} />
          </label>
          <label>
            Password
            <input autoComplete="current-password" required type="password" value={password} onChange={(event) => setPassword(event.target.value)} />
          </label>
          <button disabled={pending} type="submit">{pending ? "Signing in…" : "Sign in"}</button>
        </form>
      </section>
    </main>
  );
}
