#!/usr/bin/env python3
"""
shc_07_crashlog.py - crash.log (ShuiCastK)。06 の後に適用する

  プログラムが落ちた (処理されない例外) とき、原因の手がかりを exe と同じ場所の crash.log に追記する。
  (exe の場所に書けないときは、一時フォルダの crash.log)

  書く内容
    * 時刻、exe の場所、ビルドの印 (build timestamp。.map ファイルの先頭の Timestamp と同じ値)
    * 例外の種類 (0xC0000005 など) と、落ちた場所 (モジュール名+オフセット)
    * 読み書きしようとしたアドレス (アクセス違反のとき)、レジスタ (32bit のみ)
    * スタックの呼び出し履歴の候補 (復帰アドレスらしい値を最大40件。推定なので多少ずれることがある)
  動作
    * Windows 標準の「動作を停止しました」の表示は今までどおり出る (動作は変えない)。以前に付いていた
      例外フィルターがあれば、先にそれを呼ぶ
    * 1MB を超えたら crash.log.old に回す
    * 設定・配信・録音の処理には触れない。起動処理 (InitInstance) の最初に1行足すだけ
    * 動作確認用: exe を「/crashtest」を付けて起動すると、わざと落ちて crash.log が書かれる (通常は使わない)
  限界
    * 落ちない異常終了 (STACK_BUFFER_OVERRUN の即時終了、タスクマネージャーでの強制終了) は書かれない
    * 関数名に直すには、同じビルドの .map ファイルが要る (workflow が別の成果物として保存する)

使い方:  python tools/shc_07_crashlog.py trunk
冪等。アンカーが見つからなければエラーで停止。
"""

import patchlib as P

TAG = "shuicast_crashlog"
P.init(TAG)
from patchlib import sub_once  # noqa: E402

MARK = TAG + ": crashlog"

CODE = r'''/* @@M@@: crash.log. When the program crashes (an unhandled exception), the cause is appended to crash.log next to the exe
 * (or in the temp folder when that is not writable). Windows still shows its usual crash dialog afterwards: the filter
 * returns EXCEPTION_CONTINUE_SEARCH, and a filter installed earlier is called first. Plain C on purpose (no new, no CString,
 * no C++ objects), so it keeps working when the heap or the stack is damaged. 32-bit (x86) only for the register dump. */
#include <stdarg.h>

static char							s_crashBuf[24576];
static int							s_crashLen;
static volatile LONG				s_crashBusy;
static DWORD						s_crashStartTick;
static LPTOP_LEVEL_EXCEPTION_FILTER	s_crashPrev;
static DWORD						s_crashTid;			/* the thread that crashed */
static DWORD						s_crashStackBase;	/* and the top of its stack */

static void crashAdd(const char *fmt, ...)
{
	char	line[1200];
	va_list	ap;
	int		n;

	va_start(ap, fmt);
	n = wvsprintfA(line, fmt, ap);
	va_end(ap);
	if (n <= 0) return;
	if (s_crashLen + n >= (int) sizeof(s_crashBuf)) n = (int) sizeof(s_crashBuf) - 1 - s_crashLen;
	if (n <= 0) return;
	CopyMemory(s_crashBuf + s_crashLen, line, n);
	s_crashLen += n;
	s_crashBuf[s_crashLen] = '\000';
}

/* "module.dll+0xOFFSET (base 0xBASE)" for an address inside a loaded module, otherwise just the address */
static void crashWhere(DWORD addr, char *out)
{
	MEMORY_BASIC_INFORMATION	mbi;
	char						path[MAX_PATH];
	const char					*name;
	int							i;

	if (VirtualQuery((LPCVOID) (DWORD_PTR) addr, &mbi, sizeof(mbi)) && mbi.State == MEM_COMMIT && mbi.Type == MEM_IMAGE && mbi.AllocationBase) {
		path[0] = path[MAX_PATH - 1] = '\000';
		if (GetModuleFileNameA((HMODULE) mbi.AllocationBase, path, MAX_PATH) && path[0]) {
			name = path;
			for (i = 0; path[i]; i++) {
				if (path[i] == '\\') name = path + i + 1;
			}
			wsprintfA(out, "%s+0x%X (base 0x%08X)", name, addr - (DWORD) (DWORD_PTR) mbi.AllocationBase, (DWORD) (DWORD_PTR) mbi.AllocationBase);
			return;
		}
	}
	wsprintfA(out, "0x%08X", addr);
}

/* does this value look like a return address (code in a module, right after a call instruction)? */
static int crashIsReturnAddress(DWORD v)
{
	MEMORY_BASIC_INFORMATION	mbi;
	const unsigned char			*c = (const unsigned char *) (DWORD_PTR) v;

	if (v < 0x10000) return 0;
	if (!VirtualQuery(c, &mbi, sizeof(mbi))) return 0;
	if (mbi.State != MEM_COMMIT || mbi.Type != MEM_IMAGE) return 0;
	if (!(mbi.Protect & (PAGE_EXECUTE | PAGE_EXECUTE_READ | PAGE_EXECUTE_READWRITE | PAGE_EXECUTE_WRITECOPY))) return 0;
	if ((DWORD) (DWORD_PTR) mbi.BaseAddress + 6 > v) return 0;		/* the 6 bytes before must be readable */
	if (c[-5] == 0xE8) return 1;									/* call rel32 */
	if (c[-6] == 0xFF && (c[-5] == 0x15 || (c[-5] & 0xF8) == 0x90)) return 1;	/* call [abs] / call [reg+disp32] */
	if (c[-3] == 0xFF && (c[-2] & 0xF8) == 0x50) return 1;			/* call [reg+disp8] */
	if (c[-2] == 0xFF && ((c[-1] & 0xF8) == 0xD0 || (c[-1] & 0xF8) == 0x10)) return 1;	/* call reg / call [reg] */
	return 0;
}

static void crashStack(DWORD esp)
{
	DWORD	top = s_crashStackBase;
	DWORD	*p = (DWORD *) (DWORD_PTR) (esp & ~3u);
	DWORD	*end;
	int		found = 0;
	char	where[460];

	if (top <= esp || top - esp > 0x4000) top = esp + 0x4000;
	end = (DWORD *) (DWORD_PTR) (top & ~3u);
	__try {
		for (; p < end && found < 40; p++) {
			DWORD v = *p;
			if (crashIsReturnAddress(v)) {
				crashWhere(v, where);
				crashAdd("  [esp+0x%X] %s\r\n", (DWORD) ((DWORD_PTR) p - esp), where);
				found++;
			}
		}
	}
	__except (EXCEPTION_EXECUTE_HANDLER) {
		crashAdd("  (reading the stack failed)\r\n");
	}
	if (!found) crashAdd("  (nothing found)\r\n");
}

static const char *crashCodeName(DWORD code)
{
	switch (code) {
	case 0xC0000005: return "ACCESS_VIOLATION";
	case 0xC00000FD: return "STACK_OVERFLOW";
	case 0xC0000094: return "INT_DIVIDE_BY_ZERO";
	case 0xC0000096: return "PRIV_INSTRUCTION";
	case 0xC000001D: return "ILLEGAL_INSTRUCTION";
	case 0xC0000374: return "HEAP_CORRUPTION";
	case 0xC0000409: return "STACK_BUFFER_OVERRUN";
	case 0xC0000025: return "NONCONTINUABLE_EXCEPTION";
	case 0xC000008C: return "ARRAY_BOUNDS_EXCEEDED";
	case 0xC0000006: return "IN_PAGE_ERROR";
	case 0xE06D7363: return "C++ exception that nobody caught";
	case 0x80000003: return "BREAKPOINT";
	}
	return "";
}

static DWORD crashBuildStamp(void)
{
	const unsigned char			*base = (const unsigned char *) GetModuleHandleA(NULL);
	const IMAGE_DOS_HEADER		*dos = (const IMAGE_DOS_HEADER *) base;
	const IMAGE_NT_HEADERS		*nt;

	if (!base || dos->e_magic != IMAGE_DOS_SIGNATURE) return 0;
	nt = (const IMAGE_NT_HEADERS *) (base + dos->e_lfanew);
	if (nt->Signature != IMAGE_NT_SIGNATURE) return 0;
	return nt->FileHeader.TimeDateStamp;
}

/* try the exe folder first, then the temp folder */
static void crashWrite(void)
{
	char						path[MAX_PATH + 32];
	char						oldPath[MAX_PATH + 40];
	WIN32_FILE_ATTRIBUTE_DATA	ad;
	HANDLE						h;
	DWORD						done = 0;
	int							pass, i, cut;

	for (pass = 0; pass < 2; pass++) {
		if (pass == 0) {
			path[MAX_PATH] = '\000';
			if (!GetModuleFileNameA(NULL, path, MAX_PATH)) continue;
			path[MAX_PATH] = '\000';
			cut = -1;
			for (i = 0; path[i]; i++) {
				if (path[i] == '\\') cut = i;
			}
			if (cut < 0) continue;
			path[cut + 1] = '\000';
		}
		else {
			if (!GetTempPathA(MAX_PATH, path)) return;
		}
		lstrcatA(path, "crash.log");
		if (GetFileAttributesExA(path, GetFileExInfoStandard, &ad) && ad.nFileSizeHigh == 0 && ad.nFileSizeLow > 1000000) {
			lstrcpyA(oldPath, path);
			lstrcatA(oldPath, ".old");
			MoveFileExA(path, oldPath, MOVEFILE_REPLACE_EXISTING);
		}
		h = CreateFileA(path, FILE_APPEND_DATA, FILE_SHARE_READ, NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
		if (h == INVALID_HANDLE_VALUE) continue;
		WriteFile(h, s_crashBuf, (DWORD) s_crashLen, &done, NULL);
		CloseHandle(h);
		return;
	}
}

static void crashReport(EXCEPTION_POINTERS *ep)
{
	SYSTEMTIME			st;
	char				exePath[MAX_PATH];
	char				where[460];
	EXCEPTION_RECORD	*er;
	DWORD				code;

	s_crashLen = 0;
	s_crashBuf[0] = '\000';
	if (!ep || !ep->ExceptionRecord) return;
	er = ep->ExceptionRecord;
	code = er->ExceptionCode;
	GetLocalTime(&st);
	exePath[0] = exePath[MAX_PATH - 1] = '\000';
	GetModuleFileNameA(NULL, exePath, MAX_PATH);
	crashAdd("==== crash %04d-%02d-%02d %02d:%02d:%02d ====\r\n", (int) st.wYear, (int) st.wMonth, (int) st.wDay, (int) st.wHour, (int) st.wMinute, (int) st.wSecond);
	crashAdd("program: @@APP@@\r\n");
	crashAdd("exe: %s\r\n", exePath);
	crashAdd("build timestamp: 0x%08X (the same value is at the top of the .map file)\r\n", crashBuildStamp());
	crashAdd("running for: %u s, thread id: %u\r\n", (unsigned int) ((GetTickCount() - s_crashStartTick) / 1000), (unsigned int) s_crashTid);
	crashAdd("exception: 0x%08X %s\r\n", code, crashCodeName(code));
	crashWhere((DWORD) (DWORD_PTR) er->ExceptionAddress, where);
	crashAdd("at: %s\r\n", where);
	if (code == 0xC0000005 && er->NumberParameters >= 2) {
		crashAdd("access violation: %s address 0x%08X\r\n", er->ExceptionInformation[0] == 0 ? "reading" : (er->ExceptionInformation[0] == 1 ? "writing" : "executing"), (DWORD) er->ExceptionInformation[1]);
	}
#ifdef _M_IX86
	if (ep->ContextRecord) {
		CONTEXT *cx = ep->ContextRecord;
		crashAdd("EAX=%08X EBX=%08X ECX=%08X EDX=%08X\r\n", cx->Eax, cx->Ebx, cx->Ecx, cx->Edx);
		crashAdd("ESI=%08X EDI=%08X EBP=%08X ESP=%08X\r\n", cx->Esi, cx->Edi, cx->Ebp, cx->Esp);
		crashAdd("EIP=%08X EFLAGS=%08X\r\n", cx->Eip, cx->EFlags);
		crashAdd("stack (return address candidates, newest first):\r\n");
		crashStack(cx->Esp);
	}
#endif
	crashAdd("\r\n");
	crashWrite();
}

/* a stack overflow leaves almost no stack: write the log from a new thread instead */
static DWORD WINAPI crashThread(LPVOID arg)
{
	crashReport((EXCEPTION_POINTERS *) arg);
	return 0;
}

static LONG WINAPI CrashLogFilter(EXCEPTION_POINTERS *ep)
{
	LONG	result = EXCEPTION_CONTINUE_SEARCH;
	HANDLE	th;

	if (InterlockedExchange(&s_crashBusy, 1) != 0) return EXCEPTION_CONTINUE_SEARCH;
	s_crashTid = GetCurrentThreadId();
	s_crashStackBase = (DWORD) (DWORD_PTR) ((NT_TIB *) NtCurrentTeb())->StackBase;
	if (ep && ep->ExceptionRecord && ep->ExceptionRecord->ExceptionCode == 0xC00000FD) {
		th = CreateThread(NULL, 0, crashThread, ep, 0, NULL);
		if (th) {
			WaitForSingleObject(th, 10000);
			CloseHandle(th);
		}
	}
	else {
		crashReport(ep);
	}
	if (s_crashPrev && s_crashPrev != CrashLogFilter) result = s_crashPrev(ep);
	InterlockedExchange(&s_crashBusy, 0);
	return result;
}

/* cmdLine: the command line without the exe name. "/crashtest" makes the program crash on purpose (to check crash.log) */
static void CrashLogInstall(const char *cmdLine)
{
	s_crashStartTick = GetTickCount();
	s_crashPrev = SetUnhandledExceptionFilter(CrashLogFilter);
	if (cmdLine) {
		while (*cmdLine == ' ') cmdLine++;
		if (lstrcmpiA(cmdLine, "/crashtest") == 0) {
			*(volatile int *) 0 = 1;
		}
	}
}

'''


def fix_app(t):
    if MARK in t:
        return t
    t = sub_once(
        t,
        r"(?m)^BOOL CShuiCastStandaloneApp::InitInstance\(\)\n",
        lambda m: CODE.replace("@@M@@", MARK).replace("@@APP@@", "ShuiCastK") + m.group(0),
        "shuicast/shuicast_standalone.cpp InitInstance (code)",
    )
    return sub_once(
        t,
        r"(BOOL CShuiCastStandaloneApp::InitInstance\(\)\n\{\n)",
        lambda m: m.group(1) + "\tCrashLogInstall(m_lpCmdLine);   /* " + MARK + " */\n",
        "shuicast/shuicast_standalone.cpp InitInstance (call)",
    )


P.patch_all([
    ("shuicast/shuicast_standalone.cpp", [fix_app]),
])

print(TAG + ": done")
