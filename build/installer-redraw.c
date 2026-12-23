/*
 * installer-redraw: runs Backblaze's installer, and has it draw its window
 * again after Wine has wiped it.
 *
 *     wine installer-redraw.exe bzdoinstall.exe -doinstall C:\bzextract
 *
 * The installer moves its email box while it paints its first screen. Windows
 * erases the spot the box leaves at once, before the picture goes up. Wine
 * (seen in 11.0, 11.23 and 12.0-rc3) puts that erase off until the installer
 * has finished painting, and then wipes the picture with it. Most of the window
 * stayed white, without the labels or the Next button. The next paint comes out
 * right, because nothing moves by then, but nothing asks for one.
 *
 * So this asks for one whenever a control has moved, appeared or gone. It asks
 * more than once, because a request that arrives during a paint is lost.
 *
 * It ends when the installer does, with the installer's exit code, or with 1 if
 * the installer could not be started.
 */
#include <windows.h>

#define LOOK_EVERY_MS 250
#define PAINTS_PER_CHANGE 4

static DWORD installer;         /* its process ID */
static unsigned int layout;     /* a checksum of where its controls are */

static void add(LONG value)
{
    layout = (layout ^ (unsigned int)value) * 16777619u;
}

static BOOL CALLBACK add_control(HWND control, LPARAM window)
{
    RECT r = {0};

    /* Relative to the window, so that dragging the window changes nothing. */
    GetWindowRect(control, &r);
    MapWindowPoints(NULL, (HWND)window, (POINT *)&r, 2);
    add(r.left);
    add(r.top);
    add(r.right);
    add(r.bottom);
    add(IsWindowVisible(control));
    return TRUE;
}

static BOOL CALLBACK visit(HWND window, LPARAM paint)
{
    DWORD owner = 0;

    GetWindowThreadProcessId(window, &owner);
    if (owner != installer) return TRUE;
    if (paint) RedrawWindow(window, NULL, NULL, RDW_INVALIDATE | RDW_NOCHILDREN);
    else EnumChildWindows(window, add_control, (LPARAM)window);
    return TRUE;
}

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE previous, LPWSTR command, int show)
{
    STARTUPINFOW startup = { .cb = sizeof(startup) };
    PROCESS_INFORMATION process;
    unsigned int seen = 0;
    int paints = 0;
    DWORD code = 1;

    (void)instance, (void)previous, (void)show;
    if (!CreateProcessW(NULL, command, NULL, NULL, TRUE, 0, NULL, NULL, &startup, &process)) return 1;
    installer = process.dwProcessId;

    while (WaitForSingleObject(process.hProcess, LOOK_EVERY_MS) == WAIT_TIMEOUT)
    {
        layout = 0;
        EnumWindows(visit, FALSE);
        if (layout != seen) paints = PAINTS_PER_CHANGE;
        seen = layout;
        if (paints > 0 && paints--) EnumWindows(visit, TRUE);
    }
    GetExitCodeProcess(process.hProcess, &code);
    return code;
}
