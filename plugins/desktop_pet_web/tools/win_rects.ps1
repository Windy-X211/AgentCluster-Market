# win_rects.ps1 —— 顶层窗口矩形枚举器（给桌宠「坐窗口」用）
#
#   pwsh -NoProfile -File tools/win_rects.ps1 -IntervalMs 100 -ExcludePid 12345
#
# 每 IntervalMs 毫秒往 stdout 打一行 JSON：
#   {"t":1712345,"wins":[{"x":0,"y":0,"w":1920,"h":1040,"t":"标题"}, ...]}
# 只读，不动任何窗口：不激活、不移动、不发消息。
#
# 过滤条件对应 Mate-Engine AvatarWindowHandler：
#   可见 / 非最小化 / 未被 DWM 隐身 / 无 WS_EX_TOOLWINDOW / 有标题 /
#   宽高 >= 80x60 / 不是自己的进程。
param(
  [int]$IntervalMs = 100,
  [int]$ExcludePid = 0
)

$src = @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class PetWinScan
{
    delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")] static extern bool EnumWindows(EnumWindowsProc cb, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hWnd, out RECT r);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowLong(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowTextLength(IntPtr hWnd);
    [DllImport("dwmapi.dll")] static extern int DwmGetWindowAttribute(IntPtr hwnd, int attr, out int val, int size);
    [DllImport("dwmapi.dll", EntryPoint = "DwmGetWindowAttribute")] static extern int DwmGetWindowAttributeRect(IntPtr hwnd, int attr, out RECT val, int size);

    [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }

    const int GWL_EXSTYLE = -20;
    const int WS_EX_TOOLWINDOW = 0x00000080;
    const int DWMWA_CLOAKED = 14;
    const int DWMWA_EXTENDED_FRAME_BOUNDS = 9;

    static bool Cloaked(IntPtr h)
    {
        int v;
        return DwmGetWindowAttribute(h, DWMWA_CLOAKED, out v, sizeof(int)) == 0 && v != 0;
    }

    static bool Frame(IntPtr h, out RECT r)
    {
        // 优先用 DWM 外框（不含阴影），失败退回 GetWindowRect
        if (DwmGetWindowAttributeRect(h, DWMWA_EXTENDED_FRAME_BOUNDS, out r, Marshal.SizeOf(typeof(RECT))) == 0) return true;
        return GetWindowRect(h, out r);
    }

    public static void Run(int intervalMs, int excludePid)
    {
        // 循环放在 C# 线程里：PowerShell 的 while + Start-Sleep 每轮有 ~100ms 语句开销，
        // 30ms 间隔根本跑不出来（实测只有 8.6 行/秒），跟随就永远是拖尾的。
        var th = new System.Threading.Thread(() =>
        {
            // 直接写标准输出字节流：PowerShell 会把 [Console]::Out 包成自己的 TextWriter，
            // 从后台线程高频写会被它缓冲/丢帧（实测 32ms 一拍，外面只收到 10 行/秒）
            var os = Console.OpenStandardOutput();
            var enc = new UTF8Encoding(false);
            while (true)
            {
                try
                {
                    var bytes = enc.GetBytes(Scan(excludePid) + "\n");
                    os.Write(bytes, 0, bytes.Length);
                    os.Flush();
                }
                catch { }
                System.Threading.Thread.Sleep(intervalMs);
            }
        });
        th.IsBackground = true;
        th.Start();
    }

    public static string Scan(int excludePid)
    {
        var sb = new StringBuilder(4096);
        sb.Append("{\"t\":").Append(DateTimeOffset.UtcNow.ToUnixTimeMilliseconds()).Append(",\"wins\":[");
        bool first = true;
        EnumWindows((h, l) =>
        {
            if (!IsWindowVisible(h) || IsIconic(h)) return true;
            if ((GetWindowLong(h, GWL_EXSTYLE) & WS_EX_TOOLWINDOW) != 0) return true;
            if (Cloaked(h)) return true;
            if (GetWindowTextLength(h) <= 0) return true;
            uint pid; GetWindowThreadProcessId(h, out pid);
            if (excludePid > 0 && pid == (uint)excludePid) return true;
            RECT r;
            if (!Frame(h, out r)) return true;
            int w = r.Right - r.Left, hh = r.Bottom - r.Top;
            if (w < 80 || hh < 60) return true;
            if (!first) sb.Append(',');
            first = false;
            sb.Append("{\"id\":").Append((long)h).Append(",\"x\":").Append(r.Left).Append(",\"y\":").Append(r.Top)
              .Append(",\"w\":").Append(w).Append(",\"h\":").Append(hh).Append('}');
            return true;
        }, IntPtr.Zero);
        sb.Append("]}");
        return sb.ToString();
    }
}
'@

Add-Type -TypeDefinition $src -Language CSharp | Out-Null

$out = [Console]::Out
[PetWinScan]::Run($IntervalMs, $ExcludePid)
while ($true) { Start-Sleep -Seconds 5 }