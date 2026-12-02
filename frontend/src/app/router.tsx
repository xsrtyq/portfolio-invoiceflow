import { Navigate, Outlet, createBrowserRouter, useLocation, useNavigate } from "react-router-dom";
import type { RouteObject } from "react-router-dom";

import { useSession } from "../auth/SessionProvider";
import { ErrorState, LoadingState } from "../components/states";
import { AutomationRunsPage } from "../pages/AutomationRunsPage";
import { LoginPage } from "../pages/LoginPage";
import { DashboardPage } from "../pages/DashboardPage";
import { InvoiceDetailPage } from "../pages/InvoiceDetailPage";
import { IntegrationsPage } from "../pages/IntegrationsPage";
import { InvoicesPage } from "../pages/InvoicesPage";
import { ReviewQueuePage } from "../pages/ReviewQueuePage";
import { ReviewRecoveryProvider, ReviewWorkspacePage } from "../pages/ReviewWorkspacePage";
import { AppShell } from "./AppShell";
import { UploadProvider, useInvoiceUpload } from "../upload/UploadProvider";
import { UploadInvoice } from "../components/UploadInvoice";

function InvoiceWorkspace() {
  const { receipt } = useInvoiceUpload();
  const navigate = useNavigate();
  return (
    <>
      <InvoicesPage latestUploadId={receipt?.invoice_id} onSelectInvoice={(invoiceId) => void navigate(`/invoices/${encodeURIComponent(invoiceId)}`)} />
      <UploadInvoice embedded />
    </>
  );
}

export function ProtectedShell() {
  const { refresh, status } = useSession();
  const location = useLocation();
  if (status === "checking") return <main className="page"><LoadingState label="Checking session" /></main>;
  if (status === "unavailable") {
    return (
      <main className="page">
        <ErrorState title="Session status unavailable" message="The server did not confirm whether this session is active." />
        <button type="button" onClick={() => void refresh()}>Try again</button>
      </main>
    );
  }
  if (status === "anonymous") {
    const returnTo = encodeURIComponent(`${location.pathname}${location.search}`);
    return <Navigate replace to={`/login?returnTo=${returnTo}`} />;
  }
  return <AppShell />;
}

export const appRoutes: RouteObject[] = [{
  element: <UploadProvider><ReviewRecoveryProvider><Outlet /></ReviewRecoveryProvider></UploadProvider>,
  children: [
  { path: "/login", element: <LoginPage /> },
  {
    path: "/",
    element: <ProtectedShell />,
    children: [
      { index: true, element: <DashboardPage /> },
      { path: "invoices", element: <InvoiceWorkspace /> },
      { path: "invoices/:invoiceId", element: <InvoiceDetailPage /> },
      { path: "review", element: <ReviewQueuePage /> },
      { path: "review/:invoiceId", element: <ReviewWorkspacePage /> },
      { path: "runs", element: <AutomationRunsPage /> },
      { path: "integrations", element: <IntegrationsPage /> },
    ],
  },
  { path: "*", element: <Navigate replace to="/" /> },
  ],
}];

export const router = createBrowserRouter(appRoutes);
