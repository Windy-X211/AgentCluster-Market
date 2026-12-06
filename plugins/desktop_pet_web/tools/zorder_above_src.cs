/* 把桌宠窗口排到指定目标窗口的【上一层】（z-order），用于「坐窗口 / 躲窗口边」时
 * 摘掉全局置顶后，仍压在目标窗口之上、又不盖住别的普通窗口。
 * 用法：zorder_above.exe <自身hwnd> <目标hwnd>
 * 成功返回 0，失败返回 Win32 错误码。
 *
 * SetWindowPos 的 hWndInsertAfter 语义：该句柄窗口排在被定位窗口【前面（之上）】，
 * 被定位窗口插到它下面。所以要让 self 在 target 之上一层：
 *   取 target 在 z-order 里的上邻 GW_HWNDPREV，把 self 插到上邻下面、target 上面；
 *   target 已是顶层（无上邻）时直接排到 HWND_TOP。
 * 注意：调用前主进程必须先 setAlwaysOnTop(false)——带 WS_EX_TOPMOST 时普通层排序不生效。
 */
using System;
using System.Runtime.InteropServices;

class ZOrderAbove
{
    [DllImport("user32.dll", SetLastError = true)]
    static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);

    [DllImport("user32.dll", SetLastError = true)]
    static extern IntPtr GetWindow(IntPtr hWnd, uint uCmd);

    const uint SWP_NOSIZE = 0x0001;
    const uint SWP_NOMOVE = 0x0002;
    const uint SWP_NOACTIVATE = 0x0010;
    const uint GW_HWNDPREV = 3;
    static readonly IntPtr HWND_TOP = new IntPtr(0);

    static int Main(string[] args)
    {
        if (args.Length < 2) return 2;
        long self, target;
        if (!long.TryParse(args[0], out self)) return 3;
        if (!long.TryParse(args[1], out target)) return 4;
        if (self == 0 || target == 0) return 5;

        IntPtr hSelf = new IntPtr(self);
        IntPtr hTarget = new IntPtr(target);
        IntPtr hPrev = GetWindow(hTarget, GW_HWNDPREV);
        IntPtr hAfter = hPrev == IntPtr.Zero ? HWND_TOP : hPrev;

        bool ok = SetWindowPos(hSelf, hAfter, 0, 0, 0, 0,
            SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE);
        return ok ? 0 : Marshal.GetLastWin32Error();
    }
}
