"""腾讯 Marvis 扫码授权（免客户端 / 免复制回调地址）。

## 它解决什么

原来的授权流程是「拼一条 authorize_url → 用户扫码 → 浏览器跳到
`…/marvis_client_login/marvis_oauth?code=…` → 这个地址在浏览器里打不开
（它是上游 API，不是网页）→ 用户手工把地址栏整段复制回来提交」。
真正卡人的是最后那步人工搬运。

## 为什么不能自己拼 ptlogin 轮询（2026-11-16 实测，别再试一遍）

看起来可行的做法是照 QQ 的 ptlogin 协议自己拉码：

    xlogin → ptqrshow（拿 qrsig）→ ptqrlogin 轮询 → check_sig → login_jump → code

这条**走不通**：

  · `ptqrtoken` 必须按 JS 的 int32 语义算（`e = (e<<5) + charCode` 每步回绕）。
    用 Python 大整数算出来的 token 与 QQ 对不上，`ptqrlogin` 会一直回
    `66`（二维码未失效）—— 手机扫码、点确认都正常，服务端永远看不到 `65`，
    现象就是「二维码没人扫」。这一步修对了**也仍然是 66**，说明还有一层
    （IP / 设备 / 风控）在拦服务端直接发起的扫码会话。
  · 即使拿到 `check_sig`，下一跳 `login_jump` 单独 GET 也只回 200 空页
    —— 它要在完整 OAuth 上下文里才会继续往 `redirect_uri?code=…` 跳。

## 真正能跑通的路径：真浏览器 + DevTools 协议

让**浏览器**去走完整授权（它本来就该这么做），我们只负责把
`marvis_oauth?code=…` 这条 URL 拦下来：

    headless Edge/Chrome（独立 profile）
      → Page.navigate 到 authorize_url
      → 从页面 DOM 里读出二维码图（见下「二维码怎么取」）
      → 用户扫码 + 手机确认
      → 浏览器自己跳到 marvis_oauth?code=…
      → CDP 的 Network.requestWillBeSent / Page.frameNavigated 里拦到它
      → client.exchange_code(code) → accounts.import_record → 入库

2026-11-16 实测 PASS：扫码 → 换登录态 → 入库 → 读钱包全链路走通
（验证用的账号与额度不写进仓库）。

## 二维码怎么取（2026-12-07 重构，解决「出码慢 / 总是提示失效」）

**旧实现是「等 12 秒 → 截页面那块坐标」**，三个毛病全在这里：

  · `Page.navigate` 之后**死等 12 秒**才截图 —— 实测页面 2~3 秒就把码渲染好了，
    那 9 秒纯粹是白等，前端 `<img>` 一直挂着，用户看到的就是「半天才出来」；
  · 每 90 秒**整页重新 navigate** 一次来「刷新二维码」—— 重载会让用户手里
    那张码立刻作废，而重载后的 12 秒里 `qr_png()` 返回的仍是**上一张旧图**，
    用户扫的是过期码，于是「一扫码就提示失效」；
  · 二维码坐标写死成一串「CSS 像素常量」，只对 QQ 那一版页面成立，
    微信页面的码在 (278,375) 160×160 上 —— 换个登录方式截出来就是空白，
    这就是「微信的二维码显示不出来」。

现在改成**从 DOM 读图**（`_read_page_qr`）：

  · 遍历所有 frame（QQ 的码在 `xui.ptlogin2.qq.com` 那个 iframe 里，顶层
    `document.images` 看不到），按「接近正方形 + 尺寸 + src 含 qr/code」
    打分挑出二维码那个 `<img>`；
  · 直接取它的 `src`：`data:` 就地解码、`http(s):` 服务端带 Referer 下载
    （QQ 是 `ptqrshow`，微信是 `connect/qrcode/…`，都是几 KB 的小图）；
  · 每 0.6 秒比一次 `src`：**变了就是页面自己换了新码**，跟着换图并
    `shot_version += 1`；页面说过期就点页面里的「点击刷新」，点不动
    （连续 3 次）才整页重载兜底；
  · 已经「扫描成功 / 请在手机上确认」时**绝不刷新** —— 那时候把码换掉
    等于把用户正在确认的那次登录掐死。

于是：首图 2~3 秒（不再固定 12 秒）、展示的永远是当前活码（不再扫旧图）、
QQ 和微信同一套逻辑（不再依赖写死的裁剪坐标）。

## 依赖

只用标准库（`socket` 手写最小的 CDP WebSocket 客户端），不新增包。
Pillow 装了就把小图最近邻放大（QQ 只给 111×111，前端按 200px 展示会糊），
没装就原样返回 —— 不引入硬依赖。需要本机装有 Edge 或 Chrome。

## 会话管理

`begin()` 起会话（内存表 + 过期清理 + 后台线程），`poll()` 查状态，
`qr_png()` 取当前的二维码图，`cancel()` 显式收尾（杀浏览器、删 profile）。
扫码成功后**立刻入库**（复用 `services.accounts.import_record` 的幂等逻辑）。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

from admin.platform.marvis.core import client, endpoints

logger = logging.getLogger("admin.platform.marvis.webauth")

PLATFORM = "marvis"

#: 会话存活上限（秒）。浏览器会自己刷码，所以给得比一张码长得多。
SESSION_TTL_S = 600
#: 首张二维码的就绪等待上限。实测 QQ 2~3 秒、微信 2 秒，这里给足余量；
#: 到点还没出图就走截图/失败分支，不再无限等。
QR_WAIT_S = 9.0
#: DOM 轮询间隔。二维码换码 / 失效都是页面内自己完成的，抓勤一点才跟手。
QR_POLL_S = 0.6
#: 兜底整页重载的间隔：只在「页面内刷新点了没反应」时才走到，所以给得比码寿命长。
REFRESH_EVERY_S = 150
#: 前端 `<img>` 按 200px 展示；后端把码放大到这个长边，边界保持锐利。
QR_TARGET_PX = 320

POLL_INTERVAL_S = 1.5

#: 浏览器候选路径（按顺序找第一个存在的）
BROWSER_CANDIDATES = (
    r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
    r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
    r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
    r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
)

#: 授权页截图尺寸（兜底截图时才用）
VIEWPORT = {"width": 720, "height": 900, "deviceScaleFactor": 2, "mobile": False}

_MAX_SESSIONS = 20
_sessions: dict[str, dict] = {}
_lock = threading.Lock()
_port_lock = threading.Lock()
_next_port = [9411]


# ---------------------------------------------------------------------------
# 最小 CDP WebSocket 客户端（标准库实现，不引第三方包）
# ---------------------------------------------------------------------------
class _CDP:
    """只做三件事：握手、发命令、收事件。

    为什么手写而不是用 `websockets`：`requirements.txt`（服务器版）里没有它，
    为一个授权通道去加运行时依赖不划算；而且这里只需要 text frame，
    分片 / 扩展 / ping 都可以就地处理。
    """

    def __init__(self, host: str, port: int, path: str, timeout: float = 20.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            "GET %s HTTP/1.1\r\n"
            "Host: %s:%d\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Origin: http://%s:%d\r\n"
            "\r\n" % (path, host, port, key, host, port)
        )
        self.sock.sendall(request.encode("ascii"))
        buffer = b""
        while b"\r\n\r\n" not in buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket 握手失败（连接被关闭）")
            buffer += chunk
        head, _, rest = buffer.partition(b"\r\n\r\n")
        first = head.split(b"\r\n")[0].decode("latin-1")
        if "101" not in first:
            raise RuntimeError("CDP WebSocket 握手被拒：%s" % first[:120])
        self._buffer = rest
        self._next_id = 0

    def _send_frame(self, text: str) -> None:
        payload = text.encode("utf-8")
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += length.to_bytes(2, "big")
        else:
            header.append(0x80 | 127)
            header += length.to_bytes(8, "big")
        mask = os.urandom(4)
        header += mask
        masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _read_exact(self, count: int) -> bytes:
        while len(self._buffer) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("CDP 连接被关闭")
            self._buffer += chunk
        out, self._buffer = self._buffer[:count], self._buffer[count:]
        return out

    def _recv_frame(self) -> str:
        first = self._read_exact(2)
        opcode = first[0] & 0x0F
        masked = bool(first[1] & 0x80)
        length = first[1] & 0x7F
        if length == 126:
            length = int.from_bytes(self._read_exact(2), "big")
        elif length == 127:
            length = int.from_bytes(self._read_exact(8), "big")
        mask = self._read_exact(4) if masked else b""
        payload = self._read_exact(length) if length else b""
        if masked:
            payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        if opcode == 0x8:                      # close
            raise RuntimeError("CDP 主动关闭了连接")
        if opcode == 0x9:                      # ping → pong
            self.sock.sendall(b"\x8a\x00")
            return ""
        if opcode not in (0x1, 0x0):
            return ""
        return payload.decode("utf-8", "replace")

    def send(self, method: str, params: dict | None = None) -> int:
        self._next_id += 1
        self._send_frame(json.dumps(
            {"id": self._next_id, "method": method, "params": params or {}}))
        return self._next_id

    def recv(self, timeout: float = 1.0) -> dict | None:
        """收一条消息；超时返回 None（调用方靠它做心跳与退出检查）。

        `timeout=0` 走非阻塞模式（`BlockingIOError`），用于「把队列抽干」。
        """
        old = self.sock.gettimeout()
        self.sock.settimeout(timeout)
        try:
            text = self._recv_frame()
        except (socket.timeout, TimeoutError, BlockingIOError):
            return None
        finally:
            try:
                self.sock.settimeout(old)
            except OSError:
                pass
        if not text:
            return None
        try:
            return json.loads(text)
        except ValueError:
            return None

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _event_url(msg: dict) -> str:
    """从 CDP 事件里取 URL —— 回调可能在请求、响应、或导航任一处出现。"""
    method = msg.get("method") or ""
    params = msg.get("params") or {}
    if method == "Network.requestWillBeSent":
        return (params.get("request") or {}).get("url") or ""
    if method == "Page.frameNavigated":
        return ((params.get("frame") or {}).get("url")) or ""
    if method == "Network.responseReceived":
        return ((params.get("response") or {}).get("url")) or ""
    return ""


def _grab_code(url: str) -> str:
    import urllib.parse

    found = re.search(r"[?&#]code=([^&\s\"'<>]+)", str(url or ""))
    return urllib.parse.unquote(found.group(1)) if found else ""


# ---------------------------------------------------------------------------
# 浏览器驱动
# ---------------------------------------------------------------------------
def browser_path() -> str:
    """找一个可用的 Chromium 内核浏览器；找不到返回空串。"""
    for pattern in BROWSER_CANDIDATES:
        path = os.path.expandvars(pattern)
        if path and os.path.isfile(path):
            return path
    for name in ("msedge.exe", "chrome.exe", "chromium", "chromium-browser",
                 "google-chrome", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def _alloc_port() -> int:
    with _port_lock:
        port = _next_port[0]
        _next_port[0] += 1
        if _next_port[0] > 9600:
            _next_port[0] = 9411
    return port


def _wait_target(port: int, deadline: float) -> str:
    """等 CDP 起来，返回第一个 page target 的 WebSocket 路径。

    轮询间隔压到 0.15 秒：浏览器从 `Popen` 到 HTTP 端点可用实测 0.8~1.2 秒，
    原来 0.4 秒一跳会白等最多 0.4 秒（用户感知就是「点了没反应」）。
    """
    last = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/json/list" % port, timeout=1.5) as resp:
                targets = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
            time.sleep(0.15)
            continue
        for target in targets or []:
            if target.get("type") == "page":
                page_url = str(target.get("webSocketDebuggerUrl") or "")
                match = re.search(r"^wss?://[^/]+(/.*)$", page_url)
                if match:
                    return match.group(1)
        time.sleep(0.15)
    raise RuntimeError("CDP 没起来（%s）" % (last or "没有 page target"))


# ---------------------------------------------------------------------------
# 页面里的二维码：探测 / 取图 / 刷新
# ---------------------------------------------------------------------------
#: 在**单个 frame** 的执行上下文里跑，返回这一层看到的二维码与页面状态。
#:
#: 关键判据都不是拍脑袋：
#:   · `scanned` —— QQ / 微信扫码成功后页面会写「扫描成功 / 请在手机上确认」，
#:     这期间**绝对不能刷新二维码**，否则用户正在确认的那次登录直接作废；
#:   · `expired` —— 页面自己说「二维码失效 / 点击刷新」，用 `innerText`
#:     （只含可见文本）判断，隐藏的 `#qr_invalid` 不会误命中；
#:   · 打分选图 —— QQ 页有 6 个 img（logo / 协议图标…），微信页有 logo，
#:     按「最小边长度 × 方形加权 + src 含 qr/code 加分」挑最大的那个。
_QR_PROBE_JS = r"""
(() => {
  const text = (document.body && document.body.innerText) || '';
  const scanned = /(扫描成功|扫码成功|已扫描|请在手机上|确认登录)/.test(text);
  const expired = /(二维码失效|二维码已失效|已过期|点击刷新|重新获取)/.test(text);
  let best = null;
  for (const img of document.images) {
    const src = img.src || '';
    if (!src) continue;
    const rect = img.getBoundingClientRect();
    const w = Math.round(rect.width), h = Math.round(rect.height);
    const nw = img.naturalWidth || 0, nh = img.naturalHeight || 0;
    const side = Math.min(nw || w, nh || h);
    if (side < 60) continue;
    const ratio = (nw && nh)
      ? Math.abs(nw - nh) / Math.max(nw, nh)
      : Math.abs(w - h) / Math.max(1, Math.max(w, h));
    const square = ratio <= 0.15;
    const hint = /qr|code|erweima/i.test(src + ' ' + (img.id || '') + ' ' + (img.className || ''));
    const score = side * (square ? 2 : 1) + (hint ? 60 : 0);
    if (!best || score > best.score) {
      best = {src: src, w: w, h: h, nw: nw, nh: nh, complete: !!img.complete,
              x: Math.round(rect.left), y: Math.round(rect.top),
              id: img.id || '', score: Math.round(score)};
    }
  }
  const frames = [];
  for (const f of document.querySelectorAll('iframe')) {
    const r = f.getBoundingClientRect();
    frames.push({src: f.src || '', x: Math.round(r.left), y: Math.round(r.top),
                 w: Math.round(r.width), h: Math.round(r.height)});
  }
  return JSON.stringify({scanned: scanned, expired: expired, qr: best,
                         frames: frames, text: text.slice(0, 160)});
})()
"""

#: 把**浏览器里已经显示出来的那张码**画进 canvas 取字节（`%s` 位置填 src）。
#:
#: ## 为什么不能按 `src` 让服务端重新下载（2026-12-07 实测，别再试）
#:
#: `ptqrshow` 的响应**每次请求都不一样**：同一个 URL、同一份 cookie，连下两次
#: 得到的图 111×111 里有 3897 个像素不同 —— 它每次都在按会话重新生成一张码。
#: 服务端拿着 `src` 自己 GET，拿回来的是一张**浏览器根本不认**的码：用户扫它，
#: QQ 那边永远停在「未扫描」，于是「扫了一下就提示失效」。
#:
#: canvas 取的是浏览器已经渲染的那一张，同源（QQ 的图就在
#: `xui.ptlogin2.qq.com` 这个 iframe 域下、微信的图在主文档域下）所以不会被
#: 污染；输出统一是 PNG，微信那种 SVG 也一起转掉，前端不用分格式。
_QR_GRAB_JS = r"""
(() => {
  const target = %s;
  for (const img of document.images) {
    if ((img.src || '') !== target) continue;
    if (!img.complete || !img.naturalWidth || !img.naturalHeight) return '';
    try {
      const canvas = document.createElement('canvas');
      canvas.width = img.naturalWidth;
      canvas.height = img.naturalHeight;
      const ctx = canvas.getContext('2d');
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
      return canvas.toDataURL('image/png');
    } catch (e) {
      return '';          // 跨域污染：交给截图兜底
    }
  }
  return '';
})()
"""

#: 页面内的「点击刷新」。QQ 的刷新挂在 `#qr_invalid` / `#qr_area` 上，
#: 微信挂在文案按钮上 —— 都点一遍，点不动由调用方决定是否整页重载。
_QR_REFRESH_JS = r"""
(() => {
  const tries = [];
  for (const id of ['qr_invalid', 'qr_area', 'qr_invalid_tips', 'qlogin_show']) {
    const el = document.getElementById(id);
    if (!el) continue;
    try { el.click(); tries.push('id:' + id); } catch (e) {}
    const host = el.parentElement;
    if (host) { try { host.click(); tries.push('parent:' + id); } catch (e) {} }
  }
  if (!tries.length) {
    for (const el of document.querySelectorAll('a,button,span,div')) {
      const t = (el.innerText || '').trim();
      if (t && t.length < 24 && /(点击刷新|重新获取|刷新二维码|^刷新$)/.test(t)) {
        try { el.click(); tries.push('text:' + t); } catch (e) {}
        break;
      }
    }
  }
  return tries.join(',');
})()
"""


def _rpc(cdp: _CDP, method: str, params: dict | None = None,
         sess: dict | None = None, timeout: float = 6.0) -> dict | None:
    """发一条 CDP 命令并等它的回复；途中收到的事件转给 `_scan_event`。"""
    mid = cdp.send(method, params)
    end = time.time() + timeout
    while time.time() < end:
        msg = cdp.recv(timeout=0.25)
        if msg is None:
            continue
        if msg.get("id") == mid:
            return msg
        if sess is not None:
            _scan_event(msg, sess)
    return None


def _scan_event(msg: dict, sess: dict) -> None:
    """事件处理：回调码 + frame 变化（frame 变了要重建执行上下文）。"""
    method = msg.get("method") or ""
    if method in ("Page.frameNavigated", "Page.frameDetached"):
        # ⚠ 只失效**被导航的那个 frame**，别的 frame 的 context 是好的。
        # 而且必须真的丢掉：`frameId` 不变、`executionContextId` 会重建，
        # 复用旧 id 之后 `Runtime.evaluate` 一律回「找不到上下文」，
        # 现象就是「页面明明有码，服务端一张也读不到」（自测踩到）。
        params = msg.get("params") or {}
        frame = params.get("frame") or {}
        frame_id = str(frame.get("id") or "")
        if frame_id and method == "Page.frameNavigated":
            sess["_contexts"] = [item for item in (sess.get("_contexts") or [])
                                 if item.get("id") != frame_id]
        else:
            sess["_contexts"] = []
        sess["_frames_dirty"] = True
    elif method in ("Page.loadEventFired", "Page.domContentEventFired"):
        sess["_frames_dirty"] = True
    url = _event_url(msg)
    if url and "marvis_oauth" in url:
        code = _grab_code(url)
        if code and not sess.get("_early_code"):
            sess["_early_code"] = code


def _frame_contexts(cdp: _CDP, sess: dict) -> list[dict]:
    """当前页面里所有 frame 的执行上下文（主文档 + 每层 iframe 各一个）。

    为什么必须进 iframe：QQ 的二维码在 `xui.ptlogin2.qq.com` 那个跨域 iframe
    里，顶层 `document.images` 永远是 0 张 —— 旧实现靠「整页截图裁一块坐标」
    绕过了这件事，代价是坐标写死、换个页面（微信）就截空。
    `Page.createIsolatedWorld` 给每个 frame 一个隔离世界，跨域照样能读 DOM。
    """
    if sess.get("_contexts") and not sess.get("_frames_dirty"):
        return sess["_contexts"]
    tree = _rpc(cdp, "Page.getFrameTree", sess=sess) or {}
    frames: list[dict] = []

    def walk(node: dict) -> None:
        frame = node.get("frame") or {}
        if frame.get("id"):
            frames.append(frame)
        for child in node.get("childFrames") or []:
            walk(child)

    walk(((tree.get("result") or {}).get("frameTree")) or {})
    # frameId 没变的直接复用旧上下文：`Page.frameNavigated` 在 iframe 内部
    # 跳转时也会触发（frameId 不变），每次都重建就会陷入「每轮重建 → 刚好
    # 撞上导航 → 拿不到 context → 重建」的空转，首图能拖到十几秒。
    known = {item["id"]: item for item in (sess.get("_contexts") or [])}
    contexts: list[dict] = []
    pending: dict[int, dict] = {}
    for frame in frames[:6]:          # 授权页最多一层 iframe，限 6 个防呆
        cached = known.get(frame["id"])
        if cached:
            contexts.append({**cached, "url": frame.get("url") or cached.get("url")})
            continue
        # 多条 `createIsolatedWorld` 一次发出去再统一收：每次往返 ~20~40ms，
        # 串行三次就要多花 60~120ms，而首图阶段一共才两三秒。
        pending[cdp.send("Page.createIsolatedWorld",
                         {"frameId": frame["id"], "worldName": "marvis-qr"})] = frame
    end = time.time() + 3.0
    while pending and time.time() < end:
        msg = cdp.recv(timeout=0.2)
        if msg is None:
            continue
        frame = pending.get(msg.get("id"))
        if frame is not None:
            pending.pop(msg.get("id"), None)
            context_id = ((msg.get("result") or {}).get("executionContextId"))
            if context_id:
                contexts.append({"id": frame["id"], "ctx": context_id,
                                 "url": frame.get("url") or "",
                                 "parent": frame.get("parentId") or ""})
        else:
            _scan_event(msg, sess)
    if contexts:
        sess["_contexts"] = contexts
        sess["_frames_dirty"] = False
    else:
        # 一个都没建起来（页面正在导航）→ 保持 dirty，下一轮重试
        sess["_frames_dirty"] = True
    return contexts


def _eval_frames(cdp: _CDP, sess: dict, expression: str,
                 frames: list[dict], timeout: float = 3.0) -> dict:
    """在所有 frame 里并发跑同一段 JS，返回 `{frame_id: 结果值}`。"""
    pending: dict[int, dict] = {}
    for frame in frames:
        pending[cdp.send("Runtime.evaluate",
                         {"expression": expression, "contextId": frame["ctx"],
                          "returnByValue": True})] = frame
    results: dict[str, object] = {}
    broken: list[str] = []
    end = time.time() + timeout
    while pending and time.time() < end:
        msg = cdp.recv(timeout=0.2)
        if msg is None:
            continue
        frame = pending.get(msg.get("id"))
        if frame is not None:
            pending.pop(msg.get("id"), None)
            body = msg.get("result") or {}
            if msg.get("error") or body.get("exceptionDetails"):
                # 这个 frame 的上下文已经换了（导航过），下次重建
                broken.append(frame["id"])
                results[frame["id"]] = None
            else:
                results[frame["id"]] = (body.get("result") or {}).get("value")
        else:
            _scan_event(msg, sess)
    if broken:
        sess["_contexts"] = [item for item in (sess.get("_contexts") or [])
                             if item.get("id") not in broken]
        sess["_frames_dirty"] = True
    return results


def _read_page_qr(cdp: _CDP, sess: dict) -> dict:
    """读当前页面状态：二维码（最大那张图）、是否已扫、是否已过期。

    子 frame 里的图只有局部坐标；主 frame 的探测结果里带了每个 iframe 的
    矩形，按 `src` 前缀对上去就能还原成整页坐标（兜底截图要用）。
    """
    frames = _frame_contexts(cdp, sess)
    if not frames:
        logger.debug("授权页暂时没有可用的 frame 上下文 auth_id=%s", sess.get("auth_id"))
        return {"qr": None, "scanned": False, "expired": False, "main_url": ""}
    values = _eval_frames(cdp, sess, _QR_PROBE_JS, frames)

    best: dict | None = None
    scanned = False
    expired = False
    frame_boxes: list[dict] = []
    main_url = ""
    for frame in frames:
        value = values.get(frame["id"])
        if not value:
            continue
        try:
            payload = json.loads(value)
        except (TypeError, ValueError):
            continue
        scanned = scanned or bool(payload.get("scanned"))
        expired = expired or bool(payload.get("expired"))
        if not frame.get("parent"):
            main_url = frame.get("url") or ""
            frame_boxes = payload.get("frames") or []
        qr = payload.get("qr")
        if qr and (best is None or qr.get("score", 0) > best.get("score", 0)):
            qr = dict(qr)
            qr["frame_url"] = frame.get("url") or ""
            qr["frame_id"] = frame.get("id") or ""
            qr["in_frame"] = bool(frame.get("parent"))
            best = qr

    if best and best.get("in_frame"):
        for box in frame_boxes:
            src = str(box.get("src") or "")
            if src and (src == best["frame_url"] or best["frame_url"].startswith(src)
                        or src.startswith(best["frame_url"])):
                best["x"] = int(box.get("x") or 0) + int(best.get("x") or 0)
                best["y"] = int(box.get("y") or 0) + int(best.get("y") or 0)
                break
    return {"qr": best, "scanned": scanned, "expired": expired,
            "main_url": main_url}


def _sniff_mime(data: bytes) -> str:
    """认图片类型（截图兜底与 data: 分支用；canvas 取图固定输出 PNG）。"""
    head = data[:512].lstrip()
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"<svg" or (head[:5] == b"<?xml" and b"<svg" in data[:2048]):
        return "image/svg+xml"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _decode_data_url(data_url: str) -> bytes:
    """`data:image/png;base64,…` → 字节。"""
    text = str(data_url or "").strip()
    if not text.startswith("data:"):
        return b""
    head, _, payload = text.partition(",")
    try:
        if "base64" in head.lower():
            return base64.b64decode(payload, validate=False)
        from urllib.parse import unquote_to_bytes

        return unquote_to_bytes(payload)
    except Exception:  # noqa: BLE001
        return b""


def _grab_from_browser(cdp: _CDP, sess: dict, qr: dict) -> tuple[bytes, str]:
    """把页面里那张码画进 canvas 取字节（同源才成，跨域交给截图兜底）。"""
    src = str(qr.get("src") or "")
    if not src:
        return b"", ""
    frame_id = str(qr.get("frame_id") or "")
    expression = _QR_GRAB_JS % json.dumps(src)
    frames = [item for item in (_frame_contexts(cdp, sess) or [])
              if not frame_id or item.get("id") == frame_id]
    if not frames:
        return b"", ""
    values = _eval_frames(cdp, sess, expression, frames[:1], timeout=5.0)
    for value in values.values():
        raw = _decode_data_url(str(value or ""))
        if raw:
            # canvas 出来的是浏览器里的原始像素（QQ 只有 111×111），
            # 放大到展示尺寸再给前端，否则 200px 一拉伸模块边缘就发灰。
            return _upscale_image(raw), _sniff_mime(raw)
    return b"", ""


def _upscale_image(data: bytes) -> bytes:
    """把小二维码放大到 `QR_TARGET_PX`（最近邻，模块边界保持锐利）。

    QQ 只给 111×111，前端按 200px 展示时浏览器做双线性插值，模块边缘发灰，
    个别机型扫不出来。有 Pillow 就放大（desktop 依赖里本来就有），
    没有就原样返回 —— 能用，只是没那么清晰，不引入硬依赖。
    """
    try:
        from io import BytesIO

        from PIL import Image
    except Exception:  # noqa: BLE001
        return data
    try:
        with Image.open(BytesIO(data)) as image:
            if max(image.size) >= QR_TARGET_PX:
                return data
            scale = QR_TARGET_PX / float(max(image.size))
            size = (max(1, int(round(image.width * scale))),
                    max(1, int(round(image.height * scale))))
            resized = image.convert("RGB").resize(size, Image.NEAREST)
            buffer = BytesIO()
            resized.save(buffer, format="PNG", optimize=True)
            return buffer.getvalue()
    except Exception:  # noqa: BLE001
        return data


def _click_refresh(cdp: _CDP, sess: dict) -> bool:
    """点页面里的「点击刷新」。返回是否点到了东西。"""
    for frame in _frame_contexts(cdp, sess):
        reply = _rpc(cdp, "Runtime.evaluate",
                     {"expression": _QR_REFRESH_JS, "contextId": frame["ctx"],
                      "returnByValue": True}, sess=sess)
        value = (((reply or {}).get("result") or {}).get("result") or {}).get("value")
        if value:
            logger.info("二维码页面内刷新 auth_id=%s hit=%s",
                        sess.get("auth_id"), str(value)[:80])
            return True
    return False


def _remember_shot(sess: dict, data: bytes, src: str, mime: str = "image/png") -> None:
    """换图：**只有真的拿到新图才 `shot_version += 1`**。

    这是「扫到的永远是活码」的关键：前端只在版本变化时换 `<img src>`，
    所以屏幕上那张和后端持有的那张、和页面里当前那张，始终是同一张。
    """
    with _lock:
        sess["shot"] = data
        sess["shot_mime"] = mime or "image/png"
        sess["qr_src"] = src
        sess["shot_version"] = int(sess.get("shot_version") or 0) + 1
        sess["refreshed_at"] = time.time()
        sess["expired"] = False
    ready = sess.get("ready")
    if ready is not None:
        ready.set()


def _maybe_refresh(cdp: _CDP, sess: dict, now: float) -> None:
    """码不能用了：先点页面内刷新，连续 3 次点不动才整页重载。

    刚打开页面 6 秒内不刷 —— 那时 iframe 还没把码渲染出来，属于「还没有」，
    不是「失效了」。
    """
    if now - float(sess.get("opened_at") or 0) < 6:
        return
    if now - float(sess.get("_refresh_at") or 0) < 4:
        return
    sess["_refresh_at"] = now
    if _click_refresh(cdp, sess):
        sess["_refresh_tries"] = 0
        return
    tries = int(sess.get("_refresh_tries") or 0) + 1
    sess["_refresh_tries"] = tries
    if tries >= 3:
        sess["_refresh_tries"] = 0
        logger.info("二维码刷新点了 3 次没反应，整页重载 auth_id=%s",
                    sess.get("auth_id"))
        _navigate(cdp, sess)


def _sync_qr(cdp: _CDP, sess: dict) -> None:
    """一次同步：读页面 → 换图 / 刷新。"""
    page = _read_page_qr(cdp, sess)
    qr = page.get("qr") or {}
    src = str(qr.get("src") or "")
    now = time.time()

    if page.get("scanned"):
        # 已经扫上了，接下来只等用户在手机上点确认 —— 这时**任何刷新都是灾难**
        sess["scanned"] = True
        return

    if src and qr.get("complete"):
        if src != sess.get("qr_src"):
            # 必须从浏览器里取：`ptqrshow` 每次请求都在生成新码，
            # 服务端按 src 重新下载拿到的是浏览器不认的死码（见 _QR_GRAB_JS）。
            image, mime = _grab_from_browser(cdp, sess, qr)
            if image:
                _remember_shot(sess, image, src, mime)
                return
        if page.get("expired"):
            _maybe_refresh(cdp, sess, now)
        return

    # 拿不到可用的二维码（还没渲染 / 被隐藏 / 页面说失效）
    if page.get("expired"):
        _maybe_refresh(cdp, sess, now)


def _navigate(cdp: _CDP, sess: dict) -> None:
    cdp.send("Page.navigate", {"url": sess["auth_url"]})
    sess["opened_at"] = time.time()
    sess["_frames_dirty"] = True
    sess["_contexts"] = []


def _open_and_wait(cdp: _CDP, sess: dict, timeout: float = QR_WAIT_S) -> bool:
    """打开授权页并**等二维码真的渲染出来**（事件驱动，不再固定睡 12 秒）。

    实测：CDP 就绪到 `img#qrlogin_img` 可读，QQ 约 1.5~2.5 秒、微信约 1 秒。
    这里没有 `sleep` 式的固定等待 —— 每一轮都是「探一次 DOM，没有就再探」，
    所以页面早出码就早返回。
    """
    _navigate(cdp, sess)
    deadline = time.time() + timeout
    while time.time() < deadline and not sess.get("stop"):
        _sync_qr(cdp, sess)
        if sess.get("shot"):
            return True
        msg = cdp.recv(timeout=0.08)
        drained = 0
        while msg is not None and drained < 40:
            _scan_event(msg, sess)
            if sess.get("_early_code"):
                return bool(sess.get("shot"))
            msg = cdp.recv(timeout=0.0)
            drained += 1
    return bool(sess.get("shot"))


def _shot_fallback(cdp: _CDP, sess: dict) -> bytes:
    """兜底：DOM 里读不到图（下载被拒 / 图不是 img）时，裁一块截图。

    坐标来自 `_read_page_qr` 已经还原好的整页位置，所以不再写死任何裁剪常量。
    """
    page = _read_page_qr(cdp, sess)
    qr = page.get("qr") or {}
    x = int(qr.get("x") or 0)
    y = int(qr.get("y") or 0)
    size = max(int(qr.get("w") or 0), int(qr.get("h") or 0))
    if size < 60:
        return b""
    pad = max(8, int(size * 0.12))
    clip = {"x": max(0, x - pad), "y": max(0, y - pad),
            "width": size + pad * 2, "height": size + pad * 2, "scale": 4}
    reply = _rpc(cdp, "Page.captureScreenshot",
                 {"format": "png", "clip": clip}, sess=sess, timeout=15)
    data = ((reply or {}).get("result") or {}).get("data") or ""
    return base64.b64decode(data) if data else b""


def _drive(auth_id: str) -> None:
    """后台线程：起浏览器、等扫码、抓 code、入库、收尾。"""
    sess = _sessions.get(auth_id)
    if sess is None:
        return

    browser = browser_path()
    if not browser:
        with _lock:
            sess.update({"status": "failed",
                         "error": "本机没有 Edge/Chrome，无法用浏览器完成扫码授权；"
                                  "请改用「授权页 + 回调提交」那条路"})
        sess["ready"].set()
        return

    port = _alloc_port()
    profile = tempfile.mkdtemp(prefix="marvis-auth-")
    proc = None
    cdp = None
    started = time.time()
    try:
        proc = subprocess.Popen(
            [browser, "--headless=new", "--disable-gpu", "--no-sandbox",
             "--remote-debugging-port=%d" % port, "--remote-allow-origins=*",
             "--user-data-dir=%s" % profile, "--no-first-run",
             "--no-default-browser-check", "--disable-extensions",
             "--disable-background-networking", "--disable-sync",
             "--hide-scrollbars", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # 句柄存进会话：`cancel()` / 过期回收要能主动把它收掉，
        # 否则用户连点几次「重新发起」就在后台攒一堆 headless Edge。
        sess["_proc"] = proc
        path = _wait_target(port, time.time() + 40)
        cdp = _CDP("127.0.0.1", port, path)
        logger.info("授权浏览器就绪 auth_id=%s %.2fs：%s",
                    auth_id, time.time() - started, os.path.basename(browser))
        for method, params in (
                ("Network.enable", None),
                ("Page.enable", None),
                ("Emulation.setDeviceMetricsOverride", VIEWPORT)):
            cdp.send(method, params)

        got = _open_and_wait(cdp, sess)
        if not got:
            image = _shot_fallback(cdp, sess)
            if image:
                _remember_shot(sess, image, "screenshot")
        logger.info("首张二维码%s auth_id=%s type=%s %.2fs",
                    "已就绪" if sess.get("shot") else "未就绪",
                    auth_id, sess.get("login_type"), time.time() - started)
        sess["ready"].set()

        deadline = time.time() + SESSION_TTL_S
        last_probe = 0.0
        while not sess.get("stop") and time.time() < deadline:
            early = sess.pop("_early_code", "")
            if early:
                _finish(auth_id, early)
                return
            msg = cdp.recv(timeout=0.2)
            drained = 0
            while msg is not None and drained < 200:
                _scan_event(msg, sess)
                if sess.get("_early_code"):
                    break
                msg = cdp.recv(timeout=0.0)
                drained += 1
            now = time.time()
            if now - last_probe >= QR_POLL_S:
                last_probe = now
                _sync_qr(cdp, sess)
            # ⚠ 判据必须拿 `opened_at` 兜底：`refreshed_at` 初始是 0，
            # 直接 `now - 0 > 150` 恒真 —— 刚打开就每轮整页重载一次，
            # 页面永远停在「加载中」，二维码一个都出不来（自测踩到）。
            last_change = max(float(sess.get("refreshed_at") or 0),
                              float(sess.get("opened_at") or now))
            if (now - last_change > REFRESH_EVERY_S
                    and not sess.get("scanned")):
                # 极少数情况下页面既不报失效也不再换码：整页重载兜底
                logger.info("二维码 %s 秒没更新，整页重载 auth_id=%s",
                            REFRESH_EVERY_S, auth_id)
                _navigate(cdp, sess)

        with _lock:
            if sess.get("status") not in ("done", "failed"):
                sess["status"] = "expired"
                sess["error"] = "二维码会话已超时，请重新发起"
    except Exception as exc:  # noqa: BLE001 - 后台线程必须自己兜住
        if sess.get("stop"):
            # 用户点了取消 / 重新发起：这时候 CDP 连接被主动收掉，
            # `ConnectionResetError` 是**预期**的，不该记成故障堆栈。
            logger.debug("扫码授权线程随会话取消退出 auth_id=%s", auth_id)
        else:
            logger.exception("扫码授权线程异常 auth_id=%s", auth_id)
            with _lock:
                sess.update({"status": "failed", "error": "浏览器授权失败：%s" % exc})
        sess["ready"].set()
    finally:
        if cdp is not None:
            cdp.close()
        sess.pop("_proc", None)
        _kill(proc)
        shutil.rmtree(profile, ignore_errors=True)


def _finish(auth_id: str, code: str) -> None:
    """拿到 code：换登录态 → 入库 → 读一次钱包。"""
    sess = _sessions.get(auth_id)
    if sess is None:
        return
    login_type = str(sess.get("login_type") or "QC").upper()
    # QQ：换码不带 state（实测可过，多带反而可能被判参数无效）；
    # 微信：state 就是设备 guid，上游需要它归因。
    state = str(sess.get("state") or "") if login_type == "WX" else ""
    try:
        credential = client.exchange_code(
            code, login_type, "cn", state=state,
            guid=sess.get("guid") or "")
    except client.UpstreamError as exc:
        with _lock:
            sess.update({"status": "failed",
                         "error": exc.message or "换取登录态失败"})
        return
    try:
        from admin import db as admin_db
        from admin.platform.marvis.services import accounts as marvis_accounts

        session = admin_db.SessionLocal()
        try:
            account, created = marvis_accounts.import_record(session, credential)
            try:
                marvis_accounts.sync_quota(session, account)
            except Exception:  # noqa: BLE001 - 读钱包失败不影响登录结果
                logger.debug("扫码登录后额度同步失败", exc_info=True)
            view = marvis_accounts.public_view(
                account, quota=marvis_accounts.snapshot_of(account))
        finally:
            session.close()
    except Exception as exc:  # noqa: BLE001
        logger.exception("扫码后入库失败 auth_id=%s", auth_id)
        with _lock:
            sess.update({"status": "failed", "error": "凭证入库失败：%s" % exc})
        return

    with _lock:
        sess.update({"status": "done", "account": view, "error": "",
                     "created": bool(created)})
    logger.info("扫码授权完成 auth_id=%s type=%s openid=…%s",
                auth_id, login_type, str(view.get("openid", ""))[-6:])


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------
def _kill(proc) -> None:
    """收掉一个浏览器进程。拿不到句柄就什么也不做。"""
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=6)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


def _cleanup_locked(now: float) -> list:
    """回收过期 / 已取消的会话，返回需要收掉的浏览器进程（锁外再杀）。

    ⚠ 必须把它们一起收掉：`cancel()` 只设 `stop=True` 时，daemon 线程要等
    主循环下一轮才退出；连着点几次「重新发起授权」就会留下好几个 headless
    Edge，机器越来越卡，新会话也起得越来越慢（实测残留几十个之后直接出不了码）。
    """
    doomed: list = []
    stale = [k for k, v in _sessions.items()
             if v.get("expires_at", 0) < now - 60 or v.get("stop")]
    for key in stale:
        sess = _sessions.pop(key, None)
        if sess:
            sess["stop"] = True
            doomed.append(sess.get("_proc"))
    overflow = len(_sessions) - _MAX_SESSIONS
    if overflow > 0:
        for key in sorted(_sessions, key=lambda k: _sessions[k].get("created_at", 0))[:overflow]:
            sess = _sessions.pop(key, None)
            if sess:
                sess["stop"] = True
                doomed.append(sess.get("_proc"))
    return doomed


#: 免客户端扫码支持哪些登录方式（QQ / 微信都走浏览器，页面里的码直接从 DOM 读）
SUPPORTED_LOGIN_TYPES = ("QC", "WX")


def begin(login_type: str = "QC", guid: str = "") -> dict:
    """建会话：起一个 headless 浏览器打开真实授权页，并截好第一张图。"""
    kind = (login_type or "QC").upper()
    if kind not in SUPPORTED_LOGIN_TYPES:
        raise RuntimeError("免客户端扫码只支持 QQ 与微信；其它登录方式请走授权页 + 回调提交流程")
    if not browser_path():
        raise RuntimeError(
            "本机没有 Edge/Chrome，无法用浏览器完成扫码授权；"
            "请改用「授权页 + 回调提交」那条路")

    now = time.time()
    guid = str(guid or uuid.uuid4())
    # `state` 必须与授权地址一致：微信拿 guid 当 state，QQ 用小数（与客户端同口径）。
    state = endpoints.new_oauth_state(kind, guid)
    auth_id = "marvis-qr-%d-%s" % (int(now * 1000), uuid.uuid4().hex[:8])
    sess = {
        "auth_id": auth_id,
        "login_type": kind,
        "guid": guid,
        "state": state,
        "auth_url": endpoints.authorize_url(kind, guid, state=state),
        "created_at": now,
        "opened_at": 0.0,
        "expires_at": now + SESSION_TTL_S,
        "refreshed_at": 0.0,
        "poll_interval": POLL_INTERVAL_S,
        "status": "pending",
        "account": None,
        "error": "",
        "shot": b"",
        "qr_src": "",
        "shot_version": 0,
        "scanned": False,
        "expired": False,
        "ready": threading.Event(),
        "stop": False,
    }
    with _lock:
        doomed = _cleanup_locked(now)
        _sessions[auth_id] = sess
    # 锁外杀：`terminate` 可能阻塞几百毫秒，持着会话锁会挡住所有轮询
    for stale_proc in doomed:
        _kill(stale_proc)

    threading.Thread(target=_drive, args=(auth_id,), daemon=True,
                     name="marvis-auth-%s" % auth_id[-6:]).start()

    # ⚠ 这里**不等二维码就绪**：浏览器启动 + 授权页渲染要两三秒，同步等会让
    # 前端的 `POST /auth/begin` 超时（实测页面直接显示裂图）。所以只返回
    # `auth_id` 与 `ready=False`，图好了由 `/auth/poll` 的 `shot_version`
    # 变化带出来 —— **首图没有之前不给 `qr` 地址**，否则 `<img>` 拿一个 404
    # 顶上去就是一条裂图。
    label = "微信" if kind == "WX" else "QQ"
    return {
        "auth_id": auth_id,
        "login_type": kind,
        "status": "pending",
        "qr": "",
        "expires_in": SESSION_TTL_S,
        "poll_interval": POLL_INTERVAL_S,
        "mode": "browser",
        "ready": False,
        "hint": "正在打开%s授权页，出图后扫码并在手机上确认；"
                "确认后自动入库，不用复制任何地址。二维码过期会自动换新，"
                "不用重新发起。" % label,
    }


def qr_image(auth_id: str, wait_s: float = QR_WAIT_S) -> tuple[bytes, str]:
    """当前的二维码图 `(字节, content-type)`（前端直接当图显示，用户扫的就是它）。

    首图通常会「还没好」（`begin()` 不等截图），所以这里给一个短等待；
    拿到就立刻返回，绝不返回一张过期的旧图 —— 图只在 `_remember_shot`
    里换，和页面里当前那张码同步。

    content-type 必须按实际字节给：QQ 的 `ptqrshow` 是 PNG，微信的
    `connect/qrcode` 是 **SVG**，一律声明成 `image/png` 前端会裂图。
    """
    auth_id = str(auth_id or "").strip()
    deadline = time.time() + max(0.0, float(wait_s))
    while True:
        with _lock:
            sess = _sessions.get(auth_id)
            if sess is None:
                raise KeyError("授权会话不存在或已过期")
            shot = sess.get("shot") or b""
            mime = str(sess.get("shot_mime") or "image/png")
            failed = sess.get("status") == "failed"
            error = sess.get("error") or ""
        if shot:
            return shot, mime
        if failed:
            raise KeyError(error or "浏览器授权失败")
        if time.time() >= deadline:
            raise KeyError("二维码还在生成，请稍候")
        time.sleep(0.2)


def qr_png(auth_id: str, wait_s: float = QR_WAIT_S) -> bytes:
    """只要字节的旧签名（按 PNG 语义命名，实际可能是 SVG 的字节）。"""
    return qr_image(auth_id, wait_s)[0]


def session_exists(auth_id: str) -> bool:
    """这个 auth_id 是不是本模块建的（`/auth/poll` 据此分流）。"""
    with _lock:
        return str(auth_id or "").strip() in _sessions


def poll(db, auth_id: str) -> dict:
    """查一次状态。入库在后台线程里完成，这里只读。"""
    auth_id = str(auth_id or "").strip()
    with _lock:
        sess = _sessions.get(auth_id)
        if sess is None:
            return {"status": "expired", "done": False,
                    "error": "授权会话不存在或已过期，请重新发起"}
        return _public(sess)


def cancel(auth_id: str) -> dict:
    auth_id = str(auth_id or "").strip()
    proc = None
    with _lock:
        sess = _sessions.get(auth_id)
        if sess is not None:
            sess["stop"] = True
            proc = sess.get("_proc")
        removed = _sessions.pop(auth_id, None)
    # 主动收进程：用户点「取消 / 重新发起」时不该再留一个 headless 浏览器
    _kill(proc)
    return {"canceled": removed is not None}


def _public(sess: dict) -> dict:
    status = sess.get("status") or "pending"
    version = int(sess.get("shot_version") or 0)
    auth_id = str(sess.get("auth_id") or "")
    return {
        "status": status,
        "done": status == "done",
        "account": sess.get("account"),
        "error": sess.get("error") or "",
        "created": bool(sess.get("created")),
        "login_type": sess.get("login_type") or "QC",
        "expires_in": max(0, int(sess.get("expires_at", 0) - time.time())),
        "poll_interval": sess.get("poll_interval") or POLL_INTERVAL_S,
        "shot_version": version,
        # 前端把它当 `<img src>` 用。**只在真的有图之后才给地址**（`v>=1`）：
        # 图还没好的时候给一个地址，`<img>` 拿到 404 就是一条裂图 —— 用户看到
        # 的就是「二维码显示不出来」。没有地址时前端显示「正在生成」占位。
        "qr": ("/api/marvis/auth/qr.png?auth_id=%s&v=%d" % (auth_id, version)
               if (auth_id and version) else ""),
        "ready": bool(version),
        "scanned": bool(sess.get("scanned")),
        "mode": "browser",
        "need_callback": False,
    }
