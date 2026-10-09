// Executable unit tests for RalphFeedSelfHeal.HealCore (#2115 v2).
// Compiled by nt_feed_self_heal_core.test.sh together with the core block that
// is extracted verbatim from services/nt-webhook/RalphTickHeartbeatExporter.cs.
using System;
using System.Collections.Generic;
using NinjaTrader.NinjaScript.AddOns.RalphFeedSelfHeal;

public static class FeedSelfHealCoreTests
{
    private static int _passed;
    private static readonly List<string> _failures = new List<string>();
    private static readonly DateTime T0 = new DateTime(2026, 10, 8, 9, 15, 0, DateTimeKind.Utc);

    private static void Check(bool condition, string name)
    {
        if (condition) _passed++;
        else _failures.Add(name);
    }

    // Unless a test overrides it, the monotonic clock advances with the wall clock.
    private static double Mono(DateTime now) { return 1000 + (now - T0).TotalSeconds; }

    private static HealObservation Healthy(DateTime now)
    {
        return new HealObservation
        {
            NowUtc = now,
            MonoSeconds = Mono(now),
            SecondsSinceStartup = 3600,
            HealEnabled = true,
            StateReadable = true,
            CandidateKey = "IBKR",
            CandidateLink = LinkState.Connected,
            CandidatePriceConnected = true,
            EligibleCount = 20,
            DeadClusterCount = 0,
            FreshPeerCount = 20,
            TargetLink = LinkState.Connected,
            TargetPriceConnected = true,
        };
    }

    // The 2026-10-08 incident shape: 18 of 20 fronts dead together, 2 fresh.
    private static HealObservation Incident(DateTime now)
    {
        HealObservation o = Healthy(now);
        o.DeadClusterCount = 18;
        o.FreshPeerCount = 2;
        return o;
    }

    // Every eligible front dead, no fresh peer, all in session across the window.
    private static HealObservation AllDead(int eligible, double freshestDeadAgeSeconds)
    {
        HealObservation o = Healthy(T0);
        o.EligibleCount = eligible;
        o.DeadCount = eligible;
        o.DeadClusterCount = eligible;
        o.FreshPeerCount = 0;
        o.AllDeadWindowEligibleCount = eligible;
        o.FreshestDeadAgeSeconds = freshestDeadAgeSeconds;
        return o;
    }

    private static HealObservation Target(DateTime now, LinkState link, bool price)
    {
        HealObservation o = Healthy(now);
        o.CandidateKey = null;
        o.TargetLink = link;
        o.TargetPriceConnected = price;
        return o;
    }

    private static HealMemory StartedHeal(DateTime now)
    {
        var m = new HealMemory();
        HealCore.Step(m, Incident(now));
        HealDecision d = HealCore.Step(m, Incident(now.AddSeconds(15)));
        if (d.Action != HealAction.PersistAndDisconnect) throw new Exception("setup: heal did not start");
        return m;
    }

    public static int Main()
    {
        // ── Detection ───────────────────────────────────────────────────────
        Check(HealCore.DetectionHolds(Incident(T0)), "incident shape is detected");

        var o = Incident(T0); o.DeadClusterCount = 2; o.EligibleCount = 3;
        Check(!HealCore.DetectionHolds(o), "fewer than 3 clustered dead never heals");
        o = Incident(T0); o.DeadClusterCount = 3; o.EligibleCount = 7;
        Check(!HealCore.DetectionHolds(o), "3 of 7 (<50%) never heals");
        o = Incident(T0); o.DeadClusterCount = 3; o.EligibleCount = 6;
        Check(HealCore.DetectionHolds(o), "3 of 6 (=50%) heals");
        o = Incident(T0); o.FreshPeerCount = 0;
        Check(!HealCore.DetectionHolds(o), "no fresh peer (market closed/halted) never heals");
        o = Incident(T0); o.CandidatePriceConnected = false;
        Check(!HealCore.DetectionHolds(o), "price feed not connected never heals");
        o = Incident(T0); o.CandidateLink = LinkState.Transitional;
        Check(!HealCore.DetectionHolds(o), "non-connected candidate never heals");
        o = Incident(T0); o.CandidateKey = null;
        Check(!HealCore.DetectionHolds(o), "no IBKR candidate never heals");

        // Clustering: 2026-10-08 arrivals 08:59:37..09:00:13 are one cluster;
        // staggered natural quiet is not.
        var clustered = new List<DateTime>();
        for (int i = 0; i < 18; i++) clustered.Add(new DateTime(2026, 10, 8, 8, 59, 37, DateTimeKind.Utc).AddSeconds(i * 2));
        Check(HealCore.LargestCluster(clustered, HealCore.DeadClusterWindow) == 18, "incident arrivals form one cluster");
        var staggered = new List<DateTime>
        {
            T0.AddMinutes(-40), T0.AddMinutes(-31), T0.AddMinutes(-22), T0.AddMinutes(-13),
        };
        Check(HealCore.LargestCluster(staggered, HealCore.DeadClusterWindow) == 1, "staggered quiet is not a cluster");
        Check(HealCore.LargestCluster(new List<DateTime>(), HealCore.DeadClusterWindow) == 0, "empty cluster is 0");
        Check(HealCore.LargestCluster(null, HealCore.DeadClusterWindow) == 0, "null cluster is 0");
        var monoClustered = new List<double>();
        for (int i = 0; i < 18; i++) monoClustered.Add(5000 + i * 2);
        Check(HealCore.LargestCluster(monoClustered, HealCore.DeadClusterWindow.TotalSeconds) == 18, "monotonic: incident arrivals form one cluster");
        Check(HealCore.LargestCluster(new List<double> { 100, 640, 1180, 1720 }, HealCore.DeadClusterWindow.TotalSeconds) == 1, "monotonic: staggered quiet is not a cluster");
        Check(HealCore.LargestCluster(new List<double> { 10, 10, 190, 191 }, 180) == 3, "monotonic: window is inclusive of exactly 180s");

        // ── All-dead branch (#2156): every eligible front dead, no fresh peer ──
        Check(HealCore.DetectionTrigger(Incident(T0)) == "peer", "incident with fresh peers is a peer trigger");
        Check(HealCore.DetectionTrigger(AllDead(3, 1200)) == "all_dead", "all-dead fires at 3/3 past 20 minutes");
        Check(HealCore.DetectionTrigger(AllDead(2, 12000)) == null, "all-dead never fires with only 2 eligible");
        Check(HealCore.DetectionTrigger(AllDead(20, 1199)) == null, "all-dead never fires under 20 minutes");
        Check(HealCore.DetectionTrigger(AllDead(20, 600)) == null, "all-dead never fires at the 10-minute peer threshold");
        HealObservation ao = AllDead(20, 12000); ao.CandidatePriceConnected = false;
        Check(HealCore.DetectionTrigger(ao) == null, "all-dead never fires with price disconnected");
        ao = AllDead(20, 12000); ao.CandidateLink = LinkState.Transitional;
        Check(HealCore.DetectionTrigger(ao) == null, "all-dead never fires with the connection not Connected");
        ao = AllDead(20, 1200); ao.DeadCount = 19;
        Check(HealCore.DetectionTrigger(ao) == null, "all-dead needs EVERY eligible front dead");
        ao = AllDead(5, 1200); ao.AllDeadWindowEligibleCount = 4;
        Check(HealCore.DetectionTrigger(ao) == null, "all-dead needs session coverage across the whole window");
        ao = AllDead(3, 1199); // freshest dead age, not oldest: one long-dead front cannot shorten patience
        Check(HealCore.DetectionTrigger(ao) == null, "all-dead measures from the freshest dead front");
        ao = AllDead(20, 12000); ao.FreshPeerCount = 1;
        Check(HealCore.DetectionTrigger(ao) != "all_dead", "any fresh peer means the all-dead branch never applies");
        var am = new HealMemory();
        HealCore.Step(am, AllDead(18, 1200));
        HealDecision ad = HealCore.Step(am, AllDead(18, 1215));
        Check(ad.Action == HealAction.PersistAndDisconnect, "all-dead goes through the same two-evaluation start");
        am = new HealMemory { UtcDay = T0.Date, HealsToday = HealCore.MaxHealsPerUtcDay };
        HealCore.Step(am, AllDead(18, 1200)); ad = HealCore.Step(am, AllDead(18, 1215));
        Check(ad.Action == HealAction.None && ad.Event == "SUPPRESSED_DAILY_CAP", "all-dead shares the daily cap");

        // ── Idle: two consecutive evaluations, kill switch, state, caps ───────
        var m = new HealMemory();
        HealDecision d = HealCore.Step(m, Incident(T0));
        Check(d.Action == HealAction.None && m.Phase == HealPhase.Idle, "first suspect evaluation does not act");
        d = HealCore.Step(m, Incident(T0.AddSeconds(15)));
        Check(d.Action == HealAction.PersistAndDisconnect, "second consecutive evaluation starts the heal");
        Check(m.Phase == HealPhase.Disconnecting && m.ObligationActive && m.ObligationName == "IBKR", "heal records a durable obligation");
        Check(d.PersistNeeded && m.HealsToday == 1, "heal counts toward the daily cap and persists");

        m = new HealMemory();
        HealCore.Step(m, Incident(T0));
        HealCore.Step(m, Healthy(T0.AddSeconds(15)));
        d = HealCore.Step(m, Incident(T0.AddSeconds(30)));
        Check(d.Action == HealAction.None, "a healthy evaluation resets the consecutive count");

        m = new HealMemory();
        o = Incident(T0); o.HealEnabled = false;
        HealCore.Step(m, o); d = HealCore.Step(m, o);
        Check(d.Action == HealAction.None, "kill switch blocks new heals");

        m = new HealMemory();
        o = Incident(T0); o.StateReadable = false;
        HealCore.Step(m, o); d = HealCore.Step(m, o);
        Check(d.Action == HealAction.None, "unreadable persisted state blocks new heals");

        m = new HealMemory { UtcDay = T0.Date, HealsToday = HealCore.MaxHealsPerUtcDay };
        HealCore.Step(m, Incident(T0)); d = HealCore.Step(m, Incident(T0.AddSeconds(15)));
        Check(d.Action == HealAction.None && d.Event == "SUPPRESSED_DAILY_CAP", "persisted daily cap blocks a third heal");

        m = new HealMemory { UtcDay = T0.Date, HealsToday = HealCore.MaxHealsPerUtcDay };
        HealCore.Step(m, Incident(T0.AddDays(1)));
        d = HealCore.Step(m, Incident(T0.AddDays(1).AddSeconds(15)));
        Check(d.Action == HealAction.PersistAndDisconnect, "daily cap resets on a new UTC day");

        m = new HealMemory { UtcDay = T0.Date, LockoutUtcDay = T0.Date };
        HealCore.Step(m, Incident(T0)); d = HealCore.Step(m, Incident(T0.AddSeconds(15)));
        Check(d.Action == HealAction.None && d.Event == "SUPPRESSED_LOCKOUT", "ineffective lockout blocks heals for the day");

        m = new HealMemory();
        o = Incident(T0); o.Terminating = true;
        HealCore.Step(m, o); d = HealCore.Step(m, o);
        Check(d.Action == HealAction.None && m.Phase == HealPhase.Idle, "terminating never acts");

        m = new HealMemory();
        HealCore.Step(m, Incident(T0));
        o = Incident(T0.AddSeconds(15)); o.CandidateKey = "IBKR-2";
        d = HealCore.Step(m, o);
        Check(d.Action == HealAction.None, "a different candidate connection restarts the count");

        // ── Disconnecting ─────────────────────────────────────────────────────
        m = StartedHeal(T0);
        DateTime t = T0.AddSeconds(30);
        d = HealCore.Step(m, Target(t, LinkState.Connected, true));
        Check(d.Action == HealAction.None && m.Phase == HealPhase.Disconnecting, "waits for the disconnect to be observed");
        d = HealCore.Step(m, Target(t.AddSeconds(5), LinkState.Disconnected, false));
        Check(m.Phase == HealPhase.Reconnecting && d.Action == HealAction.None, "observed Disconnected moves to Reconnecting without a same-tick Connect");

        m = StartedHeal(T0);
        d = HealCore.Step(m, Target(T0.AddSeconds(15 + 121), LinkState.Unknown, false));
        Check(m.Phase == HealPhase.Reconnecting && m.ObligationActive, "unobserved disconnect still hands the obligation to Reconnecting (never strands)");

        // ── Reconnecting ──────────────────────────────────────────────────────
        m = StartedHeal(T0);
        t = T0.AddSeconds(20);
        HealCore.Step(m, Target(t, LinkState.Disconnected, false));
        d = HealCore.Step(m, Target(t.AddSeconds(15), LinkState.Disconnected, false));
        Check(d.Action == HealAction.Connect && m.ConnectAttempts == 1, "disconnected target gets Connect");
        d = HealCore.Step(m, Target(t.AddSeconds(30), LinkState.Disconnected, false));
        Check(d.Action == HealAction.None, "retry waits for the fast interval");
        d = HealCore.Step(m, Target(t.AddSeconds(15 + 90), LinkState.Disconnected, false));
        Check(d.Action == HealAction.Connect && m.ConnectAttempts == 2, "retries after the fast interval");

        foreach (LinkState waiting in new[] { LinkState.Transitional, LinkState.Unknown })
        {
            m = StartedHeal(T0);
            HealCore.Step(m, Target(T0.AddSeconds(20), LinkState.Disconnected, false));
            d = HealCore.Step(m, Target(T0.AddSeconds(500), waiting, false));
            Check(d.Action == HealAction.None, "never Connect while target is " + waiting);
        }
        m = StartedHeal(T0);
        HealCore.Step(m, Target(T0.AddSeconds(20), LinkState.Disconnected, false));
        d = HealCore.Step(m, Target(T0.AddSeconds(500), LinkState.Connected, false));
        Check(d.Action == HealAction.None && m.Phase == HealPhase.Reconnecting, "Connected without price waits, never duplicates");

        // Fast retries then slow retries, indefinitely (never gives up early).
        m = StartedHeal(T0);
        t = T0.AddSeconds(20);
        HealCore.Step(m, Target(t, LinkState.Disconnected, false));
        int connects = 0;
        for (int i = 1; i <= 4 * 60 * 6; i++) // 6 hours of 15s ticks
        {
            d = HealCore.Step(m, Target(t.AddSeconds(15 * i), LinkState.Disconnected, false));
            if (d.Action == HealAction.Connect) connects++;
        }
        Check(connects >= 70 && connects <= 80, "keeps retrying for hours (got " + connects + ")");
        Check(m.Phase == HealPhase.Reconnecting && m.ObligationActive, "obligation persists through repeated failures");

        // Obligation age cap: no more Connect after 24h, obligation retained.
        m = StartedHeal(T0);
        HealCore.Step(m, Target(T0.AddSeconds(20), LinkState.Disconnected, false));
        d = HealCore.Step(m, Target(T0.AddHours(25), LinkState.Disconnected, false));
        Check(d.Action == HealAction.None && d.Event == "OBLIGATION_EXPIRED" && m.ObligationActive, "expired obligation stops Connect but is retained");
        d = HealCore.Step(m, Target(T0.AddHours(25).AddSeconds(15), LinkState.Connected, true));
        Check(m.Phase == HealPhase.Verifying, "expired obligation can still verify once green");

        // Startup grace.
        m = new HealMemory { ObligationActive = true, ObligationName = "IBKR", ObligationSinceUtc = T0 };
        o = Target(T0.AddMinutes(1), LinkState.Disconnected, false); o.SecondsSinceStartup = 10;
        d = HealCore.Step(m, o);
        Check(m.Phase == HealPhase.Reconnecting && d.Event == "OBLIGATION_RESUMED", "fresh instance resumes a persisted obligation");
        o.NowUtc = T0.AddMinutes(1).AddSeconds(15); o.MonoSeconds = Mono(o.NowUtc); o.SecondsSinceStartup = 25;
        d = HealCore.Step(m, o);
        Check(d.Action == HealAction.None, "no Connect inside the startup grace");
        o.NowUtc = T0.AddMinutes(3); o.MonoSeconds = Mono(o.NowUtc); o.SecondsSinceStartup = 120;
        d = HealCore.Step(m, o);
        Check(d.Action == HealAction.Connect, "Connect after the startup grace");

        // Obligation survives a kill switch flip and a UTC day change.
        m = StartedHeal(T0);
        HealCore.Step(m, Target(T0.AddSeconds(20), LinkState.Disconnected, false));
        o = Target(T0.Date.AddDays(1).AddMinutes(1), LinkState.Disconnected, false); o.HealEnabled = false; // next UTC day, < 24h after the heal
        d = HealCore.Step(m, o);
        Check(d.Action == HealAction.Connect && m.HealsToday == 0, "obligation is honored after a day change with the kill switch off");

        // ── Verifying ─────────────────────────────────────────────────────────
        m = StartedHeal(T0);
        t = T0.AddSeconds(20);
        HealCore.Step(m, Target(t, LinkState.Disconnected, false));
        HealCore.Step(m, Target(t.AddSeconds(15), LinkState.Disconnected, false)); // Connect
        d = HealCore.Step(m, Target(t.AddSeconds(30), LinkState.Connected, true));
        Check(m.Phase == HealPhase.Verifying && d.Event == "RECONNECTED", "green target moves to Verifying");
        d = HealCore.Step(m, Target(t.AddSeconds(60), LinkState.Disconnected, false));
        Check(m.Phase == HealPhase.Reconnecting && m.ObligationActive && d.Event == "VERIFY_LOST_GREEN", "drop during verify returns to Reconnecting with the obligation");
        d = HealCore.Step(m, Target(t.AddSeconds(200), LinkState.Disconnected, false));
        Check(d.Action == HealAction.Connect, "reconnects after a verify-time drop");
        HealCore.Step(m, Target(t.AddSeconds(215), LinkState.Connected, true));
        o = Target(t.AddSeconds(215 + 299), LinkState.Connected, true); o.VerifyEligibleCount = 18; o.VerifyRecoveredCount = 18;
        d = HealCore.Step(m, o);
        Check(m.Phase == HealPhase.Verifying && m.ObligationActive, "obligation not cleared before 5 green minutes");
        o.NowUtc = t.AddSeconds(215 + 300); o.MonoSeconds = Mono(o.NowUtc);
        d = HealCore.Step(m, o);
        Check(m.Phase == HealPhase.Idle && !m.ObligationActive && d.Event == "RECOVERED" && d.PersistNeeded, "5 green minutes with all fronts back clears the obligation");
        Check(m.LockoutUtcDay != T0.Date, "full recovery does not lock out");

        m = StartedHeal(T0);
        HealCore.Step(m, Target(T0.AddSeconds(20), LinkState.Disconnected, false));
        HealCore.Step(m, Target(T0.AddSeconds(40), LinkState.Connected, true));
        o = Target(T0.AddSeconds(40 + 300), LinkState.Connected, true); o.VerifyEligibleCount = 18; o.VerifyRecoveredCount = 17;
        d = HealCore.Step(m, o);
        Check(d.Event == "INEFFECTIVE" && m.LockoutUtcDay == T0.Date && !m.ObligationActive, "partial recovery is ineffective: lockout, connection kept up");

        m = StartedHeal(T0);
        HealCore.Step(m, Target(T0.AddSeconds(20), LinkState.Disconnected, false));
        HealCore.Step(m, Target(T0.AddSeconds(40), LinkState.Connected, true));
        o = Target(T0.AddSeconds(40 + 300), LinkState.Connected, true); o.VerifyEligibleCount = 0;
        d = HealCore.Step(m, o);
        Check(d.Event == "VERIFY_INCONCLUSIVE" && m.LockoutUtcDay != T0.Date && !m.ObligationActive, "inconclusive verify clears without lockout");

        // Termination mid-heal: no action, obligation untouched.
        m = StartedHeal(T0);
        HealCore.Step(m, Target(T0.AddSeconds(20), LinkState.Disconnected, false));
        o = Target(T0.AddSeconds(200), LinkState.Disconnected, false); o.Terminating = true;
        d = HealCore.Step(m, o);
        Check(d.Action == HealAction.None && m.ObligationActive, "termination never connects and keeps the obligation");

        // Wall-clock steps never move a deadline: durations use the monotonic clock.
        m = StartedHeal(T0);
        o = Target(T0.AddMinutes(-10), LinkState.Connected, true); o.MonoSeconds = Mono(T0) + 20;
        d = HealCore.Step(m, o);
        Check(m.Phase == HealPhase.Disconnecting, "a backwards wall-clock step does not fire the disconnect deadline");
        o = Target(T0.AddHours(5), LinkState.Connected, true); o.MonoSeconds = Mono(T0) + 40;
        d = HealCore.Step(m, o);
        Check(m.Phase == HealPhase.Disconnecting, "a forward wall-clock jump does not fire the disconnect deadline");

        m = StartedHeal(T0);
        HealCore.Step(m, Target(T0.AddSeconds(20), LinkState.Disconnected, false));
        o = Target(T0.AddHours(25), LinkState.Disconnected, false); o.MonoSeconds = Mono(T0) + 200;
        d = HealCore.Step(m, o);
        Check(d.Action == HealAction.Connect && d.Event != "OBLIGATION_EXPIRED", "a +24h wall-clock jump does not expire the obligation");

        m = StartedHeal(T0);
        HealCore.Step(m, Target(T0.AddSeconds(20), LinkState.Disconnected, false));
        HealCore.Step(m, Target(T0.AddSeconds(40), LinkState.Connected, true));
        o = Target(T0.AddSeconds(40 + 600), LinkState.Connected, true); o.MonoSeconds = Mono(T0) + 55;
        o.VerifyEligibleCount = 18; o.VerifyRecoveredCount = 18;
        d = HealCore.Step(m, o);
        Check(m.Phase == HealPhase.Verifying && m.ObligationActive, "a forward wall-clock jump does not shorten the 5-minute verification");

        // A resumed obligation ages from its persisted wall-clock age plus monotonic time.
        m = new HealMemory { ObligationActive = true, ObligationName = "IBKR", ObligationSinceUtc = T0, ObligationAgeBaseSeconds = 23.5 * 3600 };
        o = Target(T0, LinkState.Disconnected, false);
        HealCore.Step(m, o); // resume
        o = Target(T0.AddMinutes(20), LinkState.Disconnected, false);
        d = HealCore.Step(m, o);
        Check(d.Action == HealAction.Connect, "resumed obligation still connects before 24h total age");
        o = Target(T0.AddMinutes(40), LinkState.Disconnected, false);
        d = HealCore.Step(m, o);
        Check(d.Event == "OBLIGATION_EXPIRED" && m.ObligationActive, "resumed obligation expires at 24h total age and is retained");

        // Single action per step, across a long randomized run.
        var rng = new Random(2115);
        m = new HealMemory();
        LinkState[] links = { LinkState.Unknown, LinkState.Disconnected, LinkState.Transitional, LinkState.Connected };
        bool everTwoActions = false;
        bool everConnectWhileNotDisconnected = false;
        for (int i = 0; i < 20000; i++)
        {
            o = rng.Next(3) == 0 ? Incident(T0.AddSeconds(15 * i)) : Healthy(T0.AddSeconds(15 * i));
            o.TargetLink = links[rng.Next(links.Length)];
            o.TargetPriceConnected = rng.Next(2) == 0;
            o.VerifyEligibleCount = rng.Next(4);
            o.VerifyRecoveredCount = rng.Next(4);
            HealPhase before = m.Phase;
            d = HealCore.Step(m, o);
            if (d.Action == HealAction.Connect && o.TargetLink != LinkState.Disconnected) everConnectWhileNotDisconnected = true;
            if (d.Action == HealAction.PersistAndDisconnect && before != HealPhase.Idle) everTwoActions = true;
        }
        Check(!everConnectWhileNotDisconnected, "randomized: Connect only when target is Disconnected");
        Check(!everTwoActions, "randomized: Disconnect only from Idle");

        Console.WriteLine("passed=" + _passed + " failed=" + _failures.Count);
        foreach (string f in _failures) Console.WriteLine("FAIL: " + f);
        return _failures.Count == 0 ? 0 : 1;
    }
}
