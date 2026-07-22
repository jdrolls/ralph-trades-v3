'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { useEffect, useRef, useState } from 'react';

type NavLink = { name: string; href: string };
type NavGroup = { name: string; links: NavLink[] };

const groups: NavGroup[] = [
  { name: 'Backtesting', links: [
    { name: 'Overview', href: '/discovery' }, { name: 'Leaderboard', href: '/leaderboard' },
    { name: 'Explorer', href: '/explorer' }, { name: 'Learning', href: '/learning' },
    { name: 'Forward Test', href: '/forward-test' }, { name: 'FT Campaign', href: '/forward-test/campaign' },
  ] },
  { name: 'Live', links: [
    { name: 'Overview', href: '/live' }, { name: 'Positions', href: '/live/positions' },
    { name: 'Accounts', href: '/live/accounts' }, { name: 'Strategies', href: '/live/strategies' },
    { name: 'Prop Farm', href: '/prop-farm' }, { name: 'Risk', href: '/risk' },
  ] },
];

function isLinkActive(pathname: string, href: string) {
  return pathname === href || pathname.startsWith(`${href}/`);
}

export default function Navigation() {
  const pathname = usePathname();
  const [engineStatus, setEngineStatus] = useState<{ running: boolean; current_task?: string; last_update?: string | null }>({ running: false });
  const [menuOpen, setMenuOpen] = useState(false);
  const [openGroup, setOpenGroup] = useState<string | null>(null);
  const desktopNavRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const checkStatus = async () => {
      try {
        const response = await fetch('/api/engine/status');
        if (!response.ok) throw new Error(`Engine status request failed: ${response.status}`);
        const data: unknown = await response.json();
        if (!data || typeof data !== 'object' || typeof (data as { running?: unknown }).running !== 'boolean') throw new Error('Invalid engine status response');
        setEngineStatus(data as { running: boolean; current_task?: string; last_update?: string | null });
      } catch (error) {
        console.error('Failed to check engine status:', error);
      }
    };
    checkStatus();
    const interval = setInterval(checkStatus, 30_000);
    return () => clearInterval(interval);
  }, []);

  useEffect(() => {
    setMenuOpen(false);
    setOpenGroup(null);
  }, [pathname]);

  useEffect(() => {
    const closeOnOutsideClick = (event: MouseEvent) => {
      if (desktopNavRef.current && !desktopNavRef.current.contains(event.target as Node)) setOpenGroup(null);
    };
    document.addEventListener('mousedown', closeOnOutsideClick);
    return () => document.removeEventListener('mousedown', closeOnOutsideClick);
  }, []);

  const tooltip = `Engine heartbeat (discovery) — last run ${engineStatus.last_update || 'unknown'}`;
  const linkClass = (active: boolean, mobile = false) => `${mobile ? 'block px-4 py-2.5 text-base' : 'px-3 py-2 text-sm'} rounded transition-colors ${active ? 'text-ralph-accent font-semibold bg-ralph-accent/10' : 'text-ralph-muted hover:text-ralph-text hover:bg-ralph-bg'}`;
  const showPropFarmTabs = pathname === '/prop-farm' || pathname === '/scaling';

  return (
    <nav className="border-b border-ralph-border bg-ralph-card">
      <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8">
        <div className="flex items-center justify-between h-14">
          <div className="flex items-center gap-4 lg:gap-8 min-w-0">
            <Link href="/" className="text-lg font-bold text-ralph-text flex items-center gap-2 hover:text-ralph-accent transition-colors shrink-0"><span className="text-xl">🐕</span><span>RALPH</span></Link>
            <div ref={desktopNavRef} className="hidden lg:flex items-center space-x-1">
              <Link href="/" className={linkClass(pathname === '/')}>Home</Link>
              {groups.map((group) => {
                const active = group.links.some((link) => isLinkActive(pathname, link.href));
                const open = openGroup === group.name;
                return (
                  <div key={group.name} className="relative" onMouseEnter={() => setOpenGroup(group.name)} onMouseLeave={() => setOpenGroup(null)}>
                    <button type="button" onClick={() => setOpenGroup(open ? null : group.name)} aria-expanded={open} className={linkClass(active || open)}>{group.name} <span aria-hidden="true">▾</span></button>
                    {open && <div className="absolute left-0 top-full z-50 w-48 pt-1">
                      <div className="rounded-lg border border-ralph-border bg-ralph-card p-1 shadow-lg">
                        {group.links.map((link) => <Link key={link.href} href={link.href} className={`block px-3 py-2 text-sm rounded transition-colors ${isLinkActive(pathname, link.href) ? 'text-ralph-accent bg-ralph-accent/10' : 'text-ralph-muted hover:text-ralph-text hover:bg-ralph-bg'}`}>{link.name}</Link>)}
                      </div>
                    </div>}
                  </div>
                );
              })}
            </div>
          </div>
          <div className="flex items-center gap-3 sm:gap-4 shrink-0">
            <div className="text-xs text-ralph-muted hidden xl:block w-48 text-right truncate">{engineStatus.current_task || 'Idle'}</div>
            <span title={tooltip} className={`relative inline-flex h-6 w-11 items-center rounded-full cursor-help ${engineStatus.running ? 'bg-ralph-success' : 'bg-red-500'}`}><span className="sr-only">Engine status (read-only)</span><span className={`inline-block h-4 w-4 transform rounded-full bg-white ${engineStatus.running ? 'translate-x-6' : 'translate-x-1'}`} /></span>
            <span title={tooltip} className="text-sm font-medium text-ralph-text w-8 sm:w-12 text-left cursor-help">{engineStatus.running ? 'ON' : 'OFF'}</span>
            <Link href="/health" title="System health" className="text-ralph-muted hover:text-ralph-accent transition-colors" aria-label="System health">♥</Link>
            <button onClick={() => setMenuOpen((value) => !value)} aria-label="Toggle navigation menu" aria-expanded={menuOpen} className="lg:hidden inline-flex items-center justify-center h-9 w-9 rounded text-ralph-text hover:bg-ralph-bg transition-colors">{menuOpen ? '×' : '☰'}</button>
          </div>
        </div>

        {showPropFarmTabs && <div className="flex gap-1 border-t border-ralph-border py-2 text-sm">
          <Link href="/prop-farm" className={linkClass(pathname === '/prop-farm')}>Accounts</Link>
          <Link href="/scaling" className={linkClass(pathname === '/scaling')}>Scaling &amp; Projections</Link>
        </div>}

        {menuOpen && <div className="lg:hidden border-t border-ralph-border py-2 space-y-3">
          <Link href="/" className={linkClass(pathname === '/', true)}>Home</Link>
          {groups.map((group) => <div key={group.name}><div className="px-4 pt-2 text-xs font-semibold uppercase tracking-wide text-ralph-muted">{group.name}</div>{group.links.map((link) => <Link key={link.href} href={link.href} className={linkClass(isLinkActive(pathname, link.href), true)}>{link.name}</Link>)}</div>)}
          <div className="border-t border-ralph-border pt-2"><Link href="/health" className={linkClass(isLinkActive(pathname, '/health'), true)}>Health</Link><Link href="/about" className={linkClass(isLinkActive(pathname, '/about'), true)}>About</Link></div>
        </div>}
      </div>
    </nav>
  );
}
