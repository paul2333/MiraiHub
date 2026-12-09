"""OneID 会话 Cookie jar 的存取 —— 重登要持久化的**全部**状态。

为什么不存 Chrome profile
------------------------
`PhoneLoginSession` 持有一个 `httpx.Client`，它的 cookie jar 就是完整状态：
登录态横跨 `workbuddy.cn` 与 `oauth2.account.tencent.com`（见 `wb_login` 头部
「关键坑位」第 2 条），序列化出来 2~5KB/号。Chrome profile 是 60~120MB/号，
为了几 KB 的 cookie 存下整个浏览器缓存目录，号池上千时就是几十 GB。

为什么 jar 就够
--------------
11 步登录链路里只有第 6~8 步（发码 / 验码 / 取账号）需要人。OneID 会话还在时，
第 5 步 `GET /v1/authorize` 直接 302 带 code 回来，6~8 整段跳过 —— 剩下全是
纯 HTTP 重定向。

于是重登的成本变成：一个 httpx client + 3~6 个请求，1~2 秒/号，零进程。

存哪
----
`SystemSetting` 键值表 + `secret_box` 加密，零迁移。`aad` 绑 uid，
避免拿 A 号的密文去解 B 号（同一份密钥下也要防止串号）。

怎么进来
--------
用户在自己浏览器里已经登录 `workbuddy.cn`，F12 → Network → 任一请求 →
`Copy as cURL`，把整段粘进后台。cURL 的 `Cookie:` 头是浏览器**实际发出**的，
含 httpOnly（`document.cookie` 拿不到这些），所以不用装扩展。

`parse_cookie_source()` 同时吃 cURL / HAR / 裸 `Cookie:` 头三种形态。
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse

import httpx

from admin import secret_box
from admin.models import SystemSetting

#: 键前缀。`SystemSetting.key` 是 String(120)，uid 最长 64 位，够用。
KEY = "wb:oneid_jar:{}"

#: jar 多久没刷新就排进「主动续期」队列。只影响调度，不影响能否使用。
#: OneID 会话的实际 TTL 上游没公开，这个值是按「20 天一次预热」取的保守起点，
#: 跑一段时间看 `jar_stats` 的实际存活天数再调。
FRESH_S = int(20 * 86400)

#: cookie 名 → 该挂到哪些域。挂错域 = 上游收不到 = 白搬。
#: Keycloak / console 那一组落在 workbuddy 系；OneID / QQ / 微信那一组落在腾讯系。
_MARK_KEYCLOAK = ("keycloak", "kc_", "auth_session", "console", "csrf", "wb_")
_MARK_ONEID = ("uin", "skey", "p_skey", "p_uin", "pt4", "ptui", "oneid", "rk",
               "qq_", "wx_", "openid", "accesstoken", "refresh_token", "uskey")

_DOMAIN_KEYCLOAK = (".workbuddy.cn", ".codebuddy.cn")
_DOMAIN_ONEID = (".tencent.com", ".account.tencent.com",
                 ".oauth2.account.tencent.com")


def _aad(uid: str) -> bytes:
    return f"oneid:{uid}".encode("utf-8")


# ---------------------------------------------------------------------------
# 存取
# ---------------------------------------------------------------------------

def save(db, uid: str, client: httpx.Client) -> int:
    """把 client 的 cookie jar 加密落库，返回写入条数。

    **按 cookie 名存一次，域名存「组名」**，注入时再展开到具体域。
    直接把展开后的每个域都存一行，会让 14 条变成 70 条，加上 `session`
    这种 1.5KB 的长值就能把 `SystemSetting.value`（TEXT 64KB）撑爆
    —— 实测 `DataError (1406) Data too long for column 'value'`。
    """
    if not uid or client is None:
        return 0
    # 允许直接传 `httpx.Cookies`（CDP 抓取那条路拿到的是裸 jar，没有 Client 包着）
    jar = getattr(client, "cookies", client)
    cookies: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for c in getattr(jar, "jar", []) or []:
        name = str(c.name or "").strip()
        if not name:
            continue
        group = _group_of(name)
        domain = str(c.domain or "")
        # 名字认得出组就按组存；认不出但上游给了具体域，就记进 host 组
        if group == GROUP_HOST and domain:
            key = (name, GROUP_HOST)
            row = {"n": name, "v": c.value, "g": GROUP_HOST, "d": domain}
        else:
            key = (name, group)
            row = {"n": name, "v": c.value, "g": group}
        if key in seen:
            continue
        seen.add(key)
        cookies.append(row)
    if not cookies:
        return 0
    payload = secret_box.encrypt(
        json.dumps({"c": cookies, "t": int(time.time())}, ensure_ascii=False),
        aad=_aad(uid))
    key = KEY.format(uid)
    row = db.get(SystemSetting, key)
    if row is None:
        db.add(SystemSetting(key=key, value=payload))
    else:
        row.value = payload
    db.commit()
    return len(cookies)


def load(db, uid: str) -> tuple[list[dict], int]:
    """返回 (cookie 列表, 上次保存时刻)。

    **绝不抛异常**：解不开密文、密文明文混用、结构损坏，一律当「没有 jar」。
    调用方据此走下级阶梯，不能因为一条坏数据把整个重登任务打挂。
    """
    if not uid:
        return [], 0
    try:
        row = db.get(SystemSetting, KEY.format(uid))
    except Exception:
        return [], 0
    if row is None or not row.value:
        return [], 0
    try:
        data = json.loads(secret_box.decrypt(row.value, aad=_aad(uid)))
    except Exception:
        return [], 0
    if not isinstance(data, dict):
        return [], 0
    cookies = data.get("c")
    if not isinstance(cookies, list):
        return [], 0
    return cookies, int(data.get("t") or 0)


def drop(db, uid: str) -> bool:
    """删掉 jar（人工确认永久失效后清理用）。"""
    row = db.get(SystemSetting, KEY.format(uid))
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True


def inject(loaded: list[dict]) -> httpx.Cookies:
    """把落库的 cookie 列表还原成 httpx 可用的 jar。

    落库时每个名字只存一条、域名存「组名」（见 `save`）；这里按组展开成
    具体域。domain 为空时按 host-only 处理（不传 domain 参数），这正是
    httpx 对「服务端没下发 Domain 属性」的语义。
    """
    jar = httpx.Cookies()
    for c in loaded or []:
        name = str(c.get("n") or "").strip()
        if not name:
            continue
        value = str(c.get("v") or "")
        group = str(c.get("g") or "")
        if group in _GROUPS:
            domains: list[str | None] = list(_GROUPS[group])
        elif group == GROUP_HOST:
            raw = str(c.get("d") or "").strip()
            domains = [raw or None]
            # 认不出的名字在落库时可能只记了来源域；补回「全挂」，
            # 否则重新注入的 jar 比原始导出的还窄（历史踩坑）。
            for extra in _DOMAIN_KEYCLOAK + _DOMAIN_ONEID:
                if extra not in domains:
                    domains.append(extra)
        else:
            # 兼容旧格式（没有 g 字段，只有 d）
            raw = str(c.get("d") or "").strip()
            domains = [raw or None]
        path = str(c.get("p") or "/").strip() or "/"
        for domain in domains:
            try:
                jar.set(name, value, domain=domain, path=path)
            except Exception:
                continue
    return jar


def fresh(db, uid: str) -> bool:
    """jar 是否还在「刚存过」的窗口内。没有 jar 视为不新鲜。"""
    _cookies, saved_at = load(db, uid)
    return bool(saved_at) and (time.time() - saved_at) <= FRESH_S


def summary(db, uid: str) -> dict:
    """排障用一行摘要，不参与业务判断。"""
    cookies, saved_at = load(db, uid)
    domains = sorted({c.get("d") or "(host)" for c in cookies})
    return {
        "count": len(cookies),
        "domains": domains,
        "saved_at": saved_at,
        "age_days": round((time.time() - saved_at) / 86400, 1) if saved_at else None,
    }


# ---------------------------------------------------------------------------
# 从浏览器导出物里解析
# ---------------------------------------------------------------------------

#: cookie 的域名分组。**落库时存组名而不是展开后的每个域**：
#: 一个 cookie 展开到 5 个域会让 14 条 cookie 变成 70 条，加上 `session` 那种
#: 1.5KB 的长值，一次就能把 `SystemSetting.value`（MySQL TEXT 64KB）撑爆。
#: 实测踩过：`DataError (1406) Data too long for column 'value'`。
GROUP_KEYCLOAK = "keycloak"
GROUP_ONEID = "oneid"
GROUP_HOST = "host"

_GROUPS = {
    GROUP_KEYCLOAK: _DOMAIN_KEYCLOAK,
    GROUP_ONEID: _DOMAIN_ONEID,
}


def _group_of(name: str) -> str:
    lowered = name.lower()
    if any(k in lowered for k in _MARK_KEYCLOAK):
        return GROUP_KEYCLOAK
    if any(k in lowered for k in _MARK_ONEID):
        return GROUP_ONEID
    # 认不出名字 → 全挂（见 `_domains_for` 的说明）
    return GROUP_HOST


def _domains_for(name: str, src_host: str) -> list[str]:
    lowered = name.lower()
    if any(k in lowered for k in _MARK_KEYCLOAK):
        return list(_DOMAIN_KEYCLOAK)
    if any(k in lowered for k in _MARK_ONEID):
        return list(_DOMAIN_ONEID)
    # 认不出的名字 → **所有候选域都挂一份**（再加上导出时的来源 host）。
    #
    # 为什么宁可多挂：登录态 cookie 的关键几个是**没有命名规律的**——
    # 实测有 `9c412d6095037d16`（随机十六进制名，326 字符值）和
    # `session` / `session_2`（配合 `cb_login_mode=v2` / `cb_login_realm=copilot`）。
    # 任何按名字猜域的规则都会漏掉它们：一旦挂错域，上游收不到，整条授权链
    # 静默退回登录页，表面现象只是「jar 不可用」，根本看不出是挂载问题。
    #
    # 更隐蔽的一种漏挂：导出的是一整段「Copy all as cURL」，里面有多个域名
    # （遥测域、CDN 域、业务域）。如果按「文件里第一个 URL」推来源 host，
    # 像 `session` 这种认不出名字的 cookie 就会被挂到遥测域上，业务域一个都
    # 拿不到 —— 本次实测就是这么栽的。
    #
    # 多挂的代价：我们发的 jar 比真浏览器宽，某些域会多带一个它不认识的
    # cookie。服务端对不认识的 cookie 一律忽略，所以这个方向是安全的；
    # 反过来漏挂是致命的，所以不确定时倒向「全挂」。
    domains = list(_DOMAIN_KEYCLOAK) + list(_DOMAIN_ONEID)
    host = (src_host or "").strip().lower()
    if host:
        domains.append(host if host.startswith(".") else f".{host}")
    return domains


def _expand(pairs: list[tuple[str, str]], src_host: str) -> list[dict]:
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for name, value in pairs:
        name = (name or "").strip()
        if not name:
            continue
        for domain in _domains_for(name, src_host):
            key = (name, domain)
            if key in seen:
                continue
            seen.add(key)
            out.append({"n": name, "v": value, "d": domain, "p": "/", "e": 0})
    return out


def _parse_pairs(header: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for chunk in re.split(r";\s*", header or ""):
        if "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        name = name.strip()
        if name:
            pairs.append((name, value.strip()))
    return pairs


def parse_cookie_source(raw: str) -> tuple[list[dict], str]:
    """从 cURL / HAR / 裸 Cookie 头里抠出 cookie 并推断域名。

    返回 `(cookie 列表, 来源 host)`；来源 host 只用于兜底域名推断。

    三种输入形态（按出现顺序尝试）：

      * HAR —— `{"log": {"entries": [{"request": {"cookies": [...]}}]}}`，
        带 mimeType 的 domain 字段，最准
      * cURL —— `-H 'Cookie: a=1; b=2'` / `-b 'a=1; b=2'`，同时从 URL 取 host
      * 裸头 —— 直接 `a=1; b=2`
    """
    text = (raw or "").strip()
    if not text:
        return [], ""

    # ---- HAR ----
    if text.startswith("{"):
        try:
            har = json.loads(text)
        except Exception:
            har = None
        if isinstance(har, dict):
            entries = (((har.get("log") or {}).get("entries")) or [])
            for entry in entries:
                request = entry.get("request") or {}
                url = str(request.get("url") or "")
                host = urllib.parse.urlparse(url).netloc.lower()
                cookies = request.get("cookies") or []
                if not cookies:
                    continue
                out: list[dict] = []
                for c in cookies:
                    if not isinstance(c, dict):
                        continue
                    name = str(c.get("name") or "").strip()
                    if not name:
                        continue
                    domain = str(c.get("domain") or "").strip()
                    domains = [domain] if domain else _domains_for(name, host)
                    for d in domains:
                        out.append({"n": name, "v": str(c.get("value") or ""),
                                    "d": d, "p": str(c.get("path") or "/"), "e": 0})
                if out:
                    return out, host

    # ---- cURL / 裸头：抓 host 和 Cookie 头 ----
    src_host = ""
    m = re.search(r"https?://([^/\s'\"\\]+)", text)
    if m:
        src_host = m.group(1).lower()

    # 一整段「Copy all as cURL」里 **有多个 curl 块**，每个块自带 Cookie 头。
    # 只取第一个会漏：实测第一个块是遥测域（`galileotelemetry.tencent.com`），
    # 根本没有 Cookie 头，真正带 `session` 的是中间的业务域请求。
    # 所以这里把所有 Cookie 头**合并**（同名后者覆盖前者），而不是找到第一个就收手。
    headers: list[str] = []
    for pattern in (
        r"(?:-H|--header)\s+['\"]Cookie:\s*([^'\"]+)['\"]",
        r"(?:-b|--cookie)\s+['\"]([^'\"]+)['\"]",
        r"(?im)^\s*Cookie:\s*(.+?)\s*$",
    ):
        headers.extend(re.findall(pattern, text))

    if not headers:
        # 裸字符串：形如 "a=1; b=2"，要求至少一对
        if re.match(r"^\s*[^=;\s]+=[^;]*", text):
            headers = [text]
        else:
            return [], src_host

    pairs: list[tuple[str, str]] = []
    seen_names: set[str] = set()
    for header in headers:
        for name, value in _parse_pairs(header):
            key = name.lower()
            if key in seen_names:
                continue          # 先到的为准：业务域请求比遥测域的更完整
            seen_names.add(key)
            pairs.append((name, value))
    return _expand(pairs, src_host), src_host
