import './globals.css'
import type { Metadata } from 'next'

export const metadata: Metadata = {
  title: 'Ralph Trades V3',
  description: 'Self-Learning Strategy Discovery Engine',
}

export default function RootLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return (
    <html lang="en">
      <body className="min-h-screen bg-ralph-bg">
        <nav className="border-b border-ralph-border bg-ralph-card">
          <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8">
            <div className="flex items-center justify-between h-14">
              <div className="flex items-center space-x-8">
                <span className="text-lg font-bold text-ralph-text">
                  RALPH V3
                </span>
                <div className="flex space-x-4">
                  <a href="/" className="text-ralph-muted hover:text-ralph-text px-3 py-2 text-sm">
                    Dashboard
                  </a>
                  <a href="/apex" className="text-ralph-accent hover:text-ralph-text px-3 py-2 text-sm font-semibold">
                    Apex
                  </a>
                  <a href="/runs" className="text-ralph-muted hover:text-ralph-text px-3 py-2 text-sm">
                    Runs
                  </a>
                  <a href="/heatmap" className="text-ralph-muted hover:text-ralph-text px-3 py-2 text-sm">
                    Heatmap
                  </a>
                  <a href="/winners" className="text-ralph-muted hover:text-ralph-text px-3 py-2 text-sm">
                    Winners
                  </a>
                  <a href="/regimes" className="text-ralph-muted hover:text-ralph-text px-3 py-2 text-sm">
                    Regimes
                  </a>
                </div>
              </div>
              <div className="text-ralph-muted text-sm">
                <span className="inline-block w-2 h-2 rounded-full bg-ralph-success mr-2"></span>
                Engine Running
              </div>
            </div>
          </div>
        </nav>
        <main className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
          {children}
        </main>
      </body>
    </html>
  )
}
