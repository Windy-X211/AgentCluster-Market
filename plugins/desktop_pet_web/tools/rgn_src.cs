// 给 Electron 窗口设「窗口区域」（SetWindowRgn）——Electron 本身没有这个 API。
// 用法：rgn.exe <hwnd十进制> reset
//       rgn.exe <hwnd十进制> x,y,w,h [x,y,w,h ...]
// 坐标是「窗口坐标、物理像素」，由主进程按 scaleFactor 换算好再传进来。
using System;
using System.Runtime.InteropServices;

class Rgn
{
    [DllImport("user32.dll")]
    static extern int SetWindowRgn(IntPtr hWnd, IntPtr hRgn, bool bRedraw);
    [DllImport("gdi32.dll")]
    static extern IntPtr CreateRectRgn(int l, int t, int r, int b);
    [DllImport("gdi32.dll")]
    static extern int CombineRgn(IntPtr dst, IntPtr s1, IntPtr s2, int mode);
    [DllImport("gdi32.dll")]
    static extern bool PtInRegion(IntPtr hrgn, int x, int y);
    [DllImport("gdi32.dll")]
    static extern bool DeleteObject(IntPtr o);
    [DllImport("user32.dll")]
    static extern bool RedrawWindow(IntPtr h, IntPtr r, IntPtr rg, uint flags);
    [DllImport("user32.dll")]
    static extern int GetWindowRgn(IntPtr hWnd, IntPtr hRgn);
    [DllImport("gdi32.dll")]
    static extern int GetRgnBox(IntPtr hrgn, out RECT box);
    [DllImport("user32.dll")]
    static extern bool GetWindowRect(IntPtr h, out RECT r);

    [StructLayout(LayoutKind.Sequential)]
    struct RECT { public int L, T, R, B; }

    const uint RDW = 0x1 | 0x4 | 0x80 | 0x400;   // INVALIDATE|ERASE|ALLCHILDREN|FRAME（不带 UPDATENOW：那是同步 SendMessage，会和 Electron 主线程死锁）
    const int RGN_OR = 2;

    static int Main(string[] a)
    {
        if (a.Length < 2) { Console.WriteLine("bad args"); return 2; }
        long h;
        if (!long.TryParse(a[0], out h)) { Console.WriteLine("bad hwnd"); return 2; }
        IntPtr hwnd = new IntPtr(h);

        if (a[1] == "probe")
        {
            RECT wr;
            GetWindowRect(hwnd, out wr);
            IntPtr tmp = CreateRectRgn(0, 0, 1, 1);
            int kind = GetWindowRgn(hwnd, tmp);
            RECT box;
            int okBox = GetRgnBox(tmp, out box);
            DeleteObject(tmp);
            Console.WriteLine("win=" + wr.L + "," + wr.T + "," + (wr.R - wr.L) + "," + (wr.B - wr.T)
                + " kind=" + kind + " box=" + (okBox > 0 ? box.L + "," + box.T + "," + box.R + "," + box.B : "none"));
            return 0;
        }

        if (a[1] == "hit")
        {
            // 自检用：rgn.exe <hwnd> hit x,y[,x,y ...] → 打印每个点在不在区域里（窗口坐标、物理像素）
            IntPtr tmp = CreateRectRgn(0, 0, 1, 1);
            int kind = GetWindowRgn(hwnd, tmp);
            if (kind == 0) { Console.WriteLine("no region"); return 1; }
            var sb = new System.Text.StringBuilder();
            for (int i = 2; i < a.Length; i++)
            {
                string[] p = a[i].Split(',');
                int x = int.Parse(p[0]), y = int.Parse(p[1]);
                bool inR = PtInRegion(tmp, x, y);
                if (sb.Length > 0) sb.Append(' ');
                sb.Append(x).Append(',').Append(y).Append('=').Append(inR ? "in" : "out");
            }
            DeleteObject(tmp);
            Console.WriteLine(sb.ToString());
            return 0;
        }

        if (a[1] == "reset")
        {
            int r0 = SetWindowRgn(hwnd, IntPtr.Zero, true);
            RedrawWindow(hwnd, IntPtr.Zero, IntPtr.Zero, RDW);
            Console.WriteLine(r0 != 0 ? "ok reset" : "fail reset");
            return r0 != 0 ? 0 : 1;
        }

        IntPtr total = IntPtr.Zero;
        for (int i = 1; i < a.Length; i++)
        {
            string[] p = a[i].Split(',');
            if (p.Length != 4) { Console.WriteLine("bad rect " + a[i]); return 3; }
            int x = int.Parse(p[0]), y = int.Parse(p[1]), w = int.Parse(p[2]), hh = int.Parse(p[3]);
            if (w <= 0 || hh <= 0) { Console.WriteLine("empty rect " + a[i]); return 3; }
            IntPtr rr = CreateRectRgn(x, y, x + w, y + hh);
            if (total == IntPtr.Zero) total = rr;
            else { CombineRgn(total, total, rr, RGN_OR); DeleteObject(rr); }
        }
        if (total == IntPtr.Zero) { Console.WriteLine("no region"); return 4; }

        int ok = SetWindowRgn(hwnd, total, true);
        // 成功时 region 归系统所有，不能再 DeleteObject；失败才回收
        if (ok == 0) { DeleteObject(total); Console.WriteLine("fail"); return 1; }
        RedrawWindow(hwnd, IntPtr.Zero, IntPtr.Zero, RDW);
        Console.WriteLine("ok");
        return 0;
    }
}