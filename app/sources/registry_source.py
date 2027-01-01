"""来源库站内搜索：把「学到的站」变成**常规来源**，参与每轮搜索。

它和 `sources/web.py` 的分工
-----------------------------
两个都建立在来源库（`cache/registry.json`）上，但姿势相反：

    · `web.DiscoveredSource`  —— **先搜，才有站**。每次都得出去走一趟
      搜索引擎，慢（一轮 10 秒起），而且是 `lazy`，只在本地全灭时才唤起。
    · `RegistrySource`（本文件）—— **先有站，直接搜**。库里的站已经学过
      站内搜索模板，拿关键词拼个 URL 就能问它，快（每个站 1~2 秒），
      参与常规扇出。

于是搜书变成两段路：

    第一本《XX》  →  本地 7 个预置源都没有 → 联网发现 → 找到 A/B/C 站
                     → **顺手学下 A/B/C 的搜索模板** → 存进 L 源
    第二本《YY》  →  本地预置源没有 → **RegistrySource 直接拿《YY》去问 A/B/C**
                     （不用再走搜索引擎！）
                     → 命中就秒出；没命中才走联网发现兜底

这就是用户要的「我们搜的越多，能搜的源就越多，下一次先在我们自己的源里找」。

为什么阈值调高（它比预置源更慢一点）
------------------------------------
预置源是写死适配器的（一次请求就能拿结果列表）；RegistrySource 是
「拼 URL → 抓 HTML → 通用启发式抽链接」，比预置源贵一些。
但它比联网发现**便宜一个数量级**，所以排位放在预置源之后、
`web` 之前（priority 60）。

并发与预算
----------
库里可能有几十个站，全打一遍就是几十个请求。所以：
  · 只能搜**健康且学过模板**的（`registry.searchable_sites()`）
  · 单次搜索里限制并发数（`SEARCH_WORKERS`）和总预算（`SEARCH_BUDGET`）
  · 同域请求本来就被 `utils` 的限速器串行化，不会打爆任何一个站
"""
from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional
from urllib.parse import urljoin, urlparse

from .. import registry, sitelearn, webfetch
from ..errors import LocalCooldown
from ..models import Book, BookResult, Chapter
# 「这一条结果是不是在说这本书」只有 `normalize` 认得全（繁转简/去标点/
# 剥 SEO 尾巴）。用裸 `in` 比对会把「三體」「《三体》（全集）」判成不匹配。
from ..relevance import kw_terms, normalize as _norm
from ..utils import (deadline_passed, fast_mode, fetch_text, host_of,
                     mark_search_blocked, normalize_title,
                     search_cooldown_left)
from .base import Source, tidy_content

logger = logging.getLogger("novel.registry_source")

# 单次搜索最多同时问几个站。
#
# ⚠ 这个数字原来写 6，和「总预算 7 秒」是**结构性矛盾**（2026-10-21 线上实测）：
#   14 个可搜站 / 6 并发 = 要跑 3 轮；而单站超时给的是 8 秒 ——
#   单站超时比总预算还长，等于「只要有一个站慢到 8 秒，整批必然超预算」。
#   线上日志 15 次 `自有来源搜索超预算，先用已有结果`，全部是这句，
#   而那 15 次一条结果都没拿到（命中日志只在有结果时才打）。
#   后果直接对应「热门书也搜不到」：真能搜的站被排在慢站后面，永远轮不到。
#   所以并发要能**一次性覆盖全部可搜站**（上限 24，防将来库变很大时打爆）。
SEARCH_WORKERS = 24
# 单次搜索的总预算（秒）。超了就先把已经拿到的给你 ——
# 它排位在预置源之后，用户很可能在第 1 秒就看到别的站的结果了，
# 这里不该让人干等。
#
# ⚠ 2026-11-09：原来是 7.0，比引擎的软截止 `SEARCH_SOFT_DEADLINE`(6.0) 还长，
#   比「已答 2 个源 + 确切命中 + 宽限 3.5s」的提前收手点更是长出两倍。
#   后果是结构性的：**只要别的源先出了结果，这个源必然在半路被扔掉**，
#   它内部预算永远用不满，抓回来的 30 来个站的结果也一起作废。
#   线上实证（11-06 的 17 次搜索）：`未回=...(registry)` 出现 **12 次**；
#   同一天真机复现，`搜索收手 4.5s` 一行写着「放弃 4 个还没回来的慢源
#   （registry, ...）」，而单独调 `RegistrySource().search("顾漫")`
#   3.5~5 秒能拿 8 条（含《骄阳似我》《微微一笑很倾城》，带作者）。
#   所以：预算必须 **小于软截止**，并把这个数**声明出去**（`budget_s`），
#   让引擎的「够用了」为它让路 —— 否则声明再小也只是"少抓几个站"。
SEARCH_BUDGET = 5.0
# 单站超时（秒）。**必须明显小于总预算** —— 否则一个慢站就能把整批拖到超预算，
# 前面那些已经答完的站的结果也会跟着"看起来没拿到"。3.5s 对一个搜索页 GET 足够。
SEARCH_SITE_TIMEOUT = 3.5
# 一个站最多回多少条候选（防止「搜一个常见词，某个站把整站都吐回来」）
PER_SITE = 6
# 总候选上限
TOTAL_LIMIT = 40

# ---- 「这个模板认不认关键词」的控制实验（2026-11-18）--------------------
# 用一个**肯定没有任何一本书叫这个名字**的词再问一次：
#   · 真站（tadu / 384g 实测）回 0 条书链接 —— 它按关键词过滤；
#   · 假模板（ldxs1 实测）回 62 条，跟真词的 65 条没区别 —— 它把 `?q=` 当空气。
# 只在 `raw > 0 且零命中` 这个**两义**分支里问，而且只问从来没搜出过书的站
# （`registry.needs_keyword_control`），所以每轮搜索至多几个额外请求，
# 且判中三次模板就作废 —— 成本自终止。
_CONTROL_KW = "zzqqxxbukCunZaiDeShu"
# 比真词短：它只是对照组，别让"控制词太怪"本身触发一套不同的模板逻辑。
_CONTROL_TIMEOUT = 3.0

# 候选条目的标题看起来「太不干净」就丢：纯导航、太短、太长
_BAD_TITLE = re.compile(
    r"^(首页|登录|注册|书架|排行|全部小说|小说大全|搜索|下一页|上一页|"
    r"章节列表|目录|作品相关|查看更多|更多|home|login|register)$",
    re.I,
)


def _order_sites(items) -> list:
    """扇出顺序：按「有效成功次数」降序，同分按 host 稳定排。

    「有效」= `ok` 减去被限速的次数（`registry.busy_count`）。
    为什么扣（2026-11-29）：`www.axxsw.net` 凭历史 `ok=60` 一直排在最前面，
    但它每轮只回一张 59 字节的限速页（`fail_shape` 涨到 348）——
    那些轮次它一条都没给，而且错在我们（30 秒内问了两次）。
    扣到 0 为止，**不排除**任何站：预算够照样轮得到，只是不再优先。
    """
    return sorted(
        items,
        key=lambda kv: (-max(0, int(kv[1].get("ok", 0))
                             - registry.busy_count(kv[1])), kv[0]),
    )


class _SiteTally:
    """一次「自有来源」搜索里，内部每个站各自落到了哪一格（2026-12-09）。

    为什么需要（今天的证据，都是本机当场量的）
    ------------------------------------------
    自有来源背后是**一整池站**（今天 8 个可搜源），可上层的 `search.done`
    只把它记成**一行**：`答=5/7`。于是两件完全不同的事在账本上同形：

        · 8 个站问了 7 个，其中 5 个答了「没这本书」；
        · 8 个站里有 4 个被**我们自己的**限流冷却挡住（一个请求都没发），
          实际只问了 4 个。

    后者是今天 60 次搜索里的常态：`被本地限流冷却挡住` 98 次、
    `回了限速页` 96 次 —— 而**没有任何一行**说"这一轮问了几个、答了几个"。
    原来那两行（`拿关键词去 N 个站里搜` / `自有来源命中 N 条`）走的是
    `self.log()`：那是**前端进度通道**（NDJSON 事件），app.log 里
    `grep 拿关键词去` 在 12-07/12-08/今天三天共 150+ 次搜索里 **0 行**。
    复盘读的是 app.log —— 账写进了没人复盘的那条通道。

    这是 12-02「定时刷新的账写在 stdout」的第二个通道形态，母题同一个：
    **账要写进复盘真的会读的那本日志**。

    所以这里不新加字段、不加接口，只把"这一轮问了谁/谁没开口"汇成
    **一行 logger.info**（带关键词，否则 14 本书的账长得一模一样 —— 12-07
    的教训），并把一个真实的行为改正绑在它上面：**一个站都没问成的时候，
    不许记成「答了」。**
    """

    __slots__ = ("asked", "probation", "parked", "completed", "yielded",
                 "blocked", "throttled", "failed", "_lock")

    def __init__(self, asked: int = 0, probation: int = 0,
                 parked: int = 0) -> None:
        self.asked = max(0, int(asked))
        self.probation = max(0, int(probation))
        self.parked = max(0, int(parked))
        self.completed = 0    # 交卷的站数（含"没这本书"，也含被我们自己挡掉的）
        self.yielded = 0      # 其中真的交回候选的站数
        self.blocked: list[str] = []     # 我们自己限流冷却挡住（一个请求都没发）
        self.throttled: list[str] = []   # 回了限速页（我们打太快）
        self.failed: list[str] = []      # 抓取就失败（403/连不上/DNS）
        self._lock = threading.Lock()

    @property
    def answered(self) -> int:
        """真正**问到并拿到回复**的站数 —— 要扣掉被我们自己冷却挡住的。

        ⚠ 这条是 2026-12-09 上线冒烟时当场发现的：第一版直接数"future 交卷了"，
          于是线上打出一行自相矛盾的账 ——
              `问=8 答=8 自限=2(www.axxsw.net,www.shenyeshu.org)`
          「2 个站根本没发请求」和「8 个站都答了」同时写在同一行里。
          自相矛盾的一行就是漏门的指纹（11-25 的教训）：它说明"答"这个字
          数的不是"问了"，而是"函数返回了"。被冷却挡住的站也是立刻 return []，
          于是和我们自己问完、站确实没这本书**长得一模一样**。
        """
        return max(0, self.completed - len(set(self.blocked)))

    def note(self, kind: str, host: str) -> None:
        with self._lock:
            if kind == "blocked":
                self.blocked.append(host)
            elif kind == "throttled":
                self.throttled.append(host)
            elif kind == "failed":
                self.failed.append(host)

    @staticmethod
    def pack(names: list[str]) -> str:
        """`0` / `2(a.com,b.com)` —— 零不补名字，非零必须点名。"""
        uniq = list(dict.fromkeys(n for n in names if n))
        if not uniq:
            return "0"
        return f"{len(uniq)}({','.join(uniq)})"

    def line(self, keyword: str, hits: int, seconds: float) -> str:
        return (
            f"自有来源账 关键词={keyword} 问={self.asked} "
            f"试用={self.probation} 停用={self.parked} "
            f"答={self.answered} 有产={self.yielded} "
            f"自限={self.pack(self.blocked)} 限速={self.pack(self.throttled)} "
            f"挂={self.pack(self.failed)} 命中={hits}条 "
            f"用时={seconds:.1f}s"
        )

    def all_blocked(self) -> bool:
        """这一轮**一个请求都没发出去**（全被我们自己的冷却挡着）。

        ⚠ 只数 blocked，不数 throttled/failed：后两者是真发了请求、
          站回了话（限速页 / 403），那是"问过、它没给"，属于「答」的范畴。
        """
        return bool(self.asked) and len(set(self.blocked)) >= self.asked


class RegistrySource(Source):
    """来源库里的「可搜站」—— 参与常规扇出的自有源。"""

    name = "registry"
    display = "自有来源"
    kind = "discovered"
    engine = "learned-search"
    # 60：排在所有预置源之后、联网发现（90）之前。
    priority = 60
    homepage = ""
    has_search = True
    # 不 lazy —— 它要参与常规扇出，这是这次升级的**核心目的**。
    lazy = False
    # 它内部要把「库里所有可搜站」扇出完才交卷，3~5 秒是常态。
    # 声明出去，引擎才会为它让路（见 `Source.budget_s` 的注释）。
    budget_s = SEARCH_BUDGET
    PROBE_BASE = 4
    FAIL_FAST = 5

    # 单个站点的「实测平均耗时」，用来决定单次能给几个站并发。
    _speed_ms: float = 0.0

    # ------------------------------------------------------------------
    # 搜索
    # ------------------------------------------------------------------
    def search(self, keyword: str) -> list[BookResult]:
        keyword = (keyword or "").strip()
        if not keyword:
            return []

        sites = registry.searchable_sites()
        # 试用通道（2026-11-17）：越过健康死亡线的站会同时被 `searchable_sites()`
        # 和 `discovery._verify` 排除，**永远拿不到下一次成功**去记 `ok` ——
        # 计数冻结在 `down == 2*ok+1`（库里 4/4 个模板站都停在这个值上）。
        # 每次带极少量出来试，一次成功就够复活（见 `registry.probation_sites`）。
        prob = registry.probation_sites()
        try:
            parked_n = len(registry.parked_sites())
        except Exception:  # noqa: BLE001
            parked_n = 0
        if not sites and not prob:
            # ⚠ 不许沉默地收手（12-09）：库里一个能问的站都没有，也要留一行。
            #   否则「问=0」和「压根没跑」在 app.log 里同形（12-03 的母题）。
            logger.info(
                "自有来源账 关键词=%s 问=0 试用=0 停用=%d 答=0 有产=0 "
                "自限=0 限速=0 挂=0 命中=0条 用时=0.0s 说明=库里没有可搜站",
                keyword, parked_n)
            if parked_n:
                # 站是我们自己停用的（`search_bad` 攒满）→ 这不是"站里没这本书"，
                # 是"我们选择不问"。让上层记 `自限=`，别记成「答了」。
                raise LocalCooldown(
                    0.0, why=f"自有来源 {parked_n} 个站全被停用"
                             f"（search_bad 攒满），没有可扇出的站")
            return []

        # 按「这个站历史上成功过几次」排，老大难的站放后面 ——
        # 预算不够时可以少打几个。扣掉被限速的轮次（见 `_order_sites`）。
        ordered = _order_sites(sites.items())
        # 试用站一律排在正常站**之后**：它们是待证的假设，不许挤掉已确认的资产。
        if prob:
            ordered += sorted(
                prob.items(),
                key=lambda kv: (-int(kv[1].get("ok", 0)), kv[0]),
            )

        results: list[BookResult] = []
        seen: set[tuple[str, str]] = set()
        lock = threading.Lock()

        if self.log:
            try:
                extra = (f"（其中试用 {len(prob)} 个：{', '.join(sorted(prob))}）"
                         if prob else "")
                self.log("自有来源",
                         f"拿关键词去 {len(ordered)} 个已学会的站里搜{extra}", True)
            except Exception:  # noqa: BLE001
                pass

        t0 = time.time()
        tally = _SiteTally(asked=len(ordered), probation=len(prob),
                           parked=parked_n)
        pool = ThreadPoolExecutor(max_workers=min(SEARCH_WORKERS, len(ordered)))
        futs = {pool.submit(self._search_one, host, meta, keyword,
                            tally=tally): host
                for host, meta in ordered}
        done = 0        # 已经"答完"的站数（不是命中条数）——
        # ⚠ 超预算那条日志原先只写"先用已有结果"，完全看不出卡在哪：
        #   是 3 个站答完就超了（预算太小），还是 13 个答完只剩 1 个慢（正常）。
        #   线上 15 次这条日志就是这么白写的，排障时一句信息都没有。
        fails = 0       # 抓取就失败了的站数（网络层），用来判"整批是不是全挂了"
        taken: set = set()
        try:
            for fut in as_completed(futs, timeout=SEARCH_BUDGET):
                taken.add(fut)
                done += 1
                try:
                    got = fut.result()
                except Exception as e:  # noqa: BLE001
                    fails += 1
                    tally.note("failed", futs.get(fut) or "?")
                    logger.debug("自有来源单站搜索异常: %s", e)
                    got = []
                else:
                    tally.completed += 1
                    if got:
                        tally.yielded += 1
                for r in got or []:
                    key = (normalize_title(r.title), r.url)
                    with lock:
                        if key in seen:
                            continue
                        seen.add(key)
                        results.append(r)
                        if len(results) >= TOTAL_LIMIT:
                            break
                if len(results) >= TOTAL_LIMIT:
                    break
        except Exception:  # noqa: BLE001
            # 同上：没答完的站要留名字。只有个数的话，"是预算太小还是某站
            # 永远慢"判不出来 —— 而前者该加预算、后者该把这个站降权。
            left_hosts = sorted(futs[f] for f in futs if f not in taken)
            logger.info("自有来源搜索超预算（%d/%d 个站已答完、%.1fs），先用已有结果 %d 条；"
                        "没答完的是 %s",
                        done, len(ordered), time.time() - t0, len(results),
                        ", ".join(left_hosts) or "-")
            # ⚠ 「没答完」不能只写在日志里（2026-12-08）。这句话从 10-30 就在打，
            #   一天 15 次，被点名的站一次处置都没有 —— 12-04「384g 被报了 2869
            #   分钟、每 30 分钟仍白打 5 次」的同一个病，换了一本账而已。
            #   单站上限 3.5s、总预算 5.0s，到点还没回来的站**在允许的时间里
            #   开不了口**是事实，就该记在「最近连续失败」上（同风暴只算一次）。
            for h in left_hosts:
                if h == "-":
                    continue
                registry.note_search_bad(
                    h, why=f"预算内没答完({SEARCH_BUDGET:.0f}s)")
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        # ⚠ 这行是**复盘唯一能读到"这一轮问了几个站"的地方**（2026-12-09）。
        #   写 `logger.info` 而不是 `self.log`：后者是前端进度通道，
        #   app.log 里一行都没有（三天 150+ 次搜索实测 0 行，见 `_SiteTally`）。
        #   必须带关键词 —— 否则 14 本书的账长得一模一样，归不了属（12-07）。
        elapsed = time.time() - t0
        logger.info("%s", tally.line(keyword, len(results), elapsed))
        if tally.all_blocked() and not results:
            # 「一个请求都没发出去」不许记成「答了、没这本书」（2026-12-09）。
            # 上层 `search.done` 的 `答=` 是"源答话了"的意思，而这里连问都没问；
            # 报成 `自限=`（带名字）才是真话，用户/复盘才不会得出
            # 「我们问了 8 个站都没有这本书」这种结论。
            raise LocalCooldown(
                0.0, why=f"自有来源 {tally.asked} 个站全被本地冷却挡住，"
                         f"一个请求都没发（{','.join(sorted(set(tally.blocked)))}）")

        if results and self.log:
            try:
                self.log("自有来源命中", f"{len(results)} 条（{time.time() - t0:.1f}s）", True)
            except Exception:  # noqa: BLE001
                pass
        # 「整批全挂」才上抛给熔断器：一个站抓不到只是它自己的事，
        # 但 8 个站一个都没连上，就是这条链路（DNS/出口/被封）出了问题 ——
        # 得让引擎知道，否则它会以为"自有来源只是没这本书"，永远不熔断。
        if not results and fails >= len(ordered):
            self.note_error(f"自有来源 {fails} 个站全部抓取失败")
        return results

    # ------------------------------------------------------------------
    def _search_one(self, host: str, meta: dict, keyword: str,
                    tally: Optional["_SiteTally"] = None) -> list[BookResult]:
        """拿一个站搜一次，抽列表页里的书链接。

        `tally` 是这一轮的内部账（见 `_SiteTally`），关键字参数带默认值 ——
        它只是旁观者，**任何分支都不许因为记账而改变返回值**。
        """
        tpl = (meta.get("search_tpl") or "").strip()
        if not tpl:
            return []
        enc = (meta.get("search_enc") or "utf-8").strip()
        scheme = (meta.get("search_scheme") or "https").strip()
        method = (meta.get("search_method") or "get").strip().lower()
        body_tpl = meta.get("search_body") or None

        t_start = time.time()
        try:
            # 站方说「隔 N 秒**再搜**」管的是搜索接口；这 11~31 秒里书页/章节页
            # 仍然能开（2026-12-30 实测 bqg5555 书页 3/3 200/41KB），所以只跳过
            # 搜索、不动整站冷却。冷却期还来问搜索 = 白发一枪还撞同一张限速页。
            _cd_left = search_cooldown_left(host)
            if _cd_left > 0:
                raise LocalCooldown(_cd_left, host)
            with fast_mode(retries=0, timeout=SEARCH_SITE_TIMEOUT):
                if method == "post":
                    # POST 搜索：URL 不带关键词，关键词在请求体里
                    url = sitelearn.build_url(tpl, host, "", enc=enc, scheme=scheme)
                    data = {k: str(v).replace("{kw}", keyword)
                            for k, v in (body_tpl or {"s": "{kw}"}).items()}
                    html, final = fetch_text(url, with_url=True, data=data)
                else:
                    url = sitelearn.build_url(tpl, host, keyword, enc=enc, scheme=scheme)
                    html, final = fetch_text(url, with_url=True)
        except Exception as e:  # noqa: BLE001
            logger.debug("自有来源抓取失败 %s: %s", host, e)
            # ⚠ 超时 ≠ 站点挂了。单站只给 `SEARCH_SITE_TIMEOUT` 秒，慢站必然
            #   超时；记成 FAIL_DOWN 会让 `is_healthy` 的
            #   `down >= 3 and down > ok*2` 把"只是慢"的站判死（线上 350.ooo
            #   当时差一次超时就越线）。
            # ⚠ **本地限流冷却**（`fetch_text` 一个请求都没发）更不算故障：
            #   这条路径原来手写 `classify_fetch_error(e)=="slow"`，把我们的
            #   保护记成了站挂了，还顺手 `note_search_result` + `note_error`
            #   —— 等于用"我们自己不打"去喂熔断器、去作废模板。
            #   判据收在 `registry.site_fault_why()` 一处（2026-11-17）。
            why = registry.site_fault_why(e)
            if why is None:
                logger.info("自有来源 %s 本轮被本地限流冷却挡住（不发请求、不记账）",
                            host)
                if tally is not None:
                    tally.note("blocked", host)
                return []
            registry.note_site(host, ok=False, why=why)
            # 除了一次性的站账，还要记「站内搜索答不出来」这本**最近的**账
            # （2026-12-08）。站账判的是终身比值，历史成功多的站永远判不死：
            # `www.384g.com` ok=1515 / fail_down=804，搜索页却三次全 403。
            # 这本账攒够 `SEARCH_BAD_MAX` 次（每次至少隔 5 分钟）就把它从
            # 每轮扇出里停用，改走试用通道 —— 否则每轮搜索都要先等满 5 秒，
            # 而它一条候选都没交回来（当天 17 次搜索里 15 次写着它的名字）。
            registry.note_search_bad(
                host, why=f"抓取失败({why}:{type(e).__name__})")
            # ⚠ 「抓取就打不开」和「打开发现存的不是搜索页」是同一件事的两种表现，
            #   要汇到同一条生命线上。线上实测 `m.kudushu.org` 每次都 403：
            #   它走的是异常分支（不算 search_shape），而 0 命中又让夜间复核
            #   直接跳过（`reverify_sites` 的 `if not n: continue`）——
            #   于是它既不会被判假、也不会被作废，**永久赖在可搜源里**，
            #   每次搜索白占一个并发名额、还把"综合 N 站"这个数字撑大。
            #   超时（slow）不算：那是我们等得不够，不是站打不开。
            if why != registry.FAIL_SLOW:
                registry.note_search_result(host, hits=0, raw=0)
            # 留口条给熔断器 + 让 search() 数得出"有几个站失败"。
            # 只在**整批**都失败时才上抛成"这个源挂了"（见 search() 末尾）。
            self.note_error(e)
            raise
        finally:
            self._note_speed((time.time() - t_start) * 1000)

        if not html:
            # 请求成功但没拿到 HTML —— 站能开、只是这次没内容，
            # 归 empty（不是 down，别把站判死）
            registry.note_site(host, ok=False, why=registry.FAIL_EMPTY)
            registry.note_search_result(host, hits=0, raw=0)
            return []

        base = final or url
        # 抽「书页链接」：列表页里书名链接通常都指向 /book/… /info_… 这种详情页。
        # 用通用启发式 —— 拿所有 <a>，按 URL 模板分组，取条目最多那组。
        items = _extract_book_links(html, base)
        # ⚠ 「含关键词的排在前面」再截断（2026-10-22 实测）。
        #   站点自己的排序不保证把正主放前面：实测 `www.384g.com` 搜
        #   「斗破苍穹」返回 **100 条**，含关键词的第一条在**第 7 位** ——
        #   而 `PER_SITE=6` 恰好把前 6 条（NBA/末日逃亡/斗破：无限模拟…）
        #   全取走，正主一条都没进候选池。排序阶段再准也救不回来。
        #   所以先按「标题里有没有这个词」稳定排序，再截断：
        #   只是把站点给的顺序**换了个更有效的顺序**，不多发一个请求。
        #   ⚠ 按**词**而不是按整串：搜「余华 活着」时整串归一化成
        #     `余华活着`，没有哪本书的书名含这四个字（见 `kw_terms`）。
        kw_key = (keyword or "").strip()
        terms = kw_terms(kw_key)
        if terms:
            keyed, rest = [], []
            for x in items:
                nt = _norm(x[0])
                (keyed if any(t in nt for t in terms) else rest).append(x)
            items = keyed + rest
        out: list[BookResult] = []
        dropped_offkw = 0
        for title, href in items[:PER_SITE]:
            if not title or _BAD_TITLE.match(title):
                continue
            if len(title) < 2 or len(title) > 60:
                continue
            author = _author_near(html, title, base)
            # ⚠ **不含搜索词的条目一律不许当候选**（2026-10-28 线上复盘）。
            #   线上 5 个站（31xss / dushu / kepub / taishuaile / taiminc，
            #   占 14 个可搜源的 36%）的"搜索页"根本不认参数，照常吐一页
            #   「最新更新/推荐位」，而且**每次都换一批**：搜「三体」回
            #   《全能大佬是团宠》，搜「素食者」回《前男友变成鬼之后》。
            #   每次 URL 都不一样，所以控制实验（比结果集变不变）恒判"真"，
            #   撤不掉（试过补「标题相关性」判假，会误杀 biqusa 这种真站，
            #   已否决 —— 见 `sitelearn.judge_by_control` 的注释）。
            #   后果不是"多几条噪声"这么轻：《素食者》那次 40 条候选里 24 条
            #   来自它们，用户点开是**别的书**，而且它们的 `search_hit` 涨到
            #   200+，按 ok 排序反而排在最前面、每次搜索先问它们。
            #   "是不是这份搜索的结果"在源头就判得出来（标题/作者里有没有
            #   这个词），不该丢给下游相关性排序去猜。
            #   ⚠ 作者也要一起看：搜作者名时书名里当然没有作者名。
            if terms and not _mentions(terms, title, author):
                dropped_offkw += 1
                continue
            out.append(BookResult(
                title=title,
                # 顺手把列表页上的作者带上 —— 作者搜索全靠它，见 _author_near
                author=author,
                source=self.name,
                url=href,
                source_display=self.display,
            ))
        if dropped_offkw:
            # 只留 debug：真站遇到自己没有的书时天天都会走到这里（回一页
            # 推荐位），打成 INFO 会把日志淹掉。真正的问题（一整个站都在被丢）
            # 会从 `search_miss` 与 `search_hit` 的比值上看出来：改造之后
            # 假站不再涨 `search_hit`，只涨 `search_miss`。
            logger.debug("自有来源 %s：%d 条候选不含《%s》，已丢弃",
                         host, dropped_offkw, kw_key)

        # 一条书链接都抽不到时，先问一句"这是不是**空结果页**"（2026-10-29）。
        # 空结果页（"没有找到《xx》"）也是搜索页 —— 它只是没有这本书。
        # 不区分的话，搜几本冷门书就会把模板连记 3 次形态失败并作废：
        # 线上实测一天之内 8 个刚学到的源被自己判死，可搜源 22 → 14。
        empty_page = (not items) and _looks_like_empty_result(html, keyword)
        # 再问一句「是不是**我们打太快被限速了**」（2026-10-30）。
        # 杰奇 CMS 全线对同一 IP 限速 30 秒一次，超了回的是
        # 「错误原因：对不起，两次搜索的间隔时间不得少于 30 秒」——
        # 这页一条书链接都没有，长得跟「不是搜索页」一模一样，于是连搜三本书
        # 就把这个站判死。线上实证（10-30 09:55）：`www.jcxs.cc` 重学回来，
        # 又被 3 次冷门书搜索当场判死第二次（源池 15→14）。
        # ⚠ 限速页要**什么都不记**：既不是「站里没这本书」（别涨 search_miss，
        #   那会让复盘以为这站覆盖窄），更不是「模板坏了」（别涨 search_shape、
        #   更别作废模板 —— 它是活的，只是嫌我们太快）。
        #   和空结果页同时成立时**让空结果页优先**：那笔账（miss）是有信息的。
        if (not items) and (not empty_page) and _looks_like_busy_page(html):
            # ⚠ 不能只留 debug（2026-11-29）。原来这行是 `logger.debug`，
            #   而默认日志级别是 INFO —— 于是「这个站每次搜索都回限速页」
            #   在线上**一行都不留**。axxsw 白打了 348 次才发现，
            #   正好踩中 10-30「源池 22→15 零字段」、11-11「删站零字段」
            #   同一件事：状态变了却没有任何一行日志。
            #   同时记一笔账：这是"我们打太快"的证据，不是站的失败；
            #   扇出排序要读它（`registry.busy_count`），否则它每次
            #   都排在前面、每次都白占一个并发槽。
            _wait = sitelearn.throttle_wait(html)
            logger.info("自有来源 %s 回了限速页（要求间隔 %s 秒，关键词=%s），"
                        "本次不记账", host, _wait or "?", keyword)
            registry.note_search_busy(host)
            if tally is not None:
                tally.note("throttled", host)
            # 站方明说了「隔 N 秒再问」，那就**真的**隔 N 秒（2026-11-29）。
            # 不做这一步的后果：用户连搜两本书，第二轮立刻再撞一次同一个
            # 限速页 —— 它本来要求的时长我们都知道，却还是白发一次请求、
            # 白占一个并发槽。冷却期间的请求会被 `fetch_text` 快速失败，
            # 走 `LocalCooldown` → 账本记 `自限=`（11-16 已分好类，不会被
            # 当成"源挂了"）。认不出秒数时给 30 秒 —— 那是这类弹窗最常见
            # 的档位，宁可少问一次，也别按秒级去撞。
            # ⚠ 只锁**搜索接口**（2026-12-30）：原来用 `mark_blocked` 把整站锁
            #   11~31 秒，连书页一起挡 —— 同一轮搜索随后探测来源库里该站的
            #   正主时 `cooldown_left>0` → 可达=0 → 整本 0 可读（《置身事内》
            #   @www.bqg5555.com）。限速页限的是「搜索间隔」，书页照常开。
            mark_search_blocked(url, min(max(5.0, float(_wait or 30) + 1.0), 120.0),
                                why=f"站回了限速页（要求间隔 {_wait or 30} 秒）")
            return []

        # ---- 「抽到一屏链接、却一条都不含关键词」是哪种 0 条？（2026-11-18）----
        # 绝大多数情况是「这站真的没有这本书」（页面还带着最新更新侧栏），
        # 记 `empty` 是对的 —— 10-29 的教训：把它记成形态失败，一天废掉 8 个模板。
        # 但**从来没搜出过一本书**的站里混着一类：模板压根不按关键词过滤，
        # 收下 `?q=` 回一整页最新更新。它会让 `raw > 0` 恒成立，
        # 于是永远记 `empty`、模板永不作废、每 6 小时被试用通道白打一次。
        # 对这类站花一个请求问一句「换个肯定不存在的词，你还能抽回一屏吗」。
        kwblind = False
        if items and not out and not empty_page and registry.needs_keyword_control(host):
            kwblind = self._ignores_keyword(host, meta, keyword, len(items))

        if kwblind:
            # 判中了：这不是"没这本书"，是模板坏了 —— 走形态失败那条账，
            # 连记 3 次就作废重学（`note_search_result` 里 raw 必须是 0，
            # 否则它只会被记成一次 `search_miss`）。
            registry.note_site(host, ok=False, why=registry.FAIL_SHAPE)
        elif out:
            registry.note_site(host, ok=True)
        elif items:
            # 结果页里**有**书链接，但过滤（导航词/长度）后一条不剩 ——
            # 多半是这个模板「能开但搜不出这本书」。记 empty，不删模板。
            registry.note_site(host, ok=False, why=registry.FAIL_EMPTY)
        elif empty_page:
            # 搜索页正常，只是站里没有这本书（页面写着"没有找到…"）。
            # 记 empty，**绝不记 shape** —— 那会让它 3 次之后被作废。
            registry.note_site(host, ok=False, why=registry.FAIL_EMPTY)
        else:
            # ⚠ 一条书链接都抽不到、且不像空结果页 —— 这和「站里没这本书」
            #   是**两件事**。线上实测（2026-10-22）：15 个可搜源里 7 个是
            #   这样的，而且是确定性的：POST 落回"搜索_首页"（参数名不对）、
            #   前端渲染的 SPA、把 `?s=` 吞掉回首页、403 拦爬虫……
            #   记成 empty 的话库里看不出区别，"可搜源 15 个"永远是虚的。
            #   所以单独记 shape，并由 `note_search_result()` 连记 3 次就
            #   作废模板、让它重学。
            registry.note_site(host, ok=False, why=registry.FAIL_SHAPE)
        # 无论成败都把「这次真实产出」记一笔：hits 与 raw 必须分开（见函数注释）
        # ⚠ `kwblind` 时 raw 报 0：这时候"抽到几条链接"根本不是产出，
        #   而是模板不认词的证据（页面把整站最新更新都吐了出来）。
        #   报真值的话 `note_search_result` 只会记一次 `search_miss`，
        #   模板永远作废不了 —— 今天要修的就是这件事。
        registry.note_search_result(host, hits=len(out),
                                    raw=0 if kwblind else len(items),
                                    empty_page=empty_page, kwblind=kwblind)
        return out

    # ------------------------------------------------------------------
    # 「换个关键词，你还抽得回一屏吗？」
    # ------------------------------------------------------------------
    def _ignores_keyword(self, host: str, meta: dict, keyword: str,
                         real_n: int) -> bool:
        """拿一个**肯定没有这本书**的词再问一次，看它还抽不抽得回书链接。

        返回 True = **这个模板不按关键词过滤**（假模板 / 参数被吞 / 回的是
        整站最新更新）：控制词抽到的条数 ≥ 真词的 `CONTROL_RATIO`，
        且不少于 `CONTROL_MIN_LINKS`。

        ⚠ 三条保守线，一个都不能少：
          · 控制请求失败 / 被本地限流冷却挡住 → 返回 False（"没结论"，继续按
            empty 记账）。"我判不出来"绝不能等于"判假" —— 那是 10-21 复核
            让假站躲过一整轮的同一条教训；
          · 只能对 `search_hit == 0` 的站调（`needs_keyword_control` 把关），
            否则每本冷门书的搜索都会给每个站多打一个请求；
          · 阈值是「比例 + 下限」，不是"抽到 > 0 条就判假"：真站的"没这本书"
            页面上常带一屏推荐位（线上 `www.biqusa.com` 就是这样），
            那种页面抽到的条数远小于真词，`ratio=0.8` 会放过它。
        """
        tpl = (meta.get("search_tpl") or "").strip()
        if not tpl:
            return False
        enc = (meta.get("search_enc") or "utf-8").strip()
        scheme = (meta.get("search_scheme") or "https").strip()
        method = (meta.get("search_method") or "get").strip().lower()
        body_tpl = meta.get("search_body") or None
        try:
            with fast_mode(retries=0, timeout=_CONTROL_TIMEOUT):
                if method == "post":
                    url = sitelearn.build_url(tpl, host, "", enc=enc, scheme=scheme)
                    data = {k: str(v).replace("{kw}", _CONTROL_KW)
                            for k, v in (body_tpl or {"s": "{kw}"}).items()}
                    html, final = fetch_text(url, with_url=True, data=data)
                else:
                    url = sitelearn.build_url(tpl, host, _CONTROL_KW,
                                              enc=enc, scheme=scheme)
                    html, final = fetch_text(url, with_url=True)
        except Exception as e:  # noqa: BLE001
            logger.debug("控制实验抓取失败 %s: %s（按「没结论」处理，不判假）",
                         host, e)
            return False
        if not html:
            return False
        ctrl_n = len(_extract_book_links(html, final or url))
        need = max(registry.CONTROL_MIN_LINKS,
                   int(real_n * registry.CONTROL_RATIO))
        ignored = ctrl_n >= need
        logger.info("关键词控制实验 %s（搜《%s》）：真词抽出 %d 条、"
                    "控制词 %d 条（判据 ≥%d）→ %s",
                    host, keyword, real_n, ctrl_n, need,
                    "模板不认关键词" if ignored else "模板按关键词过滤")
        return ignored

    @classmethod
    def _note_speed(cls, ms: float) -> None:
        ms = max(0.0, float(ms))
        cur = cls._speed_ms
        cls._speed_ms = ms if cur <= 0 else cur * 0.6 + ms * 0.4

    # ------------------------------------------------------------------
    # 目录（复用通用启发式，和联网发现同一条路）
    # ------------------------------------------------------------------
    def read_toc(self, result: BookResult, *, full: bool = False) -> list[Chapter]:
        from .. import discovery
        # `full=True`（下载）：分页目录必须跟到底 —— 核实/探测那份缓存只跟了
        # 3 页（见 webfetch.TOC_MERGE_PAGES），拿它下载就是「把 1100 章的书
        # 当 300 章交付」。`full=False`（探测/抽样）：够判定就行，不跟到底。
        data = discovery.page_of(result.url, full=full)
        if data.get("kind") != "toc":
            raise RuntimeError("这个地址不是目录页（没解析到章节列表）")
        if data.get("title") and not result.title:
            result.title = discovery.clean_book_title(data["title"])
        if data.get("author") and not result.author:
            result.author = data["author"]
        if data.get("intro") and not result.intro:
            result.intro = data["intro"]
        # 「目录只跟了 3 页」的提醒也要带出来（2026-12-19）。与 web.py 同一口径：
        # 原来这里只回填书名/作者/简介，提示被丢掉 → 探测 `不全=-`、
        # 用户界面也不出警告，只显示一个偏小的章数。
        if data.get("chapter_note") and not result.chapter_note:
            result.chapter_note = str(data["chapter_note"])
        # 顺手把封面带回来 —— 探测本来就要打开这页，白拿的。
        if data.get("cover") and not result.cover:
            result.cover = data["cover"]
        toc = data.get("toc") or []
        return [Chapter(index=i, title=c["title"], url=c["url"])
                for i, c in enumerate(toc, 1)]

    def get_chapters(self, result: BookResult) -> list[Chapter]:
        """交付给用户的目录：整本（分页跟到底）。"""
        return self.read_toc(result, full=True)

    # ------------------------------------------------------------------
    def fetch_chapter(self, chapter: Chapter) -> str:
        """抓一章正文。和联网发现同款 —— 按学到的容器名抽，学不到就启发式。"""
        url = chapter.url
        host = host_of(url)
        try:
            html = fetch_text(url)
        except Exception as e:  # noqa: BLE001
            # 取正文失败 —— 只有**连不上/5xx**才算站的账；读超时是我们这边等得
            # 不够（长章节 + 慢站很常见）记 FAIL_SLOW；本地限流冷却**不记**
            # （一个请求都没发）。判据收在 `registry.site_fault_why()` 一处。
            registry.note_fetch_fail(host, e)
            raise

        site = registry.known_site(host)
        body = webfetch.clean_body(
            webfetch.extract_content(html, hint=site.get("content_hint") or ""))
        if len(body) < 60:
            body = webfetch.clean_body(webfetch.extract_content(html, min_chars=0))
        body = tidy_content(body, chapter.title)

        from .base import check_content_quality
        ok, _why = check_content_quality(body)
        if not ok:
            # 拿到了页面但正文质量不行（多半是要登录/JS 渲染）→ gated，非站挂
            registry.note_site(host, ok=False, why=registry.FAIL_GATED)
            return ""
        hint = webfetch.extract_content_hint(html)
        registry.note_site(host, ok=True, **({"content_hint": hint} if hint else {}))
        return body

    def fetch(self, result: BookResult, progress=None, limit=None, stop=None) -> Book:
        chapters = self.get_chapters(result)
        if limit:
            chapters = chapters[:limit]
        book = Book(
            title=result.title, author=result.author, source=self.name,
            url=result.url, intro=result.intro,
        )
        book.chapters = self.fetch_all(chapters, self.fetch_chapter, progress, stop)
        return book

    # ------------------------------------------------------------------
    def sample(self, result: BookResult, chapters: list | None = None) -> dict:
        """抽一章正文自己判定，语义同联网发现（不给 ok=None 的余地）。

        ⚠ 抽样只读**前面几页**目录，不跟到底（2026-11-22）：
          抽样只是为了确认"正文读得出来"，不需要全书目录；而下载
          （`get_chapters`）才需要整本。实测《青叶灵异事务所》目录 21 页，
          抽样要是跟到底，一次搜索就多花 4 秒，把探测预算吃穿
          （线上当场出现「探测超预算，剩余候选标记为未验证」）。
        """
        from .base import (check_content_quality, sample_error_info)
        t0 = time.time()
        if chapters is None:
            try:
                chapters = self.read_toc(result)   # 抽样只要"够判定"的目录
            except Exception as e:  # noqa: BLE001
                return sample_error_info(e, t0)
        if not chapters:
            if deadline_passed():
                return {"ok": None, "chars": 0, "inconclusive": True,
                        "note": "阶段预算用尽（未验完）", "ms": _ms(t0)}
            return {"ok": False, "chars": 0, "note": "没有解析到目录", "ms": _ms(t0)}
        idx = 1 if len(chapters) > 2 else 0
        try:
            text = self.fetch_chapter(chapters[idx]) or ""
        except Exception as e:  # noqa: BLE001
            return sample_error_info(e, t0)
        if not text.strip():
            if deadline_passed():
                return {"ok": None, "chars": 0, "inconclusive": True,
                        "note": "阶段预算用尽（未验完）", "ms": _ms(t0)}
            return {"ok": False, "chars": 0,
                    "note": "目录能打开，但正文抓不到（多半是付费站或 JS 渲染）",
                    "ms": _ms(t0)}
        ok, note = check_content_quality(text)
        return {"ok": ok, "chars": len(text.strip()), "note": note, "ms": _ms(t0)}


def _ms(t0: float) -> int:
    return int((time.time() - t0) * 1000)


# ---------------------------------------------------------------------------
# 从搜索列表页里抽书链接
# ---------------------------------------------------------------------------
_A_RE = re.compile(r"""<a\s[^>]*?href\s*=\s*["']([^"']+)["'][^>]*>([\s\S]{0,90}?)</a>""", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_HIDDEN_RE = re.compile(r"<(script|style|noscript)\b[^>]*>[\s\S]*?</\1\s*>", re.I)
# 详情页 URL 的常见形态。
#
# ⚠ 这里匹配的是**模板化之后**的路径（数字已被换成 `#`），所以用 `[#\d]`
#   而不是 `\d` —— 踩过这个坑：拿 `\d{3,}` 去匹配 `/html/#/#/` 永远不中，
#   结果分类导航组反而排到了书页组前面。
#
# `/html/#/#/`（杰奇 CMS 系）单独列出来 —— 实测 384g / 老笔趣阁都是它，
# 而它**不以 book/info 开头**，靠 `/book/` 那套是认不出来的。
#
# ⚠ 两条纪律（都踩过坑）：
#   ① **不能靠尾部锚定来排章节页** —— 一批站的书目录页本身就是 `/book/#/`
#      或 `/xs/#/`（带斜杠结尾），一锚就把它们也误杀了。
#   ② 正确的判据是「**路径最后一段**是不是 `数字.html`」——那才是章节正文页。
#      用 _CHAPTER_TAIL 单独判，比把所有模式都加锚干净得多。
# ⚠ 这个正则**只吃模板化路径**（数字已换成 `#`，见 _path_tpl_of）。
#   所以每一处"数字段"都必须写成 `[#\d]` —— 写 `\d` 会永远匹配不上，
#   这就是本文件历史上反复踩的坑：
#     · 拿 `\d{3,}` 去匹配 `/html/#/#/`      → 永不命中，导航组排到书页组前面
#     · 拿 `[^/]*[#\d]{3,}` 去匹配 `/book/#/` → 也永不命中
#       （`[^/]*` 先吞掉 `#`，后面就再没有字符可给 `[#\d]{3,}` 了），
#       结果 `/book/123456/` 这种最常见的书页被判成"不像书"
#
# 三条形态：
#   · `/(book|info|xs|…)/…` 关键字系 —— 后面跟一段长度≥3 的编号
#   · `/html/#/#/`          杰奇 CMS 系（384g / 老笔趣阁）
#   · `/#/#/`               无关键字的纯数字两段/三段
#
# ⚠⚠ 量词只能用 `+`，**不能用 `{2,}`** —— 模板化会把**整段数字**压成一个
#   `#`，所以 `/#/#/` 里每一段都只有 1 个字符，`{2,}` / `{3,}` / `{4,}`
#   全部落空。这是本文件里最阴的一个坑：正则"看起来没问题"，
#   但在模板化输入上永远不命中，而且**不报错**（判成 False 就走兜底组去了）。
_BOOK_PATH = re.compile(
    r"/(?:book|info|b|xs|xsw|novel|read|xiao?shuo|article)/[^/]*[#\d]+/?"
    r"|/html/[#\d]+/[#\d]+/?"
    r"|/[#\d]+/[#\d]+/?",
    re.I)

# 单段形态（`/123456/`）**单独用原始路径判** —— 不能并进 _BOOK_PATH。
# 因为模板化把整段数字压成一个 `#`，`/#/` 跟 `/page/2/`（也含数字）长得
# 一模一样，放宽就会把分页、列表页、用户页全当成书。
# 判据只能回到原始路径上数位数：书 ID 通常是 4 位以上，页码不是。
_SINGLE_SEG_BOOK = re.compile(r"^/[A-Za-z0-9_\-]*?(\d{4,})/?$")

# 章节正文页的形状：路径最后一段是「数字.html」。
#   /html/102/102114/79.html  → 是章节
#   /book/123456/            → 不是（书目录页）
# 为什么必须单独判：`/html/102/102114/79.html` 会被 _BOOK_PATH 第 2 条
# **部分命中**（`/html/102/102114/` 那段），于是章节页混进搜索结果。
# 实测：搜「余华」返回的那条「附：英文版…评论摘要」，URL 正是
# `.../102114/79.html`，探测时报「这个地址不是目录页」——它压根是一章正文。
_CHAPTER_TAIL = re.compile(r"/[#\d]+\.html?$", re.I)

# 导航/分类/翻页路径不能当书页（2027-01-01 实测）：
#   shenyeshu.org 的「0 结果」页里挂着一组 `/sort/1/1/`…`/sort/8/1/`（分类导航），
#   sududu.cc 是同一形态（7 条）。它们**包含** `/#/#/`，于是被 `_BOOK_PATH`
#   第 3 条（无关键字纯数字两段）命中 → `_extract_book_links` 把 7~8 个分类
#   当成"抽到 8 条书链接、但没有一条匹配关键词"：
#     · 空结果页被记成 FAIL_EMPTY（raw=8），`_looks_like_empty_result` 的分支
#       因为 `not items` 不成立而永远进不去；
#     · 每搜一本站里没有的书就多打一次「关键词控制实验」（慢站白占预算）；
#     · 控制词页面如果也带同一组导航 → `ctrl_n == real_n` → 被判成
#       「模板不认关键词」直接作废（好站被杀）。
#   书页的两段数字至少有一段是 3 位以上的编号（/0/143/、/index/153/153413/），
#   而导航的分类号/页码通常是 1~2 位（/sort/1/1/）；常见导航词再兜一道。
_NAV_TWO_SEG = re.compile(r"^/([A-Za-z][A-Za-z0-9_\-]*)/(\d+)/(\d+)/?$")
_BOOK_KEYWORD_PREFIX = re.compile(
    r"^/(?:book|info|b|xs|xsw|novel|read|xiao?shuo|article|html)/", re.I)
_NAV_PATH_WORDS = frozenset((
    "sort", "list", "rank", "top", "category", "categories", "class",
    "fenlei", "paihang", "tag", "tags", "search", "page", "pages",
    "user", "author", "login", "register", "history", "shelf", "bookcase",
    "quanben", "all", "more", "channel",
))


def _is_nav_path(raw_path: str) -> bool:
    """这个路径是不是站内导航（分类/翻页）而不是书页？见 `_NAV_TWO_SEG`。"""
    m = _NAV_TWO_SEG.match(raw_path or "")
    if not m:
        return False
    if _BOOK_KEYWORD_PREFIX.match(raw_path):
        return False
    if m.group(1).lower() in _NAV_PATH_WORDS:
        return True
    return len(m.group(2)) <= 2 and len(m.group(3)) <= 2


def looks_like_book_url(u: str) -> bool:
    """这个 URL 的形状像「书页」吗？（不是章节正文页）

    判定 = 「像书页路径」**且**「不是章节正文页」。

    ⚠ 两个正则吃的**不是同一种输入**（踩过）：
      · `_BOOK_PATH`   历史上就是拿**模板化路径**判的（`/#/#/` 这种），
        保持原样 —— 换成原始 URL 会让一批本来就靠模板归组进来的书页
        （杰奇系的 `/0/143/`）反而判不出来。
      · `_CHAPTER_TAIL` 判「结尾一段是不是 `数字.html`」—— 那是章节正文页，
        必须排除。不排除的后果：`/html/102/102114/79.html` 会被
        `_BOOK_PATH` **部分命中**（`/html/102/102114/` 那段），
        于是章节页混进搜索结果。实测：搜「余华」返回的
        「附：英文版…评论摘要」URL 正是 `.../102114/79.html`，
        探测时报「这个地址不是目录页」——它压根是一章正文。
    """
    if _is_nav_path(urlparse(u).path or ""):
        return False
    if _CHAPTER_TAIL.search(_path_tpl_of(u)):
        return False
    if _BOOK_PATH.search(_path_tpl_of(u)):
        return True
    # 单段形态回原始路径判（见 _SINGLE_SEG_BOOK 的注释）
    try:
        return bool(_SINGLE_SEG_BOOK.match(urlparse(u).path or ""))
    except Exception:  # noqa: BLE001
        return False
# URL 模板化：数字换成 #
_NUM_RE = re.compile(r"\d+")


def _tpl_of(u: str) -> str:
    """把一个 URL 归一化成模板（数字 → #），用来按形状分组。"""
    p = urlparse(u)
    return f"{p.netloc}{_NUM_RE.sub('#', p.path)}#{'#' if p.query else ''}"


def _path_tpl_of(u: str) -> str:
    """只要路径部分的模板（不含 netloc、不含查询串）。

    `_BOOK_PATH` 之类的正则要拿它来判 —— 直接拿 `_tpl_of` 的结果会带
    查询串的尾标记（`.../489427/#`），`$` 锚点就匹配不上了。
    """
    return _NUM_RE.sub("#", urlparse(u).path or "")


def _text_of(s: str) -> str:
    import html as _html
    return _html.unescape(_TAG_RE.sub("", s or "")).strip()


# ---------------------------------------------------------------------------
# 从列表行里抽作者
# ---------------------------------------------------------------------------
# ⚠ 为什么值得专门做：自有来源（registry）的搜索结果**一直不带作者** ——
#   `BookResult` 的 author 字段只有等到 probe 打开详情页才回填（见
#   `get_chapters` 里那句 `result.author = data["author"]`）。于是
#   作者搜索在这条路径上完全失效：搜「顾漫」时，站点**明明返回了**
#   骄阳似我 / 微微一笑很倾城 / 杉杉来吃，但每条 author 都是空的，
#   relevance 里的作者匹配没有东西可比，全部被当噪音丢掉 → 0 条。
#   （实测：服务器上 7 个源只有 registry 搜得到顾漫的书，它不带作者，
#     作者搜索就等于不存在。）
#
# 列表页上作者信息**就在书名旁边**，只是以前没去取。各站写法不一，
# 但模式很集中 —— 「作者：xxx」/「xxx 著」/ 紧跟在标题后的一个短名字。
_AUTHOR_LABEL_RE = re.compile(
    r"(?:作者|作\s*者|著者|writer|author)\s*[:：]?\s*"
    r"([\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9_.·\-]{0,15})", re.I)
# 「书名 xxx 著」这种把作者放在书名后的写法
_AUTHOR_SUFFIX_RE = re.compile(
    r"([\u4e00-\u9fff]{2,12})\s*(?:著|作品|文集)\b")

# 表格列表页（新笔趣阁系）：一行 <tr> 里，作者是个**没有任何标签的 <td>**
#    <tr>
#      <td class="odd"><a href="/html/406/406301/">骄阳似我</a></td>
#      <td class="even"><a ...>第55章 作者番外语</a></td>   ← 最新章（干扰项）
#      <td class="odd">顾漫</td>                              ← 作者
#      <td class="even">745270K</td>  ← 字数
#      <td class="odd">2024-09-10</td> ← 日期
#      <td class="even">连载中</td>    ← 状态
#    </tr>
# ⚠ 第二格里写着「第55章 **作者**番外语」—— 用「作者：」去搜会先命中它，
#   抽出「番外语」这种垃圾（实测踩到过）。所以表格形态要**按列位取**，
#   不能靠标签。下面这个按 <tr> 切行，取「像人名」的那一格。
_TR_ROW_RE = re.compile(r"<tr\b[^>]*>([\s\S]{0,900}?)</tr>", re.I)
_TD_CELL_RE = re.compile(r"<td\b[^>]*>([\s\S]{0,200}?)</td>", re.I)
# 「看起来像人名」：2~12 个中文/少数民族名·点，且不含数字、不含常见字段词
_PERSON_RE = re.compile(r"^[\u4e00-\u9fff]{2,12}(?:[·\.][\u4e00-\u9fff]{1,8})*$")
_CELL_NOISE_RE = re.compile(
    r"\d|章|分类|状态|字数|更新|点击|排行|首页|连载|完结|作者|更多|全部|"
    r"最新章节|目录|详情|阅读|书友|推荐|收藏|投票")


def _author_near(html: str, title: str, base_url: str) -> str:
    """在这条书链接**所在的那一行**里找作者名。

    两种页面形态都认：
      ① 表格行（新笔趣阁系）：作者是一个**无标签的 <td>** —— 按列位取，
         且必须跳过「最新章」那一格（它常写成「第55章 作者番外语」，
         拿「作者：」去匹配会抽出"番外语"）。
      ② 其他：用「作者：xxx」/「xxx 著」标签式匹配。

    找不到就返回空 —— **宁可空着也不瞎猜**：作者名猜错的代价比没有更大
    （会让作者搜索返回完全不相干的书，用户更困惑）。
    """
    if not html or not title:
        return ""
    idx = html.find(title)
    if idx < 0:
        return ""

    # —— ① 先试表格行 ——
    # 往前找最近的 <tr>，截到 </tr>（找不到就取一个有限窗口）。
    row_start = html.rfind("<tr", max(0, idx - 1200), idx)
    if row_start >= 0:
        row_end = html.find("</tr>", idx)
        row = html[row_start: row_end + 5 if row_end >= 0 else idx + 700]
        m = _TR_ROW_RE.search(row)
        row_html = m.group(1) if m else row
        cells = [_text_of(c) for c in _TD_CELL_RE.findall(row_html)]
        if len(cells) >= 3:
            # 标题格之后的第一格通常是「最新章」，从第 3 格起找像人名的。
            # （第 1 格是书名本身，第 2 格是最新章节 —— 都不该是作者。）
            for c in cells[2:]:
                c = c.strip()
                if not c or len(c) > 16:
                    continue
                if _CELL_NOISE_RE.search(c):
                    continue
                if _PERSON_RE.match(c):
                    return _clean_author(c)
            # 表格形态但没找到人名 → 不要退回去做标签匹配：
            # 那会把「最新章」里的「作者」二字当标签用。直接收工。
            return ""

    # —— ② 标签式 ——
    win = html[max(0, idx - 120): idx + len(title) + 400]
    win = _HIDDEN_RE.sub("", win)
    m = _AUTHOR_LABEL_RE.search(win)
    if m:
        return _clean_author(m.group(1))
    m = _AUTHOR_SUFFIX_RE.search(win)
    if m:
        return _clean_author(m.group(1))
    return ""


def _clean_author(a: str) -> str:
    a = (a or "").strip(" 　·:：,，.。")
    # 明显是导航/字段名的，不要
    if not a or len(a) > 16:
        return ""
    if _BAD_TITLE.match(a) or re.search(r"分类|状态|字数|更新|点击|章节|首页|排行", a):
        return ""
    return a


# 「这次搜索一条结果都没有」的两种来源，文案长这样（**全是小写比对**）。
# 只收真正表示"搜索没有结果"的句子，不收「抱歉」「暂无」这种在正常页面上
# 也会出现的词 —— 误判的代价是"少作废一个模板"（白打一次请求），
# 但反过来误判的代价是"好模板被作废"（这个站的召回直接消失），不对称。
_EMPTY_MARKERS = (
    "没有找到", "未找到", "找不到", "没有搜到", "未搜到", "未搜索到",
    "搜索不到", "没有相关", "无相关", "没有匹配", "无匹配",
    "没有符合", "搜索结果为空", "没有结果", "无结果", "暂无结果",
    "没有搜索到", "no results", "no result", "not found", "0 条结果",
    "共 0 条",
)

# 「你打太快了」的页面 —— **既不是"没这本书"，也不是"模板坏了"**（2026-10-30）。
# 线上实证（10-30 09:55，修复上线后复跑同一批冷门书）：
#   杰奇 CMS 的站（`/modules/article/search.php?searchkey=`）对同一 IP 限速
#   **30 秒一次**，超了就回一页
#       「错误原因：对不起，两次搜索的间隔时间不得少于 30 秒」
#   这页里一条书链接都没有（raw=0）、没有空态文案、也不回显关键词 ——
#   于是被 `_looks_like_empty_result` 判成"不是搜索页"，连记 3 次就把模板废了。
#   也就是说：**用户连搜三本书 → 这家站被自己判死**。10-30 当天
#   `www.jcxs.cc` 重学回来之后，又被 3 次冷门书搜索当场判死第二次（源池 15→14）。
# 判断代价不对称（和 `_looks_like_empty_result` 同一条理由）：
#   误判成"限速" → 只是少作废一个坏模板（白打一次请求）；
#   误判成"模板坏了" → 好模板被清空，这个站的召回直接消失。
_BUSY_MARKERS = (
    "间隔时间", "两次搜索", "请稍后", "稍后再试", "秒后重试", "秒后再",
    "访问过于频繁", "请求过于频繁", "操作过于频繁", "搜索过于频繁",
    "搜索太频繁", "不要频繁", "请勿频繁", "频繁访问",
    "too many requests", "rate limit", "slow down",
)


def _looks_like_busy_page(html: str) -> bool:
    """这页是「你请求太快，被限速了」吗？

    只回答这一个问题，**只用来"什么都不记"**（见 `_search_one` 里的用法）：
    限速页说明这个站是活的、模板可能也是好的，只是我们打得太密 ——
    它既不该记 `search_miss`（会让复盘以为这站覆盖窄），
    更不该记 `search_shape`（那会把模板作废）。

    ⚠ 2026-11-29：判据**必须**先问 `sitelearn.throttle_wait()`，不能用下面
      那张短语表当主判据。线上 11-29 实测 `www.axxsw.net` 回了 **59 字节**的

          <script>alert("搜索间隔: 30 秒");window.history.go(-1);</script>

      这张表认的是「间隔时间」「两次搜索」这类**完整句子**，而站方写的是
      「搜索间隔」，于是认不出来 → 走进 `raw=0` 分支 → 记成
      `FAIL_SHAPE`（"模板打开的不是搜索页"）→ 库里 `fail_shape` 涨到 **348**。
      而它是活的、只是嫌我们 30 秒内问了两次。

      这不是孤例，是**同一件事的第三份实现**：
        · `sitelearn._THROTTLE_RES` —— 认得「搜索间隔 N 秒」（夜间复核用）
        · `adapter._SEARCH_COOLDOWN_RE` —— 也认得（学站适配用）
        · 本函数原来的短语表 —— **认不出**（实搜用）
      任何一份落后，就会把"我们打太快"记成"站坏了"，处置正好相反。
      所以这里改成调用唯一实现，短语表只留作「没写秒数的限速话术」兜底。

      2026-11-30 补记：学站适配那份也已经收进 `sitelearn.throttle_wait()`
      （它的盲区和这里**不在同一处** —— 它认方括号不认冒号，反过来这里
      认冒号不认方括号）。现在全仓只剩 `_THROTTLE_RES` 一份判据，
      由 `tools/test_search_ledger.py` §7 用 AST 钉住：谁再手写一份就红。
    """
    if not html:
        return False
    if sitelearn.throttle_wait(html):
        return True
    low = html.lower()
    return any(m in low for m in _BUSY_MARKERS)


def _looks_like_empty_result(html: str, keyword: str = "") -> bool:
    """这页是**搜索页给出的空结果**，还是**根本不是搜索页**？

    只回答这一个问题。用于 `registry.note_search_result(empty_page=)`：
    抽到 0 条书链接时，"站里没这本书"和"模板打开的不是搜索页"必须分开记 ——
    前者不该参与任何淘汰，后者才是模板坏了。混在一起记的后果是硬的：
    2026-10-29 线上一天之内 8 个源被自己判死（可搜源 22 → 14），
    而它们唯一的"错"是被拿去搜了几本冷门书。

    两个证据（任一成立即判"是搜索页"）：
      ① 页面里写了"没有找到 / 未找到 / 无结果"这类空态文案；
      ② 页面回显了这次的关键词（`搜索_三体` / `<input value="三体">`）——
         说明请求真的被当成一次搜索处理了。
     都没有 → **判"不是搜索页"**（宁可留一个坏模板，也别作废好模板：
     坏模板只是白打一次请求，被作废的模板是召回直接少一个站）。
    """
    if not html:
        return False
    low = html.lower()
    # 文案常被标签切开：77shuku 的 0 结果页写的是
    #   `搜索关键词“”，共有<b class="hot"> 0 </b>条结果`
    # 原始 HTML 里 `0 条结果` 根本不连续，照原样 `in` 永远不中
    # （2027-01-01 实测：真零结果页被记成"不是搜索页"）。
    # 去标签 + 压空白后再比一次 —— 比的应该是「页面上人看到的那句话」。
    visible = re.sub(r"\s+", " ", _TAG_RE.sub(" ", html)).lower()
    if any(m in low or m in visible for m in _EMPTY_MARKERS):
        return True
    kw = _norm(keyword or "")
    # 只在页面前 20KB 里找 —— 文案和搜索框都在头部，正文 50 万字没必要扫。
    return bool(kw) and kw in _norm(html[:20000])


def _mentions(terms: list[str], title: str, author: str = "") -> bool:
    """这条候选有没有**提到**搜索词里的任何一个词（标题或作者）。

    这是「源头的过滤」唯一的判据：只回答"它跟这次搜索有没有关系"，
    不回答"它是不是正主"（那是 `relevance.score/tightness` 的事）。
    所以这里**任一词命中即留**，宁可多留 —— 多留的由下游打分淘汰，
    少留的就再也回不来了（召回掉了没人看得见）。

    `terms` 由 `relevance.kw_terms` 给（已归一化、已丢单字词），
    传空表时调用方不该调到这里。
    """
    nt = _norm(title)
    if any(t in nt for t in terms):
        return True
    na = _norm(author or "")
    return bool(na) and any(t in na for t in terms)


def _extract_book_links(html: str, base_url: str) -> list[tuple[str, str]]:
    """从一个搜索列表页里抽出「书名 → 详情页 URL」。

    通用启发式，和 `webfetch.extract_toc` 同源思路：
      1. 把所有 <a> 归一化成模板（数字 → #）
      2. 按模板分组
      3. 挑「既像书页路径、条目又多」的那组
         —— 搜索列表里，结果链接必然是同模板的一批；
            导航/侧边栏是零散的各种模板。

    另外兜一道：如果模板组按路径都不像书页，就退回「链接文字像书名」的判定
    （中文 2~20 字、不含导航词）。
    """
    html = _HIDDEN_RE.sub("", html or "")
    links: list[tuple[str, str]] = []
    for href, inner in _A_RE.findall(html):
        href = (href or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        absu = urljoin(base_url, href)
        t = _text_of(inner)
        if not t:
            continue
        links.append((t, absu))

    if not links:
        return []

    groups: dict[str, list[tuple[str, str]]] = {}
    for t, u in links:
        groups.setdefault(_tpl_of(u), []).append((t, u))

    # 优先挑「路径看起来就是书页」的组
    #
    # 排序键的含义（都是越靠前越像「书」）：
    #   looks_book —— 路径形状命中 `_BOOK_PATH`
    #   -depth     —— **层级越浅越像书页**。同一个搜索页里，
    #                 书页是 `/html/489/489427/`（2 段数字），
    #                 章节是 `/html/489/489427/749.html`（3 段数字 + 扩展名）。
    #                 章节链接往往**比书还多**（每本书配一条最新章），
    #                 只按数量排会把「最新章节列表」当成结果 —— 实测踩过。
    #   -len(title) 中位数之类不做，交给下面的 good 计数
    #   len(items) —— 同分时条目多的赢
    scored: list[tuple[int, int, int, int, list[tuple[str, str]]]] = []
    for tpl, items in groups.items():
        if len(items) < 2:
            continue
        sample = _path_tpl_of(items[0][1])
        looks_book = 1 if looks_like_book_url(items[0][1]) else 0
        depth = sample.count("#")
        # 组内标题长度合理（2~40）的比例越高越好
        good = sum(1 for t, _u in items if 2 <= len(t) <= 40)
        # 有没有 `.html` 扩展名 —— 章节页几乎都有，详情页常常没有
        has_ext = 1 if re.search(r"\.html?$", sample, re.I) else 0
        scored.append((looks_book, -depth, -has_ext, good, items))

    if scored:
        scored.sort(key=lambda x: (x[0], x[1], x[2], x[3], len(x[4])), reverse=True)
        best = scored[0][4]
        if len(best) >= 2 and scored[0][0] == 1:
            return _dedup_pairs(best)

    # 兜底：从所有链接里挑「文字像书名」的，且路径要像书页
    out: list[tuple[str, str]] = []
    for t, u in links:
        if not (2 <= len(t) <= 30):
            continue
        if not re.search(r"[\u4e00-\u9fff]", t) or _BAD_TITLE.match(t):
            continue
        if looks_like_book_url(u):
            out.append((t, u))
    return _dedup_pairs(out)


def _dedup_pairs(items: list[tuple[str, str]]) -> list[tuple[str, str]]:
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for t, u in items:
        k = normalize_title(t) + "|" + u
        if k in seen:
            continue
        seen.add(k)
        out.append((t, u))
    return out


__all__ = ["RegistrySource"]
