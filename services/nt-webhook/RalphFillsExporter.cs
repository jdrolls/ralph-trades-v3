// RalphFillsExporter.cs — NinjaTrader 8 AddOn
//
// SETUP (one time):
//   1. Set AUTH_TOKEN below to the value of RALPH_NT_WEBHOOK_TOKEN from
//      dora:~/live/ralph-trades-v3/services/nt-webhook/.env
//   2. Copy this file to:
//      %USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphFillsExporter.cs
//   3. In NinjaScript Editor press F5 to compile.
//   4. Enable: Tools > Add Ons > RalphFillsExporter > Enable
//
// WHAT IT DOES:
//   - Subscribes to Account.ExecutionUpdate for EVERY account (no filtering).
//   - On each fill: logs to NT Output tab, appends to local CSV, POSTs JSON
//     to dora:8900/fills over Tailscale. Primary URL uses MagicDNS; falls
//     back to Tailscale IP if DNS fails.
//   - CSV audit trail: Documents\NinjaTrader 8\outputs\RalphFills-YYYYMMDD.csv
//
// DEPLOY NOTES:
//   - Do not commit AUTH_TOKEN to git. This file lives in the repo as a
//     template; fill in the token locally before saving to the NT machine.
//   - After any code change: F5 in NinjaScript Editor, then
//     Tools > Add Ons > Disable > Enable to reload.

#region Using declarations
using System;
using System.Collections.Generic;
using System.IO;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Threading.Tasks;
using NinjaTrader.Cbi;
using NinjaTrader.Core;
using NinjaTrader.NinjaScript;
using Newtonsoft.Json;
#endregion

namespace NinjaTrader.NinjaScript.AddOns
{
    public class RalphFillsExporter : AddOnBase
    {
        // ── Configuration ──────────────────────────────────────────────────────
        // TODO: replace with value of RALPH_NT_WEBHOOK_TOKEN from dora .env
        private const string AUTH_TOKEN      = "ba73e9204e28040cae9de0903aa8fdd55760c6e6cabb99e9f8c7a45ced8f10a1";
        private const string WEBHOOK_PRIMARY = "http://dora:8900/fills";
        private const string WEBHOOK_FALLBACK= "http://100.82.174.29:8900/fills";
        // ───────────────────────────────────────────────────────────────────────

        private HttpClient _http;
        private readonly object _csvLock = new object();
        private readonly HashSet<Account> _subscribed = new HashSet<Account>();

        // ── AddOn lifecycle ────────────────────────────────────────────────────

        protected override void OnStateChange()
        {
            if (State == State.SetDefaults)
            {
                Name        = "RalphFillsExporter";
                Description = "POSTs every NT execution to dora:8900/fills for Ralph P&L reconciliation";
            }
            else if (State == State.Configure)
            {
                _http = new HttpClient { Timeout = TimeSpan.FromSeconds(10) };
                _http.DefaultRequestHeaders.Authorization =
                    new AuthenticationHeaderValue("Bearer", AUTH_TOKEN);

                EnsureOutputDir();

                // Subscribe to ALL accounts — intentionally no allowlist.
                // Any filtering here is the bug that caused issue #126.
                var accountNames = new List<string>();
                lock (_subscribed)
                {
                    foreach (Account acct in Account.All)
                    {
                        if (_subscribed.Add(acct))   // returns false if already present
                        {
                            acct.ExecutionUpdate += OnAccountExecution;
                            accountNames.Add(acct.Name);
                        }
                    }
                }

                Log($"Started — subscribed to {_subscribed.Count} account(s): {string.Join(", ", accountNames)}");
            }
            else if (State == State.Terminated)
            {
                lock (_subscribed)
                {
                    foreach (Account acct in _subscribed)
                        acct.ExecutionUpdate -= OnAccountExecution;
                    _subscribed.Clear();
                }
                _http?.Dispose();
                _http = null;
                Log("Terminated — all account subscriptions removed");
            }
        }

        // ── Execution handler ─────────────────────────────────────────────────

        private void OnAccountExecution(object sender, ExecutionEventArgs e)
        {
            Execution ex = e.Execution;
            if (ex == null) return;

            string account   = ex.Account?.Name ?? "unknown";
            string instrument= ex.Instrument?.FullName ?? "unknown";  // e.g. "GC 06-26"
            string side      = ex.MarketPosition == MarketPosition.Long ? "Long" : "Short";
            double price     = ex.Price;
            int    quantity  = ex.Quantity;
            string orderId   = ex.Order?.OrderId ?? "";
            string timestamp = DateTime.SpecifyKind(ex.Time, DateTimeKind.Utc).ToString("o");  // force UTC regardless of NT's DateTimeKind

            // Stable unique execution ID from account + orderId + fill timestamp
            string executionId = $"{account}_{orderId}_{ex.Time:yyyyMMddHHmmssfff}";

            // Fills before 14:30 UTC (09:30 ET) are NT connectivity tests — not Ralph orders.
            // The reconciler classifies them as pre_session_test; flag here for NT Output visibility.
            DateTime utcTime   = DateTime.SpecifyKind(ex.Time, DateTimeKind.Utc);
            bool isPreSession  = utcTime.Hour * 60 + utcTime.Minute < 14 * 60 + 30;

            // Log BEFORE the async POST so we always see what fired, even if POST hangs
            if (isPreSession)
                Log($"PRESESSION_FILL account={account} instrument={instrument} side={side} qty={quantity} px={price} exec_id={executionId}");
            else
                Log($"FILL account={account} instrument={instrument} side={side} qty={quantity} px={price} exec_id={executionId}");

            // Local CSV audit (synchronous, small write, mutex-safe)
            AppendCsv(timestamp, account, instrument, side, quantity, price, orderId, executionId);

            // Fire-and-forget HTTP POST — NEVER await on the NT event thread
            var payload = JsonConvert.SerializeObject(new Dictionary<string, object>
            {
                ["execution_id"]  = executionId,
                ["order_id"]      = orderId,
                ["account"]       = account,
                ["instrument"]    = instrument,
                ["side"]          = side,
                ["price"]         = price,
                ["quantity"]      = quantity,
                ["timestamp"]     = timestamp,
                ["is_pre_session"] = isPreSession,
            });

            long startMs = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
            Task.Run(async () => await PostFillAsync(payload, account, instrument, startMs).ConfigureAwait(false));
        }

        // ── HTTP POST (runs on threadpool) ────────────────────────────────────

        private async Task PostFillAsync(string json, string account, string instrument, long startMs)
        {
            string url = WEBHOOK_PRIMARY;
            try
            {
                var content  = new StringContent(json, Encoding.UTF8, "application/json");
                var response = await _http.PostAsync(url, content).ConfigureAwait(false);
                long ms      = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - startMs;
                Log($"POSTED account={account} instrument={instrument} status={(int)response.StatusCode} latency={ms}ms url={url}");
                return;
            }
            catch (Exception ex)
            {
                Log($"POST_RETRY account={account} instrument={instrument} primary_err={ex.Message} trying fallback");
            }

            // Fallback: direct Tailscale IP (in case MagicDNS isn't routing on this machine)
            url = WEBHOOK_FALLBACK;
            try
            {
                var content  = new StringContent(json, Encoding.UTF8, "application/json");
                var response = await _http.PostAsync(url, content).ConfigureAwait(false);
                long ms      = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - startMs;
                Log($"POSTED(fallback) account={account} instrument={instrument} status={(int)response.StatusCode} latency={ms}ms url={url}");
            }
            catch (Exception ex)
            {
                Log($"POST_FAILED account={account} instrument={instrument} err={ex.Message} — fill is in CSV only");
            }
        }

        // ── Helpers ───────────────────────────────────────────────────────────

        private void AppendCsv(string timestamp, string account, string instrument, string side,
                                int quantity, double price, string orderId, string executionId)
        {
            string dir  = Path.Combine(Globals.UserDataDir, "outputs");
            string file = Path.Combine(dir, $"RalphFills-{DateTime.UtcNow:yyyyMMdd}.csv");
            string line = $"{timestamp},{account},{instrument},{side},{quantity},{price},{orderId},{executionId}{Environment.NewLine}";
            lock (_csvLock)
            {
                File.AppendAllText(file, line, Encoding.UTF8);
            }
        }

        private void EnsureOutputDir()
        {
            string dir = Path.Combine(Globals.UserDataDir, "outputs");
            if (!Directory.Exists(dir))
                Directory.CreateDirectory(dir);
        }

        private static void Log(string msg) =>
            NinjaTrader.Code.Output.Process($"[RalphFillsExporter] {msg}", PrintTo.OutputTab1);
    }
}
