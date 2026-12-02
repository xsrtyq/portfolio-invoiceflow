import { useState } from "react";
import { NavLink, Outlet } from "react-router-dom";

import { useSession } from "../auth/SessionProvider";
import { ErrorState } from "../components/states";

export const primaryDestinations = [
  { path: "/", label: "Dashboard", end: true },
  { path: "/invoices", label: "Invoices" },
  { path: "/review", label: "Review Queue" },
  { path: "/runs", label: "Automation Runs" },
  { path: "/integrations", label: "Integrations" },
] as const;

export function AppShell() {
  const { logout, session } = useSession();
  const [logoutError, setLogoutError] = useState(false);

  async function signOut() {
    setLogoutError(false);
    try {
      await logout();
    } catch {
      setLogoutError(true);
    }
  }

  return (
    <div className="app-shell">
      <header className="app-header">
        <div>
          <p className="eyebrow">InvoiceFlow Portfolio Edition</p>
          <span className="operator">{session?.operator.display_name}</span>
        </div>
        <button type="button" onClick={() => void signOut()}>Sign out</button>
      </header>
      <nav aria-label="Primary navigation" className="navigation">
        {primaryDestinations.map((item) => (
          <NavLink key={item.path} to={item.path} end={"end" in item ? item.end : undefined}>
            {item.label}
          </NavLink>
        ))}
      </nav>
      <main className="page" id="main-content">
        {logoutError ? (
          <ErrorState
            title="Sign out was not confirmed"
            message="The session remains active in this view. Check connectivity and try again."
          />
        ) : null}
        <Outlet />
      </main>
    </div>
  );
}
