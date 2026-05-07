// RalphFillsExporter.cs — NinjaTrader 8 AddOn
//
// SETUP (one time):
//   1. Set AUTH_TOKEN below to the value of RALPH_NT_WEBHOOK_TOKEN from
//      dora:~/live/ralph-trades-v3/services/nt-webhook/.env
//   2. Copy this file to:
//      %USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphFillsExporter.cs
//   3. In NinjaScript Editor press F5 to compile, then restart NinjaTrader.
//      AddOns auto-load on startup — no Tools menu enable step required.
//
// WHAT IT DOES:
//   - Subscribes to Account.ExecutionUpdate for EVERY account (no filtering).
//   - On each fill: logs to NT Output tab, appends to local CSV, POSTs JSON
//     to dora:8900/fills over Tailscale. Primary URL uses MagicDNS; falls
//     back to Tailscale IP if DNS fails.
//   - CSV audit trail: Documents\NinjaTrader 8\outputs\RalphFills-YYYYMMDD.csv
//   - Auto-exports an NT Grid CSV at session close (16:05 ET) to
//     %USERPROFILE%\live\ninjatrader\backtests\ for post-market audit.
//
// DEPLOY NOTES:
//   - Do not commit AUTH_TOKEN to git. This file lives in the repo as a
//     template; fill in the token locally before saving to the NT machine.
//   - After any code change: F5 in NinjaScript Editor, then restart NinjaTrader.

#region Using declarations
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Threading;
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

        // Session-end grid export at 16:05 ET
        private static readonly TimeSpan GRID_EXPORT_ET = new TimeSpan(16, 5, 0);

        private struct ExecRow
        {
            public DateTime TimeUtc;
            public string ExecId;     // use ex.ExecutionId (NT native UUID)
            public string Instrument; // ex.Instrument.FullName e.g. "MES JUN26"
            public string Account;
            public double Price;
            public int Quantity;
            public MarketPosition Position;
            public string OrderId;
        }

        private HttpClient _http;
        private readonly object _csvLock = new object();
        private readonly HashSet<Account> _subscribed = new HashSet<Account>();

        private readonly List<ExecRow> _execBuffer = new List<ExecRow>();
        private readonly object _bufferLock = new object();
        private Timer _gridTimer;
        private TimeZoneInfo _etZone;
        private DateTime _lastGridExportDateEt = DateTime.MinValue;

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
                _etZone = ResolveEasternZone();
                EnsureBacktestsDir();
                _gridTimer = new Timer(
                    _ => SafeMaybeFireGridExport(),
                    null,
                    TimeSpan.FromMinutes(1),
                    TimeSpan.FromMinutes(1));

                // Subscribe to AccountStatusUpdate to catch accounts as they come online.
                // Do NOT enumerate Account.All here — it races with NT's account init thread
                // and causes "Object reference not set to an instance of an object" NRE on startup.
                Account.AccountStatusUpdate += OnAccountStatusUpdate;
                Log("Configure complete — waiting for accounts");
            }
            else if (State == State.Active)
            {
                // Safe to enumerate Account.All here — platform is fully initialized.
                // Also catches any accounts that came online before AccountStatusUpdate fired.
                lock (Account.All)
                {
                    foreach (Account acct in Account.All)
                        TrySubscribeAccount(acct);
                }
                Log($"Active — subscribed to {_subscribed.Count} account(s)");
            }
            else if (State == State.Terminated)
            {
                Account.AccountStatusUpdate -= OnAccountStatusUpdate;
                lock (_subscribed)
                {
                    foreach (Account acct in _subscribed)
                        acct.ExecutionUpdate -= OnAccountExecution;
                    _subscribed.Clear();
                }
                _gridTimer?.Dispose();
                _gridTimer = null;
                _http?.Dispose();
                _http = null;
                Log("Terminated — all account subscriptions removed");
            }
        }

        // ── Account subscription helpers ──────────────────────────────────────

        private void OnAccountStatusUpdate(object sender, AccountStatusEventArgs e)
        {
            TrySubscribeAccount(e.Account);
        }

        private void TrySubscribeAccount(Account acct)
        {
            if (acct == null) return;
            lock (_subscribed)
            {
                if (_subscribed.Add(acct))
                {
                    acct.ExecutionUpdate += OnAccountExecution;
                    Log($"Subscribed account={acct.Name}");
                }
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

            // Buffer for Grid CSV export at session close
            try
            {
                lock (_bufferLock)
                {
                    _execBuffer.Add(new ExecRow
                    {
                        TimeUtc    = DateTime.SpecifyKind(ex.Time, DateTimeKind.Utc),
                        ExecId     = ex.ExecutionId ?? executionId,
                        Instrument = ex.Instrument?.FullName ?? "unknown",
                        Account    = account,
                        Price      = price,
                        Quantity   = quantity,
                        Position   = ex.MarketPosition,
                        OrderId    = orderId,
                    });
                }
            }
            catch (Exception bufEx)
            {
                Log($"BUFFER_APPEND_FAILED err={bufEx.Message}");
            }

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

        // ── Grid CSV export (runs at session close) ────────────────────────

        private void SafeMaybeFireGridExport()
        {
            try { MaybeFireGridExport(); }
            catch (Exception ex) { Log($"GRID_EXPORT_CHECK_FAILED err={ex.Message}"); }
        }

        private void MaybeFireGridExport()
        {
            DateTime nowEt = TimeZoneInfo.ConvertTimeFromUtc(DateTime.UtcNow, _etZone);
            if (nowEt.DayOfWeek == DayOfWeek.Saturday || nowEt.DayOfWeek == DayOfWeek.Sunday) return;
            if (nowEt.TimeOfDay < GRID_EXPORT_ET) return;
            if (_lastGridExportDateEt.Date == nowEt.Date) return;

            Log($"GRID_EXPORT_TRIGGER nowEt={nowEt:yyyy-MM-dd HH:mm}");
            FireGridExport(nowEt.Date);  // sets _lastGridExportDateEt inside on success
        }

        private void FireGridExport(DateTime sessionDateEt)
        {
            List<ExecRow> snapshot;
            lock (_bufferLock)
            {
                snapshot = new List<ExecRow>(_execBuffer);
            }

            // C:\backtests is the Syncthing-watched folder on the Windows NT host.
            // %USERPROFILE%\live\ninjatrader\backtests is NOT synced — auto-export CSVs
            // landed there and were stranded on the box (observed 2026-05-06).
            string dir = @"C:\backtests";

            DateTime nowEt = TimeZoneInfo.ConvertTimeFromUtc(DateTime.UtcNow, _etZone);
            string timeStr = nowEt.ToString("hh-mm", CultureInfo.InvariantCulture);
            string ampm    = nowEt.Hour < 12 ? "AM" : "PM";
            string filename = $"NinjaTrader Grid {sessionDateEt:yyyy-MM-dd} {timeStr} {ampm}.csv";
            string path     = Path.Combine(dir, filename);

            var sb = new StringBuilder();
            sb.AppendLine("Time,Category,Message,");

            int rowCount = 0;
            foreach (ExecRow row in snapshot)
            {
                DateTime rowEt = TimeZoneInfo.ConvertTimeFromUtc(row.TimeUtc, _etZone);
                if (rowEt.Date != sessionDateEt) continue;

                // Timestamp: "M/d/yyyy h:mm:ss tt" (non-padded, UTC since NT clock = UTC)
                string ts   = row.TimeUtc.ToString("M/d/yyyy h:mm:ss tt", CultureInfo.InvariantCulture);
                // Short time for trailing Time field
                string tsShort = row.TimeUtc.ToString("M/d/yyyy h:mm tt", CultureInfo.InvariantCulture);
                string pos  = row.Position == MarketPosition.Long ? "Long" : "Short";
                string priceStr = row.Price.ToString("G", CultureInfo.InvariantCulture);
                string msg  = $"Execution='{row.ExecId}' Instrument='{row.Instrument}' Account='{row.Account}' " +
                              $"Exchange=Default Price={priceStr} Quantity={row.Quantity} " +
                              $"Market position={pos} Operation=Operation_Add Order='{row.OrderId}' " +
                              $"Time='{tsShort}'";

                sb.AppendLine($"{ts},Execution,{msg},");
                rowCount++;
            }

            lock (_csvLock)
            {
                File.WriteAllText(path, sb.ToString(), Encoding.UTF8);
            }

            _lastGridExportDateEt = sessionDateEt;  // mark done AFTER successful write
            Log($"GRID_EXPORT_DONE file={filename} rows={rowCount} session_date={sessionDateEt:yyyy-MM-dd}");
        }

        private void EnsureBacktestsDir()
        {
            try
            {
                string dir = @"C:\backtests";
                if (!Directory.Exists(dir))
                    Directory.CreateDirectory(dir);
            }
            catch (Exception ex)
            {
                Log($"GRID_DIR_FAILED err={ex.Message}");
            }
        }

        private TimeZoneInfo ResolveEasternZone()
        {
            try { return TimeZoneInfo.FindSystemTimeZoneById("Eastern Standard Time"); }
            catch (Exception ex)
            {
                Log($"ET_ZONE_FALLBACK err={ex.Message} — using UTC; grid export will fire at 22:05 UTC");
                return TimeZoneInfo.Utc;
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
