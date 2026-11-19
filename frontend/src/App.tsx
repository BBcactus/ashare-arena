import { useState } from "react";
import { Routes, Route, NavLink, Navigate } from "react-router-dom";
import {
  LayoutDashboard,
  LineChart,
  Bot,
  Bell,
  Menu,
  X,
  Wallet,
} from "lucide-react";
import { cn } from "@/lib/utils";

const NAV = [
  { to: "/dashboard", label: "总览", icon: LayoutDashboard },
  { to: "/market", label: "行情", icon: LineChart },
  { to: "/portfolio", label: "模拟盘", icon: Wallet },
  { to: "/agent", label: "Agent", icon: Bot },
  { to: "/subscribe", label: "订阅", icon: Bell },
];

function Placeholder({ title }: { title: string }) {
  return (
    <div className="p-6">
      <h1 className="text-2xl font-semibold tracking-tight">{title}</h1>
      <p className="mt-2 text-sm text-muted-foreground">
        骨架已就位，具体模块待填充。
      </p>
    </div>
  );
}

export default function App() {
  const [open, setOpen] = useState(false);

  return (
    <div className="flex min-h-full">
      {/* 侧边栏 */}
      <aside
        className={cn(
          "fixed inset-y-0 left-0 z-40 flex w-60 flex-col border-r bg-card transition-transform lg:static lg:translate-x-0",
          open ? "translate-x-0" : "-translate-x-full"
        )}
      >
        <div className="flex h-14 items-center gap-2 border-b px-4">
          <span className="text-lg font-bold tracking-tight">ashare-arena</span>
        </div>
        <nav className="flex-1 space-y-1 p-2">
          {NAV.map(({ to, label, icon: Icon }) => (
            <NavLink
              key={to}
              to={to}
              onClick={() => setOpen(false)}
              className={({ isActive }) =>
                cn(
                  "flex items-center gap-3 rounded-md px-3 py-2 text-sm font-medium transition-colors",
                  isActive
                    ? "bg-primary/10 text-primary"
                    : "text-muted-foreground hover:bg-muted hover:text-foreground"
                )
              }
            >
              <Icon className="h-4 w-4" />
              {label}
            </NavLink>
          ))}
        </nav>
      </aside>

      {/* 遮罩（移动端） */}
      {open && (
        <div
          className="fixed inset-0 z-30 bg-black/40 lg:hidden"
          onClick={() => setOpen(false)}
        />
      )}

      {/* 主内容 */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex h-14 items-center gap-3 border-b px-4">
          <button
            className="rounded-md p-1.5 text-muted-foreground hover:bg-muted lg:hidden"
            onClick={() => setOpen(true)}
          >
            <Menu className="h-5 w-5" />
          </button>
          <span className="text-sm text-muted-foreground">
            A股竞技场 · AI Agent 主动操作与自主订阅分析
          </span>
        </header>

        <main className="flex-1 overflow-auto">
          <Routes>
            <Route path="/" element={<Navigate to="/dashboard" replace />} />
            <Route path="/dashboard" element={<Placeholder title="总览" />} />
            <Route path="/market" element={<Placeholder title="行情" />} />
            <Route path="/portfolio" element={<Placeholder title="模拟盘" />} />
            <Route path="/agent" element={<Placeholder title="Agent" />} />
            <Route path="/subscribe" element={<Placeholder title="订阅" />} />
          </Routes>
        </main>
      </div>
    </div>
  );
}
