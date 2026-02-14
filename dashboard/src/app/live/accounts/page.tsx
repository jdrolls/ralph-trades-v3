'use client';

import { useEffect, useState, useCallback } from 'react';
import Link from 'next/link';
import { api, SimAccountEntry } from '@/lib/api';

export default function AccountManagement() {
  const [accounts, setAccounts] = useState<SimAccountEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [showAdd, setShowAdd] = useState(false);
  const [newName, setNewName] = useState('');
  const [newAccountId, setNewAccountId] = useState('');
  const [newEnv, setNewEnv] = useState('demo');
  const [error, setError] = useState<string | null>(null);

  const fetchAccounts = useCallback(async () => {
    try {
      const data = await api.liveAccounts();
      setAccounts(data);
    } catch (err) {
      setError('Failed to load accounts');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { fetchAccounts(); }, [fetchAccounts]);

  const handleAdd = async () => {
    if (!newName || !newAccountId) {
      setError('Name and Tradovate Account ID are required');
      return;
    }

    try {
      await api.liveAddAccount(newName, newAccountId, newEnv);
      setShowAdd(false);
      setNewName('');
      setNewAccountId('');
      await fetchAccounts();
    } catch (err) {
      setError('Failed to add account');
    }
  };

  if (loading) return <div className="text-ralph-muted">Loading accounts...</div>;

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <Link href="/live" className="text-sm text-ralph-muted hover:text-ralph-accent mb-1 inline-block">&larr; Back to Live</Link>
          <h1 className="text-2xl font-bold text-ralph-text">Account Management</h1>
        </div>
        <button
          onClick={() => setShowAdd(!showAdd)}
          className="px-3 py-1.5 text-sm bg-ralph-accent text-white rounded hover:bg-ralph-accent/80"
        >
          Add Account
        </button>
      </div>

      {error && (
        <div className="bg-red-900/20 border border-red-500 rounded-lg p-3 text-red-400 text-sm">
          {error}
          <button onClick={() => setError(null)} className="ml-2 underline">dismiss</button>
        </div>
      )}

      {/* Add Account Form */}
      {showAdd && (
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
          <h3 className="text-lg font-semibold text-ralph-text mb-4">Add Tradovate SIM Account</h3>
          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            <div>
              <label className="block text-sm text-ralph-muted mb-1">Account Name</label>
              <input
                type="text"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                placeholder="e.g., SIM-1"
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
              />
            </div>
            <div>
              <label className="block text-sm text-ralph-muted mb-1">Tradovate Account ID</label>
              <input
                type="text"
                value={newAccountId}
                onChange={(e) => setNewAccountId(e.target.value)}
                placeholder="e.g., DEMO6688205"
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
              />
            </div>
            <div>
              <label className="block text-sm text-ralph-muted mb-1">Environment</label>
              <select
                value={newEnv}
                onChange={(e) => setNewEnv(e.target.value)}
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
              >
                <option value="demo">Demo</option>
                <option value="live">Live</option>
              </select>
            </div>
          </div>
          <div className="flex justify-end gap-3 mt-4">
            <button onClick={() => setShowAdd(false)} className="px-4 py-2 text-sm text-ralph-muted">Cancel</button>
            <button onClick={handleAdd} className="px-4 py-2 text-sm bg-ralph-accent text-white rounded">Add Account</button>
          </div>
        </div>
      )}

      {/* Accounts List */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
        {accounts.map((account) => (
          <div key={account.id} className="bg-ralph-card border border-ralph-border rounded-lg p-4">
            <div className="flex items-center justify-between mb-3">
              <h3 className="font-semibold text-ralph-text">{account.name}</h3>
              <span className={`text-xs px-2 py-0.5 rounded ${
                account.environment === 'demo'
                  ? 'bg-blue-400/20 text-blue-400'
                  : 'bg-ralph-success/20 text-ralph-success'
              }`}>
                {account.environment.toUpperCase()}
              </span>
            </div>
            <div className="space-y-2 text-sm">
              <div className="flex justify-between">
                <span className="text-ralph-muted">Tradovate ID</span>
                <span className="text-ralph-text font-mono">{account.tradovate_account_id}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-ralph-muted">Active Strategies</span>
                <span className="text-ralph-text">{account.active_strategies}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-ralph-muted">Total P&L</span>
                <span className={Number(account.total_pnl) >= 0 ? 'text-ralph-success' : 'text-red-400'}>
                  ${Number(account.total_pnl).toFixed(2)}
                </span>
              </div>
              <div className="flex justify-between">
                <span className="text-ralph-muted">Status</span>
                <span className={account.is_active ? 'text-ralph-success' : 'text-ralph-muted'}>
                  {account.is_active ? 'Active' : 'Inactive'}
                </span>
              </div>
            </div>
          </div>
        ))}

        {accounts.length === 0 && (
          <div className="col-span-full text-center py-8 text-ralph-muted">
            No sim accounts configured. Add one to start live trading.
          </div>
        )}
      </div>
    </div>
  );
}
