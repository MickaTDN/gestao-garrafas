using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Security.Principal;

namespace GVA;

// Enter before creating ANY child. The service process is the only holder of
// the non-inheritable handle. The kernel closes it even on TerminateProcess.
static class GatewayJob
{
    [StructLayout(LayoutKind.Sequential)]
    struct BasicLimits
    {
        public long ProcessTime, JobTime;
        public uint Flags;
        public UIntPtr MinWorkingSet, MaxWorkingSet;
        public uint ProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass, SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct ExtendedLimits
    {
        public BasicLimits Basic;
        public ulong ReadOperations, WriteOperations, OtherOperations, ReadBytes, WriteBytes, OtherBytes;
        public UIntPtr ProcessMemory, JobMemory, PeakProcessMemory, PeakJobMemory;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct SecurityAttributes
    {
        public uint Size;
        public IntPtr Descriptor;
        public int Inherit;
    }

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool ConvertStringSecurityDescriptorToSecurityDescriptorW(
        string sddl, uint revision, out IntPtr descriptor, IntPtr size);
    [DllImport("kernel32.dll")] static extern IntPtr LocalFree(IntPtr handle);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateJobObjectW(ref SecurityAttributes attributes, string name);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetInformationJobObject(IntPtr job, int informationClass, ref ExtendedLimits limits, uint length);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll")] static extern IntPtr GetCurrentProcess();
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernel32.dll")] static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
    [DllImport("advapi32.dll")] static extern bool OpenProcessToken(IntPtr process, uint access, out IntPtr token);

    static void CheckPreviousProcesses(SecurityIdentifier sid)
    {
        // A pre-upgrade gateway with the same virtual account may be outside a
        // Job and may not have opened a listener. Check before spawning children.
        foreach (string name in new[] { "GVA.Native", "python", "nginx" }) {
            foreach (var process in Process.GetProcessesByName(name)) {
                using (process) {
                    if (process.Id == Environment.ProcessId) continue;
                    var handle = OpenProcess(0x1000, false, process.Id);
                    if (handle == IntPtr.Zero) continue;
                    try {
                        if (!OpenProcessToken(handle, 8, out var token)) continue;
                        try {
                            using var owner = new WindowsIdentity(token);
                            if (sid.Equals(owner.User))
                                throw new UserError("Existe um processo anterior do gateway por reconciliar.");
                        } finally { CloseHandle(token); }
                    } finally { CloseHandle(handle); }
                }
            }
        }
    }

    internal static void Enter(string service)
    {
        using var identity = WindowsIdentity.GetCurrent();
        var sid = identity.User ?? throw new UserError("Identidade do gateway indisponível.");
        if (!ConvertStringSecurityDescriptorToSecurityDescriptorW(
            $"D:P(A;;GA;;;SY)(A;;0x4;;;BA)(A;;GA;;;{sid})", 1, out var descriptor, IntPtr.Zero))
            throw new UserError("A segurança do Job do gateway não pôde ser definida.");
        IntPtr job;
        int error;
        try {
            var attributes = new SecurityAttributes {
                Size = (uint)Marshal.SizeOf<SecurityAttributes>(), Descriptor = descriptor, Inherit = 0
            };
            job = CreateJobObjectW(ref attributes, @"Global\GVA.Gateway." + service);
            error = Marshal.GetLastWin32Error();
        } finally { LocalFree(descriptor); }
        if (job == IntPtr.Zero || error == 183) {
            if (job != IntPtr.Zero) CloseHandle(job);
            throw new UserError("Existe um gateway em execução ou um Job Windows por reconciliar.");
        }

        // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, with no breakaway flags.
        var limits = new ExtendedLimits { Basic = new BasicLimits { Flags = 0x2000 } };
        if (!SetInformationJobObject(job, 9, ref limits, (uint)Marshal.SizeOf<ExtendedLimits>()) ||
            !AssignProcessToJobObject(job, GetCurrentProcess())) {
            CloseHandle(job);
            throw new UserError("Não foi possível conter o gateway no Job Windows.");
        }

        // Intentional process-lifetime handle. Closing it while this supervisor
        // belongs to the job would terminate the service itself.
        CheckPreviousProcesses(sid);
    }
}
