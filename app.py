#!/usr/bin/env python3
"""やさしく名刺ファイリング ビューワー (mdc.ymfv) への転送データ送信ツール。

DATA_DIR (既定 /data) に置かれた *.dat (実体は iCARD 形式 ZIP) を選び、
スマホの LAN IP へ TCP 送信するだけの小さな WebGUI。
依存は Python 標準ライブラリのみ。

使い方:
  1. 送信したい .dat を DATA_DIR に置く (NAS の共有フォルダ等から)
  2. スマホでビューワーを起動し [転送] -> [WiFiで転送] を開いて受信待機にする
  3. この画面で .dat とスマホの IP を選んで [送信]
  ポートは 52865 -> 52864 の順に自動で試す (手動指定も可)。
"""
import html
import os
import socket
import threading
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATA_DIR = os.environ.get("DATA_DIR", "/data")
LOG_DIR = os.environ.get("LOG_DIR", "/logs")
LOG_FILE = os.path.join(LOG_DIR, "send.log")
PORT = int(os.environ.get("PORT", "8080"))
AUTO_PORTS = (52865, 52864)
_log_lock = threading.Lock()


def log_event(lines, ok=None):
    """送信ログを永続ファイルへ追記する (1行ごとにタイムスタンプ付き)。"""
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

PAGE = """<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>名刺ビューワー転送</title>
<style>
 body {{ font-family: sans-serif; background:#1a1a1a; color:#eee; margin:2em auto; max-width:720px; padding:0 1em; }}
 h1 {{ font-size:1.2em; border-bottom:2px solid #e8912d; padding-bottom:.3em; }}
 table {{ width:100%; border-collapse:collapse; margin:1em 0; }}
 th, td {{ border:1px solid #444; padding:.4em .6em; text-align:left; }}
 th {{ background:#2a2a2a; }}
 tr.sel td {{ background:#33302a; }}
 input[type=text] {{ background:#222; color:#eee; border:1px solid #555; padding:.4em; width:12em; }}
 select {{ background:#222; color:#eee; border:1px solid #555; padding:.4em; }}
 button {{ background:#e8912d; color:#111; border:0; padding:.6em 2em; font-size:1em; cursor:pointer; }}
 button:hover {{ background:#ffa63d; }}
 pre {{ background:#111; border:1px solid #444; padding:1em; white-space:pre-wrap; }}
 .ok {{ color:#7dd87d; }} .ng {{ color:#ff8080; }}
 .note {{ color:#aaa; font-size:.9em; }}
</style></head><body>
<h1>やさしく名刺ファイリング ビューワーへ転送</h1>
<p class="note">送信前に、スマホでビューワーの [転送] → [WiFiで転送] を開いて受信待機にしてください。</p>
{result}
<form method="post" action="/send">
<table>
<tr><th></th><th>ファイル</th><th>サイズ</th><th>更新日時</th></tr>
{rows}
</table>
<p>スマホの IP アドレス: <input type="text" name="ip" placeholder="192.168.1.23" required>
ポート: <select name="port">
<option value="auto">自動 (52865 → 52864)</option>
<option value="52865">52865</option>
<option value="52864">52864</option>
</select></p>
<p><button type="submit">送信</button></p>
</form>
<p><a href="/log">送信ログをダウンロード</a></p>
<h2 style="font-size:1em;">最近のログ</h2>
<pre>{logtail}</pre>
</body></html>"""


def list_dat_files():
    files = []
    try:
        for name in sorted(os.listdir(DATA_DIR)):
            if name.lower().endswith(".dat"):
                p = os.path.join(DATA_DIR, name)
                if os.path.isfile(p):
                    st = os.stat(p)
                    files.append((name, st.st_size, datetime.fromtimestamp(st.st_mtime)))
    except FileNotFoundError:
        pass
    return files


def render(result_html=""):
    rows = ""
    files = list_dat_files()
    if not files:
        rows = '<tr><td colspan="4">.dat ファイルがありません（DATA_DIR に置いてください）</td></tr>'
    for i, (name, size, mtime) in enumerate(files):
        checked = " checked" if i == 0 else ""
        rows += (
            f'<tr><td><input type="radio" name="file" value="{html.escape(name, quote=True)}"{checked}></td>'
            f"<td>{html.escape(name)}</td><td>{size:,}</td><td>{mtime:%Y-%m-%d %H:%M}</td></tr>"
        )
    tail = read_log_tail()
    return PAGE.format(
        result=result_html,
        rows=rows,
        logtail=html.escape(tail) if tail else "(まだログがありません)",
    )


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
    # パストラバーサル防止: DATA_DIR 直下のファイル名のみ許可
    if not name or os.path.basename(name) != name:
        return False, ["ファイルの指定が不正です"]
    path = os.path.join(DATA_DIR, name)
    if not os.path.isfile(path):
        return False, [f"ファイルが見つかりません: {name}"]
    try:
        socket.inet_aton(ip)
    except OSError:
        return False, [f"IP アドレスの形式が不正です: {ip}"]
    data = open(path, "rb").read()
    log.append(f"送信先 {ip} / ファイル {name} ({len(data):,} バイト)")
    ports = AUTO_PORTS if port_sel == "auto" else (int(port_sel),)
    for p in ports:
        if try_send(ip, p, data, log):
            log.append("送信完了。スマホ側の画面で取り込み結果を確認してください。")
            return True, log
    log.append("どちらのポートにも接続できませんでした。スマホが受信待機画面か確認してください。")
    return False, log


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/log":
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
        if self.path == "/health":
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = render().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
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
        body = render(result).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    print(f"DATA_DIR={DATA_DIR} PORT={PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
