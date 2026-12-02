import { useSession } from "../auth/SessionProvider";
import { CsvPanel } from "../components/CsvPanel";
import { SheetsPanel } from "../components/SheetsPanel";

export function IntegrationsPage() {
  const { session, status, currentAuthenticationGeneration } = useSession();
  if (status !== "authenticated" || !session) return null;
  return (
    <section className="space-y-4" aria-labelledby="integrations-heading"
      key={`${session.operator.operator_id}:${currentAuthenticationGeneration()}`}>
      <h1 id="integrations-heading" className="text-2xl font-bold">Integrations</h1>
      <div className="grid items-start gap-4 lg:grid-cols-2">
        <SheetsPanel />
        <CsvPanel />
      </div>
    </section>
  );
}
