export function Message({
  children,
  good = false,
}: {
  children: React.ReactNode;
  good?: boolean;
}) {
  return (
    <div
      className={`message ${good ? "good" : ""}`}
      role={good ? "status" : "alert"}
    >
      {children}
    </div>
  );
}
