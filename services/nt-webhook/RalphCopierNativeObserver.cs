// Issue #1617 candidate: request-gated, read-only in-process inventory.
// This AddOn is not NinjaScript-compiled, loaded, or deployed by this change.
// The isolated reference compile is for source review only.
// It adds one fixed Tools-menu command; no observation occurs at startup.
//
// A present-master snapshot is a bounded non-authoritative candidate only.
// It remains blocked until source, runtime, and provenance bindings are reviewed.
// The observer never claims copier topology or write authority.

#region Using declarations
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Media3D;
using System.Windows.Interop;
using System.Windows.Automation;
using System.Windows.Threading;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using NinjaTrader.Cbi;
using NinjaTrader.Gui.Tools;
using NinjaTrader.NinjaScript;
using System.Runtime.InteropServices;
#endregion

namespace NinjaTrader.NinjaScript.AddOns
{
    public sealed class RalphCopierNativeObserver : AddOnBase
    {
        private const string ReservedMaster = "SimRalph-Test";
        private const string RequestPath = @"C:\ProgramData\RalphSharedConsole\native-observer\request.json";
        private const string ResponsePath = @"C:\ProgramData\RalphSharedConsole\native-observer\response.json";
        private const string ResponseTempPath = @"C:\ProgramData\RalphSharedConsole\native-observer\response.json.tmp";
        private const string RequestOwner = "copier-native-observation";
        private const string ApexAssemblyName = "Apex.Phoenix.NT8";
        private const string NativeObserverId = "ralph-native-copier-observer";
        private const string NativeObserverHost = "nt-windows";
        private const string NativeObserverSession = "administrator-interactive-console";
        private const string ApexWindowTypeName = "NinjaTrader.Gui.NinjaScript.ApexCopierWindow";
        private const string ApexTabTypeName = "NinjaTrader.Gui.NinjaScript.ApexCopierTab";
        private static readonly Guid ApexAssemblyMvid = new Guid("b136c905-d8b2-4f13-8fcd-ffbf3bb8e66a");
        private const string ApexAssemblySha256 = "21be78bad0a98aa8622db2f3cf0454bd779ec16bf6cb9a9af58d91bc74ba0a47";
        private const string MenuHeader = "Ralph read-only scoped observation";
        private const string MenuName = "RalphScopedObserve1617";
        private const int MaxWindows = 64;
        private const int MaxTabs = 256;
        private const int MaxNodes = 20000;
        private const int MaxRows = 1024;
        private static long _deadlineTimestamp;

        private readonly Dictionary<Window, MenuItem> _installed = new Dictionary<Window, MenuItem>();

        protected override void OnStateChange()
        {
            if (State == State.SetDefaults)
            {
                Name = "RalphCopierNativeObserver";
                Description = "Request-gated read-only copier inventory; no copier controls are changed.";
            }
        }

        protected override void OnWindowCreated(Window window)
        {
            if (window == null || window.GetType().FullName != "NinjaTrader.Gui.ControlCenter") return;
            try
            {
                window.Dispatcher.BeginInvoke(new Action(delegate
                {
                    try { InstallMenu(window); }
                    catch { /* Fixed fail-closed startup path; no exception text is logged. */ }
                }), DispatcherPriority.ContextIdle);
            }
            catch { /* Dispatcher may be closing; no exception text is logged. */ }
        }

        protected override void OnWindowDestroyed(Window window)
        {
            MenuItem item;
            if (window != null && _installed.TryGetValue(window, out item))
            {
                item.Click -= OnObserveClick;
                _installed.Remove(window);
            }
        }

        private void InstallMenu(Window window)
        {
            if (window == null || _installed.ContainsKey(window)) return;
            MenuItem tools = FindMenu(window, "Tools");
            if (tools == null) return;
            MenuItem item = new MenuItem { Header = MenuHeader, Name = MenuName, IsEnabled = true };
            AutomationProperties.SetAutomationId(item, MenuName);
            item.Click += OnObserveClick;
            tools.Items.Add(item);
            _installed.Add(window, item);
        }

        private static MenuItem FindMenu(DependencyObject root, string exactHeader)
        {
            foreach (DependencyObject node in Descendants(root, 4096, DeadlineAfterMilliseconds(250)))
            {
                MenuItem menu = node as MenuItem;
                if (menu != null && String.Equals(menu.Header as string, exactHeader, StringComparison.Ordinal))
                    return menu;
            }
            return null;
        }

        private void OnObserveClick(object sender, RoutedEventArgs args)
        {
            // The click handler is synchronous on the UI dispatcher. It accepts
            // no target/account/value arguments from the menu or caller.
            try { HandleRequest(Window.GetWindow(sender as DependencyObject)); }
            catch { /* Fail closed. No exception text or UI data is logged. */ }
        }

        private void HandleRequest(Window sourceWindow)
        {
            if (sourceWindow == null) return;
            const string requestDirectory = @"C:\ProgramData\RalphSharedConsole\native-observer";
            FileAttributes directoryAttributes = File.GetAttributes(requestDirectory);
            if ((directoryAttributes & (FileAttributes.ReparsePoint | FileAttributes.Directory)) != FileAttributes.Directory) return;
            if (!File.Exists(RequestPath) || File.Exists(ResponsePath) || File.Exists(ResponseTempPath)) return;
            FileAttributes attrs = File.GetAttributes(RequestPath);
            if ((attrs & FileAttributes.ReparsePoint) != 0 || (attrs & FileAttributes.Directory) != 0) return;
            FileInfo info = new FileInfo(RequestPath);
            if (info.Length < 2 || info.Length > 2048 || (DateTime.UtcNow - info.LastWriteTimeUtc).TotalSeconds > 5) return;

            JObject request = JObject.Parse(File.ReadAllText(RequestPath, Encoding.UTF8));
            string[] baseRequestFields = { "version", "nonce", "process_id", "session_id", "start_ticks", "window_handle", "owner", "lease_generation" };
            string[] captureRequestFields = { "version", "nonce", "process_id", "session_id", "start_ticks", "window_handle", "owner", "lease_generation",
                "phase", "copier_id", "durable_intent_id", "execution_claim_id", "pre_action_observation_id", "grant_id", "lease_id",
                "action_plan_digest", "desired_topology_digest", "exclusion_attestation_digest" };
            bool captureRequest = ExactString(request, "phase", 32) == "pre_action";
            string[] requestFields = captureRequest ? captureRequestFields : baseRequestFields;
            if (!request.Properties().Select(p => p.Name).OrderBy(s => s, StringComparer.Ordinal)
                    .SequenceEqual(requestFields.OrderBy(s => s, StringComparer.Ordinal), StringComparer.Ordinal)) return;
            string nonce = ExactString(request, "nonce", 32);
            if (nonce == null || nonce.Any(c => !Uri.IsHexDigit(c)) ||
                ExactInt(request, "version") != 1 || ExactInt(request, "process_id") != Process.GetCurrentProcess().Id ||
                ExactInt(request, "session_id") != Process.GetCurrentProcess().SessionId ||
                ExactLong(request, "lease_generation") < 1 || ExactString(request, "owner", 64) != RequestOwner || !LeaseMatches(request)) return;
            if (captureRequest && !ValidCaptureRequest(request)) return;

            long startTicks;
            using (Process process = Process.GetCurrentProcess())
                startTicks = process.StartTime.ToUniversalTime().Ticks;
            if (ExactString(request, "start_ticks", 19) != startTicks.ToString(CultureInfo.InvariantCulture)) return;
            long hwnd;
            if (!Int64.TryParse(ExactString(request, "window_handle", 20), NumberStyles.None,
                                CultureInfo.InvariantCulture, out hwnd) || hwnd <= 0 || hwnd > UInt32.MaxValue) return;
            IntPtr actualHwnd = new WindowInteropHelper(sourceWindow).Handle;
            uint actualPid;
            if (actualHwnd == IntPtr.Zero ||
                GetWindowThreadProcessId(actualHwnd, out actualPid) == 0 || actualPid != Process.GetCurrentProcess().Id) return;

            // Consume before inspecting, so duplicate menu notifications cannot
            // produce multiple snapshots for one request.
            File.Delete(RequestPath);
            _deadlineTimestamp = DeadlineAfterMilliseconds(750);
            Snapshot snapshot = CaptureInventory(new IntPtr(hwnd), ExactInt(request, "session_id"),
                captureRequest ? request : null);
            CheckDeadline(_deadlineTimestamp);
            if (!LeaseMatches(request)) throw new InvalidOperationException();
            string status = snapshot.Complete && snapshot.RootMatches && !snapshot.ReservedMasterPresent
                ? "target_master_absent"
                : snapshot.Complete && snapshot.RootMatches && snapshot.ReservedMasterPresent && snapshot.ReservedMasterCount == 1 &&
                  snapshot.TargetTabSelected && snapshot.TargetFilterEmpty && snapshot.TargetInstrumentExact &&
                  snapshot.RowSourceSetExact && snapshot.FollowerFound && snapshot.FollowerRatioOne &&
                  snapshot.FollowerCrossOff && snapshot.FollowerCopyOff
                    ? "reserved_master_candidate" : "not_ready";
            JObject response;
            if (!captureRequest) response = new JObject();
            else if (status != "reserved_master_candidate")
                response = CaptureRefusal(nonce, "capture_not_ready");
            else
            {
                try { response = BuildSignedPreActionCapture(request, snapshot, status, nonce, hwnd, startTicks); }
                catch { response = CaptureRefusal(nonce, "signer_unavailable"); }
            }
            if (!captureRequest)
            {
            response.Add("version", 1);
            response.Add("nonce", nonce);
            response.Add("status", status);
            response.Add("inventory_stable", snapshot.Complete);
            response.Add("root_identity_matches", snapshot.RootMatches);
            response.Add("target_master_present", snapshot.ReservedMasterPresent);
            response.Add("window_count", snapshot.WindowCount);
            response.Add("apex_window_count", snapshot.ApexWindowCount);
            response.Add("tab_count", snapshot.TabCount);
            response.Add("tab_selector_count", snapshot.SelectorCount);
            response.Add("reserved_master_count", snapshot.ReservedMasterCount);
            response.Add("expected_source_count", snapshot.ExpectedSourceCount);
            response.Add("row_count", snapshot.RowCount);
            response.Add("row_source_set_exact", snapshot.RowSourceSetExact);
            response.Add("filter_empty", snapshot.TargetFilterEmpty);
            response.Add("instrument_exact", snapshot.TargetInstrumentExact);
            response.Add("target_tab_selected", snapshot.TargetTabSelected);
            response.Add("copy_on_count", snapshot.CopyOnCount);
            response.Add("copy_off_count", snapshot.CopyOffCount);
            response.Add("cross_on_count", snapshot.CrossOnCount);
            response.Add("cross_off_count", snapshot.CrossOffCount);
            response.Add("follower_found", snapshot.FollowerFound);
            response.Add("follower_ratio_one", snapshot.FollowerRatioOne);
            response.Add("follower_cross_off", snapshot.FollowerCrossOff);
            response.Add("follower_copy_on", snapshot.FollowerCopyOn);
            response.Add("follower_copy_off", snapshot.FollowerCopyOff);
            response.Add("authoritative_topology", false);
            response.Add("complete", false);
            }
            byte[] bytes = new UTF8Encoding(false).GetBytes(response.ToString(Formatting.None));
            bool ownsTemporary = false;
            try
            {
                using (FileStream output = new FileStream(ResponseTempPath, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                {
                    ownsTemporary = true;
                    output.Write(bytes, 0, bytes.Length);
                    output.Flush(true);
                }
                if (File.Exists(ResponsePath)) throw new IOException();
                // Same-directory rename publishes only the complete, flushed
                // response. File.Move does not replace an existing response.
                File.Move(ResponseTempPath, ResponsePath);
                ownsTemporary = false;
            }
            finally
            {
                if (ownsTemporary && File.Exists(ResponseTempPath)) File.Delete(ResponseTempPath);
            }
        }

        private static bool ValidCaptureRequest(JObject request)
        {
            string[] uuidFields = { "durable_intent_id", "execution_claim_id", "grant_id", "lease_id" };
            foreach (string field in uuidFields)
            {
                string value = ExactString(request, field, 36);
                Guid parsed;
                if (value == null || !Guid.TryParseExact(value, "D", out parsed) ||
                    !String.Equals(parsed.ToString("D"), value, StringComparison.Ordinal)) return false;
            }
            string[] digestFields = { "action_plan_digest", "desired_topology_digest", "exclusion_attestation_digest" };
            foreach (string field in digestFields)
            {
                string value = ExactString(request, field, 64);
                if (value == null || value.Length != 64 || value.Any(ch => !((ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f')))) return false;
            }
            string observation = ExactString(request, "pre_action_observation_id", 256);
            return ExactString(request, "phase", 32) == "pre_action" &&
                   ExactString(request, "copier_id", 64) == "test-only:1617:SimRalph-test:ES:SimRalph-147" &&
                   observation != null && observation.Length > 0 &&
                   observation.All(ch => Char.IsLetterOrDigit(ch) || ch == '.' || ch == '_' || ch == ':' || ch == '-');
        }

        private static JObject BuildSignedPreActionCapture(JObject request, Snapshot snapshot,
                                                            string status, string nonce, long hwnd,
                                                            long startTicks)
        {
            if (status != "reserved_master_candidate" || !snapshot.Complete || !snapshot.RootMatches ||
                !snapshot.RowSourceSetExact || String.IsNullOrEmpty(snapshot.SourceRosterDigest))
                throw new InvalidOperationException();
            JObject capture = new JObject();
            capture.Add("protocol", "ralph-copier-native-capture-v1");
            capture.Add("phase", "pre_action");
            capture.Add("copier_id", ExactString(request, "copier_id", 64));
            capture.Add("durable_intent_id", ExactString(request, "durable_intent_id", 36));
            capture.Add("execution_claim_id", ExactString(request, "execution_claim_id", 36));
            capture.Add("pre_action_observation_id", ExactString(request, "pre_action_observation_id", 256));
            capture.Add("grant_id", ExactString(request, "grant_id", 36));
            capture.Add("lease_id", ExactString(request, "lease_id", 36));
            capture.Add("lease_generation", ExactLong(request, "lease_generation"));
            capture.Add("nonce", nonce);
            capture.Add("action_plan_digest", ExactString(request, "action_plan_digest", 64));
            capture.Add("desired_topology_digest", ExactString(request, "desired_topology_digest", 64));
            capture.Add("exclusion_attestation_digest", ExactString(request, "exclusion_attestation_digest", 64));
            capture.Add("observer_key_id", RalphNativeCaptureSigner.KeyId);
            capture.Add("observer_id", NativeObserverId);
            capture.Add("observer_host", NativeObserverHost);
            capture.Add("observer_session_id", NativeObserverSession);
            capture.Add("native_pid", Process.GetCurrentProcess().Id);
            capture.Add("native_process_start_ticks", startTicks);
            capture.Add("native_root_hwnd", hwnd);
            capture.Add("native_session_id", Process.GetCurrentProcess().SessionId);
            capture.Add("captured_at", DateTime.UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss.ffffff+00:00", CultureInfo.InvariantCulture));
            capture.Add("replay_id", "native-" + nonce);
            capture.Add("apex_assembly_sha256", ApexAssemblySha256);
            JObject addonProof = RalphNativeCaptureSigner.ReadBuildProof();
            foreach (JProperty proof in addonProof.Properties()) capture.Add(proof.Name, proof.Value.DeepClone());
            capture.Add("status", status);
            capture.Add("inventory_stable", snapshot.Complete);
            capture.Add("target_master_present", snapshot.ReservedMasterPresent);
            capture.Add("reserved_master_count", snapshot.ReservedMasterCount);
            capture.Add("target_tab_selected", snapshot.TargetTabSelected);
            capture.Add("filter_empty", snapshot.TargetFilterEmpty);
            capture.Add("instrument_exact", snapshot.TargetInstrumentExact);
            capture.Add("expected_source_count", snapshot.ExpectedSourceCount);
            capture.Add("row_count", snapshot.RowCount);
            capture.Add("row_source_set_exact", snapshot.RowSourceSetExact);
            capture.Add("follower_found", snapshot.FollowerFound);
            capture.Add("follower_ratio_one", snapshot.FollowerRatioOne);
            capture.Add("follower_cross_off", snapshot.FollowerCrossOff);
            capture.Add("follower_copy_off", snapshot.FollowerCopyOff);
            capture.Add("source_roster_digest", snapshot.SourceRosterDigest);
            capture.Add("authoritative_topology", false);
            capture.Add("signature", RalphNativeCaptureSigner.Sign(capture));
            return capture;
        }

        private static JObject CaptureRefusal(string nonce, string code)
        {
            if (code != "capture_not_ready" && code != "signer_unavailable")
                throw new InvalidOperationException();
            JObject value = new JObject();
            value.Add("protocol", "ralph-copier-native-capture-v1");
            value.Add("phase", "pre_action");
            value.Add("nonce", nonce);
            value.Add("failure_code", code);
            value.Add("authoritative_topology", false);
            return value;
        }

        private static bool LeaseMatches(JObject request)
        {
            const string leasePath = @"C:\ProgramData\RalphSharedConsole\ui-lease.json";
            try
            {
                FileAttributes attrs = File.GetAttributes(leasePath);
                if ((attrs & (FileAttributes.ReparsePoint | FileAttributes.Directory)) != 0) return false;
                FileInfo info = new FileInfo(leasePath);
                if (info.Length > 4096 || (DateTime.UtcNow - info.LastWriteTimeUtc).TotalSeconds > 3) return false;
                JObject lease = JObject.Parse(File.ReadAllText(leasePath, Encoding.UTF8));
                return ExactString(lease, "state", 16) == "AGENT_OWNED" &&
                       ExactString(lease, "owner", 64) == RequestOwner &&
                       ExactBool(lease, "rdp_latched") == false &&
                       ExactLong(lease, "generation") == ExactLong(request, "lease_generation");
            }
            catch { return false; }
        }

        private sealed class Snapshot
        {
            public bool Complete;
            public bool RootMatches;
            public bool ReservedMasterPresent;
            public int WindowCount;
            public int ApexWindowCount;
            public int TabCount;
            public int SelectorCount;
            public int ReservedMasterCount;
            public int ExpectedSourceCount;
            public int RowCount;
            public int CopyOnCount;
            public int CopyOffCount;
            public int CrossOnCount;
            public int CrossOffCount;
            public bool TargetTabSelected;
            public bool TargetFilterEmpty;
            public bool TargetInstrumentExact;
            public bool RowSourceSetExact;
            public bool FollowerFound;
            public bool FollowerRatioOne;
            public bool FollowerCrossOff;
            public bool FollowerCopyOn;
            public bool FollowerCopyOff;
            public string SourceRosterDigest;
            public readonly List<object> Identity = new List<object>();
            public readonly List<string> SemanticRows = new List<string>();
        }

        private static Snapshot CaptureInventory(IntPtr expectedRoot, int expectedSessionId, JObject captureRequest)
        {
            Assembly apexAssembly = AssemblyProof();
            Snapshot first = ReadInventory(expectedRoot, expectedSessionId, apexAssembly, captureRequest);
            Snapshot second = ReadInventory(expectedRoot, expectedSessionId, apexAssembly, captureRequest);
            first.Complete = first.Complete && second.Complete &&
                first.RootMatches && second.RootMatches &&
                first.WindowCount == second.WindowCount && first.ApexWindowCount == second.ApexWindowCount &&
                first.TabCount == second.TabCount && first.SelectorCount == second.SelectorCount &&
                first.ReservedMasterPresent == second.ReservedMasterPresent && first.ReservedMasterCount == second.ReservedMasterCount &&
                first.ExpectedSourceCount == second.ExpectedSourceCount && first.RowCount == second.RowCount &&
                first.CopyOnCount == second.CopyOnCount && first.CopyOffCount == second.CopyOffCount &&
                first.CrossOnCount == second.CrossOnCount && first.CrossOffCount == second.CrossOffCount &&
                first.TargetTabSelected == second.TargetTabSelected && first.TargetFilterEmpty == second.TargetFilterEmpty &&
                first.TargetInstrumentExact == second.TargetInstrumentExact && first.RowSourceSetExact == second.RowSourceSetExact &&
                first.FollowerFound == second.FollowerFound && first.FollowerRatioOne == second.FollowerRatioOne &&
                first.FollowerCrossOff == second.FollowerCrossOff && first.FollowerCopyOn == second.FollowerCopyOn &&
                first.FollowerCopyOff == second.FollowerCopyOff &&
                String.Equals(first.SourceRosterDigest, second.SourceRosterDigest, StringComparison.Ordinal) &&
                SameIdentity(first.Identity, second.Identity) &&
                first.SemanticRows.SequenceEqual(second.SemanticRows, StringComparer.Ordinal);
            return first;
        }

        private static Snapshot ReadInventory(IntPtr expectedRoot, int expectedSessionId, Assembly apexAssembly,
                                              JObject captureRequest)
        {
            Snapshot result = new Snapshot();
            try
            {
                WindowCollection windows = Application.Current.Windows;
                if (windows == null || windows.Count > MaxWindows) return result;
                result.WindowCount = windows.Count;
                result.Complete = true;
                int matchingRoots = 0;
                bool expectedRootVisibleAndEnabled = false;
                foreach (Window window in windows)
                {
                    CheckDeadline(_deadlineTimestamp);
                    result.Identity.Add(window);
                    if (window == null || window.GetType().FullName != ApexWindowTypeName ||
                        window.GetType().Assembly != apexAssembly ||
                        window.GetType().Module.ModuleVersionId != ApexAssemblyMvid) continue;
                    Window apex = window;
                    result.ApexWindowCount++;
                    result.Identity.Add(apex);
                    IntPtr apexHandle = new WindowInteropHelper(apex).Handle;
                    if (apexHandle == expectedRoot)
                    {
                        matchingRoots++;
                        uint nativePid;
                        bool nativeWindowMatches = GetWindowThreadProcessId(apexHandle, out nativePid) != 0 &&
                            nativePid == (uint)Process.GetCurrentProcess().Id && IsWindow(apexHandle) && IsWindowVisible(apexHandle);
                        expectedRootVisibleAndEnabled = nativeWindowMatches && apex.IsVisible && apex.IsEnabled &&
                            Process.GetCurrentProcess().SessionId == expectedSessionId;
                        if (!expectedRootVisibleAndEnabled) result.Complete = false;
                    }
                    List<TabControl> tabControls = Descendants(apex, MaxNodes, _deadlineTimestamp).OfType<TabControl>().ToList();
                    if (tabControls.Count != 1) { result.Complete = false; continue; }
                    result.Identity.Add(tabControls[0]);
                    List<DependencyObject> tabs = new List<DependencyObject>();
                    foreach (object tabItem in tabControls[0].Items)
                    {
                        CheckDeadline(_deadlineTimestamp);
                        result.Identity.Add(tabItem);
                        DependencyObject tab = ExactTabContent(tabItem, apexAssembly);
                        if (tab == null) { result.Complete = false; continue; }
                        tabs.Add(tab);
                    }
                    if (tabs.Count > MaxTabs) return new Snapshot();
                    result.TabCount += tabs.Count;
                    foreach (DependencyObject tab in tabs)
                    {
                        CheckDeadline(_deadlineTimestamp);
                        result.Identity.Add(tab);
                        List<AccountSelector> accounts = Descendants(tab, MaxNodes, _deadlineTimestamp).OfType<AccountSelector>().ToList();
                        List<InstrumentSelector> instruments = Descendants(tab, MaxNodes, _deadlineTimestamp).OfType<InstrumentSelector>().ToList();
                        if (accounts.Count != 1 || instruments.Count != 1) { result.Complete = false; continue; }
                        result.SelectorCount += 2;
                        result.Identity.Add(accounts[0]);
                        result.Identity.Add(instruments[0]);
                        Account selected = accounts[0].SelectedAccount;
                        Instrument instrument = instruments[0].Instrument;
                        if (selected == null || instrument == null) { result.Complete = false; continue; }
                        result.Identity.Add(selected);
                        result.Identity.Add(instrument);
                        if (String.Equals(selected.Name, ReservedMaster, StringComparison.Ordinal))
                        {
                            result.ReservedMasterPresent = true;
                            result.ReservedMasterCount++;
                            if (!Object.ReferenceEquals(ExactTabContent(tabControls[0].SelectedItem, apexAssembly), tab)) { result.Complete = false; continue; }
                            result.TargetTabSelected = true;
                            InspectTargetTab(tab, tabControls[0], instruments[0].Instrument,
                                captureRequest, result);
                        }
                    }
                }
                result.RootMatches = matchingRoots == 1 && expectedRootVisibleAndEnabled;
                result.Complete = result.Complete && result.RootMatches;
                if (result.ApexWindowCount == 0 || result.TabCount == 0) result.Complete = false;
            }
            catch { return new Snapshot(); }
            return result;
        }

        private static DependencyObject ExactTabContent(object item, Assembly apexAssembly)
        {
            DependencyObject direct = item as DependencyObject;
            if (direct != null && direct.GetType().FullName == ApexTabTypeName &&
                direct.GetType().Assembly == apexAssembly && direct.GetType().Module.ModuleVersionId == ApexAssemblyMvid) return direct;
            TabItem wrapper = item as TabItem;
            if (wrapper == null || wrapper.GetType() != typeof(TabItem)) return null;
            DependencyObject content = wrapper.Content as DependencyObject;
            return content != null && content.GetType().FullName == ApexTabTypeName &&
                content.GetType().Assembly == apexAssembly && content.GetType().Module.ModuleVersionId == ApexAssemblyMvid
                ? content : null;
        }

        private sealed class RowState
        {
            public string Account;
            public string NativeAccountName;
            public string Ratio;
            public bool RatioOne;
            public bool CrossOn;
            public bool CopyOn;
        }

        private static void InspectTargetTab(DependencyObject tab, TabControl tabs, Instrument instrument,
                                             JObject captureRequest, Snapshot result)
        {
            List<ScrollViewer> viewers = Descendants(tab, MaxNodes, _deadlineTimestamp).OfType<ScrollViewer>().ToList();
            if (viewers.Count != 1 || viewers[0].Content == null) { result.Complete = false; return; }
            ScrollViewer viewer = viewers[0];
            result.Identity.Add(viewer);
            List<DependencyObject> tabNodes = Descendants(tab, MaxNodes, _deadlineTimestamp).ToList();
            if (tabNodes.Any(n => n is VirtualizingPanel)) { result.Complete = false; return; }
            List<TextBox> outsideBoxes = tabNodes.OfType<TextBox>().Where(box => !IsWithin(box, viewer)).ToList();
            if (outsideBoxes.Count != 1) { result.Complete = false; return; }
            result.TargetFilterEmpty = String.Equals(outsideBoxes[0].Text, String.Empty, StringComparison.Ordinal);
            result.Identity.Add(outsideBoxes[0]);
            result.TargetInstrumentExact = String.Equals(instrument.FullName, "ES 12-26", StringComparison.Ordinal);

            Dictionary<string, string> expected = new Dictionary<string, string>(StringComparer.Ordinal);
            HashSet<string> nativeNames = new HashSet<string>(StringComparer.Ordinal);
            foreach (Account account in Account.All)
            {
                CheckDeadline(_deadlineTimestamp);
                if (account == null || account.ConnectionStatus != ConnectionStatus.Connected ||
                    String.Equals(account.Name, ReservedMaster, StringComparison.Ordinal)) continue;
                if (String.IsNullOrEmpty(account.Name) || String.IsNullOrEmpty(account.DisplayName) ||
                    !nativeNames.Add(account.Name) || expected.ContainsKey(account.DisplayName))
                { result.Complete = false; return; }
                expected.Add(account.DisplayName, account.Name);
                result.Identity.Add(account);
            }
            if (expected.Count > MaxRows) { result.Complete = false; return; }
            result.ExpectedSourceCount = expected.Count;
            if (captureRequest != null)
                result.SourceRosterDigest = RalphNativeCaptureSigner.DigestRoster(expected.Values,
                    ExactString(captureRequest, "durable_intent_id", 36),
                    ExactString(captureRequest, "execution_claim_id", 36),
                    ExactString(captureRequest, "nonce", 32));

            List<RowState> rows = new List<RowState>();
            foreach (Panel panel in Descendants(viewer, MaxNodes, _deadlineTimestamp).OfType<Panel>())
            {
                CheckDeadline(_deadlineTimestamp);
                Dictionary<int, List<DependencyObject>> byGridRow = new Dictionary<int, List<DependencyObject>>();
                foreach (DependencyObject child in panel.Children)
                {
                    CheckDeadline(_deadlineTimestamp);
                    if (!(child is TextBox) && !(child is Button) && !(child is TextBlock)) continue;
                    int rowIndex = Grid.GetRow((UIElement)child);
                    if (!byGridRow.ContainsKey(rowIndex)) byGridRow[rowIndex] = new List<DependencyObject>();
                    byGridRow[rowIndex].Add(child);
                }
                foreach (KeyValuePair<int, List<DependencyObject>> rowGroup in byGridRow.OrderBy(entry => entry.Key))
                {
                    CheckDeadline(_deadlineTimestamp);
                    List<DependencyObject> relevant = rowGroup.Value;
                    if (relevant.Count != 5 || !(relevant[0] is TextBox) || !(relevant[1] is Button) ||
                        !(relevant[2] is TextBlock) || !(relevant[3] is Button) || !(relevant[4] is Button))
                    { result.Complete = false; return; }
                    result.Identity.Add(panel);
                    foreach (DependencyObject child in relevant) result.Identity.Add(child);
                    Button cross = (Button)relevant[1];
                    TextBlock accountLabel = (TextBlock)relevant[2];
                    Button copy = (Button)relevant[3];
                    Button flatten = (Button)relevant[4];
                    string crossState = StateLabel(ButtonText(cross));
                    string copyState = StateLabel(ButtonText(copy));
                    if (crossState == null || copyState == null ||
                        !String.Equals(ButtonText(flatten), "Flatten", StringComparison.Ordinal))
                    { result.Complete = false; return; }
                    string name = accountLabel.Text;
                    string nativeName;
                    if (!expected.TryGetValue(name, out nativeName) || rows.Any(row => String.Equals(row.Account, name, StringComparison.Ordinal)))
                    { result.Complete = false; return; }
                    string ratio = ((TextBox)relevant[0]).Text;
                    bool ratioOne = ratio == "1" || ratio == "1.0" || ratio == "1.00";
                    rows.Add(new RowState { Account = name, NativeAccountName = nativeName, Ratio = ratio, RatioOne = ratioOne,
                        CrossOn = crossState == "ON", CopyOn = copyState == "ON" });
                    if (rows.Count > MaxRows) { result.Complete = false; return; }
                }
            }
            HashSet<string> actual = new HashSet<string>(rows.Select(row => row.Account), StringComparer.Ordinal);
            foreach (RowState row in rows.OrderBy(row => row.Account, StringComparer.Ordinal))
                result.SemanticRows.Add(row.NativeAccountName + "\0" + row.Account + "\0" + row.Ratio + "\0" +
                    (row.CrossOn ? "ON" : "OFF") + "\0" + (row.CopyOn ? "ON" : "OFF"));
            result.RowCount = rows.Count;
            result.RowSourceSetExact = rows.Count == expected.Count && actual.SetEquals(expected.Keys);
            result.CopyOnCount = rows.Count(row => row.CopyOn);
            result.CopyOffCount = rows.Count - result.CopyOnCount;
            result.CrossOnCount = rows.Count(row => row.CrossOn);
            result.CrossOffCount = rows.Count - result.CrossOnCount;
            RowState follower = rows.SingleOrDefault(row => String.Equals(row.NativeAccountName, "SimRalph-147", StringComparison.Ordinal));
            result.FollowerFound = follower != null;
            result.FollowerRatioOne = follower != null && follower.RatioOne;
            result.FollowerCrossOff = follower != null && !follower.CrossOn;
            result.FollowerCopyOn = follower != null && follower.CopyOn;
            result.FollowerCopyOff = follower != null && !follower.CopyOn;
            if (!result.TargetFilterEmpty || !result.TargetInstrumentExact || !result.RowSourceSetExact)
                result.Complete = false;
        }

        private static bool IsWithin(DependencyObject node, DependencyObject ancestor)
        {
            DependencyObject cursor = node;
            for (int depth = 0; depth < 128 && cursor != null; depth++)
            {
                if (Object.ReferenceEquals(cursor, ancestor)) return true;
                DependencyObject visualParent = null;
                if (cursor is Visual || cursor is Visual3D)
                    visualParent = VisualTreeHelper.GetParent(cursor);
                cursor = visualParent ?? LogicalTreeHelper.GetParent(cursor);
            }
            return false;
        }

        private static string ButtonText(Button button)
        {
            if (button.Content is string) return (string)button.Content;
            TextBlock child = button.Content as TextBlock;
            return child == null ? null : child.Text;
        }

        private static string StateLabel(string text)
        {
            if (text == null) return null;
            string padded = text.Trim(' ');
            return padded == "ON" || padded == "OFF" ? padded : null;
        }

        private static bool SameIdentity(IList<object> left, IList<object> right)
        {
            if (left.Count != right.Count) return false;
            for (int index = 0; index < left.Count; index++)
                if (!Object.ReferenceEquals(left[index], right[index])) return false;
            return true;
        }

        private static Assembly AssemblyProof()
        {
            List<Assembly> matches = AppDomain.CurrentDomain.GetAssemblies()
                .Where(candidate => String.Equals(candidate.GetName().Name, ApexAssemblyName, StringComparison.Ordinal))
                .ToList();
            if (matches.Count != 1) throw new InvalidOperationException();
            Assembly assembly = matches[0];
            AssemblyName identity = assembly.GetName();
            if (identity.Version != new Version(0, 0, 0, 0) ||
                !String.IsNullOrEmpty(identity.CultureName) ||
                (identity.GetPublicKeyToken() ?? new byte[0]).Length != 0 ||
                assembly.ManifestModule.ModuleVersionId != ApexAssemblyMvid)
                throw new InvalidOperationException();
            string location = assembly.Location;
            using (FileStream stream = File.OpenRead(location))
            using (SHA256 sha = SHA256.Create())
            {
                string actual = BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "").ToLowerInvariant();
                if (!String.Equals(actual, ApexAssemblySha256, StringComparison.Ordinal))
                    throw new InvalidOperationException();
            }
            return assembly;
        }

        private static IEnumerable<DependencyObject> Descendants(DependencyObject root, int limit, long deadlineTimestamp)
        {
            if (root == null) yield break;
            Stack<DependencyObject> pending = new Stack<DependencyObject>();
            HashSet<DependencyObject> seen = new HashSet<DependencyObject>();
            HashSet<DependencyObject> queued = new HashSet<DependencyObject>();
            int examinedChildren = 0;
            Enqueue(root, pending, queued, limit, deadlineTimestamp);
            int count = 0;
            while (pending.Count > 0)
            {
                CheckDeadline(deadlineTimestamp);
                DependencyObject node = pending.Pop();
                if (!seen.Add(node)) continue;
                if (++count > limit) throw new InvalidOperationException();
                yield return node;
                if (node is Visual || node is Visual3D)
                {
                    int childCount = VisualTreeHelper.GetChildrenCount(node);
                    for (int index = childCount - 1; index >= 0; --index)
                    {
                        CountChild(ref examinedChildren, limit, deadlineTimestamp);
                        Enqueue(VisualTreeHelper.GetChild(node, index), pending, queued, limit, deadlineTimestamp);
                    }
                }
                foreach (object logicalChild in LogicalTreeHelper.GetChildren(node))
                {
                    CountChild(ref examinedChildren, limit, deadlineTimestamp);
                    if (logicalChild is DependencyObject)
                        Enqueue((DependencyObject)logicalChild, pending, queued, limit, deadlineTimestamp);
                }
                ContentControl content = node as ContentControl;
                if (content != null && content.Content != null)
                {
                    CountChild(ref examinedChildren, limit, deadlineTimestamp);
                    if (content.Content is DependencyObject)
                        Enqueue((DependencyObject)content.Content, pending, queued, limit, deadlineTimestamp);
                }
                ItemsControl items = node as ItemsControl;
                if (items != null)
                    foreach (object item in items.Items)
                    {
                        CountChild(ref examinedChildren, limit, deadlineTimestamp);
                        if (item is DependencyObject)
                            Enqueue((DependencyObject)item, pending, queued, limit, deadlineTimestamp);
                    }
            }
        }

        private static void CountChild(ref int examinedChildren, int limit, long deadlineTimestamp)
        {
            CheckDeadline(deadlineTimestamp);
            if (++examinedChildren > limit) throw new InvalidOperationException();
        }

        private static void Enqueue(DependencyObject child, Stack<DependencyObject> pending,
                                    HashSet<DependencyObject> queued, int limit, long deadlineTimestamp)
        {
            CheckDeadline(deadlineTimestamp);
            if (child == null || !queued.Add(child)) return;
            if (queued.Count > limit) throw new InvalidOperationException();
            pending.Push(child);
        }

        private static long DeadlineAfterMilliseconds(int milliseconds)
        {
            return Stopwatch.GetTimestamp() + (Stopwatch.Frequency * milliseconds / 1000L);
        }

        private static void CheckDeadline(long deadlineTimestamp)
        {
            if (Stopwatch.GetTimestamp() > deadlineTimestamp) throw new InvalidOperationException();
        }

        private static string ExactString(JObject obj, string key, int max)
        {
            JToken token;
            if (obj == null || !obj.TryGetValue(key, StringComparison.Ordinal, out token) ||
                token.Type != JTokenType.String || ((string)token).Length > max) return null;
            return (string)token;
        }
        private static int ExactInt(JObject obj, string key)
        {
            long value = ExactLong(obj, key);
            return value < Int32.MinValue || value > Int32.MaxValue ? Int32.MinValue : (int)value;
        }
        private static long ExactLong(JObject obj, string key)
        {
            JToken token; long value;
            if (obj == null || !obj.TryGetValue(key, StringComparison.Ordinal, out token) ||
                token.Type != JTokenType.Integer || !Int64.TryParse(token.ToString(), NumberStyles.Integer, CultureInfo.InvariantCulture, out value)) return Int64.MinValue;
            return value;
        }
        private static bool? ExactBool(JObject obj, string key)
        {
            JToken token;
            if (obj == null || !obj.TryGetValue(key, StringComparison.Ordinal, out token) || token.Type != JTokenType.Boolean) return null;
            return (bool)token;
        }

        [DllImport("user32.dll", SetLastError = true)]
        private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint processId);
        [DllImport("user32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool IsWindow(IntPtr hwnd);
        [DllImport("user32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool IsWindowVisible(IntPtr hwnd);
    }

    internal static class RalphNativeCaptureSigner
    {
        internal const string KeyId = "ralph-native-copier-1617-v1";
        private const string KeyPath = @"C:\ProgramData\RalphSharedConsole\native-observer\native-observer.key";
        private const string BuildReceiptPath = @"C:\ProgramData\RalphSharedConsole\native-observer\activation-receipt.json";
        private const int KeyLength = 32;

        internal static JObject ReadBuildProof()
        {
            Assembly assembly = Assembly.GetExecutingAssembly();
            string location = assembly.Location;
            if (String.IsNullOrEmpty(location) || !File.Exists(location)) throw new InvalidOperationException();
            FileAttributes binaryAttributes = File.GetAttributes(location);
            if ((binaryAttributes & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0)
                throw new InvalidOperationException();
            string binaryHash;
            using (SHA256 sha = SHA256.Create())
            using (FileStream stream = new FileStream(location, FileMode.Open, FileAccess.Read, FileShare.Read))
                binaryHash = BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "").ToLowerInvariant();
            string mvid = assembly.ManifestModule.ModuleVersionId.ToString("D");
            string receiptDirectory = Path.GetDirectoryName(BuildReceiptPath);
            FileAttributes directoryAttributes = File.GetAttributes(receiptDirectory);
            if ((directoryAttributes & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != FileAttributes.Directory)
                throw new InvalidOperationException();
            RequireProtectedAcl(Directory.GetAccessControl(receiptDirectory));
            FileAttributes receiptAttributes = File.GetAttributes(BuildReceiptPath);
            if ((receiptAttributes & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0)
                throw new InvalidOperationException();
            FileInfo receiptInfo = new FileInfo(BuildReceiptPath);
            if (receiptInfo.Length < 2 || receiptInfo.Length > 2048) throw new InvalidOperationException();
            RequireProtectedAcl(File.GetAccessControl(BuildReceiptPath));
            JObject receipt = JObject.Parse(File.ReadAllText(BuildReceiptPath, Encoding.UTF8));
            string[] fields = { "observer_addon_sha256", "observer_addon_mvid", "observer_source_sha256" };
            if (!receipt.Properties().Select(p => p.Name).OrderBy(v => v, StringComparer.Ordinal)
                    .SequenceEqual(fields.OrderBy(v => v, StringComparer.Ordinal), StringComparer.Ordinal))
                throw new InvalidOperationException();
            string receiptBinary = ExactHex(receipt, "observer_addon_sha256");
            string receiptSource = ExactHex(receipt, "observer_source_sha256");
            string receiptMvid = receipt["observer_addon_mvid"].Type == JTokenType.String
                ? (string)receipt["observer_addon_mvid"] : null;
            Guid parsed;
            if (receiptBinary != binaryHash || receiptMvid == null ||
                !Guid.TryParseExact(receiptMvid, "D", out parsed) || parsed.ToString("D") != receiptMvid ||
                receiptMvid != mvid) throw new InvalidOperationException();
            string receiptDigest;
            using (SHA256 sha = SHA256.Create())
                receiptDigest = BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(Canonical(receipt))))
                    .Replace("-", "").ToLowerInvariant();
            return new JObject {
                { "observer_addon_sha256", binaryHash },
                { "observer_addon_mvid", mvid },
                { "observer_source_sha256", receiptSource },
                { "activation_receipt_digest", receiptDigest }
            };
        }

        private static string ExactHex(JObject value, string field)
        {
            JToken token = value[field];
            string text = token != null && token.Type == JTokenType.String ? (string)token : null;
            if (text == null || text.Length != 64 || text.Any(ch => !((ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f'))))
                throw new InvalidOperationException();
            return text;
        }

        internal static string Sign(JObject payload)
        {
            if (payload == null || payload.Property("signature") != null)
                throw new InvalidOperationException();
            byte[] key = ReadProtectedKey();
            try
            {
                byte[] data = Encoding.UTF8.GetBytes(Canonical(payload));
                using (HMACSHA256 hmac = new HMACSHA256(key))
                    return BitConverter.ToString(hmac.ComputeHash(data)).Replace("-", "").ToLowerInvariant();
            }
            finally { Array.Clear(key, 0, key.Length); }
        }

        internal static string DigestRoster(IEnumerable<string> nativeNames, string durableIntentId,
                                            string executionClaimId, string nonce)
        {
            Guid intent;
            Guid claim;
            if (nativeNames == null || !Guid.TryParseExact(durableIntentId, "D", out intent) ||
                !String.Equals(intent.ToString("D"), durableIntentId, StringComparison.Ordinal) ||
                !Guid.TryParseExact(executionClaimId, "D", out claim) ||
                !String.Equals(claim.ToString("D"), executionClaimId, StringComparison.Ordinal) ||
                nonce == null || nonce.Length != 32 || nonce.Any(ch => !((ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f'))))
                throw new InvalidOperationException();
            byte[] key = ReadProtectedKey();
            try
            {
                string[] names = nativeNames.ToArray();
                if (names.Length < 1 || names.Length > 1024 ||
                    names.Any(name => String.IsNullOrEmpty(name) || name.Any(ch => ch < 0x20 || ch > 0x7e)) ||
                    names.Distinct(StringComparer.Ordinal).Count() != names.Length)
                    throw new InvalidOperationException();
                if (!names.Contains("SimRalph-147", StringComparer.Ordinal)) throw new InvalidOperationException();
                JArray members = new JArray();
                members.Add(new JObject { { "identity", "SimRalph-147" }, { "kind", "target" } });
                byte[] prefix = Encoding.ASCII.GetBytes("copier-observer-post-action-v2/other-identity\0" +
                    durableIntentId + "\0" + executionClaimId + "\0" + nonce + "\0");
                foreach (string name in names.Where(value => value != "SimRalph-147"))
                {
                    byte[] nameBytes = Encoding.UTF8.GetBytes(name);
                    byte[] input = new byte[prefix.Length + nameBytes.Length];
                    Buffer.BlockCopy(prefix, 0, input, 0, prefix.Length);
                    Buffer.BlockCopy(nameBytes, 0, input, prefix.Length, nameBytes.Length);
                    using (HMACSHA256 hmac = new HMACSHA256(key))
                        members.Add(new JObject {
                            { "identity", BitConverter.ToString(hmac.ComputeHash(input)).Replace("-", "").ToLowerInvariant() },
                            { "kind", "other" }
                        });
                }
                List<JObject> sorted = members.Cast<JObject>().OrderBy(value => (string)value["kind"], StringComparer.Ordinal)
                    .ThenBy(value => (string)value["identity"], StringComparer.Ordinal).ToList();
                JArray ordered = new JArray(sorted);
                JObject payload = new JObject { { "members", ordered }, { "version", "copier-observer-post-action-v2" } };
                byte[] digestInput = Encoding.UTF8.GetBytes(Canonical(payload));
                using (SHA256 sha = SHA256.Create())
                    return BitConverter.ToString(sha.ComputeHash(digestInput)).Replace("-", "").ToLowerInvariant();
            }
            finally { Array.Clear(key, 0, key.Length); }
        }

        internal static string Canonical(JToken token)
        {
            JObject obj = token as JObject;
            if (obj != null)
                return "{" + String.Join(",", obj.Properties().OrderBy(p => p.Name, StringComparer.Ordinal).Select(p =>
                    JsonConvert.ToString(p.Name) + ":" + Canonical(p.Value))) + "}";
            JArray array = token as JArray;
            if (array != null) return "[" + String.Join(",", array.Select(Canonical)) + "]";
            if (token == null || token.Type == JTokenType.Null) return "null";
            return token.ToString(Formatting.None);
        }

        private static byte[] ReadProtectedKey()
        {
            string directory = Path.GetDirectoryName(KeyPath);
            FileAttributes directoryAttributes = File.GetAttributes(directory);
            if ((directoryAttributes & FileAttributes.Directory) != FileAttributes.Directory ||
                (directoryAttributes & FileAttributes.ReparsePoint) != 0)
                throw new InvalidOperationException();
            RequireProtectedAcl(Directory.GetAccessControl(directory));
            FileAttributes attributes = File.GetAttributes(KeyPath);
            if ((attributes & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0)
                throw new InvalidOperationException();
            FileInfo info = new FileInfo(KeyPath);
            if (info.Length != KeyLength) throw new InvalidOperationException();
            RequireProtectedAcl(File.GetAccessControl(KeyPath));
            byte[] value = new byte[KeyLength];
            using (FileStream stream = new FileStream(KeyPath, FileMode.Open, FileAccess.Read, FileShare.None))
            {
                int offset = 0;
                while (offset < value.Length)
                {
                    int count = stream.Read(value, offset, value.Length - offset);
                    if (count <= 0) throw new InvalidOperationException();
                    offset += count;
                }
                if (stream.ReadByte() != -1) throw new InvalidOperationException();
            }
            return value;
        }

        private static void RequireProtectedAcl(FileSystemSecurity security)
        {
            SecurityIdentifier system = new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null);
            SecurityIdentifier admins = new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null);
            SecurityIdentifier owner = (SecurityIdentifier)security.GetOwner(typeof(SecurityIdentifier));
            if (!owner.Equals(system)) throw new InvalidOperationException();
            AuthorizationRuleCollection rules = security.GetAccessRules(true, true, typeof(SecurityIdentifier));
            HashSet<string> allowed = new HashSet<string>(StringComparer.Ordinal);
            foreach (FileSystemAccessRule rule in rules)
            {
                SecurityIdentifier sid = (SecurityIdentifier)rule.IdentityReference;
                int required = (int)FileSystemRights.FullControl;
                if (rule.AccessControlType != AccessControlType.Allow ||
                    (((int)rule.FileSystemRights & required) != required) ||
                    (!sid.Equals(system) && !sid.Equals(admins)))
                    throw new InvalidOperationException();
                allowed.Add(sid.Value);
            }
            if (rules.Count != 2 || allowed.Count != 2 ||
                !allowed.Contains(system.Value) || !allowed.Contains(admins.Value))
                throw new InvalidOperationException();
        }

    }
}
