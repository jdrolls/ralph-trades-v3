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

  useEffect(() => {
    const checkStatus = async () => {
      try {
        const res = await fetch(`${process.env.NEXT_PUBLIC_API_URL || 'http://localhost:4000'}/api/engine/status`);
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

  const toggleEngine = async () => {
    setToggling(true);
    const endpoint = engineStatus.running ? '/api/engine/stop' : '/api/engine/start';
    try {
      await fetch(`${process.env.NEXT_PUBLIC_API_URL || 'http://localhost:4000'}${endpoint}`, {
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
    { name: 'Learning', href: '/learning' },
    { name: 'Explorer', href: '/explorer' },
    { name: 'About', href: '/about' },
  ];

  return (
    <nav className="border-b border-ralph-border bg-ralph-card">
      <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8">
        <div className="flex items-center justify-between h-14">
          <div className="flex items-center space-x-8">
            <Link href="/" className="text-lg font-bold text-ralph-text flex items-center gap-2 hover:text-ralph-accent transition-colors">
              <span className="text-xl">🐕</span>
              RALPH V3.5
            </Link>
            <div className="flex space-x-1">
              {navLinks.map((link) => {
                const isActive = pathname === link.href || 
                  (link.href !== '/' && pathname.startsWith(link.href));
                return (
                  <Link
                    key={link.name}
                    href={link.href}
                    className={`px-3 py-2 text-sm transition-colors rounded ${
                      isActive
                        ? 'text-ralph-accent font-semibold bg-ralph-accent/10'
                        : 'text-ralph-muted hover:text-ralph-text hover:bg-ralph-bg'
                    }`}
                  >
                    {link.name}
                  </Link>
                );
              })}
            </div>
          </div>
          
          <div className="flex items-center space-x-4">
            <div className="text-xs text-ralph-muted hidden md:block w-48 text-right truncate">
              {engineStatus.current_task || 'Idle'}
            </div>
            
            <button
              onClick={toggleEngine}
              disabled={toggling}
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
            <span className="text-sm font-medium text-ralph-text w-16">
              {engineStatus.running ? 'ON' : 'OFF'}
            </span>
          </div>
        </div>
      </div>
    </nav>
  );
}
