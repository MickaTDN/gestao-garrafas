using System.Security.AccessControl;
using System.Security.Principal;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using Microsoft.Win32;

namespace GVA;

internal static class ProgramTarget
{
    static readonly SecurityIdentifier Admin = new(WellKnownSidType.BuiltinAdministratorsSid, null);
    static readonly SecurityIdentifier SystemUser = new(WellKnownSidType.LocalSystemSid, null);
    static readonly SecurityIdentifier Users = new(WellKnownSidType.BuiltinUsersSid, null);
    static readonly SecurityIdentifier OwnerRights = new("S-1-3-4");
    const string TrustedInstaller = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464";
    static string ProgramFiles => Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles);
    internal static string Default(string channel) => Path.Combine(ProgramFiles, "GestaoVertenteAveludada-" + channel);
    internal static bool Same(string left, string? right) => string.Equals(left, right, StringComparison.OrdinalIgnoreCase);
    static string RegistryPath(string channel) => @"Software\GestaoVertenteAveludada\Program-" + channel;

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern uint QueryDosDevice(string device, StringBuilder target, int length);

    internal static string? Pending(string channel)
    {
        using var key = Registry.LocalMachine.OpenSubKey(RegistryPath(channel));
        return key?.GetValue("Path") as string;
    }

    internal static void Record(string channel, string path)
    {
        using var key = Registry.LocalMachine.CreateSubKey(RegistryPath(channel));
        key.SetValue("Path", path, RegistryValueKind.String);
    }

    internal static string Installed(JsonElement state, string channel)
    {
        string path = state.TryGetProperty("program_dir", out var saved) ? saved.GetString()! : Default(channel);
        var release = new DirectoryInfo(state.GetProperty("release").GetString()!);
        if (release.Name != "payload" || release.Parent?.Parent?.Name != "releases" ||
            !Same(release.Parent.Parent.Parent!.FullName, path))
            throw new UnauthorizedAccessException();
        return path;
    }

    static bool Trusted(SecurityIdentifier sid) => sid.Equals(Admin) || sid.Equals(SystemUser) || sid.Value == TrustedInstaller;

    internal static void CheckAcl(DirectoryInfo directory, bool volumeRoot = false)
    {
        if ((directory.Attributes & FileAttributes.ReparsePoint) != 0) throw new UnauthorizedAccessException();
        var acl = directory.GetAccessControl(AccessControlSections.Access | AccessControlSections.Owner);
        if (acl.GetOwner(typeof(SecurityIdentifier)) is not SecurityIdentifier owner || !Trusted(owner)) throw new UnauthorizedAccessException();
        var write = FileSystemRights.WriteData | FileSystemRights.AppendData | FileSystemRights.WriteAttributes |
            FileSystemRights.WriteExtendedAttributes | FileSystemRights.Delete | FileSystemRights.DeleteSubdirectoriesAndFiles |
            FileSystemRights.ChangePermissions | FileSystemRights.TakeOwnership;
        // Windows normally allows creating siblings at the drive root. It must not
        // grant untrusted principals rights to remove or replace our protected child.
        if (volumeRoot) write &= ~(FileSystemRights.AppendData | FileSystemRights.WriteData);
        foreach (FileSystemAccessRule rule in acl.GetAccessRules(true, true, typeof(SecurityIdentifier)))
            if (rule.AccessControlType == AccessControlType.Allow && (rule.PropagationFlags & PropagationFlags.InheritOnly) == 0 &&
                (rule.FileSystemRights & write) != 0 && !Trusted((SecurityIdentifier)rule.IdentityReference))
                throw new UnauthorizedAccessException();
    }

    internal static void Validate(string path, string data, string channel, bool existing)
    {
        if (!Regex.IsMatch(path, @"\A[A-Za-z]:\\(?:[A-Za-z0-9 _.-]+\\)*[A-Za-z0-9 _.-]+\z") ||
            !Same(Path.GetFullPath(path), path) || path.Length > 120 ||
            path[3..].Split('\\').Any(part => part.EndsWith('.') || part.EndsWith(' ') ||
                Regex.IsMatch(part, @"\A(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])(?:\.|\z)", RegexOptions.IgnoreCase)))
            throw new UnauthorizedAccessException();
        var directory = new DirectoryInfo(path);
        var parent = directory.Parent!;
        var drive = new DriveInfo(directory.Root.FullName);
        var target = new StringBuilder(1024);
        if (drive.DriveType != DriveType.Fixed || !Same(drive.DriveFormat, "NTFS") ||
            QueryDosDevice(directory.Root.FullName[..2], target, target.Capacity) == 0 ||
            !target.ToString().StartsWith(@"\Device\HarddiskVolume", StringComparison.OrdinalIgnoreCase) ||
            (!Same(parent.FullName, directory.Root.FullName) && !Same(parent.FullName, ProgramFiles)) ||
            Same(path, data) || Same(path, Path.GetDirectoryName(data)!) || Same(path, ProgramFiles) ||
            Same(path, Default(channel == "synthetic" ? "release" : "synthetic")) ||
            Same(path, Pending(channel == "synthetic" ? "release" : "synthetic")))
            throw new UnauthorizedAccessException();
        for (var ancestor = parent; ancestor != null; ancestor = ancestor.Parent)
            CheckAcl(ancestor, ancestor.Parent == null);
        if (existing) {
            CheckAcl(directory);
            var releases = new DirectoryInfo(Path.Combine(path, "releases"));
            if (releases.Exists) CheckAcl(releases);
        } else {
            try { File.GetAttributes(path); }
            catch (FileNotFoundException) { return; }
            catch (DirectoryNotFoundException) { return; }
            throw new UnauthorizedAccessException();
        }
    }

    internal static void Create(string path, bool administratorsOnly = false)
    {
        var acl = new DirectorySecurity();
        acl.SetOwner(Admin);
        acl.SetAccessRuleProtection(true, false);
        foreach (var sid in administratorsOnly ? new[] { Admin, SystemUser } : new[] { Admin, SystemUser, Users })
            acl.AddAccessRule(new FileSystemAccessRule(sid, sid.Equals(Users) ? FileSystemRights.ReadAndExecute : FileSystemRights.FullControl,
                InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit, PropagationFlags.None, AccessControlType.Allow));
        // A non-elevated token belonging to the owner of an extracted child must
        // not acquire implicit WRITE_DAC. Elevated Administrators retain control.
        acl.AddAccessRule(new FileSystemAccessRule(OwnerRights, FileSystemRights.ReadPermissions,
            InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit, PropagationFlags.None, AccessControlType.Allow));
        var directory = new DirectoryInfo(path);
        directory.Create(acl);
        CheckAcl(directory);
        if (directory.EnumerateFileSystemInfos().Any()) throw new UnauthorizedAccessException();
    }
}
