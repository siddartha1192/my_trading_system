import { useQuery } from "@tanstack/react-query";
import {
  LogOut,
  Menu,
  Monitor,
  Moon,
  OctagonX,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  Sun,
} from "lucide-react";
import { type ReactNode, useEffect, useState } from "react";
import { Link, NavLink, useLocation } from "react-router";

import { api, type Currency } from "./api";
import { formatGain, gainClass } from "./format";
import { CopilotToggle } from "./pages/Copilot";
import { applyTheme, savedTheme, SECTIONS, type Theme, useSection } from "./ui";

/** The menu, the bar at the top, and the page between them. */
export function Shell({
  email,
  onSignOut,
  isLeaving,
  children,
}: {
  email: string;
  onSignOut: () => void;
  isLeaving: boolean;
  children: ReactNode;
}) {
  const { pathname } = useLocation();
  const section = useSection();
  // The menu covers the page on a phone. On a wide screen it can shrink to its icons.
  const [isOpen, setOpen] = useState(false);
  const [isNarrow, setNarrow] = useState(() => localStorage.getItem("menu") === "narrow");
  useEffect(() => setOpen(false), [pathname]);
  const resize = () => {
    localStorage.setItem("menu", isNarrow ? "wide" : "narrow");
    setNarrow(!isNarrow);
  };
  return (
    <div className={`shell hue-${section.hue}`} data-menu={isNarrow ? "narrow" : "wide"}>
      {isOpen && <div className="shade" onClick={() => setOpen(false)} />}
      <aside
        className="sidebar"
        id="menu"
        data-open={isOpen}
        onKeyDown={(event) => event.key === "Escape" && setOpen(false)}
      >
        <Link to="/" className="brand">
          <Logo />
          <span className="word">Trading System</span>
        </Link>
        <nav aria-label="Main">
          {SECTIONS.map((group) => (
            <div key={group.name} className="menu-group">
              {group.name && <div className="menu-title">{group.name}</div>}
              {group.items.map(({ to, name, icon: Icon, hue }) => (
                <NavLink key={to} to={to} end={to === "/"} className={`hue-${hue}`} title={name}>
                  <Icon aria-hidden="true" />
                  <span className="word">{name}</span>
                </NavLink>
              ))}
            </div>
          ))}
        </nav>
        <div className="menu-end">
          <button className="menu-button menu-size" onClick={resize} title="Resize the menu">
            {isNarrow ? <PanelLeftOpen aria-hidden="true" /> : <PanelLeftClose aria-hidden="true" />}
            <span className="word">{isNarrow ? "Wider menu" : "Smaller menu"}</span>
          </button>
          <button
            className="menu-button"
            onClick={onSignOut}
            disabled={isLeaving}
            title={`Sign out ${email}`}
          >
            <LogOut aria-hidden="true" />
            <span className="word">
              Sign out
              <span className="menu-email">{email}</span>
            </span>
          </button>
        </div>
      </aside>
      <div className="body">
        <div className="topbar">
          <button
            className="icon-button menu-open"
            aria-label="Menu"
            aria-expanded={isOpen}
            aria-controls="menu"
            onClick={() => setOpen(true)}
          >
            <Menu aria-hidden="true" />
          </button>
          <Today />
          <div className="topbar-end">
            <ThemeButton />
            <CopilotToggle />
            <Link to="/trading/new" className="button">
              <Plus aria-hidden="true" />
              <span className="word">New order</span>
            </Link>
          </div>
        </div>
        <main className="page">{children}</main>
      </div>
    </div>
  );
}

export const Logo = () => (
  <svg className="logo" viewBox="0 0 32 32" aria-hidden="true">
    <defs>
      <linearGradient id="logo" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stopColor="#38bdf8" />
        <stop offset="0.55" stopColor="#6366f1" />
        <stop offset="1" stopColor="#a855f7" />
      </linearGradient>
    </defs>
    <rect width="32" height="32" rx="9" fill="url(#logo)" />
    <path
      d="M7 21l6-7 5 4 7-9"
      fill="none"
      stroke="#fff"
      strokeWidth="3"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </svg>
);

/** Today's result on every page. Real and practice money are never added together. */
function Today() {
  const accounts = useQuery({
    queryKey: ["accounts"],
    queryFn: api.accounts,
    refetchInterval: 10_000,
  });
  const halts = useQuery({ queryKey: ["halts"], queryFn: api.halts, refetchInterval: 10_000 });
  // An old number must not look like a current one.
  if (accounts.isError) return <span className="chip bad">Accounts unavailable</span>;
  if (!accounts.data) return null;
  const active = accounts.data.filter((account) => account.is_active);
  const real = active.filter((account) => account.is_live);
  const shown = real.length > 0 ? real : active;
  const totals = new Map<Currency, number>();
  for (const { currency, day_pnl } of shown)
    totals.set(currency, (totals.get(currency) ?? 0) + Number(day_pnl));
  return (
    <div className="today">
      <span className={`chip ${real.length > 0 ? "bad" : "practice"}`}>
        {real.length > 0 ? "Real money" : "Practice"}
      </span>
      {totals.size > 0 && (
        <span className="today-figure">
          <span className="muted small">Today</span>
          {[...totals].map(([currency, value]) => (
            <strong key={currency} className={gainClass(String(value))}>
              {formatGain(String(value), currency)}
            </strong>
          ))}
        </span>
      )}
      {shown.some((account) => account.is_stale) && (
        <span className="chip warn">Some prices are old</span>
      )}
      {(halts.data?.length ?? 0) > 0 && (
        <Link to="/trading" className="chip bad">
          <OctagonX aria-hidden="true" /> A stop is active
        </Link>
      )}
    </div>
  );
}

const THEMES: Record<Theme, { next: Theme; name: string; icon: typeof Sun }> = {
  "light dark": { next: "light", name: "Colours: same as this device", icon: Monitor },
  light: { next: "dark", name: "Colours: light", icon: Sun },
  dark: { next: "light dark", name: "Colours: dark", icon: Moon },
};

function ThemeButton() {
  const [theme, setTheme] = useState(savedTheme);
  const { next, name, icon: Icon } = THEMES[theme];
  return (
    <button
      className="icon-button"
      aria-label={name}
      title={name}
      onClick={() => {
        applyTheme(next);
        setTheme(next);
      }}
    >
      <Icon aria-hidden="true" />
    </button>
  );
}
