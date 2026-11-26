// Read-only visual fixture: the production page, without the authentication layout.
import React from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AdminDashboardPage } from "../../src/pages/admin/AdminDashboardPage";
import "../../src/index.css";

const client = new QueryClient({ defaultOptions: { queries: { enabled: false, retry: false } } });
client.setQueryData(["admin", "health"], { ok: true });
client.setQueryData(["admin", "dashboard", "agents"], {
  items: [{ id: 1, name: "视觉检查 Agent", liveness: "online", status: "active", pending_events: 2, dead_events: 0 }],
  pagination: { total: 1 },
});
client.setQueryData(["admin", "dashboard", "cost"], { items: [], day: "fixture" });
client.setQueryData(["admin", "dashboard", "dead-letters"], { items: [], total: 0 });
client.setQueryData(["admin", "dashboard", "events"], { items: [] });
client.setQueryData(["admin", "dashboard", "tasks"], { items: [{ name: "示例任务", last: { state: "error", error: "仅用于布局检查" } }] });
createRoot(document.getElementById("root")!).render(
  <React.StrictMode><QueryClientProvider client={client}><MemoryRouter>
    <main className="p-4"><AdminDashboardPage /></main>
  </MemoryRouter></QueryClientProvider></React.StrictMode>,
);
