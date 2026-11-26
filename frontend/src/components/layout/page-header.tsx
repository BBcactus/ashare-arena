import type { ReactNode } from "react";
import { ChevronLeft } from "lucide-react";
import { Link, useNavigate, type To } from "react-router-dom";

import { Button } from "@/components/ui/button";

export interface PageHeaderProps {
  title: ReactNode;
  actions?: ReactNode;
  back?: true | { to: To; label?: string };
  badges?: ReactNode;
  description?: ReactNode;
}

/** Shared page heading; card headings keep their own smaller typography. */
export function PageHeader({
  title,
  actions,
  back,
  badges,
  description,
}: PageHeaderProps) {
  const navigate = useNavigate();
  const backLabel = typeof back === "object" ? (back.label ?? "返回") : "返回";

  return (
    <header className="flex flex-wrap items-center justify-between gap-2 min-h-8">
      <div className="flex min-w-0 items-center gap-2">
        {back ? (
          typeof back === "object" ? (
            <Button
              asChild
              variant="ghost"
              size="icon"
              className="size-8 shrink-0"
              aria-label={backLabel}
            >
              <Link to={back.to}>
                <ChevronLeft className="size-4" />
              </Link>
            </Button>
          ) : (
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-8 shrink-0"
              aria-label={backLabel}
              onClick={() => navigate(-1)}
            >
              <ChevronLeft className="size-4" />
            </Button>
          )
        ) : null}
        <div className="min-w-0 break-words [overflow-wrap:anywhere]">
          <div className="flex flex-wrap items-center gap-1.5">
            <h1 className="text-base font-semibold">{title}</h1>
            {badges}
          </div>
          {description}
        </div>
      </div>
      {actions ? (
        <div className="flex flex-wrap items-center gap-2">{actions}</div>
      ) : null}
    </header>
  );
}
