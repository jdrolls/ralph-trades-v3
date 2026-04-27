'use client';

import { usePathname } from 'next/navigation';
import { useEffect, useState } from 'react';
import Link from 'next/link';

export default function Navigation() {
  const pathname = usePathname();
  const [engineStatus, setEngineStatus] = useState<{ running: boolean; current_task?: string }>({
    running: true,
  });
  const [toggling, setToggling] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);

  useEffect(() => {
    const checkStatus = async () => {
      try {
        const res = await fetch('/api/engine/status');
        if (res.ok) {
          const data = await res.json();
          setEngineStatus(data);
        }
      } catch (e) {
        console.error('Failed to check engine status', e);
      }
    };

    checkStatus();
    const interval = setInterval(checkStatus, 2000);
    return () => clearInterval(interval);
  }, []);

  // Close mobile menu on route change
  useEffect(() => {
    setMenuOpen(false);
  }, [pathname]);

  const toggleEngine = async () => {
    setToggling(true);
    const endpoint = engineStatus.running ? '/api/engine/stop' : '/api/engine/start';
    try {
      await fetch(endpoint, {
        method: 'POST',
      });
      // Optimistic update
      setEngineStatus(prev => ({ ...prev, running: !prev.running }));
    } catch (e) {
      console.error('Failed to toggle engine', e);
    } finally {
      setToggling(false);
    }
  };

  // V3.5.1: 5-page navigation structure with About page
  const navLinks = [
    { name: 'Overview', href: '/' },
    { name: 'Leaderboard', href: '/leaderboard' },
    { name: 'Live', href: '/live' },
    { name: 'Learning', href: '/learning' },
    { name: 'Explorer', href: '/explorer' },
    { name: 'Prop Farm', href: '/prop-farm' },
    { name: 'About', href: '/about' },
  ];

  const renderLink = (link: { name: string; href: string }, mobile: boolean) => {
    const isActive =
      pathname === link.href || (link.href !== '/' && pathname.startsWith(link.href));
    const base = mobile
      ? 'block px-4 py-3 text-base rounded transition-colors'
      : 'px-3 py-2 text-sm rounded transition-colors';
    return (
      <Link
        key={link.name}
        href={link.href}
        className={`${base} ${
          isActive
            ? 'text-ralph-accent font-semibold bg-ralph-accent/10'
            : 'text-ralph-muted hover:text-ralph-text hover:bg-ralph-bg'
        }`}
      >
        {link.name}
      </Link>
    );
  };

  return (
    <nav className="border-b border-ralph-border bg-ralph-card">
      <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8">
        <div className="flex items-center justify-between h-14">
          <div className="flex items-center gap-4 lg:gap-8 min-w-0">
            <Link
              href="/"
              className="text-lg font-bold text-ralph-text flex items-center gap-2 hover:text-ralph-accent transition-colors shrink-0"
            >
              <span className="text-xl">🐕</span>
              <span className="hidden sm:inline">RALPH V6.0</span>
              <span className="sm:hidden">RALPH</span>
            </Link>
            {/* Desktop nav links — hidden below lg */}
            <div className="hidden lg:flex space-x-1">
              {navLinks.map((link) => renderLink(link, false))}
            </div>
          </div>

          <div className="flex items-center gap-3 sm:gap-4 shrink-0">
            <div className="text-xs text-ralph-muted hidden xl:block w-48 text-right truncate">
              {engineStatus.current_task || 'Idle'}
            </div>

            <button
              onClick={toggleEngine}
              disabled={toggling}
              aria-label="Toggle engine"
              className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors focus:outline-none focus:ring-2 focus:ring-ralph-accent focus:ring-offset-2 focus:ring-offset-ralph-bg ${
                engineStatus.running ? 'bg-ralph-success' : 'bg-gray-700'
              }`}
            >
              <span className="sr-only">Toggle Engine</span>
              <span
                className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                  engineStatus.running ? 'translate-x-6' : 'translate-x-1'
                }`}
              />
            </button>
            <span className="text-sm font-medium text-ralph-text w-8 sm:w-12 text-left">
              {engineStatus.running ? 'ON' : 'OFF'}
            </span>

            {/* Mobile hamburger — visible below lg */}
            <button
              onClick={() => setMenuOpen((v) => !v)}
              aria-label="Toggle navigation menu"
              aria-expanded={menuOpen}
              className="lg:hidden inline-flex items-center justify-center h-9 w-9 rounded text-ralph-text hover:bg-ralph-bg transition-colors"
            >
              {menuOpen ? (
                // Close icon
                <svg width="20" height="20" viewBox="0 0 20 20" fill="none" xmlns="http://www.w3.org/2000/svg">
                  <path d="M5 5L15 15M15 5L5 15" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
                </svg>
              ) : (
                // Hamburger icon
                <svg width="20" height="20" viewBox="0 0 20 20" fill="none" xmlns="http://www.w3.org/2000/svg">
                  <path d="M3 6H17M3 10H17M3 14H17" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
                </svg>
              )}
            </button>
          </div>
        </div>

        {/* Mobile menu drawer */}
        {menuOpen && (
          <div className="lg:hidden border-t border-ralph-border py-2 space-y-1">
            {navLinks.map((link) => renderLink(link, true))}
            {engineStatus.current_task && (
              <div className="px-4 pt-3 pb-1 text-xs text-ralph-muted">
                <span className="uppercase tracking-wide">Engine</span>: {engineStatus.current_task}
              </div>
            )}
          </div>
        )}
      </div>
    </nav>
  );
}
