using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Security.Cryptography;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

namespace Kira.Desktop;

/// <summary>Finds a newer Kira among the releases on GitHub, and installs it.</summary>
sealed class Updater : IDisposable
{
    const string LatestRelease = "https://api.github.com/repos/QMjnh/kira/releases/latest";
    const string InstallerName = "Kira-Setup.exe";
    const string DigestPrefix = "sha256:";

    static readonly Version Current = typeof(Updater).Assembly.GetName().Version;
    static readonly string Folder = Path.Combine(Backend.Profile, "updates");

    readonly HttpClient http = new() { Timeout = TimeSpan.FromMinutes(10) };
    string address, digest;

    public Updater() => http.DefaultRequestHeaders.UserAgent.ParseAdd($"Kira/{Current}");

    /// <summary>The newer version that <see cref="FindAsync"/> found, or null.</summary>
    public string Version { get; private set; }

    public string Notes { get; private set; }

    /// <summary>Only a copy the installer put here can be replaced by the installer.</summary>
    static bool Installed => File.Exists(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "unins000.exe"));

    /// <summary>True when there is a newer release. Being offline is not worth a message.</summary>
    public async Task<bool> FindAsync()
    {
        if (!Installed) return false;
        try
        {
            var release = Parse(await http.GetStringAsync(LatestRelease));
            var tag = ((string)release["tag_name"]).TrimStart('v');
            var installer = ((object[])release["assets"]).Cast<Dictionary<string, object>>()
                .FirstOrDefault(asset => asset["name"] as string == InstallerName);
            // Without a checksum there is no telling whether the download arrived intact.
            if (installer?["digest"] is not string sum || !sum.StartsWith(DigestPrefix)) return false;
            if (!System.Version.TryParse(tag, out var version) || version <= Current) return false;
            (Version, Notes) = (tag, (string)release["html_url"]);
            (address, digest) = ((string)installer["browser_download_url"], sum.Substring(DigestPrefix.Length));
            return true;
        }
        catch (Exception problem) when (problem is HttpRequestException or OperationCanceledException
            or ArgumentException or KeyNotFoundException or InvalidCastException)
        {
            return false;
        }
    }

    /// <summary>Downloads the update and returns the installer. InvalidDataException when it arrived damaged.</summary>
    public async Task<string> DownloadAsync()
    {
        Directory.CreateDirectory(Folder);
        var path = Path.Combine(Folder, InstallerName);
        using (var source = await http.GetStreamAsync(address))
        using (var target = File.Create(path))
            await source.CopyToAsync(target);
        using var file = File.OpenRead(path);
        using var sha = SHA256.Create();
        var sum = BitConverter.ToString(sha.ComputeHash(file)).Replace("-", "");
        if (!sum.Equals(digest, StringComparison.OrdinalIgnoreCase)) throw new InvalidDataException();
        return path;
    }

    /// <summary>Starts the installer, which waits for Kira to quit and opens the new one when it is done.</summary>
    public static void Install(string installer) =>
        Process.Start(new ProcessStartInfo(installer, "/SILENT /RELAUNCH") { UseShellExecute = false })?.Dispose();

    /// <summary>Deletes the installer of an update that is now in use.</summary>
    public static void CleanUp()
    {
        try
        {
            if (Directory.Exists(Folder)) Directory.Delete(Folder, true);
        }
        catch (Exception problem) when (problem is IOException or UnauthorizedAccessException) { } // still in use
    }

    public void Dispose() => http.Dispose();

    static Dictionary<string, object> Parse(string json) =>
        (Dictionary<string, object>)new JavaScriptSerializer { MaxJsonLength = int.MaxValue }.DeserializeObject(json);
}
