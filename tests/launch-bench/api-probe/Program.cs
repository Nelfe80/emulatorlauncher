using System.Text.Json;
using Microsoft.Extensions.Logging;
using RetroBat.Api.Multiplayer;
using RetroBat.Domain.Paths;

if (args.Length != 5)
    throw new ArgumentException("Expected host RetroBat root, absolute ROM, session GUID (N format), evidence directory, host/client role.");

var root = Path.GetFullPath(args[0]);
var rom = Path.GetFullPath(args[1]);
var id = args[2];
var evidence = Path.GetFullPath(args[3]);
var role = args[4];
Require(role is "host" or "client", "Expected a network role.");
var slot = role == "host" ? 2 : 1;
Require(Guid.TryParseExact(id, "N", out var guid) && guid.ToString("N") == id, "Invalid session ID.");
Require(Path.IsPathFullyQualified(args[1]) && File.Exists(rom), "Missing bench ROM.");

var plugin = Path.Combine(root, "plugins", "Bench");
Directory.CreateDirectory(Path.Combine(plugin, "tools"));
Directory.CreateDirectory(Path.Combine(plugin, "resources"));
Directory.SetCurrentDirectory(plugin);
Directory.CreateDirectory(evidence);
Require(string.Equals(RetroBatPaths.RetroBatRoot, root, StringComparison.OrdinalIgnoreCase), "Wrong RetroBat root.");
Require(string.Equals(RetroBatPaths.PluginRoot, plugin, StringComparison.OrdinalIgnoreCase), "Wrong plugin root.");

using var logs = LoggerFactory.Create(builder => builder.AddSimpleConsole());
var native = new NativeMultiplayerLaunch(logs.CreateLogger("Windows netplay bench"));
var directory = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "RetroBat", "launch-sessions");
var room = "bench-" + id;
Require(native.ReadOwner() is null, "Unexpected pre-existing owner.");
var options = role == "host" ? new Dictionary<string, string>
    {
        ["netplay.nickname"] = "BenchHost",
        ["netplay.port"] = "55435",
        ["netplay_public_announce"] = "false"
    } : new Dictionary<string, string>
    {
        ["netplay.nickname"] = "BenchGuest",
        ["netplayip"] = "127.0.0.1",
        ["netplayport"] = "55435"
    };
var plan = new MultiplayerManifest(1, id, "nes", rom, "libretro", "fceumm", role, [slot], false, options);
var prepared = 0;
var attempt = await native.TryStartAsync(plan, room, () =>
{
    Require(++prepared == 1 && File.Exists(Path.Combine(directory, id + ".json")), "Preparation lost its descriptor.");
    Require(native.ReadOwner() == new NativeMultiplayerLaunch.Owner(id, room), "Recovery journal absent during preparation.");
});
using var launcher = attempt?.Launcher ?? throw new InvalidOperationException("The production API did not acquire the Windows launcher.");
Require(prepared == 1 && native.ReadOwner() == new NativeMultiplayerLaunch.Owner(id, room), "Lost session ownership.");
var pid = launcher.Id;
var started = ReadReceipt(".started.json");
Require(started.GetProperty("launcherPid").GetInt32() == pid, "Invalid launcher PID.");
Require(started.GetProperty("launcherStartTimeUtc").GetDateTimeOffset().UtcDateTime == launcher.StartTime.ToUniversalTime(),
    "Launcher process generation changed.");
var launcherExe = Path.Combine(root, "emulationstation", "emulatorLauncher.exe");
Require(string.Equals(launcher.MainModule?.FileName, launcherExe, StringComparison.OrdinalIgnoreCase), "Unexpected launcher image.");
Require(started.GetProperty("system").GetString() == "nes" && started.GetProperty("core").GetString() == "fceumm" &&
    started.GetProperty("role").GetString() == role &&
    started.GetProperty("ports").EnumerateArray().Select(x => x.GetInt32()).SequenceEqual(new[] { slot }),
    "Launcher receipt does not match the session plan.");

await launcher.WaitForExitAsync().WaitAsync(TimeSpan.FromMinutes(3));
Require(launcher.ExitCode == 0 && ReadReceipt(".finished.json").GetProperty("exitCode").GetInt32() == 0, "Host launcher failed.");
var gate = Path.Combine(evidence, "allow-api-cleanup");
using (var deadline = new CancellationTokenSource(TimeSpan.FromMinutes(2)))
{
    while (!File.Exists(gate))
        await Task.Delay(150, deadline.Token);
}
native.Clean(id);
Require(native.ReadOwner() is null && !Directory.EnumerateFiles(directory, id + ".*").Any(), "The owner or receipts survived cleanup.");
var success = Path.Combine(evidence, "api-success.json");
await File.WriteAllTextAsync(success + ".tmp", JsonSerializer.Serialize(new { sessionId = id, launcherPid = pid,
    system = "nes", core = "fceumm", role, ports = new[] { slot }, exitCode = launcher.ExitCode, cleaned = true }));
File.Move(success + ".tmp", success);
Console.WriteLine($"Production API verified the {role} launcher PID and cleaned its receipts.");

JsonElement ReadReceipt(string suffix)
{
    using var doc = JsonDocument.Parse(File.ReadAllBytes(Path.Combine(directory, id + suffix)));
    var receipt = doc.RootElement;
    Require(receipt.GetProperty("sessionId").GetString() == id, "Unexpected receipt session ID.");
    return receipt.Clone();
}

static void Require(bool condition, string message)
{
    if (!condition) throw new InvalidOperationException(message);
}
