export function RemoteConflictState({ pending = false, onRecheck }: { pending?: boolean; onRecheck(): void }) {
  return (
    <section className="state-card state-warning" aria-labelledby="remote-conflict-title">
      <h2 id="remote-conflict-title">Remote conflict requires operator action</h2>
      <p>Correct the Google Sheets row first. Recheck performs a read-only lookup and never writes remote data.</p>
      <button disabled={pending} type="button" onClick={onRecheck}>
        {pending ? "Rechecking…" : "Recheck / Resolve conflict"}
      </button>
    </section>
  );
}
