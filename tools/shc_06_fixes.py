#!/usr/bin/env python3
"""
shc_06_fixes.py - 追加の修正と、接続中の固定 (ShuiCast)。05 の後に適用する

  下の番号は、このファイル内の見出しの番号と同じ。

  [1. 接続・切断・再接続]
    * 切断        音声処理が終わるのを待ってから、エンコーダーと録音ファイルを後片付けする
    * 返事の確認   Icecast2 の接続の返事 (200 OK) を確認してから接続成功にする
    * 再接続の上限 自動再接続は 180 回まで。残り回数を状態欄に表示
    * 再接続タイマー 下の Disconnect を押した後も、個別の接続は自動再接続する
    * 接続の間隔   同じ接続先 (サーバー・ポート・マウント) は、前の接続から2秒空けてつなぐ
    * FLAC        送信に失敗したら切断する。前の接続の残りデータは次の接続と録音に書かない
    * 曲名        固定した曲名と、ファイルから読む曲名は、起動直後の最初の接続でも送る

  [2. 接続中に編集できる項目]
    * Comment は接続中も編集できる (配信には送らない)
    * 接続先 (Server / Port / Mount / Password / Server Type / Use TLS / Client Cert と Select...) と
      Advanced Settings の「WAV で保存」は、接続中は灰色にし、OK を押しても元の値に戻す
      (切断すると編集できる状態に戻る。設定ウィンドウを開いたままでも同じ)
    * YP 欄・Joint Stereo・録音フォルダ・ログ・再接続秒数は固定しない

  [3. 録音: ログ名、ファイルを開く時と場所]
    * ログ名       標準のログ名は番号に追従。コピー先の独自の名前は末尾に番号
    * 録音先       フォルダがなければ作る。開けない時は画面に REC ERROR
    * 0秒録音      音声データを送る時にだけ録音ファイルを開く

  [4. 録音: ファイル名と中身]
    * 短い録音の削除 サーバーに切られた時、録音が1秒未満ならそのファイルを削除する
    * 長い録音名    開けない長さの録音ファイル名は切って「~番号」を付ける
    * 上書き防止    同じ名前の録音があれば「_2」「_3」を付ける
    * WAV の最初    WAV の録音は、最初の音声を書く前にファイルを開く
    * WAV のヘッダー 約10秒ごとにヘッダー (長さ) を書き直す

  [5. エンコーダー一覧]
    * 表示         起動・追加・削除・並び替えの直後にチェックと各列を表示する
    * Mount        Mount 列を設定の値で埋める
    * コピー       右クリックメニュー Copy でエンコーダー設定を複製する
    * 台数の上限   cfg の NumEncoders を 0～10 に直して読み込む

  [6. メーター・AAC・Ogg]
    * メーター     起動時、メーターの準備前に録音の音量を渡さない
    * AAC          一時バッファを広げ、上限を超えて書かない
    * Quality      数値以外は標準値にする (画面と OK の時)。OggVorbis は 0〜10 で 3、AAC は 1 以上で 100
    * AAC+         削除時は DLL の解放前に部品を解放する。設定フォルダのパスが長くてもあふれない

  [7. 曲名の入力画面 (Set / Lock Metadata)]
    * 手入力       「Use manual metadata」のチェックを追加 (Lock Metadata の左)。外すと手入力の欄と Lock を灰色にして使わない
                   (標準はオン。設定キー ManualMetadataUse。外して OK すると Lock も解除される)

使い方:  python tools/shc_06_fixes.py trunk
冪等。アンカーが見つからなければエラーで停止。
"""

import re

import patchlib as P

TAG = "shuicast_fixes"
P.init(TAG)
from patchlib import fail, sub_once, sub_n  # noqa: E402


# ----------------------------------------------------------------------
# 1. Connect / disconnect / reconnect
# ----------------------------------------------------------------------

LOCK_CODE = r"""/* @TAG@: audiolock: one owner at a time for the encoder and its files: the audio thread while it encodes,
 * or the thread that disconnects while it cleans up. The audio thread never waits (it skips the data), and
 * the owner may take the lock again (a send error disconnects from inside the audio thread). */
#ifdef _WIN32
#ifndef PM_QS_SENDMESSAGE
#define PM_QS_SENDMESSAGE (QS_SENDMESSAGE << 16)
#endif
static int audioTryLock(volatile long *owner, int *depth) {
	long	me = (long) GetCurrentThreadId();

	if (*owner != me && InterlockedCompareExchange(owner, me, 0) != 0) {
		return 0;
	}
	(*depth)++;
	return 1;
}

static void audioUnlock(volatile long *owner, int *depth) {
	if (--(*depth) == 0) {
		InterlockedExchange(owner, 0);
	}
}

static void audioLockForDisconnect(volatile long *owner, int *depth, int *sock) {
	DWORD	start = GetTickCount();
	int		cut = 0;

	while (!audioTryLock(owner, depth)) {
		MSG		msg;

		/* the audio thread updates the window with SendMessage: let those calls finish, or both would wait */
		PeekMessage(&msg, NULL, 0, 0, PM_NOREMOVE | PM_QS_SENDMESSAGE);
		if (!cut && GetTickCount() - start >= 1000) {
			/* a send is stuck: closing the socket makes it return */
			int		s = *sock;

			*sock = 0;
			if (s) {
				tlsc_close(s);
			}
			cut = 1;
		}
		Sleep(1);
	}
}
#else
static int audioTryLock(volatile long *owner, int *depth) { return 1; }
static void audioUnlock(volatile long *owner, int *depth) { }
static void audioLockForDisconnect(volatile long *owner, int *depth, int *sock) { }
#endif

"""


# AU: 切断は、そのエンコーダーの音声処理が終わるのを待ってから後片付けする (alc と同じ作り)
def fix_audiolock(t):
    mark = TAG + ": audiolock"
    if mark in t:
        return t
    t = sub_once(t, r"(?m)^int CEncoder::DisconnectFromServer ?\(\)\n", lambda m: LOCK_CODE.replace("@TAG@", TAG) + m.group(0), "lock functions")
    # wait for the audio thread without a time limit instead of 10 one-second sleeps
    t = sub_once(t, r"(?m)^[ \t]*int retry = 10;\n[ \t]*while \( m_CurrentlyEncoding && retry-- \)\n(?s:.*?)SetServerStatus\( \"Disconnecting - encoder did not stop\" \);\n[ \t]*\}\n",
                 lambda m: "    audioLockForDisconnect( &m_AudioOwner, &m_AudioDepth, &m_SCSocket );   // " + mark + "\n", "disconnect wait")
    t = sub_once(t, r"(?m)^([ \t]*)CloseArchiveFile\(\);\n(?=[ \t]*return 1;\n\})",
                 lambda m: m.group(0) + m.group(1) + "audioUnlock( &m_AudioOwner, &m_AudioDepth );   // " + mark + "\n", "disconnect unlock")
    t = sub_once(t, r"(?m)^int CEncoder::TriggerDisconnect ?\(\)\n\{\n",
                 lambda m: m.group(0) + "    if ( !m_IsConnected ) return 0;   // " + mark + ": already being disconnected\n", "trigger")
    for name, args, call in (
            ("HandleOutput", "float *samples, int nsamples, int nchannels, int in_samplerate, int asioChannel, int asioChannel2",
             "samples, nsamples, nchannels, in_samplerate, asioChannel, asioChannel2"),
            ("HandleOutputFast", "Limiters *limiter, int dataoffset", "limiter, dataoffset")):
        wrapper = (
            "// " + mark + "\n"
            "int CEncoder::" + name + " ( " + args + " )\n"
            "{\n"
            "    int ret = 1;\n"
            "    if ( !m_IsConnected || !audioTryLock( &m_AudioOwner, &m_AudioDepth ) ) return 1;\n"
            "    if ( m_IsConnected ) ret = " + name + "Body( " + call + " );\n"
            "    audioUnlock( &m_AudioOwner, &m_AudioDepth );\n"
            "    return ret;\n"
            "}\n\n"
        )
        t = sub_once(t, r"(?m)^int CEncoder::" + name + r" ?\([^\n]*\)\n(?=\{)",
                     lambda m: wrapper + m.group(0).replace("CEncoder::" + name, "CEncoder::" + name + "Body"), name)
    return t


def fix_audiolock_h(t):
    mark = TAG + ": audiolock"
    if mark in t:
        return t
    t = sub_once(t, r"(?m)^([ \t]*)unsigned long[ \t]+m_SaveTick[ \t]*=[^\n]*\n",
                 lambda m: m.group(0) + m.group(1) + "volatile long         m_AudioOwner              = 0;   // " + mark + "\n"
                 + m.group(1) + "int                   m_AudioDepth              = 0;\n", "lock members")
    return sub_once(t, r"(?m)^([ \t]*)int[ \t]+HandleOutputFast[ \t]*\([^\n]*\n",
                    lambda m: m.group(0) + m.group(1) + "int     HandleOutputBody             ( float *samples, int nsamples, int nchannels, int in_samplerate, int asioChannel, int asioChannel2 );   // " + mark + "\n"
                    + m.group(1) + "int     HandleOutputFastBody         ( Limiters *limiter, int dataoffset );\n", "lock declarations")


REPLY_CODE = r"""/* @TAG@: reply: Icecast2 answers SOURCE with "HTTP/1.x 200 OK" when it accepts the connection.
   Wait for that answer (the socket has a 10 second receive timeout). 1 = accepted. */
static int acIcecast2Reply(SOCKET s, char *status, int statusSize) {
	char	reply[2048];
	char	line[128];
	int		len = 0;
	int		i = 0;
	DWORD	start = GetTickCount();
	const char	*p;

	reply[0] = '\000';
	while (len < (int) sizeof(reply) - 1) {
		int		n = tlsc_recv(s, reply + len, (int) sizeof(reply) - 1 - len, 0);

		if (n <= 0) {
			break;
		}
		len += n;
		reply[len] = '\000';
		if (strstr(reply, "\r\n\r\n") || strstr(reply, "\n\n") || GetTickCount() - start >= 10000) {
			break;
		}
	}

	while (i < (int) sizeof(line) - 1 && reply[i] != '\000' && reply[i] != '\r' && reply[i] != '\n') {
		line[i] = (reply[i] >= 32 && reply[i] < 127) ? reply[i] : '?';
		i++;
	}
	line[i] = '\000';

	if (!strncmp(line, "OK", 2)) {
		return 1;
	}
	p = strchr(line, ' ');
	if (!strncmp(line, "HTTP/", 5) && p != NULL && !strncmp(p + 1, "200", 3)) {
		return 1;
	}
	if (line[0] == '\000') {
		_snprintf(status, statusSize - 1, "No reply from server");
	}
	else {
		_snprintf(status, statusSize - 1, "Server refused: %s", line);
	}
	status[statusSize - 1] = '\000';
	return 0;
}

"""


def fix_reply(t):
    mark = TAG + ": reply"
    if mark in t:
        return t
    code = REPLY_CODE.replace("@TAG@", TAG)
    t = sub_once(t, r"(?m)^int CEncoder::ConnectToServer ?\(\)\n", lambda m: code + m.group(0), "reply helper")
    return sub_once(
        t,
        r"(?m)^[ \t]*SendToServer\( m_SCSocket, contentString, strlen\( contentString \), HEADER_TYPE \);\n",
        lambda m: m.group(0) +
        '\n'
        '    if ( m_ServerType == SERVER_ICECAST2 )   // shuicast_fixes: reply\n'
        '    {\n'
        '        char reason[160] = "";\n'
        '        if ( !acIcecast2Reply( m_SCSocket, reason, sizeof( reason ) ) )\n'
        '        {\n'
        '            SetServerStatus( reason );\n'
        '            tlsc_close( m_SCSocket );\n'
        '            m_SCSocket = 0;\n'
        '            return 0;\n'
        '        }\n'
        '    }\n'
        ,
        "reply check",
    )


def fix_retry(t):
    mark = TAG + ": retry"
    if mark in t:
        return t
    t = sub_once(t, r"(?m)^static volatile LONG s_connCancel\[MAX_ENCODERS\];[^\n]*\n", lambda m: m.group(0) + '#define AC_MAX_RETRY 180   /* shuicast_fixes: retry: automatic reconnects before giving up */\nstatic volatile LONG s_retryCount[MAX_ENCODERS]; /* automatic reconnects since the last success or manual connect */\n', 'retry counter')
    t = sub_once(t, r"(?m)^([ \t]*)gEncoders\[i\]->m_ForcedDisconnect = false;\n(?=[ \t]*InterlockedIncrement\(&s_connThreads\);)", lambda m: m.group(0) + m.group(1) + 'if (i < MAX_ENCODERS) {\n' + m.group(1) + '    InterlockedIncrement(&s_retryCount[i]);\n' + m.group(1) + '}\n', 'retry count')
    t = sub_once(t, r"(?m)^([ \t]*)(w?sprintf)\( ?buf, \"Connecting in %d seconds\", timeout - timediff ?\);\n", lambda m: m.group(1) + m.group(2) + '(buf, "Connecting in %d seconds (%d/%d)", (int)(timeout - timediff), (int)(i < MAX_ENCODERS ? s_retryCount[i] + 1 : 1), AC_MAX_RETRY);\n', 'retry countdown')
    t = sub_once(t, r"\t\telse if \(!ret\) \{\n\t\t\tgEncoders\[i\]->m_ForcedDisconnect = true;\n\t\t\}\n", lambda m: '\t\telse if (!ret) {\n\t\t\tif (s_retryCount[i] >= AC_MAX_RETRY) {\t/* shuicast_fixes: retry */\n\t\t\t\tInterlockedExchange(&s_retryCount[i], 0);\n\t\t\t\tgEncoders[i]->m_ForcedDisconnect = false;\n\t\t\t\tgEncoders[i]->SetServerStatus("AutoConnect stopped (180 retries)");\n\t\t\t}\n\t\t\telse {\n\t\t\t\tgEncoders[i]->m_ForcedDisconnect = true;\n\t\t\t}\n\t\t}\n\t\telse {\n\t\t\tInterlockedExchange(&s_retryCount[i], 0);\n\t\t}\n', 'retry limit')
    t = sub_once(t, r"(?m)^([ \t]*)m_SpecificEncoder = iItem;\n", lambda m: m.group(0) + m.group(1) + 'if (iItem < MAX_ENCODERS) InterlockedExchange(&s_retryCount[iItem], 0);\t/* shuicast_fixes: retry */\n', 'retry reset one')
    t = sub_once(t, r"(?m)^([ \t]*)InterlockedExchange\(&s_connAllCancel, 0\);\n", lambda m: m.group(0) + m.group(1) + 'for (int r = 0; r < MAX_ENCODERS; r++) {\t/* shuicast_fixes: retry */\n' + m.group(1) + '\tInterlockedExchange(&s_retryCount[r], 0);\n' + m.group(1) + '}\n', 'retry reset all')
    return t


# 下の Disconnect を押しても、再接続のタイマーは止めない (止めると個別の接続が再接続されない)
def fix_timer(t):
    mark = TAG + ": timer"
    if mark in t:
        return t
    return sub_once(
        t,
        r"(?m)^([ \t]*connected = false;\n[ \t]*m_ConnectCtrl\.SetWindowText\( ?\"Connect\" ?\);\n)"
        r"(?:#ifndef _DEBUG\n)?[ \t]*KillTimer\( ?2 ?\);\n(?:#endif\n)?",
        lambda m: m.group(1) + "        /* " + mark + ": the reconnect timer keeps running; Disconnect has cleared every pending reconnect */\n",
        "reconnect timer",
    )


WAIT_CODE = r"""/* @TAG@: samedest: connects to the same server, port and mount point are started one after another, with a pause,
 * so that the server has registered the first one when the second asks (otherwise it can accept both and cut one) */
static void AcWaitSameDest(int i) {
	DWORD	start = GetTickCount();

	while (GetTickCount() - start < 15000 && !s_connCancel[i] && !s_connAllCancel) {
		int		wait = 0;
		DWORD	now = GetTickCount();
		int		j;

		for (j = 0; j < MAX_ENCODERS && j < @COUNT@; j++) {
			if (j == i || @NULL@) {
				continue;
			}
			if (@COND@) {
				continue;
			}
			if (s_connBusy[j] && s_connSeq[j] < s_connSeq[i]) {
				wait = 1;	/* it started first: let it finish */
			}
			else if (@CONN@ && now - (DWORD) s_connDone[j] < 2000) {
				wait = 1;	/* it has just connected: give the server 2 seconds */
			}
		}
		if (!wait) {
			break;
		}
		Sleep(100);
	}
}

"""


def fix_samedest(t):
    mark = TAG + ": samedest"
    if mark in t:
        return t
    t = sub_once(t, r"(?m)^static volatile LONG s_retryCount\[MAX_ENCODERS\];[^\n]*\n",
                 lambda m: m.group(0) + "static volatile LONG s_connSeq[MAX_ENCODERS];    /* " + mark + ": order in which the connects started */\n"
                 "static volatile LONG s_connSeqNext = 0;\n"
                 "static volatile LONG s_connDone[MAX_ENCODERS];   /* GetTickCount() when the last connect attempt ended */\n", "samedest members")
    code = WAIT_CODE.replace("@TAG@", TAG).replace("@COUNT@", "gMain.GetNumEncoders()").replace("@NULL@", "gEncoders[j] == NULL").replace("@COND@", "_stricmp(gEncoders[j]->m_Server, gEncoders[i]->m_Server) != 0 || strcmp(gEncoders[j]->m_Port, gEncoders[i]->m_Port) != 0 || strcmp(gEncoders[j]->m_Mountpoint, gEncoders[i]->m_Mountpoint) != 0").replace("@CONN@", "gEncoders[j]->IsConnected()")
    t = sub_once(t, r"(?m)^/\* [a-z]+_ui: connguard: connect one encoder", lambda m: code + m.group(0), "samedest function")
    t = sub_once(t, r"\tInterlockedExchange\(&s_connCancel\[i\], 0\);\n\tif \(!gEncoders\[i\]->IsConnected\(\)\) \{\n",
                 lambda m: "\tInterlockedExchange(&s_connCancel[i], 0);\n"
                 "\tInterlockedExchange(&s_connSeq[i], InterlockedIncrement(&s_connSeqNext));\t/* " + mark + " */\n"
                 "\tAcWaitSameDest(i);\n" + "\tif (!gEncoders[i]->IsConnected() && !s_connCancel[i]) {\n", "samedest wait")
    return sub_once(t, r"\tInterlockedExchange\(&s_connBusy\[i\], 0\);\n\}\n",
                    lambda m: "\tInterlockedExchange(&s_connDone[i], (LONG) GetTickCount());\n" + m.group(0), "samedest done")


# FLAC: 送信失敗で切断する (BF) / 前の接続の残りデータを次の接続と録音に書かない (BG)
def fix_flacsend(t):
    mark = TAG + ": flacsend"
    if mark in t:
        return t
    t = sub_once(t, r"(int sentbytes = encoder->SendToServer\( encoder->GetSCSocket\(\), \(char_t \*\)buffer, bytes, CODEC_TYPE \);)",
                 lambda m: "if ( !encoder->IsCurrentFLAC( flacEncoder ) ) return FLAC__STREAM_ENCODER_WRITE_STATUS_OK;   // " + mark + ": the tail of the previous connection is dropped\n        " + m.group(1), "flac stale")
    t = sub_once(t, r"encoder->SetFLACFailure\( \(sentbytes < 0\) \);",
                 lambda m: "if ( sentbytes < 0 ) encoder->SetFLACFailure( true );   // " + mark + ": stays set until the next connection", "flac callback")
    t = sub_once(t, r"FLAC__stream_encoder_finish\( m_FLACEncoder \);\s*FLAC__stream_encoder_delete\( m_FLACEncoder \);",
                 lambda m: "FLAC__StreamEncoder *oldEncoder = m_FLACEncoder;\n            m_FLACEncoder = NULL;   // " + mark + "\n            FLAC__stream_encoder_finish( oldEncoder );\n            FLAC__stream_encoder_delete( oldEncoder );", "flac finish")
    t = sub_once(t, r"FLAC__stream_encoder_set_ogg_serial_number\( m_FLACEncoder, rand\(\) \);",
                 lambda m: m.group(0) + "\n        m_FLACFailure = false;   // " + mark, "flac reset")
    return sub_once(t, r"sentbytes = m_FLACFailure \? 0 : 1;",
                    lambda m: "sentbytes = m_FLACFailure ? -1 : 1;   // " + mark, "flac disconnect")


def fix_flacsend_h(t):
    mark = TAG + ": flacsend"
    if mark in t:
        return t
    return sub_once(t, r"(?m)^([ \t]*)inline void SetFLACFailure \( const bool failure \)",
                    lambda m: m.group(1) + "inline bool IsCurrentFLAC ( const void *e ) const { return e == (const void *)m_FLACEncoder; }   // " + mark + "\n" + m.group(0), "flac accessor")


# ----------------------------------------------------------------------
# 2. What can be edited while connected
# ----------------------------------------------------------------------

# Comment は接続中も編集できる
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


MARK_CONN = "shuicast_connlock: lock"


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

""" % MARK_CONN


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
""" % MARK_CONN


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
""" % MARK_CONN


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


def fix_conn_bs_h(t):
    if MARK_CONN in t:
        return t
    return sub_once(t, r"([ \t]*)void ApplyEncoderLock\(\);\n",
                    lambda m: m.group(0) + m.group(1) + "void ApplyDestLock();   /* " + MARK_CONN + " */\n",
                    "BasicSettings.h ApplyEncoderLock")


def fix_conn_bs_cpp(t):
    if MARK_CONN in t:
        return t
    t = sub_once(t, r"(?m)^(// shuicast_stability: lock: while connected[^\n]*\n)",
                 lambda m: DEST_FUNC + m.group(1), "BasicSettings.cpp before ApplyEncoderLock")
    t = sub_once(t, r"void CBasicSettings::ApplyEncoderLock \(\)\n\{\n",
                 lambda m: m.group(0) + "\tApplyDestLock();   /* " + MARK_CONN + " */\n", "BasicSettings.cpp ApplyEncoderLock")
    return t


def fix_conn_adv_h(t):
    if MARK_CONN in t:
        return t
    return sub_once(t, r"([ \t]*)void EnableDisable\(\);\n",
                    lambda m: m.group(0)
                    + m.group(1) + "void EnableDisableCore();   /* " + MARK_CONN + " */\n"
                    + m.group(1) + "void ApplyRecLock();\n"
                    + m.group(1) + "BOOL m_LockWav = FALSE;   /* TRUE while the encoder is connected */\n",
                    "AdvancedSettings.h EnableDisable")


def fix_conn_adv_cpp(t):
    if MARK_CONN in t:
        return t
    return sub_once(t, r"void CAdvancedSettings::EnableDisable \(\)\s*\{\n", lambda m: REC_FUNCS, "AdvancedSettings.cpp EnableDisable")


def fix_conn_config(t):
    if MARK_CONN in t:
        return t
    t = sub_once(t, r"([ \t]*)advSettings->m_Savewav\s*= encoder->m_SaveAsWAV;\n",
                 lambda m: m.group(0) + m.group(1) + "advSettings->m_LockWav = (encoder->IsConnected() != 0) ? TRUE : FALSE;   /* " + MARK_CONN + " */\n",
                 "Config.cpp GlobalsToDialog Savewav")
    t = sub_once(t, r"([ \t]*)basicSettings->m_LockEncoder = now;\n",
                 lambda m: m.group(0)
                 + m.group(1) + "if (advSettings != NULL) {   /* " + MARK_CONN + " */\n"
                 + m.group(1) + "\tadvSettings->m_LockWav = now;\n"
                 + m.group(1) + "\tadvSettings->ApplyRecLock();\n"
                 + m.group(1) + "}\n",
                 "Config.cpp OnTimer")
    return t


def fix_conn_main(t):
    if MARK_CONN in t:
        return t
    t = sub_once(t, r"[ \t]*pConfig->DialogToGlobals\(lk\);\n", lambda m: SNAP_DECL + m.group(0), "ProcessConfigDone DialogToGlobals")
    t = sub_once(t, r"[ \t]*if \(lk_held\) \{\n", lambda m: m.group(0) + SNAP_RESTORE, "ProcessConfigDone lk_held")
    return t


# ----------------------------------------------------------------------
# 3. Recording: log name, when and where the file is opened
# ----------------------------------------------------------------------

HELPERS_CODE = r"""/* @TAG@: logname: a log name in the standard form "<folder>\<prefix>_<number>" follows the encoder number
 * (delete, move and copy change the number). Any other name is a name the user chose and is kept. */
static void acFollowLogName(char *name, int size, const char *defName, int number) {
	int		stem = (int) strlen(defName);
	int		k = stem;
	char	out[1100] = "";

	while (k > 0 && defName[k - 1] >= '0' && defName[k - 1] <= '9') {
		k--;
	}
	if (k < stem && k > 0 && defName[k - 1] == '_') {
		stem = k - 1;	/* drop "_<number>" */
	}
	if (number < 1 || stem <= 0 || strncmp(name, defName, stem) != 0 || name[stem] != '_' || name[stem + 1] == '\000') {
		return;
	}
	for (k = stem + 1; name[k] != '\000'; k++) {
		if (name[k] < '0' || name[k] > '9') {
			return;
		}
	}
	_snprintf(out, sizeof(out) - 1, "%.*s_%d", stem, defName, number);
	strncpy(name, out, size - 1);
	name[size - 1] = '\000';
}

/* @TAG@: recdir: create the recording folder (and its parents). Failures show up when the file is opened */
static void acMakeDirs(const char *dir) {
	char	path[1100] = "";
	int		i;

	if (dir[0] == '\000') {
		return;
	}
	strncpy(path, dir, sizeof(path) - 1);
	for (i = 0; path[i] != '\000'; i++) {
		if (IsDBCSLeadByte((BYTE) path[i]) && path[i + 1] != '\000') {
			i++;	/* the second byte of a Shift_JIS character may look like a backslash */
			continue;
		}
		if ((path[i] == '\\' || path[i] == '/') && i > 0 && path[i - 1] != ':') {
			char	c = path[i];

			path[i] = '\000';
			CreateDirectoryA(path, NULL);
			path[i] = c;
		}
	}
	CreateDirectoryA(path, NULL);
}

"""


# コピー先: 自分で付けたログ名は末尾に番号を付ける (標準の名前は番号に追従する)
COPYLOG_FUNC = r"""/* @TAG@: copylog: a log name the user chose gets the number of the copy, so that two encoders do not share a file */
static void MakeCopyLogName(const char *name, char *out, int outSize, int self) {
	int		k;

	for (k = self + 1; k <= self + 1 + MAX_ENCODERS; k++) {
		char	suffix[32] = "";
		int		len = 0;
		int		limit;
		int		used = 0;
		int		i;

		sprintf(suffix, "_%d", k);
		limit = ((outSize - 1 < 255) ? outSize - 1 : 255) - (int) strlen(suffix);
		while (name[len] != '\000') {
			int step = (IsDBCSLeadByte((BYTE) name[len]) && name[len + 1] != '\000') ? 2 : 1;

			if (len + step > limit) {
				break;
			}
			len += step;
		}
		memcpy(out, name, len);
		strcpy(out + len, suffix);
		for (i = 0; i < @COUNT@ && i < MAX_ENCODERS; i++) {
			if (i != self && @ENC@[i] != NULL && _stricmp(@ENC@[i]->@LOG@, out) == 0) {
				used = 1;
			}
		}
		if (!used) {
			break;
		}
	}
}

"""


def fix_copy_log(t):
    mark = TAG + ": copylog"
    if mark in t:
        return t
    func = COPYLOG_FUNC.replace("@TAG@", TAG)
    call = (
        "\t/* @TAG@: copylog */\n"
        "\t{\n"
        "\t\tchar\tstandard[1100] = \"\";\n"
        "\t\tchar\tlogName[1100] = \"\";\n\n"
        "\t\t_snprintf(standard, sizeof(standard) - 1, \"%s\\\\%s_%d\", currentConfigDir, logPrefix, n + 1);\n"
        "\t\tif (@ENC@[n]->@LOG@[0] != '\\000' && _stricmp(@ENC@[n]->@LOG@, standard) != 0) {\n"
        "\t\t\tMakeCopyLogName(@ENC@[n]->@LOG@, logName, sizeof(@ENC@[n]->@LOG@), n);\n"
        "\t\t\t@SETLOG@;\n"
        "\t\t}\n"
        "\t}\n"
    ).replace("@TAG@", TAG)
    for k, v in COPY_NAMES.items():
        func = func.replace(k, v)
        call = call.replace(k, v)
    t = sub_once(t, r"(?m)^/\* [a-z]+_fixes: copy: add a copy of the selected encoder", lambda m: func + m.group(0), "copy log function")
    return sub_once(t, r"(?m)^(?=\tMakeCopyName\()", lambda m: call, "copy log call")


# 録音: 音声データを送る時にだけファイルを開く / 保存先を作る / 失敗は画面に表示
def fix_record(t):
    mark = TAG + ": recdir"
    if mark in t:
        return t
    t = sub_once(t, r"(?m)^[ \t]*if \( m_SaveDirectoryFlag && !m_SaveFilePtr \) OpenArchiveFile\(\);\n",
                 lambda m: "    // " + TAG + ": zerorec: not for the login data, so a failed connection leaves no empty file\n"
                 "    if ( m_SaveDirectoryFlag && !m_SaveFilePtr && type == CODEC_TYPE ) OpenArchiveFile();\n", "open on audio only")
    t = sub_once(t, r"(?m)^([ \t]*)m_SaveFilePtr = fopen\( outFilename, \"wb\" \);\n",
                 lambda m: m.group(1) + "acMakeDirs( m_SaveDirectory );   // " + mark + "\n" + m.group(0) + m.group(1) + "if ( m_SaveFilePtr ) m_RecError = 0;\n", "make folder")
    t = sub_once(t, r"(?m)^[ \t]*LogMessage\( LOG_ERROR, \"Cannot open %s\", outputFile \);\n",
                 lambda m: "        if ( !m_RecError )   // report once, not for every block of data\n"
                 "        {\n"
                 "            LogMessage( LOG_ERROR, \"Cannot open %s\", outFilename );\n"
                 "            m_RecError = 1;\n"
                 "            SetServerStatus( \"REC ERROR (check Save Directory)\" );\n"
                 "        }\n", "open failure")
    t = sub_once(t, r"(?m)^void CEncoder::CloseArchiveFile \(\)\n\{\n",
                 lambda m: m.group(0) + "    m_RecError = 0;\n", "close resets error")
    code = HELPERS_CODE.replace("@TAG@", TAG)
    t = sub_once(t, r"(?m)^void CEncoder::OpenArchiveFile \(\)\n", lambda m: code + m.group(0), "helpers")
    t = sub_once(t, r"(?m)^void CEncoder::SetLogFile\s*\( char_t \*logFile \)\n\{\n",
                 lambda m: m.group(0) + "    if ( m_LogFilePtr && strcmp( m_LogFile, logFile ) != 0 )   // " + TAG + ": logname\n"
                 "    {\n        fclose( m_LogFilePtr );\n        m_LogFilePtr = NULL;\n    }\n", "SetLogFile")
    return sub_once(
        t,
        r"(?m)^[ \t]*GetConfigVariable\( gAppName, \"LogFile\", defaultLogFileName, m_LogFile, sizeof\( m_LogFile \), desc \);\n[ \t]*SetLogFile\( m_LogFile \);\n",
        lambda m: "    {   // " + TAG + ": logname\n"
        "        char_t oldLog[1100] = \"\";\n"
        "        strncpy( oldLog, m_LogFile, sizeof( oldLog ) - 1 );\n"
        "    " + m.group(0).strip().replace("\n", "\n    ").join(["    ", "\n"]) +
        "        acFollowLogName( m_LogFile, sizeof( m_LogFile ), defaultLogFileName, encoderNumber );\n"
        "        if ( m_LogFilePtr && strcmp( oldLog, m_LogFile ) != 0 )\n"
        "        {\n            fclose( m_LogFilePtr );   // the next message opens the file of the new name\n            m_LogFilePtr = NULL;\n        }\n"
        "    }\n",
        "log name",
    )


def fix_record_h(t):
    mark = TAG + ": recdir"
    if mark in t:
        return t
    return sub_once(t, r"(?m)^([ \t]*)char_t[ \t]+m_ServName\[1024\][^\n]*\n",
                    lambda m: m.group(0) + "public:  // " + mark + "\n" + m.group(1) + "int                   m_RecError                = 0;   // the recording file could not be opened\n", "rec member")


def fix_record_ui(t):
    mark = TAG + ": recshow"
    if mark in t:
        return t
    return sub_once(
        t,
        r"(?m)^([ \t]*)outputStatusCallback\( enc, kBPSstr, FILE_LINE, false \);\n",
        lambda m: m.group(1) + "if ( gEncoders[enc_index]->m_SaveDirectoryFlag && gEncoders[enc_index]->m_RecError )   // " + mark + "\n"
        + m.group(1) + "{\n"
        + m.group(1) + "    char tmp[255] = \"\";\n"
        + m.group(1) + "    _snprintf( tmp, sizeof( tmp ) - 1, \"REC ERROR %s\", kBPSstr );\n"
        + m.group(1) + "    strcpy( kBPSstr, tmp );\n"
        + m.group(1) + "}\n" + m.group(0),
        "rec error display",
    )


# ----------------------------------------------------------------------
# 4. Recording: file name and contents
# ----------------------------------------------------------------------

TICK_CODE = r"""// @TAG@: shortrec: milliseconds since start (0 where there is no clock)
static unsigned long acTick( void )
{
#ifdef _WIN32
    return (unsigned long) GetTickCount() | 1;
#else
    return 0;
#endif
}

"""


def fix_shortrec_h(t):
    mark = TAG + ": shortrec"
    if mark in t:
        return t
    return sub_once(t, r"(?m)^([ \t]*)int[ \t]+m_RecError[ \t]*=[^\n]*\n",
                    lambda m: m.group(0) + m.group(1) + "char_t                m_SaveName[1100]          = {};   // " + mark + ": the file being recorded and when it was opened\n"
                    + m.group(1) + "unsigned long         m_SaveTick                = 0;\n", "short rec members")


def fix_shortrec(t):
    mark = TAG + ": shortrec"
    if mark in t:
        return t
    t = sub_once(t, r"(?m)^void CEncoder::OpenArchiveFile \(\)\n", lambda m: TICK_CODE.replace("@TAG@", TAG) + m.group(0), "tick helper")
    t = sub_once(t, r"(?m)^([ \t]*)if \( m_SaveFilePtr \) m_RecError = 0;\n",
                 lambda m: m.group(1) + "if ( m_SaveFilePtr )   // " + mark + "\n" + m.group(1) + "{\n"
                 + m.group(1) + "    m_RecError = 0;\n"
                 + m.group(1) + "    strncpy( m_SaveName, outFilename, sizeof( m_SaveName ) - 1 );\n"
                 + m.group(1) + "    m_SaveName[sizeof( m_SaveName ) - 1] = '\\000';\n"
                 + m.group(1) + "    m_SaveTick = acTick();\n" + m.group(1) + "}\n", "remember file")
    t = sub_once(t, r"(?m)^(void CEncoder::CloseArchiveFile \(\)\n\{\n    m_RecError = 0;\n)", lambda m: m.group(1) + "    m_SaveTick = 0;\n", "close resets time")
    return sub_once(
        t,
        r"    DisconnectFromServer\(\);\n    if \( m_ForceStop \)\n    \{\n        m_ForceStop = false;\n        return 0;\n    \}\n",
        lambda m: "    // " + mark + ": a recording the server cut off within a second is only the start of a refused connection\n"
        "    char_t shortName[1100] = \"\";\n"
        "    if ( m_SaveFilePtr && m_SaveTick != 0 && acTick() - m_SaveTick < 1000 )\n"
        "    {\n        strncpy( shortName, m_SaveName, sizeof( shortName ) - 1 );\n    }\n"
        + m.group(0) +
        "    if ( shortName[0] != '\\000' )\n    {\n"
        "        remove( shortName );\n"
        "        LogMessage( LOG_INFO, \"Removed %s (the server closed the connection within 1 second)\", shortName );\n"
        "    }\n",
        "short recording",
    )


FITNAME_CODE = r"""/* @TAG@: fitname: a recording whose full path is longer than Windows accepts (259 bytes) cannot be opened.
 * Cut the stream name part of "[date] name_hhmmss" and add "~<encoder number>", so that two encoders whose long
 * names differ only in the cut part do not write to the same file. */
static void acFitRecName(char *name, const char *dir, int number) {
	char	tail[32] = "";
	int		dirLen = (int) strlen(dir);
	int		len = (int) strlen(name);
	int		room;
	int		keep;
	int		p = 0;

#ifdef WIN32
	{
		char	full[1100] = "";
		DWORD	n = GetFullPathNameA(dir[0] != '\000' ? dir : ".", sizeof(full), full, NULL);

		if (n > 0 && n < sizeof(full)) {
			dirLen = (int) n;
		}
	}
#endif
	room = 259 - dirLen - 1 - 5 - 3;	/* separator, the longest extension (".flac") and "_99" */
	if (room > 247) {
		room = 247;				/* one file name holds 255 bytes */
	}
	if (len <= room || len < 7) {
		return;
	}
	_snprintf(tail, sizeof(tail) - 1, "~%d%s", number, name + len - 7);	/* the last 7 are "_hhmmss" */
	keep = room - (int) strlen(tail);
	if (keep < 12) {
		return;					/* the folder itself is too long: let the open report the error */
	}
	while (p < len - 7) {
		int step = 1;

#ifdef WIN32
		if (IsDBCSLeadByte((BYTE) name[p]) && name[p + 1] != '\000') {
			step = 2;
		}
#endif
		if (p + step > keep) {
			break;
		}
		p += step;
	}
	strcpy(name + p, tail);
}

"""


# AP: 長すぎる録音ファイル名は、開ける長さに切る
def fix_fitname(t):
    mark = TAG + ": fitname"
    if mark in t:
        return t
    t = sub_once(t, r"(?m)^void CEncoder::OpenArchiveFile \(\)\n",
                 lambda m: FITNAME_CODE.replace("@TAG@", TAG) + m.group(0), "fitname helper")
    return sub_once(t, r"(?m)^[ \t]*if \( m_SaveAsWAV \) strcat\( outputFile, \"\.wav\" \);\n",
                    lambda m: "    acFitRecName( outputFile, m_SaveDirectory, encoderNumber );   // " + mark + "\n" + m.group(0), "fitname call")


NEWNAME_CODE = r"""/* @TAG@: newname: never overwrite a recording. Create the file only if it does not exist yet, else try
 * "<name>_2", "<name>_3" ... before the extension. path is updated to the name that was opened. */
#ifdef _WIN32
#include <io.h>
#else
#include <unistd.h>
#endif
#include <fcntl.h>
#include <sys/stat.h>
#include <errno.h>
static FILE *acFopenNew(char *path, int size) {
	char		cand[1100] = "";
	const char	*dot = strrchr(path, '.');
	int			stem;
	int			n;

	if (dot == NULL || strchr(dot, '\\') != NULL || strchr(dot, '/') != NULL) {
		dot = path + strlen(path);
	}
	stem = (int) (dot - path);
	for (n = 1; n <= 99; n++) {
		FILE	*f;
		int		fd;

		if (n == 1) {
			strncpy(cand, path, sizeof(cand) - 1);
		}
		else {
			_snprintf(cand, sizeof(cand) - 1, "%.*s_%d%s", stem, path, n, dot);
		}
#ifdef _WIN32
		fd = _open(cand, _O_WRONLY | _O_CREAT | _O_EXCL | _O_BINARY, _S_IREAD | _S_IWRITE);
#else
		fd = open(cand, O_WRONLY | O_CREAT | O_EXCL, 0666);
#endif
		if (fd < 0) {
			if (errno != EEXIST) {
				return NULL;
			}
			continue;
		}
#ifdef _WIN32
		f = _fdopen(fd, "wb");
		if (f == NULL) {
			_close(fd);
		}
#else
		f = fdopen(fd, "wb");
		if (f == NULL) {
			close(fd);
		}
#endif
		if (f == NULL) {
			remove(cand);
			return NULL;
		}
		strncpy(path, cand, size - 1);
		path[size - 1] = '\000';
		return f;
	}
	return NULL;
}

"""


# BE: 同じ名前の録音があれば「_2」「_3」を付けて、上書きしない
def fix_newname(t):
    mark = TAG + ": newname"
    if mark in t:
        return t
    t = sub_once(t, r"(?m)^void CEncoder::OpenArchiveFile \(\)\n",
                 lambda m: NEWNAME_CODE.replace("@TAG@", TAG) + m.group(0), "newname helper")
    return sub_once(t, r"m_SaveFilePtr = fopen\( outFilename, \"wb\" \);",
                    lambda m: "m_SaveFilePtr = acFopenNew( outFilename, sizeof( outFilename ) );   // " + mark, "newname call")


# BD: WAV の録音は、最初の音声を書く前にファイルを開く (HandleOutput と HandleOutputFast)
def fix_wav_first(t):
    mark = TAG + ": wavfirst"
    if mark in t:
        return t
    return sub_n(t, r"(?m)^([ \t]*)if \( m_SaveFilePtr \)\n(?=[ \t]*\{\n[ \t]*if \( m_SaveAsWAV \)\n[ \t]*\{\n[ \t]*if\s*\(\s*sampleChannels)",
                 lambda m: m.group(1) + "if ( m_SaveAsWAV && m_SaveDirectoryFlag && !m_SaveFilePtr ) OpenArchiveFile();   // " + mark +
                 ": do not wait for the first encoded data\n" + m.group(0), "wav first", count=2)


# AT: WAV の録音は、約10秒ごとにヘッダー (長さ) も書き直す (異常終了しても長さ 0 の WAV にならない)
def fix_wav_hdr(t):
    mark = TAG + ": wavhdr"
    if mark in t:
        return t
    t = sub_once(
        t,
        r"(?m)^(void CEncoder::CloseArchiveFile \(\)\n\{\n)",
        lambda m: (
            "/* " + mark + ": rewrite the WAV header (lengths) about every 10 seconds, so that a file left by a crash is not a 0-length WAV */\n"
            "static void ShcWavSync ( FILE *f, WavHeader hdr, long written, int added )\n"
            "{\n"
            "    if ( f && written > 0 && ( written / 1764000L ) != ( ( written - added ) / 1764000L ) )\n"
            "    {\n"
            "        hdr.length = GUINT32_TO_LE( written + sizeof( WavHeader ) - 8 );\n"
            "        hdr.data_length = GUINT32_TO_LE( written );\n"
            "        fseek( f, 0, SEEK_SET );\n"
            "        fwrite( &hdr, sizeof( WavHeader ), 1, f );\n"
            "        fflush( f );\n"
            "        fseek( f, 0, SEEK_END );\n"
            "    }\n"
            "}\n\n" + m.group(1)
        ),
        "wavhdr helper",
    )
    return sub_n(
        t,
        r"(?m)^([ \t]*)m_ArchiveWritten \+= sizeofData;\n",
        lambda m: m.group(0) + m.group(1) + "ShcWavSync( m_SaveFilePtr, m_WavHeader, m_ArchiveWritten, sizeofData );\t/* " + mark + " */\n",
        "wavhdr call",
        count=4,
    )


# ----------------------------------------------------------------------
# 5. Encoder list: display, copy, number of encoders
# ----------------------------------------------------------------------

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


COPY_NAMES = {"@COUNT@": "gMain.GetNumEncoders()", "@ENC@": "gEncoders", "@NAME@": "m_ServName", "@CFG@": "m_ConfigFileName",
              "@DEFCFG@": "shuicast", "@LOG@": "m_LogFile", "@SETLOG@": "gEncoders[n]->SetLogFile(logName)", "@WRITE@": "gEncoders[n]->WriteConfigFile()", "@INIT@": "shuicast_init"}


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


def fix_enc_limit(t):
    mark = TAG + ": enclimit"
    if mark in t:
        return t
    # the encoder arrays hold MAX_ENCODERS entries: a larger (or negative) NumEncoders in the cfg writes outside them
    return sub_once(t, r"(?m)^[ \t]*m_NumEncoders = GetConfigVariable[^\n]*\"NumEncoders\"[^\n]*\n",
                    lambda m: m.group(0) +
                    "\t/* " + mark + " */\n"
                    "\tif (m_NumEncoders < 0) m_NumEncoders = 0;\n"
                    "\tif (m_NumEncoders > MAX_ENCODERS) m_NumEncoders = MAX_ENCODERS;\n", "enclimit")


# ----------------------------------------------------------------------
# 6. Level meter, AAC and Ogg
# ----------------------------------------------------------------------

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


# AAC の一時バッファ
def fix_fifo(t):
    mark = TAG + ": fifo"
    if mark in t:
        return t
    t = sub_once(t, r"(m_AACSamplesInput \* sizeof\(\s*float\s*\) \* )16\b",
                 lambda m: m.group(1) + "64 /* " + mark + " */", "fifo size")
    return sub_once(t, r"for\s*\(\s*int i = 0; i < numsamples; i\+\+\s*\)(?=\s*\{\s*m_AACFIFO\[currentFIFO\])",
                    lambda m: "for (int i = 0; i < numsamples && currentFIFO < (int) (m_AACSamplesInput * 64); i++)", "fifo limit")


# 削除時の AAC+ 部品の解放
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


# 長いフォルダ名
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


# Quality は数値だけを受け付ける (画面の確認と OK の時)。OggVorbis は 0〜10 で標準 3、AAC は 1 以上で標準 100
QUALNUM_CODE = r"""/* @M@: a Quality value must be a plain number (decimals and a sign are fine). Text, "5abc",
 * full-width digits and the like are replaced by the standard value. */
static bool acIsNumber(const char *s) {
	char	*end = NULL;

	if (s == NULL || s[strspn(s, "0123456789.+- ")] != '\000') {
		return false;
	}
	strtod(s, &end);
	if (end == s) {
		return false;
	}
	while (*end == ' ') {
		end++;
	}
	return *end == '\000';
}

"""

QUALNUM_SCREEN = [
    ('atoi( LPCSTR( aacQuality ) ) <= 0',
     '!acIsNumber(LPCSTR( aacQuality )) || atoi( LPCSTR( aacQuality ) ) <= 0', 'screen AAC'),
    ('oggQuality.IsEmpty() || atof( LPCSTR( oggQuality ) ) < 0',
     'oggQuality.IsEmpty() || !acIsNumber(LPCSTR( oggQuality )) || atof( LPCSTR( oggQuality ) ) < 0', 'screen Ogg'),
    ('(atoi( LPCSTR( m_QualityAAC ) ) > 0) ?',
     '(acIsNumber(LPCSTR( m_QualityAAC )) && atoi( LPCSTR( m_QualityAAC ) ) > 0) ?', 'switch AAC'),
    ('(!m_QualityOgg.IsEmpty() && ',
     '(acIsNumber(LPCSTR( m_QualityOgg )) && !m_QualityOgg.IsEmpty() && ', 'switch Ogg'),
]

QUALNUM_MEMORY = [
    ('!basicSettings->m_QualityOgg.IsEmpty() && ',
     'acIsNumber(LPCSTR( basicSettings->m_QualityOgg )) && !basicSettings->m_QualityOgg.IsEmpty() && ', 'memory Ogg'),
    ('atoi( LPCSTR( basicSettings->m_QualityAAC ) ) > 0',
     'acIsNumber(LPCSTR( basicSettings->m_QualityAAC )) && atoi( LPCSTR( basicSettings->m_QualityAAC ) ) > 0', 'memory AAC'),
]


def fix_qualnum_bs(t):
    mark = TAG + ": qualnum"
    if mark in t:
        return t
    for old, new, what in QUALNUM_SCREEN:
        t = sub_once(t, re.escape(old), lambda m: new, "BasicSettings.cpp " + what)
    return sub_once(t, r"(?m)^void CBasicSettings::UpdateFieldsCore ?\(",
                    lambda m: QUALNUM_CODE.replace("@M@", mark) + m.group(0), "BasicSettings.cpp number check")


def fix_qualnum_config(t):
    mark = TAG + ": qualnum"
    if mark in t:
        return t
    for old, new, what in QUALNUM_MEMORY:
        t = sub_once(t, re.escape(old), lambda m: new, "Config.cpp " + what)

    def add_aac(m):
        i = m.group(1)
        return (m.group(0)
                + i + "if (encoder->IsEncoderType( ENCODER_AAC )) {   /* " + mark + " */\n"
                + i + "    if (!acIsNumber(LPCSTR(basicSettings->m_Quality)) || atoi(LPCSTR(basicSettings->m_Quality)) <= 0) {\n"
                + i + "        acCopy(encoder->m_AACQuality, \"100\");\n"
                + i + "    }\n"
                + i + "}\n")

    def add_ogg(m):
        i = m.group(1)
        return (m.group(0)
                + i + "if (encoder->IsEncoderType( ENCODER_OGG )) {   /* " + mark + " */\n"
                + i + "    if (!acIsNumber(LPCSTR(basicSettings->m_Quality)) || atof(LPCSTR(basicSettings->m_Quality)) < 0 || atof(LPCSTR(basicSettings->m_Quality)) > 10) {\n"
                + i + "        acCopy(encoder->m_OggQuality, \"3\");\n"
                + i + "    }\n"
                + i + "}\n")

    t = sub_once(t, r"([ \t]*)if \( encoder->IsEncoderType\( ENCODER_AAC  \) \) acCopy\(encoder->m_AACQuality, LPCSTR\( basicSettings->m_Quality \)\);\n", add_aac, "Config.cpp AAC Quality")
    # MP3 shares the Ogg value (the field is greyed out): keep the saved one if it is not a number
    t = sub_once(t, r"if \( encoder->IsEncoderType\( ENCODER_LAME \) \)(?= acCopy\(encoder->m_OggQuality, LPCSTR\( basicSettings->m_Quality \)\);)",
                 lambda m: "if ( encoder->IsEncoderType( ENCODER_LAME ) && acIsNumber( LPCSTR( basicSettings->m_Quality ) ) )", "Config.cpp MP3 Quality")
    t = sub_once(t, r"([ \t]*)if \( encoder->IsEncoderType\( ENCODER_OGG  \) \) acCopy\(encoder->m_OggQuality, LPCSTR\( basicSettings->m_Quality \)\);\n", add_ogg, "Config.cpp Ogg Quality")
    return sub_once(t, r"(?m)^void CConfig::DialogToGlobals ?\(",
                    lambda m: QUALNUM_CODE.replace("@M@", mark) + m.group(0), "Config.cpp number check")


# 起動直後の最初の接続でも、曲名を送る (最初のタイマーを待たない)
def fix_metastart(t):
    mark = TAG + ": metastart"
    if mark in t:
        return t
    return sub_once(
        t,
        r"(?m)^([ \t]*)metadataTimerId = SetTimer\( 4, metadataInterval, \(TIMERPROC\)MetadataTimer \);\n(?=\s*SetTimer\( 5)",
        lambda m: m.group(0)
        + m.group(1) + "/* " + mark + ": set the title now, not when the first timer fires (60 seconds by default) */\n"
        + m.group(1) + "if (gMain.GetLockedMetadataFlag()) {\n"
        + m.group(1) + "    setMetadata( (char *)gMain.GetLockedMetadata() );\n"
        + m.group(1) + "}\n"
        + m.group(1) + "else if (!strcmp(gMain.externalMetadata, \"FILE\")) {\n"
        + m.group(1) + "    MetadataTimer(NULL, 0, 4, 0);\n"
        + m.group(1) + "}\n",
        "metadata at startup",
    )


# ----------------------------------------------------------------------
# 7. Set / Lock Metadata window: "Use manual metadata" check box
# ----------------------------------------------------------------------

MANUAL_ID = 1997


def fix_manual_res(t):
    if "IDC_MANUAL_USE" in t:
        return t
    if re.search(r"\b%d\b" % MANUAL_ID, t):
        P.fail("resource id %d is already used" % MANUAL_ID)
    return sub_once(t, r"(?m)^#define IDC_CLIENTCERT_SELECT[^\n]*\n",
                    lambda m: m.group(0) + "#define IDC_MANUAL_USE                  %d\n" % MANUAL_ID, "manual id")


def fix_manual_rc(t):
    if "IDC_MANUAL_USE" in t:
        return t
    return sub_once(t, r'(?m)^([ \t]*)CONTROL[ \t]+"Lock Metadata",IDC_LOCK_METADATA[^\n]*\n',
                    lambda m: m.group(1) + 'CONTROL         "Use manual metadata",IDC_MANUAL_USE,"Button",BS_AUTOCHECKBOX | WS_TABSTOP,14,13,120,10\n' + m.group(0), "manual check box")


def fix_manual_edit_h(t):
    mark = TAG + ": manual"
    if mark in t:
        return t
    t = sub_once(t, r"(?m)^([ \t]*)BOOL[ \t]+m_LockMetadata;\n",
                 lambda m: m.group(0) + m.group(1) + "BOOL\tm_UseManual;   // " + mark + "\n", "EditMetadata.h member")
    return sub_once(t, r"(?m)^([ \t]*)afx_msg void OnMetadisable\(\);\n",
                    lambda m: m.group(0) + m.group(1) + "afx_msg void OnManualUse();   // " + mark + "\n", "EditMetadata.h handler")


def fix_manual_edit_cpp(t):
    mark = TAG + ": manual"
    if mark in t:
        return t
    t = sub_once(t, r"(?m)^([ \t]*)m_LockMetadata = FALSE;\n",
                 lambda m: m.group(0) + m.group(1) + "m_UseManual = TRUE;   // " + mark + "\n", "EditMetadata ctor")
    t = sub_once(t, r"(?m)^([ \t]*)DDX_Check\(pDX, IDC_LOCK_METADATA, m_LockMetadata\);\n",
                 lambda m: m.group(0) + m.group(1) + "DDX_Check(pDX, IDC_MANUAL_USE, m_UseManual);   // " + mark + "\n", "EditMetadata DDX")
    t = sub_once(t, r"(?m)^([ \t]*)ON_BN_CLICKED\(IDC_METADISABLE, OnMetadisable\)\n",
                 lambda m: m.group(0) + m.group(1) + "ON_BN_CLICKED(IDC_MANUAL_USE, OnManualUse)   // " + mark + "\n", "EditMetadata map")
    t = sub_once(t, r"(?m)^void CEditMetadata::OnFindwindow ?\(\)",
                 lambda m: ("// " + mark + ": the check box switches the manual entry on and off\n"
                            "void CEditMetadata::OnManualUse()\n{\n    UpdateData(TRUE);\n    UpdateRadio();\n}\n\n") + m.group(0), "EditMetadata handler body")
    t = sub_once(t, r"(?m)^([ \t]*)m_MetadataCtrl\.EnableWindow\(TRUE\);\n[ \t]*m_LockMetadataCtrl\.EnableWindow\(TRUE\);\n",
                 lambda m: (m.group(1) + "m_MetadataCtrl.EnableWindow(m_UseManual ? TRUE : FALSE);   // " + mark + "\n"
                            + m.group(1) + "m_LockMetadataCtrl.EnableWindow(m_UseManual ? TRUE : FALSE);\n"
                            + m.group(1) + "if (GetDlgItem(IDC_MANUAL_USE) != NULL) GetDlgItem(IDC_MANUAL_USE)->EnableWindow(TRUE);\n"), "EditMetadata enable")
    return sub_once(t, r"(?m)^([ \t]*)m_MetadataCtrl\.EnableWindow\(FALSE\);\n[ \t]*m_LockMetadataCtrl\.EnableWindow\(FALSE\);\n",
                    lambda m: m.group(0) + m.group(1) + "if (GetDlgItem(IDC_MANUAL_USE) != NULL) GetDlgItem(IDC_MANUAL_USE)->EnableWindow(FALSE);   // " + mark + "\n", "EditMetadata disable")


def fix_manual_main(t):
    mark = TAG + ": manual"
    if mark in t:
        return t
    t = sub_once(t, r"(?m)^([ \t]*)gMain\.SetLockedMetadataFlag\( editMetadata->m_LockMetadata \);\n",
                 lambda m: m.group(1) + "gMain.SetLockedMetadataFlag( (editMetadata->m_UseManual && editMetadata->m_LockMetadata) ? 1 : 0 );   /* " + mark + ": off = no manual title */\n"
                 + m.group(1) + "int manualWas = gMain.GetManualUse();\n"
                 + m.group(1) + "gMain.SetManualUse( editMetadata->m_UseManual ? 1 : 0 );\n"
                 + m.group(1) + "if ( manualWas && !gMain.GetManualUse() )   /* manual turned off: clear the title that was sent */\n"
                 + m.group(1) + "{\n"
                 + m.group(1) + "    for ( int i = 0; i < gMain.GetNumEncoders(); i++ )\n"
                 + m.group(1) + "    {\n"
                 + m.group(1) + "        gEncoders[i]->SetCurrentSongTitle( (char *)\"\" );\n"
                 + m.group(1) + "    }\n"
                 + m.group(1) + "    SetDlgItemText( IDC_METADATA, \"\" );\n"
                 + m.group(1) + "}\n", "manual flag")
    t = sub_once(t, r"(?m)^([ \t]*)if \( strlen\( \(char \*\)LPCSTR\( pConfig->m_Metadata \) \) > 0 \)\n",
                 lambda m: m.group(1) + "if ( pConfig->m_UseManual && strlen( (char *)LPCSTR( pConfig->m_Metadata ) ) > 0 )\n", "manual set")
    return sub_once(t, r"(?m)^([ \t]*)editMetadata->m_LockMetadata = gMain\.GetLockedMetadataFlag\(\);\n",
                    lambda m: m.group(0) + m.group(1) + "editMetadata->m_UseManual = gMain.GetManualUse() ? TRUE : FALSE;   /* " + mark + " */\n", "manual open")

def fix_manual_lib_h(t):
    mark = TAG + ": manual"
    if mark in t:
        return t
    t = sub_once(t, r"(?m)^([ \t]*)inline void SetLockedMetadataFlag \( const int flag \) *\n",
                 lambda m: (m.group(1) + "inline int GetManualUse () const { return m_ManualUse; }   // " + mark + ": 0 = manual metadata is off\n"
                            + m.group(1) + "inline void SetManualUse ( const int flag ) { m_ManualUse = flag; }\n\n" + m.group(0)), "libshuicast.h accessors")
    return sub_once(t, r"(?m)^([ \t]*)int[ \t]+m_LockSongTitle[ \t]*= 0;\n",
                    lambda m: m.group(0) + m.group(1) + "int                   m_ManualUse               = 1;   // " + mark + "\n", "libshuicast.h member")


def fix_manual_lib_cpp(t):
    mark = TAG + ": manual"
    if mark in t:
        return t
    t = sub_once(t, r"(?m)^([ \t]*)m_LockSongTitle = GetConfigVariable\( gAppName, \"LockMetadataFlag\", 0, desc \);\n",
                 lambda m: m.group(0) + m.group(1) + "m_ManualUse = GetConfigVariable( gAppName, \"ManualMetadataUse\", 1, desc );   // " + mark + "\n", "libshuicast read")
    t = sub_once(t, r"(?m)^([ \t]*)PutConfigVariable\( gAppName, \"LockMetadataFlag\", m_LockSongTitle \);\n",
                 lambda m: m.group(0) + m.group(1) + "PutConfigVariable( gAppName, \"ManualMetadataUse\", m_ManualUse );   // " + mark + "\n", "libshuicast write")
    return sub_once(t, r"(?m)^([ \t]*)AddConfigVariable\( \"LockMetadataFlag\" \);\n",
                    lambda m: m.group(0) + m.group(1) + "AddConfigVariable( \"ManualMetadataUse\" );   // " + mark + "\n", "libshuicast allow")


# encoder settings window: bring it to the front when an encoder is opened (double click / Configure)
def fix_cfgfront(t):
    mark = TAG + ": cfgfront"
    if mark in t:
        return t
    return sub_once(
        t,
        r"(?m)^([ \t]*)configDialog->GlobalsToDialog\( gEncoders\[iItem\] \);\n[ \t]*configDialog->ShowWindow\( SW_SHOW \);\n",
        lambda m: m.group(0)
        + m.group(1) + "/* " + mark + " */\n"
        + m.group(1) + "if (configDialog->IsIconic()) configDialog->ShowWindow( SW_RESTORE );\n"
        + m.group(1) + "configDialog->BringWindowToTop();\n"
        + m.group(1) + "configDialog->SetForegroundWindow();\n",
        "configure to front",
    )


# file -> fixes, applied in this order
P.patch_all([
    ("shuicast/MainWindow.cpp", [
        fix_meter, fix_mount, fix_list, fix_copy_cpp, fix_copy_log, fix_record_ui, fix_retry, fix_timer,
        fix_samedest, fix_conn_main, fix_metastart, fix_manual_main, fix_cfgfront,
    ]),
    ("shuicast/MainWindow.h", [fix_copy_h]),
    ("shuicast/resource.h", [fix_copy_res, fix_manual_res]),
    ("shuicast/shuicast.rc", [fix_copy_rc, fix_manual_rc]),
    ("shuicast/EditMetadata.h", [fix_manual_edit_h]),
    ("shuicast/EditMetadata.cpp", [fix_manual_edit_cpp]),
    ("shuicast/BasicSettings.cpp", [fix_comment, fix_conn_bs_cpp, fix_qualnum_bs]),
    ("libshuicast/libshuicast.cpp", [
        fix_fifo, fix_release, fix_ini_path, fix_record, fix_reply, fix_shortrec, fix_wav_hdr,
        fix_enc_limit, fix_fitname, fix_wav_first, fix_audiolock, fix_newname, fix_flacsend, fix_manual_lib_cpp,
    ]),
    ("libshuicast/libshuicast.h", [fix_record_h, fix_shortrec_h, fix_audiolock_h, fix_flacsend_h, fix_manual_lib_h]),
    ("shuicast/BasicSettings.h", [fix_conn_bs_h]),
    ("shuicast/AdvancedSettings.h", [fix_conn_adv_h]),
    ("shuicast/AdvancedSettings.cpp", [fix_conn_adv_cpp]),
    ("shuicast/Config.cpp", [fix_conn_config, fix_qualnum_config]),
])

print(TAG + ": done")
