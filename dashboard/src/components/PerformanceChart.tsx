'use client';

import { useState, useEffect } from 'react';
import { LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer } from 'recharts';
import { api, Winner } from '@/lib/api';

export default function PerformanceChart() {
  const [winners, setWinners] = useState<Winner[]>([]);
  const [selectedWinnerId, setSelectedWinnerId] = useState<string>('');
  const [data, setData] = useState<any[]>([]);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    api.winners().then(w => {
      setWinners(w);
      if (w.length > 0) setSelectedWinnerId(w[0].id);
    });
  }, []);

  useEffect(() => {
    if (!selectedWinnerId) return;

    const loadTrades = async () => {
      setLoading(true);
      const winner = winners.find(w => w.id === selectedWinnerId);
      if (!winner) return;

      try {
        const res = await fetch(`${process.env.NEXT_PUBLIC_API_URL || 'http://localhost:4000'}/api/trades/${winner.run_id}`);
        const text = await res.text();
        
        // Parse CSV simple
        const lines = text.split('\n');
        const headers = lines[0].split(',');
        const profitIdx = headers.indexOf('Profit');
        const timeIdx = headers.indexOf('CloseTime');
        
        let cumulative = 50000; // Start balance
        const chartData = [];
        
        for (let i = 1; i < lines.length; i++) {
          if (!lines[i].trim()) continue;
          const cols = lines[i].split(',');
          const profit = parseFloat(cols[profitIdx]);
          const time = cols[timeIdx];
          
          if (!isNaN(profit)) {
            cumulative += profit;
            chartData.push({
              date: new Date(time).toLocaleDateString(),
              equity: cumulative,
              profit: profit
            });
          }
        }
        
        setData(chartData);
      } catch (e) {
        console.error("Failed to load trades", e);
        setData([]);
      } finally {
        setLoading(false);
      }
    };

    loadTrades();
  }, [selectedWinnerId, winners]);

  const selectedWinner = winners.find(w => w.id === selectedWinnerId);
  
  // Extract PR metrics safely for chart context
  let pr30, pr90, pr365;
  if (selectedWinner) {
      const p = (selectedWinner.apex_phase || 1) as 1 | 2 | 3;
      // Use "as any" bypass because api.ts interface update might not be propagated to this file's context yet in IDE
      pr30 = (selectedWinner as any)[`apex_phase${p}_pr30`];
      pr90 = (selectedWinner as any)[`apex_phase${p}_pr90`];
      pr365 = (selectedWinner as any)[`apex_phase${p}_pr365`];
  }

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-6">
      <div className="flex justify-between items-center mb-6">
        <h2 className="text-xl font-bold text-ralph-text">Strategy Performance</h2>
        <select 
          className="bg-ralph-bg text-ralph-text border border-ralph-border rounded px-3 py-1"
          value={selectedWinnerId}
          onChange={(e) => setSelectedWinnerId(e.target.value)}
        >
          {winners.map(w => (
            <option key={w.id} value={w.id}>
              {(w as any).name || 'Unknown'} - {w.strategy_type_id} ({w.instrument_id.replace('.v.0', '')})
            </option>
          ))}
        </select>
      </div>

      <div className="h-[400px] w-full">
        {loading ? (
          <div className="h-full flex items-center justify-center text-ralph-muted">Loading chart...</div>
        ) : data.length > 0 ? (
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={data}>
              <CartesianGrid strokeDasharray="3 3" stroke="#333" />
              <XAxis dataKey="date" stroke="#666" tick={{fill: '#666'}} minTickGap={50} />
              <YAxis stroke="#666" tick={{fill: '#666'}} domain={['auto', 'auto']} />
              <Tooltip 
                contentStyle={{backgroundColor: '#1a1b1e', borderColor: '#333'}}
                itemStyle={{color: '#fff'}}
              />
              <Line 
                type="monotone" 
                dataKey="equity" 
                stroke="#00C0A3" 
                strokeWidth={2} 
                dot={false}
              />
            </LineChart>
          </ResponsiveContainer>
        ) : (
          <div className="h-full flex items-center justify-center text-ralph-muted">No trade data available</div>
        )}
      </div>
      
      {selectedWinner && (
        <div className="grid grid-cols-5 gap-4 mt-6 text-sm">
          <div className="bg-ralph-bg p-3 rounded">
            <div className="text-ralph-muted">Net Profit</div>
            <div className="font-mono text-ralph-success">${selectedWinner.net_profit?.toFixed(0)}</div>
          </div>
          <div className="bg-ralph-bg p-3 rounded">
            <div className="text-ralph-muted">Sharpe</div>
            <div className="font-mono text-ralph-text">{selectedWinner.sharpe_ratio?.toFixed(2)}</div>
          </div>
          <div className="bg-ralph-bg p-3 rounded">
            <div className="text-ralph-muted">Pass Rate (Best)</div>
            <div className="font-mono text-ralph-accent">{(selectedWinner.apex_pass_rate! * 100).toFixed(1)}%</div>
          </div>
          <div className="bg-ralph-bg p-3 rounded">
            <div className="text-ralph-muted">Pass Breakdown</div>
            <div className="font-mono text-xs mt-1">
                30d: <span className={pr30 > 0.5 ? "text-ralph-success" : "text-ralph-muted"}>{pr30 ? (pr30*100).toFixed(0) : '-'}%</span><br/>
                90d: <span className={pr90 > 0.5 ? "text-ralph-success" : "text-ralph-muted"}>{pr90 ? (pr90*100).toFixed(0) : '-'}%</span><br/>
                365d: <span className={pr365 > 0.5 ? "text-ralph-success" : "text-ralph-muted"}>{pr365 ? (pr365*100).toFixed(0) : '-'}%</span>
            </div>
          </div>
          <div className="bg-ralph-bg p-3 rounded">
            <div className="text-ralph-muted">Phase</div>
            <div className="font-mono text-blue-400">Phase {selectedWinner.apex_phase}</div>
          </div>
        </div>
      )}
    </div>
  );
}
