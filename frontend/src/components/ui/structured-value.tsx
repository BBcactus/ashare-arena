export function StructuredValue({
  value,
  depth = 0,
}: {
  value: unknown;
  depth?: number;
}) {
  if (typeof value === "string") {
    try {
      const parsed = JSON.parse(value);
      if (parsed !== value)
        return <StructuredValue value={parsed} depth={depth} />;
    } catch {
      /* legacy plain text */
    }
  }
  if (value == null)
    return <span className="text-muted-foreground">未提供</span>;
  if (depth >= 6)
    return (
      <pre className="whitespace-pre-wrap [overflow-wrap:anywhere]">
        {JSON.stringify(value, null, 2)}
      </pre>
    );
  if (Array.isArray(value))
    return (
      <ul className="list-disc space-y-1 pl-4">
        {value.map((item, i) => (
          <li key={i}>
            <StructuredValue value={item} depth={depth + 1} />
          </li>
        ))}
      </ul>
    );
  if (typeof value === "object")
    return (
      <dl className="space-y-2 rounded-md border bg-muted/20 p-3">
        {Object.entries(value).map(([key, item]) => (
          <div key={key} className="min-w-0">
            <dt className="text-xs text-muted-foreground [overflow-wrap:anywhere]">
              {key}
            </dt>
            <dd className="mt-1">
              <StructuredValue value={item} depth={depth + 1} />
            </dd>
          </div>
        ))}
      </dl>
    );
  return (
    <span className="whitespace-pre-wrap [overflow-wrap:anywhere]">
      {String(value)}
    </span>
  );
}
