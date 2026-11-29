#!/usr/bin/env python3
"""
shc_06_fixes.py - 追加の修正 (ShuiCast)。05 の後に適用する

  1. Comment    接続中も Comment を編集できる (配信には送らない)
  2. 証明書     保存した指紋と違う証明書が来たら、新しい証明書を信頼するか確認する (標準は「いいえ」)
  3. AAC        一時バッファを広げ、上限を超えて書かない
  4. AAC+       エンコーダー削除時に、DLL を解放する前に部品を解放する
  5. AAC+       設定フォルダのパスが長くても ini のパスがあふれない
  6. メーター    起動時、メーターの準備前に録音の音量を渡さない
  7. 一覧        起動・追加・削除・並び替えの直後にチェックと各列を表示する
  8. Mount      Mount 列を設定の値で埋める
  9. コピー      右クリックメニュー Copy でエンコーダー設定を複製する

使い方:  python tools/shc_06_fixes.py trunk
冪等。アンカーが見つからなければエラーで停止。
"""

import re

import patchlib as P

TAG = "shuicast_fixes"
P.init(TAG)
from patchlib import sub_once, sub_n, patch_file, c_wide  # noqa: E402


# 1. Comment は接続中も編集できる
def fix_comment(t):
    mark = TAG + ": comment"
    if mark in t:
        return t
    return sub_once(
        t,
        r"[ \t]*/\* shuicast_ui: comment: locked while connected[^\n]*\n[ \t]*\{\n(?:[^\n]*\n){2}[ \t]*\}\n",
        lambda m: "\t/* " + mark + ": the comment stays editable while connected */\n",
        "comment lock",
    )


# 2. 保存した指紋と違う証明書
CHANGED_MSG = (
    "保存してある証明書と違う証明書が届きました。\n\n"
    "サーバー: %ls\n保存した指紋:\n%ls\n今回の指紋:\n%ls\n\n"
    "サーバーの証明書を更新した場合は変わります。心当たりがない場合は、偽のサーバーの可能性があるので「いいえ」を選んでください。\n\n"
    "新しい証明書を信頼して、以後この証明書だけを許可しますか？"
)


def fix_cert(t):
    mark = TAG + ": cert"
    if mark in t:
        return t
    # no more silent refusal: only log, then ask like the first time (but with the old fingerprint shown)
    t = sub_once(
        t,
        r"(if \(g->m_TLSPinned\[0\] != '\\000'\) \{\n[^\n]*LOG_ERROR[^\n]*\n)[ \t]*return 0;\n",
        lambda m: m.group(1).replace("To trust a new certificate, delete ServerTLSTrustedCert in the config file.", "Asking whether to trust it."),
        "cert pinned",
    )
    new = (
        "\t/* " + mark + ": a different certificate than the trusted one */\n"
        "\tif (g->m_TLSPinned[0] != '\\000') {\n"
        "\t\tWCHAR\twold[100];\n"
        "\t\tMultiByteToWideChar(CP_ACP, 0, g->m_TLSPinned, -1, wold, 99);\n"
        "\t\twold[99] = 0;\n"
        '\t\t_snwprintf(msg, 1499, L"' + c_wide(CHANGED_MSG) + '", whost, wold, wfp);\n'
        "\t\tmsg[1499] = 0;\n"
        "\t}\n"
    )
    return sub_once(t, r"(?m)^[ \t]*answer = MessageBoxW\(", lambda m: new + m.group(0), "cert message")


# 3. AAC の一時バッファ
def fix_fifo(t):
    mark = TAG + ": fifo"
    if mark in t:
        return t
    t = sub_once(t, r"(m_AACSamplesInput \* sizeof\(\s*float\s*\) \* )16\b",
                 lambda m: m.group(1) + "64 /* " + mark + " */", "fifo size")
    return sub_once(t, r"for\s*\(\s*int i = 0; i < numsamples; i\+\+\s*\)(?=\s*\{\s*m_AACFIFO\[currentFIFO\])",
                    lambda m: "for (int i = 0; i < numsamples && currentFIFO < (int) (m_AACSamplesInput * 64); i++)", "fifo limit")


# 4. 削除時の AAC+ 部品の解放
def fix_release(t):
    mark = TAG + ": release"
    if mark in t:
        return t
    new = (
        "#if HAVE_AACP\n"
        "    // " + mark + ": the object lives in the DLL, so delete it before the DLL is freed\n"
        "    if ( m_AACPEncoder )\n    {\n        delete m_AACPEncoder;\n        m_AACPEncoder = NULL;\n    }\n"
        "#endif\n"
    )
    return sub_once(t, r"(CEncoder::~CEncoder \(\)(?s:.*?)pthread_mutex_destroy\( &m_Mutex \);\n)",
                    lambda m: m.group(1) + new, "destructor")


# 5. 長いフォルダ名
def fix_ini_path(t):
    mark = TAG + ": ini path"
    if mark in t:
        return t
    return sub_n(
        t,
        r'wsprintf\(conf_file, ("%s\\\\shuicast_(?:fh)?aacp_%d\.ini"), defaultConfigDir, encoderNumber\);',
        lambda m: "_snprintf(conf_file, sizeof(conf_file) - 1, " + m.group(1) + ", defaultConfigDir, encoderNumber);   // " + mark,
        "ini path", count=2,
    )


# 一覧: 起動・追加・削除・並び替えの直後に、チェックと各列を埋める (1秒のタイマーを待たない)
def fix_list(t):
    mark = TAG + ": list"
    if mark in t:
        return t

    def call(m):
        return m.group(1) + "UpdateExtraColumns();   /* " + mark + " */\n"

    # startup
    t = sub_once(t, r"shuicast_init\(\s*gEncoders\[i\]\s*\);\n[ \t]*\}\n(?=\s*int\s+count = 0;)",
                 lambda m: m.group(0) + "\n    UpdateExtraColumns();   /* " + mark + " */\n", "list startup")
    # add
    t = sub_once(t, r"(?m)^([ \t]*)shuicast_init\(\s*gEncoders\[orig_index\]\s*\);\n",
                 lambda m: m.group(0) + call(m), "list add")
    # delete
    t = sub_once(t, r"(?m)^([ \t]*)gMain\.DecNumEncoders\(\);[^\n]*\n[ \t]*for\s*\([^\n]*\n(?:[ \t]*\{\n)?[ \t]*shuicast_init\(\s*gEncoders\[i\]\s*\);\n[ \t]*\}\n",
                 lambda m: m.group(0) + call(m), "list delete")
    # move up / down
    return sub_once(t, r"(?m)^([ \t]*)(?=m_Encoders\.SetItemState\(b, LVIS_SELECTED)",
                    lambda m: m.group(1) + "UpdateExtraColumns();   /* " + mark + " */\n" + m.group(1), "list move")


# Mount 列も、ほかの列と同じように設定の値で埋める (状態の通知が来るまで空欄だった)
def fix_mount(t):
    mark = TAG + ": mount"
    if mark in t:
        return t
    return sub_once(
        t,
        r"(void CMainWindow::UpdateExtraColumns\(\) \{\n(?:[^\n}]*\n)*?[ \t]*if \(gEncoders\[i\] == NULL\) \{\n[ \t]*continue;\n[ \t]*\}\n)",
        lambda m: m.group(1) + "\t\tif (m_Encoders.GetItemText(i, 2) != gEncoders[i]->m_Mountpoint) {   /* " + mark + " */\n"
        "\t\t\tm_Encoders.SetItemText(i, 2, gEncoders[i]->m_Mountpoint);\n\t\t}\n",
        "mount column",
    )


# メーターの準備ができるまで、録音の音量をメーターに渡さない
def fix_meter(t):
    mark = TAG + ": meter"
    if mark in t:
        return t
    t = sub_once(
        t,
        r"(?m)^void CMainWindow::UpdatePeak\s*\([^\n]*\)\n\{\n",
        lambda m: "/* " + mark + ": recording starts before the level meter is created */\n"
        "static volatile LONG\ts_peakReady = 0;\n\n" + m.group(0) + "    if ( !s_peakReady ) return;\n",
        "meter guard",
    )
    return sub_once(
        t,
        r"(?m)^([ \t]*)s_meterReady = true;\n",
        lambda m: m.group(0) + m.group(1) + "InterlockedExchange( &s_peakReady, 1 );   // " + mark + "\n",
        "meter ready",
    )


COPY_NAMES = {"@COUNT@": "gMain.GetNumEncoders()", "@ENC@": "gEncoders", "@NAME@": "m_ServName", "@CFG@": "m_ConfigFileName",
              "@DEFCFG@": "shuicast", "@WRITE@": "gEncoders[n]->WriteConfigFile()", "@INIT@": "shuicast_init"}

# エンコーダー設定のコピー (右クリックメニュー Copy)
COPY_ID = 40090

COPY_CODE = r"""/* @TAG@: copy: stream name for a copy - add " (copy)", " (copy 2)" ... so that it differs from the others.
 * A config value holds 255 bytes, so a long name is cut at a character boundary. */
static void MakeCopyName(char *name, int size, int self) {
	char	base[1024] = "";
	char	cand[1100] = "";
	int		k;

	strncpy(base, name, sizeof(base) - 1);
	for (k = 1; k <= MAX_ENCODERS + 1; k++) {
		char	suffix[32] = "";
		int		len = 0;
		int		used = 0;
		int		i;
		int		limit;

		if (k == 1) {
			strcpy(suffix, " (copy)");
		}
		else {
			sprintf(suffix, " (copy %d)", k);
		}
		limit = ((size - 1 < 255) ? size - 1 : 255) - (int) strlen(suffix);
		while (base[len] != '\000') {
			int step = (IsDBCSLeadByte((BYTE) base[len]) && base[len + 1] != '\000') ? 2 : 1;

			if (len + step > limit) {
				break;
			}
			len += step;
		}
		memcpy(cand, base, len);
		strcpy(cand + len, suffix);
		for (i = 0; i < @COUNT@ && i < MAX_ENCODERS; i++) {
			if (i != self && @ENC@[i] != NULL && strcmp(@ENC@[i]->@NAME@, cand) == 0) {
				used = 1;
			}
		}
		if (!used) {
			break;
		}
	}
	strncpy(name, cand, size - 1);
	name[size - 1] = '\000';
}

/* @TAG@: copy: add a copy of the selected encoder (all its settings) to the end of the list */
void CMainWindow::OnPopupCopy() {
	char	from[1100] = "";
	char	to[1100] = "";
	int		src;
	int		n;

	if (ConnectIsPending(this)) {
		return;
	}
	src = m_Encoders.GetNextItem(-1, LVNI_SELECTED);
	n = @COUNT@;
	if (src < 0 || src >= n || src >= MAX_ENCODERS || @ENC@[src] == NULL) {
		return;
	}
	if (n >= MAX_ENCODERS) {
		MessageBox("You cannot add more than 10 encoders.", "Message", MB_OK);
		return;
	}
	const char *cfg = @ENC@[src]->@CFG@;
	if (cfg[0] == '\000') {
		cfg = "@DEFCFG@";
	}
	_snprintf(from, sizeof(from) - 1, "%s_%d.cfg", cfg, @ENC@[src]->encoderNumber);
	_snprintf(to, sizeof(to) - 1, "%s_%d.cfg", cfg, n + 1);
	/* the new encoder reads the file of its number, so put the copy there first */
	if (!CopyFileA(from, to, FALSE)) {
		MessageBox("Cannot copy the config file of this encoder.", "Message", MB_OK);
		return;
	}
	OnAddEncoder();
	if (@COUNT@ != n + 1 || @ENC@[n] == NULL) {
		return;
	}
	MakeCopyName(@ENC@[n]->@NAME@, sizeof(@ENC@[n]->@NAME@), n);
	@WRITE@;
	@INIT@(@ENC@[n]);
	/* not checked: the copy still has the same mount point, so "Connect" must not start it by itself */
	s_encUnchecked[n] = true;
	UpdateExtraColumns();
}

"""


def fix_copy_cpp(t):
    mark = TAG + ": copy"
    if mark in t:
        return t
    code = COPY_CODE.replace("@TAG@", TAG)
    for k, v in COPY_NAMES.items():
        code = code.replace(k, v)
    t = sub_once(t, r"(?m)^void CMainWindow::OnPopupDelete\s*\(\s*\)", lambda m: code + m.group(0), "copy function")
    return sub_once(t, r"(?m)^([ \t]*)ON_COMMAND\(\s*ID_POPUP_DELETE,\s*OnPopupDelete\s*\)\n",
                    lambda m: m.group(0) + m.group(1) + "ON_COMMAND(ID_POPUP_COPY, OnPopupCopy)   /* " + mark + " */\n", "copy map")


def fix_copy_h(t):
    mark = TAG + ": copy"
    if mark in t:
        return t
    return sub_once(t, r"(?m)^([ \t]*)afx_msg void OnPopupDelete\s*\(\s*\)\s*;[^\n]*\n",
                    lambda m: m.group(0) + m.group(1) + "afx_msg void OnPopupCopy();   // " + mark + "\n", "copy declaration")


def fix_copy_res(t):
    if "ID_POPUP_COPY" in t:
        return t
    if re.search(r"\b%d\b" % COPY_ID, t):
        P.fail("resource id %d is already used" % COPY_ID)
    return sub_once(t, r"(?m)^#define ID_POPUP_DELETE[ \t]+40005[ \t]*\n",
                    lambda m: m.group(0) + "#define ID_POPUP_COPY                   %d\n" % COPY_ID, "copy id")


def fix_copy_rc(t):
    if "ID_POPUP_COPY" in t:
        return t
    return sub_once(t, r'(?m)^([ \t]*)MENUITEM "Configure",[ \t]+ID_POPUP_CONFIGURE[ \t]*\n',
                    lambda m: m.group(0) + m.group(1) + 'MENUITEM "Copy",                        ID_POPUP_COPY\n', "copy menu")


patch_file("shuicast/MainWindow.cpp", lambda t: fix_copy_cpp(fix_list(fix_mount(fix_meter(t)))))
patch_file("shuicast/MainWindow.h", fix_copy_h)
patch_file("shuicast/resource.h", fix_copy_res)
patch_file("shuicast/shuicast.rc", fix_copy_rc)
patch_file("shuicast/BasicSettings.cpp", fix_comment)
patch_file("libshuicast/libshuicast.cpp", lambda t: fix_ini_path(fix_release(fix_fifo(fix_cert(t)))))
print(TAG + ": done")
