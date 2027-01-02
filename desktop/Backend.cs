using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Text;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

namespace Kira.Desktop;

/// <summary>Kira's backend stopped or could not start. The message is meant for the user.</summary>
sealed class BackendException : Exception
{
    public BackendException(string message, string details) : base(message) => Details = details;

    public string Details { get; }
}

/// <summary>Runs Kira's Python backend without a console and answers questions about it.</summary>
sealed class Backend : IDisposable
{
    /// <summary>The device's Shortcuts remember this port, so it stays the same.</summary>
    public const string Address = "http://127.0.0.1:8787/";

    /// <summary>What the backend writes before the reason when it cannot start; see kira/main.py.</summary>
    const string CouldNotStart = "Kira could not start: ";

    const int DetailLines = 40;

    static readonly string Program = AppDomain.CurrentDomain.BaseDirectory;

    readonly HttpClient http = new(new HttpClientHandler { UseProxy = false }) { Timeout = TimeSpan.FromSeconds(3) };
    readonly Queue<string> errors = new();
    Process process;
    string launch;
    volatile bool ready;

    /// <summary>Raised on a worker thread when a backend that had been ready stops by itself.</summary>
    public event Action<BackendException> Crashed;

    /// <summary>Where Kira keeps what belongs to this Windows user. Read like the backend reads it.</summary>
    public static string Profile { get; } =
        Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA") ?? Path.GetTempPath(), "Kira");

    public string LogFolder { get; private set; }

    /// <summary>
    /// Starts the backend and returns once it answers. BackendException when it cannot, and
    /// OperationCanceledException when it was stopped or started again meanwhile.
    /// </summary>
    public async Task StartAsync()
    {
        Stop();
        lock (errors) errors.Clear();
        launch = Guid.NewGuid().ToString("N");
        var started = process = new Process { StartInfo = Command(), EnableRaisingEvents = true };
        started.ErrorDataReceived += (_, line) => Remember(line.Data);
        started.Exited += (_, _) =>
        {
            if (!ready || started != process) return;
            ready = false;
            Crashed?.Invoke(Failure(started));
        };
        try
        {
            started.Start();
        }
        catch (Win32Exception problem)
        {
            process = null;
            throw new BackendException("Kira could not start its engine. Install Kira again.", problem.Message);
        }
        started.BeginErrorReadLine();

        while (started == process && !started.HasExited)
        {
            // Another Kira may be answering on the port. Only this launch counts as ready.
            var answer = await TryGetAsync("api/bootstrap");
            if (started == process && answer?["launch"] as string == launch)
            {
                ready = true;
                return;
            }
            await Task.Delay(100);
        }
        if (started != process) throw new OperationCanceledException();
        throw Failure(started);
    }

    /// <summary>The title of a task that is still running, or null.</summary>
    public async Task<string> RunningTaskAsync()
    {
        if (!ready) return null;
        var token = (await TryGetAsync("api/bootstrap"))?["token"];
        var tasks = token == null ? null : (await TryGetAsync($"api/tasks?token={token}"))?["tasks"] as object[];
        if (tasks == null) return ready ? "your photos" : null; // too busy to answer is not idle
        return tasks.Cast<Dictionary<string, object>>().FirstOrDefault(task => task["state"] as string == "running")
            ?["title"] as string;
    }

    /// <summary>The file that a picture or video on the page shows, or null when it is not one on this PC.</summary>
    public async Task<string> FilePathAsync(string address)
    {
        var token = (await TryGetAsync("api/bootstrap"))?["token"];
        var file = token == null ? null : await TryGetAsync($"api/file-path?token={token}&url={Uri.EscapeDataString(address)}");
        return file?["path"] as string;
    }

    public async Task<bool> IpadCanConnectAsync() => (await TryGetAsync("api/bootstrap"))?["network"] is true;

    /// <summary>Closing its input asks the backend to stop, which also happens by itself if this app crashes.</summary>
    public void Stop()
    {
        var stopping = process;
        process = null;
        ready = false;
        if (stopping == null) return;
        try
        {
            stopping.StandardInput.Close();
            if (!stopping.WaitForExit(8000)) stopping.Kill();
        }
        catch (InvalidOperationException) { } // it exited, or never started
        catch (IOException) { }
        stopping.Dispose();
    }

    public void Dispose()
    {
        Stop();
        http.Dispose();
    }

    ProcessStartInfo Command()
    {
        var python = Path.Combine(Program, "python", "pythonw.exe");
        string app, data;
        if (File.Exists(python))
        {
            app = Path.Combine(Program, "app");
            data = "--installed";
            LogFolder = Path.Combine(Profile, "logs");
        }
        else // built from a source checkout: use its code and its working folder, with the Python on PATH
        {
            app = Checkout() ?? throw new BackendException("Part of Kira is missing. Install it again.", python);
            python = "pythonw.exe";
            data = $"--data-dir \"{Path.Combine(app, "kira-data")}\"";
            LogFolder = Path.Combine(app, "kira-data", "logs");
        }
        var command = new ProcessStartInfo(python, $"\"{Path.Combine(app, "server.py")}\" {data} --stop-with-stdin --no-open")
        {
            WorkingDirectory = app,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardError = true,
            StandardErrorEncoding = Encoding.UTF8,
        };
        command.EnvironmentVariables["KIRA_LAUNCH"] = launch;
        return command;
    }

    static string Checkout()
    {
        for (var folder = new DirectoryInfo(Program); folder != null; folder = folder.Parent)
            if (File.Exists(Path.Combine(folder.FullName, "server.py"))) return folder.FullName;
        return null;
    }

    void Remember(string line)
    {
        if (line == null) return;
        lock (errors)
        {
            errors.Enqueue(line);
            if (errors.Count > DetailLines) errors.Dequeue();
        }
    }

    BackendException Failure(Process stopped)
    {
        stopped.WaitForExit(); // also waits for the last error output
        string[] lines;
        lock (errors) lines = errors.ToArray();
        var reason = lines.LastOrDefault(line => line.StartsWith(CouldNotStart));
        return reason != null
            ? new BackendException(reason.Substring(CouldNotStart.Length), "")
            : new BackendException(
                "Try again. If it keeps happening, the log folder shows what went wrong.", string.Join("\r\n", lines));
    }

    async Task<Dictionary<string, object>> TryGetAsync(string path)
    {
        try
        {
            var text = await http.GetStringAsync(Address + path).ConfigureAwait(false);
            return new JavaScriptSerializer { MaxJsonLength = int.MaxValue }.DeserializeObject(text) as Dictionary<string, object>;
        }
        catch (Exception problem) when (problem is HttpRequestException or OperationCanceledException or ArgumentException)
        {
            return null;
        }
    }
}
