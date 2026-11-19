import { Navigate, Route, Routes } from "react-router-dom";
import { AppLayout } from "@/components/layout/app-layout";
import { ArenaPage } from "@/pages/ArenaPage";
import { ChatPage } from "@/pages/ChatPage";
import { MarketPage } from "@/pages/MarketPage";
import { MePage } from "@/pages/MePage";
import { WatchlistPage } from "@/pages/WatchlistPage";

export default function App() {
  return (
    <Routes>
      <Route element={<AppLayout />}>
        <Route path="/" element={<Navigate to="/chat" replace />} />
        <Route path="/chat" element={<ChatPage />} />
        <Route path="/market" element={<MarketPage />} />
        <Route path="/watchlist" element={<WatchlistPage />} />
        <Route path="/arena" element={<ArenaPage />} />
        <Route path="/me" element={<MePage />} />
        <Route path="*" element={<Navigate to="/chat" replace />} />
      </Route>
    </Routes>
  );
}
