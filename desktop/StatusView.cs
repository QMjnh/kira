using System;
using System.Drawing;
using System.Windows.Forms;

namespace Kira.Desktop;

/// <summary>What the window shows while Kira's page is not there: progress, or a problem and what to do.</summary>
sealed class StatusView : TableLayoutPanel
{
    const int TextWidth = 520;
    static readonly Color Ink = Color.FromArgb(0x17, 0x22, 0x1c), Muted = Color.FromArgb(0x63, 0x70, 0x68);

    readonly PictureBox logo = new() { SizeMode = PictureBoxSizeMode.Zoom, Anchor = AnchorStyles.None };
    readonly Label title = new() { AutoSize = true, Anchor = AnchorStyles.None, ForeColor = Ink };
    readonly Label message = new() { AutoSize = true, Anchor = AnchorStyles.None, ForeColor = Muted };
    readonly FlowLayoutPanel buttons = new() { AutoSize = true, Anchor = AnchorStyles.None, WrapContents = false };
    readonly TextBox details = new()
    {
        Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical, Anchor = AnchorStyles.None,
        BorderStyle = BorderStyle.FixedSingle, BackColor = Color.White, ForeColor = Muted, WordWrap = true,
    };

    public StatusView()
    {
        title.Font = new Font("Segoe UI Semibold", 16);
        message.Font = new Font("Segoe UI", 10);
        message.TextAlign = title.TextAlign = ContentAlignment.MiddleCenter;
        details.Font = new Font("Consolas", 9);
        ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        RowStyles.Add(new RowStyle(SizeType.Percent, 50));
        Controls.Add(new Label { AutoSize = true }, 0, 0);
        var row = 1;
        foreach (Control part in new Control[] { logo, title, message, buttons, details })
        {
            RowStyles.Add(new RowStyle(SizeType.AutoSize));
            Controls.Add(part, 0, row++);
        }
        RowStyles.Add(new RowStyle(SizeType.Percent, 50));
        Controls.Add(new Label { AutoSize = true }, 0, row);
    }

    public void ShowLogo(Icon icon)
    {
        using var large = new Icon(icon, 256, 256);
        logo.Image = large.ToBitmap();
    }

    public void ShowBusy(string text) => Show(text, "", "");

    public void ShowProblem(string heading, string text, string output, params (string Label, Action Run)[] choices) =>
        Show(heading, text, output, choices);

    void Show(string heading, string text, string output, params (string Label, Action Run)[] choices)
    {
        SuspendLayout();
        logo.Size = new Size(Scaled(72), Scaled(72));
        logo.Margin = new Padding(0, 0, 0, Scaled(12));
        title.Text = heading;
        title.MaximumSize = message.MaximumSize = new Size(Scaled(TextWidth), 0);
        message.Text = text;
        message.Visible = text != "";
        message.Margin = new Padding(0, Scaled(6), 0, Scaled(14));
        details.Text = output;
        details.Visible = output != "";
        details.Size = new Size(Scaled(TextWidth), Scaled(130));
        details.Margin = new Padding(0, Scaled(16), 0, 0);
        while (buttons.Controls.Count > 0) buttons.Controls[0].Dispose();
        foreach (var (label, run) in choices)
        {
            var button = new Button
            {
                Text = label, AutoSize = true, FlatStyle = FlatStyle.System, Font = message.Font,
                Padding = new Padding(Scaled(10), Scaled(3), Scaled(10), Scaled(3)), Margin = new Padding(Scaled(4)),
            };
            button.Click += (_, _) => run();
            buttons.Controls.Add(button);
        }
        ResumeLayout(true);
        if (buttons.Controls.Count > 0) buttons.Controls[0].Focus();
    }

    int Scaled(int pixels) => pixels * DeviceDpi / 96;
}
