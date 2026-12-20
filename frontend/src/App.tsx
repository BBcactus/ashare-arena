import { Suspense, lazy } from "react";
import { Navigate, Route, Routes } from "react-router";
import { AdminLayout } from "@/components/admin/admin-layout";
import { RequireAdmin } from "@/components/admin/require-admin";
import { RequireUser } from "@/components/auth/require-user";
import { AppLayout } from "@/components/layout/app-layout";
import { AdminAccountsPage } from "@/pages/admin/AdminAccountsPage";
import { AdminCapitalPage } from "@/pages/admin/AdminCapitalPage";
import { AdminAgentDetailPage, AdminAgentsPage } from "@/pages/admin/AdminAgentsPage";
import { AdminContextSessionPage } from "@/pages/admin/AdminContextSessionPage";
import { AdminAuditPage } from "@/pages/admin/AdminAuditPage";
import { AdminConfigPage } from "@/pages/admin/AdminConfigPage";
import { AdminDataHealthPage } from "@/pages/admin/AdminDataHealthPage";
import { AdminDatasourcesPage } from "@/pages/admin/AdminDatasourcesPage";
import { AdminEventsPage } from "@/pages/admin/AdminEventsPage";
import { AdminContestsPage } from "@/pages/admin/AdminContestsPage";
import { AdminAdminsPage } from "@/pages/admin/AdminAdminsPage";
import { AdminUsersPage } from "@/pages/admin/AdminUsersPage";
import { AdminDashboardPage } from "@/pages/admin/AdminDashboardPage";
import { AdminForbiddenPage } from "@/pages/admin/AdminForbiddenPage";
import { AdminLeaderboardPage } from "@/pages/admin/AdminLeaderboardPage";
import { AdminLoginPage } from "@/pages/admin/AdminLoginPage";
import { AdminChannelsPage } from "@/pages/admin/AdminChannelsPage";
import { AdminNotificationsPage } from "@/pages/admin/AdminNotificationsPage";
import { AdminRiskPage } from "@/pages/admin/AdminRiskPage";
import { AdminStrategyPage } from "@/pages/admin/AdminStrategyPage";
import { AdminAgentTasksPage } from "@/pages/admin/AdminAgentTasksPage";
import { AdminTasksPage } from "@/pages/admin/AdminTasksPage";
import { AuctionPage } from "@/pages/AuctionPage"
import { ContestDetailPage } from "@/pages/ContestDetailPage";
import { ArenaPage } from "@/pages/ArenaPage";
import { CandidatesPage } from "@/pages/CandidatesPage";
import { ChatPage } from "@/pages/ChatPage";
import { DragonTigerPage } from "@/pages/DragonTigerPage";
import { LimitUpPage } from "@/pages/LimitUpPage";
import { LoginPage } from "@/pages/LoginPage";
import { MarketPage } from "@/pages/MarketPage";
import { MarketIndexesPage } from "@/pages/MarketIndexesPage";
import { MarketIndexDetailPage } from "@/pages/MarketIndexDetailPage";
import { NewsPage } from "@/pages/NewsPage";
import { NotificationsPage } from "@/pages/NotificationsPage";
import { RecordsPage } from "@/pages/RecordsPage";
import { CalendarPage } from "@/pages/CalendarPage";
import { SectorsPage } from "@/pages/SectorsPage";
import { RelativeStrengthPage } from "@/pages/RelativeStrengthPage";
import { IndexDetailPage } from "@/pages/IndexDetailPage";
import { StockDetailPage } from "@/pages/StockDetailPage";
import { StocksPage } from "@/pages/StocksPage";
import { MePage } from "@/pages/MePage";
import { RolesPage } from "@/pages/RolesPage";
import { PlaybooksPage } from "@/pages/PlaybooksPage";
import { AgentsPage } from "@/pages/AgentsPage";
import { SubscriptionsPage } from "@/pages/SubscriptionsPage";
import { AgentDetailPage } from "@/pages/AgentDetailPage";
import { AgentMemoryTopicPage } from "@/pages/AgentMemoryTopicPage";
import { AccountsPage } from "@/pages/AccountsPage";
import { CapitalPage } from "@/pages/CapitalPage";
import { AccountDetailPage } from "@/pages/AccountDetailPage";
import { RejectionsPage } from "@/pages/RejectionsPage";
import { WatchlistPage } from "@/pages/WatchlistPage";
import { ConfigRequestsPage } from "@/pages/ConfigRequestsPage";

const AdminV2App = lazy(() =>
  import("@/admin-v2/App").then((module) => ({ default: module.AdminV2App })),
);

export default function App() {
  return (
    <Routes>
      <Route
        path="/admin-v2/*"
        element={
          <Suspense
            fallback={
              <div
                role="status"
                className="admin-v2-root flex min-h-screen items-center justify-center bg-background text-sm text-muted-foreground"
              >
                正在加载管理后台…
              </div>
            }
          >
            <AdminV2App />
          </Suspense>
        }
      />
      <Route path="/admin/login" element={<AdminLoginPage />} />
      <Route path="/admin" element={<RequireAdmin />}>
        <Route element={<AdminLayout />}>
          <Route index element={<AdminDashboardPage />} />
          <Route path="accounts" element={<AdminAccountsPage />} />
          <Route path="capital" element={<AdminCapitalPage />} />
          <Route path="contests" element={<AdminContestsPage />} />
          <Route path="leaderboard" element={<AdminLeaderboardPage />} />
          <Route path="users" element={<AdminUsersPage />} />
          <Route path="agents" element={<AdminAgentsPage />} />
          <Route path="agents/:agentId" element={<AdminAgentDetailPage />} />
          <Route
            path="agents/:agentId/memory/topic/:slug"
            element={<AgentMemoryTopicPage />}
          />
          <Route
            path="agents/:agentId/context/:sessionKey"
            element={<AdminContextSessionPage />}
          />
          <Route path="config" element={<AdminConfigPage />} />
          <Route path="risk" element={<AdminRiskPage />} />
          <Route path="datasources" element={<AdminDatasourcesPage />} />
          <Route path="data-health" element={<AdminDataHealthPage />} />
          <Route path="strategy" element={<AdminStrategyPage />} />
          <Route path="events" element={<AdminEventsPage />} />
          <Route path="channels" element={<AdminChannelsPage />} />
          <Route path="notifications" element={<AdminNotificationsPage />} />
          <Route path="tasks" element={<AdminTasksPage />} />
          <Route path="agent-tasks" element={<AdminAgentTasksPage />} />
          <Route path="audit" element={<AdminAuditPage />} />
          <Route path="admins" element={<AdminAdminsPage />} />
          <Route path="403" element={<AdminForbiddenPage />} />
          <Route path="*" element={<Navigate to="/admin" replace />} />
        </Route>
      </Route>
      <Route path="/login" element={<LoginPage />} />
      <Route element={<AppLayout />}>
        <Route path="/" element={<Navigate to="/chat" replace />} />
        <Route path="/market" element={<MarketPage />} />
        <Route path="/market/indexes" element={<MarketIndexesPage />} />
        <Route path="/market/indexes/:key" element={<MarketIndexDetailPage />} />
        <Route path="/market/stocks" element={<StocksPage />} />
        <Route path="/market/stock/:code" element={<StockDetailPage />} />
        <Route path="/market/index/:key" element={<IndexDetailPage />} />
        <Route path="/market/limit-up" element={<LimitUpPage />} />
        <Route path="/market/candidates" element={<CandidatesPage />} />
        <Route path="/market/dragon-tiger" element={<DragonTigerPage />} />
        <Route path="/market/sectors" element={<SectorsPage />} />
        <Route path="/market/relative-strength" element={<RelativeStrengthPage />} />
        <Route path="/market/auction" element={<AuctionPage />} />
        <Route path="/market/news" element={<NewsPage />} />
        <Route element={<RequireUser />}>
          <Route path="/chat" element={<ChatPage />} />
          <Route path="/watchlist" element={<WatchlistPage />} />
          <Route path="/arena" element={<ArenaPage />} />
          <Route path="/arena/:contestId" element={<ContestDetailPage />} />
          <Route path="/arena/:contestId/leaderboard" element={<ContestDetailPage leaderboardOnly />} />
          <Route path="/records" element={<RecordsPage />} />
          <Route path="/calendar" element={<CalendarPage />} />
          <Route path="/me" element={<MePage />} />
          <Route path="/notifications" element={<NotificationsPage />} />
          <Route path="/me/agents" element={<AgentsPage />} />
          <Route path="/me/roles" element={<RolesPage />} />
          <Route path="/me/playbooks" element={<PlaybooksPage />} />
          <Route path="/me/subscriptions" element={<SubscriptionsPage />} />
          <Route path="/me/config-requests" element={<ConfigRequestsPage />} />
          <Route path="/me/agents/:agentId" element={<AgentDetailPage />} />
          <Route
            path="/me/agents/:agentId/memory/topic/:slug"
            element={<AgentMemoryTopicPage />}
          />
          <Route path="/me/accounts" element={<AccountsPage />} />
          <Route path="/me/rejections" element={<RejectionsPage />} />
          <Route path="/capital" element={<CapitalPage />} />
          <Route path="/me/accounts/:accountId" element={<AccountDetailPage />} />
        </Route>
        <Route path="*" element={<Navigate to="/chat" replace />} />
      </Route>
    </Routes>
  );
}
