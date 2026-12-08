#!/usr/bin/env python3
"""やさしく名刺ファイリング ビューワー (mdc.ymfv) への転送データ送信ツール。

DATA_DIR (既定 /data) にある *.dat (実体は iCARD 形式 ZIP) を選び、
スマホの LAN IP へ TCP 送信する小さな WebGUI。
.dat はフォルダに置くほか、画面からのアップロード / ドラッグ&ドロップでも追加できる。
依存は Python 標準ライブラリのみ。

使い方:
  1. 送信したい .dat を DATA_DIR に置くか、画面からアップロードする
  2. スマホでビューワーを起動し [転送] -> [WiFiで転送] を開いて受信待機にする
  3. この画面で .dat とスマホの IP を選んで [送信]
  ポートは 52865 -> 52864 の順に自動で試す (手動指定も可)。
  送信・アップロードの記録は LOG_DIR/send.log に残り、画面からダウンロードできる。
"""
import html
import json
import os
import re
import socket
import tempfile
import threading
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATA_DIR = os.environ.get("DATA_DIR", "/data")
LOG_DIR = os.environ.get("LOG_DIR", "/logs")
LOG_FILE = os.path.join(LOG_DIR, "send.log")
PORT = int(os.environ.get("PORT", "8080"))
AUTO_PORTS = (52865, 52864)
MAX_UPLOAD = 256 * 1024 * 1024  # 256MB
_log_lock = threading.Lock()

PAGE = """<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>名刺ビューワー転送</title>
<style>
 body { font-family: sans-serif; background:#1a1a1a; color:#eee; margin:2em auto; max-width:720px; padding:0 1em; }
 body.dragover { outline:3px dashed #e8912d; outline-offset:-8px; }
 h1 { font-size:1.2em; border-bottom:2px solid #e8912d; padding-bottom:.3em; }
 h2 { font-size:1em; margin-top:1.5em; }
 table { width:100%; border-collapse:collapse; margin:1em 0; }
 th, td { border:1px solid #444; padding:.4em .6em; text-align:left; }
 th { background:#2a2a2a; }
 input[type=text] { background:#222; color:#eee; border:1px solid #555; padding:.4em; width:12em; }
 select { background:#222; color:#eee; border:1px solid #555; padding:.4em; }
 button { background:#e8912d; color:#111; border:0; padding:.6em 2em; font-size:1em; cursor:pointer; }
 button:hover { background:#ffa63d; }
 button.sub { background:#444; color:#eee; padding:.4em 1.2em; font-size:.9em; }
 pre { background:#111; border:1px solid #444; padding:1em; white-space:pre-wrap; }
 .ok { color:#7dd87d; } .ng { color:#ff8080; }
 .note { color:#aaa; font-size:.9em; }
 #dropzone { border:2px dashed #555; padding:1.2em; text-align:center; color:#aaa; margin:1em 0; }
</style></head><body>
<h1>やさしく名刺ファイリング ビューワーへ転送</h1>
<p class="note">送信前に、スマホでビューワーの [転送] → [WiFiで転送] を開いて受信待機にしてください。</p>
__PERMS__
__RESULT__
<div id="dropzone">ここに .dat ファイルをドラッグ＆ドロップでも追加できます</div>
<form method="post" action="/upload" enctype="multipart/form-data">
<p><input type="file" name="datfile" accept=".dat">
<button type="submit" class="sub">アップロード</button></p>
</form>
<form method="post" action="/send">
<table>
<tr><th></th><th>ファイル</th><th>サイズ</th><th>更新日時</th></tr>
__ROWS__
</table>
<p>スマホの IP アドレス: <input type="text" name="ip" placeholder="192.168.1.23" required>
ポート: <select name="port">
<option value="auto">自動 (52865 → 52864)</option>
<option value="52865">52865</option>
<option value="52864">52864</option>
</select></p>
<p><button type="submit">送信</button></p>
</form>
<p><a href="/log" style="color:#e8912d;">送信ログをダウンロード</a></p>
<h2>最近のログ</h2>
<pre>__LOGTAIL__</pre>
<script>
(function () {
  var dz = document.getElementById('dropzone');
  function stop(e) { e.preventDefault(); e.stopPropagation(); }
  ['dragenter', 'dragover'].forEach(function (ev) {
    document.addEventListener(ev, function (e) { stop(e); document.body.classList.add('dragover'); });
  });
  ['dragleave', 'drop'].forEach(function (ev) {
    document.addEventListener(ev, function (e) { stop(e); document.body.classList.remove('dragover'); });
  });
  document.addEventListener('drop', function (e) {
    var files = e.dataTransfer.files;
    if (!files || !files.length) return;
    var f = files[0];
    if (!/\.dat$/i.test(f.name)) { alert('.dat ファイルだけアップロードできます'); return; }
    var fd = new FormData();
    fd.append('datfile', f);
    dz.textContent = 'アップロード中: ' + f.name;
    fetch('/upload', { method: 'POST', body: fd, headers: { 'X-Fetch': '1' } })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (j.ok) { location.href = '/?sel=' + encodeURIComponent(j.name); }
        else { alert('アップロード失敗: ' + (j.error || '')); dz.textContent = 'ここに .dat ファイルをドラッグ＆ドロップでも追加できます'; }
      })
      .catch(function (err) { alert('アップロード失敗: ' + err); });
  });
})();
</script>
</body></html>"""


def log_event(lines, ok=None):
    """ログを永続ファイルへ追記する (1行ごとにタイムスタンプ付き)。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    mark = "" if ok is None else (" [成功]" if ok else " [失敗]")
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with _log_lock:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                for i, ln in enumerate(lines):
                    f.write(f"{now} {ln}{mark if i == len(lines) - 1 else ''}\n")
    except OSError:
        pass


def read_log_tail(n=15):
    try:
        with open(LOG_FILE, encoding="utf-8") as f:
            return "".join(f.readlines()[-n:])
    except OSError:
        return ""


def list_dat_files():
    files = []
    try:
        for name in sorted(os.listdir(DATA_DIR)):
            if name.lower().endswith(".dat"):
                p = os.path.join(DATA_DIR, name)
                if os.path.isfile(p):
                    st = os.stat(p)
                    files.append((name, st.st_size, datetime.fromtimestamp(st.st_mtime)))
    except OSError:
        pass
    return files


def _probe_write(dirpath):
    """実際に探りファイルを作って消し、書き込み可否を実測する (ACL 環境でも正確)。"""
    try:
        os.makedirs(dirpath, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=dirpath, prefix=".perm_probe_")
        os.write(fd, b"ok")
        os.close(fd)
        os.unlink(tmp)
        return True
    except OSError:
        return False


def check_permissions():
    """フォルダ権限の実測結果を返す。

    DATA_DIR: 一覧可否 (read) / 書き込み (write) / 既存 .dat の読み取り (file_read)
    LOG_DIR: 書き込み (write) / 既存 send.log の読み取り (file_read)
    """
    res = {"data": {}, "log": {}}
    try:
        names = os.listdir(DATA_DIR)
        res["data"]["read"] = True
    except OSError:
        names = []
        res["data"]["read"] = False
    res["data"]["write"] = _probe_write(DATA_DIR)
    dats = [n for n in names if n.lower().endswith(".dat")]
    if dats:
        try:
            with open(os.path.join(DATA_DIR, dats[0]), "rb") as f:
                f.read(1)
            res["data"]["file_read"] = True
        except OSError:
            res["data"]["file_read"] = False
    else:
        res["data"]["file_read"] = None
    res["log"]["write"] = _probe_write(LOG_DIR)
    if os.path.exists(LOG_FILE):
        try:
            with open(LOG_FILE, "rb") as f:
                f.read(1)
            res["log"]["file_read"] = True
        except OSError:
            res["log"]["file_read"] = False
    else:
        res["log"]["file_read"] = None
    return res


def render_perm_status():
    r = check_permissions()

    def mark(v):
        if v is None:
            return '<span style="color:#aaa;">―</span>'
        return '<span class="ok">○</span>' if v else '<span class="ng">×</span>'

    problems = []
    if not r["data"]["read"]:
        problems.append("データフォルダが読めません（一覧が出ません）")
    if r["data"]["file_read"] is False:
        problems.append(".dat ファイルが読み取れません（送信できません）")
    if not r["data"]["write"]:
        problems.append("データフォルダへ書き込めません（アップロードが保存できません）")
    if not r["log"]["write"]:
        problems.append("ログフォルダへ書き込めません（送信ログが残りません）")
    if r["log"]["file_read"] is False:
        problems.append("ログファイルが読み取れません（ダウンロードできません）")
    warn = ""
    if problems:
        warn = '<p class="ng">' + "<br>".join("⚠ " + html.escape(p) for p in problems) + "</p>"
    return (
        '<table style="margin:.5em 0;">'
        f"<tr><th>データフォルダ ({html.escape(DATA_DIR)})</th>"
        f"<td>一覧 {mark(r['data']['read'])}</td><td>書込 {mark(r['data']['write'])}</td>"
        f"<td>.dat 読取 {mark(r['data']['file_read'])}</td></tr>"
        f"<tr><th>ログフォルダ ({html.escape(LOG_DIR)})</th>"
        f"<td>書込 {mark(r['log']['write'])}</td><td>ログ読取 {mark(r['log']['file_read'])}</td><td></td></tr>"
        "</table>" + warn
    )


def render(result_html="", selected=None):
    rows = ""
    files = list_dat_files()
    if not files:
        rows = '<tr><td colspan="4">.dat ファイルがありません（フォルダに置くか、上のアップロード／ドラッグ＆ドロップで追加してください）</td></tr>'
    for i, (name, size, mtime) in enumerate(files):
        checked = " checked" if (name == selected or (selected is None and i == 0)) else ""
        rows += (
            f'<tr><td><input type="radio" name="file" value="{html.escape(name, quote=True)}"{checked}></td>'
            f"<td>{html.escape(name)}</td><td>{size:,}</td><td>{mtime:%Y-%m-%d %H:%M}</td></tr>"
        )
    tail = read_log_tail()
    return (
        PAGE.replace("__PERMS__", render_perm_status())
        .replace("__RESULT__", result_html)
        .replace("__ROWS__", rows)
        .replace("__LOGTAIL__", html.escape(tail) if tail else "(まだログがありません)")
    )


BLOCK = 1036  # 受信側 (公式ビューワー) の固定ブロック長
PAYLOAD_PER_BLOCK = 1024


def frame_data(data):
    """公式ビューワーの WiFi 受信形式にフレーム化する。

    実機の受信コード解析 (2026-12-08) で判明した形式:
    - 全ブロック 1036 バイト固定。受信側は 1036 バイト溜めてから処理する
    - 先頭ブロック: byte[0]=0x0A、byte[4..7]=総バイト数 (u32 LE)
    - データブロック: byte[0]=0x0B、byte[4..5]=ペイロード長 (u16 LE, 最大1024)、
      byte[12..] にペイロード。末尾ブロックも 1036 バイトにゼロ詰めする
    - 接続を閉じると受信側が「書込済み長 == 宣言した総長」を照合して取り込む
    """
    out = bytearray()
    head = bytearray(BLOCK)
    head[0] = 0x0A
    head[4:8] = len(data).to_bytes(4, "little")
    out += head
    for i in range(0, len(data), PAYLOAD_PER_BLOCK):
        chunk = data[i : i + PAYLOAD_PER_BLOCK]
        blk = bytearray(BLOCK)
        blk[0] = 0x0B
        blk[4:6] = len(chunk).to_bytes(2, "little")
        blk[12 : 12 + len(chunk)] = chunk
        out += blk
    return bytes(out)


def try_send(ip, port, data, log):
    try:
        s = socket.create_connection((ip, port), timeout=5)
    except OSError as e:
        log.append(f"port {port}: 接続失敗 ({e})")
        return False
    with s:
        s.sendall(data)
        s.shutdown(socket.SHUT_WR)
        log.append(f"port {port}: {len(data):,} バイト送信")
        s.settimeout(10)
        try:
            resp = s.recv(4096)
            if resp:
                log.append(f"port {port}: 応答あり ({len(resp)} バイト)")
        except OSError:
            pass
    return True


def do_send(params):
    name = params.get("file", [""])[0]
    ip = params.get("ip", [""])[0].strip()
    port_sel = params.get("port", ["auto"])[0]
    log = []
    if not name or os.path.basename(name) != name:
        return False, ["ファイルの指定が不正です"]
    path = os.path.join(DATA_DIR, name)
    if not os.path.isfile(path):
        return False, [f"ファイルが見つかりません: {name}"]
    try:
        socket.inet_aton(ip)
    except OSError:
        return False, [f"IP アドレスの形式が不正です: {ip}"]
    try:
        data = open(path, "rb").read()
    except OSError as e:
        return False, [f"ファイルが読み取れません: {name} ({e})"]
    framed = frame_data(data)
    log.append(
        f"送信先 {ip} / ファイル {name} ({len(data):,} バイト"
        f" → フレーム化 {len(framed):,} バイト / {len(framed) // BLOCK} ブロック)"
    )
    ports = AUTO_PORTS if port_sel == "auto" else (int(port_sel),)
    for p in ports:
        if try_send(ip, p, framed, log):
            log.append("送信完了。スマホ側の画面で取り込み結果を確認してください。")
            return True, log
    log.append("どちらのポートにも接続できませんでした。スマホが受信待機画面か確認してください。")
    return False, log


def parse_multipart_file(body, content_type):
    """multipart/form-data から name="datfile" の (filename, bytes) を取り出す。"""
    m = re.search(r"boundary=([^;]+)", content_type or "")
    if not m:
        return None, None
    boundary = m.group(1).strip().strip('"').encode()
    delimiter = b"--" + boundary
    for part in body.split(delimiter):
        if b'name="datfile"' not in part:
            continue
        head, sep, content = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        fm = re.search(rb'filename="([^"]*)"', head)
        if not fm:
            continue
        filename = fm.group(1).decode("utf-8", errors="replace")
        if content.endswith(b"\r\n"):
            content = content[:-2]
        return filename, content
    return None, None


def do_upload(filename, content):
    """アップロードされた .dat を DATA_DIR へ保存する。(ok, message) を返す。"""
    if filename is None:
        return False, "ファイルが含まれていません"
    name = os.path.basename(filename.replace("\\", "/"))
    if not name.lower().endswith(".dat"):
        return False, ".dat ファイルだけアップロードできます"
    if len(content) > MAX_UPLOAD:
        return False, f"ファイルが大きすぎます (上限 {MAX_UPLOAD // (1024 * 1024)}MB)"
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(os.path.join(DATA_DIR, name), "wb") as f:
            f.write(content)
    except OSError as e:
        return False, f"保存に失敗しました ({e})"
    log_event([f"アップロード: {name} ({len(content):,} バイト)"], ok=True)
    return True, name


class Handler(BaseHTTPRequestHandler):
    def _send_html(self, text):
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/log":
            try:
                body = open(LOG_FILE, "rb").read()
            except OSError:
                body = b""
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header(
                "Content-Disposition", 'attachment; filename="meishi-sender.log"'
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/health":
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        qs = urllib.parse.parse_qs(parsed.query)
        self._send_html(render(selected=qs.get("sel", [None])[0]))

    def do_POST(self):
        if self.path == "/upload":
            length = int(self.headers.get("Content-Length", 0))
            if length > MAX_UPLOAD + 1024 * 1024:
                self.send_error(413, "too large")
                return
            body = self.rfile.read(length)
            filename, content = parse_multipart_file(
                body, self.headers.get("Content-Type", "")
            )
            ok, msg = do_upload(filename, content if content is not None else b"")
            if self.headers.get("X-Fetch"):
                payload = (
                    {"ok": True, "name": msg}
                    if ok
                    else {"ok": False, "error": msg}
                )
                data = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif ok:
                self.send_response(303)
                self.send_header(
                    "Location", "/?sel=" + urllib.parse.quote(msg)
                )
                self.end_headers()
            else:
                self._send_html(
                    render(f'<p class="ng">アップロード失敗: {html.escape(msg)}</p>')
                )
            return
        if self.path != "/send":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", 0))
        params = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
        ok, log = do_send(params)
        log_event(log, ok=ok)
        cls = "ok" if ok else "ng"
        mark = "成功" if ok else "失敗"
        result = f'<p class="{cls}">送信結果: {mark}</p><pre>{html.escape(chr(10).join(log))}</pre>'
        self._send_html(render(result, selected=params.get("file", [None])[0]))

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    print(f"DATA_DIR={DATA_DIR} LOG_DIR={LOG_DIR} PORT={PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
