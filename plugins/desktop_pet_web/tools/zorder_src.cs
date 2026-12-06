/* 把桌宠窗口压到指定窗口下面（z-order），用来「躲到窗口后面」。
 * 用法：zorder.exe <自身hwnd> <目标hwnd>
 * 成功返回 0，失败返回 Win32 错误码。
 * 注意：自身窗口如果还带 WS_EX_TOPMOST，插到普通窗口后面不生效 ——
 * 调用前主进程要先 setAlwaysOnTop(false)。
 */
using System;
using System.Runtime.InteropServices;

class ZOrder
{
    [DllImport("user32.dll", SetLastError = true)]
    static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);

    const uint SWP_NOSIZE = 0x0001;
    const uint SWP_NOMOVE = 0x0002;
    const uint SWP_NOACTIVATE = 0x0010;

    static int Main(string[] args)
    {
        if (args.Length < 2) return 2;
        long self, target;
        if (!long.TryParse(args[0], out self)) return 3;
        if (!long.TryParse(args[1], out target)) return 4;
        if (self == 0 || target == 0) return 5;
        // hWndInsertAfter = target → 自身排在 target 之后，也就是被 target 盖住
        bool ok = SetWindowPos(new IntPtr(self), new IntPtr(target), 0, 0, 0, 0,
            SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE);
        return ok ? 0 : Marshal.GetLastWin32Error();
    }
}