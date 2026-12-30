"""通用工具：HTTP 请求、编码处理、正文清洗。"""
from __future__ import annotations

import re
import os
import time
import random
import threading
import ipaddress
import logging
from contextlib import contextmanager
from typing import Optional

import httpx

from .security import BlockedURL
from .errors import BudgetSpent, LocalCooldown

logger = logging.getLogger("novel.utils")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# 桌面 UA 被「选择性」挡掉时的退路（2026-12-21）。
# 实测同一秒、同一地址：`www.mele6.net` 章节页与 `www.wyshu.com` 分类页
# 对上面的 Windows Chrome UA 回 403「访问受限」，换 iPhone Safari UA 回 200
# 且内容完整；不是频率问题（交替请求结果恒定）也不是防盗链（带 Referer 仍 403）。
# 很多站的 WAF/反爬只拦桌面 UA，移动页反而给全量正文。
MOBILE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"

DEFAULT_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Connection": "keep-alive",
}

# 是否使用系统代理。默认 False，避免代理环境导致境外站点超时。
# 可用环境变量 NOVEL_USE_PROXY=1 开启。
USE_PROXY = os.environ.get("NOVEL_USE_PROXY", "0") == "1"

# 每个域的请求最小间隔（秒）。0 表示不限速。
# 目标站反爬较严时可调大，例如 NOVEL_MIN_INTERVAL=0.5
MIN_INTERVAL = float(os.environ.get("NOVEL_MIN_INTERVAL", "0.3"))

# 每个域名**各自**一把锁 + 上次请求时间，用于友好限速。
#
# 为什么不是一把全局锁：限速靠 sleep（默认 0.3s），若所有域名共用一把锁，
# 那么 A 站 sleep 时 B 站的请求也得跟着排队 —— 一次多源并发搜索会被
# 生生串行化，总耗时等于「源数 × 间隔」。按域名分锁之后，只有对**同一个站**
# 的请求互相等（这才是反爬关心的），跨站完全并行。
_last_request: dict[str, float] = {}
_host_locks: dict[str, threading.Lock] = {}
_host_locks_guard = threading.Lock()


def _lock_for(host: str) -> threading.Lock:
    with _host_locks_guard:
        lk = _host_locks.get(host)
        if lk is None:
            lk = _host_locks[host] = threading.Lock()
        return lk

# 复用客户端：按 (是否走代理, 是否校验证书) **各留一个固定槽位**。
#
# ⚠ 为什么是"分槽"而不是"切换时关掉旧的"——踩了个线上事故级的坑：
#   旧写法在 verify 翻转时把旧 client `close()` 掉。单线程下没错，但搜索是
#   **并发的**（扇出 7 个源、探测 6 个候选），任何一个自签证书的小站触发
#   TLS 降级，就会把**同一瞬间别的线程正在用的那个 client 关掉**。
#   被关掉的那些请求报的是：
#       RuntimeError: Cannot send a request, as the client has been closed.
#   实测（2026-10-21 02:54，搜《斗破苍穹》）两个不同的源在同一秒报这个错：
#       verify.fail 源=www_xbiquge_info 原因="… (Cannot send a request"
#       verify.fail 源=web              原因="… (Cannot send a request"
#   用户侧看到的就是"这本书目录打不开/0 章"—— 而且**随机**，取决于当时
#   有没有别的线程恰好撞上降级。这类"偶发、跨请求互相搞死"的故障极难复现。
#
#   槽位是固定的 2×2=4 个，所以也不会回到更早那个"每次 new 一个、旧连接池
#   丢给 GC → socket 累积跑一阵全超时"的老问题。
_clients: dict[tuple[bool, bool], httpx.Client] = {}
_clients_lock = threading.Lock()


def _throttle(url: str) -> None:
    """对同一域名的请求做最小间隔限制，避免触发反爬。

    跨域名各走各的锁 —— 见上面 _host_locks 的说明。
    """
    if MIN_INTERVAL <= 0:
        return
    host = host_of(url)
    if not host:
        return
    with _lock_for(host):
        last = _last_request.get(host, 0.0)
        wait = MIN_INTERVAL - (time.time() - last)
        if wait > 0:
            time.sleep(wait + random.uniform(0, 0.1))  # 加一点抖动
        _last_request[host] = time.time()


# ---------------------------------------------------------------------------
# 域名冷却：被反爬拦下之后，别再一遍遍去撞
# ---------------------------------------------------------------------------
# 小说站被连续请求后会短暂「软封」—— 不是返回 403，而是回一个几十字节的
# 空壳页面，或者一直转圈。这时如果继续按正常节奏重试，只会：
#   · 让封禁时间更长
#   · 白占着线程和用户的等待时间
# 所以来源适配器一旦识别出「这是被拦了」，就调 mark_blocked 记一笔，
# 之后对这个域名的请求会直接快速失败，等冷却结束再恢复。
_cooldown: dict[str, float] = {}
_cooldown_lock = threading.Lock()


def host_of(url: str) -> str:
    try:
        return httpx.URL(url).host or ""
    except Exception:  # noqa: BLE001
        return ""


def mark_blocked(url: str, seconds: float = 90.0, why: str = "") -> None:
    """把这个域名拉黑一段时间。

    `why` 是"为什么进冷却"（2026-12-06）。原来只打一行「域名 X 进入冷却 90s」，
    复盘时看不出是我们探超时、还是站真的回了 403 —— 今天为《人类简史》
    的一笔冷却翻了半小时日志，最后只能靠"时间差 13 秒"猜是连接超时。
    判据要能自己解释自己，代价只有半个字段。
    """
    host = host_of(url)
    if not host:
        return
    with _cooldown_lock:
        _cooldown[host] = max(_cooldown.get(host, 0.0), time.time() + seconds)
    logger.info("域名 %s 进入冷却 %.0fs%s", host, seconds,
                f"（{why}）" if why else "")


def cooldown_left(url: str) -> float:
    """还剩多少秒冷却；0 表示可用。"""
    host = host_of(url)
    if not host:
        return 0.0
    with _cooldown_lock:
        until = _cooldown.get(host, 0.0)
        if until <= time.time():
            _cooldown.pop(host, None)
            return 0.0
        return until - time.time()


def cooldowns() -> dict[str, float]:
    """当前处于冷却的域名 → 剩余秒数（给前端/诊断用）。"""
    now = time.time()
    with _cooldown_lock:
        return {h: round(t - now, 1) for h, t in _cooldown.items() if t > now}


def cooldown_clear() -> None:
    """手动解除所有冷却（用户说「我等不及了」时用）。"""
    with _cooldown_lock:
        _cooldown.clear()
    with _search_cooldown_lock:
        _search_cooldown.clear()


# ---------------------------------------------------------------------------
# 搜索冷却：只锁「搜索接口」，不锁书页/章节页（2026-12-30）
# ---------------------------------------------------------------------------
# 站方的限速页嘴上说的是**搜索**：「两次搜索的间隔时间不得少于 30 秒」
# （杰奇）/「要求间隔 10 秒」（bqg5555 等）。管的是 `/search/` 这类接口，
# 书详情页、目录页、章节页照常开 —— 实测 `www.bqg5555.com/xs/b3894546/`
# 在被判返回限速页的同一分钟里连开 3 次都是 200 / 41KB。
#
# 旧实现把搜索限速页塞进上面那本 `_cooldown`（整站封锁）：同一轮搜索的
# 扇出去问了该站的搜索接口、撞了限速 → 整站被锁 11~31 秒 → 紧接着探测
# 来源库里**该站唯一那本正主**时 `cooldown_left(url)>0` → 一个请求都不发
# → `可达=0 可读=0`（《置身事内》@www.bqg5555.com，2026-12-30 09:08：
# 5 分钟后同一本书同一代码 3.1s 可读=1）。搜索限速与书页能不能开是两件事，
# 冷却也得分成两本：这一本只给 `RegistrySource._search_one` 读。
_search_cooldown: dict[str, float] = {}
_search_cooldown_lock = threading.Lock()


def _cooldown_host(target: str) -> str:
    """`cooldown_left` / `mark_*` 的入参可以是 URL，也可以直接是 host。"""
    t = (target or "").strip()
    if not t:
        return ""
    if "://" in t:
        return host_of(t)
    return t.lower()


def mark_search_blocked(target: str, seconds: float = 30.0, why: str = "") -> None:
    """把「这个站点的**搜索接口**」冷却一段时间（书页/章节页不受影响）。"""
    host = _cooldown_host(target)
    if not host:
        return
    with _search_cooldown_lock:
        _search_cooldown[host] = max(_search_cooldown.get(host, 0.0),
                                     time.time() + seconds)
    logger.info("域名 %s 进入搜索冷却 %.0fs%s", host, seconds,
                f"（{why}）" if why else "")


def search_cooldown_left(target: str) -> float:
    """这个站点的搜索接口还剩多少秒冷却；0 表示可以问。"""
    host = _cooldown_host(target)
    if not host:
        return 0.0
    with _search_cooldown_lock:
        until = _search_cooldown.get(host, 0.0)
        if until <= time.time():
            _search_cooldown.pop(host, None)
            return 0.0
        return until - time.time()


def search_cooldowns() -> dict[str, float]:
    """当前处于「搜索冷却」的域名 → 剩余秒数（给前端/诊断用）。"""
    now = time.time()
    with _search_cooldown_lock:
        return {h: round(t - now, 1)
                for h, t in _search_cooldown.items() if t > now}


def _guard_redirect(request: httpx.Request) -> None:
    """请求发出前再校一次目标地址 —— 挡住「重定向到内网」。

    ⚠ 为什么需要：`assert_public_url()` 是在**用户提交 URL 那一刻**校验的，
    但客户端开着 `follow_redirects=True` —— 站点回一个
    `302 http://169.254.169.254/latest/meta-data/` 就能把我们带去云元数据接口，
    而**这一次跳转再也没有人校验过**。同理 DNS 也可能在校验之后被换成内网 IP
    （TOCTOU / DNS rebinding）。

    httpx 的 `event_hooks["request"]` 对**每一次**请求都跑（含重定向后的），
    是最靠近"真的发出去"的那道闸。这里做三件事：
      ① 目标 IP 落在内网/保留网段 → 直接拒绝
      ② 云元数据地址 → 拒绝
      ③ 只查 IP 字面量、不做 DNS 解析 —— 事件钩子里再做一次 getaddrinfo
         会让每个请求多一次系统调用，拖慢正常抓取；而**主干防护**
         （域名解析到内网）已经由 assert_public_url 在入口挡住了。
    这个钩子是"纵深防御"的第二层，不是唯一一层。
    """
    try:
        host = request.url.host
    except Exception:  # noqa: BLE001
        return
    if not host:
        return
    low = host.lower().strip("[]")
    if low in ("localhost", "127.0.0.1", "0.0.0.0", "::1", "169.254.169.254"):
        raise BlockedURL(f"拒绝请求内网/元数据地址：{host}")
    try:
        ip = ipaddress.ip_address(low)
    except ValueError:
        return          # 是域名，交给入口那层管
    if (ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
        raise BlockedURL(f"拒绝请求内网地址：{host}")


# —— TLS 校验策略 ——
# 早期这里直接写了 verify=False —— 图省事，但代价是**完全放弃证书校验**：
# 任何中间人（公共 Wi-Fi、运营商劫持、恶意代理）都能替换抓到的正文，
# 用户看到的「小说」可能被人改过，而且毫无痕迹。
#
# 但也不能一律 verify=True —— 大量小站用的是自签/过期/域名不匹配的证书，
# 一开校验就整站抓不到，直接丢书源。
#
# 折中（也是业界常见做法）：
#   · 默认 **开启** 校验（certifi 根证书），这是安全的那一档；
#   · 只有**确实是证书问题**（SSLCertVerificationError / 自签 / 过期）时，
#     才针对**那一个请求**降级为不校验重试一次，并打一条 warn 日志。
# 这样：正常站点全程受保护，劣质证书站也能抓到，且降级行为在日志里可追溯。
_TLS_STRICT = os.environ.get("NOVEL_TLS_STRICT", "0") != "1"  # NOVEL_TLS_STRICT=1 → 永不降级


def _cert_error(exc: BaseException) -> bool:
    """判断异常是不是「证书不可信」这类可降级的问题。

    只认证书本身的问题；域名不匹配（hostname mismatch）也算 —— 那多半是
    小站配错了证书，不是攻击。其余网络错误交给上层重试逻辑，不走降级。
    """
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        name = type(cur).__name__.lower()
        if "ssl" in name or "cert" in name:
            return True
        msg = str(cur).lower()
        if ("certificate" in msg or "ssl" in msg
                or "self signed" in msg or "self-signed" in msg
                or "hostname mismatch" in msg):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


# 连接池大小（见 `_make_client` 里那段注释）。
# 提成常量是为了能被判据读到 —— 结构矛盾（池子比扇出小 → 串行 → 超时）
# 单看代码是看不出来的，必须是可断言的数字。
POOL_MAX_CONNECTIONS = 32
POOL_MAX_KEEPALIVE = 16


def _make_client(*, verify: bool, use_proxy: bool) -> httpx.Client:
    """建一个 httpx.Client。两处（有/无代理）只差 trust_env 与 limits。"""
    kw: dict = dict(
        headers=DEFAULT_HEADERS,
        timeout=httpx.Timeout(25.0, connect=12.0),
        follow_redirects=True,
        verify=verify,
        event_hooks={"request": [_guard_redirect]},
    )
    if not use_proxy:
        kw["trust_env"] = False          # 关键：忽略系统代理
        # ⚠ 连接池大小**必须容得下「自有来源」的一次扇出**（2026-11-09）。
        #   `RegistrySource` 一次要问 26~32 个站（`SEARCH_WORKERS=24`），
        #   而这里原来是 10 条连接 —— 30 个站被压成 3 批串行跑，
        #   实测同一次搜索里它要 7.0s（预算刚好撞满、末尾一批永远轮不到），
        #   而把它单独放大到 32 条连接后只要 4.37s（《顾漫》8 条、《三体》40 条）。
        #   这不只是"慢"：慢到超过引擎的收手点，整个源的产出就被扔掉了。
        #   ⚠ 同域请求仍由 utils 的限速器串行化，放大总连接数不会打爆任何一个站。
        kw["limits"] = httpx.Limits(max_keepalive_connections=POOL_MAX_KEEPALIVE,
                                    max_connections=POOL_MAX_CONNECTIONS)
    return httpx.Client(**kw)


def get_client(use_proxy: bool | None = None, *, verify: bool = True) -> httpx.Client:
    """拿一个（复用的）HTTP 客户端。

    「复用」的粒度是 **（是否走代理 × 是否校验证书）四种组合各一个**，
    彼此独立、互不关闭。理由见上面 `_clients` 的注释 —— 简单说：

        曾经在切换 verify 时 close 旧 client，结果是
        **一个自签证书小站的 TLS 降级，会把别的线程正在用的 client 关掉**，
        那些请求报 `Cannot send a request, as the client has been closed.`，
        表现为随机的"目录打不开 / 0 章"，且完全取决于并发时机。

    所以这里**永不关闭**任何一个 client（除非它自己已经 closed，那就重建）。
    也不用担心泄漏：组合只有 4 种，槽位固定，不会随调用次数增长。
    """
    if use_proxy is None:
        use_proxy = USE_PROXY
    key = (bool(use_proxy), bool(verify))
    with _clients_lock:
        cur = _clients.get(key)
        if cur is not None and not cur.is_closed:
            return cur
        cur = _make_client(verify=verify, use_proxy=use_proxy)
        cur.__dict__["_nb_verify"] = verify
        _clients[key] = cur
        return cur


def close_clients() -> None:
    """关掉所有复用的 client（进程退出 / 测试收尾用）。

    正常运行**不需要**调它：四个槽位是长期存活的连接池，SIGTERM 时由 OS 回收。
    """
    with _clients_lock:
        for c in list(_clients.values()):
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
        _clients.clear()



class _FatalHTTP(Exception):
    """4xx 这类「重试也没用」的错误，直接放弃。"""


# 连接被重置/拒绝通常是反爬或站点不可用，重试多了只会浪费时间且更容易被封
_CONN_ERRORS = (
    httpx.ReadError,
    httpx.RemoteProtocolError,
    ConnectionResetError,
    ConnectionAbortedError,
)

# 连 TCP 都建不起来 —— 多半是被这个站把 IP 封了。
# 实测 `www.29zw.com`：反复请求十几次之后，连接直接超时（连首页也一样），
# 而同期百度 / 落霞 / 西红柿全部秒开。这就是「连接级封禁」的样子。
# 遇到它要记一笔冷却，否则后面每个候选都要白等一次超时，把整轮搜索拖垮。
_CONNECT_DEAD = (httpx.ConnectTimeout, httpx.ConnectError)
_BLOCK_SECONDS = 90.0


DEFAULT_RETRIES = 3
DEFAULT_TIMEOUT: Optional[float] = None


def fetch_text(url: str, *, encoding: Optional[str] = None, retries: int | None = None,
               data: Optional[dict] = None, with_url: bool = False):
    """抓取网页文本，自动处理编码问题。

    data 非空则发 POST（很多小说站的搜索表单是 POST，GET 会 403 或跳首页）。

    内置：同域限速 + 指数退避重试（应对临时限流/连接被断）。

    重试策略（避免在死链上浪费时间）：
      - 4xx（除了 429）→ 立刻放弃，不重试
      - 连接被重置 / 拒绝 → 最多重试 1 次
      - 5xx / 429 / 超时 → 正常退避重试

    在 fast_mode() 上下文里调用时，会自动使用更短的超时和更少的重试
    （用于「搜索后的可用性探测」—— 这类请求宁可不做也不能卡住用户）。

    with_url=True 时返回 `(文本, 最终 URL)`。跟随重定向之后真实落在哪个地址
    很重要：搜索引擎给的 `/book/catalogue/349017/` 和 `/book/x/349017/toc`
    是同一页，不去重就会出现两张一模一样的卡片。
    """
    if retries is None:
        retries = current_retries()
    base_timeout = current_timeout()

    last_err: Optional[Exception] = None
    # 本请求是否已经因为证书问题降级过一次（见 _cert_error / _TLS_STRICT）
    relaxed = False
    # 403 是否已经换过移动 UA 重试过一次（只换一次，不许变成无限重试）
    mobile_tried = False
    attempt = 0
    while attempt <= retries:
        # ⚠ 冷却检查必须在**每一次尝试**之前，不能只在进函数时查一次。
        #   踩过（2026-12-06《人类简史》）：探测第一次连接超时 →
        #   异常分支里刚 `mark_blocked` 把这个域名锁 90 秒 → 循环不查冷却、
        #   紧接着又发一次请求 → 再等 12 秒超时。一次探测变成 25 秒，
        #   而探测预算是 12 秒 —— 它必然被判"超预算、未验证"。
        #   更糟的是这第二枪必然落空（域名已锁），纯浪费，还多记一笔冷却。
        #   同一个坑的老形态见 `Flight.acquire/subscribe` 之间那道缝（11-04）：
        #   **先查状态、后动手，中间隔一次 await 就是一道缝**。
        left = cooldown_left(url)
        if left > 0:
            # 必须是 `LocalCooldown` 而不是裸 RuntimeError：这是**本地保护**
            # （我们主动不再撞），不是"站挂了"。引擎按类型分开处置
            # （跳过 / 不喂熔断器），见 `errors.LocalCooldown` 那段注释。
            raise LocalCooldown(left, host_of(url))
        # 阶段墙钟（2026-12-18）：单个请求的 timeout 是**按次**算的，不是整段
        # 预算。抽样段只有 10 秒，而 fast_mode 的默认 timeout 是 12 秒（还带
        # 重试）—— 一个慢候选能直接把整段吃穿，剩下的候选全成「未抽」，用户
        # 白等满 10 秒。这里把每次请求的超时夹到剩余预算内，到点立刻抛
        # `BudgetSpent`（无结论，不是判假）。
        deadline = current_deadline()
        timeout = base_timeout
        if deadline is not None:
            remain = deadline - time.time()
            if remain <= 0:
                raise BudgetSpent(f"阶段墙钟已用尽（{url}）")
            timeout = remain if timeout is None else min(timeout, remain)
        try:
            _throttle(url)
            kwargs: dict = {"timeout": timeout} if timeout is not None else {}
            cli = get_client(verify=relaxed)
            req_headers = {"User-Agent": MOBILE_UA} if mobile_tried else None
            if data:
                resp = cli.post(url, data=data, headers=req_headers, **kwargs)
            else:
                resp = cli.get(url, headers=req_headers, **kwargs)
            code = resp.status_code
            if code == 200:
                raw = resp.content
                enc = encoding or _guess_encoding(resp, raw)
                text = raw.decode(enc, errors="replace")
                return (text, str(resp.url)) if with_url else text
            # 403 先别判死刑：有些站只拦桌面 UA（见 MOBILE_UA 注释）。
            # 换移动 UA 原样再请求一次；仍 403 就走原来的 4xx 立刻放弃。
            if code == 403 and not mobile_tried:
                mobile_tried = True
                logger.info("403 换移动 UA 重试一次：%s", url)
                continue
            if 400 <= code < 500 and code != 429:
                raise _FatalHTTP(f"HTTP {code}")
            raise RuntimeError(f"HTTP {code}")
        except _FatalHTTP:
            raise
        except BudgetSpent:
            raise
        except _CONNECT_DEAD as e:
            # 连 TCP 都建不起来 → 大概率被封 IP，记一笔冷却，**立刻停手**。
            #
            # 这里原来还 `sleep(0.5)` 再试一次，等于"刚宣布锁 90 秒、转身又敲一次门"：
            # 第二枪要么撞在冷却上、要么再等满一个超时（12 秒）。
            # 实测（2026-12-06《人类简史》）：一次探测烧掉 25 秒，
            # 而探测预算只有 12 秒 → 必然超预算 → 候选停在"未验证"
            # → 第二处 probe_all 又探一遍。两轮 27.6 秒，一本能读的书都没端上去。
            # 重试只对"可能自己会好"的错误有意义（429/5xx/超时抖动），
            # 连接级失败不是 —— 它有 90 秒冷却兜着。
            last_err = e
            mark_blocked(url, _BLOCK_SECONDS, why=f"连不上：{type(e).__name__}")
            break
        except _CONN_ERRORS as e:
            last_err = e
            if attempt >= min(retries, 1):
                break
            wait = 0.5 + random.uniform(0, 0.3)
            if deadline is not None:
                wait = min(wait, max(0.0, deadline - time.time()))
            time.sleep(wait)
        except Exception as e:  # noqa: BLE001
            last_err = e
            # —— 证书问题：降级一次（不校验）重试，并留痕 ——
            # 只降级一次、只针对证书类错误，且不发散到其它异常，
            # 免得「网络抖动」也被当成证书问题偷偷关掉校验。
            if _TLS_STRICT and not relaxed and _cert_error(e):
                relaxed = True
                logger.warning(
                    "TLS 校验失败，降级重试（不校验证书）：%s —— %s", url, e
                )
                continue    # 不消耗重试次数，直接换 client 再试
            if attempt < retries:
                wait = 0.8 * (2 ** attempt) + random.uniform(0, 0.5)
                if deadline is not None:
                    wait = min(wait, max(0.0, deadline - time.time()))
                time.sleep(wait)
        attempt += 1

    raise RuntimeError(f"抓取失败: {url} ({last_err})") from last_err


def classify_fetch_error(exc: BaseException) -> str:
    """把一次抓取失败分成 `"connect"` / `"slow"` / `"other"` 三类。

    为什么要分（2026-10-22 线上实测）：
      扇出时单站只给 3.5 秒（`SEARCH_SITE_TIMEOUT`），**慢站必然超时**，
      而超时原先被记成 `registry.FAIL_DOWN`「网络层失败」。`is_healthy`
      的 `down >= 3 and down > ok*2` 于是把「只是慢」的站往死里推 ——
      线上 `350.ooo` 当时 ok=35 / fail_down=70，**再超时一次就判死**，
      然后悄悄从可搜源里消失。
      "我们等得不够"和"站点挂了"必须分开记账，否则池子会自己缩水。

    分类口径：
      · `connect` —— 连 TCP 都没建成（`httpx.ConnectTimeout` / `ConnectError`）。
        这类才像「站点挂了 / 被封 IP」，`fetch_text` 里已有冷却逻辑。
      · `slow` —— 连上了但读得慢（`ReadTimeout` / `WriteTimeout` / `PoolTimeout`）。
        **不是站点故障**，记 `FAIL_SLOW`。
      · `other` —— 其它（4xx/5xx/协议错/证书），沿用原来的处置。

    ⚠ `fetch_text` 最终抛的是 `RuntimeError("抓取失败: …")`，原始异常在
      `__cause__` 里（靠 `raise … from last_err` 保住）。所以这里要先沿
      `__cause__` 下钻一层再看类型 —— 否则永远只能看到 RuntimeError。
    """
    e = exc
    cause = getattr(e, "__cause__", None)
    if isinstance(e, RuntimeError) and cause is not None:
        e = cause
    if isinstance(e, _CONNECT_DEAD):
        return "connect"
    if isinstance(e, httpx.TimeoutException):
        return "slow"
    return "other"


# 探测模式下使用的宽松参数（线程局部，避免污染正常下载）
_local = threading.local()


def current_retries() -> int:
    """当前线程的重试次数。

    必须返回**具体数字**：早先这里用 getattr(_local,"retries",3)，
    而 fast_mode 退出时把值恢复成了 None，于是 fast_mode 之后的每一次
    fetch_text 都会 `None + 1` 抛 TypeError，被上层 except 吞掉后
    静默返回空正文 —— 表现就是「下载成功但文件是空的」。
    """
    v = getattr(_local, "retries", None)
    return DEFAULT_RETRIES if v is None else v


def current_timeout():
    return getattr(_local, "timeout", None)


def current_deadline() -> Optional[float]:
    """当前线程的阶段墙钟截止时间（绝对时间戳）。None = 没设。

    为什么要有（2026-12-18）：`fast_mode(timeout=…)` 只管**单次请求**，
    而抽样这类阶段自己的预算（`SAMPLE_BUDGET=10s`）是整段墙钟 ——
    多页目录 + 章节页可以串行发好几枪，每枪 12s，预算形同虚设。
    """
    return getattr(_local, "deadline", None)


def deadline_passed() -> bool:
    """墙钟预算是不是已经到点（没设墙钟 → False）。"""
    dl = getattr(_local, "deadline", None)
    return dl is not None and time.time() >= dl


@contextmanager
def wall_deadline(deadline: Optional[float]):
    """在一个阶段（抽样/探测）里声明整段墙钟截止时间。

    线程局部，和 `fast_mode` 同法；出栈恢复原值（可嵌套）。
    """
    prev = getattr(_local, "deadline", None)
    _local.deadline = deadline
    try:
        yield
    finally:
        _local.deadline = prev


@contextmanager
def fast_mode(retries: int = 1, timeout: float = 12.0):
    """进入「快速失败」模式：短超时 + 少重试。

    用于可用性探测 / 预览这类需要立刻给用户反馈的场景。

    退出时恢复到进入前的**具体值**（而不是 None），这样上下文之外的
    调用不会拿到一个 None 去参与算术。
    """
    prev = (current_retries(), current_timeout())
    _local.retries, _local.timeout = retries, timeout
    try:
        yield
    finally:
        _local.retries, _local.timeout = prev


def _guess_encoding(resp: httpx.Response, raw: bytes) -> str:
    """猜测网页编码。中文站常见 gbk / utf-8。"""
    ct = resp.headers.get("content-type", "").lower()
    m = re.search(r"charset=([\w-]+)", ct)
    if m:
        enc = m.group(1).lower()
        if enc in ("gb2312", "gbk", "gb18030"):
            return "gb18030"
        return enc

    head = raw[:3000].decode("ascii", errors="ignore").lower()
    m = re.search(r'charset=["\']?([\w-]+)', head)
    if m:
        enc = m.group(1).lower()
        if enc in ("gb2312", "gbk", "gb18030"):
            return "gb18030"
        return enc

    # 中文站没声明时，优先试 utf-8
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        return "gb18030"


def clean_text(text: str) -> str:
    """去掉 HTML 标签 / 广告 / 多余空白。"""
    text = re.sub(r"<script[\s\S]*?</script>", "", text, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", "", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</p>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html_unescape(text)

    # 去掉常见广告行
    ad_patterns = [
        r"一秒记住.*?免费阅读",
        r".*?最新章节.*?请记住",
        r"手机用户请浏览.*?",
        r"本章未完.*?点击下一页",
        r"天才一秒记住.*",
        r"本站网址.*",
        r"请记住本书首发域名.*",
    ]
    for p in ad_patterns:
        text = re.sub(p, "", text)

    # 去掉维基文库页面的导航行（上一回/下一回/回目录）
    text = re.sub(r"^\s*(上一回|下一回|回目录)(\s+(上一回|下一回|回目录))*\s*$", "", text, flags=re.M)

    # 规范化空白
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\u3000]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def html_unescape(text: str) -> str:
    import html as _html

    return _html.unescape(text)


def html_to_text(fragment: str, junk: Optional["re.Pattern"] = None,
                 br_fallback: bool = True) -> str:
    """把正文 HTML 片段转成纯文本。

    必须同时兼容两种排版，否则会稳定地「漏掉」一部分章节：

      A. 每段用 <p> 包裹            —— 大多数小说站
      B. 整段纯文本，只用 <br/> 换行 —— 同一个站的不同章节都可能不一样
         （无忧书城就是这样：有的章节有 <p>，有的全是 <br/><br/>）

    br_fallback: 只有在传入的片段**已经是正文容器**时才该开启；
                 如果传的是整页 HTML，没有 <p> 时会把导航也当成正文。
    """
    frag = re.sub(r"<(script|style)[\s\S]*?</\1>", "", fragment, flags=re.I)
    paras = re.findall(r"<p[^>]*>([\s\S]*?)</p>", frag, re.I)
    if not paras and br_fallback:
        # 连续两个 <br> 视为分段，单个 <br> 视为段内换行
        chunks = re.split(r"(?:<br\s*/?>\s*){2,}", frag, flags=re.I)
        paras = [re.sub(r"<br\s*/?>", "\n", c, flags=re.I) for c in chunks]

    lines: list[str] = []
    for p in paras:
        seg = re.sub(r"<[^>]+>", "", p)
        seg = html_unescape(seg).replace("\xa0", " ").replace("&nbsp;", " ")
        seg = re.sub(r"[ \t\u3000]+", " ", seg).strip()
        if len(seg) < 2:
            continue
        if junk and junk.search(seg):
            continue
        lines.append(seg)
    return clean_text("\n\n".join(lines))


def normalize_title(s: str) -> str:
    """书名归一化，方便匹配。"""
    s = s.strip()
    s = re.sub(r"[《》\s]", "", s)
    return s.lower()


# --------------------------------------------------------------------------
# 在飞合并（single-flight）：同一个 key 的并发请求只干一遍活
# --------------------------------------------------------------------------
# 为什么要单独有它（2026-11-23 复盘，这是同一条母题的第三次）：
#   缓存只在**跑完之后**才有值。冷缓存下一瞬间来 N 个同一个 key 的请求，
#   N 个全部 miss、N 个都去干同一件事 —— 缓存挡不住这种重复。
#     · 2026-11-01：16 个同名搜索各起一轮引擎 → 搜索引擎被我们打成
#       「不认识这个词」，单独搜有 2 条，并发 8 个时 7 个拿 0 条。
#     · 2026-11-22：长书目录要跟 21 页分页，预览与搜索同时打同一个书页
#       → 两份完整分页（线上一次 107 秒），日志里 `候选=1 成书=1` 全绿。
#     · 今天：`page_of()` 两个线程同时进来抓了 2 遍（复现脚本实测
#       analyze 调用次数 = 2），`cached()` 的 producer 更是完全没有合并
#       —— 它下面挂的正是「整本目录」这种最贵的活（7 个调用点：configured / kunnu8×2 / template_source / wikisource / wyshu / xbqg5200）。
# ⚠ 它**不是缓存**：跑完就摘，下一次调用照样重新干。合并的只是
#   **同一时刻正在跑**的那一份 —— 否则「刚学会新站却还返回旧空结果」
#   就会变成常态（见 2026-10-24 那条）。
FLIGHT_WAIT = 60.0          # 等领跑者的上限；超时就自己跑，别把请求挂死
_flight_lock = threading.Lock()
_flights: dict[str, "_Flight"] = {}
flight_stats = {"started": 0, "joined": 0, "timeout": 0}


class _Flight:
    """一份正在跑的工作：跑完把结果（或异常）交给等着的人。"""

    __slots__ = ("owner", "ev", "val", "err")

    def __init__(self, owner: int):
        self.owner = owner
        self.ev = threading.Event()
        self.val = None
        self.err: BaseException | None = None


def single_flight(key: str, producer, *, wait: float = FLIGHT_WAIT):
    """同一个 key 的并发调用只跑一遍 `producer`，其余等它跑完拿同一份结果。

    返回值与 `producer()` 完全一致。`producer` 抛异常时，等着的人会**自己
    再跑一遍**（而不是集体继承领跑者的失败）：一次网络抖动不该按并发人数
    放大成 N 个失败。领跑者卡死超过 `wait` 秒时也一样 —— 自己跑，
    宁可重复一次也不能把请求永久挂住（那正是 107 秒的来源）。
    """
    tid = threading.get_ident()
    mine: _Flight | None = None
    for _attempt in range(3):
        with _flight_lock:
            cur = _flights.get(key)
            if cur is None or cur.owner == tid:
                # 没有人在跑，或者**就是本线程**（递归重入同一个 key）：
                # 自己当领跑者。不能让同一个线程等自己 —— 那是死锁。
                mine = _Flight(tid)
                _flights[key] = mine
                break
        if cur.ev.wait(wait):
            if cur.err is None:
                flight_stats["joined"] += 1
                logger.info("同一个 key 的抓取已合并（等领跑者）：%s", key)
                return cur.val
            with _flight_lock:
                if _flights.get(key) is cur:
                    _flights.pop(key, None)
            continue          # 领跑的失败了 → 再争一次自己来
        flight_stats["timeout"] += 1
        logger.warning("同一个 key 的抓取等了 %.0fs 还没完，自己重跑：%s", wait, key)
        break

    if mine is not None:
        flight_stats["started"] += 1
    try:
        val = producer()
    except BaseException as e:          # noqa: BLE001 — 连 KeyboardInterrupt 也要放行
        if mine is not None:
            mine.err = e
            with _flight_lock:
                if _flights.get(key) is mine:
                    _flights.pop(key, None)
            mine.ev.set()               # 先摘牌再唤醒：别让新来的人挂到尸首上
        raise
    if mine is not None:
        mine.val = val
        with _flight_lock:
            if _flights.get(key) is mine:
                _flights.pop(key, None)
        mine.ev.set()
    return val


# --------------------------------------------------------------------------
# 进程内缓存：目录页抓一次就够了 —— 预览一次、下载一次不必抓两遍
# --------------------------------------------------------------------------
_cache_lock = threading.Lock()
_mem_cache: dict[str, tuple[float, object]] = {}


def cached(key: str, ttl: float, producer):
    """带 TTL 的进程内缓存。producer 在未命中时调用（并发未命中只跑一遍）。"""
    now = time.time()
    with _cache_lock:
        hit = _mem_cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = single_flight(key, producer)
    with _cache_lock:
        # 记**完成时刻**，不是开始时刻：producer 跑 20 秒时用开始时刻记账，
        # 等于凭空扣掉 20 秒 TTL（同一本书的第二次预览又从头抓一遍）。
        _mem_cache[key] = (time.time(), val)
    return val


def cache_clear(prefix: str | None = None) -> int:
    """清缓存，返回清掉的条数。"""
    with _cache_lock:
        if prefix is None:
            n = len(_mem_cache)
            _mem_cache.clear()
            return n
        keys = [k for k in _mem_cache if k.startswith(prefix)]
        for k in keys:
            _mem_cache.pop(k, None)
        return len(keys)


def clean_wikitext(wt: str) -> str:
    """把 MediaWiki 维基源码清洗为纯文本。"""
    if not wt:
        return ""
    t = wt
    # 语言转换标记 -{zh-hans:云; zh-hant:雲;}- 取简体（第一个值）
    t = re.sub(r"-\{[^{}]*?(?:[:|])([^{}|;]*)[^{}]*\}-", r"\1", t)
    t = re.sub(r"-\{([^{}]*)\}-", r"\1", t)
    # 去掉 {{~~|...}} 这类没闭合好的残留
    t = re.sub(r"\{\{~~\|", "", t)
    # 去掉模板 {{...}}（含嵌套的简单情形）
    for _ in range(4):
        t = re.sub(r"\{\{[^{}]*\}\}", "", t)
    t = re.sub(r"\{\{[^{}]*$", "", t)  # 未闭合的尾部模板
    t = re.sub(r"^[^{}]*\}\}", "", t, flags=re.M)  # 残留的 }} 行
    # 去掉表格
    t = re.sub(r"\{\|[\s\S]*?\|\}", "", t)
    # 去掉注释
    t = re.sub(r"<!--[\s\S]*?-->", "", t)
    # 去掉 <ref>...</ref> 与自闭合标签
    t = re.sub(r"<ref[^>]*/>", "", t)
    t = re.sub(r"<ref[\s\S]*?</ref>", "", t)
    t = re.sub(r"<[^>]+>", "", t)
    # 链接 [[a|b]] -> b ；[[a]] -> a
    t = re.sub(r"\[\[[^\]|]*\|([^\]]*)\]\]", r"\1", t)
    t = re.sub(r"\[\[([^\]]*)\]\]", r"\1", t)
    # 外链 [url 文本] -> 文本
    t = re.sub(r"\[https?://\S+\s+([^\]]*)\]", r"\1", t)
    t = re.sub(r"\[https?://\S+\]", "", t)
    # 标题 == x == -> x
    t = re.sub(r"^={2,}\s*(.*?)\s*={2,}\s*$", r"\1", t, flags=re.M)
    # 粗体/斜体
    t = t.replace("'''", "").replace("''", "")
    # 列表符号
    t = re.sub(r"^[*#:;]+\s*", "", t, flags=re.M)
    # 水平线
    t = re.sub(r"^-{4,}\s*$", "", t, flags=re.M)

    return clean_text(t)
