import React from "react";
import ReactDOM from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter } from "react-router-dom";
import App from "./App";
import { Toaster } from "./components/ui/sonner";
import { TooltipProvider } from "./components/ui/tooltip";
import "./index.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      refetchOnWindowFocus: false,
      // 进入页面（组件挂载）就拉最新：行情数据宁多一次请求也不要显示旧快照；
      // 同屏多个观察者仍由 5s staleTime 去重，轮询节奏照旧由各 hook 的 refetchInterval 控制。
      refetchOnMount: "always",
      // 默认 0 会让同一 queryKey 的第二个观察者（首页多张卡共用）在挂载时再拉一次；
      // 行情页的刷新节奏由各 hook 的 refetchInterval 决定，这里只去重复请求。
      staleTime: 5_000,
    },
  },
});

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <TooltipProvider delayDuration={200}>
          <App />
          <Toaster />
        </TooltipProvider>
      </BrowserRouter>
    </QueryClientProvider>
  </React.StrictMode>
);
