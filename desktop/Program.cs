using System;
using System.Linq;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

namespace Kira.Desktop;

static class Program
{
    const int AnyProcess = -1;
    static readonly TimeSpan QuitTime = TimeSpan.FromMinutes(1);

    /// <summary>With <c>--quit</c>, closes the running Kira instead. The installer does this before it replaces files.</summary>
    [STAThread]
    static int Main(string[] arguments)
    {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);

        // Opening Kira again brings the running one forward, also out of the notification area.
        using var running = new Mutex(true, @"Local\Kira.Desktop", out var first);
        using var show = new EventWaitHandle(false, EventResetMode.AutoReset, @"Local\Kira.Desktop.Show");
        using var quit = new EventWaitHandle(false, EventResetMode.AutoReset, @"Local\Kira.Desktop.Quit");
        var quitting = arguments.Contains("--quit");
        if (!first)
        {
            AllowSetForegroundWindow(AnyProcess);
            (quitting ? quit : show).Set();
            return !quitting || Finished(running) ? 0 : 1;
        }
        if (quitting) return 0;

        using var window = new MainWindow();
        _ = window.Handle; // BeginInvoke needs it, and the signals can come before the window is shown
        void On(EventWaitHandle signal, Action answer) => ThreadPool.RegisterWaitForSingleObject(
            signal, (_, _) => window.BeginInvoke(answer), null, Timeout.Infinite, false);
        On(show, window.BringForward);
        On(quit, window.AskToQuit);
        Application.Run(window);
        return 0;
    }

    static bool Finished(Mutex running)
    {
        try
        {
            return running.WaitOne(QuitTime);
        }
        catch (AbandonedMutexException) // it ended without letting go, which is just as well
        {
            return true;
        }
    }

    [DllImport("user32.dll")]
    static extern bool AllowSetForegroundWindow(int processId);
}
