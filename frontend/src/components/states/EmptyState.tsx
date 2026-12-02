export function EmptyState({ title, message }: { title: string; message: string }) {
  return (
    <section className="state-card">
      <h2>{title}</h2>
      <p>{message}</p>
    </section>
  );
}
