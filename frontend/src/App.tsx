import { Routes, Route } from "react-router-dom";
import Layout from "./components/Layout";
import PortfolioPage from "./pages/PortfolioPage";
import WatchlistPage from "./pages/WatchlistPage";
import ProfileDetailPage from "./pages/ProfileDetailPage";
import AnalyzePage from "./pages/AnalyzePage";
import DecisionsPage from "./pages/DecisionsPage";
import DecisionDetailPage from "./pages/DecisionDetailPage";
import MorningPage from "./pages/MorningPage";
import WeeklyPage from "./pages/WeeklyPage";
import MemoryPage from "./pages/MemoryPage";
import AutomationPage from "./pages/AutomationPage";
import BacktestPage from "./pages/BacktestPage";
import RunsPage from "./pages/RunsPage";
import RunDetailPage from "./pages/RunDetailPage";
import ComparePage from "./pages/ComparePage";
import DataPage from "./pages/DataPage";
import ParamsPage from "./pages/ParamsPage";
import GuidePage from "./pages/GuidePage";
import WhatsNewPage from "./pages/WhatsNewPage";
import ModelLabPage from "./pages/ModelLabPage";
import PipelineBakeoffPage from "./pages/PipelineBakeoffPage";
import OptionsScannerPage from "./pages/OptionsScannerPage";
import OptionsPositionsPage from "./pages/OptionsPositionsPage";
import OptionsBacktestPage from "./pages/OptionsBacktestPage";
import LoginPage from "./pages/LoginPage";
import ProtectedRoute from "./auth/ProtectedRoute";
import RulebookPage from "./pages/RulebookPage";
import StrategyBoardPage from "./pages/StrategyBoardPage";
import LeagueTablePage from "./pages/LeagueTablePage";
import WheelPage from "./pages/WheelPage";
import SignalDeskPage from "./pages/SignalDeskPage";
import DoubleCalendarPage from "./pages/DoubleCalendarPage";
import PairsPage from "./pages/PairsPage";
import SetupsPage from "./pages/SetupsPage";
import SetupDetailPage from "./pages/SetupDetailPage";
import BacktestDashboardPage from "./pages/BacktestDashboardPage";
import StrategyV1Page from "./pages/StrategyV1Page";
import StrategyV2Page from "./pages/StrategyV2Page";
import StrategyV3Page from "./pages/StrategyV3Page";
import StrategyV4Page from "./pages/StrategyV4Page";
import StrategyComparePage from "./pages/StrategyComparePage";
import AutoTradePage from "./pages/AutoTradePage";

export default function App() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route element={<ProtectedRoute><Layout /></ProtectedRoute>}
>
        {/* Guide + What's New (cross-cutting) */}
        <Route path="/guide" element={<GuidePage />} />
        <Route path="/whats-new" element={<WhatsNewPage />} />
        {/* Portfolio section */}
        <Route path="/" element={<PortfolioPage />} />
        <Route path="/watchlist" element={<WatchlistPage />} />
        <Route path="/watchlist/:symbol" element={<ProfileDetailPage />} />
        <Route path="/automation" element={<AutomationPage />} />
        {/* Pair Trading section */}
        <Route path="/setups" element={<SetupsPage />} />
        <Route path="/setups/:tickerA/:tickerB" element={<SetupDetailPage />} />
        <Route path="/pair-trading/setups" element={<SetupsPage />} />
        <Route path="/pair-trading/setup/:tickerA/:tickerB" element={<SetupDetailPage />} />
        <Route path="/pairs" element={<PairsPage />} />
        <Route path="/pair-trading" element={<PairsPage />} />
        <Route path="/auto-trade" element={<AutoTradePage />} />
        {/* AI Analysis section */}
        <Route path="/analyze" element={<AnalyzePage />} />
        <Route path="/signal-desk" element={<SignalDeskPage />} />
        <Route path="/decisions" element={<DecisionsPage />} />
        <Route path="/decisions/:symbol/:date" element={<DecisionDetailPage />} />
        <Route path="/morning" element={<MorningPage />} />
        <Route path="/weekly" element={<WeeklyPage />} />
        <Route path="/memory" element={<MemoryPage />} />
        <Route path="/model-lab" element={<ModelLabPage />} />
        <Route path="/pipeline-test" element={<PipelineBakeoffPage />} />
        {/* Options section */}
        <Route path="/options" element={<OptionsScannerPage />} />
        <Route path="/options/positions" element={<OptionsPositionsPage />} />
        <Route path="/options/backtest/:symbol" element={<OptionsBacktestPage />} />
        <Route path="/options/rulebook" element={<RulebookPage />} />
        <Route path="/options/double-calendar" element={<DoubleCalendarPage />}/>
        <Route path="/options/board" element={<StrategyBoardPage />} />
        <Route path="/options/league" element={<LeagueTablePage />} />
        <Route path="/options/wheel" element={<WheelPage />} />
        {/* Backtesting section */}
        <Route path="/backtest" element={<BacktestDashboardPage />} />
        <Route path="/backtest-dashboard" element={<BacktestDashboardPage />} />
        <Route path="/backtest/dashboard" element={<BacktestDashboardPage />} />
        <Route path="/backtest/strategy-v1" element={<StrategyV1Page />} />
        <Route path="/backtest/strategy-1" element={<StrategyV1Page />} />
        <Route path="/backtest/strategy-v2" element={<StrategyV2Page />} />
        <Route path="/backtest/strategy-2" element={<StrategyV2Page />} />
        <Route path="/backtest/strategy-v3" element={<StrategyV3Page />} />
        <Route path="/backtest/strategy-3" element={<StrategyV3Page />} />
        <Route path="/backtest/strategy-v4" element={<StrategyV4Page />} />
        <Route path="/backtest/strategy-4" element={<StrategyV4Page />} />
        <Route path="/backtest/compare-strategies" element={<StrategyComparePage />} />
        <Route path="/backtest/compare" element={<StrategyComparePage />} />
        <Route path="/runs" element={<RunsPage />} />
        <Route path="/runs/:runId" element={<RunDetailPage />} />
        <Route path="/compare" element={<ComparePage />} />
        <Route path="/data" element={<DataPage />} />
        <Route path="/params" element={<ParamsPage />} />
      </Route>
    </Routes>
  );
}
