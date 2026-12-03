#!/usr/bin/env python3
"""
shc_08_connlock.py - 接続中に変えてはいけない項目を固定する (ShuiCast)。07 の後に適用する

  接続中に設定ウィンドウの OK を押すと、固定項目 (種類・ビットレート・品質など) 以外は
  すぐ実行中の値に入っていた。そのうち、次の2つは実行中の動作と食い違うので固定する。

  1. 接続先: Server / Port / Mount / Password / Server Type / Use TLS / Client Cert (+ Select...)
     (音声は元の接続のままなのに、曲名の更新だけが新しい宛先へ飛ぶ問題)
  2. Advanced Settings の「WAV で保存」 (開いている録音ファイルが壊れる問題)

  * 接続中は灰色にし、OK を押しても元の値に戻す (切断してから編集する)
  * 切断すると自動で編集できる状態に戻る (設定ウィンドウを開いたままでも、02 の lockwatch と同じ)
  * それ以外の項目 (YP 欄・Joint Stereo・録音フォルダ・ログ・再接続秒数・Comment) は変更なし

使い方:  python tools/shc_08_connlock.py trunk
冪等。アンカーが見つからなければエラーで停止。
"""

import patchlib as P

TAG = "shuicast_connlock"
P.init(TAG)
from patchlib import fail, sub_once, after, patch_file  # noqa: E402

MARK = TAG + ": lock"

DEST_FUNC = """/* %s: while connected, the destination fields are greyed out
 * (audio keeps going to the old destination, but the song title updates would go to the new one) */
void CBasicSettings::ApplyDestLock ()
{
	static const int ids[] = { IDC_SERVER_IP, IDC_SERVER_PORT, IDC_MOUNTPOINT, IDC_PASSWORD, IDC_SERVER_TYPE, IDC_USE_TLS, IDC_CLIENTCERT, IDC_CLIENTCERT_SELECT };

	for (int i = 0; i < (int)(sizeof(ids) / sizeof(ids[0])); i++) {
		CWnd *w = GetDlgItem(ids[i]);
		if (w != NULL) w->EnableWindow(m_LockEncoder ? FALSE : TRUE);
	}
}

""" % MARK

REC_FUNCS = """void CAdvancedSettings::EnableDisable ()
{
	EnableDisableCore();
	ApplyRecLock();
}

/* %s: while connected, "Save as WAV" is greyed out (changing it would break the open archive file) */
void CAdvancedSettings::ApplyRecLock ()
{
	if (m_SavewavCtrl.GetSafeHwnd() == NULL) {
		return;
	}
	m_SavewavCtrl.EnableWindow((m_LockWav || !m_Savestream) ? FALSE : TRUE);
}

void CAdvancedSettings::EnableDisableCore ()
{
""" % MARK

SNAP_DECL = """		/* %s: while connected, the destination and "Save as WAV" keep the running values */
		char lk_srv[sizeof(lk->m_Server)], lk_port[sizeof(lk->m_Port)], lk_mnt[sizeof(lk->m_Mountpoint)], lk_pw[sizeof(lk->m_Password)];
		char lk_tlsc[sizeof(lk->m_TLSClientCert)], lk_styp[sizeof(lk->m_ServerTypeName)];
		int lk_tls = lk->m_UseTLS, lk_wav = lk->m_SaveAsWAV;
		auto lk_st = lk->GetServerType();
		memcpy(lk_srv, lk->m_Server, sizeof(lk_srv));
		memcpy(lk_port, lk->m_Port, sizeof(lk_port));
		memcpy(lk_mnt, lk->m_Mountpoint, sizeof(lk_mnt));
		memcpy(lk_pw, lk->m_Password, sizeof(lk_pw));
		memcpy(lk_tlsc, lk->m_TLSClientCert, sizeof(lk_tlsc));
		memcpy(lk_styp, lk->m_ServerTypeName, sizeof(lk_styp));
""" % MARK

SNAP_RESTORE = """			memcpy(lk->m_Server, lk_srv, sizeof(lk_srv));
			memcpy(lk->m_Port, lk_port, sizeof(lk_port));
			memcpy(lk->m_Mountpoint, lk_mnt, sizeof(lk_mnt));
			memcpy(lk->m_Password, lk_pw, sizeof(lk_pw));
			memcpy(lk->m_TLSClientCert, lk_tlsc, sizeof(lk_tlsc));
			memcpy(lk->m_ServerTypeName, lk_styp, sizeof(lk_styp));
			lk->m_UseTLS = lk_tls;
			lk->SetServerType(lk_st);
			lk->m_SaveAsWAV = lk_wav;
"""

for _name, _blk in (("DEST_FUNC", DEST_FUNC), ("REC_FUNCS", REC_FUNCS), ("SNAP_DECL", SNAP_DECL), ("SNAP_RESTORE", SNAP_RESTORE)):
    if not _blk.isascii():
        fail("internal: inserted C++ (%s) must be ASCII" % _name)


def fix_bs_h(t):
    if MARK in t:
        return t
    return sub_once(t, r"([ \t]*)void ApplyEncoderLock\(\);\n",
                    lambda m: m.group(0) + m.group(1) + "void ApplyDestLock();   /* " + MARK + " */\n",
                    "BasicSettings.h ApplyEncoderLock")


def fix_bs_cpp(t):
    if MARK in t:
        return t
    t = sub_once(t, r"(?m)^(// shuicast_stability: lock: while connected[^\n]*\n)",
                 lambda m: DEST_FUNC + m.group(1), "BasicSettings.cpp before ApplyEncoderLock")
    t = sub_once(t, r"void CBasicSettings::ApplyEncoderLock \(\)\n\{\n",
                 lambda m: m.group(0) + "\tApplyDestLock();   /* " + MARK + " */\n", "BasicSettings.cpp ApplyEncoderLock")
    return t


def fix_adv_h(t):
    if MARK in t:
        return t
    return sub_once(t, r"([ \t]*)void EnableDisable\(\);\n",
                    lambda m: m.group(0)
                    + m.group(1) + "void EnableDisableCore();   /* " + MARK + " */\n"
                    + m.group(1) + "void ApplyRecLock();\n"
                    + m.group(1) + "BOOL m_LockWav = FALSE;   /* TRUE while the encoder is connected */\n",
                    "AdvancedSettings.h EnableDisable")


def fix_adv_cpp(t):
    if MARK in t:
        return t
    return sub_once(t, r"void CAdvancedSettings::EnableDisable \(\)\s*\{\n", lambda m: REC_FUNCS, "AdvancedSettings.cpp EnableDisable")


def fix_config(t):
    if MARK in t:
        return t
    t = sub_once(t, r"([ \t]*)advSettings->m_Savewav\s*= encoder->m_SaveAsWAV;\n",
                 lambda m: m.group(0) + m.group(1) + "advSettings->m_LockWav = (encoder->IsConnected() != 0) ? TRUE : FALSE;   /* " + MARK + " */\n",
                 "Config.cpp GlobalsToDialog Savewav")
    t = sub_once(t, r"([ \t]*)basicSettings->m_LockEncoder = now;\n",
                 lambda m: m.group(0)
                 + m.group(1) + "if (advSettings != NULL) {   /* " + MARK + " */\n"
                 + m.group(1) + "\tadvSettings->m_LockWav = now;\n"
                 + m.group(1) + "\tadvSettings->ApplyRecLock();\n"
                 + m.group(1) + "}\n",
                 "Config.cpp OnTimer")
    return t


def fix_main(t):
    if MARK in t:
        return t
    t = sub_once(t, r"[ \t]*pConfig->DialogToGlobals\(lk\);\n", lambda m: SNAP_DECL + m.group(0), "ProcessConfigDone DialogToGlobals")
    t = sub_once(t, r"[ \t]*if \(lk_held\) \{\n", lambda m: m.group(0) + SNAP_RESTORE, "ProcessConfigDone lk_held")
    return t


patch_file("shuicast/BasicSettings.h", fix_bs_h)
patch_file("shuicast/BasicSettings.cpp", fix_bs_cpp)
patch_file("shuicast/AdvancedSettings.h", fix_adv_h)
patch_file("shuicast/AdvancedSettings.cpp", fix_adv_cpp)
patch_file("shuicast/Config.cpp", fix_config)
patch_file("shuicast/MainWindow.cpp", fix_main)
print(TAG + ": done")
