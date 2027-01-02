using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Runtime.InteropServices;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace Kira.Desktop;

/// <summary>Shows Kira's own page in a window, and keeps Kira available from the notification area.</summary>
sealed class MainWindow : Form
{
    const string WebViewDownload = "https://go.microsoft.com/fwlink/p/?LinkId=2124703";
    static readonly TimeSpan StableAfter = TimeSpan.FromMinutes(1);
    static readonly Color Paper = Color.FromArgb(0xf5, 0xf7, 0xf4);
    static readonly string PlacementFile = Path.Combine(Backend.Profile, "window.json");

    readonly Backend backend = new();
    readonly Updater updater = new();
    readonly StatusView status = new() { Dock = DockStyle.Fill, BackColor = Paper };
    readonly NotifyIcon tray;
    WebView2 page;
    DateTime startedAt;
    bool quitting, explainedTray;

    public MainWindow()
    {
        Text = "Kira";
        using var icon = typeof(MainWindow).Assembly.GetManifestResourceStream("kira.ico");
        Icon = new Icon(icon);
        BackColor = Paper;
        AutoScaleMode = AutoScaleMode.Dpi;
        MinimumSize = new Size(640, 480);
        RestorePlacement();
        status.ShowLogo(Icon);
        Controls.Add(status);

        var menu = new ContextMenuStrip();
        menu.Items.Add("Open Kira", null, (_, _) => BringForward()).Font = new Font(menu.Font, FontStyle.Bold);
        menu.Items.Add("Quit", null, async (_, _) => await QuitAsync());
        tray = new NotifyIcon { Text = "Kira", Icon = Icon, ContextMenuStrip = menu, Visible = true };
        tray.MouseClick += (_, click) => { if (click.Button == MouseButtons.Left) BringForward(); };
        tray.BalloonTipClicked += (_, _) => BringForward();

        backend.Crashed += problem => BeginInvoke(new Action(async () => await RecoverAsync(problem)));
        Shown += async (_, _) => await StartAsync("Starting Kira…");
        Updater.CleanUp();
    }

    public void BringForward()
    {
        Show();
        if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
        Activate();
    }

    // -- Starting and recovering ---------------------------------------------------------------------------

    async Task StartAsync(string message)
    {
        status.ShowBusy(message);
        status.BringToFront();
        startedAt = DateTime.UtcNow;
        try
        {
            var ready = backend.StartAsync();
            await CreatePageAsync();
            if (await Task.WhenAny(ready, Task.Delay(8000)) != ready) status.ShowBusy("Opening your library…");
            await ready;
            page.CoreWebView2.Navigate(Backend.Address);
        }
        catch (OperationCanceledException) { }
        catch (Exception) when (quitting) { } // the window is going away
        catch (WebView2RuntimeNotFoundException)
        {
            status.ShowProblem(
                "Kira needs Microsoft Edge WebView2",
                "Most PCs already have this free Windows component. Install it from Microsoft, then try again.",
                "",
                ("Try again", () => _ = StartAsync("Starting Kira…")),
                ("Get WebView2", () => Open(WebViewDownload)));
        }
        catch (BackendException problem)
        {
            ShowProblem("Kira could not start", problem);
        }
    }

    /// <summary>Starts a crashed backend again, unless it keeps crashing.</summary>
    async Task RecoverAsync(BackendException problem)
    {
        if (quitting) return;
        if (DateTime.UtcNow - startedAt > StableAfter) await StartAsync("Kira stopped unexpectedly. Starting it again…");
        else ShowProblem("Kira stopped unexpectedly", problem);
    }

    void ShowProblem(string title, BackendException problem)
    {
        status.ShowProblem(
            title,
            problem.Message,
            problem.Details,
            ("Try again", () => _ = StartAsync("Starting Kira…")),
            ("Open log folder", () => { if (Directory.Exists(backend.LogFolder)) Open(backend.LogFolder); }));
        status.BringToFront();
        BringForward();
    }

    // -- The page ------------------------------------------------------------------------------------------

    async Task CreatePageAsync()
    {
        if (page != null) return;
        var view = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = Paper };
        Controls.Add(view);
        status.BringToFront(); // covers the empty page until Kira has loaded
        try
        {
            var folder = Path.Combine(Backend.Profile, "webview");
            await view.EnsureCoreWebView2Async(await CoreWebView2Environment.CreateAsync(null, folder));
        }
        catch
        {
            view.Dispose();
            throw;
        }
        page = view;

        var core = view.CoreWebView2;
        core.Settings.IsStatusBarEnabled = false;
        core.Settings.IsGeneralAutofillEnabled = false;
        core.Settings.IsPasswordAutosaveEnabled = false;
        core.NavigationCompleted += (_, done) => { if (done.IsSuccess) view.BringToFront(); };
        // Google only allows sign-in in a real browser, and other sites have no business in Kira's window.
        core.NewWindowRequested += (_, request) =>
        {
            request.Handled = true;
            OpenInBrowser(request.Uri);
        };
        core.NavigationStarting += (_, navigation) =>
        {
            if (IsKira(navigation.Uri)) return;
            navigation.Cancel = true;
            OpenInBrowser(navigation.Uri);
        };
        core.ContextMenuRequested += (_, request) => OfferPath(core, request);
        core.WebMessageReceived += (_, message) =>
        {
            if (!IsKira(message.Source)) return;
            var json = message.WebMessageAsJson;
            BeginInvoke(new Action(() => Answer(json))); // a dialog may not open inside this event
        };
        core.ProcessFailed += (_, failure) =>
        {
            if (failure.ProcessFailedKind == CoreWebView2ProcessFailedKind.RenderProcessExited) core.Reload();
            if (failure.ProcessFailedKind != CoreWebView2ProcessFailedKind.BrowserProcessExited) return;
            BeginInvoke(new Action(async () =>
            {
                page?.Dispose();
                page = null;
                await StartAsync("Starting Kira…");
            }));
        };
    }

    /// <summary>A picture's address is of no use outside Kira, so its menu copies the path of the file instead.</summary>
    async void OfferPath(CoreWebView2 core, CoreWebView2ContextMenuRequestedEventArgs request)
    {
        var address = request.ContextMenuTarget.SourceUri; // HasSourceUri is false even for pictures
        if (string.IsNullOrEmpty(address)) return;
        var items = request.MenuItems;
        var place = items.ToList().FindIndex(item => item.Name is "copyImageLocation" or "copyLink"); // picture, video
        if (place < 0) return;
        items.RemoveAt(place);
        using var menu = request.GetDeferral();
        var path = await backend.FilePathAsync(address);
        if (path == null) return;
        var copy = core.Environment.CreateContextMenuItem("Copy file path", null, CoreWebView2ContextMenuItemKind.Command);
        copy.CustomItemSelected += (_, _) => BeginInvoke(new Action(() => Copy(path)));
        items.Insert(place, copy);
    }

    void Copy(string text)
    {
        try
        {
            Clipboard.SetText(text);
        }
        catch (ExternalException) // another program kept the clipboard open
        {
            Tell(new { type = "problem", message = "Windows could not copy the path. Try again." });
        }
    }

    async void Answer(string json)
    {
        if (new JavaScriptSerializer().DeserializeObject(json) is not Dictionary<string, object> message) return;
        message.TryGetValue("type", out var type);
        switch (type as string)
        {
            case "pick-folder":
                message.TryGetValue("start", out var start);
                var path = FolderPicker.Show(Handle, start as string);
                if (path != null) Tell(new { type = "folder", path });
                break;
            case "find-update":
                if (await updater.FindAsync()) Tell(new { type = "update", version = updater.Version, notes = updater.Notes });
                break;
            case "install-update":
                var problem = await UpdateAsync();
                if (problem != null) Tell(new { type = "update-failed", message = problem });
                break;
        }
    }

    void Tell(object message) => page?.CoreWebView2?.PostWebMessageAsJson(new JavaScriptSerializer().Serialize(message));

    /// <summary>Installs the update that was found and quits. Returns what went wrong otherwise.</summary>
    async Task<string> UpdateAsync()
    {
        if (updater.Version == null) return null;
        try
        {
            var installer = await updater.DownloadAsync();
            var task = await backend.RunningTaskAsync();
            if (task != null) return $"Kira is still working on: {task}. Update when it is done.";
            Updater.Install(installer);
        }
        catch (InvalidDataException)
        {
            return "The update arrived damaged. Try again.";
        }
        catch (Exception problem) when (problem is HttpRequestException or OperationCanceledException or IOException
            or UnauthorizedAccessException or Win32Exception)
        {
            return $"Could not update Kira: {problem.GetBaseException().Message}";
        }
        Quit();
        return null;
    }

    static bool IsKira(string address) => address.StartsWith(Backend.Address, StringComparison.OrdinalIgnoreCase);

    static void OpenInBrowser(string address)
    {
        if (Uri.TryCreate(address, UriKind.Absolute, out var uri) && uri.Scheme is "https" or "http") Open(uri.AbsoluteUri);
    }

    static void Open(string target) => Process.Start(new ProcessStartInfo(target) { UseShellExecute = true })?.Dispose();

    // -- Closing -------------------------------------------------------------------------------------------

    protected override async void OnFormClosing(FormClosingEventArgs closing)
    {
        base.OnFormClosing(closing);
        SavePlacement();
        if (quitting || closing.CloseReason != CloseReason.UserClosing)
        {
            quitting = true;
            tray.Visible = false;
            backend.Stop();
            return;
        }

        closing.Cancel = true;
        var task = await backend.RunningTaskAsync();
        if (task == null && !await backend.IpadCanConnectAsync())
        {
            Quit();
            return;
        }
        Hide();
        if (task == null && explainedTray) return;
        explainedTray |= task == null;
        tray.ShowBalloonTip(
            5000,
            "Kira is still running",
            task != null
                ? $"Still working on: {task}. Click here to open Kira."
                : "Mobile devices can still send and receive photos. To stop, right-click the Kira icon and choose Quit.",
            ToolTipIcon.None);
    }

    /// <summary>What the installer asks for before it replaces or removes Kira.</summary>
    public async void AskToQuit() => await QuitAsync();

    async Task QuitAsync()
    {
        var task = await backend.RunningTaskAsync();
        if (task != null)
        {
            BringForward();
            var answer = MessageBox.Show(
                $"Kira is still working on: {task}.\n\nFiles it has finished are safe, and you can run it again later. Quit now?",
                "Kira", MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2);
            if (answer != DialogResult.Yes) return;
        }
        Quit();
    }

    void Quit()
    {
        quitting = true;
        Close();
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing)
        {
            quitting = true;
            tray.Dispose();
            backend.Dispose();
            updater.Dispose();
        }
        base.Dispose(disposing);
    }

    // -- Window placement ----------------------------------------------------------------------------------

    void RestorePlacement()
    {
        var area = Screen.PrimaryScreen.WorkingArea;
        var size = new Size(1360 * DeviceDpi / 96, 900 * DeviceDpi / 96);
        var bounds = new Rectangle(0, 0, Math.Min(area.Width, size.Width), Math.Min(area.Height, size.Height));
        bounds.Offset(area.X + (area.Width - bounds.Width) / 2, area.Y + (area.Height - bounds.Height) / 2);
        try
        {
            var saved = new JavaScriptSerializer().Deserialize<Placement>(File.ReadAllText(PlacementFile));
            var previous = new Rectangle(saved.X, saved.Y, saved.Width, saved.Height);
            // The monitor it was on may be gone; the title bar has to be reachable.
            var title = new Rectangle(previous.X, previous.Y, previous.Width, 40);
            if (Screen.AllScreens.Any(screen => Rectangle.Intersect(screen.WorkingArea, title) is { Width: > 100, Height: > 20 }))
                bounds = previous;
            if (saved.Maximized) WindowState = FormWindowState.Maximized;
        }
        catch (Exception problem) when (problem is IOException or UnauthorizedAccessException or ArgumentException
            or InvalidOperationException or NullReferenceException) { }
        StartPosition = FormStartPosition.Manual;
        Bounds = bounds;
    }

    void SavePlacement()
    {
        var bounds = WindowState == FormWindowState.Normal ? Bounds : RestoreBounds;
        var placement = new Placement
        {
            X = bounds.X, Y = bounds.Y, Width = bounds.Width, Height = bounds.Height,
            Maximized = WindowState == FormWindowState.Maximized,
        };
        try
        {
            Directory.CreateDirectory(Backend.Profile);
            File.WriteAllText(PlacementFile, new JavaScriptSerializer().Serialize(placement));
        }
        catch (Exception problem) when (problem is IOException or UnauthorizedAccessException) { }
    }

    sealed class Placement
    {
        public int X { get; set; }
        public int Y { get; set; }
        public int Width { get; set; }
        public int Height { get; set; }
        public bool Maximized { get; set; }
    }
}
