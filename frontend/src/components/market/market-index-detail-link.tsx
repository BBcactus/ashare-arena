import { Link } from "react-router-dom";
import type { ReactNode } from "react";

interface MarketIndexDetailLinkProps {
  itemKey: string;
  name: string;
  className: string;
  children: ReactNode;
}

export function MarketIndexDetailLink({ itemKey, name, className, children }: MarketIndexDetailLinkProps) {
  return (
    <Link to={`/market/indexes/${itemKey}`} className={className} aria-label={`${name}详情`}>
      {children}
    </Link>
  );
}
