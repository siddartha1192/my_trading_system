import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Navigate, Route, Routes } from "react-router";

import { api, ApiError } from "./api";
import { BacktestReport } from "./pages/BacktestReport";
import { Backtests } from "./pages/Backtests";
import { AutoRunPage, AutoRuns } from "./pages/AutoRuns";
import { AutoRunStart } from "./pages/AutoRunStart";
import { ZerodhaReturn } from "./pages/Brokers";
import { Builder } from "./pages/Builder";
import { CopilotProvider } from "./pages/Copilot";
import { CopilotSettings } from "./pages/CopilotSettings";
import { FyersReturn } from "./pages/FyersReturn";
import { Instruments } from "./pages/Instruments";
import { AiSettings, Lab } from "./pages/Lab";
import { LabLivePage } from "./pages/LabLive";
import { LabRun } from "./pages/LabRun";
import { LabStrategy } from "./pages/LabStrategy";
import { LabTrade, TradeOfRun } from "./pages/LabTrade";
import { Login } from "./pages/Login";
import { MarketData } from "./pages/MarketData";
import { Overview } from "./pages/Overview";
import { Accounts } from "./pages/Accounts";
import { OpenInterest } from "./pages/OpenInterest";
import { OrderHistory } from "./pages/OrderHistory";
import { OrderTicket } from "./pages/OrderTicket";
import { PastResults } from "./pages/PastResults";
import { Risk } from "./pages/Risk";
import { RiskDay } from "./pages/RiskDay";
import { ScanEditor } from "./pages/ScanEditor";
import { Scanner } from "./pages/Scanner";
import { SignalEditor } from "./pages/SignalEditor";
import { SignalPage, Signals } from "./pages/Signals";
import { Simulator } from "./pages/Simulator";
import { StrategyEditor } from "./pages/StrategyEditor";
import { Trading } from "./pages/Trading";
import { Shell } from "./Shell";
import { Loading } from "./ui";

export function App() {
  const queryClient = useQueryClient();
  const me = useQuery({ queryKey: ["me"], queryFn: api.me, staleTime: Infinity });
  const logout = useMutation({
    mutationFn: api.logout,
    onSuccess: () => {
      queryClient.clear();
      window.location.assign("/");
    },
  });

  if (me.isPending) {
    return (
      <div className="page">
        <Loading />
      </div>
    );
  }
  if (me.isError) {
    if (me.error instanceof ApiError && me.error.status === 401) return <Login />;
    return (
      <div className="page">
        <p className="notice bad">Cannot reach the server. {me.error.message}</p>
        <button onClick={() => void me.refetch()}>Try again</button>
      </div>
    );
  }
  return (
    <CopilotProvider>
      <Shell
        email={me.data.email}
        onSignOut={() => logout.mutate()}
        isLeaving={logout.isPending}
      >
        {logout.isError && <p className="notice bad">Sign out failed. {logout.error.message}</p>}
        <Routes>
          <Route path="/" element={<Overview />} />
          <Route path="/trading" element={<Trading />} />
          <Route path="/trading/new" element={<OrderTicket />} />
          <Route path="/trading/orders" element={<OrderHistory />} />
          <Route path="/trading/accounts" element={<Accounts />} />
          <Route path="/risk" element={<Risk />} />
          <Route path="/risk/days" element={<RiskDay />} />
          <Route path="/risk/history" element={<PastResults />} />
          <Route path="/signals" element={<Signals />} />
          <Route path="/signals/new" element={<SignalEditor key="new" />} />
          <Route path="/signals/:id" element={<SignalPage />} />
          <Route path="/signals/:id/edit" element={<SignalEditor />} />
          <Route path="/trading/strategies" element={<AutoRuns />} />
          <Route path="/trading/strategies/:id" element={<AutoRunPage />} />
          <Route path="/backtests/:id/start" element={<AutoRunStart />} />
          <Route path="/backtests" element={<Backtests />} />
          <Route path="/backtests/runs/:id" element={<BacktestReport />} />
          <Route path="/backtests/:id" element={<StrategyEditor />} />
          <Route path="/open-interest" element={<OpenInterest />} />
          <Route path="/builder" element={<Builder />} />
          <Route path="/simulator" element={<Simulator />} />
          <Route path="/scanner" element={<Scanner />} />
          <Route path="/scanner/:id" element={<ScanEditor />} />
          <Route path="/market-data" element={<MarketData />} />
          <Route path="/fyers" element={<FyersReturn />} />
          <Route path="/zerodha" element={<ZerodhaReturn />} />
          <Route path="/lab" element={<Lab />} />
          <Route path="/lab/ai" element={<AiSettings />} />
          <Route path="/lab/:id" element={<LabStrategy />} />
          <Route path="/lab/runs/:id" element={<LabRun />} />
          <Route path="/lab/:id/trade" element={<LabTrade />} />
          <Route path="/lab/runs/:id/live" element={<TradeOfRun />} />
          <Route path="/lab/live/:id" element={<LabLivePage />} />
          <Route path="/copilot" element={<CopilotSettings />} />
          <Route path="/instruments" element={<Instruments />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </Shell>
    </CopilotProvider>
  );
}
