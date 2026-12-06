// winscan_src.cs —— 顶层窗口矩形枚举器（独立进程，给桌宠「坐窗口」用）
//
// 刻意做成独立 exe 而不是 .ps1：PowerShell 宿主会把 stdout 包成自己的 TextWriter，
// 高频写会被缓冲/丢帧，实测 30ms 一拍只出得了 8~10 行/秒，跟随一定拖尾。
// 编译：csc /nologo /target:exe /out:winscan.exe winscan_src.cs（main.js 首次运行时自动做）
//
//   winscan.exe [intervalMs] [excludePid]
//
// 每 intervalMs 毫秒往 stdout 打一行 JSON：
//   {"t":1712345,"wins":[{"id":6950658,"x":0,"y":0,"w":1920,"h":1040}, ...]}
// 只读，不动任何窗口：不激活、不移动、不发消息。
using System;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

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
    // 默认定时器精度 15.6ms，Sleep(30) 实际会落在 31/47ms 上来回跳；提到 1ms 节拍才稳
    [DllImport("winmm.dll")] static extern uint timeBeginPeriod(uint ms);
    [DllImport("winmm.dll")] static extern uint timeEndPeriod(uint ms);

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

    static int s_interval;   // 可运行时调整：stdin 写一行毫秒数即可（藏身时调快、平时调慢，省 CPU）

    public static int Main(string[] args)
    {
        int intervalMs = args.Length > 0 ? int.Parse(args[0]) : 60;
        int excludePid = args.Length > 1 ? int.Parse(args[1]) : 0;
        if (intervalMs < 5) intervalMs = 5;
        s_interval = intervalMs;

        var ctrl = new Thread(() =>
        {
            try
            {
                string line;
                while ((line = Console.In.ReadLine()) != null)
                {
                    int v;
                    if (int.TryParse(line.Trim(), out v) && v >= 5 && v <= 500) s_interval = v;
                }
            }
            catch { }
        });
        ctrl.IsBackground = true;
        ctrl.Start();

        var os = Console.OpenStandardOutput();
        var enc = new UTF8Encoding(false);
        timeBeginPeriod(1);
        while (true)
        {
            try
            {
                var bytes = enc.GetBytes(Scan(excludePid) + "\n");
                os.Write(bytes, 0, bytes.Length);
                os.Flush();
            }
            catch { break; }   // 管道断了（父进程没了）：立刻退出，别留成僵尸进程一直空转
            Thread.Sleep(s_interval);
        }
        timeEndPeriod(1);
        return 0;
    }
}