import { NavLink, Outlet, useLocation } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { BookOpen, Sparkles } from "lucide-react";
import { useAuth } from "../auth/AuthContext";
import { useNavigate } from "react-router-dom";

import { api } from "@/lib/api";
import { cn } from "@/lib/utils";

// Three top-level sections, each with its own sub-pages.
const SECTIONS: {
  name: string;
  base: string;
  items: { label: string; to: string }[];
}[] = [
  {
    name: "Portfolio",
    base: "portfolio",
    items: [
      { label: "Portfolio", to: "/" },
      { label: "Watchlist", to: "/watchlist" },
      { label: "Automation", to: "/automation" },
    ],
  },
  {
    name: "Pair Trading",
    base: "pair-trading",
    items: [
      { label: "Pairs", to: "/pairs" },
      { label: "Setups", to: "/setups" },
      { label: "Auto Trade", to: "/auto-trade" },
    ],
  },
  {
    name: "AI Analysis",
    base: "ai",
    items: [
      { label: "Analyze", to: "/analyze" },
      { label: "Signal Desk", to: "/signal-desk" },
      { label: "Decisions", to: "/decisions" },
      { label: "Morning", to: "/morning" },
      { label: "Weekly", to: "/weekly" },
      { label: "Memory", to: "/memory" },
      { label: "Model Lab", to: "/model-lab" },
      { label: "Pipeline Test", to: "/pipeline-test" },
    ],
  },
  {
    name: "Options",
    base: "options",
    items: [
      { label: "Board", to: "/options/board" },
      { label: "Scanner", to: "/options" },
      { label: "Positions", to: "/options/positions" },
      { label: "Wheel", to: "/options/wheel" },
      { label: "League", to: "/options/league" },
      { label: "Rulebook", to: "/options/rulebook" },
      { label: "Double Calendar", to: "/options/double-calendar" },
    ],
  },
  {
    name: "Backtesting",
    base: "backtest",
    items: [
      { label: "Dashboard", to: "/backtest" },
      { label: "Strategy 1 (Baseline)", to: "/backtest/strategy-v1" },
      { label: "Strategy 2 (Staged)", to: "/backtest/strategy-v2" },
      { label: "Strategy 3 (Alpha)", to: "/backtest/strategy-v3" },
      { label: "Strategy 4 (Risk-Engineered)", to: "/backtest/strategy-v4" },
      { label: "Compare Strategies", to: "/backtest/compare-strategies" },
    ],
  },
];

// Map a pathname to its owning section.
function sectionForPath(path: string): string {
  if (
    path.startsWith("/pairs") ||
    path.startsWith("/pair-trading") ||
    path.startsWith("/setups") ||
    path.startsWith("/auto-trade")
  )
    return "Pair Trading";
  if (
    path.startsWith("/analyze") ||
    path.startsWith("/signal-desk") ||
    path.startsWith("/decisions") ||
    path.startsWith("/morning") ||
    path.startsWith("/weekly") ||
    path.startsWith("/memory") ||
    path.startsWith("/model-lab") ||
    path.startsWith("/pipeline-test")
  )
    return "AI Analysis";
  if (path.startsWith("/options")) return "Options";
  if (
    path.startsWith("/backtest") ||
    path.startsWith("/runs") ||
    path.startsWith("/compare") ||
    path.startsWith("/data") ||
    path.startsWith("/params")
  )
    return "Backtesting";
  return "Portfolio";
}

export default function Layout() {
  const { user, logout } = useAuth();
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const activeSection = sectionForPath(pathname);
  const section = SECTIONS.find((s) => s.name === activeSection)!;

  const health = useQuery({
    queryKey: ["health"],
    queryFn: api.health,
    refetchInterval: 15000,
  });
  const ok = health.data?.status === "ok";

  return (
    <div className="min-h-screen flex flex-col">
      <header className="sticky top-0 z-30 bg-bg-soft/95 backdrop-blur border-b border-line">
        {/* Row 1: brand + section tabs + health */}
        <div className="flex items-center justify-between px-5 h-12">
          <div className="flex items-center gap-6">
            <NavLink to="/" className="flex items-baseline gap-2">
              <span className="text-lg font-extrabold text-brand">Akash</span>
              <span className="text-[11px] text-gray-500 hidden sm:block">
                Research Platform
              </span>
            </NavLink>
            <nav className="flex items-center gap-1">
              {SECTIONS.map((s) => (
                <NavLink
                  key={s.name}
                  to={s.items[0].to}
                  className={cn(
                    "px-3 py-1.5 text-sm font-semibold rounded-lg transition-colors",
                    s.name === activeSection
                      ? "text-brand bg-brand/10"
                      : "text-gray-400 hover:text-gray-200"
                  )}
                >
                  {s.name}
                </NavLink>
              ))}
            </nav>
          </div>
          <div className="flex items-center gap-4">
            <NavLink
              to="/whats-new"
              className={({ isActive }) =>
                cn(
                  "flex items-center gap-1.5 px-2.5 py-1 text-sm font-semibold rounded-lg transition-colors",
                  isActive
                    ? "text-brand bg-brand/10"
                    : "text-gray-400 hover:text-gray-200"
                )
              }
            >
              <Sparkles className="h-4 w-4" />
              <span className="hidden sm:block">What's New</span>
            </NavLink>
            <NavLink
              to="/guide"
              className={({ isActive }) =>
                cn(
                  "flex items-center gap-1.5 px-2.5 py-1 text-sm font-semibold rounded-lg transition-colors",
                  isActive
                    ? "text-brand bg-brand/10"
                    : "text-gray-400 hover:text-gray-200"
                )
              }
            >
              <BookOpen className="h-4 w-4" />
              <span className="hidden sm:block">Guide</span>
            </NavLink>
            <div className="flex items-center gap-2">
              <span
                className={cn(
                  "h-2 w-2 rounded-full",
                  ok ? "bg-pos" : "bg-neg animate-pulse"
                )}
              />
              <span className="text-xs text-gray-500 hidden sm:block">
                API {health.data?.status ?? "…"}
              </span>
            </div>

            <div className="flex items-center gap-2 text-sm text-gray-400">
              <span>{user?.email}</span>
              <span className="px-2 py-1 rounded bg-blue-600 text-white">
                {user?.role}
              </span>
            </div>

            <button
              onClick={() => {
                logout();
                navigate("/login", { replace: true });
              }}
              className="px-3 py-1.5 text-sm font-semibold rounded-lg bg-red-500 text-white hover:bg-red-600 transition-colors"
            >
              Logout
            </button>
          </div>
        </div>
        {/* Row 2: sub-nav for the active section (hidden on the standalone Guide page) */}
        {!pathname.startsWith("/guide") && !pathname.startsWith("/whats-new") && (
        <div className="flex items-center gap-1 px-5 h-10 bg-bg/40 border-t border-line/50 overflow-x-auto">
          {section.items.map((it) => (
            <NavLink
              key={it.to}
              to={it.to}
              end={it.to === "/" || it.to === "/options" || it.to === "/backtest"}
              className={({ isActive }) =>
                cn(
                  "px-3 py-1 text-sm rounded-md whitespace-nowrap transition-colors",
                  isActive
                    ? "bg-brand/15 text-brand font-medium"
                    : "text-gray-400 hover:text-gray-200"
                )
              }
            >
              {it.label}
            </NavLink>
          ))}
        </div>
        )}
      </header>

      <main className="flex-1 w-full max-w-7xl mx-auto px-5 py-6">
        <Outlet />
      </main>

      <footer className="border-t border-line px-5 py-3 text-center text-xs text-gray-600">
        Akash Research Platform · AI portfolio manager · local instance
      </footer>
    </div>
  );
}
