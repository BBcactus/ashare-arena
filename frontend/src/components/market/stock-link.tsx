import { Link } from "react-router-dom";
import { useQuote } from "@/lib/queries";
export function StockLink({
  code,
  name,
}: {
  code: string;
  name?: string | null;
}) {
  const quote = useQuote(name ? null : code);
  return (
    <Link
      to={`/market/stock/${code}`}
      className="inline-flex flex-wrap gap-x-1 font-medium hover:underline"
    >
      {code}
      <span>{name ?? quote.data?.fact?.name}</span>
    </Link>
  );
}
