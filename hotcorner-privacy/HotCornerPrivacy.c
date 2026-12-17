/*
 * HotCornerPrivacy - Windows privacy hot corner
 *
 * Move the mouse cursor into the bottom-left corner of the primary
 * monitor and keep it there briefly: every visible top-level window
 * disappears (minimized). Move it into the corner again to bring
 * the windows back. Toggle style, like a Mac hot corner.
 *
 * - Runs in the background with a system tray icon (right-click to exit).
 * - Multi-monitor: the corner is the bottom-left of the PRIMARY monitor.
 * - Taskbar and desktop are left alone.
 *
 * Build (mingw-w64):
 *   x86_64-w64-mingw32-gcc -O2 -mwindows -o HotCornerPrivacy.exe HotCornerPrivacy.c -lshell32 -luser32
 */

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shellapi.h>
#include <string.h>

#define WM_TRAYICON   (WM_APP + 1)
#define ID_TRAY_EXIT  1001
#define ID_TRAY_TOGGLE 1002
#define TIMER_ID      1
#define POLL_MS       50     /* cursor check interval */
#define DWELL_MS      250    /* how long the cursor must stay in the corner */
#define REARM_MS      500    /* cursor must stay OUT this long before re-arming */
#define CORNER_PX     4      /* corner zone size in pixels */

static HINSTANCE g_inst;
static HWND      g_hwnd;
static NOTIFYICONDATAA g_nid;
static BOOL      g_hidden = FALSE;      /* TRUE while windows are hidden */
static DWORD     g_cornerSince = 0;     /* tick when cursor entered corner, 0 = not in corner */
static DWORD     g_outSince = 0;        /* tick when cursor left corner, 0 = not out */
static BOOL      g_armed = TRUE;        /* must leave the corner before it can trigger again */

/* Windows we minimized, so we only restore those (not ones the user
 * had already minimized before). */
#define MAX_TRACKED 512
static HWND g_tracked[MAX_TRACKED];
static int  g_trackedCount = 0;

static BOOL IsShellWindow(HWND hwnd)
{
    char cls[64];
    if (!GetClassNameA(hwnd, cls, sizeof(cls))) return TRUE;
    return strcmp(cls, "Shell_TrayWnd") == 0        /* taskbar */
        || strcmp(cls, "Shell_SecondaryTrayWnd") == 0
        || strcmp(cls, "Progman") == 0              /* desktop */
        || strcmp(cls, "WorkerW") == 0
        || strcmp(cls, "Button") == 0;              /* start button */
}

static BOOL CALLBACK HideEnumProc(HWND hwnd, LPARAM lparam)
{
    (void)lparam;
    if (hwnd == g_hwnd) return TRUE;
    if (!IsWindowVisible(hwnd)) return TRUE;
    if (IsIconic(hwnd)) return TRUE;               /* already minimized */
    if (GetWindow(hwnd, GW_OWNER) != NULL) return TRUE; /* owned popups follow their owner */
    LONG ex = GetWindowLongA(hwnd, GWL_EXSTYLE);
    if (ex & WS_EX_TOOLWINDOW) return TRUE;
    if (IsShellWindow(hwnd)) return TRUE;

    if (g_trackedCount < MAX_TRACKED)
        g_tracked[g_trackedCount++] = hwnd;
    ShowWindow(hwnd, SW_MINIMIZE);
    return TRUE;
}

static void HideAllWindows(void)
{
    g_trackedCount = 0;
    EnumWindows(HideEnumProc, 0);
    g_hidden = TRUE;
}

static void RestoreAllWindows(void)
{
    for (int i = g_trackedCount - 1; i >= 0; i--) {
        HWND hwnd = g_tracked[i];
        if (IsWindow(hwnd) && IsIconic(hwnd))
            ShowWindow(hwnd, SW_RESTORE);
    }
    g_trackedCount = 0;
    g_hidden = FALSE;
}

static void ToggleWindows(void)
{
    if (g_hidden) RestoreAllWindows();
    else          HideAllWindows();
}

/* Bottom-left corner of the primary monitor. */
static BOOL CursorInCorner(void)
{
    POINT pt;
    if (!GetCursorPos(&pt)) return FALSE;
    int screenH = GetSystemMetrics(SM_CYSCREEN);
    return pt.x <= CORNER_PX - 1 && pt.y >= screenH - CORNER_PX;
}

static void CheckCorner(void)
{
    DWORD now = GetTickCount();
    if (!CursorInCorner()) {
        g_cornerSince = 0;
        if (!g_armed) {
            /* Re-arm only after the cursor stays out of the corner
             * for REARM_MS. A brief coordinate jump out and back
             * (seen under Wine) must not re-arm and re-trigger. */
            if (g_outSince == 0) {
                g_outSince = now;
            } else if (now - g_outSince >= REARM_MS) {
                g_armed = TRUE;
                g_outSince = 0;
            }
        }
        return;
    }
    g_outSince = 0;                   /* back in corner: cancel re-arm */
    if (!g_armed) return;             /* still parked in the corner */
    if (g_cornerSince == 0) {
        g_cornerSince = now;
        return;
    }
    if (now - g_cornerSince >= DWELL_MS) {
        g_armed = FALSE;              /* fire once per corner visit */
        g_cornerSince = 0;
        g_outSince = 0;
        ToggleWindows();
    }
}

static void ShowTrayMenu(void)
{
    HMENU menu = CreatePopupMenu();
    AppendMenuA(menu, MF_STRING, ID_TRAY_TOGGLE,
                g_hidden ? "Restore windows" : "Hide windows now");
    AppendMenuA(menu, MF_SEPARATOR, 0, NULL);
    AppendMenuA(menu, MF_STRING, ID_TRAY_EXIT, "Exit");
    POINT pt;
    GetCursorPos(&pt);
    SetForegroundWindow(g_hwnd);
    TrackPopupMenu(menu, TPM_RIGHTBUTTON, pt.x, pt.y, 0, g_hwnd, NULL);
    DestroyMenu(menu);
}

static LRESULT CALLBACK WndProc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam)
{
    switch (msg) {
    case WM_TIMER:
        if (wParam == TIMER_ID) CheckCorner();
        return 0;
    case WM_TRAYICON:
        if (lParam == WM_RBUTTONUP || lParam == WM_LBUTTONUP)
            ShowTrayMenu();
        return 0;
    case WM_COMMAND:
        if (LOWORD(wParam) == ID_TRAY_EXIT) {
            if (g_hidden) RestoreAllWindows();  /* never leave windows hidden */
            DestroyWindow(hwnd);
        } else if (LOWORD(wParam) == ID_TRAY_TOGGLE) {
            ToggleWindows();
        }
        return 0;
    case WM_DESTROY:
        KillTimer(hwnd, TIMER_ID);
        Shell_NotifyIconA(NIM_DELETE, &g_nid);
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcA(hwnd, msg, wParam, lParam);
}

int WINAPI WinMain(HINSTANCE inst, HINSTANCE prev, LPSTR cmd, int show)
{
    (void)prev; (void)cmd; (void)show;
    g_inst = inst;

    /* Single instance */
    HANDLE mutex = CreateMutexA(NULL, TRUE, "HotCornerPrivacyMutex");
    if (mutex && GetLastError() == ERROR_ALREADY_EXISTS)
        return 0;

    WNDCLASSA wc;
    memset(&wc, 0, sizeof(wc));
    wc.lpfnWndProc = WndProc;
    wc.hInstance = inst;
    wc.lpszClassName = "HotCornerPrivacyClass";
    RegisterClassA(&wc);

    g_hwnd = CreateWindowExA(0, wc.lpszClassName, "HotCornerPrivacy",
                             WS_OVERLAPPED, 0, 0, 0, 0,
                             NULL, NULL, inst, NULL);
    if (!g_hwnd) return 1;
    /* window is never shown: background only */

    memset(&g_nid, 0, sizeof(g_nid));
    g_nid.cbSize = sizeof(g_nid);
    g_nid.hWnd = g_hwnd;
    g_nid.uID = 1;
    g_nid.uFlags = NIF_ICON | NIF_MESSAGE | NIF_TIP;
    g_nid.uCallbackMessage = WM_TRAYICON;
    g_nid.hIcon = LoadIconA(NULL, IDI_APPLICATION);
    lstrcpynA(g_nid.szTip,
              "HotCornerPrivacy - bottom-left corner hides/restores windows",
              sizeof(g_nid.szTip));
    Shell_NotifyIconA(NIM_ADD, &g_nid);

    SetTimer(g_hwnd, TIMER_ID, POLL_MS, NULL);

    MSG msg;
    while (GetMessageA(&msg, NULL, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageA(&msg);
    }
    if (mutex) CloseHandle(mutex);
    return 0;
}
