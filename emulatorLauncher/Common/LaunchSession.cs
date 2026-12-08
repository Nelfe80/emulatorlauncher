using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using EmulatorLauncher.Common;
using EmulatorLauncher.Common.FileFormats;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

namespace EmulatorLauncher
{
    // A one-shot local foreground launch. Only the ID travels on the command line.
    internal sealed class LaunchSession
    {
        private static readonly Regex IdPattern = new Regex(@"\A[a-f0-9]{32}\z");
        private static readonly Regex NamePattern = new Regex(@"\A[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}\z");
        private static readonly string[] Fields = { "version", "sessionId", "system", "rom", "emulator", "core", "role", "ports", "requireProxy", "options" };
        private static readonly string[] NetworkKeys = { "netplay.nickname", "netplay.password", "netplay.spectatepassword", "netplay.relay", "netplay.port", "netplay_public_announce", "netplayip", "netplayport", "netplaysession", "netplaypass" };
        private readonly Dictionary<string, string> _options = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        private readonly string _path;
        private readonly int _pid;
        private readonly string _start;
        private bool _claimed;
        private bool _started;
        private string _privateConfig;
        private FileStream _configOwner;
        internal readonly string Id;
        internal string Core { get; private set; }
        internal string SystemName { get; private set; }
        internal string Rom { get; private set; }
        internal string Role { get; private set; }
        internal bool RequireProxy { get; private set; }
        internal int[] Ports { get; private set; }

        private LaunchSession(string id)
        {
            Id = id;
            _path = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "RetroBat", "launch-sessions", id);
            using (var process = Process.GetCurrentProcess())
            {
                _pid = process.Id;
                _start = process.StartTime.ToUniversalTime().ToString("o", CultureInfo.InvariantCulture);
            }
        }

        internal static LaunchSession FromArguments(string[] args)
        {
            int i = Array.FindIndex(args, a => string.Equals(a, "-launchsession", StringComparison.OrdinalIgnoreCase));
            if (i < 0) return null;
            if (i + 1 >= args.Length || !IdPattern.IsMatch(args[i + 1]) ||
                args.Count(a => string.Equals(a, "-launchsession", StringComparison.OrdinalIgnoreCase)) != 1)
                throw new InvalidDataException("Invalid launch session ID.");
            return new LaunchSession(args[i + 1]);
        }

        internal void Claim()
        {
            string claimed = _path + ".claimed.json";
            File.Move(_path + ".json", claimed);
            _claimed = true;
            try
            {
                Receipt(".claimed-pid.json", ProcessIdentity());
                var info = new FileInfo(claimed);
                var age = DateTime.UtcNow - info.LastWriteTimeUtc;
                if (age < TimeSpan.FromSeconds(-30) || age > TimeSpan.FromMinutes(2))
                    throw new InvalidDataException("The launch request expired.");
                if (info.Length == 0 || info.Length > 32768) throw new InvalidDataException("Invalid launch manifest size.");
                string content = File.ReadAllText(claimed, new UTF8Encoding(false, true));
                using (var reader = new JsonTextReader(new StringReader(content)) { DateParseHandling = DateParseHandling.None, MaxDepth = 6 })
                {
                    var data = JObject.Load(reader, new JsonLoadSettings { DuplicatePropertyNameHandling = DuplicatePropertyNameHandling.Error });
                    if (reader.Read()) throw new InvalidDataException("Trailing launch data.");
                    Parse(data);
                }
            }
            finally { File.Delete(claimed); }
        }

        private static string Text(JObject obj, string name)
        {
            if (obj[name] == null || obj[name].Type != JTokenType.String)
                throw new InvalidDataException("Invalid launch field: " + name);
            return (string)obj[name];
        }

        private void Parse(JObject data)
        {
            if (data.Properties().Any(p => !Fields.Contains(p.Name)) || data["version"] == null ||
                data["version"].Type != JTokenType.Integer || (long)data["version"] != 1 || Text(data, "sessionId") != Id)
                throw new InvalidDataException("Unsupported or mismatched launch manifest.");
            SystemName = Text(data, "system");
            Core = Text(data, "core");
            Rom = Text(data, "rom");
            Role = Text(data, "role");
            if (Text(data, "emulator") != "libretro" || !NamePattern.IsMatch(SystemName) || !NamePattern.IsMatch(Core))
                throw new InvalidDataException("Invalid system, core or emulator.");
            if (Role != "host" && Role != "client") throw new InvalidDataException("Unsupported role.");
            if (data["requireProxy"] == null || data["requireProxy"].Type != JTokenType.Boolean)
                throw new InvalidDataException("Invalid core proxy requirement.");
            // Path.GetFullPath also expands existing 8.3 names on .NET Framework.
            string root = Path.GetPathRoot(Rom);
            if (string.IsNullOrEmpty(root) || root.Length < 3 || !Path.IsPathRooted(Rom))
                throw new InvalidDataException("The session ROM must use a fully qualified path.");
            Rom = Path.GetFullPath(Rom);
            RequireProxy = (bool)data["requireProxy"];
            var ports = data["ports"] as JArray;
            if (ports == null || ports.Count == 0 || ports.Count > 16 || ports.Any(p => p.Type != JTokenType.Integer || (long)p < 1 || (long)p > 16))
                throw new InvalidDataException("Expected logical controller ports from 1 to 16.");
            Ports = ports.Values<int>().OrderBy(p => p).ToArray();
            if (Ports.Distinct().Count() != Ports.Length) throw new InvalidDataException("Duplicate logical port.");
            var options = data["options"] as JObject;
            if (options == null) throw new InvalidDataException("Missing session options.");
            foreach (var p in options.Properties())
            {
                string value = Text(options, p.Name);
                if (!ValidOption(p.Name.ToLowerInvariant(), value) || _options.ContainsKey(p.Name))
                    throw new InvalidDataException("Invalid or unsupported session option.");
                _options.Add(p.Name, value);
            }
            if (!_options.ContainsKey("netplay.nickname") || (Role == "host" ?
                !_options.ContainsKey("netplay.port") || !_options.ContainsKey("netplay_public_announce") :
                !_options.ContainsKey("netplayip") || !_options.ContainsKey("netplayport")))
                throw new InvalidDataException("Missing required network options.");
        }

        private bool ValidOption(string key, string value)
        {
            if (value.Length == 0 || value.Length > 255 || value[0] == '-' ||
                value.Any(c => c < 33 || c > 126 || c == '"' || c == '\\')) return false;
            switch (key)
            {
                case "retroachievements": case "retroachievements.hardcore": case "onscreenmsg":
                    return value == "0" || value == "1";
                case "rewind": case "autosave": case "runahead": return value == "0";
                case "fastforward_ratio": return value == "1" || value == "1.000000";
                case "bezel": return NamePattern.IsMatch(value);
                case "netplay.nickname": return value.Length <= 32;
                case "netplay.password": case "netplay.spectatepassword": return Role == "host";
                case "netplay.relay": return Role == "host" && NamePattern.IsMatch(value) && value != "custom";
                case "netplay_public_announce": return Role == "host" && (value == "true" || value == "false");
                case "netplayip": return Role == "client" && Uri.CheckHostName(value) != UriHostNameType.Unknown;
                case "netplaysession": return Role == "client" && NamePattern.IsMatch(value);
                case "netplaypass": return Role == "client";
                case "netplay.port": case "netplayport":
                    ushort port;
                    return (key == "netplay.port" ? Role == "host" : Role == "client") &&
                        ushort.TryParse(value, NumberStyles.None, CultureInfo.InvariantCulture, out port) && port != 0;
                default: return false;
            }
        }

        internal void Apply(ConfigFile settings, ConfigFile cli)
        {
            if (!string.Equals(cli["system"], SystemName, StringComparison.OrdinalIgnoreCase) || string.IsNullOrEmpty(cli["rom"]) ||
                !string.Equals(Path.GetFullPath(cli["rom"]), Rom, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("Configured launch command does not match the session's ROM and system.");
            settings["emulator"] = "libretro";
            settings["core"] = Core;
            settings["updates.enabled"] = "0";
            foreach (var k in NetworkKeys) settings[k] = null;
            settings["netplay"] = "true";
            settings["netplaymode"] = Role;
            settings["netplay_device_layout"] = "custom_slot";
            settings["netplay_custom_slot"] = string.Join("_", Ports.Select(p => p.ToString(CultureInfo.InvariantCulture)).ToArray());
            foreach (var option in _options) settings[option.Key] = option.Value;
        }

        internal void CheckCore(string core, string real, string loaded)
        {
            if (!string.Equals(Core, core, StringComparison.OrdinalIgnoreCase) || !File.Exists(real) || !File.Exists(loaded))
                throw new InvalidDataException("Required libretro core unavailable or substituted.");
            if (RequireProxy && string.Equals(Path.GetFullPath(real), Path.GetFullPath(loaded), StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("Required libretro proxy unavailable.");
        }

        internal string SaveConfig(ConfigFile config, string retroarchDirectory)
        {
            // Keep the normal base for relative RetroArch paths. Never save a strict config over retroarch.cfg.
            string path = Path.Combine(retroarchDirectory, ".launch-" + Id + ".cfg");
            _configOwner = new FileStream(path + ".owner", FileMode.CreateNew, FileAccess.Write, FileShare.None);
            // The base folder may be shared. Create the file with a user-only ACL before writing session credentials.
            using (WindowsIdentity user = WindowsIdentity.GetCurrent())
            {
                var permissions = new FileSecurity();
                permissions.SetAccessRuleProtection(true, false);
                permissions.AddAccessRule(new FileSystemAccessRule(user.User, FileSystemRights.FullControl, AccessControlType.Allow));
                using (new FileStream(path, FileMode.CreateNew, FileSystemRights.Write, FileShare.None, 4096, FileOptions.None, permissions)) { }
            }
            _privateConfig = path;
            config["config_save_on_exit"] = "false";
            config["auto_overrides_enable"] = "false";
            // A local spectator preference and the classic private-room relay default cannot change a required role or transport.
            config["netplay_start_as_spectator"] = "false";
            config["netplay_use_mitm_server"] = _options.ContainsKey("netplay.relay") ? "true" : "false";
            config["netplay_public_announce"] = Role == "host" ? _options["netplay_public_announce"] : "false";
            for (int i = 1; i <= 16; i++) config["netplay_request_device_p" + i] = Ports.Contains(i) ? "true" : "false";
            if (_options.ContainsKey("OnScreenMsg")) config["video_font_enable"] = _options["OnScreenMsg"] == "1" ? "true" : "false";
            if (_options.ContainsKey("retroachievements")) config["cheevos_enable"] = _options["retroachievements"] == "1" ? "true" : "false";
            if (_options.ContainsKey("retroachievements.hardcore")) config["cheevos_hardcore_mode_enable"] = _options["retroachievements.hardcore"] == "1" ? "true" : "false";
            if (_options.ContainsKey("rewind")) config["rewind_enable"] = "false";
            if (_options.ContainsKey("autosave")) config["savestate_auto_load"] = config["savestate_auto_save"] = "false";
            if (_options.ContainsKey("runahead")) config["run_ahead_enabled"] = config["preemptive_frames_enable"] = "false";
            if (_options.ContainsKey("fastforward_ratio")) config["fastforward_ratio"] = _options["fastforward_ratio"];
            config.Save(path, true);
            return path;
        }

        // If a launcher is terminated, Windows releases its owner handle. The next libretro launch can
        // safely reap that private config without touching any live session or a user's retroarch.cfg.
        internal static void RecoverConfigs(string directory)
        {
            try
            {
                foreach (string owner in Directory.GetFiles(directory, ".launch-*.cfg.owner"))
                {
                    if (!Regex.IsMatch(Path.GetFileName(owner), @"\A\.launch-[0-9a-f]{32}\.cfg\.owner\z")) continue;
                    try
                    {
                        using (new FileStream(owner, FileMode.Open, FileAccess.Write, FileShare.None))
                            File.Delete(owner.Substring(0, owner.Length - ".owner".Length));
                        File.Delete(owner);
                    }
                    catch (IOException) { } // In use by another session.
                    catch (UnauthorizedAccessException) { } // Another Windows user owns the config.
                }
            }
            catch (DirectoryNotFoundException) { }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }

        private JObject ProcessIdentity()
        {
            return new JObject { ["sessionId"] = Id, ["launcherPid"] = _pid, ["launcherStartTimeUtc"] = _start };
        }

        private void Receipt(string suffix, JObject data)
        {
            string name = _path + suffix;
            string temp = name + "." + _pid + ".tmp";
            try
            {
                File.WriteAllText(temp, data.ToString(Formatting.None), new UTF8Encoding(false));
                File.Move(temp, name);
            }
            finally { File.Delete(temp); }
        }

        internal void Starting()
        {
            var receipt = ProcessIdentity();
            receipt["system"] = SystemName;
            receipt["core"] = Core;
            receipt["role"] = Role;
            receipt["ports"] = new JArray(Ports);
            Receipt(".started.json", receipt);
            _started = true;
        }

        internal void Finish()
        {
            if (!_claimed) return;
            try
            {
                try { if (_privateConfig != null) File.Delete(_privateConfig); }
                finally
                {
                    if (_configOwner != null)
                    {
                        string owner = _configOwner.Name;
                        _configOwner.Dispose();
                        if (_privateConfig == null || !File.Exists(_privateConfig)) File.Delete(owner);
                    }
                }
            }
            catch (IOException) { Environment.ExitCode = (int)ExitCodes.CustomError; }
            catch (UnauthorizedAccessException) { Environment.ExitCode = (int)ExitCodes.CustomError; }
            finally
            {
                if (!_started && Environment.ExitCode == 0) Environment.ExitCode = (int)ExitCodes.CustomError;
                var receipt = ProcessIdentity();
                receipt["exitCode"] = Environment.ExitCode;
                Receipt(".finished.json", receipt);
            }
        }
    }
}
