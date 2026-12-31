using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Automation;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Shapes;
using System.Windows.Threading;
using Path = System.IO.Path;

namespace Airshift {
    public class Studio : Application {
        [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
        [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr hwnd);
        [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hwnd);
        [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hwnd);
        [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
        [DllImport("user32.dll")] static extern bool RegisterHotKey(IntPtr hwnd, int id, uint modifiers, uint key);
        [DllImport("user32.dll")] static extern bool UnregisterHotKey(IntPtr hwnd, int id);
        [DllImport("user32.dll")] static extern bool SetWindowDisplayAffinity(IntPtr hwnd, uint mode);
        [DllImport("dwmapi.dll")] static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int value, int size);

        readonly int pid = Process.GetCurrentProcess().Id;
        readonly JavaScriptSerializer json = new JavaScriptSerializer();
        readonly string folder = Directory.GetCurrentDirectory();
        readonly DispatcherTimer watch = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(75) };
        Window setup, bar;
        Process worker;
        TextBox command, plainKey, log;
        PasswordBox secret;
        TextBlock state, keyState;
        IntPtr previous, barHandle, target;
        string token;
        bool revealed, mic, busy, registered, closing, reviewing, manual, recording;
        bool muteReplies;
        DateTime reviewTime, stepTime;
        string progress;

        [STAThread]
        public static void Main() {
            try {
                var app = new Studio();
                app.Build();
                app.Run();
            } catch (Exception e) {
                MessageBox.Show(e.GetBaseException().Message, "Airshift could not start");
            }
        }

        static Window LoadWindow(string name) {
            using (var stream = File.OpenRead(name)) return (Window)XamlReader.Load(stream);
        }
        T Find<T>(string name) where T : FrameworkElement {
            return (T)(setup.FindName(name) ?? bar.FindName(name));
        }
        static SolidColorBrush Ink(string hex) {
            return new SolidColorBrush((Color)ColorConverter.ConvertFromString(hex));
        }
        static IntPtr Handle(Window window) {
            return new WindowInteropHelper(window).Handle;
        }
        void Click(string name, Action action) {
            Find<Button>(name).Click += delegate { action(); };
        }

        void Build() {
            ShutdownMode = ShutdownMode.OnExplicitShutdown;
            setup = LoadWindow("Studio.xaml");
            Resources.MergedDictionaries.Add(setup.Resources);
            bar = LoadWindow("Bar.xaml");
            MainWindow = setup;
            setup.MaxHeight = SystemParameters.WorkArea.Height;
            setup.MaxWidth = SystemParameters.WorkArea.Width;
            setup.SourceInitialized += delegate {
                int dark = 1;
                DwmSetWindowAttribute(Handle(setup), 20, ref dark, 4);
                SetWindowDisplayAffinity(Handle(setup), 17);
            };
            setup.Closed += delegate { Quit(); };
            bar.SourceInitialized += delegate {
                barHandle = Handle(bar);
                HwndSource.FromHwnd(barHandle).AddHook(Hotkey);
            };
            bar.Closing += (sender, args) => {
                if (!closing) { args.Cancel = true; Settings(); }
            };
            var orbit = Find<Canvas>("Orbit");
            orbit.SizeChanged += delegate { Sky.Draw(orbit); };
            secret = Find<PasswordBox>("Secret");
            plainKey = Find<TextBox>("Plain");
            keyState = Find<TextBlock>("KeyState");
            command = Find<TextBox>("Instruction");
            state = Find<TextBlock>("State");
            log = Find<TextBox>("Log");
            secret.PasswordChanged += delegate { KeyStatus(); };
            plainKey.TextChanged += delegate { KeyStatus(); };
            secret.Password = Environment.GetEnvironmentVariable("GEMINI_API_KEY") ?? "";
            string model = Environment.GetEnvironmentVariable("AIRSHIFT_MODEL");
            if (!String.IsNullOrWhiteSpace(model)) Find<TextBox>("TextModel").Text = model;
            KeyStatus();
            BuildPermissions();
            Click("Reveal", () => Reveal(!revealed));
            setup.Deactivated += delegate { Reveal(false); };
            Click("Start", Start);
            Click("Demo", () => Process.Start(new ProcessStartInfo {
                FileName = "powershell.exe", WorkingDirectory = folder, UseShellExecute = false,
                CreateNoWindow = true, Arguments = "-NoProfile -STA -ExecutionPolicy Bypass -File \"Airshift.ps1\""
            }));
            Click("Settings", Settings);
            Click("Stop", () => Halt("stop"));
            Click("Reset", () => { Halt("reset"); log.Clear(); CollapseActivity(); GiveFocusBack(); });
            Click("Send", Submit);
            Click("TextMode", () => Mode(false));
            Click("VoiceMode", () => Mode(!mic));
            Click("MuteReplies", () => {
                muteReplies = !muteReplies;
                UpdateReplyButton();
                Send(new { op = "mute_replies", on = muteReplies });
                GiveFocusBack();
            });
            Click("VoiceGate", () => {
                manual = !manual;
                VoiceControls(false);
                Send(new { op = "manual", on = manual });
                Status(manual ? "Record streams to Gemini · Click Finish to act" : "Listening for speech", false);
                GiveFocusBack();
            });
            Click("RecordVoice", () => {
                if (!recording) HideApproval();
                CollapseActivity();
                GiveFocusBack();
                Send(new { op = "record", on = !recording });
            });
            Click("History", () => {
                var tray = Find<StackPanel>("Tray");
                tray.Visibility = tray.IsVisible ? Visibility.Collapsed : Visibility.Visible;
                KeepOnScreen();
                if (busy) GiveFocusBack();
            });
            Click("Reject", () => Decide(false));
            Click("Approve", () => Decide(true));
            Find<Border>("Grip").MouseLeftButtonDown += delegate {
                if (Mouse.LeftButton == MouseButtonState.Pressed) bar.DragMove();
                KeepOnScreen();
            };
            command.TextChanged += delegate {
                Find<TextBlock>("Hint").Visibility = command.Text.Length == 0 ? Visibility.Visible : Visibility.Hidden;
            };
            command.KeyDown += (sender, e) => {
                if (e.Key == Key.Enter) { e.Handled = true; Submit(); }
            };
            bar.PreviewKeyDown += (sender, e) => {
                if (e.Key == Key.Escape) { e.Handled = true; Halt("stop"); }
            };
            setup.Activated += delegate { Track(); };
            watch.Tick += delegate { Track(); };
            Track();
            watch.Start();
            setup.Show();
        }

        void Track() {
            if (reviewing) {
                var elapsed = DateTime.UtcNow - reviewTime;
                Find<Button>("Approve").IsEnabled = elapsed.TotalMilliseconds >= 400 && elapsed.TotalSeconds < 60;
                state.Text = "Waiting for your permission   ·   " + Math.Max(0, 60 - (int)elapsed.TotalSeconds) + "s";
            } else if (busy && progress != null) {
                int seconds = (int)(DateTime.UtcNow - stepTime).TotalSeconds;
                if (seconds >= 1) state.Text = progress + "   ·   " + seconds + "s";
            }
            var handle = GetForegroundWindow();
            uint owner;
            if (handle != IntPtr.Zero && IsWindowVisible(handle) && !IsIconic(handle) &&
                GetWindowThreadProcessId(handle, out owner) != 0 && owner != pid)
                previous = handle;
        }
        void GiveFocusBack() {
            var destination = previous;
            Restore(destination);
            bar.Dispatcher.BeginInvoke(System.Windows.Threading.DispatcherPriority.ContextIdle,
                new Action(() => {
                    if (!reviewing && command.Text.Length == 0 && GetForegroundWindow() == barHandle
                        && destination == previous) Restore(destination);
                }));
        }
        void Restore(IntPtr handle) {
            uint owner;
            if (handle != IntPtr.Zero && IsWindowVisible(handle) && !IsIconic(handle) &&
                GetWindowThreadProcessId(handle, out owner) != 0 && owner != pid)
                SetForegroundWindow(handle);
        }
        void KeepOnScreen() {
            bar.UpdateLayout();
            bar.Left = Math.Max(0, Math.Min(bar.Left, SystemParameters.PrimaryScreenWidth - bar.ActualWidth));
            bar.Top = Math.Max(0, Math.Min(bar.Top, SystemParameters.WorkArea.Bottom - bar.ActualHeight));
        }
        string KeyValue() { return revealed ? plainKey.Text : secret.Password; }
        void KeyStatus() {
            int length = KeyValue().Trim().Length;
            keyState.Text = length == 0 ? "No key entered" : length + " characters entered";
            keyState.Foreground = Ink(length == 0 ? "#B0B5CE" : "#8FDDCF");
            Find<TextBlock>("KeyHint").Visibility = KeyValue().Length == 0 ? Visibility.Visible : Visibility.Hidden;
        }
        void Reveal(bool show) {
            if (show == revealed) return;
            string key = KeyValue();
            revealed = show;
            if (show) plainKey.Text = key;
            else { secret.Password = key; plainKey.Clear(); }
            plainKey.Visibility = show ? Visibility.Visible : Visibility.Collapsed;
            secret.Visibility = show ? Visibility.Collapsed : Visibility.Visible;
            Find<Button>("Reveal").Content = show ? "Hide" : "Show";
            if (show) { plainKey.Focus(); plainKey.CaretIndex = key.Length; }
            else if (setup.IsActive) secret.Focus();
            KeyStatus();
        }

        readonly Dictionary<string,string> permissions = new Dictionary<string,string>();
        readonly Dictionary<string,Button[]> ruleButtons = new Dictionary<string,Button[]>();
        static readonly string[] modes = { "allow", "ask", "block" };
        static readonly string[] modeLabels = { "Allow", "Allow", "Block" };
        static readonly string[] presets = { "PresetAsk", "PresetDaily", "PresetChat", "PresetBlock" };
        static readonly string[] presetLabels = { "Ask first", "Everyday", "Automatic", "Block all listed" };

        void BuildPermissions() {
            AddRule("windows", "Windows & tabs", "Launch Chrome, use browser shortcuts and maximize.");
            AddRule("navigate", "Open websites", "HTTPS homepages in regular or private Chrome.");
            AddRule("clicks", "Screen clicks", "Use the mouse in Explorer, browsers and other apps. Detected deletion clicks ask.");
            AddRule("focus", "Focus text fields", "Click a recognized, non-password input.");
            AddRule("profile", "Profiles", "Open account menus and select a viewer profile.");
            AddRule("browse", "Browsing controls", "Use recognized menus, pagination and playback controls.");
            AddRule("captions", "Caption controls", "Recognized subtitle menus and caption toggles.");
            AddRule("search", "Web searches", "Type and submit short queries in search fields.");
            AddRule("compose", "Type chat messages", "Fill empty chat boxes on trusted sites.");
            AddRule("send", "Send chat messages", "Submit the exact message Airshift just typed.");
            AddRule("notepad", "Blank Notepad tabs", "Open Notepad or write an unsaved note in a new tab.");
            AddRule("media", "Downloads media", "Find requested videos in Downloads and open one in VLC.");
            AddRule("files", "Files & editors", "Create a new saved draft or open a code editor.", true);
            AddRule("other", "Other actions", "Input outside the named categories. Deletion clicks have a separate confirmation.", true);
            for (int i = 0; i < presets.Length; i++) {
                int preset = i;
                Click(presets[i], () => SetPreset(preset));
            }
            Click("ManagePermissions", () => {
                Find<ScrollViewer>("SetupPage").Visibility = Visibility.Collapsed;
                Find<Grid>("PermissionsPage").Visibility = Visibility.Visible;
                Find<ScrollViewer>("RulesScroll").ScrollToTop();
                Find<Button>("PresetChat").Focus();
            });
            Click("ApplyPermissions", () => {
                if ((permissions["compose"] == "allow" || permissions["send"] == "allow") &&
                    String.IsNullOrWhiteSpace(Find<TextBox>("ChatSites").Text)) {
                    Find<TextBlock>("RuleSummary").Text = "Enter a chat domain or block automatic chat.";
                    Find<TextBox>("ChatSites").Focus();
                    return;
                }
                RefreshPermissions();
                Find<Grid>("PermissionsPage").Visibility = Visibility.Collapsed;
                Find<ScrollViewer>("SetupPage").Visibility = Visibility.Visible;
                Find<Button>("ManagePermissions").Focus();
            });
            SetPreset(2);
        }
        void AddRule(string key, string label, string hint, bool manual = false) {
            var row = new DockPanel { Margin = new Thickness(0,3,0,3) };
            var options = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            DockPanel.SetDock(options, Dock.Right);
            row.Children.Add(options);
            var buttons = new Button[3];
            for (int i = 0; i < 3; i++) {
                string mode = modes[i];
                var b = new Button { Content = modeLabels[i], Width = 70, FontSize = 13,
                    Padding = new Thickness(6,7,6,7), Margin = new Thickness(4,0,0,0) };
                AutomationProperties.SetName(b, label + " " + modeLabels[i]);
                if (i == (manual ? 0 : 1)) b.Visibility = Visibility.Collapsed;
                b.Click += delegate { permissions[key] = mode; RefreshPermissions(); };
                options.Children.Add(b);
                buttons[i] = b;
            }
            ruleButtons[key] = buttons;
            var copy = new StackPanel { Margin = new Thickness(0,0,6,0) };
            copy.Children.Add(new TextBlock { Text = label, FontWeight = FontWeights.SemiBold });
            copy.Children.Add(new TextBlock { Text = hint, FontSize = 12, Foreground = Ink("#AEB4D2"), TextWrapping = TextWrapping.Wrap });
            row.Children.Add(copy);
            Find<StackPanel>("RuleRows").Children.Add(row);
        }
        static string PresetMode(int preset, string key) {
            if (preset == 3) return "block";
            if (preset == 0 || key == "files" || key == "other") return "ask";
            if (key == "compose" || key == "send") return preset == 2 ? "allow" : "ask";
            return "allow";
        }
        void SetPreset(int preset) {
            foreach (string key in ruleButtons.Keys) permissions[key] = PresetMode(preset, key);
            RefreshPermissions();
        }
        void RefreshPermissions() {
            string label = "Custom";
            for (int i = 0; i < presets.Length; i++) {
                bool match = true;
                foreach (var pair in permissions) if (pair.Value != PresetMode(i, pair.Key)) match = false;
                Button preset = Find<Button>(presets[i]);
                preset.Background = Ink(match ? "#473683" : "#1D2137");
                preset.BorderBrush = Ink(match ? "#B19BFF" : "#343950");
                if (match) label = presetLabels[i];
            }
            int allow = 0, block = 0;
            foreach (var pair in ruleButtons) {
                string current = permissions[pair.Key];
                if (current == "allow") allow++;
                if (current == "block") block++;
                for (int i = 0; i < modes.Length; i++) {
                    var b = pair.Value[i];
                    bool active = current == modes[i] ||
                                  (current != "block" && b.Visibility != Visibility.Collapsed && i < 2);
                    string color = i == 0 ? "#84E3CF" : i == 1 ? "#C2B1FF" : "#FFA9BB";
                    string fill = i == 0 ? "#153A3B" : i == 1 ? "#352C62" : "#45263C";
                    b.Background = Ink(active ? fill : "#101325");
                    b.Foreground = Ink(active ? color : "#9B9FB9");
                    b.BorderBrush = Ink(active ? color : "#292E47");
                    AutomationProperties.SetItemStatus(b, active ? "Selected" : "");
                }
            }
            string summary = (permissions.Count - block) + " allowed    ·    " + block + " blocked";
            Find<TextBlock>("RuleSummary").Text = summary;
            Find<TextBlock>("PresetName").Text = label;
            Find<TextBlock>("PermissionSummary").Text = summary + "    ·    Confirm detected deletions";
        }
        void Start() {
            if (worker != null) return;
            Reveal(false);
            if (KeyValue().Trim().Length < 8) {
                Find<TextBlock>("SetupStatus").Text = "Enter your API key.";
                secret.Focus();
                return;
            }
            var info = new ProcessStartInfo {
                FileName = Path.Combine(folder, @".venv\Scripts\python.exe"),
                Arguments = "-u -X utf8 assistant.py " + pid, WorkingDirectory = folder,
                CreateNoWindow = true, UseShellExecute = false, RedirectStandardInput = true,
                RedirectStandardOutput = true, RedirectStandardError = true, StandardOutputEncoding = Encoding.UTF8
            };
            info.EnvironmentVariables.Remove("GEMINI_API_KEY");
            var process = new Process { StartInfo = info };
            process.OutputDataReceived += (sender, e) => {
                string line = e.Data;
                Dispatcher.BeginInvoke(new Action(() => {
                    if (worker != process) return;
                    if (line == null) { Disconnected(); return; }
                    try { Receive(json.Deserialize<Dictionary<string,object>>(line)); }
                    catch { Halt("stop"); Status("Invalid worker response. Task stopped.", true); }
                }));
            };
            process.ErrorDataReceived += delegate {};
            try {
                process.Start();
                worker = process;
                process.BeginErrorReadLine();
                process.BeginOutputReadLine();
                Find<Button>("Start").IsEnabled = false;
                Find<TextBlock>("SetupStatus").Text = "Starting…";
                Send(new { op = "start", key = KeyValue().Trim(), permissions = permissions,
                    deletionOnly = true, muteReplies = muteReplies,
                    chatSites = Find<TextBox>("ChatSites").Text, text = Find<TextBox>("TextModel").Text,
                    voice = Find<TextBox>("VoiceModel").Text, textBackup = Find<TextBox>("TextBackup").Text,
                    voiceBackup = Find<TextBox>("VoiceBackup").Text });
            } catch { Disconnected(); }
        }
        void Send(object payload) {
            if (worker == null) return;
            try {
                byte[] line = Encoding.UTF8.GetBytes(json.Serialize(payload) + "\n");
                var pipe = worker.StandardInput.BaseStream;
                pipe.Write(line, 0, line.Length);
                pipe.Flush();
            } catch { Disconnected(); }
        }
        void Disconnect() {
            if (registered) { UnregisterHotKey(barHandle, 1); registered = false; }
            var old = worker;
            worker = null;
            if (old != null) {
                try { old.StandardInput.Close(); } catch (IOException) {}
                old.Dispose();
            }
            Find<Button>("Start").IsEnabled = true;
        }
        void Disconnected() {
            Settings();
            Find<TextBlock>("SetupStatus").Text = "Engine offline. Check the Python installation.";
        }
        void Quit() {
            closing = true;
            watch.Stop();
            Disconnect();
            Shutdown();
        }
        void Settings() {
            Disconnect();
            HideApproval();
            bar.Hide();
            log.Clear();
            command.Clear();
            busy = false;
            SetMic(false);
            Find<StackPanel>("Tray").Visibility = Visibility.Collapsed;
            Find<TextBlock>("SetupStatus").Text = "";
            setup.Show();
            setup.Activate();
        }
        void Ready() {
            setup.Hide();
            bar.Left = (SystemParameters.PrimaryScreenWidth - bar.Width) / 2;
            bar.Top = 12;
            bar.Show();
            registered = RegisterHotKey(barHandle, 1, 0x4000, 0x77);
            if (!registered) {
                Settings();
                Find<TextBlock>("SetupStatus").Text = "F8 is in use. Free the stop hotkey and retry.";
                return;
            }
            Find<TextBlock>("ViewCount").Text = "";
            SetMic(false);
            Status("Ready   ·   F8 stops the task and microphone", false);
            command.Focus();
        }
        IntPtr Hotkey(IntPtr hwnd, int msg, IntPtr w, IntPtr l, ref bool handled) {
            if (msg == 0x0312 && w.ToInt32() == 1) { handled = true; Halt("stop"); }
            return IntPtr.Zero;
        }
        void Halt(string op) {
            HideApproval();
            Send(new { op = op });
            if (op != "reset") SetMic(false);
            Status("Stopping…", false);
        }
        void CollapseActivity() {
            Find<StackPanel>("Tray").Visibility = Visibility.Collapsed;
        }
        void VoiceControls(bool active) {
            recording = active;
            Find<Button>("RecordVoice").Visibility = manual ? Visibility.Visible : Visibility.Collapsed;
            Find<Button>("RecordVoice").Content = active ? "Finish" : "Record";
            Find<Button>("VoiceGate").Content = manual ? "Manual" : "Auto";
        }
        void Mode(bool on) {
            if (on == mic) { if (!on) command.Focus(); return; }
            if (on) {
                manual = (Keyboard.Modifiers & ModifierKeys.Shift) != 0;
                CollapseActivity();
                GiveFocusBack();
            }
            Send(new { op = "mic", on = on, manual = manual });
        }
        void SetMic(bool on) {
            mic = on;
            if (!on) manual = false;
            VoiceControls(false);
            Find<Button>("TextMode").Background = Ink(on ? "#23263F" : "#56419B");
            Find<Button>("VoiceMode").Background = Ink(on ? "#23615E" : "#23263F");
            Find<Border>("Listening").Visibility = on ? Visibility.Visible : Visibility.Collapsed;
            Find<Button>("Send").Visibility = on ? Visibility.Collapsed : Visibility.Visible;
            Find<Button>("MuteReplies").Visibility = on ? Visibility.Visible : Visibility.Collapsed;
            UpdateReplyButton();
            command.Visibility = on ? Visibility.Collapsed : Visibility.Visible;
            if (!on && bar.IsActive) command.Focus();
        }
        void UpdateReplyButton() {
            var button = Find<Button>("MuteReplies");
            button.Content = muteReplies ? "\uE74F" : "\uE767";
            button.Foreground = Ink(muteReplies ? "#FFB3C2" : "#91E5E1");
            button.Background = Ink(muteReplies ? "#352034" : "#23263F");
            string label = muteReplies ? "Unmute Airshift's replies" : "Mute Airshift's replies";
            AutomationProperties.SetName(button, label);
            button.ToolTip = label;
        }
        void Submit() {
            if (mic || String.IsNullOrWhiteSpace(command.Text)) return;
            string text = command.Text.Trim();
            command.Clear();
            HideApproval();
            CollapseActivity();
            GiveFocusBack();
            Record("You   " + text);
            Send(new { op = "text", text = text });
        }
        void Record(string line) {
            if (log.Text.Length > 20000) log.Text = log.Text.Substring(log.Text.Length - 14000);
            log.AppendText(line + Environment.NewLine);
            log.ScrollToEnd();
        }
        void Status(string text, bool error) {
            state.Text = text.Replace('\n', ' ').Replace('\r', ' ');
            progress = busy && !error ? state.Text : null;
            stepTime = DateTime.UtcNow;
            state.ToolTip = text;
            state.Foreground = Ink(error ? "#FFABC0" : "#DEDFF8");
            Find<Ellipse>("Dot").Fill = Ink(error ? "#FF829E" : busy ? "#63EDCF" : "#B9A6FF");
        }
        void Receive(Dictionary<string,object> message) {
            string kind = (string)message["event"];
            string text = message.ContainsKey("text") ? (string)message["text"] : "";
            switch (kind) {
                case "ready": Ready(); break;
                case "error":
                    if (setup.IsVisible) {
                        Disconnect();
                        Find<TextBlock>("SetupStatus").Text = text;
                    } else { Status(text, true); Record(text); }
                    break;
                case "busy":
                    busy = true;
                    CollapseActivity();
                    Find<TextBlock>("ViewCount").Text = "Sharing screen";
                    Status((bool)message["voice"] ? "Hearing your request…" : "Reading the screen…", false);
                    break;
                case "idle":
                    busy = false;
                    Find<Ellipse>("Dot").Fill = Ink("#B9A6FF");
                    Find<TextBlock>("ViewCount").Text = "";
                    break;
                case "view":
                    Find<TextBlock>("ViewCount").Text = "Screen  " + message["number"];
                    break;
                case "model":
                    string model = ((bool)message["fallback"] ? "Fallback   " : "Using   ") + message["name"];
                    Record(model);
                    Status(model, false);
                    break;
                case "mic":
                    SetMic((bool)message["on"]);
                    if (!busy) Status(!mic ? "Text ready" : manual ? "Record streams to Gemini · Click Finish to act" :
                                      "Speak to begin · Click Auto for manual recording", false);
                    break;
                case "level":
                    if (mic) {
                        Find<TextBlock>("MicState").Text = text;
                        var grid = (Grid)Find<Border>("MicLevel").Parent;
                        int level = Convert.ToInt32(message["level"]);
                        grid.ColumnDefinitions[0].Width = new GridLength(level, GridUnitType.Star);
                        grid.ColumnDefinitions[1].Width = new GridLength(100-level, GridUnitType.Star);
                    }
                    break;
                case "recording": VoiceControls((bool)message["on"]); break;
                case "focus_browser":
                    // The worker identifies a single newly created Chrome window.
                    // The bar can hand off foreground rights while it still owns them.
                    if (busy && !reviewing && GetForegroundWindow() == barHandle && command.Text.Length == 0)
                        Restore(new IntPtr(Convert.ToInt64(message["handle"])));
                    break;
                case "refocus":
                    if (!reviewing && GetForegroundWindow() == barHandle && command.Text.Length == 0) {
                        CollapseActivity();
                        GiveFocusBack();
                    }
                    break;
                case "timing": Record(text); break;
                case "status": Status(text, false); Record(text); break;
                case "result":
                    Status(text, false);
                    Record("Airshift   " + text);
                    Find<TextBlock>("ViewCount").Text = "";
                    // Keep the compact bar in place. Full replies are in Activity and the status tooltip.
                    break;
                case "review": ShowApproval(message); break;
                case "dismiss": if ((string)message["token"] == token) HideApproval(); break;
            }
        }
        void ShowApproval(Dictionary<string,object> message) {
            token = (string)message["token"];
            target = new IntPtr(Convert.ToInt64(message["handle"]));
            Find<TextBlock>("ActionTitle").Text = (string)message["title"];
            Find<TextBox>("Detail").Text = (string)message["detail"];
            var preview = Find<Image>("Preview");
            preview.Source = null;
            if (message.ContainsKey("image")) {
                using (var buffer = new MemoryStream(Convert.FromBase64String((string)message["image"]))) {
                    var image = new BitmapImage();
                    image.BeginInit();
                    image.CacheOption = BitmapCacheOption.OnLoad;
                    image.StreamSource = buffer;
                    image.EndInit();
                    preview.Source = image;
                }
            }
            Find<StackPanel>("Tray").Visibility = Visibility.Collapsed;
            Find<Button>("History").IsEnabled = false;
            Find<StackPanel>("Review").Visibility = Visibility.Visible;
            Find<TextBlock>("ViewCount").Text = "Review";
            Status("Waiting for your permission", false);
            reviewing = true;
            Find<Button>("Approve").IsEnabled = false;
            reviewTime = DateTime.UtcNow;
            KeepOnScreen();
        }
        void HideApproval() {
            reviewing = false;
            token = null;
            Find<StackPanel>("Review").Visibility = Visibility.Collapsed;
            Find<TextBox>("Detail").Clear();
            Find<Image>("Preview").Source = null;
            Find<Button>("History").IsEnabled = true;
        }
        void Decide(bool allow) {
            if (!reviewing || token == null) return;
            if (allow && !Find<Button>("Approve").IsEnabled) return;
            string request = token;
            HideApproval();
            if (allow) Restore(target);
            Send(new { op = "approve", token = request, allow = allow });
        }
    }
}
