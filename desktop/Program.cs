using System;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

namespace Kira.Desktop;

static class Program
{
    const int AnyProcess = -1;

    [STAThread]
    static void Main()
    {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);

        // Opening Kira again brings the running one forward, also out of the notification area.
        using var running = new Mutex(true, @"Local\Kira.Desktop", out var first);
        using var show = new EventWaitHandle(false, EventResetMode.AutoReset, @"Local\Kira.Desktop.Show");
        if (!first)
        {
            AllowSetForegroundWindow(AnyProcess);
            show.Set();
            return;
        }

        using var window = new MainWindow();
        _ = window.Handle; // BeginInvoke needs it, and the signal can come before the window is shown
        ThreadPool.RegisterWaitForSingleObject(
            show, (_, _) => window.BeginInvoke(new Action(window.BringForward)), null, Timeout.Infinite, false);
        Application.Run(window);
    }

    [DllImport("user32.dll")]
    static extern bool AllowSetForegroundWindow(int processId);
}
