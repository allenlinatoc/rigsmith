param(
    [Parameter(Mandatory = $true)][string]$ProjectRoot,
    [string]$PlansDir,
    [Parameter(Mandatory = $true)][ValidateSet('inspect', 'init', 'set-status', 'migrate', 'cleanup')][string]$Operation,
    [string[]]$PlanId,
    [string]$Master,
    [object]$Status,
    [object]$ExpectedStatus,
    [object]$ExpectedManifestFingerprint,
    [string]$Mode,
    [object]$Days,
    [string[]]$ExcludePlanId,
    [switch]$Apply,
    [string]$PreviewFile
)

# Standalone Windows implementation. Guarded mutations require supported
# filesystem capabilities and fail closed when those capabilities are absent.
if ($PSVersionTable.PSVersion.Major -lt 5 -or
    ($PSVersionTable.PSVersion.Major -eq 5 -and $PSVersionTable.PSVersion.Minor -lt 1) -or
    $PSVersionTable.PSVersion.Major -eq 6) {
    [Console]::Error.WriteLine('{"error":"Windows PowerShell 5.1 or PowerShell 7 or later is required"}')
    exit 2
}
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)

# ConvertFrom-Json on Windows PowerShell 5.1 silently accepts duplicate keys.
# Validate object names first, including escaped spellings of the same name.
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Text;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
using System.IO;
using System.Security.Cryptography;

public sealed class RigsmithJsonNameValidator {
    private readonly string text;
    private readonly List<KeyValuePair<int, string>> insertions = new List<KeyValuePair<int, string>>();
    private int at;
    private RigsmithJsonNameValidator(string value) { text = value; }
    private void Space() { while (at < text.Length && " \t\r\n".IndexOf(text[at]) >= 0) at++; }
    private char Next() { if (at >= text.Length) throw new FormatException("truncated JSON"); return text[at++]; }
    private void Expect(char wanted) { Space(); if (Next() != wanted) throw new FormatException("invalid JSON structure"); }
    private static void AssertUnicodeScalars(string value) {
        for (int i = 0; i < value.Length; i++) {
            if (Char.IsHighSurrogate(value[i])) {
                if (i + 1 >= value.Length || !Char.IsLowSurrogate(value[i + 1])) throw new FormatException("invalid Unicode scalar");
                i++;
            } else if (Char.IsLowSurrogate(value[i])) throw new FormatException("invalid Unicode scalar");
        }
    }
    private string String() {
        Expect('"'); var value = new StringBuilder();
        while (true) {
            char c = Next();
            if (c == '"') { string result = value.ToString(); AssertUnicodeScalars(result); return result; }
            if (c < 0x20) throw new FormatException("invalid JSON string");
            if (c != '\\') { value.Append(c); continue; }
            c = Next();
            switch (c) {
                case '"': case '\\': case '/': value.Append(c); break;
                case 'b': value.Append('\b'); break; case 'f': value.Append('\f'); break;
                case 'n': value.Append('\n'); break; case 'r': value.Append('\r'); break;
                case 't': value.Append('\t'); break;
                case 'u':
                    if (at + 4 > text.Length) throw new FormatException("invalid JSON escape");
                    value.Append((char)Convert.ToInt32(text.Substring(at, 4), 16)); at += 4; break;
                default: throw new FormatException("invalid JSON escape");
            }
        }
    }
    private void Value() {
        Space(); if (at >= text.Length) throw new FormatException("truncated JSON");
        if (text[at] == '{') { Object(); return; }
        if (text[at] == '[') { Array(); return; }
        if (text[at] == '"') { String(); insertions.Add(new KeyValuePair<int, string>(at - 1, "\\u0001")); return; }
        int start = at;
        while (at < text.Length && ",]} \t\r\n".IndexOf(text[at]) < 0) at++;
        if (start == at) throw new FormatException("invalid JSON value");
        string token = text.Substring(start, at - start);
        if (token != "true" && token != "false" && token != "null" &&
            !System.Text.RegularExpressions.Regex.IsMatch(token, @"\A-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?\z"))
            throw new FormatException("invalid JSON value");
        if (System.Text.RegularExpressions.Regex.IsMatch(token, @"\A-?(?:0|[1-9][0-9]*)\z")) {
            insertions.Add(new KeyValuePair<int, string>(start, "\""));
            insertions.Add(new KeyValuePair<int, string>(at, "\\u0002\""));
        }
    }
    private void Object() {
        Expect('{'); Space(); var names = new HashSet<string>(StringComparer.Ordinal);
        if (at < text.Length && text[at] == '}') { at++; return; }
        while (true) {
            string name = String();
            if (!names.Add(name)) throw new FormatException("duplicate JSON field: " + name);
            Expect(':'); Value(); Space(); char separator = Next();
            if (separator == '}') return;
            if (separator != ',') throw new FormatException("invalid JSON object");
        }
    }
    private void Array() {
        Expect('['); Space(); if (at < text.Length && text[at] == ']') { at++; return; }
        while (true) {
            Value(); Space(); char separator = Next();
            if (separator == ']') return;
            if (separator != ',') throw new FormatException("invalid JSON array");
        }
    }
    public static void Validate(string value) {
        var reader = new RigsmithJsonNameValidator(value); reader.Value(); reader.Space();
        if (reader.at != value.Length) throw new FormatException("trailing JSON data");
    }
    public static string ProtectStringValues(string value) {
        var reader = new RigsmithJsonNameValidator(value); reader.Value(); reader.Space();
        if (reader.at != value.Length) throw new FormatException("trailing JSON data");
        var output = new StringBuilder(); int start = 0;
        foreach (var insertion in reader.insertions) {
            output.Append(value, start, insertion.Key - start).Append(insertion.Value);
            start = insertion.Key;
        }
        output.Append(value, start, value.Length - start);
        return output.ToString();
    }
}
public sealed class RigsmithUtf8Comparer : IComparer<string> {
    public int Compare(string left, string right) {
        byte[] a = Encoding.UTF8.GetBytes(left), b = Encoding.UTF8.GetBytes(right);
        for (int i = 0; i < Math.Min(a.Length, b.Length); i++)
            if (a[i] != b[i]) return a[i].CompareTo(b[i]);
        return a.Length.CompareTo(b.Length);
    }
}
public static class RigsmithCanonicalJson {
    public static string Quote(string input) {
        var result = new StringBuilder("\"");
        foreach (char c in input) {
            switch (c) {
                case '"': result.Append("\\\""); break;
                case '\\': result.Append("\\\\"); break;
                case '\b': result.Append("\\b"); break;
                case '\f': result.Append("\\f"); break;
                case '\n': result.Append("\\n"); break;
                case '\r': result.Append("\\r"); break;
                case '\t': result.Append("\\t"); break;
                default:
                    if (c < 0x20) result.Append("\\u").Append(((int)c).ToString("x4"));
                    else result.Append(c);
                    break;
            }
        }
        return result.Append('"').ToString();
    }
}
public static class RigsmithWindowsIdentity {
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern bool GetVolumeInformationByHandleW(SafeFileHandle handle, IntPtr name, uint length,
        IntPtr serial, IntPtr maximum, out uint flags, IntPtr fileSystem, uint size);

    internal static void RequireTransactionVolume(SafeFileHandle parent) {
        uint flags;
        if (!GetVolumeInformationByHandleW(parent, IntPtr.Zero, 0, IntPtr.Zero, IntPtr.Zero, out flags, IntPtr.Zero, 0))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        if ((flags & 0x00200000) == 0)
            throw new InvalidOperationException("volume lacks filesystem transactions required for plan status updates");
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct FileTime { public uint Low, High; }
    [StructLayout(LayoutKind.Sequential)]
    private struct Information {
        public uint Attributes;
        public FileTime Creation, Access, Write;
        public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern SafeFileHandle CreateFile(string name, uint access, uint share,
        IntPtr security, uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError=true)]
    private static extern bool GetFileInformationByHandle(SafeFileHandle handle, out Information info);
    public static string Held(SafeFileHandle handle, bool directory) {
        Information info;
        if (!GetFileInformationByHandle(handle, out info))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        bool isDirectory = (info.Attributes & 0x10) != 0;
        if ((info.Attributes & 0x400) != 0 || isDirectory != directory ||
            info.Volume == 0 || (info.IndexHigh == 0 && info.IndexLow == 0))
            throw new InvalidOperationException("unsafe or unavailable file identity");
        if (!directory && info.Links != 1) throw new InvalidOperationException("hard-linked file is unsafe");
        return "win-v1:" + info.Volume + ":" + info.IndexHigh + ":" + info.IndexLow;
    }
    public static string Metadata(SafeFileHandle handle, bool directory, out long size, out long ticks) {
        string identity = Held(handle, directory);
        Information info;
        if (!GetFileInformationByHandle(handle, out info))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        size = directory ? 0 : (((long)info.SizeHigh << 32) | info.SizeLow);
        long fileTime = ((long)info.Write.High << 32) | info.Write.Low;
        ticks = DateTime.FromFileTimeUtc(fileTime).Ticks;
        return identity;
    }
    public static string Read(string path) {
        using (SafeFileHandle handle = CreateFile(path, 0x80, 7, IntPtr.Zero, 3, 0x02200000, IntPtr.Zero)) {
            if (handle.IsInvalid) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
            Information info;
            if (!GetFileInformationByHandle(handle, out info))
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
            return Held(handle, (info.Attributes & 0x10) != 0);
        }
    }
    private static void PinDirectories(string full, List<SafeFileHandle> directories) {
        string root = Path.GetPathRoot(full), current = root;
        string[] parts = full.Substring(root.Length).Split(new char[] { '\\', '/' }, StringSplitOptions.RemoveEmptyEntries);
        for (int i = -1; i < parts.Length; i++) {
            if (i >= 0) current = Path.Combine(current, parts[i]);
            SafeFileHandle directory = CreateFile(current, 0x80, 3, IntPtr.Zero, 3, 0x02200000, IntPtr.Zero);
            if (directory.IsInvalid) {
                int error = Marshal.GetLastWin32Error(); directory.Dispose();
                throw new System.ComponentModel.Win32Exception(error);
            }
            directories.Add(directory);
            Held(directory, true);
        }
    }
    public static string[] ListDirectory(string path, string expected) {
        string full = Path.GetFullPath(path);
        var directories = new List<SafeFileHandle>();
        try {
            PinDirectories(full, directories);
            if (!String.IsNullOrEmpty(expected) && Held(directories[directories.Count - 1], true) != expected)
                throw new InvalidOperationException("scanned directory identity changed");
            return Directory.GetFileSystemEntries(full);
        } finally {
            for (int i = directories.Count - 1; i >= 0; i--) directories[i].Dispose();
        }
    }
    public sealed class ScannedEntry {
        public string Path, Identity;
        public bool Directory;
        public long Length, Ticks;
    }
    public static ScannedEntry[] ScanDirectory(string path, string expected) {
        string full = Path.GetFullPath(path);
        var directories = new List<SafeFileHandle>();
        var entries = new List<ScannedEntry>();
        try {
            PinDirectories(full, directories);
            if (Held(directories[directories.Count - 1], true) != expected)
                throw new InvalidOperationException("scanned directory identity changed");
            foreach (string child in Directory.GetFileSystemEntries(full)) {
                using (SafeFileHandle handle = CreateFile(child, 0x80, 7, IntPtr.Zero, 3, 0x02200000, IntPtr.Zero)) {
                    if (handle.IsInvalid) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
                    Information info;
                    if (!GetFileInformationByHandle(handle, out info))
                        throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
                    var entry = new ScannedEntry { Path = child, Directory = (info.Attributes & 0x10) != 0 };
                    entry.Identity = Metadata(handle, entry.Directory, out entry.Length, out entry.Ticks);
                    entries.Add(entry);
                }
            }
            return entries.ToArray();
        } finally {
            for (int i = directories.Count - 1; i >= 0; i--) directories[i].Dispose();
        }
    }
    public static byte[] ReadScanned(string path, string expected, long expectedSize, long expectedTicks) {
        string full = Path.GetFullPath(path);
        var directories = new List<SafeFileHandle>();
        try {
            PinDirectories(Path.GetDirectoryName(full), directories);
            using (SafeFileHandle file = CreateFile(full, 0x80000080, 1, IntPtr.Zero, 3, 0x00200080, IntPtr.Zero)) {
                if (file.IsInvalid) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
                long size, ticks;
                if (Metadata(file, false, out size, out ticks) != expected || size != expectedSize || ticks != expectedTicks)
                    throw new InvalidOperationException("scanned file identity or metadata changed");
                using (var stream = new FileStream(file, FileAccess.Read))
                using (var result = new MemoryStream()) {
                    stream.CopyTo(result);
                    return result.ToArray();
                }
            }
        } finally {
            for (int i = directories.Count - 1; i >= 0; i--) directories[i].Dispose();
        }
    }
}
public static class RigsmithMarkdown {
    private static bool IndentedCode(string line) {
        return System.Text.RegularExpressions.Regex.IsMatch(line, @"^(?: {4}| {0,3}\t)");
    }
    public sealed class RewriteResult {
        public string Text;
        public List<string[]> Changes;
    }
    private static string Destination(string value, string relative, string oldMaster, string targetMaster, List<string[]> changes) {
        bool angled = value.StartsWith("<") && value.EndsWith(">");
        string inner = angled ? value.Substring(1, value.Length - 2) : value;
        var match = System.Text.RegularExpressions.Regex.Match(inner, @"\A([^?#]*)([?#].*)?\z");
        if (!match.Success) return value;
        string path = match.Groups[1].Value, suffix = match.Groups[2].Value;
        if (path.Length == 0 || path.IndexOf(':') >= 0 || path.IndexOf('\\') >= 0 || path.StartsWith("/")) return value;
        string decoded;
        try { decoded = Uri.UnescapeDataString(path); } catch (UriFormatException) { return value; }
        int slash = relative.LastIndexOf('/');
        string prefix = slash < 0 ? "" : relative.Substring(0, slash + 1);
        var segments = new List<string>();
        foreach (string part in (prefix + decoded).Split('/')) {
            if (part == "" || part == ".") continue;
            if (part == "..") {
                if (segments.Count == 0) return value;
                segments.RemoveAt(segments.Count - 1);
            } else segments.Add(part);
        }
        if (!String.Equals(String.Join("/", segments.ToArray()), oldMaster, StringComparison.OrdinalIgnoreCase)) return value;
        int depth = slash < 0 ? 0 : relative.Substring(0, slash).Split('/').Length;
        var parent = new StringBuilder();
        for (int i = 0; i < depth; i++) parent.Append("../");
        string replacement = parent.ToString() + targetMaster + suffix;
        replacement = angled ? "<" + replacement + ">" : replacement;
        if (replacement != value) changes.Add(new string[] { relative, value, replacement });
        return replacement;
    }
    public static RewriteResult Rewrite(string text, string relative, string oldMaster, string targetMaster) {
        string fence = null;
        var output = new StringBuilder();
        var changes = new List<string[]>();
        foreach (System.Text.RegularExpressions.Match line in System.Text.RegularExpressions.Regex.Matches(text, @".*?(?:\r\n|\n|\r|\z)")) {
            string current = line.Value;
            if (current.Length == 0) continue;
            if (IndentedCode(current)) { output.Append(current); continue; }
            var marker = System.Text.RegularExpressions.Regex.Match(current, @"^[ \t]{0,3}(\x60{3,}|~{3,})");
            if (marker.Success && (fence == null || (marker.Groups[1].Value[0] == fence[0] && marker.Groups[1].Value.Length >= fence.Length))) {
                fence = fence == null ? marker.Groups[1].Value : null; output.Append(current); continue;
            }
            if (fence != null) { output.Append(current); continue; }
            string[] pieces = System.Text.RegularExpressions.Regex.Split(current, @"(\x60+[^\x60]*\x60+)");
            for (int i = 0; i < pieces.Length; i += 2) {
                pieces[i] = System.Text.RegularExpressions.Regex.Replace(pieces[i], @"(?<=\]\()(<[^>\r\n]+>|[^\s)]+)",
                    match => Destination(match.Groups[1].Value, relative, oldMaster, targetMaster, changes));
            }
            string rewritten = String.Concat(pieces);
            var reference = new System.Text.RegularExpressions.Regex(@"^([ \t]{0,3}\[[^]\r\n]+\]:[ \t]*)(<[^>\r\n]+>|[^\s]+)");
            output.Append(reference.Replace(rewritten, match =>
                match.Groups[1].Value + Destination(match.Groups[2].Value, relative, oldMaster, targetMaster, changes), 1));
        }
        return new RewriteResult { Text = output.ToString(), Changes = changes };
    }
    public static bool HasUnsupported(string text, string relative, string oldMaster, string targetMaster) {
        string fence = null;
        foreach (System.Text.RegularExpressions.Match line in System.Text.RegularExpressions.Regex.Matches(text, @".*?(?:\r\n|\n|\r|\z)")) {
            string current = line.Value;
            if (current.Length == 0) continue;
            if (IndentedCode(current)) continue;
            var marker = System.Text.RegularExpressions.Regex.Match(current, @"^[ \t]{0,3}(\x60{3,}|~{3,})");
            if (marker.Success && (fence == null || (marker.Groups[1].Value[0] == fence[0] && marker.Groups[1].Value.Length >= fence.Length))) {
                fence = fence == null ? marker.Groups[1].Value : null; continue;
            }
            if (fence != null) continue;
            string[] pieces = System.Text.RegularExpressions.Regex.Split(current, @"(\x60+[^\x60]*\x60+)");
            var outside = new StringBuilder();
            for (int i = 0; i < pieces.Length; i += 2) outside.Append(pieces[i]);
            foreach (System.Text.RegularExpressions.Match match in System.Text.RegularExpressions.Regex.Matches(outside.ToString(),
                @"\]\(([^\s]+)|^[ \t]{0,3}\[[^]]+\]:[ \t]*([^\s]+)")) {
                string value = (match.Groups[1].Success ? match.Groups[1].Value : match.Groups[2].Value).Trim('<', '>').TrimEnd(')');
                var ignored = new List<string[]>();
                if (Destination(value, relative, oldMaster, targetMaster, ignored) != value) return true;
            }
        }
        return false;
    }
    public static string RelabelStatus(string text) {
        string fence = null;
        bool header = true;
        var output = new StringBuilder();
        foreach (System.Text.RegularExpressions.Match line in System.Text.RegularExpressions.Regex.Matches(text, @".*?(?:\r\n|\n|\r|\z)")) {
            string current = line.Value;
            if (current.Length == 0) continue;
            if (IndentedCode(current)) { output.Append(current); continue; }
            var marker = System.Text.RegularExpressions.Regex.Match(current, @"^[ \t]{0,3}(\x60{3,}|~{3,})");
            if (marker.Success && (fence == null || (marker.Groups[1].Value[0] == fence[0] && marker.Groups[1].Value.Length >= fence.Length))) {
                fence = fence == null ? marker.Groups[1].Value : null; output.Append(current); continue;
            }
            if (fence == null && System.Text.RegularExpressions.Regex.IsMatch(current, @"^[ \t]*##\s")) header = false;
            if (header && fence == null && !current.TrimStart().StartsWith(">"))
                current = System.Text.RegularExpressions.Regex.Replace(current, @"^([ \t]*)Status:", 
                    match => match.Groups[1].Value + "Legacy status (before migration):",
                    System.Text.RegularExpressions.RegexOptions.IgnoreCase);
            output.Append(current);
        }
        return output.ToString();
    }
}
public static class RigsmithWindowsInit {
    [StructLayout(LayoutKind.Sequential)]
    private struct IoStatus { public IntPtr Status, Information; }
    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)]
    private struct RenameInfo {
        [MarshalAs(UnmanagedType.U1)] public bool Replace;
        public IntPtr Root;
        public uint Length;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst=10)] public string Name;
    }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern SafeFileHandle CreateFile(string path, uint access, uint share, IntPtr security,
        uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError=true)]
    private static extern bool SetFileInformationByHandle(SafeFileHandle file, int kind, ref byte value, uint size);
    [DllImport("ntdll.dll")]
    private static extern int NtSetInformationFile(SafeFileHandle file, out IoStatus status,
        ref RenameInfo info, uint length, int kind);
    [DllImport("ntdll.dll")]
    private static extern uint RtlNtStatusToDosError(int status);

    internal static SafeFileHandle Open(string path, uint access, uint share, uint disposition, uint flags) {
        SafeFileHandle handle = CreateFile(path, access, share, IntPtr.Zero, disposition, flags, IntPtr.Zero);
        if (handle.IsInvalid) {
            int error = Marshal.GetLastWin32Error(); handle.Dispose();
            throw new System.ComponentModel.Win32Exception(error);
        }
        return handle;
    }
    internal static void DeleteHeld(SafeFileHandle handle) {
        byte delete = 1;
        if (!SetFileInformationByHandle(handle, 4, ref delete, 1))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
    }
    internal static void Write(SafeFileHandle handle, byte[] data) {
        using (var alias = new SafeFileHandle(handle.DangerousGetHandle(), false))
        using (var stream = new FileStream(alias, FileAccess.ReadWrite)) {
            stream.Write(data, 0, data.Length); stream.Flush(true);
        }
    }
    internal static string Hash(SafeFileHandle handle) {
        using (var alias = new SafeFileHandle(handle.DangerousGetHandle(), false))
        using (var stream = new FileStream(alias, FileAccess.Read))
        using (var hash = SHA256.Create()) {
            stream.Position = 0;
            return BitConverter.ToString(hash.ComputeHash(stream)).Replace("-", "").ToLowerInvariant();
        }
    }
    private static void Publish(SafeFileHandle parent, SafeFileHandle source) {
        var info = new RenameInfo { Replace = false, Root = parent.DangerousGetHandle(), Length = 18, Name = "plan.json" };
        IoStatus io;
        int status = NtSetInformationFile(source, out io, ref info, (uint)Marshal.SizeOf(typeof(RenameInfo)), 10);
        if (status != 0) throw new System.ComponentModel.Win32Exception((int)RtlNtStatusToDosError(status));
    }
    public static void Initialize(string folder, string master, string masterIdentity, string masterHash,
        byte[] data, string tempName, string journalName, byte[] journalBytes, out bool recoveryNeeded) {
        recoveryNeeded = false;
        var directories = new List<SafeFileHandle>();
        SafeFileHandle lockHandle = null, masterHandle = null, journal = null, temporary = null;
        bool published = false;
        try {
            string full = Path.GetFullPath(folder);
            string root = Path.GetPathRoot(full);
            string current = root;
            string[] parts = full.Substring(root.Length).Split(new char[] { '\\', '/' }, StringSplitOptions.RemoveEmptyEntries);
            for (int i = -1; i < parts.Length; i++) {
                if (i >= 0) current = Path.Combine(current, parts[i]);
                uint access = i == parts.Length - 1 ? 0x86u : 0x80u;
                SafeFileHandle dir = Open(current, access, 3, 3, 0x02200000);
                directories.Add(dir); RigsmithWindowsIdentity.Held(dir, true);
            }
            SafeFileHandle parent = directories[directories.Count - 1];
            RigsmithWindowsIdentity.RequireTransactionVolume(parent);
            lockHandle = Open(Path.Combine(full, ".rigsmith-plan.lock"), 0xC0010080, 1, 1, 0x04200080);
            if (File.Exists(Path.Combine(full, "plan.json"))) throw new InvalidOperationException("manifest already exists");
            foreach (string entry in Directory.EnumerateFileSystemEntries(full)) {
                string leaf = Path.GetFileName(entry);
                if (leaf.StartsWith(".rigsmith-tmp-", StringComparison.Ordinal) ||
                    leaf.StartsWith(".rigsmith-backup-", StringComparison.Ordinal) ||
                    leaf.StartsWith(".rigsmith-recovery-", StringComparison.Ordinal))
                    throw new InvalidOperationException("unresolved plan recovery files require review");
            }
            masterHandle = Open(Path.Combine(full, master), 0x80010080, 1, 3, 0x00200080);
            if (RigsmithWindowsIdentity.Held(masterHandle, false) != masterIdentity || Hash(masterHandle) != masterHash)
                throw new InvalidOperationException("master identity or contents changed");
            journal = Open(Path.Combine(full, journalName), 0xC0010080, 1, 1, 0x00200080);
            Write(journal, journalBytes);
            temporary = Open(Path.Combine(full, tempName), 0xC0010080, 1, 1, 0x00200080);
            Write(temporary, data);
            if (RigsmithWindowsIdentity.Held(masterHandle, false) != masterIdentity || Hash(masterHandle) != masterHash)
                throw new InvalidOperationException("master changed during initialization");
            Publish(parent, temporary); published = true;
            if (RigsmithWindowsIdentity.Held(masterHandle, false) != masterIdentity || Hash(masterHandle) != masterHash)
                throw new IOException("master changed after publication");
            using (var sha = SHA256.Create()) {
                string expected = BitConverter.ToString(sha.ComputeHash(data)).Replace("-", "").ToLowerInvariant();
                if (Hash(temporary) != expected) throw new IOException("published manifest did not verify");
            }
            DeleteHeld(journal);
        } catch {
            bool cleanupFailed = false;
            if (!published && temporary != null && !temporary.IsInvalid) {
                try { DeleteHeld(temporary); } catch { cleanupFailed = true; }
            }
            if (!published && !cleanupFailed && journal != null && !journal.IsInvalid) {
                try { DeleteHeld(journal); } catch { cleanupFailed = true; }
            }
            recoveryNeeded = published || cleanupFailed;
            throw;
        } finally {
            if (temporary != null) temporary.Dispose();
            if (journal != null) journal.Dispose();
            if (masterHandle != null) masterHandle.Dispose();
            if (lockHandle != null) lockHandle.Dispose();
            for (int i = directories.Count - 1; i >= 0; i--) directories[i].Dispose();
        }
    }
}
public static class RigsmithWindowsLifecycle {
    [DllImport("ktmw32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    internal static extern SafeFileHandle CreateTransaction(IntPtr attributes, IntPtr uow, uint options,
        uint isolation, uint flags, uint timeout, string description);
    [DllImport("ktmw32.dll", SetLastError=true)]
    internal static extern bool CommitTransaction(SafeFileHandle transaction);
    [DllImport("ktmw32.dll", SetLastError=true)]
    internal static extern bool RollbackTransaction(SafeFileHandle transaction);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    internal static extern SafeFileHandle CreateFileTransacted(string path, uint access, uint share, IntPtr security,
        uint disposition, uint flags, IntPtr template, SafeFileHandle transaction, IntPtr mini, IntPtr extended);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    internal static extern bool MoveFileTransacted(string source, string destination, IntPtr progress,
        IntPtr data, uint flags, SafeFileHandle transaction);

    internal static SafeFileHandle OpenTx(string path, uint disposition, SafeFileHandle transaction) {
        SafeFileHandle result = CreateFileTransacted(path, 0xC0010080, 7, IntPtr.Zero, disposition,
            0x00200080, IntPtr.Zero, transaction, IntPtr.Zero, IntPtr.Zero);
        if (result.IsInvalid) {
            int error = Marshal.GetLastWin32Error(); result.Dispose();
            throw new System.ComponentModel.Win32Exception(error);
        }
        RigsmithWindowsIdentity.Held(result, false);
        return result;
    }
    internal static SafeFileHandle Pin(string path, bool create, List<SafeFileHandle> held) {
        string full = Path.GetFullPath(path), root = Path.GetPathRoot(full), current = root;
        string[] parts = full.Substring(root.Length).Split(new char[] { '\\', '/' }, StringSplitOptions.RemoveEmptyEntries);
        SafeFileHandle result = null;
        for (int i = -1; i < parts.Length; i++) {
            if (i >= 0) current = Path.Combine(current, parts[i]);
            uint access = create && i == parts.Length - 1 ? 0x86u : 0x80u;
            result = RigsmithWindowsInit.Open(current, access, 3, 3, 0x02200000);
            held.Add(result); RigsmithWindowsIdentity.Held(result, true);
        }
        return result;
    }
    private static List<string> MarkdownNames(string root) {
        var result = new List<string>(); var pending = new Stack<string>(); pending.Push(root);
        while (pending.Count > 0) {
            foreach (string path in Directory.EnumerateFileSystemEntries(pending.Pop())) {
                FileAttributes attributes = File.GetAttributes(path);
                if ((attributes & FileAttributes.ReparsePoint) != 0) throw new InvalidOperationException("link or reparse point");
                if ((attributes & FileAttributes.Directory) != 0) pending.Push(path);
                else if (String.Equals(Path.GetExtension(path), ".md", StringComparison.OrdinalIgnoreCase))
                    result.Add(path.Substring(root.Length).TrimStart('\\', '/').Replace('\\', '/'));
            }
        }
        result.Sort(new RigsmithUtf8Comparer()); return result;
    }
    private static void VerifyMarkdown(string folder, string[] names, string[] hashes, string[] identities,
        List<SafeFileHandle> files) {
        List<string> current = MarkdownNames(folder);
        if (current.Count != names.Length) throw new InvalidOperationException("Markdown inventory changed");
        for (int i = 0; i < names.Length; i++) {
            if (!String.Equals(current[i], names[i], StringComparison.Ordinal) ||
                RigsmithWindowsIdentity.Held(files[i], false) != identities[i] ||
                RigsmithWindowsInit.Hash(files[i]) != hashes[i])
                throw new InvalidOperationException("Markdown file changed");
        }
    }
    public static void Update(string folder, string expectedIdentity, string expectedHash, byte[] data,
        string tempName, string journalName, byte[] journalBytes, string[] docNames, string[] docHashes,
        string[] docIdentities, bool update, out bool recoveryNeeded) {
        recoveryNeeded = false;
        var directories = new List<SafeFileHandle>(); var documents = new List<SafeFileHandle>();
        SafeFileHandle lockHandle = null, journal = null, transaction = null, oldFile = null, temporary = null;
        bool attempted = false, committed = false;
        try {
            string full = Path.GetFullPath(folder);
            Pin(full, true, directories);
            lockHandle = RigsmithWindowsInit.Open(Path.Combine(full, ".rigsmith-plan.lock"), 0xC0010080, 1, 1, 0x04200080);
            foreach (string entry in Directory.EnumerateFileSystemEntries(full)) {
                string name = Path.GetFileName(entry);
                if (name.StartsWith(".rigsmith-tmp-", StringComparison.Ordinal) ||
                    name.StartsWith(".rigsmith-backup-", StringComparison.Ordinal) ||
                    name.StartsWith(".rigsmith-recovery-", StringComparison.Ordinal))
                    throw new InvalidOperationException("unresolved plan recovery files require review");
            }
            if (docNames.Length != docHashes.Length || docNames.Length != docIdentities.Length)
                throw new InvalidOperationException("invalid Markdown snapshot");
            for (int i = 0; i < docNames.Length; i++) {
                string path = Path.Combine(full, docNames[i].Replace('/', Path.DirectorySeparatorChar));
                string parent = Path.GetDirectoryName(path);
                if (!String.Equals(parent, full, StringComparison.OrdinalIgnoreCase)) Pin(parent, false, directories);
                SafeFileHandle file = RigsmithWindowsInit.Open(path, 0x80000080, 1, 3, 0x00200080);
                documents.Add(file);
                if (RigsmithWindowsIdentity.Held(file, false) != docIdentities[i] || RigsmithWindowsInit.Hash(file) != docHashes[i])
                    throw new InvalidOperationException("Markdown file changed");
            }
            if (docNames.Length > 0) VerifyMarkdown(full, docNames, docHashes, docIdentities, documents);
            transaction = CreateTransaction(IntPtr.Zero, IntPtr.Zero, 0, 0, 0, 0, null);
            if (transaction.IsInvalid) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
            string target = Path.Combine(full, "plan.json");
            oldFile = OpenTx(target, 3, transaction);
            if (RigsmithWindowsIdentity.Held(oldFile, false) != expectedIdentity || RigsmithWindowsInit.Hash(oldFile) != expectedHash)
                throw new InvalidOperationException("manifest changed since review");
            oldFile.Dispose(); oldFile = null;
            if (!update) {
                if (!RollbackTransaction(transaction)) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
                return;
            }
            journal = RigsmithWindowsInit.Open(Path.Combine(full, journalName), 0xC0010080, 1, 1, 0x00200080);
            RigsmithWindowsInit.Write(journal, journalBytes);
            temporary = OpenTx(Path.Combine(full, tempName), 1, transaction);
            RigsmithWindowsInit.Write(temporary, data);
            string stagedIdentity = RigsmithWindowsIdentity.Held(temporary, false);
            temporary.Dispose(); temporary = null;
            if (!MoveFileTransacted(Path.Combine(full, tempName), target, IntPtr.Zero, IntPtr.Zero, 1, transaction))
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
            if (docNames.Length > 0) VerifyMarkdown(full, docNames, docHashes, docIdentities, documents);
            attempted = true;
            if (!CommitTransaction(transaction)) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
            committed = true;
            if (docNames.Length > 0) VerifyMarkdown(full, docNames, docHashes, docIdentities, documents);
            using (SafeFileHandle saved = RigsmithWindowsInit.Open(target, 0x80000080, 1, 3, 0x00200080)) {
                using (var hash = SHA256.Create()) {
                    string expected = BitConverter.ToString(hash.ComputeHash(data)).Replace("-", "").ToLowerInvariant();
                    if (RigsmithWindowsIdentity.Held(saved, false) != stagedIdentity || RigsmithWindowsInit.Hash(saved) != expected)
                        throw new IOException("published manifest changed");
                }
            }
            RigsmithWindowsInit.DeleteHeld(journal);
        } catch {
            bool cleanupFailed = false;
            if (!attempted && transaction != null && !transaction.IsInvalid) {
                try { if (!RollbackTransaction(transaction)) cleanupFailed = true; } catch { cleanupFailed = true; }
            }
            if (!attempted && !cleanupFailed && journal != null && !journal.IsInvalid) {
                try { RigsmithWindowsInit.DeleteHeld(journal); } catch { cleanupFailed = true; }
            }
            recoveryNeeded = attempted || committed || cleanupFailed;
            throw;
        } finally {
            if (temporary != null) temporary.Dispose();
            if (oldFile != null) oldFile.Dispose();
            if (transaction != null) transaction.Dispose();
            if (journal != null) journal.Dispose();
            for (int i = documents.Count - 1; i >= 0; i--) documents[i].Dispose();
            if (lockHandle != null) lockHandle.Dispose();
            for (int i = directories.Count - 1; i >= 0; i--) directories[i].Dispose();
        }
    }
}
public sealed class RigsmithGlobalPlanLock : IDisposable {
    private readonly List<SafeFileHandle> directories = new List<SafeFileHandle>();
    private SafeFileHandle file;
    public RigsmithGlobalPlanLock(string plans, string id) {
        try {
            RigsmithWindowsLifecycle.Pin(plans, true, directories);
            foreach (string entry in Directory.EnumerateFileSystemEntries(plans))
                if (Path.GetFileName(entry).StartsWith(".rigsmith-migration-recovery-" + id + "-", StringComparison.Ordinal))
                    throw new InvalidOperationException("unresolved migration recovery requires review");
            file = RigsmithWindowsInit.Open(Path.Combine(plans, ".rigsmith-plan-lock-" + id), 0xC0010080, 1, 1, 0x00200080);
            RigsmithWindowsIdentity.Held(file, false);
        } catch {
            Dispose();
            throw;
        }
    }
    public void Dispose() {
        try {
            if (file != null && !file.IsInvalid && !file.IsClosed) RigsmithWindowsInit.DeleteHeld(file);
        } finally {
            if (file != null) file.Dispose();
            for (int i = directories.Count - 1; i >= 0; i--) directories[i].Dispose();
            directories.Clear();
        }
    }
}
public sealed class RigsmithWindowsCleanup : IDisposable {
    private sealed class Entry {
        public string Relative, Path, Identity, Hash;
        public bool Directory;
        public long Size, Ticks;
    }
    private sealed class Plan {
        public string Id, Root, Master, EntriesRootIdentity;
        public List<Entry> Entries;
    }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern bool DeleteFileTransacted(string path, SafeFileHandle transaction);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern bool RemoveDirectoryTransacted(string path, SafeFileHandle transaction);
    private readonly string plans;
    private readonly List<SafeFileHandle> directories = new List<SafeFileHandle>();
    private readonly List<RigsmithGlobalPlanLock> locks = new List<RigsmithGlobalPlanLock>();
    private readonly List<Plan> prepared = new List<Plan>();
    private readonly SafeFileHandle transaction;
    private SafeFileHandle preview, journal;
    private readonly string previewIdentity, previewHash;
    private bool attempted, committed, finished;
    private readonly Dictionary<string, string> migrationOutputs = new Dictionary<string, string>(StringComparer.Ordinal);
    private readonly Dictionary<string, string> migrationHashes = new Dictionary<string, string>(StringComparer.Ordinal);
    public bool RecoveryNeeded { get; private set; }

    public RigsmithWindowsCleanup(string plansRoot, string expectedRootIdentity, string[] ids, string previewPath, string expectedPreviewIdentity, string expectedPreviewHash) {
        plans = Path.GetFullPath(plansRoot); previewIdentity = expectedPreviewIdentity; previewHash = expectedPreviewHash;
        try {
            SafeFileHandle rootPin = RigsmithWindowsLifecycle.Pin(plans, true, directories);
            if (RigsmithWindowsIdentity.Held(rootPin, true) != expectedRootIdentity)
                throw new InvalidOperationException("plans root identity changed");
            RigsmithWindowsLifecycle.Pin(Path.GetDirectoryName(previewPath), false, directories);
            preview = RigsmithWindowsInit.Open(previewPath, 0x80000080, 1, 3, 0x00200080);
            VerifyPreview();
            foreach (string id in ids) locks.Add(new RigsmithGlobalPlanLock(plans, id));
            transaction = RigsmithWindowsLifecycle.CreateTransaction(IntPtr.Zero, IntPtr.Zero, 0, 0, 0, 0, null);
            if (transaction.IsInvalid) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        } catch {
            Dispose();
            throw;
        }
    }
    public void VerifyPreview() {
        if (RigsmithWindowsIdentity.Held(preview, false) != previewIdentity || RigsmithWindowsInit.Hash(preview) != previewHash)
            throw new InvalidOperationException("reviewed preview changed");
    }
    private static List<Entry> Entries(string root) {
        var result = new List<Entry>(); var pending = new Stack<string>(); pending.Push(root);
        while (pending.Count > 0) {
            foreach (string path in Directory.EnumerateFileSystemEntries(pending.Pop())) {
                FileAttributes attributes = File.GetAttributes(path);
                if ((attributes & FileAttributes.ReparsePoint) != 0) throw new InvalidOperationException("link or reparse point");
                bool directory = (attributes & FileAttributes.Directory) != 0;
                string relative = path.Substring(root.Length).TrimStart('\\', '/').Replace('\\', '/');
                result.Add(new Entry { Relative = relative, Path = path, Directory = directory });
                if (directory) pending.Push(path);
            }
        }
        result.Sort((a, b) => new RigsmithUtf8Comparer().Compare(a.Relative, b.Relative));
        return result;
    }
    private static void MatchContents(List<Entry> entries, string[] paths, string[] types) {
        if (entries.Count != paths.Length || paths.Length != types.Length) throw new InvalidOperationException("plan contents changed");
        for (int i = 0; i < entries.Count; i++) {
            string kind = entries[i].Directory ? "directory" : "file";
            if (entries[i].Relative != paths[i] || kind != types[i]) throw new InvalidOperationException("plan contents changed");
        }
    }
    private SafeFileHandle LockDirectory(string path) {
        SafeFileHandle handle = RigsmithWindowsLifecycle.CreateFileTransacted(path, 0x00100082, 7, IntPtr.Zero,
            3, 0x02200000, IntPtr.Zero, transaction, IntPtr.Zero, IntPtr.Zero);
        if (handle.IsInvalid) {
            int error = Marshal.GetLastWin32Error(); handle.Dispose();
            throw new System.ComponentModel.Win32Exception(error);
        }
        RigsmithWindowsIdentity.Held(handle, true); return handle;
    }
    public void Prepare(string id, string expectedIdentity, string expectedFingerprint, string master,
        string[] paths, string[] types) {
        string root = Path.Combine(plans, id);
        if (RigsmithWindowsIdentity.Read(root) != expectedIdentity) throw new InvalidOperationException("plan identity changed");
        List<Entry> entries = Entries(root);
        MatchContents(entries, paths, types);
        var planPins = new List<SafeFileHandle>();
        try {
            SafeFileHandle rootPin = RigsmithWindowsLifecycle.Pin(root, false, planPins);
            if (RigsmithWindowsIdentity.Held(rootPin, true) != expectedIdentity) throw new InvalidOperationException("plan identity changed");
            var identities = new Dictionary<string, string>(StringComparer.Ordinal);
            identities.Add("", expectedIdentity);
            foreach (Entry entry in entries) if (entry.Directory) {
                SafeFileHandle pin = RigsmithWindowsLifecycle.Pin(entry.Path, false, planPins);
                identities.Add(entry.Relative, RigsmithWindowsIdentity.Held(pin, true));
            }
            using (SafeFileHandle rootTx = LockDirectory(root)) {
                if (RigsmithWindowsIdentity.Held(rootTx, true) != expectedIdentity) throw new InvalidOperationException("plan identity changed");
            }
            foreach (Entry entry in entries) {
                if (entry.Directory) {
                    using (SafeFileHandle held = LockDirectory(entry.Path)) {
                        entry.Identity = RigsmithWindowsIdentity.Metadata(held, true, out entry.Size, out entry.Ticks);
                        if (entry.Identity != identities[entry.Relative]) throw new InvalidOperationException("directory identity changed");
                        entry.Hash = "-";
                    }
                } else {
                    using (SafeFileHandle held = RigsmithWindowsLifecycle.OpenTx(entry.Path, 3, transaction)) {
                        entry.Identity = RigsmithWindowsIdentity.Metadata(held, false, out entry.Size, out entry.Ticks);
                        entry.Hash = RigsmithWindowsInit.Hash(held);
                    }
                }
            }
            MatchContents(Entries(root), paths, types);
            var lines = new StringBuilder();
            foreach (Entry entry in entries) {
                lines.Append(Convert.ToBase64String(Encoding.UTF8.GetBytes(entry.Relative))).Append(' ')
                    .Append(entry.Directory ? "directory" : "file").Append(' ').Append(entry.Identity).Append(' ')
                    .Append(entry.Size).Append(' ').Append(entry.Ticks).Append(' ').Append(entry.Hash).Append('\n');
            }
            using (var hash = SHA256.Create()) {
                string actual = BitConverter.ToString(hash.ComputeHash(Encoding.UTF8.GetBytes(lines.ToString()))).Replace("-", "").ToLowerInvariant();
                if (actual != expectedFingerprint) throw new InvalidOperationException("plan tree changed since review");
            }
            prepared.Add(new Plan { Id = id, Root = root, Master = master, EntriesRootIdentity = expectedIdentity, Entries = entries });
        } finally {
            for (int i = planPins.Count - 1; i >= 0; i--) planPins[i].Dispose();
        }
    }
    public void Delete(string journalName, byte[] journalBytes) {
        journal = RigsmithWindowsInit.Open(Path.Combine(plans, journalName), 0xC0010080, 1, 1, 0x00200080);
        RigsmithWindowsInit.Write(journal, journalBytes);
        foreach (Plan plan in prepared) {
            List<Entry> now = Entries(plan.Root);
            if (now.Count != plan.Entries.Count) throw new InvalidOperationException("plan contents changed before cleanup");
            for (int i = 0; i < now.Count; i++)
                if (now[i].Relative != plan.Entries[i].Relative || now[i].Directory != plan.Entries[i].Directory)
                    throw new InvalidOperationException("plan contents changed before cleanup");
        }
        foreach (Plan plan in prepared) {
            var files = plan.Entries.FindAll(e => !e.Directory);
            files.Sort((a, b) => {
                int aRank = a.Relative == "plan.json" ? 2 : a.Relative == plan.Master ? 1 : 0;
                int bRank = b.Relative == "plan.json" ? 2 : b.Relative == plan.Master ? 1 : 0;
                return aRank != bRank ? aRank.CompareTo(bRank) : new RigsmithUtf8Comparer().Compare(a.Relative, b.Relative);
            });
            foreach (Entry file in files)
                if (!DeleteFileTransacted(file.Path, transaction)) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
            var subdirectories = plan.Entries.FindAll(e => e.Directory);
            subdirectories.Sort((a, b) => {
                int aDepth = a.Relative.Split('/').Length, bDepth = b.Relative.Split('/').Length;
                return aDepth != bDepth ? bDepth.CompareTo(aDepth) : new RigsmithUtf8Comparer().Compare(a.Relative, b.Relative);
            });
            foreach (Entry directory in subdirectories)
                if (!RemoveDirectoryTransacted(directory.Path, transaction)) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
            if (!RemoveDirectoryTransacted(plan.Root, transaction)) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        }
    }
    public byte[] ReadOriginal(string id, string relative) {
        Plan plan = prepared.Find(p => p.Id == id);
        if (plan == null) throw new InvalidOperationException("plan is not prepared");
        Entry entry = plan.Entries.Find(e => e.Relative == relative && !e.Directory);
        if (entry == null) throw new InvalidOperationException("file is not in the reviewed plan");
        using (SafeFileHandle held = RigsmithWindowsLifecycle.OpenTx(entry.Path, 3, transaction)) {
            if (RigsmithWindowsIdentity.Held(held, false) != entry.Identity || RigsmithWindowsInit.Hash(held) != entry.Hash)
                throw new InvalidOperationException("file changed during migration");
            using (var alias = new SafeFileHandle(held.DangerousGetHandle(), false))
            using (var stream = new FileStream(alias, FileAccess.Read))
            using (var buffer = new MemoryStream()) {
                stream.Position = 0; stream.CopyTo(buffer); return buffer.ToArray();
            }
        }
    }
    public void StageMigration(string id, string[] paths, byte[][] contents, string journalName, byte[] journalBytes) {
        if (prepared.Count != 1 || prepared[0].Id != id || paths.Length != contents.Length)
            throw new InvalidOperationException("invalid migration outputs");
        Plan plan = prepared[0];
        journal = RigsmithWindowsInit.Open(Path.Combine(plans, journalName), 0xC0010080, 1, 1, 0x00200080);
        RigsmithWindowsInit.Write(journal, journalBytes);
        List<Entry> now = Entries(plan.Root);
        if (now.Count != plan.Entries.Count) throw new InvalidOperationException("plan contents changed before migration");
        for (int i = 0; i < now.Count; i++)
            if (now[i].Relative != plan.Entries[i].Relative || now[i].Directory != plan.Entries[i].Directory)
                throw new InvalidOperationException("plan contents changed before migration");
        for (int i = 0; i < paths.Length; i++) {
            string relative = paths[i];
            if (String.IsNullOrEmpty(relative) || Path.IsPathRooted(relative) || relative.IndexOf('\\') >= 0)
                throw new InvalidOperationException("unsafe migration output");
            foreach (string part in relative.Split('/'))
                if (part == "" || part == "." || part == "..") throw new InvalidOperationException("unsafe migration output");
            string destination = Path.Combine(plan.Root, relative.Replace('/', Path.DirectorySeparatorChar));
            Entry existing = plan.Entries.Find(e => e.Relative == relative);
            if (existing != null && existing.Directory) throw new InvalidOperationException("migration output is a directory");
            string staged = existing == null ? destination : Path.Combine(Path.GetDirectoryName(destination), ".rigsmith-tmp-" + Guid.NewGuid().ToString("N"));
            using (SafeFileHandle output = RigsmithWindowsLifecycle.OpenTx(staged, 1, transaction)) {
                RigsmithWindowsInit.Write(output, contents[i]);
                migrationOutputs.Add(relative, RigsmithWindowsIdentity.Held(output, false));
                migrationHashes.Add(relative, RigsmithWindowsInit.Hash(output));
            }
            if (existing != null && !RigsmithWindowsLifecycle.MoveFileTransacted(staged, destination, IntPtr.Zero, IntPtr.Zero, 1, transaction))
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        }
        now = Entries(plan.Root);
        if (now.Count != plan.Entries.Count) throw new InvalidOperationException("plan contents changed before migration commit");
        for (int i = 0; i < now.Count; i++)
            if (now[i].Relative != plan.Entries[i].Relative || now[i].Directory != plan.Entries[i].Directory)
                throw new InvalidOperationException("plan contents changed before migration commit");
    }
    public void CommitMigration() {
        attempted = true;
        if (!RigsmithWindowsLifecycle.CommitTransaction(transaction))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        committed = true;
        Plan plan = prepared[0];
        if (RigsmithWindowsIdentity.Read(plan.Root) != plan.EntriesRootIdentity)
            throw new IOException("plan identity changed during migration commit");
        var expected = new HashSet<string>(StringComparer.Ordinal);
        foreach (Entry entry in plan.Entries) expected.Add(entry.Relative);
        foreach (string name in migrationOutputs.Keys) expected.Add(name);
        List<Entry> after = Entries(plan.Root);
        if (after.Count != expected.Count) throw new IOException("plan contents changed during migration commit");
        foreach (Entry entry in after) {
            if (!expected.Contains(entry.Relative)) throw new IOException("plan contents changed during migration commit");
            Entry original = plan.Entries.Find(e => e.Relative == entry.Relative);
            if (original == null || migrationOutputs.ContainsKey(entry.Relative)) continue;
            if (entry.Directory != original.Directory || RigsmithWindowsIdentity.Read(entry.Path) != original.Identity)
                throw new IOException("unchanged plan entry changed during migration commit");
            if (!entry.Directory) using (SafeFileHandle held = RigsmithWindowsInit.Open(entry.Path, 0x80000080, 1, 3, 0x00200080)) {
                if (RigsmithWindowsIdentity.Held(held, false) != original.Identity || RigsmithWindowsInit.Hash(held) != original.Hash)
                    throw new IOException("unchanged plan file changed during migration commit");
            }
        }
        foreach (string relative in migrationOutputs.Keys) {
            string path = Path.Combine(plan.Root, relative.Replace('/', Path.DirectorySeparatorChar));
            using (SafeFileHandle held = RigsmithWindowsInit.Open(path, 0x80000080, 1, 3, 0x00200080)) {
                if (RigsmithWindowsIdentity.Held(held, false) != migrationOutputs[relative] || RigsmithWindowsInit.Hash(held) != migrationHashes[relative])
                    throw new IOException("migrated file changed during commit");
            }
        }
    }
    public void Commit() {
        attempted = true;
        if (!RigsmithWindowsLifecycle.CommitTransaction(transaction))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        committed = true;
        foreach (Plan plan in prepared) {
            if (File.Exists(plan.Root) || Directory.Exists(plan.Root))
                throw new IOException("a removed plan path exists after commit; review required");
        }
    }
    public void Finish() {
        if (!committed) throw new InvalidOperationException("cleanup was not committed");
        if (journal != null) RigsmithWindowsInit.DeleteHeld(journal);
        finished = true;
    }
    public void Dispose() {
        if (!committed && !attempted && transaction != null && !transaction.IsInvalid) {
            if (!RigsmithWindowsLifecycle.RollbackTransaction(transaction)) RecoveryNeeded = true;
        }
        if (!attempted && !RecoveryNeeded && journal != null && !journal.IsInvalid) {
            try { RigsmithWindowsInit.DeleteHeld(journal); } catch { RecoveryNeeded = true; }
        }
        if (attempted && !finished) RecoveryNeeded = true;
        if (transaction != null) transaction.Dispose();
        if (journal != null) journal.Dispose();
        if (preview != null) preview.Dispose();
        for (int i = locks.Count - 1; i >= 0; i--) {
            try { locks[i].Dispose(); } catch { RecoveryNeeded = true; }
        }
        for (int i = directories.Count - 1; i >= 0; i--) directories[i].Dispose();
        locks.Clear(); directories.Clear();
    }
}
'@

function Restore-JsonStringValues($Value) {
    if ($null -eq $Value) { return $null }
    if ($Value -is [string]) {
        if ($Value.Length -eq 0) { throw 'invalid protected JSON string' }
        $suffix = $Value[$Value.Length - 1]
        $body = $Value.Substring(0, $Value.Length - 1)
        if ($suffix -eq [char]1) { return $body }
        if ($suffix -eq [char]2) {
            $integer = [System.Numerics.BigInteger]::Parse($body, [Globalization.CultureInfo]::InvariantCulture)
            if ($integer -ge [int]::MinValue -and $integer -le [int]::MaxValue) { return [int]$integer }
            if ($integer -ge [long]::MinValue -and $integer -le [long]::MaxValue) { return [long]$integer }
            return $integer
        }
        throw 'invalid protected JSON string'
    }
    if ($Value -is [array]) {
        for ($i = 0; $i -lt $Value.Length; $i++) { $Value[$i] = Restore-JsonStringValues $Value[$i] }
        return ,$Value
    }
    if ($Value -is [pscustomobject]) {
        foreach ($property in $Value.PSObject.Properties) { $property.Value = Restore-JsonStringValues $property.Value }
    }
    return $Value
}

function Convert-StrictJsonText([string]$Text) {
    # Older ConvertFrom-Json versions silently convert ISO timestamps to DateTime.
    # Protect string values and integer tokens so types survive every supported runtime.
    $protected = [RigsmithJsonNameValidator]::ProtectStringValues($Text)
    $parsed = ConvertFrom-Json -InputObject $protected -ErrorAction Stop
    return Restore-JsonStringValues $parsed
}

function Read-StrictJson([string]$Path) {
    $encoding = New-Object System.Text.UTF8Encoding($false, $true)
    $text = $encoding.GetString((Get-CheckedFile $Path).Bytes)
    if ($text.StartsWith([string][char]0xFEFF, [StringComparison]::Ordinal)) { $text = $text.Substring(1) }
    return Convert-StrictJsonText $text
}

function Assert-SafeRelative([string]$Value, [bool]$SingleComponent = $false) {
    if ([string]::IsNullOrEmpty($Value) -or $Value.Contains('\') -or $Value.Contains(':') -or
        [IO.Path]::IsPathRooted($Value)) { throw 'invalid relative path' }
    $parts = $Value.Split('/')
    if ($SingleComponent -and $parts.Length -ne 1) { throw 'invalid relative path' }
    foreach ($part in $parts) {
        if ($part -in @('', '.', '..') -or $part.EndsWith('.') -or $part.EndsWith(' ') -or
            $part -match '[\x00-\x1f<>"|?*]' -or
            $part -match '^(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$') {
            throw 'unsafe path component'
        }
    }
}

function Assert-PathComponents([string]$Path) {
    $full = [IO.Path]::GetFullPath($Path)
    $root = [IO.Path]::GetPathRoot($full)
    $current = $root
    $relative = $full.Substring($root.Length)
    foreach ($part in ($relative -split '[\\/]')) {
        if (-not $part) { continue }
        $current = [IO.Path]::Combine($current, $part)
        if (-not [IO.File]::Exists($current) -and -not [IO.Directory]::Exists($current)) { break }
        $attributes = [IO.File]::GetAttributes($current)
        if (($attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw "link or reparse point: $current" }
    }
}

function Get-DirectoryEntries([string]$Directory) {
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        $identity = [RigsmithWindowsIdentity]::Read($Directory)
        return [RigsmithWindowsIdentity]::ListDirectory($Directory, $identity)
    }
    return [IO.Directory]::EnumerateFileSystemEntries($Directory)
}

function Test-DirectoryEntry([string]$Directory, [string]$Name) {
    if (-not [IO.Directory]::Exists($Directory)) { return $false }
    foreach ($entry in (Get-DirectoryEntries $Directory)) {
        if ([IO.Path]::GetFileName($entry) -ceq $Name) { return $true }
    }
    return $false
}

function Release-GlobalLock($Lock, [string]$Id, [string]$OperationName) {
    try { $Lock.Dispose() }
    catch {
        $result = [ordered]@{ schema_version = 1; operation = $OperationName; approved_ids = @($Id);
            results = @([ordered]@{ id = $Id; status = 'partial'; reason = 'recovery_required';
                detail = ('plan lock cleanup failed: ' + $_.Exception.Message); affected_paths = @('plan.json');
                recovery = @(('.rigsmith-plan-lock-' + $Id)) }); totals = @{ partial = 1 } }
        [Console]::Out.WriteLine(($result | ConvertTo-Json -Depth 40))
        exit 1
    }
}

function Get-Sha256([byte[]]$Bytes) {
    $hash = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($hash.ComputeHash($Bytes))).Replace('-', '').ToLowerInvariant() }
    finally { $hash.Dispose() }
}

function Get-CanonicalJson($Value) {
    if ($null -eq $Value) { return 'null' }
    if ($Value -is [string]) { return [RigsmithCanonicalJson]::Quote($Value) }
    if ($Value -is [bool]) { return $Value.ToString().ToLowerInvariant() }
    if ($Value -is [int] -or $Value -is [long] -or $Value -is [System.Numerics.BigInteger]) { return $Value.ToString([Globalization.CultureInfo]::InvariantCulture) }
    if ($Value -is [array] -or $Value -is [System.Collections.IList]) {
        $parts = New-Object 'System.Collections.Generic.List[string]'
        foreach ($item in $Value) { $parts.Add((Get-CanonicalJson $item)) }
        return '[' + ($parts -join ',') + ']'
    }
    $properties = New-Object 'System.Collections.Generic.Dictionary[string,object]' ([StringComparer]::Ordinal)
    if ($Value -is [System.Collections.IDictionary]) {
        foreach ($key in $Value.Keys) {
            if ($key -isnot [string]) { throw 'invalid JSON object key' }
            $properties.Add($key, $Value[$key])
        }
    } elseif ($Value -is [pscustomobject]) {
        foreach ($property in $Value.PSObject.Properties) { $properties.Add($property.Name, $property.Value) }
    } else { throw 'invalid JSON value' }
    $names = [string[]]@($properties.Keys)
    [Array]::Sort($names, [StringComparer]::Ordinal)
    $parts = New-Object 'System.Collections.Generic.List[string]'
    foreach ($name in $names) { $parts.Add(([RigsmithCanonicalJson]::Quote($name) + ':' + (Get-CanonicalJson $properties[$name]))) }
    return '{' + ($parts -join ',') + '}'
}

function Get-PlanDate([string]$Id) {
    if ($Id -cnotmatch '^([0-9]{8})-[a-z0-9]+(?:-[a-z0-9]+)*-[a-z0-9]+$') { throw 'invalid plan id' }
    $parsed = [datetime]::MinValue
    if (-not [datetime]::TryParseExact($Matches[1], 'yyyyMMdd', [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::None, [ref]$parsed)) { throw 'invalid plan date' }
    if ($parsed.Date -gt [datetime]::Today) { throw 'future plan date' }
    return $parsed.Date
}

function Convert-DayThreshold($Value) {
    if ($Value -is [string]) {
        if ($Value -cnotmatch '\A\+?[0-9]+\z') { throw 'days must be a nonnegative whole integer' }
        return [System.Numerics.BigInteger]::Parse($Value, [Globalization.CultureInfo]::InvariantCulture)
    }
    if ($Value -is [System.Byte] -or $Value -is [System.SByte] -or $Value -is [System.Int16] -or $Value -is [System.UInt16] -or
        $Value -is [System.Int32] -or $Value -is [System.UInt32] -or $Value -is [System.Int64] -or $Value -is [System.UInt64] -or
        $Value -is [System.Numerics.BigInteger]) {
        if ($Value -lt 0) { throw 'days must be a nonnegative whole integer' }
        return [System.Numerics.BigInteger]$Value
    }
    throw 'days must be a nonnegative whole integer'
}

function Resolve-Scope([string]$Root, [string]$Override, [bool]$HasOverride) {
    $project = [IO.Path]::GetFullPath($Root)
    Assert-PathComponents $project
    if (-not [IO.Directory]::Exists($project)) { throw 'project root is not a directory' }
    $defaultsPath = Join-Path (Split-Path $PSScriptRoot -Parent) 'references/defaults.json'
    $defaults = Read-StrictJson $defaultsPath
    $modern = Join-Path $project '.rigsmith/config/ai-plans.json'
    $legacy = Join-Path $project '.ai-harness/config/ai-plans.json'
    Assert-PathComponents $modern
    Assert-PathComponents $legacy
    $configPath = if ([IO.File]::Exists($modern)) { $modern } else { $legacy }
    $config = if ([IO.File]::Exists($configPath)) { Read-StrictJson $configPath } else { [pscustomobject]@{} }
    if ($config -isnot [pscustomobject]) { throw 'invalid configuration' }
    $settings = @{}
    foreach ($property in $defaults.PSObject.Properties) { $settings[$property.Name] = $property.Value }
    foreach ($property in $config.PSObject.Properties) {
        if (@($settings.Keys) -cnotcontains $property.Name) { throw 'unknown configuration field' }
        $settings[$property.Name] = $property.Value
    }
    if (($settings.schema_version -isnot [int] -and $settings.schema_version -isnot [long]) -or $settings.schema_version -ne 1) { throw 'unsupported configuration schema' }
    if ($settings.plans_dir -isnot [string]) { throw 'invalid plans directory' }
    Assert-SafeRelative $settings.plans_dir
    if ($settings.default_format -cnotin @('human-readable', 'ai-friendly')) { throw 'invalid default format' }
    if ($settings.ai_friendly_marker -isnot [string] -or [string]::IsNullOrWhiteSpace($settings.ai_friendly_marker) -or
        $settings.ai_friendly_marker -match '[\r\n]') { throw 'invalid marker' }
    if ($settings.overarching_plan_basename -isnot [string]) { throw 'invalid master basename' }
    Assert-SafeRelative $settings.overarching_plan_basename $true
    if ($settings.overarching_plan_basename.Contains('.')) { throw 'invalid master basename' }
    foreach ($key in @('sequence_increment', 'max_stalled_attempts')) {
        if (($settings[$key] -isnot [int] -and $settings[$key] -isnot [long] -and $settings[$key] -isnot [System.Numerics.BigInteger]) -or $settings[$key] -lt 1) { throw "invalid $key" }
    }
    foreach ($key in @('track_progress', 'include_goal_summary')) {
        if ($settings[$key] -isnot [bool]) { throw "invalid $key" }
    }
    if ($settings.handoff_policy -cnotin @('when-needed', 'always') -or
        $settings.suspension_scope -cnotin @('plan', 'affected-branch')) { throw 'invalid policy' }
    if ($HasOverride) { Assert-SafeRelative $Override; $settings.plans_dir = $Override }
    $plans = [IO.Path]::GetFullPath((Join-Path $project $settings.plans_dir))
    Assert-PathComponents $plans
    if ([IO.File]::Exists($plans)) { throw 'plans root is not a directory' }
    $keys = [string[]]@($settings.Keys)
    [Array]::Sort($keys, [StringComparer]::Ordinal)
    $parts = New-Object 'System.Collections.Generic.List[string]'
    foreach ($key in $keys) {
        $value = $settings[$key]
        if ($value -is [string]) { $encoded = [RigsmithCanonicalJson]::Quote($value) }
        elseif ($value -is [bool]) { $encoded = $value.ToString().ToLowerInvariant() }
        else { $encoded = $value.ToString([Globalization.CultureInfo]::InvariantCulture) }
        $parts.Add(([RigsmithCanonicalJson]::Quote($key) + ':' + $encoded))
    }
    $bytes = [Text.Encoding]::UTF8.GetBytes(('{' + ($parts -join ',') + '}'))
    return @{ Project = $project; Plans = $plans; Settings = $settings; Fingerprint = (Get-Sha256 $bytes) }
}

function Get-PlanEntries([string]$Folder) {
    Assert-PathComponents $Folder
    if (-not [IO.Directory]::Exists($Folder)) { throw 'plan is not a directory' }
    $result = New-Object 'System.Collections.Generic.List[object]'
    $pending = New-Object 'System.Collections.Generic.Stack[object]'
    $rootIdentity = if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) { [RigsmithWindowsIdentity]::Read($Folder) } else { $null }
    $pending.Push(@{ Path = $Folder; Identity = $rootIdentity })
    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        $children = if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
            [RigsmithWindowsIdentity]::ScanDirectory($directory.Path, $directory.Identity)
        } else {
            foreach ($path in [IO.Directory]::EnumerateFileSystemEntries($directory.Path)) {
                $attributes = [IO.File]::GetAttributes($path)
                if (($attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw "link or reparse point: $path" }
                @{ Path = $path; Directory = (($attributes -band [IO.FileAttributes]::Directory) -ne 0);
                    Identity = $null; Length = 0; Ticks = 0 }
            }
        }
        foreach ($child in $children) {
            $path = $child.Path
            $relative = $path.Substring($Folder.Length).TrimStart([char[]]@('\', '/')).Replace('\', '/')
            Assert-SafeRelative $relative
            $result.Add(@{ Relative = $relative; Path = $path; Directory = $child.Directory; Identity = $child.Identity; Length = $child.Length; Ticks = $child.Ticks })
            if ($child.Directory) { $pending.Push(@{ Path = $path; Identity = $child.Identity }) }
        }
    }
    $paths = New-Object 'System.Collections.Generic.List[string]'
    foreach ($entry in $result) { $paths.Add($entry.Relative) }
    $paths.Sort((New-Object RigsmithUtf8Comparer))
    $byPath = New-Object 'System.Collections.Generic.Dictionary[string,object]' ([StringComparer]::Ordinal)
    foreach ($entry in $result) { $byPath.Add($entry.Relative, $entry) }
    foreach ($path in $paths) { Write-Output $byPath[$path] }
}

function Get-CheckedFile([string]$Path) {
    Assert-PathComponents $Path
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    if ($item.PSIsContainer) { throw 'expected a regular file' }
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        $identity = [RigsmithWindowsIdentity]::Read($Path)
        $bytes = [RigsmithWindowsIdentity]::ReadScanned($Path, $identity, $item.Length, $item.LastWriteTimeUtc.Ticks)
        return @{ Bytes = $bytes; Identity = $identity }
    }
    return @{ Bytes = [IO.File]::ReadAllBytes($Path); Identity = $null }
}

function Read-ScannedEntry($Entry) {
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        return ,([RigsmithWindowsIdentity]::ReadScanned($Entry.Path, $Entry.Identity, $Entry.Length, $Entry.Ticks))
    }
    return ,([IO.File]::ReadAllBytes($Entry.Path))
}

function Convert-Utf8Bytes([byte[]]$Bytes) {
    $encoding = New-Object System.Text.UTF8Encoding($false, $true)
    $text = $encoding.GetString($Bytes)
    if ($text.StartsWith([string][char]0xFEFF, [StringComparison]::Ordinal)) { $text = $text.Substring(1) }
    return $text
}

function Test-ForwarderBytes([byte[]]$Bytes) {
    $text = (Convert-Utf8Bytes $Bytes).Replace("`r`n", "`n")
    return [regex]::IsMatch($text, '(?s)\A<!-- rigsmith-plan-forwarder -->\n\s*\[[^]\n]+\]\(PLAN\.md\)\s*\z')
}

function Get-CompletionFingerprint([object[]]$Entries) {
    $hasPlan = @($Entries | Where-Object { $_.Relative -ceq 'PLAN.md' -and -not $_.Directory }).Count -gt 0
    $lines = New-Object System.Text.StringBuilder
    foreach ($entry in $Entries) {
        if ($entry.Directory -or [IO.Path]::GetExtension($entry.Relative).ToLowerInvariant() -cne '.md') { continue }
        $leaf = [IO.Path]::GetFileName($entry.Relative)
        if ($leaf.StartsWith('.rigsmith-tmp-') -or $leaf.StartsWith('.rigsmith-backup-')) { continue }
        $bytes = Read-ScannedEntry $entry
        if ($entry.Relative -ceq 'README.md' -and $hasPlan -and (Test-ForwarderBytes $bytes)) { continue }
        $path64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($entry.Relative))
        $hash = Get-Sha256 $bytes
        [void]$lines.Append($path64).Append(' ').Append($hash).Append("`n")
    }
    return Get-Sha256 ([Text.Encoding]::UTF8.GetBytes($lines.ToString()))
}

$lifecycleValues = [string[]]@('pending', 'in_progress', 'suspended', 'complete', 'unknown')

function Assert-LifecycleStatus($Value, [string]$Id, [string]$Field) {
    if ($Value -isnot [string] -or [Array]::IndexOf($lifecycleValues, $Value) -lt 0) {
        throw "$Id/plan.json $Field must be one of: $($lifecycleValues -join ', ')"
    }
}

function Read-Manifest([string]$Folder, [object[]]$Entries) {
    $entry = @($Entries | Where-Object { $_.Relative -ceq 'plan.json' })
    if ($entry.Count -ne 1 -or $entry[0].Directory) { throw 'manifest is not a regular file' }
    $bytes = Read-ScannedEntry $entry[0]
    $id = [IO.Path]::GetFileName($Folder)
    try { $data = Convert-StrictJsonText (Convert-Utf8Bytes $bytes) }
    catch {
        if ($_.Exception.GetBaseException().Message -ceq 'duplicate JSON field: status') {
            throw "$id/plan.json duplicate JSON field: status. Use one of: $($lifecycleValues -join ', ')"
        }
        throw
    }
    if ($data -is [pscustomobject]) {
        if ([Array]::IndexOf([string[]]@($data.PSObject.Properties | ForEach-Object { $_.Name }), 'status') -lt 0) {
            Assert-LifecycleStatus $null $id 'status'
        }
        Assert-LifecycleStatus $data.status $id 'status'
    }
    $fields = @('schema_version', 'id', 'created', 'status', 'overarching_plan', 'completion_fingerprint')
    if ($data -isnot [pscustomobject] -or @($data.PSObject.Properties).Count -ne $fields.Count) { throw 'manifest fields do not match version 1' }
    foreach ($property in $data.PSObject.Properties) {
        if ($fields -cnotcontains $property.Name) { throw 'unknown manifest field' }
    }
    if (($data.schema_version -isnot [int] -and $data.schema_version -isnot [long]) -or $data.schema_version -ne 1) { throw 'unsupported manifest schema' }
    if ($data.id -isnot [string] -or $data.id -cne $id) { throw 'manifest ID does not match directory' }
    $created = Get-PlanDate $id
    if ($data.created -isnot [string] -or $data.created -cne $created.ToString('yyyy-MM-dd')) { throw 'manifest creation date does not match ID' }
    if ($data.overarching_plan -isnot [string]) { throw 'invalid master filename' }
    Assert-SafeRelative $data.overarching_plan $true
    if (-not $data.overarching_plan.EndsWith('.md', [StringComparison]::Ordinal)) { throw 'master must be Markdown' }
    $masterEntry = @($Entries | Where-Object { $_.Relative -ceq $data.overarching_plan })
    if ($masterEntry.Count -ne 1 -or $masterEntry[0].Directory) { throw 'manifest master is missing or invalid' }
    if ($data.overarching_plan -ceq 'README.md' -and (Test-ForwarderBytes (Read-ScannedEntry $masterEntry[0]))) { throw 'manifest master is missing or invalid' }
    if ($data.status -ceq 'complete') {
        if ($data.completion_fingerprint -isnot [string] -or $data.completion_fingerprint -cnotmatch '^[0-9a-f]{64}\z') { throw 'complete manifest needs a fingerprint' }
    } elseif ($null -ne $data.completion_fingerprint) { throw 'non-complete manifest must not have a fingerprint' }
    $stale = $false
    if ($data.status -ceq 'complete') { $stale = $data.completion_fingerprint -cne (Get-CompletionFingerprint $Entries) }
    return @{ Data = $data; Fingerprint = (Get-Sha256 $bytes); Stale = $stale }
}

function Get-LegacyRecord([string]$Folder, [object[]]$Entries) {
    $names = @($Entries | Where-Object { -not $_.Directory -and -not $_.Relative.Contains('/') } | ForEach-Object { $_.Relative })
    $markdown = New-Object 'System.Collections.Generic.Dictionary[string,string]' ([StringComparer]::Ordinal)
    foreach ($entry in $Entries) {
        if (-not $entry.Directory -and [IO.Path]::GetExtension($entry.Relative).ToLowerInvariant() -ceq '.md') {
            $markdown.Add($entry.Relative, (Convert-Utf8Bytes (Read-ScannedEntry $entry)))
        }
    }
    $masters = New-Object 'System.Collections.Generic.List[string]'
    foreach ($name in @('PLAN.md', 'README.md')) {
        if ($names -ccontains $name -and ($name -cne 'README.md' -or -not (Test-ForwarderBytes ([Text.Encoding]::UTF8.GetBytes($markdown[$name]))))) { $masters.Add($name) }
    }
    $linked = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::Ordinal)
    foreach ($entry in $Entries) {
        if ($entry.Directory -or [IO.Path]::GetExtension($entry.Relative).ToLowerInvariant() -cne '.md') { continue }
        $inFence = $false
        foreach ($line in ($markdown[$entry.Relative] -split '\r?\n')) {
            if ($line -match '^(?: {4}| {0,3}\t)') { continue }
            if ($line -match '^\s*(\x60{3}|~~~)') { $inFence = -not $inFence; continue }
            if ($inFence -or $line.TrimStart().StartsWith('>')) { continue }
            if ($line -notmatch '^\s*(?:Overarching plan|Plan):\s*\[[^]]+\]\(([^)\s]+)\)') { continue }
            $target = $Matches[1].Split('#')[0]
            if (-not $target -or $target.Contains(':') -or $target.Contains('\') -or $target.StartsWith('/')) { continue }
            $resolved = [IO.Path]::GetFullPath((Join-Path (Split-Path $entry.Path -Parent) $target))
            $parent = [IO.Path]::GetDirectoryName($resolved)
            $leaf = [IO.Path]::GetFileName($resolved)
            if ($parent -ceq $Folder -and $names -ccontains $leaf -and $leaf -cnotin @('PLAN.md', 'README.md') -and $leaf.EndsWith('.md')) {
                [void]$linked.Add($leaf)
            }
        }
    }
    foreach ($name in $linked) {
        $contents = $markdown[$name]
        if ($contents -match '(?im)^\s*(?:#{1,2}\s+)?Objectives\b' -and
            $contents -match '(?im)^\s*(?:#{1,2}\s+)?(?:Authorized\s+)?Scope\b') { $masters.Add($name) }
    }
    if ($masters.Count -ne 1) { throw 'ambiguous or unrecognized legacy master' }
    $id = [IO.Path]::GetFileName($Folder)
    $created = (Get-PlanDate $id).ToString('yyyy-MM-dd')
    $text = $markdown[$masters[0]]
    $statuses = New-Object 'System.Collections.Generic.List[object]'
    $fence = $null
    $number = 0
    foreach ($line in ($text -split "`r?`n")) {
        $number++
        if ($line -match '^(?: {4}| {0,3}\t)') { continue }
        if ($line -match '^[ \t]{0,3}(\x60{3,}|~{3,})') {
            $marker = $Matches[1]
            if ($null -eq $fence -or ($marker[0] -ceq $fence[0] -and $marker.Length -ge $fence.Length)) {
                $fence = if ($null -eq $fence) { $marker } else { $null }
                continue
            }
        }
        if ($null -ne $fence -or $line.TrimStart().StartsWith('>')) { continue }
        if ($line -match '^[ \t]*##\s') { break }
        if ($line -match '^\s*Status:\s*(pending|in[ _-]progress|suspended|complete|completed)\s*$') {
            $value = $Matches[1].ToLowerInvariant().Replace('-', '_').Replace(' ', '_')
            if ($value -eq 'completed') { $value = 'complete' }
            $statuses.Add(@{ Status = $value; Line = $number })
        } elseif ($line -match '^\s*(?:Status|Verification):\s*Complete (?:as of (?<DateA>\d{4}-\d{2}-\d{2})|\(owner-confirmed on (?<DateB>\d{4}-\d{2}-\d{2})\))(?=\s|[.,:;]|$)') {
            $completionText = if ($Matches['DateA']) { $Matches['DateA'] } else { $Matches['DateB'] }
            $completionMatch = [regex]::Match($line, '^\s*(?:Status|Verification):\s*Complete (?:as of \d{4}-\d{2}-\d{2}|\(owner-confirmed on \d{4}-\d{2}-\d{2}\))(?=\s|[.,:;]|$)', [Text.RegularExpressions.RegexOptions]::IgnoreCase)
            $conflicting = $line.Substring($completionMatch.Length) -match '\b(?:not\s+(?:yet\s+)?complet(?:e|ed)|incomplete|unfinished|pending|suspended|reopen(?:ed)?|in[ _-]progress)\b'
            $completionDate = [datetime]::MinValue
            $validDate = [datetime]::TryParseExact($completionText, 'yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture,
                [Globalization.DateTimeStyles]::None, [ref]$completionDate)
            $value = if ($validDate -and $completionDate.Date -le [datetime]::Today -and -not $conflicting) { 'complete' } else { 'unknown' }
            $statuses.Add(@{ Status = $value; Line = $number })
        } elseif ($line -match '^\s*Status\s*:') {
            $statuses.Add(@{ Status = 'unknown'; Line = $number })
        }
        if ($line -match '^\s*Created:\s*(\d{4}-\d{2}-\d{2})\.?\s*$') {
            if ($Matches[1] -cne $created) { throw 'legacy creation date conflicts with ID' }
        } elseif ($line -match '^\s*Created\s*:') {
            throw 'invalid legacy creation date'
        }
    }
    $status = 'unknown'
    $evidence = 'missing or ambiguous top-level status'
    if ($statuses.Count -eq 1) { $status = $statuses[0].Status; $evidence = 'line ' + $statuses[0].Line }
    return [ordered]@{ schema_version = 1; id = $id; created = $created; status = $status;
        overarching_plan = $masters[0]; completion_fingerprint = $null; status_evidence = $evidence }
}

function Assert-PlanInventory([string]$Folder, [object[]]$Expected) {
    $current = @(Get-PlanEntries $Folder)
    if ($current.Count -ne $Expected.Count) { throw 'scanned plan inventory changed' }
    for ($index = 0; $index -lt $current.Count; $index++) {
        $entry = $current[$index]
        $original = $Expected[$index]
        if ($entry.Relative -cne $original.Relative -or $entry.Directory -ne $original.Directory -or
            $entry.Identity -cne $original.Identity -or $entry.Length -ne $original.Length -or $entry.Ticks -ne $original.Ticks) {
            throw 'scanned plan inventory changed'
        }
    }
}

function Inspect-Plan([string]$Folder, [object[]]$Entries = $null) {
    $id = [IO.Path]::GetFileName($Folder)
    [void](Get-PlanDate $id)
    if ($null -eq $Entries) { $entries = @(Get-PlanEntries $Folder) }
    $manifestPath = Join-Path $Folder 'plan.json'
    $fingerprint = $null
    $stale = $false
    if (@($entries | Where-Object { $_.Relative -ceq 'plan.json' }).Count -gt 0) {
        $record = Read-Manifest $Folder $entries
        $manifest = $record.Data
        $fingerprint = $record.Fingerprint
        $stale = $record.Stale
        $source = 'manifest'
    } else {
        $manifest = Get-LegacyRecord $Folder $entries
        $source = 'legacy'
    }
    Assert-PlanInventory $Folder $entries
    return [ordered]@{ id = $id; metadata_source = $source; manifest = $manifest;
        manifest_fingerprint = $fingerprint; stale_completion = $stale;
        migration_needed = ($source -eq 'legacy' -or $manifest.overarching_plan -ceq 'README.md') }
}

function Get-TreeSummary([string]$Folder, [object[]]$Entries = $null) {
    $rootIdentity = [RigsmithWindowsIdentity]::Read($Folder)
    if ($null -eq $Entries) { $entries = @(Get-PlanEntries $Folder) }
    $contents = New-Object 'System.Collections.Generic.List[object]'
    $lines = New-Object System.Text.StringBuilder
    foreach ($entry in $entries) {
        $kind = if ($entry.Directory) { 'directory' } else { 'file' }
        $contents.Add([ordered]@{ path = $entry.Relative; type = $kind })
        $info = Get-Item -LiteralPath $entry.Path -Force
        $identity = [RigsmithWindowsIdentity]::Read($entry.Path)
        if ($identity -cne $entry.Identity -or $info.LastWriteTimeUtc.Ticks -ne $entry.Ticks -or
            (-not $entry.Directory -and $info.Length -ne $entry.Length)) { throw 'scanned entry changed' }
        $length = if ($entry.Directory) { 0 } else { $info.Length }
        $digest = if ($entry.Directory) { '-' } else {
            Get-Sha256 ([RigsmithWindowsIdentity]::ReadScanned($entry.Path, $identity, $length, $info.LastWriteTimeUtc.Ticks))
        }
        $path64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($entry.Relative))
        [void]$lines.Append($path64).Append(' ').Append($kind).Append(' ').Append($identity).Append(' ')
        [void]$lines.Append($length).Append(' ').Append($info.LastWriteTimeUtc.Ticks).Append(' ').Append($digest).Append([char]10)
    }
    Assert-PlanInventory $Folder $entries
    if ([RigsmithWindowsIdentity]::Read($Folder) -cne $rootIdentity) { throw 'scanned plan directory changed' }
    return @{ Contents = @($contents.ToArray()); Fingerprint = (Get-Sha256 ([Text.Encoding]::UTF8.GetBytes($lines.ToString())));
        Identity = $rootIdentity }
}

function Get-CleanupPreview($Scope, [string]$SelectionMode, $Threshold, [string[]]$Excluded) {
    if ($SelectionMode -ceq 'age') {
        if ($null -eq $Threshold -or $Threshold -lt 0) { throw 'age mode requires nonnegative days' }
    } elseif ($SelectionMode -ceq 'completed') {
        if ($null -ne $Threshold) { throw 'completed mode does not accept days' }
    } else { throw 'cleanup mode is required' }
    $exclusions = New-Object 'System.Collections.Generic.List[string]'
    foreach ($id in $Excluded) {
        [void](Get-PlanDate $id)
        if ($exclusions.Contains($id)) { throw 'duplicate exclusion' }
        $exclusions.Add($id)
    }
    $exclusions.Sort([StringComparer]::Ordinal)
    $candidates = New-Object 'System.Collections.Generic.List[object]'
    $skipped = New-Object 'System.Collections.Generic.List[object]'
    $rootIdentity = $null
    if ([IO.Directory]::Exists($Scope.Plans)) {
        if (@((Get-DirectoryEntries $Scope.Plans) | Where-Object {
            [IO.Path]::GetFileName($_).StartsWith('.rigsmith-cleanup-recovery-', [StringComparison]::Ordinal)
        }).Count -gt 0) { throw 'unresolved cleanup recovery requires review' }
        $rootIdentity = [RigsmithWindowsIdentity]::Read($Scope.Plans)
        $names = New-Object 'System.Collections.Generic.List[string]'
        foreach ($path in (Get-DirectoryEntries $Scope.Plans)) {
            $name = [IO.Path]::GetFileName($path)
            if ($name -cmatch '^[0-9]{8}-[a-z0-9]+(?:-[a-z0-9]+)*-[a-z0-9]+$') { $names.Add($name) }
        }
        $names.Sort((New-Object RigsmithUtf8Comparer))
        foreach ($name in $names) {
            $folder = Join-Path $Scope.Plans $name
            if ($exclusions.Contains($name)) {
                $skipped.Add([ordered]@{ id = $name; path = $name; reason = 'protected'; detail = 'excluded by caller' })
                continue
            }
            try {
                Assert-PathComponents $folder
                if (-not [IO.Directory]::Exists($folder)) { throw 'plan is not a directory' }
                if ((Test-DirectoryEntry $folder '.rigsmith-plan.lock') -or
                    (Test-DirectoryEntry $Scope.Plans ('.rigsmith-plan-lock-' + $name))) {
                    $skipped.Add([ordered]@{ id = $name; path = $name; reason = 'locked'; detail = 'plan lock or recovery state exists' })
                    continue
                }
                if (@((Get-DirectoryEntries $Scope.Plans) | Where-Object {
                    [IO.Path]::GetFileName($_).StartsWith(('.rigsmith-migration-recovery-' + $name + '-'), [StringComparison]::Ordinal)
                }).Count -gt 0) {
                    $skipped.Add([ordered]@{ id = $name; path = $name; reason = 'recovery_required'; detail = 'unresolved migration recovery' })
                    continue
                }
                if (@((Get-DirectoryEntries $folder) | Where-Object {
                    [IO.Path]::GetFileName($_) -cmatch '^\.rigsmith-(?:tmp|backup|recovery)-'
                }).Count -gt 0) {
                    $skipped.Add([ordered]@{ id = $name; path = $name; reason = 'recovery_required'; detail = 'unresolved plan recovery files' })
                    continue
                }
                $entries = @(Get-PlanEntries $folder)
                $record = Inspect-Plan $folder $entries
                $manifest = $record.manifest
                $age = ([datetime]::Today - (Get-PlanDate $name)).Days
                $status = $manifest.status
                if ($SelectionMode -ceq 'completed' -and ($status -cne 'complete' -or $record.stale_completion)) {
                    $reason = if ($record.stale_completion) { 'stale_completion' } elseif ($status -ceq 'unknown') { 'unknown_status' } else { 'incomplete' }
                    $skipped.Add([ordered]@{ id = $name; path = $name; reason = $reason; detail = $status })
                    continue
                }
                if ($SelectionMode -ceq 'age' -and [System.Numerics.BigInteger]$age -lt $Threshold) {
                    $skipped.Add([ordered]@{ id = $name; path = $name; reason = 'below_threshold'; detail = [string]$age })
                    continue
                }
                $tree = Get-TreeSummary $folder $entries
                $warnings = New-Object 'System.Collections.Generic.List[string]'
                if ($status -cne 'complete') { $warnings.Add('unfinished_or_unknown') }
                if ($record.stale_completion) { $warnings.Add('stale_completion') }
                $reason = if ($SelectionMode -ceq 'completed') { 'status_complete' } else { 'age_threshold_met' }
                $candidates.Add([ordered]@{ id = $name; path = $name; metadata_source = $record.metadata_source;
                    overarching_plan = $manifest.overarching_plan; created = $manifest.created; status = $status;
                    age_days = $age; reason = $reason; warnings = @($warnings.ToArray()); contents = @($tree.Contents);
                    tree_fingerprint = $tree.Fingerprint; identity = $tree.Identity })
            } catch {
                $reason = 'invalid_plan'
                if ($_.Exception.Message -match 'link or reparse|unsafe or unavailable|hard-linked') { $reason = 'unsafe_path' }
                elseif ($_.Exception.Message -match 'ambiguous or unrecognized') { $reason = 'ambiguous_master' }
                elseif ([IO.File]::Exists((Join-Path $folder 'plan.json'))) { $reason = 'invalid_manifest' }
                $skipped.Add([ordered]@{ id = $name; path = $name; reason = $reason; detail = $_.Exception.Message })
            }
        }
    }
    return [ordered]@{ schema_version = 1; operation = 'cleanup'; project_root = $Scope.Project.Replace('\', '/');
        plans_root = $Scope.Plans.Replace('\', '/'); config_fingerprint = $Scope.Fingerprint; root_identity = $rootIdentity;
        mode = $SelectionMode; days = $Threshold; evaluated_on = [datetime]::Today.ToString('yyyy-MM-dd');
        exclude_plan_ids = @($exclusions.ToArray()); candidates = @($candidates.ToArray()); skipped = @($skipped.ToArray());
        totals = @{ candidates = $candidates.Count; skipped = $skipped.Count } }
}

function Get-MigrationPreview($Scope, [string]$Id) {
    [void](Get-PlanDate $Id)
    $folder = Join-Path $Scope.Plans $Id
    Assert-PathComponents $folder
    if (-not [IO.Directory]::Exists($folder)) { throw 'plan is not a directory' }
    if ((Test-DirectoryEntry $folder '.rigsmith-plan.lock') -or
        (Test-DirectoryEntry $Scope.Plans ('.rigsmith-plan-lock-' + $Id))) { throw 'plan lock or recovery state exists' }
    if (@((Get-DirectoryEntries $Scope.Plans) | Where-Object {
        [IO.Path]::GetFileName($_).StartsWith(('.rigsmith-migration-recovery-' + $Id + '-'), [StringComparison]::Ordinal)
    }).Count -gt 0) { throw 'unresolved migration recovery requires review' }
    if ([IO.Directory]::Exists($folder) -and @((Get-DirectoryEntries $folder) | Where-Object {
        [IO.Path]::GetFileName($_) -cmatch '^\.rigsmith-(?:tmp|backup|recovery)-'
    }).Count -gt 0) { throw 'unresolved plan recovery files require review' }
    $entries = @(Get-PlanEntries $folder)
    $record = Inspect-Plan $folder $entries
    $source = $record.manifest
    $master = $source.overarching_plan
    $candidates = New-Object 'System.Collections.Generic.List[object]'
    $skipped = New-Object 'System.Collections.Generic.List[object]'
    if (-not $record.migration_needed) {
        $skipped.Add([ordered]@{ id = $Id; path = $Id; reason = 'already_modern'; detail = 'manifest and master are current' })
    } elseif ($master -ceq 'README.md' -and @((Get-DirectoryEntries $folder) | Where-Object { [IO.Path]::GetFileName($_) -ieq 'PLAN.md' }).Count -gt 0) {
        $skipped.Add([ordered]@{ id = $Id; path = $Id; reason = 'target_collision'; detail = 'PLAN.md already exists' })
    } else {
        $target = if ($master -ceq 'README.md') { 'PLAN.md' } else { $master }
        $tree = Get-TreeSummary $folder $entries
        $markdown = New-Object 'System.Collections.Generic.Dictionary[string,byte[]]' ([StringComparer]::Ordinal)
        $actions = New-Object 'System.Collections.Generic.List[object]'
        $changed = New-Object 'System.Collections.Generic.List[string]'
        $linkRewrites = New-Object 'System.Collections.Generic.List[object]'
        $conflicts = New-Object 'System.Collections.Generic.List[object]'
        $encoding = New-Object System.Text.UTF8Encoding($false, $true)
        foreach ($entry in $entries) {
            if ($entry.Directory -or [IO.Path]::GetExtension($entry.Relative).ToLowerInvariant() -cne '.md') { continue }
            $original = Read-ScannedEntry $entry
            $decoded = $encoding.GetString($original)
            if ($target -cne $master) {
                $rewriteResult = [RigsmithMarkdown]::Rewrite($decoded, $entry.Relative, $master, $target)
                $rewritten = $rewriteResult.Text
                foreach ($change in $rewriteResult.Changes) {
                    $linkRewrites.Add([ordered]@{ path = $change[0]; before = $change[1]; after = $change[2] })
                }
            } else { $rewritten = $decoded }
            if ($target -cne $master -and [RigsmithMarkdown]::HasUnsupported($rewritten, $entry.Relative, $master, $target)) {
                $conflicts.Add([ordered]@{ path = $entry.Relative; reason = 'unsupported_master_link' })
            }
            if ($rewritten -cne $decoded) { $changed.Add($entry.Relative) }
            if ($entry.Relative -ceq $master -and ($target -cne $master -or $record.metadata_source -eq 'legacy')) {
                $rewritten = [RigsmithMarkdown]::RelabelStatus($rewritten)
            }
            $destination = if ($entry.Relative -ceq $master) { $target } else { $entry.Relative }
            $markdown.Add($destination, $encoding.GetBytes($rewritten))
            if ($destination -cne $entry.Relative) {
                $actions.Add([ordered]@{ action = 'move'; source = $entry.Relative; path = $destination })
            } elseif ($rewritten -cne $decoded) {
                $actions.Add([ordered]@{ action = 'update'; path = $entry.Relative })
            }
        }
        Assert-PlanInventory $folder $entries
        if ($target -cne $master) { $actions.Add([ordered]@{ action = 'create'; path = 'README.md'; purpose = 'forwarder' }) }
        $action = if ($record.metadata_source -eq 'manifest') { 'update' } else { 'create' }
        $actions.Add([ordered]@{ action = $action; path = 'plan.json' })
        $fingerprint = $null
        if ($source.status -ceq 'complete') {
            $paths = New-Object 'System.Collections.Generic.List[string]'
            foreach ($name in $markdown.Keys) { $paths.Add($name) }
            $paths.Sort((New-Object RigsmithUtf8Comparer))
            $lines = New-Object Text.StringBuilder
            foreach ($name in $paths) {
                $leaf = [IO.Path]::GetFileName($name)
                if ($leaf.StartsWith('.rigsmith-tmp-') -or $leaf.StartsWith('.rigsmith-backup-')) { continue }
                if ($name -ceq 'README.md' -and $target -ceq 'PLAN.md' -and (Test-ForwarderBytes $markdown[$name])) { continue }
                $path64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($name))
                [void]$lines.Append($path64).Append(' ').Append((Get-Sha256 $markdown[$name])).Append([char]10)
            }
            $fingerprint = Get-Sha256 ([Text.Encoding]::UTF8.GetBytes($lines.ToString()))
        }
        $proposed = [ordered]@{ schema_version = 1; id = $Id; created = $source.created; status = $source.status;
            overarching_plan = $target; completion_fingerprint = $fingerprint }
        $warnings = New-Object 'System.Collections.Generic.List[string]'
        if ($target -cne $master) { $warnings.Add('external_anchor_links_require_review'); $warnings.Add('complex_markdown_links_require_review') }
        if ($record.stale_completion) { $warnings.Add('stale_completion_requires_evidence_review') }
        $forwarder = if ($target -cne $master) { 'README.md' } else { $null }
        $candidates.Add([ordered]@{ id = $Id; path = $Id; metadata_source = $record.metadata_source; overarching_plan = $master;
            created = $source.created; status = $source.status; contents = @($tree.Contents); tree_fingerprint = $tree.Fingerprint;
            identity = $tree.Identity; proposed_manifest = $proposed; target_master = $target; forwarder = $forwarder;
            actions = @($actions.ToArray()); affected_link_paths = @($changed.ToArray());
            link_rewrites = @($linkRewrites.ToArray()); conflicts = @($conflicts.ToArray()); warnings = @($warnings.ToArray()) })
    }
    return [ordered]@{ schema_version = 1; operation = 'migrate'; project_root = $Scope.Project.Replace('\', '/');
        plans_root = $Scope.Plans.Replace('\', '/'); config_fingerprint = $Scope.Fingerprint;
        root_identity = [RigsmithWindowsIdentity]::Read($Scope.Plans); evaluated_on = [datetime]::Today.ToString('yyyy-MM-dd');
        candidates = @($candidates.ToArray()); skipped = @($skipped.ToArray());
        totals = @{ candidates = $candidates.Count; skipped = $skipped.Count } }
}

function Get-MigrationPreviews($Scope, [string[]]$PlanIds) {
    $ids = New-Object 'System.Collections.Generic.List[string]'
    foreach ($id in $PlanIds) {
        [void](Get-PlanDate $id)
        if ($ids.Contains($id)) { throw 'duplicate migration plan ID' }
        $ids.Add($id)
    }
    if ($ids.Count -eq 0) { throw 'one or more plan IDs are required' }
    $ids.Sort((New-Object RigsmithUtf8Comparer))
    $candidates = New-Object 'System.Collections.Generic.List[object]'
    $skipped = New-Object 'System.Collections.Generic.List[object]'
    $base = $null
    foreach ($id in $ids) {
        $preview = Get-MigrationPreview $Scope $id
        if ($null -eq $base) { $base = $preview }
        else {
            foreach ($key in @('schema_version', 'operation', 'project_root', 'plans_root', 'config_fingerprint', 'root_identity', 'evaluated_on')) {
                if ($preview[$key] -cne $base[$key]) { throw 'migration scope changed during preview' }
            }
        }
        foreach ($candidate in $preview.candidates) { $candidates.Add($candidate) }
        foreach ($item in $preview.skipped) { $skipped.Add($item) }
    }
    $base.candidates = @($candidates.ToArray())
    $base.skipped = @($skipped.ToArray())
    $base.totals = @{ candidates = $candidates.Count; skipped = $skipped.Count }
    return $base
}

function Get-MigrationReviewForId($Reviewed, [string]$Id) {
    $candidates = @($Reviewed.candidates | Where-Object { $_.id -ceq $Id })
    $skipped = @($Reviewed.skipped | Where-Object { $_.id -ceq $Id })
    return [ordered]@{ schema_version = $Reviewed.schema_version; operation = $Reviewed.operation;
        project_root = $Reviewed.project_root; plans_root = $Reviewed.plans_root;
        config_fingerprint = $Reviewed.config_fingerprint; root_identity = $Reviewed.root_identity;
        evaluated_on = $Reviewed.evaluated_on; candidates = $candidates; skipped = $skipped;
        totals = @{ candidates = $candidates.Count; skipped = $skipped.Count } }
}

function Invoke-MigrationApply($Scope, [string]$Root, [string]$Override, [bool]$HasOverride,
        [string]$ReviewPath, [string]$Id, [string]$ExpectedPreviewHash) {
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) { throw 'guarded migration is unavailable on this platform' }
    [void](Get-PlanDate $Id)
    if (-not $ReviewPath) { throw 'a reviewed preview is required' }
    $previewPath = [IO.Path]::GetFullPath($ReviewPath)
    Assert-PathComponents $previewPath
    if (-not [IO.File]::Exists($previewPath)) { throw 'preview is not a regular file' }
    $folder = Join-Path $Scope.Plans $Id
    $targetPrefix = [IO.Path]::GetFullPath($folder).TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    if ($previewPath.StartsWith($targetPrefix, [StringComparison]::OrdinalIgnoreCase)) { throw 'preview must be outside the selected plan directory' }
    $checkedPreview = Get-CheckedFile $previewPath
    $previewBytes = $checkedPreview.Bytes
    $previewHash = Get-Sha256 $previewBytes
    if ($ExpectedPreviewHash -and $previewHash -cne $ExpectedPreviewHash) { throw 'reviewed preview changed' }
    $previewIdentity = $checkedPreview.Identity
    $encoding = New-Object Text.UTF8Encoding($false, $true)
    $text = $encoding.GetString($previewBytes)
    if ($text.StartsWith([string][char]0xFEFF, [StringComparison]::Ordinal)) { $text = $text.Substring(1) }
    $reviewed = Convert-StrictJsonText $text
    if ($ExpectedPreviewHash) { $reviewed = Get-MigrationReviewForId $reviewed $Id }
    $fresh = Get-MigrationPreview $Scope $Id
    if ((Get-CanonicalJson $reviewed) -cne (Get-CanonicalJson $fresh)) { throw 'migration preview is stale or does not match the current scope' }
    if ($fresh.candidates.Count -eq 0 -and $fresh.skipped.Count -eq 1 -and $fresh.skipped[0].reason -ceq 'already_modern') {
        return @{ Code = 0; Report = [ordered]@{ schema_version = 1; operation = 'migrate'; approved_ids = @($Id);
            results = @([ordered]@{ id = $Id; status = 'skipped'; reason = 'already_modern'; detail = 'plan is already modern'; affected_paths = @() });
            totals = @{ skipped = 1 } } }
    }
    if ($fresh.candidates.Count -ne 1 -or $fresh.candidates[0].id -cne $Id) { throw 'approved ID is not a reviewed migration candidate' }
    $candidate = $fresh.candidates[0]
    if ($candidate.conflicts.Count -gt 0) { throw 'unsupported master links require review before migration' }
    if ($candidate.warnings -ccontains 'stale_completion_requires_evidence_review') { throw 'stale completion requires evidence review before migration' }
    $journalName = '.rigsmith-migration-recovery-' + $Id + '-' + [guid]::NewGuid().ToString('N') + '.json'
    $session = $null
    try {
        $session = New-Object RigsmithWindowsCleanup($Scope.Plans, $fresh.root_identity, [string[]]@($Id),
            $previewPath, $previewIdentity, $previewHash)
        [string[]]$paths = @($candidate.contents | ForEach-Object { $_.path })
        [string[]]$types = @($candidate.contents | ForEach-Object { $_.type })
        $session.Prepare($Id, $candidate.identity, $candidate.tree_fingerprint, $candidate.overarching_plan, $paths, $types)
        $raw = New-Object 'System.Collections.Generic.Dictionary[string,byte[]]' ([StringComparer]::Ordinal)
        foreach ($entry in $candidate.contents) {
            if ($entry.type -ceq 'file') { $raw.Add($entry.path, $session.ReadOriginal($Id, $entry.path)) }
        }
        $markdown = New-Object 'System.Collections.Generic.Dictionary[string,byte[]]' ([StringComparer]::Ordinal)
        $actions = New-Object 'System.Collections.Generic.List[object]'
        $changed = New-Object 'System.Collections.Generic.List[string]'
        $rewrites = New-Object 'System.Collections.Generic.List[object]'
        $conflicts = New-Object 'System.Collections.Generic.List[object]'
        $master = $candidate.overarching_plan
        $target = $candidate.target_master
        foreach ($entry in $candidate.contents) {
            if ($entry.type -cne 'file' -or [IO.Path]::GetExtension($entry.path).ToLowerInvariant() -cne '.md') { continue }
            $decoded = $encoding.GetString($raw[$entry.path])
            if ($target -cne $master) {
                $rewrite = [RigsmithMarkdown]::Rewrite($decoded, $entry.path, $master, $target)
                $rewritten = $rewrite.Text
                foreach ($change in $rewrite.Changes) { $rewrites.Add([ordered]@{ path = $change[0]; before = $change[1]; after = $change[2] }) }
            } else { $rewritten = $decoded }
            if ($target -cne $master -and [RigsmithMarkdown]::HasUnsupported($rewritten, $entry.path, $master, $target)) {
                $conflicts.Add([ordered]@{ path = $entry.path; reason = 'unsupported_master_link' })
            }
            if ($rewritten -cne $decoded) { $changed.Add($entry.path) }
            if ($entry.path -ceq $master -and ($target -cne $master -or $candidate.metadata_source -ceq 'legacy')) {
                $rewritten = [RigsmithMarkdown]::RelabelStatus($rewritten)
            }
            $destination = if ($entry.path -ceq $master) { $target } else { $entry.path }
            $markdown.Add($destination, $encoding.GetBytes($rewritten))
            if ($destination -cne $entry.path) { $actions.Add([ordered]@{ action = 'move'; source = $entry.path; path = $destination }) }
            elseif ($rewritten -cne $decoded) { $actions.Add([ordered]@{ action = 'update'; path = $entry.path }) }
        }
        if ($target -cne $master) { $actions.Add([ordered]@{ action = 'create'; path = 'README.md'; purpose = 'forwarder' }) }
        $action = if ($candidate.metadata_source -ceq 'manifest') { 'update' } else { 'create' }
        $actions.Add([ordered]@{ action = $action; path = 'plan.json' })
        if ((Get-CanonicalJson @($actions.ToArray())) -cne (Get-CanonicalJson $candidate.actions) -or
            (Get-CanonicalJson @($changed.ToArray())) -cne (Get-CanonicalJson $candidate.affected_link_paths) -or
            (Get-CanonicalJson @($rewrites.ToArray())) -cne (Get-CanonicalJson $candidate.link_rewrites) -or $conflicts.Count -gt 0) {
            throw (New-Object InvalidOperationException('migration transformation changed since review'))
        }
        if ($candidate.status -ceq 'complete') {
            $names = New-Object 'System.Collections.Generic.List[string]'
            foreach ($name in $markdown.Keys) { $names.Add($name) }
            $names.Sort((New-Object RigsmithUtf8Comparer))
            $lines = New-Object Text.StringBuilder
            foreach ($name in $names) {
                $leaf = [IO.Path]::GetFileName($name)
                if ($leaf.StartsWith('.rigsmith-tmp-') -or $leaf.StartsWith('.rigsmith-backup-')) { continue }
                if ($name -ceq 'README.md' -and $target -ceq 'PLAN.md') {
                    $forwarderText = $encoding.GetString($markdown[$name]).Replace("`r`n", "`n")
                    if ($forwarderText.StartsWith([string][char]0xFEFF, [StringComparison]::Ordinal)) { $forwarderText = $forwarderText.Substring(1) }
                    if ([regex]::IsMatch($forwarderText, '(?s)\A<!-- rigsmith-plan-forwarder -->\n\s*\[[^]\n]+\]\(PLAN\.md\)\s*\z')) { continue }
                }
                $path64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($name))
                [void]$lines.Append($path64).Append(' ').Append((Get-Sha256 $markdown[$name])).Append([char]10)
            }
            if ((Get-Sha256 ([Text.Encoding]::UTF8.GetBytes($lines.ToString()))) -cne $candidate.proposed_manifest.completion_fingerprint) {
                throw (New-Object InvalidOperationException('migration fingerprint changed since review'))
            }
        }
        $outputs = New-Object 'System.Collections.Generic.Dictionary[string,byte[]]' ([StringComparer]::Ordinal)
        foreach ($name in $markdown.Keys) {
            if (-not $raw.ContainsKey($name) -or (Get-Sha256 $raw[$name]) -cne (Get-Sha256 $markdown[$name])) { $outputs.Add($name, $markdown[$name]) }
        }
        if ($candidate.forwarder) { $outputs['README.md'] = $encoding.GetBytes("<!-- rigsmith-plan-forwarder -->`n`n[Plan](PLAN.md)`n") }
        $outputs['plan.json'] = $encoding.GetBytes((($candidate.proposed_manifest | ConvertTo-Json -Depth 20) + "`n"))
        $outputNames = New-Object 'System.Collections.Generic.List[string]'
        foreach ($name in $outputs.Keys) { if ($name -cne 'plan.json') { $outputNames.Add($name) } }
        $outputNames.Sort((New-Object RigsmithUtf8Comparer))
        $outputNames.Add('plan.json')
        $originals = [ordered]@{}; $created = New-Object 'System.Collections.Generic.List[string]'; $hashes = [ordered]@{}
        [byte[][]]$outputBytes = New-Object 'byte[][]' $outputNames.Count
        for ($i = 0; $i -lt $outputNames.Count; $i++) {
            $name = $outputNames[$i]; $outputBytes[$i] = $outputs[$name]; $hashes[$name] = Get-Sha256 $outputs[$name]
            if ($raw.ContainsKey($name)) { $originals[$name] = [Convert]::ToBase64String($raw[$name]) } else { $created.Add($name) }
        }
        $journal = [ordered]@{ schema_version = 1; operation = 'migrate'; id = $Id; tree_fingerprint = $candidate.tree_fingerprint;
            originals_base64 = $originals; created_paths = @($created.ToArray()); new_hashes = $hashes }
        $journalBytes = $encoding.GetBytes(($journal | ConvertTo-Json -Depth 40 -Compress) + "`n")
        $current = Resolve-Scope $Root $Override $HasOverride
        if ($current.Plans -cne $Scope.Plans -or $current.Fingerprint -cne $Scope.Fingerprint) { throw (New-Object InvalidOperationException('project configuration changed since review')) }
        $session.VerifyPreview()
        $session.StageMigration($Id, $outputNames.ToArray(), $outputBytes, $journalName, $journalBytes)
        $session.VerifyPreview()
        $current = Resolve-Scope $Root $Override $HasOverride
        if ($current.Plans -cne $Scope.Plans -or $current.Fingerprint -cne $Scope.Fingerprint -or
            [datetime]::Today.ToString('yyyy-MM-dd') -cne $reviewed.evaluated_on) { throw (New-Object InvalidOperationException('configuration or evaluation date changed before migration commit')) }
        $session.CommitMigration()
        $current = Resolve-Scope $Root $Override $HasOverride
        if ($current.Plans -cne $Scope.Plans -or $current.Fingerprint -cne $Scope.Fingerprint -or
            [datetime]::Today.ToString('yyyy-MM-dd') -cne $reviewed.evaluated_on) { throw 'configuration or evaluation date changed during migration commit' }
        $session.Finish()
        $session.Dispose()
        if ($session.RecoveryNeeded) { throw 'migration lock release requires review' }
        $session = $null
        $outputNames.Sort((New-Object RigsmithUtf8Comparer))
        return @{ Code = 0; Report = [ordered]@{ schema_version = 1; operation = 'migrate'; approved_ids = @($Id);
            results = @([ordered]@{ id = $Id; status = 'applied'; reason = 'migrated'; detail = 'migration completed'; affected_paths = @($outputNames.ToArray()) });
            totals = @{ applied = 1 } } }
    } catch {
        $failure = $_.Exception
        if ($null -ne $session) { $session.Dispose(); $needsRecovery = $session.RecoveryNeeded } else { $needsRecovery = $false }
        if ((Test-DirectoryEntry $Scope.Plans $journalName) -or $needsRecovery) {
            $recovery = @(@($journalName, ('.rigsmith-plan-lock-' + $Id)) | Where-Object { Test-DirectoryEntry $Scope.Plans $_ })
            return @{ Code = 1; Report = [ordered]@{ schema_version = 1; operation = 'migrate'; approved_ids = @($Id);
                results = @([ordered]@{ id = $Id; status = 'partial'; reason = 'recovery_required'; detail = $failure.Message; affected_paths = @(); recovery = $recovery });
                totals = @{ partial = 1 } } }
        }
        $cause = $failure
        while ($cause.InnerException) { $cause = $cause.InnerException }
        if ($cause -is [InvalidOperationException] -or
            ($cause -is [ComponentModel.Win32Exception] -and $cause.NativeErrorCode -in @(1, 32, 50, 80, 183, 6704, 6805, 6832))) { throw $failure }
        return @{ Code = 1; Report = [ordered]@{ schema_version = 1; operation = 'migrate'; approved_ids = @($Id);
            results = @([ordered]@{ id = $Id; status = 'failed'; reason = 'rolled_back'; detail = $failure.Message; affected_paths = @() });
            totals = @{ failed = 1 } } }
    }
}

function Invoke-MigrationsApply($Scope, [string]$Root, [string]$Override, [bool]$HasOverride,
        [string]$ReviewPath, [string[]]$Approved) {
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) { throw 'guarded migration is unavailable on this platform' }
    $ids = New-Object 'System.Collections.Generic.List[string]'
    foreach ($id in $Approved) {
        [void](Get-PlanDate $id)
        if ($ids.Contains($id)) { throw 'duplicate approved ID' }
        $ids.Add($id)
    }
    if ($ids.Count -eq 0 -or -not $ReviewPath) { throw 'approved IDs and a reviewed preview are required' }
    $ids.Sort((New-Object RigsmithUtf8Comparer))
    $previewPath = [IO.Path]::GetFullPath($ReviewPath)
    Assert-PathComponents $previewPath
    if (-not [IO.File]::Exists($previewPath)) { throw 'preview is not a regular file' }
    $checkedPreview = Get-CheckedFile $previewPath
    $previewBytes = $checkedPreview.Bytes
    $previewHash = Get-Sha256 $previewBytes
    $previewIdentity = $checkedPreview.Identity
    $encoding = New-Object Text.UTF8Encoding($false, $true)
    $text = $encoding.GetString($previewBytes)
    if ($text.StartsWith([string][char]0xFEFF, [StringComparison]::Ordinal)) { $text = $text.Substring(1) }
    $reviewed = Convert-StrictJsonText $text
    if ($reviewed -isnot [pscustomobject] -or $reviewed.candidates -isnot [array] -or $reviewed.skipped -isnot [array]) {
        throw 'invalid migration preview'
    }
    $reviewedIds = New-Object 'System.Collections.Generic.List[string]'
    foreach ($item in @($reviewed.candidates) + @($reviewed.skipped)) {
        if ($item -isnot [pscustomobject] -or $item.id -isnot [string]) { throw 'invalid migration preview record' }
        [void](Get-PlanDate $item.id)
        if ($reviewedIds.Contains($item.id)) { throw 'duplicate migration preview ID' }
        $reviewedIds.Add($item.id)
        $targetPrefix = [IO.Path]::GetFullPath((Join-Path $Scope.Plans $item.id)).TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
        if ($previewPath.StartsWith($targetPrefix, [StringComparison]::OrdinalIgnoreCase)) { throw 'preview must be outside reviewed plan directories' }
    }
    if ($reviewedIds.Count -eq 0) { throw 'invalid migration preview records' }
    $holder = $null
    try {
        $holder = New-Object RigsmithWindowsCleanup($Scope.Plans, [RigsmithWindowsIdentity]::Read($Scope.Plans), [string[]]@(),
            $previewPath, $previewIdentity, $previewHash)
        $fresh = Get-MigrationPreviews $Scope $reviewedIds.ToArray()
        if ((Get-CanonicalJson $reviewed) -cne (Get-CanonicalJson $fresh)) { throw 'migration preview is stale or does not match the current scope' }
        foreach ($id in $ids) {
            $selected = Get-MigrationReviewForId $fresh $id
            if ($selected.candidates.Count -eq 1) {
                $candidate = $selected.candidates[0]
                if ($candidate.conflicts.Count -gt 0 -or $candidate.warnings -ccontains 'stale_completion_requires_evidence_review') {
                    throw 'migration candidate requires evidence or link review'
                }
            } elseif (-not ($selected.skipped.Count -eq 1 -and $selected.skipped[0].reason -ceq 'already_modern')) {
                throw 'approved ID is not a reviewed migration candidate'
            }
        }
        $results = New-Object 'System.Collections.Generic.List[object]'
        $code = 0
        for ($index = 0; $index -lt $ids.Count; $index++) {
            $id = $ids[$index]
            try {
                $holder.VerifyPreview()
                $applied = Invoke-MigrationApply $Scope $Root $Override $HasOverride $previewPath $id $previewHash
                foreach ($item in $applied.Report.results) { $results.Add($item) }
                if ($applied.Code -ne 0) { $code = $applied.Code; break }
            } catch {
                if ($results.Count -eq 0 -and $ids.Count -eq 1) { throw }
                $results.Add([ordered]@{ id = $id; status = 'failed'; reason = 'not_applied';
                    detail = $_.Exception.Message; affected_paths = @() })
                $code = 1
                break
            }
        }
        if ($code -ne 0) {
            for ($remaining = $index + 1; $remaining -lt $ids.Count; $remaining++) {
                $results.Add([ordered]@{ id = $ids[$remaining]; status = 'skipped'; reason = 'not_attempted';
                    detail = 'an earlier migration failed'; affected_paths = @() })
            }
        }
        $totals = @{}
        foreach ($item in $results) {
            if (-not $totals.ContainsKey($item.status)) { $totals[$item.status] = 0 }
            $totals[$item.status]++
        }
        return @{ Code = $code; Report = [ordered]@{ schema_version = 1; operation = 'migrate';
            approved_ids = @($ids.ToArray()); results = @($results.ToArray()); totals = $totals } }
    } finally {
        if ($null -ne $holder) { $holder.Dispose() }
    }
}

function Invoke-CleanupApply($Scope, [string]$Root, [string]$Override, [bool]$HasOverride,
        [string]$ReviewPath, [string[]]$Approved) {
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) { throw 'guarded cleanup is unavailable on this platform' }
    if (-not $ReviewPath -or $Approved.Count -eq 0) { throw 'one or more approved IDs and a reviewed preview are required' }
    $ids = New-Object 'System.Collections.Generic.List[string]'
    foreach ($id in $Approved) {
        [void](Get-PlanDate $id)
        if ($ids.Contains($id)) { throw 'duplicate approved ID' }
        $ids.Add($id)
    }
    $ids.Sort((New-Object RigsmithUtf8Comparer))
    $previewPath = [IO.Path]::GetFullPath($ReviewPath)
    Assert-PathComponents $previewPath
    if (-not [IO.File]::Exists($previewPath)) { throw 'preview is not a regular file' }
    foreach ($id in $ids) {
        $targetPrefix = [IO.Path]::GetFullPath((Join-Path $Scope.Plans $id)).TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
        if ($previewPath.StartsWith($targetPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'preview must be outside selected plan directories'
        }
    }
    $checkedPreview = Get-CheckedFile $previewPath
    $previewBytes = $checkedPreview.Bytes
    $previewHash = Get-Sha256 $previewBytes
    $previewIdentity = $checkedPreview.Identity
    $encoding = New-Object Text.UTF8Encoding($false, $true)
    $text = $encoding.GetString($previewBytes)
    if ($text.StartsWith([string][char]0xFEFF, [StringComparison]::Ordinal)) { $text = $text.Substring(1) }
    $reviewed = Convert-StrictJsonText $text
    if ($reviewed -isnot [pscustomobject] -or ($reviewed.schema_version -isnot [int] -and $reviewed.schema_version -isnot [long]) -or
        $reviewed.schema_version -ne 1 -or $reviewed.operation -cne 'cleanup' -or
        $reviewed.mode -cnotin @('age', 'completed') -or $reviewed.exclude_plan_ids -isnot [array]) {
        throw 'invalid cleanup preview'
    }
    if ($null -ne $reviewed.days -and $reviewed.days -isnot [int] -and $reviewed.days -isnot [long] -and $reviewed.days -isnot [System.Numerics.BigInteger]) { throw 'invalid cleanup preview selection' }
    $fresh = Get-CleanupPreview $Scope $reviewed.mode $reviewed.days $reviewed.exclude_plan_ids
    if ((Get-CanonicalJson $reviewed) -cne (Get-CanonicalJson $fresh)) { throw 'cleanup preview is stale or does not match the current scope' }
    $selected = New-Object 'System.Collections.Generic.List[object]'
    foreach ($id in $ids) {
        $matches = @($fresh.candidates | Where-Object { $_.id -ceq $id })
        if ($matches.Count -ne 1) { throw 'approved ID is not a reviewed candidate' }
        $selected.Add($matches[0])
    }
    $journalName = '.rigsmith-cleanup-recovery-' + [guid]::NewGuid().ToString('N') + '.json'
    $session = $null
    try {
        $session = New-Object RigsmithWindowsCleanup($Scope.Plans, $fresh.root_identity, $ids.ToArray(),
            $previewPath, $previewIdentity, $previewHash)
        foreach ($candidate in $selected) {
            [string[]]$paths = @($candidate.contents | ForEach-Object { $_.path })
            [string[]]$types = @($candidate.contents | ForEach-Object { $_.type })
            $session.Prepare($candidate.id, $candidate.identity, $candidate.tree_fingerprint, $candidate.overarching_plan, $paths, $types)
        }
        $current = Resolve-Scope $Root $Override $HasOverride
        if ($current.Plans -cne $Scope.Plans -or $current.Fingerprint -cne $Scope.Fingerprint) {
            throw (New-Object InvalidOperationException('project configuration changed since review'))
        }
        $session.VerifyPreview()
        $journal = [ordered]@{ schema_version = 1; operation = 'cleanup'; approved_ids = @($ids.ToArray());
            project_root = $Scope.Project.Replace('\', '/'); plans_root = $Scope.Plans.Replace('\', '/');
            candidates = @($selected | ForEach-Object { [ordered]@{ id = $_.id; identity = $_.identity; tree_fingerprint = $_.tree_fingerprint } }) }
        $journalBytes = [Text.Encoding]::UTF8.GetBytes(($journal | ConvertTo-Json -Depth 40 -Compress))
        $session.Delete($journalName, $journalBytes)
        $session.VerifyPreview()
        $current = Resolve-Scope $Root $Override $HasOverride
        if ($current.Plans -cne $Scope.Plans -or $current.Fingerprint -cne $Scope.Fingerprint -or
            [datetime]::Today.ToString('yyyy-MM-dd') -cne $reviewed.evaluated_on) {
            throw (New-Object InvalidOperationException('project configuration or evaluation date changed before cleanup commit'))
        }
        $session.Commit()
        $current = Resolve-Scope $Root $Override $HasOverride
        if ($current.Plans -cne $Scope.Plans -or $current.Fingerprint -cne $Scope.Fingerprint -or
            [datetime]::Today.ToString('yyyy-MM-dd') -cne $reviewed.evaluated_on) { throw 'project configuration or evaluation date changed during cleanup commit' }
        $session.Finish()
        $session.Dispose()
        if ($session.RecoveryNeeded) { throw 'cleanup lock release requires review' }
        $session = $null
        $results = @($ids | ForEach-Object { [ordered]@{ id = $_; status = 'applied'; reason = 'removed';
            detail = 'plan directory removed'; affected_paths = @($_) } })
        return @{ Code = 0; Report = [ordered]@{ schema_version = 1; operation = 'cleanup';
            approved_ids = @($ids.ToArray()); results = $results; totals = @{ applied = $results.Count } } }
    } catch {
        $failure = $_.Exception
        if ($null -ne $session) { $session.Dispose(); $needsRecovery = $session.RecoveryNeeded } else { $needsRecovery = $false }
        if ((Test-DirectoryEntry $Scope.Plans $journalName) -or $needsRecovery) {
            $recovery = New-Object 'System.Collections.Generic.List[string]'
            if (Test-DirectoryEntry $Scope.Plans $journalName) { $recovery.Add($journalName) }
            foreach ($id in $ids) {
                $lockName = '.rigsmith-plan-lock-' + $id
                if (Test-DirectoryEntry $Scope.Plans $lockName) { $recovery.Add($lockName) }
            }
            $results = @($ids | ForEach-Object { [ordered]@{ id = $_; status = 'partial'; reason = 'recovery_required';
                detail = $failure.Message; affected_paths = @(); recovery = @($recovery.ToArray()) } })
            return @{ Code = 1; Report = [ordered]@{ schema_version = 1; operation = 'cleanup';
                approved_ids = @($ids.ToArray()); results = $results; totals = @{ partial = $results.Count } } }
        }
        $cause = $failure
        while ($cause.InnerException) { $cause = $cause.InnerException }
        if ($cause -is [InvalidOperationException] -or
            ($cause -is [ComponentModel.Win32Exception] -and $cause.NativeErrorCode -in @(1, 32, 50, 80, 183, 6704, 6805, 6832))) { throw $failure }
        $results = @($ids | ForEach-Object { [ordered]@{ id = $_; status = 'failed'; reason = 'rolled_back';
            detail = $failure.Message; affected_paths = @() } })
        return @{ Code = 1; Report = [ordered]@{ schema_version = 1; operation = 'cleanup';
            approved_ids = @($ids.ToArray()); results = $results; totals = @{ failed = $results.Count } } }
    }
}

if ($Operation -notin @('inspect', 'init', 'set-status', 'cleanup', 'migrate') -or ($Apply -and $Operation -notin @('cleanup', 'migrate'))) {
    [Console]::Error.WriteLine('{"error":"operation is not implemented; no changes were made"}')
    exit 2
}
$globalLock = $null
try {
    if ($Operation -ne 'set-status' -and ($PSBoundParameters.ContainsKey('Status') -or
        $PSBoundParameters.ContainsKey('ExpectedStatus') -or $PSBoundParameters.ContainsKey('ExpectedManifestFingerprint'))) {
        throw 'status and expected state are only valid for set-status'
    }
    $scope = Resolve-Scope $ProjectRoot $PlansDir ($PSBoundParameters.ContainsKey('PlansDir'))
    if ($Operation -in @('init', 'set-status')) {
        if ($PlanId.Count -ne 1) { throw 'exactly one plan ID is required' }
        [void](Get-PlanDate $PlanId[0])
        if ($Operation -eq 'init' -and (-not $Master -or $Status -or $ExpectedStatus -or $ExpectedManifestFingerprint -or
            $Mode -or $PSBoundParameters.ContainsKey('Days') -or $ExcludePlanId -or $PreviewFile)) {
            throw 'init requires one plan ID and master with no incompatible options'
        }
        if ($Operation -eq 'set-status' -and (
            $Master -or $Mode -or $PSBoundParameters.ContainsKey('Days') -or $ExcludePlanId -or $PreviewFile)) {
            throw 'set-status requires one ID, status and expected state with no incompatible options'
        }
        if ($Operation -eq 'init') {
            Assert-SafeRelative $Master $true
            if (-not $Master.EndsWith('.md', [StringComparison]::Ordinal)) { throw 'master must be Markdown' }
        } else {
            Assert-LifecycleStatus $Status $PlanId[0] 'status'
            Assert-LifecycleStatus $ExpectedStatus $PlanId[0] 'expected status'
            if ($ExpectedManifestFingerprint -isnot [string] -or $ExpectedManifestFingerprint -cnotmatch '^[0-9a-f]{64}\z') {
                throw "$($PlanId[0]): expected manifest fingerprint must be a lowercase SHA-256"
            }
        }
        if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) { throw 'guarded plan locks are unavailable on this platform' }
        $globalLock = New-Object RigsmithGlobalPlanLock($scope.Plans, $PlanId[0])
    }
    if ($Operation -eq 'set-status') {
        $folder = Join-Path $scope.Plans $PlanId[0]
        $record = Inspect-Plan $folder
        if ($record.metadata_source -cne 'manifest') { throw 'manifest is missing' }
        if ($record.manifest.status -cne $ExpectedStatus -or $record.manifest_fingerprint -cne $ExpectedManifestFingerprint) {
            throw 'manifest changed since review'
        }
        $transitions = @{ pending = @('in_progress', 'suspended'); in_progress = @('suspended', 'complete');
            suspended = @('in_progress'); complete = @('in_progress'); unknown = @('pending', 'in_progress', 'suspended', 'complete') }
        if ($Status -cne $record.manifest.status -and $transitions[$record.manifest.status] -cnotcontains $Status) {
            throw 'illegal lifecycle transition'
        }
        $entries = @(Get-PlanEntries $folder)
        $docNames = New-Object 'System.Collections.Generic.List[string]'
        $docHashes = New-Object 'System.Collections.Generic.List[string]'
        $docIdentities = New-Object 'System.Collections.Generic.List[string]'
        $digest = $null
        if ($Status -ceq 'complete') {
            $hasPlan = @($entries | Where-Object { $_.Relative -ceq 'PLAN.md' -and -not $_.Directory }).Count -gt 0
            $digestLines = New-Object Text.StringBuilder
            $strictUtf8 = New-Object Text.UTF8Encoding($false, $true)
            foreach ($entry in $entries) {
                if ($entry.Directory -or [IO.Path]::GetExtension($entry.Relative).ToLowerInvariant() -cne '.md') { continue }
                $docBytes = Read-ScannedEntry $entry
                $docHash = Get-Sha256 $docBytes
                $docNames.Add($entry.Relative)
                $docHashes.Add($docHash)
                $docIdentities.Add($entry.Identity)
                $leaf = [IO.Path]::GetFileName($entry.Relative)
                $excluded = $leaf.StartsWith('.rigsmith-tmp-') -or $leaf.StartsWith('.rigsmith-backup-')
                if ($entry.Relative -ceq 'README.md' -and $hasPlan) {
                    $text = $strictUtf8.GetString($docBytes)
                    if ($text.StartsWith([string][char]0xFEFF, [StringComparison]::Ordinal)) { $text = $text.Substring(1) }
                    $text = $text.Replace(([string][char]13 + [char]10), [string][char]10)
                    if ([regex]::IsMatch($text, '(?s)\A<!-- rigsmith-plan-forwarder -->\n\s*\[[^]\n]+\]\(PLAN\.md\)\s*\z')) { $excluded = $true }
                }
                if (-not $excluded) {
                    $path64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($entry.Relative))
                    [void]$digestLines.Append($path64).Append(' ').Append($docHash).Append([char]10)
                }
            }
            $digest = Get-Sha256 ([Text.Encoding]::UTF8.GetBytes($digestLines.ToString()))
            if ($record.manifest.status -ceq 'complete' -and $record.manifest.completion_fingerprint -cne $digest) {
                throw 'stale completion requires evidence review'
            }
        }
        $manifestPath = Join-Path $folder 'plan.json'
        $checkedManifest = Get-CheckedFile $manifestPath
        $oldBytes = $checkedManifest.Bytes
        $oldIdentity = $checkedManifest.Identity
        if ((Get-Sha256 $oldBytes) -cne $ExpectedManifestFingerprint) { throw 'manifest changed since review' }
        $update = $Status -cne $record.manifest.status
        $manifest = if ($update) { [ordered]@{ schema_version = 1; id = $PlanId[0]; created = $record.manifest.created;
            status = $Status; overarching_plan = $record.manifest.overarching_plan; completion_fingerprint = $digest } }
            else { $record.manifest }
        if ($update) {
            $completionText = if ($null -eq $digest) { 'null' } else { [RigsmithCanonicalJson]::Quote($digest) }
            $lines = @('{', '  "schema_version": 1,', ('  "id": ' + [RigsmithCanonicalJson]::Quote($PlanId[0]) + ','),
                ('  "created": ' + [RigsmithCanonicalJson]::Quote($manifest.created) + ','),
                ('  "status": ' + [RigsmithCanonicalJson]::Quote($Status) + ','),
                ('  "overarching_plan": ' + [RigsmithCanonicalJson]::Quote($manifest.overarching_plan) + ','),
                ('  "completion_fingerprint": ' + $completionText), '}', '')
            $data = [Text.Encoding]::UTF8.GetBytes(($lines -join [char]10))
        } else { $data = $oldBytes }
        $fingerprint = Get-Sha256 $data
        $temporary = '.rigsmith-tmp-' + [guid]::NewGuid().ToString('N')
        $journalName = '.rigsmith-recovery-' + [guid]::NewGuid().ToString('N') + '.json'
        $journalData = [Text.Encoding]::UTF8.GetBytes(([ordered]@{ schema_version = 1; operation = 'set-status'; id = $PlanId[0];
            prior_manifest_base64 = [Convert]::ToBase64String($oldBytes); prior_fingerprint = $ExpectedManifestFingerprint;
            new_fingerprint = $fingerprint; temporary = $temporary } | ConvertTo-Json -Compress))
        $recoveryNeeded = $false
        try {
            [RigsmithWindowsLifecycle]::Update($folder, $oldIdentity, $ExpectedManifestFingerprint, $data, $temporary,
                $journalName, $journalData, $docNames.ToArray(), $docHashes.ToArray(), $docIdentities.ToArray(), $update, [ref]$recoveryNeeded)
        } catch {
            if ($recoveryNeeded -or [IO.File]::Exists((Join-Path $folder $journalName)) -or
                [IO.File]::Exists((Join-Path $folder $temporary))) {
                $recovery = @($journalName, $temporary, '.rigsmith-plan.lock' | Where-Object { [IO.File]::Exists((Join-Path $folder $_)) })
                $result = [ordered]@{ schema_version = 1; operation = 'set-status'; approved_ids = @($PlanId[0]);
                    results = @([ordered]@{ id = $PlanId[0]; status = 'partial'; reason = 'recovery_required';
                        detail = $_.Exception.Message; affected_paths = @('plan.json'); recovery = $recovery });
                    totals = @{ partial = 1 } }
                [Console]::Out.WriteLine(($result | ConvertTo-Json -Depth 40))
                exit 1
            }
            throw
        }
        $outcome = if ($update) { 'updated' } else { 'unchanged' }
        $result = [ordered]@{ schema_version = 1; operation = 'set-status'; path = ($PlanId[0] + '/plan.json');
            outcome = $outcome; manifest = $manifest; manifest_fingerprint = $fingerprint }
        Release-GlobalLock $globalLock $PlanId[0] 'set-status'
        $globalLock = $null
        [Console]::Out.WriteLine(($result | ConvertTo-Json -Depth 40))
        exit 0
    }
    if ($Operation -eq 'init') {
        if ($PlanId.Count -ne 1 -or -not $Master -or $Status -or $ExpectedStatus -or $ExpectedManifestFingerprint -or
            $Mode -or $PSBoundParameters.ContainsKey('Days') -or $ExcludePlanId -or $PreviewFile) {
            throw 'init requires one plan ID and master with no incompatible options'
        }
        if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) { throw 'guarded manifest initialization is unavailable on this platform' }
        $date = Get-PlanDate $PlanId[0]
        Assert-SafeRelative $Master $true
        if (-not $Master.EndsWith('.md', [StringComparison]::Ordinal)) { throw 'master must be Markdown' }
        $folder = Join-Path $scope.Plans $PlanId[0]
        $entries = @(Get-PlanEntries $folder)
        if ([IO.File]::Exists((Join-Path $folder 'plan.json'))) { throw 'manifest already exists' }
        $masterPath = Join-Path $folder $Master
        if (-not [IO.File]::Exists($masterPath)) { throw 'master is missing or invalid' }
        $checkedMaster = Get-CheckedFile $masterPath
        if ($Master -ceq 'README.md' -and (Test-ForwarderBytes $checkedMaster.Bytes)) { throw 'master is missing or invalid' }
        $masterIdentity = $checkedMaster.Identity
        $masterHash = Get-Sha256 $checkedMaster.Bytes
        $created = $date.ToString('yyyy-MM-dd')
        $manifest = [ordered]@{ schema_version = 1; id = $PlanId[0]; created = $created; status = 'pending';
            overarching_plan = $Master; completion_fingerprint = $null }
        $manifestLines = @('{', '  "schema_version": 1,', ('  "id": ' + [RigsmithCanonicalJson]::Quote($PlanId[0]) + ','),
            ('  "created": ' + [RigsmithCanonicalJson]::Quote($created) + ','), '  "status": "pending",',
            ('  "overarching_plan": ' + [RigsmithCanonicalJson]::Quote($Master) + ','), '  "completion_fingerprint": null', '}', '')
        $data = [Text.Encoding]::UTF8.GetBytes(($manifestLines -join [char]10))
        $fingerprint = Get-Sha256 $data
        $temporary = '.rigsmith-tmp-' + [guid]::NewGuid().ToString('N')
        $journalName = '.rigsmith-recovery-' + [guid]::NewGuid().ToString('N') + '.json'
        $journalData = [Text.Encoding]::UTF8.GetBytes(([ordered]@{ schema_version = 1; operation = 'init'; id = $PlanId[0];
            master = $Master; master_fingerprint = $masterHash; temporary = $temporary; manifest_fingerprint = $fingerprint } | ConvertTo-Json -Compress))
        $recoveryNeeded = $false
        try {
            [RigsmithWindowsInit]::Initialize($folder, $Master, $masterIdentity, $masterHash, $data,
                $temporary, $journalName, $journalData, [ref]$recoveryNeeded)
        } catch {
            if ($recoveryNeeded -or [IO.File]::Exists((Join-Path $folder $journalName)) -or
                [IO.File]::Exists((Join-Path $folder $temporary))) {
                $recovery = @($journalName, $temporary, '.rigsmith-plan.lock' | Where-Object { [IO.File]::Exists((Join-Path $folder $_)) })
                $result = [ordered]@{ schema_version = 1; operation = 'init'; approved_ids = @($PlanId[0]);
                    results = @([ordered]@{ id = $PlanId[0]; status = 'partial'; reason = 'recovery_required';
                        detail = $_.Exception.Message; affected_paths = @('plan.json'); recovery = $recovery });
                    totals = @{ partial = 1 } }
                [Console]::Out.WriteLine(($result | ConvertTo-Json -Depth 40))
                exit 1
            }
            throw
        }
        $result = [ordered]@{ schema_version = 1; operation = 'init'; path = ($PlanId[0] + '/plan.json');
            outcome = 'initialized'; manifest = $manifest; manifest_fingerprint = $fingerprint }
        Release-GlobalLock $globalLock $PlanId[0] 'init'
        $globalLock = $null
        [Console]::Out.WriteLine(($result | ConvertTo-Json -Depth 40))
        exit 0
    }
    if ($Operation -eq 'migrate') {
        if ($PlanId.Count -eq 0 -or $Master -or $Status -or $ExpectedStatus -or $ExpectedManifestFingerprint -or
            $Mode -or $PSBoundParameters.ContainsKey('Days') -or $ExcludePlanId -or ($Apply -and -not $PreviewFile) -or (-not $Apply -and $PreviewFile)) {
            throw 'migration requires plan IDs and, for apply, a reviewed preview'
        }
        if ($Apply) {
            $applied = Invoke-MigrationsApply $scope $ProjectRoot $PlansDir ($PSBoundParameters.ContainsKey('PlansDir')) $PreviewFile $PlanId
            [Console]::Out.WriteLine(($applied.Report | ConvertTo-Json -Depth 40))
            exit $applied.Code
        }
        $result = Get-MigrationPreviews $scope $PlanId
        [Console]::Out.WriteLine(($result | ConvertTo-Json -Depth 40))
        exit 0
    }
    if ($Operation -eq 'cleanup') {
        if ($Apply) {
            if (-not $PreviewFile -or $Master -or $Status -or $ExpectedStatus -or $ExpectedManifestFingerprint -or
                $Mode -or $PSBoundParameters.ContainsKey('Days') -or $ExcludePlanId) {
                throw 'cleanup apply requires a reviewed preview and approved IDs without selection options'
            }
            $applied = Invoke-CleanupApply $scope $ProjectRoot $PlansDir ($PSBoundParameters.ContainsKey('PlansDir')) $PreviewFile $PlanId
            [Console]::Out.WriteLine(($applied.Report | ConvertTo-Json -Depth 40))
            exit $applied.Code
        }
        if ($PlanId -or $Master -or $Status -or $ExpectedStatus -or $ExpectedManifestFingerprint -or $PreviewFile) {
            throw 'incompatible cleanup preview options'
        }
        $threshold = if ($PSBoundParameters.ContainsKey('Days')) { Convert-DayThreshold $Days } else { $null }
        $result = Get-CleanupPreview $scope $Mode $threshold $ExcludePlanId
        [Console]::Out.WriteLine((Get-CanonicalJson $result))
        exit 0
    }
    if ($PlanId.Count -gt 1 -or $Master -or $Status -or $ExpectedStatus -or $ExpectedManifestFingerprint -or
        $Mode -or $PSBoundParameters.ContainsKey('Days') -or $ExcludePlanId -or $PreviewFile) {
        throw 'incompatible inspect options'
    }
    if ($PlanId.Count -eq 1) { [void](Get-PlanDate $PlanId[0]) }
    $plans = New-Object 'System.Collections.Generic.List[object]'
    $skipped = New-Object 'System.Collections.Generic.List[object]'
    if ([IO.Directory]::Exists($scope.Plans)) {
        $names = New-Object 'System.Collections.Generic.List[string]'
        if ($PlanId.Count -eq 1) { $names.Add($PlanId[0]) }
        else {
            foreach ($path in (Get-DirectoryEntries $scope.Plans)) {
                $name = [IO.Path]::GetFileName($path)
                if ($name -cmatch '^[0-9]{8}-[a-z0-9]+(?:-[a-z0-9]+)*-[a-z0-9]+$') { $names.Add($name) }
            }
            $names.Sort((New-Object RigsmithUtf8Comparer))
        }
        foreach ($name in $names) {
            $folder = Join-Path $scope.Plans $name
            try { $plans.Add((Inspect-Plan $folder)) }
            catch {
                $reason = 'invalid_plan'
                if ($_.Exception.Message -match 'link or reparse') { $reason = 'unsafe_path' }
                elseif ($_.Exception.Message -match 'ambiguous or unrecognized') { $reason = 'ambiguous_master' }
                elseif ([IO.File]::Exists((Join-Path $folder 'plan.json'))) { $reason = 'invalid_manifest' }
                $skipped.Add([ordered]@{ id = $name; reason = $reason; detail = $_.Exception.Message })
            }
        }
    }
    $result = [ordered]@{ schema_version = 1; operation = 'inspect';
        project_root = $scope.Project.Replace('\', '/'); plans_root = $scope.Plans.Replace('\', '/');
        config_fingerprint = $scope.Fingerprint; plans = @($plans.ToArray()); skipped = @($skipped.ToArray()) }
    [Console]::Out.WriteLine(($result | ConvertTo-Json -Depth 40))
    exit 0
} catch {
    $message = [ordered]@{ error = $_.Exception.Message } | ConvertTo-Json -Compress
    [Console]::Error.WriteLine($message)
    $cause = $_.Exception
    while ($cause.InnerException) { $cause = $cause.InnerException }
    if ($cause -is [IO.IOException] -or $cause -is [UnauthorizedAccessException]) { exit 1 }
    if ($cause -is [ComponentModel.Win32Exception] -and $cause.NativeErrorCode -notin @(1, 32, 50, 80, 183, 6704, 6805, 6832)) { exit 1 }
    exit 2
} finally {
    if ($null -ne $globalLock) { $globalLock.Dispose() }
}
