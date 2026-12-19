"""联网发现：本地来源搜不到时，自己出去把书找回来。

三步，正好对应「去搜索 → 拿到网站 → 去爬取」：

    1. `websearch.find_book_pages()`  搜索引擎找「书页 URL」
    2. 并发核实每个候选              直链打开，看它有没有目录（`webfetch`）
    3. 把核实的成果写进来源库         下次搜同一本书，秒出（`registry`）

为什么绕开「站内搜索」
----------------------
很多站（比如实测的 29zw.com）搜索接口被 Cloudflare WAF 拦得死死的，
但详情页 / 目录 / 正文全敞开。**它不是不能抓，只是不能搜** ——
而「搜」这件事，搜索引擎已经替我们做了。所以这条路
根本不需要那些站的搜索功能，也就绕开了最容易被封的一环。
"""
from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Optional
from urllib.parse import urlparse

from . import registry, sitelearn, webfetch, websearch
from .models import BookResult
from .relevance import score as score_result
from .utils import fast_mode, fetch_text, host_of, single_flight

logger = logging.getLogger("novel.discovery")

LogFn = Callable[[str, str, bool], None]

DISCOVER_WORKERS = 10
DISCOVER_BUDGET = 16.0      # 核实阶段的总预算（秒）
PAGE_TTL = 900              # 抓下来的页面在内存里留多久

# 页面缓存：核实阶段抓过的详情页，探测阶段不用再抓一遍
_pg_cache: dict[str, tuple[float, dict]] = {}

# 最近一轮核实的账本（threading.local：并发的两次搜索不互相覆盖）。
# engine 在 `_discover()` 之后读它，写进 search.done 的 `联网核=` 一格。
_tally_local = threading.local()


def last_tally() -> dict:
    """最近一次 `discover()` 的核实账本（没有就返回空 dict）。"""
    return dict(getattr(_tally_local, "tally", None) or {})


def clear_tally() -> None:
    _tally_local.tally = None
_pg_lock = threading.Lock()


# ---------------------------------------------------------------------------
# 页面缓存
# ---------------------------------------------------------------------------
def page_of(url: str, *, force: bool = False, full: bool = False) -> dict:
    """抓并解析一个页面，成功的结果缓存起来。

    `full=True` 是**下载**这条路：要求把分页目录一路跟到底。
    ⚠ 不能复用核实阶段那份缓存 —— 那一份只跟了 3 页（核实阶段 12 秒预算
      要分给所有候选），拿它去下载等于"把 100 页的书当 3 页交付"。
      2026-11-22 之前更糟：连分页都认不出来，长书全都只下到前 100 章。

    ⚠ **未命中时按 (地址, 要不要整本) 走单飞**（2026-11-23）：
      缓存是"跑完之后"才有的，冷缓存下同一个书页被两处同时要，
      原先会各自完整解析一遍 —— 长书就是两份 21 页分页（线上一次 107 秒）。
      实测复现：两个线程同时进来 → `webfetch.analyze` 被调用 **2 次**。
      `full` 必须进 key：探测只要 3 页、下载要 40 页，合成一份要么让下载
      拿到残目录，要么让探测陪着跑 25 秒。
    """
    url = (url or "").strip()
    if not url:
        return {"kind": "unknown", "url": url}
    now = time.time()
    if not force:
        with _pg_lock:
            hit = _pg_cache.get(url)
            if hit and now - hit[0] < PAGE_TTL:
                old = hit[1]
                # 要整本、而缓存那份后面还有页没跟 → 重新解析（不返回残目录）。
                if not (full and old.get("toc_pending")):
                    return old
    data = single_flight(f"pg{int(bool(full))}:{url}",
                         lambda: webfetch.analyze(url, full=full))
    if data.get("kind") in ("toc", "chapter"):
        with _pg_lock:
            # 请求地址和重定向后的地址都存一份 —— 核实阶段用的是原始地址，
            # 之后按书抓目录用的是最终地址，不存两份就要多抓一次。
            _pg_cache[url] = (time.time(), data)
            real = data.get("final_url")
            if real and real != url:
                _pg_cache[real] = (time.time(), data)
    return data


def forget_pages() -> int:
    with _pg_lock:
        n = len(_pg_cache)
        _pg_cache.clear()
        return n


# ---------------------------------------------------------------------------
# 书名清洗
# ---------------------------------------------------------------------------
_TAIL_NOISE = re.compile(
    r"(最新章节|最新更新|全文阅读|免费阅读|在线阅读|无弹窗|txt下载|全集|全文"
    r"|小说全文|章节目录|最新章节列表|全部章节|章节列表|目录|列表|"
    r"在线阅读全文|笔趣阁|免费全文)+")
_SITE_TAIL = re.compile(r"[\s\-_|—·]+[^\-_|—·]{0,12}"
                        r"(小说网|文学网|读书网|书城|书院|阅读网|小说阅读|小说吧|中文网)\s*$")


def clean_book_title(s: str) -> str:
    """把搜索引擎给的标题洗成书名。

    Bing 给的常常是「药鼎仙途最新章节_药鼎仙途小说全文阅读_落霞读书」这种，
    直接当书名显示会很长很丑。

    另外要把标题里的**话题标签符**剥掉：搜索引擎会把「#活着」这种话题标签
    原样带进标题，实测搜「余华 活着」时出现过一个源叫 `#活着`（首播网），
    展示出来很脏，而且 `#` 会让 normalize 之后的名字和别的源对不上，
    影响「同一本书」的合并判断。
    """
    s = re.sub(r"\s+", " ", (s or "").strip())
    s = _SITE_TAIL.sub("", s)
    # 反复剥：「药鼎仙途最新章节列表」要剥两次才对
    for _ in range(3):
        new = _TAIL_NOISE.sub("", s).strip()
        if new == s:
            break
        s = new
    # 中文小说书名一般不含空格；空格往往是「书名 作者」或「书名 - 站名」
    parts = [p.strip(" _-—|·") for p in re.split(r"[_\-—|·,，:：/]", s) if p.strip(" _-—|·")]
    if parts:
        # 取第一个「像书名」的段：2~20 字，且不是纯英文/网址
        for p in parts:
            p = re.sub(r"[（(][^）)]*[）)]\s*$", "", p).strip()
            p = p.lstrip("#＃").strip()          # 剥掉话题标签符
            if 1 < len(p) <= 24 and re.search(r"[\u4e00-\u9fff]", p):
                return p
        s = parts[0].lstrip("#＃").strip()
    return s.strip()[:40]


# ---------------------------------------------------------------------------
# 从来源库找
# ---------------------------------------------------------------------------
def from_registry(keyword: str, *, limit: int = 8) -> list[BookResult]:
    out: list[BookResult] = []
    for b in registry.find_books(keyword, limit=limit):
        r = BookResult(
            title=b.get("title", ""), author=b.get("author", ""),
            source="web", url=b["url"], intro=b.get("intro", ""),
            source_display="联网发现",
        )
        r.cover = b.get("cover", "") or ""
        r.chapter_count = int(b.get("chapters", 0) or 0)
        # 这条地址**失败过几次**要跟着走（2026-12-14）：联网来源拿它判断
        # "库里有"能不能当"已经找到了"。不是健康度，是"现在还活着吗"。
        r.lib_fail_streak = int(b.get("fail_streak", 0) or 0)
        host = b.get("host", "")
        r.note = f"来自 {registry.site_label(host)}" if host else ""
        # 来源库里存过的「目录可能不全」要原样交回（2026-12-19）。
        # 不交回的话，库命中这条最常走的路反而看不到警告：结果卡显示
        # 「目录 12 章」和"这本书就是 12 章"一模一样。
        if b.get("note"):
            r.chapter_note = str(b["note"])
        out.append(r)
    return out


# ---------------------------------------------------------------------------
# 联网发现
# ---------------------------------------------------------------------------
def _bump(tally: Optional[dict], key: str, name: str) -> None:
    """往这一轮的核实账本里点一个名。

    ⚠ 一定要记**名字**（2026-10-31）：线上出现过「核实候选站点 5 个地址」
      之后只有 2 条失败日志，另外 3 个凭空消失 —— 复盘时没法判断这轮是
      「候选全被 403 拦」还是「打开的都是不相干的页面」，而这两种的处置
      完全相反（前者换搜索词/放弃这本书，后者说明目录识别有 bug）。
    """
    if tally is None:
        return
    tally.setdefault(key, []).append(name)


def _host_usable(host: str) -> bool:
    """这个站现在**会不会被 `_verify` 真的打开**。

    没见过的站算「能用」（`known_site` 返回 None）—— 未知不等于坏。
    ⚠ 必须和 `_verify` 里那道跳过判据**同一口径**，否则「活候选有几个」
      会算错，复核名额开关跟着错（这类"两个入口各写一遍"的漂移，
      11-17 已经在一个更贵的地方吃过一次）。
    """
    site = registry.known_site(host)
    return not site or registry.is_healthy(site)


# 手里还有这么多个「能打开的候选」时，就不必去复核被判死的站了。
# 复核要占一个并发槽、最多 10 秒 —— 有希望的候选还排着队时，它不值。
RECHECK_MAX_LIVE = 2


def _pick_recheck(uniq: list[dict], live_n: int,
                  tally: Optional[dict]) -> Optional[dict]:
    """候选几乎全被判死时，挑**一个**来复核（2026-11-21）。

    现场：搜《乡土中国》拿到 6 条候选，其中 5 条是库里的死站、1 条是
    「有书无目录」的电子书站 —— 于是一个请求都没发就判 0 命中。
    而那 5 条里有 `www.tyshu.cc`：它的 15 篇目录是真的，只是我们当时
    没认出来（见 `webfetch._own_toc_block`）→ 三次 shape 失败 → 永久跳过。

    「永久跳过」本来是省预算的设计，代价是**我们判错一次就再也回不来**。
    11-17 给「学站」那条路补了试用通道（`probation_sites`），
    但用户真正等的这条路（核实候选）没有 —— 这是同一母题的第二个入口。

    收窄到三条，免得变成"每轮白打一个死站"：
      · 只在活候选 < `RECHECK_MAX_LIVE` 时做（有希望时先给希望）；
      · 只挑 `worth_recheck()` 认的（失败全在形状上，从没连不上）；
      · 每轮最多 1 个，并**点名**进账本（`复核=`）。
    """
    if live_n >= RECHECK_MAX_LIVE:
        return None
    for c in uniq:
        site = registry.known_site(c["host"])
        if not site or registry.is_healthy(site):
            continue
        if not registry.worth_recheck(site):
            continue
        _bump(tally, "recheck", c["host"])
        logger.info("活候选只剩 %d 个 → 挑 %s 复核一次（它历史上失败在「不是目录」）",
                    live_n, c["host"])
        return c
    return None


def _verify(cand: dict, keyword: str, tally: Optional[dict] = None,
            *, force: bool = False) -> Optional[BookResult]:
    """核实一个候选：打开它，看有没有目录。

    `force=True` 只给「复核」用：这个站历史上被判死，但失败**全在形状上**
    （页打开了、只是没认出目录），而这条判据是我们自己下的 ——
    见 `registry.worth_recheck()` 与 `_pick_recheck()`。
    """
    url, host = cand["url"], cand["host"]

    # 库里记着这个站已经不行了（连续失败过），就别再花一个并发槽去撞它。
    # 一个候选要占 10 秒超时预算，而整轮核实只有十几秒。
    site = registry.known_site(host)
    if site and not registry.is_healthy(site) and not force:
        logger.debug("跳过已失效站点 %s", host)
        _bump(tally, "skipped_dead", host)
        return None
    if site and not registry.is_healthy(site):
        # 复核：明知它被判死也要开一次。**必须留痕** —— 否则复盘时
        # 「这一轮多花了 10 秒」在我们自己的账上找不到出处。
        logger.info("复核被判死的候选 %s（历史上失败在「不是目录」，不是连不上）",
                    host)

    try:
        # retries=0：核实阶段必须**硬性**卡住时间。一个连不上的站
        # 重试一次就是 2 倍超时，会把整轮预算吃光（实测踩过）。
        with fast_mode(retries=0, timeout=10.0):
            data = page_of(url)
    except Exception as e:  # noqa: BLE001
        logger.info("候选核实失败 %s: %s", host, e)
        _bump(tally, "fetch_fail", host)
        # 记账交给 `registry.note_fetch_fail()` 一处判：连不上/5xx 才算"站点可能
        # 挂了"；**读超时**是我们等得不够（核实只给 10 秒）记 FAIL_SLOW；
        # 而**本地限流冷却**（`fetch_text` 一个请求都没发）根本不该记账 ——
        # 这一处原来手写 `classify_fetch_error(e)=="slow"`，把我们的保护记成了
        # 站点故障（2026-11-17 复盘：6 个入口漏了 6 个）。
        registry.note_fetch_fail(host, e)
        return None

    if data.get("kind") != "toc":
        # why=shape：页**打开了**，只是不是章节目录 —— 多半是搜索引擎
        # 给的地址指向了书页/简介页，是我们 URL 猜错，不是站不行。
        # （早先这里和上面的网络失败记成同一笔，把好站拖进"高失败率"。）
        registry.note_site(host, ok=False, why=registry.FAIL_SHAPE)
        # ⚠ 这一行以前没有（2026-10-31）。没有它，「打开了但不是目录」
        #   就从日志里彻底消失，剩下的人只看到「核实 5 个、失败 2 条」。
        logger.info("候选不是目录 %s: kind=%s 标题=《%s》 %s",
                    host, data.get("kind"), (data.get("title") or "")[:24],
                    (data.get("note") or "")[:40])
        _bump(tally, "not_toc", host)
        return None

    toc = data.get("toc") or []
    # 用跟随重定向之后的地址当书的唯一标识 ——
    # 搜索引擎给的 /book/catalogue/349017/ 和站点自己的 /book/x/349017/toc
    # 是同一页，用原始地址当键就会重复收录。
    real_url = data.get("final_url") or url
    real_host = data.get("host") or host
    # 站名（"落霞读书"）比 host（"www.luoxiaks.net"）好认得多；
    # `analyze` 已经从 og:site_name / title 尾巴里顺手学了一份
    site_name = data.get("site_name") or ""

    title = clean_book_title(data.get("title") or cand.get("title") or "") or keyword
    r = BookResult(
        title=title, author=(data.get("author") or "")[:40],
        source="web", url=real_url, intro=(data.get("intro") or "")[:200],
        source_display="联网发现",
    )
    r.available = True
    r.chapter_count = len(toc)
    r.note = f"来自 {site_name or real_host}"
    # 目录可能只是「最新章节」片段（站点把完整目录放在另一个页面）。
    # 必须**如实带出去** —— 界面把「12 章」当全书，用户下完才发现只有零头。
    if data.get("chapter_note"):
        r.chapter_note = str(data["chapter_note"])

    registry.note_site(real_host, ok=True, **({"name": site_name} if site_name else {}))
    if force and real_host == host:
        # 复核成功 → 结掉「我们没认出目录」那几笔旧账，否则它永远差一次
        # 才够「不健康」的比值（见 `registry.note_recheck_ok`）。
        registry.note_recheck_ok(host)
    registry.note_book(real_url, title=r.title, author=r.author, host=real_host,
                       intro=r.intro, chapters=r.chapter_count,
                       # ⚠ 把「目录可能不全」一起记进来源库。
                       #   不记的话，来源库面板只会显示「12 章」——
                       #   和"这本书就是 12 章"长得一模一样，而这条信息
                       #   恰恰是用户下完才发现上当时最需要的那句。
                       #   这里交的是**本次结论**（None → ""），完整就清掉旧警告。
                       note=str(data.get("chapter_note") or ""))
    r.score = score_result(r, keyword)
    _bump(tally, "hit", real_host)
    logger.info("联网发现命中: %s 《%s》 %d 章 (质量 %.2f)",
                real_host, r.title, r.chapter_count, float(data.get("quality") or 0))
    return r


# ---------------------------------------------------------------------------
# L 源升级：把「找到的站」升级成「下次能直接搜的源」
# ---------------------------------------------------------------------------
# 并发预算：学一个站要发好几个请求（爆破搜索路径），不能占太多槽位，
# 否则会和「用户正在等的那次搜索」抢带宽。
_LEARN_WORKERS = 3
# ⚠ 预算必须**跟着批量大小走**，不能是一个固定的小常数。
#   实测事故（2026-10-18 线上）：固定 14 秒 + 一次 12 个目标 + 3 线程，
#   接口只回了 `learned=0 / failed=5` —— 5 个站用光了 14 秒，
#   另外 7 个一个都没轮到。而学一个站的成本是
#   「抓首页（超时上限 20 秒）+ 最多 6 次搜索路径爆破」，
#   正常也得 4~10 秒，14 秒顶多覆盖 3~4 个站。
#   所以改成「每站 8 秒、上限 120 秒」：小批量跑得完，大批量也总有个头，
#   超出的部分由下面的 `pending` 如实报出来，下一轮接着学。
_LEARN_BUDGET_PER_SITE = 16.0
_LEARN_BUDGET_MIN = 14.0
_LEARN_BUDGET_MAX = 120.0
# 学站时抓「首页」的超时（秒，`retries=0`，最多两次：https 失败再试 http）。
#
# ⚠ 为什么必须显式限定 —— 线上实测（2026-10-21 03:20）：
#       `站点学习超预算，先收手（还剩 23 个没学完）`，接口耗时 120011ms
#   也就是一整批 120 秒预算，只学完 0~1 个站，剩下 23 个原样留着。
#   根因：这一段抓首页**没走 fast_mode**，用的是全站默认
#       retries=3 + timeout=25s → 一个打不通的站最坏 4×25=100 秒，
#       https 再叠一次 http 兜底 = **200 秒**。
#   于是 `_LEARN_BUDGET_PER_SITE=8` 这个预算假设跟实际差了一个数量级：
#   3 个线程、120 秒，只够跑完一两个"死站"。
#   后果是来源库 113 个站里 97 个永远学不到搜索模板（可搜源只有 16 个），
#   而"每夜 3 批"的节奏按这个吞吐要跑几十天。
#
# 学站是**后台的锦上添花**，不是用户正在等的请求 —— 一个站打不通就该
# 十几秒内放弃、换下一个，而不是陪着它把超时重试耗完。
_LEARN_FETCH_TIMEOUT = 6.0
# 学站时「爆破搜索路径」最多验几个候选。
#
# ⚠ 原值是 6，而 `sitelearn.SEARCH_PATHS` 有 19 项、`guess_templates()`
#   还在后面追加了「经典路径 × 参数名」和杰奇 CMS 组合 —— 也就是说
#   预算 6 只能覆盖到表的前 6 条，**表尾那些高频组合永远轮不到**。
#   实测 `book.washai.net`：真实搜索是 `/?s={kw}`（`/?s=` 在表里第 17 位），
#   预算 6 时一次都试不到，于是被记成"这个站没有搜索接口"。
#   所以预算必须够走完整张表（见 `guess_templates()` 的重排）。
_LEARN_GUESS_BUDGET = 12


def _learn_budget(n_targets: int) -> float:
    """按这一批的规模算时间预算（秒）。"""
    return max(_LEARN_BUDGET_MIN,
               min(_LEARN_BUDGET_MAX, _LEARN_BUDGET_PER_SITE * max(n_targets, 1)))


# 复核（reverify）的时间预算。
#
# ⚠ 原来这一趟**根本没有预算**：串行 for 循环，一个站最多 2 个探测词 ×
#   （1 次真实探测 + `rounds=2` 的控制实验）= 最多 9 个请求，每个
#   `fast_mode(timeout=10)`。而接口是「学站 120 秒（有上限）+ 复核（无上限）」
#   拼起来的 —— 线上实测 2026-10-22：
#     · 05:08  13 个站 → 整条请求 **168676ms**（学站 120s + 复核 48.7s）
#     · 05:51  15 个站 → **211711ms**（91.7s 全在复核）
#   复核跑不完本身不致命（没结论的站会留在 `reverify_candidates()` 里，
#   下一轮接着查），但**总时长必须有个头**，而且撞了预算要如实报 `pending`
#   —— 跟学站那段同一条纪律：收手可以，不许沉默地收手。
_REVERIFY_BUDGET_PER_SITE = 26.0
_REVERIFY_BUDGET_MIN = 26.0
_REVERIFY_BUDGET_MAX = 100.0

# 一个站最多问几遍（没结论才问下一遍），两遍之间退开多久。
# 为什么值得多问一遍：复核**一晚只有一次机会**，碰上限速就"明天再说"，
# 而假站会在这 24 小时里的每一次搜索里被白打一遍（见下面那段长注释的实测）。
# 退 1 秒是给同域限速让路（`utils` 里本来就按 0.3s 排队，这里是"换个节奏再问"）。
_REVERIFY_ATTEMPTS = 2
_REVERIFY_RETRY_WAIT = 1.0

# 站点回「搜索间隔 N 秒」时，最多等它几秒。
#
# ⚠ 这个数不是拍的，是**两档实测**定出来的（2026-11-12 深夜，线上）：
#   · 10 秒档（`www.bqg5555.cc` / `www.nana00.com`）：隔 11 秒再问 →
#     第二次拿回 47KB 真结果页（第一次 10KB 是首屏）。**等是有效的**。
#   · 30 秒档（`350.ooo` / `www.maozhuar.com`）：隔 30.5 秒再问 →
#     仍然是那句 `alert("搜索间隔: 30 秒")`，连等两次都不放行。
#     按 32 秒去等的结果是：一个站吃掉 **136.9 秒**，预算当场用光，
#     同一批里另外 2 个站一次都没被查（`pending=2`）—— 比"不等"更糟。
# 所以只等便宜的那一档：等得起 12 秒（盖住 10 秒档），30 秒档直接记
# `throttled`（不算结论、不算没结论），一夜只花 3 个请求。
_REVERIFY_BUSY_WAIT = 12.0

# 「没结论」连续几夜就算这个模板对我们没用 —— **这条是终点**（2026-11-12）。
#
# 线上实证：6 个站（350.ooo / m.kudushu / bqg5555 / hodei / maozhuar / nana00）
# 每夜 03:18 / 03:40 / 04:00 各被复核一轮，每站 2 个探测词 × 2 次尝试，
# 连着 3 天名单一字不差，总计 ≈36+ 请求/夜、零信息。
# 病根不是判据不对，而是**判据只有两个终点（判假撤、判真盖章），
# 「没结论」没有终点** —— 它只是 `unjudged += 1` 然后留在队列里等明天。
# 3 夜的量是拍的：真站碰上偶发限速不会连中三夜（限速现在也会被认出来、
# 单独记 `throttled`，不算 miss）；连中三夜说明这个站**我们拿它没办法**
# （搜不到自己库里的书名 / 整站 403 / 结论永远打架）。
_REVERIFY_MISS_MAX = 3


def _reverify_budget(n_targets: int) -> float:
    """按这一批的规模算复核预算（秒）。"""
    return max(_REVERIFY_BUDGET_MIN,
               min(_REVERIFY_BUDGET_MAX,
                   _REVERIFY_BUDGET_PER_SITE * max(n_targets, 1)))


def learn_sites(
    hosts: list[str],
    *,
    keyword: str = "",
    log: Optional[LogFn] = None,
) -> dict:
    """给一批刚验证可用的站学站内搜索模板。

    为什么要单独一趟、而不是在 `_verify()` 里顺手做：
    `_verify()` 只抓了**书页**（详情页），那上面通常没有搜索框
    （搜索框在首页 / 列表页）。而且爆破搜索路径是**额外请求**，
    混在核实阶段会拖慢「用户正在等的那一批」。

    所以放在核实完、结果已经交给用户之后，后台慢慢学 —— 用户这次
    只关心结果，学习是为了**下一次**能在自己的源里搜到。

    这一步是「L 源越用越大」的关键：**每搜一次新书，就可能多几个可搜源。**
    """
    hosts = [h for h in dict.fromkeys(h or "" for h in hosts) if h]
    if not hosts:
        return {"learned": 0, "failed": 0, "skipped": 0, "pending": 0}

    def say(title: str, detail: str = "", ok: bool = True) -> None:
        if not log:
            return
        try:
            log(title, detail, ok)
        except Exception:  # noqa: BLE001
            pass

    # 已经会了 / 已放弃的站直接跳过
    todo = [h for h in hosts if registry.should_try_learn(h)]
    skipped = len(hosts) - len(todo)
    if not todo:
        return {"learned": 0, "failed": 0, "skipped": skipped, "pending": 0}

    say("学习站点搜索", f"{len(todo)} 个站（下次搜别的书能直接用）")

    learned = failed = 0
    lock = threading.Lock()

    def _learn_one(host: str) -> bool:
        try:
            # 先用首页 —— 搜索框 / 搜索链接都在那儿。
            # ⚠ 必须 fast_mode：这里跟着的是"整个学站任务"的时钟，
            #   不是用户请求的时钟（见 _LEARN_FETCH_TIMEOUT 的注释）。
            page_url = f"https://{host}/"
            with fast_mode(retries=0, timeout=_LEARN_FETCH_TIMEOUT):
                try:
                    html, final = fetch_text(page_url, with_url=True)
                except Exception:  # noqa: BLE001
                    page_url = f"http://{host}/"      # 老站只有 http
                    html, final = fetch_text(page_url, with_url=True)
        except Exception as e:  # noqa: BLE001
            logger.debug("学 %s 时抓首页失败: %s", host, e)
            html, final = "", f"https://{host}/"

        # ⚠ 首页根本打不开（DNS 挂了 / 连不上）就不要往下爆破。
        #   实测 `www.52shuwu.top` 已经是 `getaddrinfo failed`（域名死了），
        #   但旧代码照样往下走：`guess_templates()` 给 6 个候选、发 6 个请求、
        #   全部连接失败，白等 7 秒，然后把原因记成「没找到可用的搜索接口」——
        #   于是排查时看到的是"这站没有搜索框"，而真相是"这站没了"。
        #   两种情况的处置完全不同（前者放弃学，后者该清库/换域名）。
        if not (html or "").strip():
            registry.note_search_fail(host, reason="首页打不开（DNS/连接失败）")
            logger.info("学 %s 失败：首页打不开（域名死了或连不上），不爆破", host)
            return False

        # 探测词：优先用这次搜的书名（一般能搜到），否则用**这个站上确实有**
        # 的一本书的书名，再不然才退回「小说」。
        # ⚠ 为什么不能只用「小说」：搜出来的书名里根本不含"小说"两个字，
        #   既不好判断相关性，也让控制实验（换成搜不到的词）失去意义。
        probe = ((keyword or "").strip() or registry.probe_title(host)
                 or "小说")
        # scheme 取**实际抓成功那一页**的 —— 老站只有 http，
        # 写死 https 会让「明明有现成 form」的站学不到（见 sitelearn._resolve_scheme）
        sch = ""
        try:
            sch = urlparse(final or page_url).scheme.lower()
        except Exception:  # noqa: BLE001
            sch = ""
        try:
            with fast_mode(retries=0, timeout=8.0):
                got = sitelearn.learn_site(
                    host, page_url=(final or page_url), html=html,
                    probe_keyword=probe, allow_guess=True, budget=_LEARN_GUESS_BUDGET,
                    scheme=sch,
                )
        except Exception as e:  # noqa: BLE001
            logger.debug("学 %s 失败: %s", host, e)
            got = {}

        if got.get("search_tpl"):
            # scheme 也顺手记一下（老站 http / 新站 https 不同）
            try:
                sch = sitelearn.detect_scheme(host)
            except Exception:  # noqa: BLE001
                sch = "https"
            # 返回 False 表示"这个站已经有模板了，我这次学到的不作数"——
            # 并发搜索时几个线程会同时爆破同一个站，这是正常情况不是错误。
            fresh = registry.note_search_tpl(
                host, got["search_tpl"], enc=got.get("search_enc", "utf-8"),
                via=got.get("search_via", ""),
                method=got.get("search_method", "get"),
                body=got.get("search_body"))
            registry.note_site(host, ok=True, search_scheme=sch)
            logger.info("学会站点搜索%s: %s → %s %s(%s)",
                        "" if fresh else "（已有，未覆盖）",
                        host, got["search_tpl"], got.get("search_method", "get"),
                        got.get("search_enc"))
            return True

        registry.note_search_fail(host, reason="没找到可用的搜索接口")
        return False

    pool = ThreadPoolExecutor(max_workers=min(_LEARN_WORKERS, len(todo)))
    futs = {pool.submit(_learn_one, h): h for h in todo}
    budget = _learn_budget(len(todo))
    # ⚠ 撞预算收手时，**没跑完的目标必须自己说出来**（下面统计 pending）。
    #   线上实测：12 个目标，接口只回 learned=0 / failed=5 ——
    #   另外 7 个既不算成功也不算失败，凭空消失。
    #   `as_completed(timeout=...)` 超时会**直接抛异常跳出 for**，
    #   剩下没拿到结果的 future 一个都不会被计数。于是：
    #     · 调用方以为"这批都学完了，只是没学会"（其实根本没跑完）
    #     · 日志里看不到"还欠着"，下次也不会补
    #   这和 `_merge_paged()` 撞上限必须标 `pending` 是同一类病：
    #   收手可以，但**不许沉默地收手**。
    finished = 0
    timed_out = False
    taken: set = set()
    try:
        for fut in as_completed(futs, timeout=budget):
            taken.add(fut)
            try:
                ok = bool(fut.result())
            except Exception:  # noqa: BLE001
                ok = False
            with lock:
                finished += 1
                if ok:
                    learned += 1
                else:
                    failed += 1
    except Exception:  # noqa: BLE001
        timed_out = True
        # 名字必须打出来：只报「还剩 7 个」等于没报 —— 复盘时不知道是哪 7 个，
        # 也就分不清"某些站天生学不会（该放弃）"和"预算不够（该加预算）"。
        # 这和 search.done 的「未回只给数字」是同一类病（见 2026-10-23 日报）。
        left_hosts = sorted(futs[f] for f in futs if f not in taken)
        logger.info("站点学习超预算，先收手（还剩 %d 个没学完：%s）",
                    len(todo) - finished, ", ".join(left_hosts) or "-")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    pending = len(todo) - finished
    if timed_out and pending:
        # 明确告诉调用方「还欠着」—— 这些站下次还会被 `learn_candidates()`
        # 挑出来重试（它们的 search_fail 没加，所以不会因为一次超预算被放弃）。
        say("站点学习未跑完", f"还剩 {pending} 个站没学，下次继续", False)

    if learned:
        say("自有来源扩大", f"新学会 {learned} 个站的搜索，下次直接用", True)
    return {"learned": learned, "failed": failed, "skipped": skipped,
            "pending": pending}


def reverify_sites(hosts: list[str], *, log: Optional[LogFn] = None,
                   budget: Optional[float] = None) -> dict:
    """复核旧版学习器学出来的搜索模板，**撤掉假的**。

    为什么需要这一趟：旧判据只问"这一页像不像结果页"，不问"结果是不是
    由关键词筛出来的"。线上实测 21 个已学模板里 **9 个是假的** ——
    站点根本不认那个参数，照常返回首页/分类导航（首页当然有一堆像章节
    的链接，于是全判成"搜到了"）。这批假模板已经写进库里，光把学习器
    改好**清不掉它们**：它们带着 `search_tpl` 蹲在那儿，每次搜索都被打
    一遍，还把"综合 N 站"这个数字撑大 —— 用户看到的来源广度是掺水的。

    复核方式：拿这个站上**确实有**的一本书的书名去搜，再拿绝对搜不到的
    书名搜一次，结果集一模一样 → 判假撤掉。
    """
    def say(title: str, detail: str = "", ok: bool = True) -> None:
        if not log:
            return
        try:
            log(title, detail, ok)
        except Exception:  # noqa: BLE001
            pass

    todo = [h for h in dict.fromkeys(h or "" for h in hosts) if h]
    if not todo:
        return {"checked": 0, "dropped": 0, "kept": 0, "canary_only": 0,
                "unjudged": 0, "throttled": 0, "missed_dropped": 0,
                "pending": 0}

    # 这一趟的总时限（见 `_REVERIFY_BUDGET_*` 的注释：原来一秒钟上限都没有）。
    # `budget` 显式传 0/负数 = 不限（测试里造"一定跑不完"的场景时用得上，
    # 但**默认必须有限**）。
    budget = _reverify_budget(len(todo)) if budget is None else float(budget)
    deadline = time.monotonic() + budget if budget > 0 else None

    checked = dropped = kept = canary_only = unjudged = 0
    throttled_n = missed_dropped = 0
    pending = 0
    for idx, host in enumerate(todo):
        # ⚠ 判据是「还有没有时间开始下一个站」，不是"这个站跑完了没"——
        #   已经在路上的站不强杀（强杀会留下半截状态），但绝不能再开新的。
        if deadline is not None and time.monotonic() >= deadline:
            pending = len(todo) - idx
            logger.info("模板复核超预算，先收手（还剩 %d 个没复核）", pending)
            break
        s = registry.known_site(host)
        tpl = (s.get("search_tpl") or "").strip()
        if not tpl:
            continue
        checked += 1
        # 探测词：先拿"这个站上确实有的一本书"，再补一个"几乎每站都有"的
        # 通用书名。两个词给两次抓假的机会 ——
        # ⚠ 只用站上那本书会**漏判**：这本书搜不到时没法判断模板真假，
        #   于是假的也留着。实测第一轮只撤掉 5 个（该撤 9 个），
        #   漏掉的 4 个正是"库里没有它的书名"或"书名搜不到"的站。
        probes: list[str] = []
        own = registry.probe_title(host)
        if own:
            probes.append(own)
        else:
            # 库里没这本书的书名 —— 只能用通用书名单向判假（判真不可靠，
            # 但假站两个关键词都给同一批结果，照样抓得住）。
            canary_only += 1
        if sitelearn.CANARY_KW not in probes:
            probes.append(sitelearn.CANARY_KW)

        scheme = (s.get("search_scheme") or "https").strip() or "https"
        enc = s.get("search_enc") or "utf-8"
        method = (s.get("search_method") or "get").lower()
        body = s.get("search_body")
        # ⚠ 判据用**三态**（fake / real / unknown），不是"判假/不判假"。
        #   单次采样会翻转：`www.zxs8.net` 上一轮因为限流吐静态页导致
        #   两次结果集不同 → 判"真"→ 盖章 → 再也不查；这一轮实测
        #   真书名 9 条 / 搜不到的书名 9 条、Jaccard **1.00**（铁假）。
        #   所以只有当**每一轮**都判假才撤，每一轮都判真才盖章，
        #   有分歧就是"没结论"——留在队列下次再查。
        #   `rounds=2`：一个站 2 个请求，只在夜里复核跑，换"不误撤、不漏撤"。
        #
        # ⚠⚠ **没结论时必须再试一遍**（2026-10-22 线上实测逼出来的）：
        #   实测那两个假可搜源（`www.whxss.com` / `www.xxsy.net`）——
        #   真实书名与"绝对搜不到的书名"结果集重合 **1.00**，铁假；
        #   在服务器上手动跑一遍判据，两个探测词都是 `fake`。
        #   可它们带着假模板活了一整天，每次搜索都要白打一遍。
        #   原因不是判据不对，而是**复核只在夜里跑一次**：那一次如果碰上
        #   站点限速/刚学完连打三下（学站 07:20:17 刚保存，复核 07:21 就来问）
        #   拿回 0 条，`if not n: continue` 就把这一轮当"没结论"——
        #   于是"明天再说"，而明天大概率又是同样的一次机会。
        #   一次瞬时失败 = 假站多活 24 小时、每次搜索都陪它等。
        #   所以：整轮没结论就退开一秒再问一遍，问到了就当场定案。
        fake = real = throttled = False
        wait = 0
        # ⚠ 一个站**最多睡一次**（2026-11-12 实测）：判据里有「两轮重试」和
        #   「两个探测词」，若每处都等 12 秒，一个站能吃掉 48 秒，
        #   6 个站就把 100 秒预算吃光 —— 后面的站一次都查不到。
        #   睡过一次就把额度清零，剩下的按 `throttled` 收尾。
        wait_budget = _REVERIFY_BUSY_WAIT
        for attempt in range(_REVERIFY_ATTEMPTS):
            for probe in probes:
                try:
                    with fast_mode(retries=0, timeout=10.0):
                        n, urls, state, wait = sitelearn._fetch_hits_state(
                            tpl, host, probe, enc=enc, scheme=scheme,
                            method=method, body=body)
                        # ⚠ 真实探测撞上限速页时**不能当成"这站搜不到"**（2026-11-12）：
                        #   原来 `if not n: continue` 会把它算成「真词 0 条」，
                        #   于是好站被记成"没结论"、反复排队。等一次再问。
                        if state == "busy" and wait and wait <= wait_budget:
                            time.sleep(min(wait + 0.5, wait_budget))
                            wait_budget = 0.0
                            n, urls, state, wait = sitelearn._fetch_hits_state(
                                tpl, host, probe, enc=enc, scheme=scheme,
                                method=method, body=body)
                        if state == "busy":
                            # 这个站今晚问不动了：换第二个探测词只会再撞同一次限速，
                            # 白白多花一个请求（实测 6 个 → 3 个）。
                            throttled = True
                            break
                        if not n:
                            continue
                        verdict = sitelearn.judge_by_control(
                            tpl, host, enc=enc, scheme=scheme, method=method,
                            body=body, urls=urls, hits=n, rounds=2,
                            busy_wait=wait_budget)
                        wait_budget = 0.0
                except Exception as e:  # noqa: BLE001
                    logger.info("复核 %s（探测词《%s》）出错，继续试下一个：%s",
                                host, probe, e)
                    continue
                if verdict == "throttled":
                    # 限速不是结论：既不算"没结论"（会把它推向撤模板），
                    # 也不盖章。记下来，下次再说 —— 但现在**会把话说清楚**。
                    # 同样直接收手：换探测词还是同一次限速。
                    throttled = True
                    break
                if verdict == "fake":
                    fake = True
                    break
                if verdict == "real":
                    real = True
                    break
            if fake or real or throttled:
                break
            # 还有下一轮机会才等：最后一轮等完也没用。
            if attempt + 1 < _REVERIFY_ATTEMPTS:
                time.sleep(_REVERIFY_RETRY_WAIT)
        if fake:
            if registry.clear_search_tpl(host, why="复核：模板不认关键词（假搜索）"):
                dropped += 1
                logger.info("撤掉假搜索模板：%s %s", host, tpl)
            continue
        if real:
            # 每一轮都有结论、且都判真 → 盖上新版本号，下次不再复核
            registry.note_site(host, ok=True, search_ver=registry.LEARN_VER)
            registry.clear_reverify_miss(host)
            kept += 1
            continue
        if throttled:
            # ⚠ 单独一档，不记 miss：这是我们连发两个请求撞了站点的间隔限制，
            #   不是"这个模板判不了"。把它算成没结论会用**我们自己的速度**
            #   把一个可能很正常的站推向"撤模板"。
            # ⚠ 不在这里报秒数：限速可能来自控制实验内部，那个秒数在这一层
            #   取不到，写 `wait or 0` 会打出「要求 0s 间隔」这种假话。
            #   秒数就写在上一行 `sitelearn` 的 `站点要求搜索间隔 Ns` 里。
            throttled_n += 1
            logger.info("复核 %s 撞上站点限速（秒数见上一行），本轮不做结论", host)
            continue
        # ⚠ **没有结论时不许盖"已核实"的章**。探测词搜不到东西、或者两轮
        #   结论打架，都说明这次没法判断真假 —— 盖上章它就永远不再被查了。
        #   实测代价：`www.xxsy.net` 上一轮就是这么被盖了章（当时只有站上
        #   那本书可探、而它搜不到），于是它带着"永远返回同一批书"的假模板
        #   活到了下一轮，再也不会被检查。不盖章的代价只是每晚多查两次。
        # ⚠ 但"每晚多查两次"必须**有终点**（2026-11-12）：连中 `_REVERIFY_MISS_MAX`
        #   夜就撤模板并记进站级判死账 —— 否则没有结论的站会在队列里待一辈子。
        miss = registry.note_reverify_miss(host)
        if miss >= _REVERIFY_MISS_MAX:
            if registry.clear_search_tpl(
                    host, why="复核：连续 %d 夜拿不到结论" % miss):
                dropped += 1
                missed_dropped += 1
                logger.info("撤掉复核不出结论的模板：%s %s —— 连续 %d 夜、"
                            "%d 个探测词都判不了真假（已记进判死账，"
                            "%d 天内不再为它花学站预算）",
                            host, tpl, miss, len(probes),
                            registry.TPL_DEAD_COOLDOWN // 86400)
            continue
        unjudged += 1
        logger.info("复核 %s 没拿到结论（%d 个探测词都搜不到、或两轮结论不一致），"
                    "下次再查（连续第 %d/%d 夜）",
                    host, len(probes), miss, _REVERIFY_MISS_MAX)
    if dropped:
        say("撤掉假的可搜源", f"{dropped} 个站其实没在按关键词搜，已撤掉", False)
    if pending:
        # ⚠ 跟学站那段一样：撞预算收手时**必须说出来**，否则调用方以为
        #   "这批都复核完了，只是没结论" —— 实际还欠着一批。
        say("模板复核未跑完", f"还剩 {pending} 个站没复核，下次继续", False)
    logger.info("模板复核完成：查了 %d（其中 %d 个只能靠通用书名），撤掉 %d"
                "（其中反复没结论 %d），留下 %d，没结论 %d，限速 %d%s",
                checked, canary_only, dropped, missed_dropped, kept, unjudged,
                throttled_n, f"，没跑完 {pending}" if pending else "")
    return {"checked": checked, "dropped": dropped, "kept": kept,
            "canary_only": canary_only, "unjudged": unjudged,
            "throttled": throttled_n, "missed_dropped": missed_dropped,
            "pending": pending}


def discover(
    keyword: str,
    *,
    log: Optional[LogFn] = None,
    limit: int = 12,
    budget: float = DISCOVER_BUDGET,
    learn_async: bool = True,
) -> list[BookResult]:
    """搜书名 → 找书页 → 核实 → 记进来源库。

    ⚠ `learn_async=True`（默认）：结果好了就立刻返回，「学站」丢后台。
      这不是优化，是**正确性** —— 见 `_learn_later()` 的注释。
    """
    def say(title: str, detail: str = "", ok: bool = True) -> None:
        if not log:
            return
        try:
            log(title, detail, ok)
        except Exception:  # noqa: BLE001
            pass

    keyword = (keyword or "").strip()
    if not keyword:
        return []
    # 上一轮的账本先作废 —— 不清的话，「这轮没跑联网」会显示成
    # 「上一轮的 5 个候选」。宁可打 `-`，也不要给一个过期的数。
    clear_tally()

    say("联网搜索", f"本地没有《{keyword}》，出去找找")
    try:
        cands = websearch.find_book_pages(keyword, limit=limit, log=log)
    except Exception as e:  # noqa: BLE001
        say("联网搜索失败", str(e)[:60], False)
        return []

    # 同一个 URL 只核实一次
    seen: set[str] = set()
    uniq = []
    for c in cands:
        if c["url"] in seen:
            continue
        seen.add(c["url"])
        uniq.append(c)

    if not uniq:
        say("没搜到候选", "搜索引擎没有返回可用结果", False)
        return []

    say("核实候选站点", f"{len(uniq)} 个地址")

    # 候选是按引擎轮转取出来的，这里把「谁给了几条」记进账本 ——
    # 复盘时才能回答「百度到底是没返回，还是返回了被截掉」。
    engines: dict[str, int] = {}
    for c in uniq:
        k = c.get("engine") or "?"
        engines[k] = engines.get(k, 0) + 1

    tally: dict = {"cands": len(uniq), "hit": [], "fetch_fail": [],
                   "not_toc": [], "skipped_dead": [], "dup": [], "unchecked": 0,
                   "recheck": [], "engines": engines,
                   # 「谁拒绝了我们」—— 候选为空时 `引擎=` 那一格压根不打印，
                   # 不留这一项的话「0→0」与"网上没有这本书"同形（2026-11-24）。
                   "refused": websearch.last_refused()}
    # 复核名额：候选几乎全是我们自己判死的站时，放 1 个进来试
    # （必须在建线程表之前定，不能在线程里抢 —— 那取决于调度顺序，
    #  同一份输入两次跑出的账会不一样，判据也就没法写）。
    live_n = sum(1 for c in uniq if _host_usable(c["host"]))
    recheck = _pick_recheck(uniq, live_n, tally)
    results: list[BookResult] = []
    seen_url: set[str] = set()
    lock = threading.Lock()
    checked = 0        # 已经**核完**（不管成败）的候选数
    pool = ThreadPoolExecutor(max_workers=min(DISCOVER_WORKERS, len(uniq)))
    futs = {pool.submit(_verify, c, keyword, tally, force=(c is recheck)): c
            for c in uniq}
    try:
        for fut in as_completed(futs, timeout=budget):
            checked += 1
            try:
                r = fut.result()
            except Exception as e:  # noqa: BLE001
                # ⚠ 原来这里是 `logger.debug`（2026-11-21）。核实一个候选时
                #   抛出**意料之外**的异常（不是抓取失败，那在 `_verify` 里
                #   已经分类记账了），会被完全吞掉 —— 账本上只留下
                #   「候选=12 命中=0 不是目录=0」，读起来像"这些站都不行"，
                #   而事实是"我们自己的代码在这几个候选上崩了"。
                #   今天当场踩到一次：给 `_verify` 加关键字参数后，
                #   三参数的老桩/调用方全部 TypeError，而测试只看到 0。
                logger.info("核实异常 %s: %s（该候选按未命中计）",
                            host_of((futs.get(fut) or {}).get("url", "")), e)
                r = None
            if not r:
                continue
            with lock:
                # 两个候选重定向到同一页 → 只留一条
                if r.url in seen_url:
                    _bump(tally, "dup", host_of(r.url))
                    continue
                seen_url.add(r.url)
                results.append(r)
            say("发现可用来源", f"{r.title} · {r.chapter_count} 章 ({host_of(r.url)})")
    except Exception:  # noqa: BLE001
        # ⚠ 超预算这条日志**必须说清还欠多少**（2026-10-22 复盘）。
        #   原来只写「先用已有结果」，于是复盘时看不出这一轮是
        #   「12 个候选全部核完、只是都不可用」还是「还有 11 个压根没核」——
        #   前者该换搜索词，后者该加预算，处置完全相反。
        #   线上实例（2026-10-22 00:10 搜《阿兵的快乐生活》）：
        #   命中在 3.9s 就拿到了，这条日志出现在 16.7s，而它只说"超预算"，
        #   既看不出还剩几个，也看不出那 12.8 秒花在了谁身上。
        left = max(0, len(futs) - checked)
        tally["unchecked"] = left
        logger.info("联网核实超预算，先用已有结果（%d/%d 个候选核完、还剩 %d 个没核）",
                    checked, len(futs), left)
        say("核实超时", f"先把已经找到的给你（还剩 {left} 个候选没核）", True)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    # 这一轮的核实账本 —— **必须点名**，不能只写「核实 5 个、0 命中」。
    # 那正是 2026-10-30 之前的写法：5 个候选、日志里 2 条失败，3 个凭空消失。
    # ⚠ 2026-11-04 又栽在同一件事的第二层：这里 `[:6]` 截断了名字却不说，
    #   线上 `不是目录=11(a,b,c,d,e,f)` 看着"点名了"，其实 5 个名字凭空消失。
    #   截断不是问题，**沉默地截断**才是。
    def _nm(names: list[str]) -> str:
        if not names:
            return "-"
        head = ",".join(names[:6])
        return f"{head}(+{len(names) - 6})" if len(names) > 6 else head

    logger.info("联网核实账: 候选=%d 命中=%d 打开失败=%d(%s) 不是目录=%d(%s) "
                "已死站跳过=%d 复核=%d(%s) 重复=%d 未核=%d 被拒=%s",
                tally["cands"], len(results),
                len(tally["fetch_fail"]), _nm(tally["fetch_fail"]),
                len(tally["not_toc"]), _nm(tally["not_toc"]),
                len(tally["skipped_dead"]),
                len(tally["recheck"]), _nm(tally["recheck"]),
                len(tally["dup"]),
                tally["unchecked"],
                ",".join(tally.get("refused") or []) or "-")
    _tally_local.tally = tally

    if results:
        results.sort(key=lambda r: -r.score)
        say("来源库已更新", f"新收录 {len(results)} 条")
    else:
        say("没找到能用的", "搜到的站点都打不开或没有目录", False)

    # ---- L 源升级：后台/收尾地把「这次找到的站」学成「下次能直接搜的源」 ----
    # 放在最后：用户已经拿到结果了，学站内搜索是为**下一次**服务。
    # 同步做（而不是另起线程）是为了让日志里的「自有来源扩大」能在
    # 本次搜索的进度流里显示出来 —— 用户能直观看到「L 源又变大了」。
    if results:
        try:
            _learn_later([host_of(r.url) for r in results], keyword=keyword,
                         log=log, inline=not learn_async)
        except Exception as e:  # noqa: BLE001
            logger.info("站点学习启动失败（不影响本次结果）: %s", e)

    return results


# 后台「学站」线程：只为了能在测试里等它收尾。
_learn_threads: list[threading.Thread] = []
_learn_lock = threading.Lock()


def _learn_later(hosts: list[str], *, keyword: str, log: Optional[LogFn],
                 inline: bool) -> None:
    """学站内搜索模板 —— **默认放后台，绝不挡在结果前面**。

    ⚠ 为什么必须后台（2026-10-14 线上实测踩到，用户报「这本书找不到」）：
      学站是 `learn_sites()` 干的，预算按批量算
      （`_learn_budget()`：每站 8 秒、上限 120 秒；早先是个固定 14 秒，
      12 个目标只能跑完 3~4 个，剩下的静默消失）。
      原先它**同步**写在 `discover()` 的结尾，于是实测时间线变成：

          0.3s  Bing 搜到结果        1.5s  百度搜到结果
          3.2s  ✓ 发现可用来源（结果其实**已经好了**）
          3.2s  开始学站 …
         17.2s  ← 函数才 return

      而搜索的墙钟硬上限是 `engine.SEARCH_HARD_DEADLINE = 20s`。
      留给「联网发现」的余量只剩 **不到 3 秒** —— 只要联网稍慢一点，
      整轮就被收手，用户看到的是「没找到」。
      真实事故：搜《我们猫猫不能听这些》，本地 7 个源零覆盖，
      联网**其实已经找到**（实测命中 zxs8.net），却因为这一等被砍成 0 结果。

      学站是**为下一次**服务的（把这次发现的站学成"下次能直接搜的源"），
      跟本次结果毫无关系，没有任何理由挡在结果交付前面。

    `inline=True` 只为测试保留（用来反证"同步版确实会阻塞"）。
    """
    def run() -> None:
        try:
            learn_sites(hosts, keyword=keyword, log=log)
        except Exception as e:  # noqa: BLE001
            logger.info("站点学习失败（不影响本次结果）: %s", e)

    if inline:
        run()
        return

    t = threading.Thread(target=run, name="learn-sites", daemon=True)
    with _learn_lock:
        _learn_threads[:] = [x for x in _learn_threads if x.is_alive()]
        _learn_threads.append(t)
    t.start()


def wait_learn(timeout: float = 30.0) -> None:
    """等后台学站线程收尾（**只给测试用**，产品路径不需要等）。"""
    with _learn_lock:
        threads = list(_learn_threads)
    for t in threads:
        t.join(timeout)


def health_check(*, log: Optional[LogFn] = None, limit: int = 0) -> dict:
    """定期筛选：把来源库里记的书重开一遍，活着的续命、死掉的记一笔。

    只查「目录页还能不能打开、章数还对不对」，不抓正文 ——
    健康检查要便宜，能跑得起才有意义。
    """
    items = list(registry.books().items())
    if limit:
        items = items[:limit]
    if not items:
        return {"checked": 0, "ok": 0, "dead": 0, "removed": 0}

    ok = dead = 0
    pool = ThreadPoolExecutor(max_workers=min(DISCOVER_WORKERS, len(items)))
    futs = {pool.submit(_check_book, url, meta): url for url, meta in items}
    try:
        for fut in as_completed(futs, timeout=max(30.0, len(items) * 3.0)):
            try:
                good = fut.result()
            except Exception:  # noqa: BLE001
                good = False
            if good:
                ok += 1
            else:
                dead += 1
    except Exception:  # noqa: BLE001
        logger.info("来源库健康检查超时")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    removed = {"sites_removed": 0, "books_removed": 0}
    gone: list[str] = []
    if dead:
        _before_sites = set(registry.sites())
        removed = registry.prune(only_dead=True)
        gone = sorted(_before_sites - set(registry.sites()))
    # ⚠ 一次体检会**改全局状态**（删书、删站），它必须自己说清楚删了谁
    #   （2026-11-11 复盘）。原来这里只有一句 `say()` 推给客户端，
    #   落盘日志里零字段 —— 复盘时看到「某个站每晚都被学一遍、却不在库里」，
    #   无法判断它是"从没写进去"还是"被体检删掉了"，只能靠猜。
    #   这和 10-30「源池 22→15 无字段」是同一类病：**凡一次操作会改
    #   全体状态，就要在日志里留下改了什么**（取不到就写 `?`，不补 0）。
    #   站名单取「prune 前后的差集」而不是 `sites_removed` 计数 ——
    #   计数只说几个，说不了是谁；而这份库里"是谁"才是复盘要的。
    logger.info("来源库体检：查 %d 本，存活 %d / 失效 %d，清理 %d 本 / %d 站%s",
                len(items), ok, dead,
                int(removed.get("books_removed") or 0), len(gone),
                ("（" + ", ".join(gone[:20]) + ("…" if len(gone) > 20 else "") + "）")
                if gone else "")
    if log:
        try:
            log("来源库体检完成",
                f"存活 {ok} · 失效 {dead} · 清理 {removed['books_removed']} 本 / "
                f"{removed['sites_removed']} 站", True)
        except Exception:  # noqa: BLE001
            pass
    return {"checked": len(items), "ok": ok, "dead": dead, **removed}


def _check_book(url: str, meta: dict) -> bool:
    """体检一本书（被 `sweep` 定期调用）。

    这里就是「定期排查坏源」的执行体：一条条重开历史书目，
    连不上的把站也一并记一笔失败。**为什么失败原因要分类**：
    sweep 的结论会直接影响哪些站被降级，而"站挂了"和
    "这本书的 URL 过期了（站还在，是书被删/改了路径）"是两件事 ——
    只有前者该算站的账。
    """
    host = meta.get("host") or host_of(url)
    try:
        with fast_mode(retries=0, timeout=12.0):
            data = page_of(url, force=True)
    except Exception as e:  # noqa: BLE001
        # 网络层失败：站可能真的挂了 → 记站的账。
        # 但**读超时**是我们给的时间不够（sweep 只给 12 秒），单独记 slow；
        # **本地限流冷却**更不该记 —— `fetch_text` 一个请求都没发。
        # ⚠ 书和站要一起跳过：只跳站不跳书，这本书会被 health_check 当坏书删掉。
        if not registry.note_fetch_fail(host, e):
            return False
        registry.note_book(url, host=host, ok=False)
        return False

    toc = data.get("toc") or []
    if data.get("kind") != "toc" or len(toc) < 3:
        # 打开了但不像章节目录：多半是**这本书**的地址过期了，
        # 不是站不行 → 只记书的账，站最多记 shape（不计入"站点挂了"）
        registry.note_book(url, host=host, ok=False)
        registry.note_site(host, ok=False, why=registry.FAIL_SHAPE)
        return False

    registry.note_book(url, title=data.get("title") or meta.get("title", ""),
                       author=data.get("author") or meta.get("author", ""),
                       host=host, chapters=len(toc), ok=True,
                       # 这次**真的抓过目录**了 → 有资格下"全 / 不全"的结论。
                       # 交的是本次结论（没有 note 就是空串 → 清掉旧警告），
                       # 所以目录后来补全时那句警告会自己消失。
                       note=str(data.get("chapter_note") or ""))
    registry.note_site(host, ok=True)
    return True
