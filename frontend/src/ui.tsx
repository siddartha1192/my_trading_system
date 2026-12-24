import {
  ArrowLeft,
  Bell,
  BookOpen,
  Bot,
  CandlestickChart,
  ChartColumn,
  Clock,
  Database,
  FlaskConical,
  History,
  Layers,
  LayoutDashboard,
  type LucideIcon,
  ScanSearch,
  ShieldCheck,
} from "lucide-react";
import type { ReactNode } from "react";
import { Link, NavLink, useLocation } from "react-router";

/** Decorative colours. Green and red are left out, because they always mean gain and loss. */
export type Hue =
  | "indigo"
  | "sky"
  | "amber"
  | "fuchsia"
  | "violet"
  | "pink"
  | "orange"
  | "teal"
  | "blue"
  | "slate";

export interface Section {
  to: string;
  name: string;
  icon: LucideIcon;
  hue: Hue;
  /** Addresses that belong to it besides its own */
  also?: RegExp;
}

export const SECTIONS: { name: string; items: Section[] }[] = [
  {
    name: "",
    items: [{ to: "/", name: "Overview", icon: LayoutDashboard, hue: "indigo" }],
  },
  {
    name: "Trade",
    items: [
      { to: "/trading", name: "Trading", icon: CandlestickChart, hue: "sky" },
      { to: "/open-interest", name: "Open interest", icon: ChartColumn, hue: "orange" },
      { to: "/builder", name: "Strategy builder", icon: Layers, hue: "teal" },
      { to: "/signals", name: "TradingView", icon: Bell, hue: "fuchsia" },
      { to: "/risk", name: "Risk", icon: ShieldCheck, hue: "amber" },
    ],
  },
  {
    name: "Research",
    items: [
      { to: "/lab", name: "Strategy lab", icon: FlaskConical, hue: "violet" },
      { to: "/backtests", name: "Backtests", icon: History, hue: "pink" },
      { to: "/simulator", name: "Simulator", icon: Clock, hue: "orange" },
      { to: "/scanner", name: "Scanner", icon: ScanSearch, hue: "blue" },
    ],
  },
  {
    name: "Data",
    items: [
      { to: "/market-data", name: "Market data", icon: Database, hue: "blue", also: /^\/fyers/ },
      { to: "/instruments", name: "Instruments", icon: BookOpen, hue: "slate" },
    ],
  },
];

const COPILOT: Section = { to: "/copilot", name: "Co-pilot", icon: Bot, hue: "violet" };

/** The part of the dashboard that the page belongs to. */
export function useSection(): Section {
  const { pathname } = useLocation();
  const all = SECTIONS.flatMap((group) => group.items);
  const isIn = (item: Section) =>
    pathname === item.to || pathname.startsWith(`${item.to}/`) || item.also?.test(pathname);
  return (
    [COPILOT, ...all].find((item) => item.to !== "/" && isIn(item)) ??
    (all[0] as Section)
  );
}

export function Badge({ icon: Icon, hue }: { icon: LucideIcon; hue?: Hue }) {
  return (
    <span className={`badge ${hue ? `hue-${hue}` : ""}`} aria-hidden="true">
      <Icon />
    </span>
  );
}

/** The name of the page, with the colour and icon of its section. */
export function Title({ children }: { children: ReactNode }) {
  const { icon } = useSection();
  return (
    <h1>
      <Badge icon={icon} />
      <span>{children}</span>
    </h1>
  );
}

export function Back({ to, children }: { to: string; children: ReactNode }) {
  return (
    <Link to={to} className="back">
      <ArrowLeft aria-hidden="true" />
      {children}
    </Link>
  );
}

/** Links between the pages of one section. The first is only current on its exact address. */
export function Tabs({ label, items }: { label: string; items: [to: string, name: string][] }) {
  return (
    <nav className="subnav" aria-label={label}>
      {items.map(([to, name]) => (
        <NavLink key={to} to={to} end={to === items[0]?.[0]}>
          {name}
        </NavLink>
      ))}
    </nav>
  );
}

export const TradingNav = () => (
  <Tabs
    label="Trading"
    items={[
      ["/trading", "Open trades"],
      ["/trading/new", "New order"],
      ["/trading/orders", "Orders"],
      ["/trading/strategies", "Running strategies"],
      ["/trading/accounts", "Accounts and limits"],
    ]}
  />
);

export function Loading() {
  return (
    <div className="skeleton" role="status">
      <span className="unseen">Loading…</span>
      <div />
      <div />
      <div />
    </div>
  );
}

/** Says that there is nothing here, and what to do about it. */
export function Empty({
  icon,
  title,
  children,
  actions,
}: {
  icon: LucideIcon;
  title: string;
  children?: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <div className="empty">
      <Badge icon={icon} />
      <strong>{title}</strong>
      {children && <p className="muted">{children}</p>}
      {actions && <div className="empty-actions">{actions}</div>}
    </div>
  );
}

/** How much of a limit is used, from 0 to 1 and beyond. */
export function Meter({ share }: { share: number }) {
  const level = share >= 1 ? "bad" : share >= 0.8 ? "warn" : undefined;
  return (
    <div className="meter" data-level={level} aria-hidden="true">
      <span style={{ width: `${Math.max(0, Math.min(share, 1)) * 100}%` }} />
    </div>
  );
}

export type Theme = "light dark" | "light" | "dark";
const KEPT = "theme";

/** The colours follow `color-scheme`, so this one property switches all of them. */
export function applyTheme(theme: Theme) {
  document.documentElement.style.colorScheme = theme;
  localStorage.setItem(KEPT, theme);
}
export const savedTheme = (): Theme => {
  const kept = localStorage.getItem(KEPT);
  return kept === "light" || kept === "dark" ? kept : "light dark";
};
