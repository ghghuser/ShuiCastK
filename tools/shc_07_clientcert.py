#!/usr/bin/env python3
"""
shc_07_clientcert.py - TLS のクライアント証明書 (ShuiCast)。06 の後に適用する

  サーバーが「クライアント証明書を出してください」と要求する場合のために、
  Windows の「個人」証明書ストアにある証明書を、SHA-256 指紋で指定して送れるようにする。

  * 基本設定 (Basic Settings) の Use TLS の下に「Client Cert (SHA-256)」欄と「Select...」ボタンを追加
    (画面を縦に17伸ばす)。欄が空なら今まで通り (クライアント証明書は送らない)
  * 設定ファイルのキー ServerTLSClientCert (エンコーダーごと)
  * 使えない時 (ストアにない / 期限切れ / 秘密鍵がない / 指紋の書き方が違う) は、
    理由をログに出して、そのエンコーダーだけ接続を止める。他のエンコーダーには影響しない
  * 「Select...」には、使える証明書 (期限内で秘密鍵がある) だけを出す

使い方:  python tools/shc_07_clientcert.py trunk
冪等。アンカーが見つからなければエラーで停止。
"""

import re

import patchlib as P

TAG = "shuicast_clientcert"
P.init(TAG)
from patchlib import fail, sub_once, after, patch_file, c_wide  # noqa: E402

MARK = TAG + ": cert"
GROW = 17
CERT_W = 125
SEL_X = 241
SEL_W = 45
LABEL = "Client Cert (SHA-256)"


# ---------------------------------------------------------------- tlsclient.h
HELPERS = r'''/* shuicast_clientcert: cert: client certificate from the personal store (Current User - Personal) */
static int tlsc_norm_fp(const char *in, char *out)
{
    int n = 0;
    for (; *in; in++) {
        char ch = *in;
        if (ch == ' ' || ch == ':' || ch == '-' || ch == '\t' || ch == '\r' || ch == '\n') {
            continue;
        }
        if (ch >= 'a' && ch <= 'f') {
            ch = (char) (ch - 'a' + 'A');
        }
        if (!((ch >= '0' && ch <= '9') || (ch >= 'A' && ch <= 'F'))) {
            return 0;
        }
        if (n >= 64) {
            return 0;
        }
        out[n++] = ch;
    }
    out[n] = '\000';
    return n == 64;
}

/* returns the certificate (free with CertFreeCertificateContext) or NULL with err filled */
static PCCERT_CONTEXT tlsc_find_client_cert(const char *fpText, char *err, int errlen)
{
    char           want[80];
    HCERTSTORE     st;
    PCCERT_CONTEXT c = NULL;
    PCCERT_CONTEXT found = NULL;
    DWORD          len = 0;

    if (!tlsc_norm_fp(fpText, want)) {
        _snprintf(err, errlen, "client certificate: the setting is not a SHA-256 fingerprint (64 hex digits)");
        return NULL;
    }
    st = CertOpenSystemStoreA(0, "MY");
    if (st == NULL) {
        _snprintf(err, errlen, "client certificate: cannot open the personal certificate store");
        return NULL;
    }
    while ((c = CertEnumCertificatesInStore(st, c)) != NULL) {
        unsigned char hash[32];
        DWORD         hl = sizeof(hash);
        char          hex[65];
        int           k;
        if (!CertGetCertificateContextProperty(c, CERT_SHA256_HASH_PROP_ID, hash, &hl) || hl != 32) {
            continue;
        }
        for (k = 0; k < 32; k++) {
            _snprintf(hex + k * 2, 3, "%02X", hash[k]);
        }
        hex[64] = '\000';
        if (strcmp(hex, want) == 0) {
            found = CertDuplicateCertificateContext(c);
            CertFreeCertificateContext(c);
            break;
        }
    }
    CertCloseStore(st, 0);
    if (found == NULL) {
        _snprintf(err, errlen, "client certificate: not found in the personal certificate store (SHA-256 %s)", want);
        return NULL;
    }
    if (CertVerifyTimeValidity(NULL, found->pCertInfo) != 0) {
        _snprintf(err, errlen, "client certificate: expired or not valid yet (SHA-256 %s)", want);
        CertFreeCertificateContext(found);
        return NULL;
    }
    if (!CertGetCertificateContextProperty(found, CERT_KEY_PROV_INFO_PROP_ID, NULL, &len)) {
        _snprintf(err, errlen, "client certificate: no private key for it (SHA-256 %s)", want);
        CertFreeCertificateContext(found);
        return NULL;
    }
    return found;
}

'''


def fix_tlsclient(t):
    if MARK in t:
        return t
    t = sub_once(
        t,
        r"/\*\n \* Handshake on a connected socket\.",
        lambda m: HELPERS + m.group(0),
        "tlsclient.h handshake comment",
    )
    t = sub_once(
        t,
        r"static int tlsc_attach\(SOCKET s, const char \*host, const char \*pinned, tlsc_trust_fn trust, void \*trustCtx,\n",
        "static int tlsc_attach(SOCKET s, const char *host, const char *pinned, const char *clientFp, tlsc_trust_fn trust, void *trustCtx,\n",
        "tlsclient.h tlsc_attach signature",
    )
    t = sub_once(
        t,
        r"    PCCERT_CONTEXT  cert = NULL;\n",
        lambda m: m.group(0) + "    PCCERT_CONTEXT  ccert = NULL;   /* " + MARK + " */\n",
        "tlsclient.h locals",
    )
    t = sub_once(
        t,
        r"(    scred\.dwFlags = SCH_CRED_NO_DEFAULT_CREDS[^\n]*\n)",
        lambda m: m.group(1)
        + "    if (clientFp != NULL && clientFp[0] != '\\000') {   /* " + MARK + " */\n"
        + "        ccert = tlsc_find_client_cert(clientFp, err, errlen);\n"
        + "        if (ccert == NULL) {\n"
        + "            tlsc_free_conn(c);\n"
        + "            return 0;\n"
        + "        }\n"
        + "        scred.cCreds = 1;\n"
        + "        scred.paCred = &ccert;\n"
        + "        scred.dwFlags &= ~SCH_CRED_NO_DEFAULT_CREDS;\n"
        + "    }\n",
        "tlsclient.h SCHANNEL_CRED flags",
    )
    t = sub_once(
        t,
        r'(        _snprintf\(err, errlen, "AcquireCredentialsHandle failed \(0x%08lX\)", \(unsigned long\) ss\);\n)',
        lambda m: m.group(1) + "        if (ccert != NULL) CertFreeCertificateContext(ccert);\n",
        "tlsclient.h AcquireCredentialsHandle failure",
    )
    t = sub_once(
        t,
        r'(        _snprintf\(err, errlen, "too many TLS connections"\);\n)',
        lambda m: m.group(1) + "        if (ccert != NULL) CertFreeCertificateContext(ccert);\n",
        "tlsclient.h too many connections",
    )
    t = sub_once(
        t,
        r'            _snprintf\(err, errlen, "server asks for a client certificate \(not supported\)"\);\n',
        '            if (ccert != NULL) {\n'
        '                _snprintf(err, errlen, "client certificate: the server did not accept the certificate that was sent");\n'
        '            }\n'
        '            else {\n'
        '                _snprintf(err, errlen, "client certificate: the server asks for one, but none is set (Basic Settings - Client Cert)");\n'
        '            }\n',
        "tlsclient.h incomplete credentials",
    )
    t = sub_once(
        t,
        r"done:\n    if \(cert != NULL\) \{\n",
        "done:\n    if (ccert != NULL) {\n        CertFreeCertificateContext(ccert);\n    }\n    if (cert != NULL) {\n",
        "tlsclient.h done label",
    )
    return t


# ---------------------------------------------------------------- libshuicast
def fix_lib_h(t):
    if "m_TLSClientCert" in t:
        return t
    return sub_once(
        t,
        r"([ \t]*)char([ \t]+)m_TLSPinned\[80\][ \t]*= \"\";\n",
        lambda m: m.group(0) + m.group(1) + "char" + m.group(2) + "m_TLSClientCert[80]   = \"\";   /* " + MARK + " */\n",
        "libshuicast.h m_TLSPinned",
    )


def fix_lib_cpp(t):
    if "m_TLSClientCert" in t:
        return t
    t = sub_once(
        t,
        r"if \(tlsc_attach\(s, g->m_Server, g->m_TLSPinned, acTlsTrust, g, fp, &certErr, err, sizeof\(err\)\)\) \{",
        "if (tlsc_attach(s, g->m_Server, g->m_TLSPinned, g->m_TLSClientCert, acTlsTrust, g, fp, &certErr, err, sizeof(err))) {",
        "libshuicast.cpp tlsc_attach call",
    )
    t = sub_once(
        t,
        r'(\t\tg->SetServerStatus\( )"TLS failed \(see log\)"( \);)',
        lambda m: m.group(1) + '(strstr(err, "client certificate") != NULL ? "TLS client certificate failed (see log)" : "TLS failed (see log)")' + m.group(2),
        "libshuicast.cpp status text",
    )
    t = after(
        t,
        r'    GetConfigVariable\( gAppName, "ServerTLSTrustedCert", "", m_TLSPinned, sizeof\( m_TLSPinned \), NULL \);\n',
        '    GetConfigVariable( gAppName, "ServerTLSClientCert", "", m_TLSClientCert, sizeof( m_TLSClientCert ), NULL );   /* ' + MARK + ' */\n',
        "libshuicast.cpp read",
    )
    t = after(
        t,
        r'    PutConfigVariable\( gAppName, "ServerTLSTrustedCert", m_TLSPinned \);\n',
        '    PutConfigVariable( gAppName, "ServerTLSClientCert", m_TLSClientCert );\n',
        "libshuicast.cpp write",
    )
    t = after(
        t,
        r'    AddConfigVariable\( "ServerTLSTrustedCert" \);\n',
        '    AddConfigVariable( "ServerTLSClientCert" );\n',
        "libshuicast.cpp allow-list",
    )
    return t


# ---------------------------------------------------------------- resource.h / rc
def fix_resource(t):
    if "IDC_CLIENTCERT" in t:
        return t
    return after(
        t,
        r"#define IDC_ENCCOMMENT[^\n]*\n",
        "#define IDC_CLIENTCERT\t\t\t\t\t1995\n#define IDC_CLIENTCERT_SELECT\t\t\t1996\n",
        "resource.h IDC_ENCCOMMENT",
    )


def grow(m):
    return m.group(1) + str(int(m.group(2)) + GROW)


def rc_block(t, header, func, label):
    m = re.search(r"^" + header + r".*?^END", t, re.S | re.M)
    if not m:
        fail("shuicast.rc: block not found: " + label)
    return t[: m.start()] + func(m.group(0)) + t[m.end():]


def fix_rc(t):
    if "IDC_CLIENTCERT" in t:
        return t

    def config_dlg(b):
        b = sub_once(b, r"(IDD_CONFIG DIALOGEX \d+, \d+, \d+, )(\d+)", grow, "rc IDD_CONFIG height")
        b = sub_once(b, r'(IDC_TAB1,"SysTabControl32",WS_TABSTOP,\d+,\d+,\d+,)(\d+)', grow, "rc tab height")
        b = sub_once(b, r'(DEFPUSHBUTTON\s+"OK",IDOK,\d+,)(\d+)', grow, "rc OK button")
        b = sub_once(b, r'(PUSHBUTTON\s+"Cancel",IDCANCEL,\d+,)(\d+)', grow, "rc Cancel button")
        return b

    def basic_page(b):
        b = sub_once(b, r"(IDD_PROPPAGE_LARGE DIALOGEX \d+, \d+, \d+, )(\d+)", grow, "rc page height")
        b = sub_once(b, r'(GROUPBOX\s+"General Settings",IDC_STATIC,\d+,\d+,\d+,)(\d+)', grow, "rc group height")
        b = sub_once(b, r'(GROUPBOX\s+"Multi ASIO Channels",IDC_ASIOGROUPBOX,\d+,)(\d+)', grow, "rc ASIO group")
        b = sub_once(b, r"(COMBOBOX\s+IDC_MULTIASIOCHANNEL,\d+,)(\d+)", grow, "rc ASIO combo 1")
        b = sub_once(b, r"(COMBOBOX\s+IDC_MULTIASIOCHANNEL2,\d+,)(\d+)", grow, "rc ASIO combo 2")
        m = re.search(r"[ \t]*EDITTEXT\s+IDC_ENCCOMMENT,\d+,(\d+),\d+,14[^\n]*\n", b)
        if not m:
            fail("shuicast.rc: IDC_ENCCOMMENT not found")
        y = int(m.group(1))          # the Client Cert row takes the place of Comment; Comment moves down
        add = (
            "    EDITTEXT        IDC_CLIENTCERT,112,%d,%d,14,ES_AUTOHSCROLL\n" % (y, CERT_W)
            + '    PUSHBUTTON      "Select...",IDC_CLIENTCERT_SELECT,%d,%d,%d,14\n' % (SEL_X, y, SEL_W)
        )
        b = b[: m.start()] + add + b[m.start(): m.start(1)] + str(y + GROW) + b[m.end(1):]   # tab order: Client Cert before Comment
        b = sub_once(
            b,
            r'(    RTEXT\s+"Comment",IDC_STATIC,\d+,)(\d+)(,\d+,8\n)',
            lambda mm: '    RTEXT           "%s",IDC_STATIC,12,%d,91,8\n' % (LABEL, y + 2) + mm.group(1) + str(int(mm.group(2)) + GROW) + mm.group(3),
            "rc Comment label",
        )
        return b

    t = rc_block(t, r"IDD_CONFIG DIALOGEX", config_dlg, "IDD_CONFIG")
    t = rc_block(t, r"IDD_PROPPAGE_LARGE DIALOGEX", basic_page, "IDD_PROPPAGE_LARGE")
    return t


# ---------------------------------------------------------------- BasicSettings
SELECT_FUNC = (
    "/* " + MARK + ": pick a client certificate from the personal store (only usable ones are listed) */\n"
    "void CBasicSettings::OnClientCertSelect()\n"
    "{\n"
    "\tHCERTSTORE\t\thMy;\n"
    "\tHCERTSTORE\t\thTmp;\n"
    "\tPCCERT_CONTEXT\tc = NULL;\n"
    "\tPCCERT_CONTEXT\tsel;\n"
    "\tint\t\t\t\tn = 0;\n"
    "\n"
    "\thMy = CertOpenSystemStoreA(0, \"MY\");\n"
    "\tif (hMy == NULL) {\n"
    "\t\tMessageBoxW(m_hWnd, L\"@OPENFAIL@\", L\"@TITLE@\", MB_OK | MB_ICONWARNING);\n"
    "\t\treturn;\n"
    "\t}\n"
    "\thTmp = CertOpenStore(CERT_STORE_PROV_MEMORY, 0, 0, 0, NULL);\n"
    "\tif (hTmp == NULL) {\n"
    "\t\tCertCloseStore(hMy, 0);\n"
    "\t\treturn;\n"
    "\t}\n"
    "\twhile ((c = CertEnumCertificatesInStore(hMy, c)) != NULL) {\n"
    "\t\tDWORD len = 0;\n"
    "\t\tif (CertVerifyTimeValidity(NULL, c->pCertInfo) != 0) continue;\n"
    "\t\tif (!CertGetCertificateContextProperty(c, CERT_KEY_PROV_INFO_PROP_ID, NULL, &len)) continue;\n"
    "\t\tif (CertAddCertificateContextToStore(hTmp, c, CERT_STORE_ADD_ALWAYS, NULL)) n++;\n"
    "\t}\n"
    "\tif (n == 0) {\n"
    "\t\tMessageBoxW(m_hWnd, L\"@NONE@\", L\"@TITLE@\", MB_OK | MB_ICONINFORMATION);\n"
    "\t\tCertCloseStore(hTmp, 0);\n"
    "\t\tCertCloseStore(hMy, 0);\n"
    "\t\treturn;\n"
    "\t}\n"
    "\tsel = CryptUIDlgSelectCertificateFromStore(hTmp, m_hWnd, L\"@TITLE@\", L\"@DISPLAY@\", 0, 0, NULL);\n"
    "\tif (sel != NULL) {\n"
    "\t\tunsigned char\thash[32];\n"
    "\t\tDWORD\t\t\thl = sizeof(hash);\n"
    "\t\tchar\t\t\thex[65];\n"
    "\t\tint\t\t\t\tk;\n"
    "\t\tif (CertGetCertificateContextProperty(sel, CERT_SHA256_HASH_PROP_ID, hash, &hl) && hl == 32) {\n"
    "\t\t\tfor (k = 0; k < 32; k++) {\n"
    "\t\t\t\t_snprintf(hex + k * 2, 3, \"%02X\", hash[k]);\n"
    "\t\t\t}\n"
    "\t\t\thex[64] = '\\000';\n"
    "\t\t\t::SetDlgItemTextA(m_hWnd, IDC_CLIENTCERT, hex);\n"
    "\t\t}\n"
    "\t\tCertFreeCertificateContext(sel);\n"
    "\t}\n"
    "\tCertCloseStore(hTmp, 0);\n"
    "\tCertCloseStore(hMy, 0);\n"
    "}\n"
    "\n"
)

MSG_OPENFAIL = "個人用の証明書ストアを開けませんでした。"
MSG_NONE = "使える証明書がありません。\n\n「個人」の証明書ストアに、秘密鍵があり、期限が切れていない証明書を入れてください。"
MSG_TITLE = "クライアント証明書を選ぶ"
MSG_DISPLAY = "サーバーに送るクライアント証明書を選んでください。"


def select_func():
    f = SELECT_FUNC
    f = f.replace("@OPENFAIL@", c_wide(MSG_OPENFAIL))
    f = f.replace("@NONE@", c_wide(MSG_NONE))
    f = f.replace("@TITLE@", c_wide(MSG_TITLE))
    f = f.replace("@DISPLAY@", c_wide(MSG_DISPLAY))
    return f


def fix_bs_h(t):
    if "m_ClientCert" in t:
        return t
    t = sub_once(
        t,
        r"([ \t]*)BOOL([ \t]+)m_UseTLS;\n",
        lambda m: m.group(0) + m.group(1) + "CString" + m.group(2) + "m_ClientCert;   // " + MARK + "\n",
        "BasicSettings.h m_UseTLS",
    )
    t = sub_once(
        t,
        r"([ \t]*)afx_msg void (OnJointstereo|OnJointStereo)\(\);\n",
        lambda m: m.group(0) + m.group(1) + "afx_msg void OnClientCertSelect();   // " + MARK + "\n",
        "BasicSettings.h handler",
    )
    return t


def fix_bs_cpp(t):
    if MARK in t:
        return t
    t = sub_once(
        t,
        r'#include "BasicSettings.h"\n',
        lambda m: m.group(0)
        + "#include <wincrypt.h>   /* " + MARK + " */\n"
        + "#include <cryptuiapi.h>\n"
        + "#pragma comment(lib, \"crypt32.lib\")\n"
        + "#pragma comment(lib, \"cryptui.lib\")\n"
        + "#ifndef CERT_SHA256_HASH_PROP_ID\n"
        + "#define CERT_SHA256_HASH_PROP_ID 107\n"
        + "#endif\n",
        "BasicSettings.cpp include",
    )
    t = after(
        t,
        r"\tm_UseTLS = FALSE;\n",
        '\tm_ClientCert = _T("");   /* ' + MARK + ' */\n',
        "BasicSettings.cpp ctor",
    )
    t = after(
        t,
        r"\tDDX_Check\(pDX, IDC_USE_TLS, m_UseTLS\);\n",
        "\tDDX_Text(pDX, IDC_CLIENTCERT, m_ClientCert);   // " + MARK + "\n",
        "BasicSettings.cpp DDX",
    )
    t = sub_once(
        t,
        r"(\tON_BN_CLICKED\(IDC_JOINTSTEREO, (?:OnJointstereo|OnJointStereo)\)\n)",
        lambda m: m.group(1) + "\tON_BN_CLICKED(IDC_CLIENTCERT_SELECT, OnClientCertSelect)\n",
        "BasicSettings.cpp message map",
    )
    t = after(
        t,
        r"\tCDialog::OnInitDialog\(\);\n",
        "\t/* " + MARK + ": a SHA-256 fingerprint is 64 hex digits (room for separators) */\n"
        "\t{\n"
        "\t\tCWnd *pCert = GetDlgItem(IDC_CLIENTCERT);\n"
        "\t\tif (pCert != NULL) {\n"
        "\t\t\tpCert->SendMessage(EM_LIMITTEXT, 79, 0);\n"
        "\t\t}\n"
        "\t}\n",
        "BasicSettings.cpp OnInitDialog",
    )
    t = sub_once(
        t,
        r"(?m)^(// shuicast_stability: lock: while connected[^\n]*\n)",
        lambda m: select_func() + m.group(1),
        "BasicSettings.cpp before ApplyEncoderLock",
    )
    return t


# ---------------------------------------------------------------- Config.cpp
def fix_config(t):
    if "m_ClientCert" in t:
        return t
    t = sub_once(
        t,
        r"([ \t]*)basicSettings->m_UseTLS = encoder->m_UseTLS \? TRUE : FALSE;\n",
        lambda m: m.group(0) + m.group(1) + "basicSettings->m_ClientCert = encoder->m_TLSClientCert;   /* " + MARK + " */\n",
        "Config.cpp dialog <- encoder",
    )
    t = sub_once(
        t,
        r"([ \t]*)encoder->m_UseTLS = basicSettings->m_UseTLS \? 1 : 0;\n",
        lambda m: m.group(0)
        + m.group(1) + "strncpy( encoder->m_TLSClientCert, LPCSTR( basicSettings->m_ClientCert ), sizeof( encoder->m_TLSClientCert ) - 1 );   /* " + MARK + " */\n"
        + m.group(1) + "encoder->m_TLSClientCert[sizeof( encoder->m_TLSClientCert ) - 1] = '\\000';\n",
        "Config.cpp encoder <- dialog",
    )
    return t


patch_file("libshuicast/tlsclient.h", fix_tlsclient)
patch_file("libshuicast/libshuicast.h", fix_lib_h)
patch_file("libshuicast/libshuicast.cpp", fix_lib_cpp)
patch_file("shuicast/resource.h", fix_resource)
patch_file("shuicast/shuicast.rc", fix_rc)
patch_file("shuicast/BasicSettings.h", fix_bs_h)
patch_file("shuicast/BasicSettings.cpp", fix_bs_cpp)
patch_file("shuicast/Config.cpp", fix_config)
print(TAG + ": done")
