$src = @'
using System;
using System.Runtime.InteropServices;
public class Tok {
    [DllImport("kernel32.dll")] public static extern IntPtr OpenProcess(uint a, bool inh, int pid);
    [DllImport("advapi32.dll")] public static extern bool OpenProcessToken(IntPtr h, uint a, out IntPtr t);
    [DllImport("advapi32.dll")] public static extern bool GetTokenInformation(IntPtr t, int c, IntPtr b, int l, out int r);
    [DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);
    public static string Level(int pid) {
        IntPtr p = OpenProcess(0x400, false, pid);
        if (p == IntPtr.Zero) return "open-fail(" + Marshal.GetLastWin32Error() + ")";
        IntPtr t;
        if (!OpenProcessToken(p, 8, out t)) { CloseHandle(p); return "token-fail"; }
        IntPtr buf = Marshal.AllocHGlobal(68); int ret = 0;
        bool ok = GetTokenInformation(t, 25, buf, 68, out ret);
        CloseHandle(p);
        if (!ok) return "info-fail";
        IntPtr sidPtr = Marshal.ReadIntPtr(buf, 0);
        var sid = new System.Security.Principal.SecurityIdentifier(sidPtr);
        Marshal.FreeHGlobal(buf);
        string[] names = {"", "untrusted(0)", "low", "medium", "high", "system"};
        int lv = 0;
        string v = sid.Value.Substring(sid.Value.LastIndexOf('-') + 1);
        try { lv = int.Parse(v); } catch { }
        return v + "(" + (lv >= 0 && lv < names.Length ? names[lv] : "?") + ")";
    }
}
'@
Add-Type -TypeDefinition $src
$me = [System.Diagnostics.Process]::GetCurrentProcess().Id
Write-Output ("this-shell        PID {0}  integrity={1}" -f $me, [Tok]::Level($me))
foreach ($p in Get-Process | Where-Object { $_.ProcessName -match 'terminal64|python' }) {
    Write-Output ("{0,-15} PID {1,-6} integrity={2}" -f $p.ProcessName, $p.Id, [Tok]::Level($p.Id))
}
