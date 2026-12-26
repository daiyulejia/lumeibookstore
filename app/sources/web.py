"""联网发现来源：把「搜索引擎找到的书页」当成一个正式来源。

它和别的来源不一样的地方
------------------------
普通来源是「有个站，去搜它」；这个是「**先搜，才有站**」——
`search()` 里现场去搜索引擎找书页、核实、再记进来源库。

两条取数路径
------------
1. **来源库命中**（快）—— 之前搜过这本书，库里记着，直接返回，不联网搜索
2. **联网发现**（慢）—— 库里没有，去搜索引擎找 + 并发核实候选站

抓到之后，目录/正文的解析全交给 `app/webfetch.py` 的通用启发式，
不写死任何一个站的规则。
"""
from __future__ import annotations

import logging
import time

from .. import discovery, registry, webfetch
from ..logging_setup import log_event
from ..models import Book, BookResult, Chapter
from ..utils import cooldown_left, deadline_passed, fetch_text, host_of
from .base import (Source, check_content_quality, note_for_exception,
                   sample_error_info, tidy_content)

logger = logging.getLogger("novel.web")


def _merge_by_url(lib: list[BookResult], fresh: list[BookResult]) -> list[BookResult]:
    """把「库里命中」和「这次联网找到的」并成一串，按地址去重。

    ⚠ 为什么不能直接 `lib + fresh`：同一本书页常常两边都有（库里那条
      正是上次联网收下来的），不去重会让同一个地址占两个候选名额，
      探测预算白烧一半。库里的排前面（不用再抓，`page_of` 还有缓存）。
    """
    seen: set[str] = set()
    out: list[BookResult] = []
    for it in list(lib) + list(fresh):
        u = getattr(it, "url", "") or ""
        if u:
            if u in seen:
                continue
            seen.add(u)
        out.append(it)
    return out


def _lib_unusable(r: BookResult) -> bool:
    """来源库这条命中，这一轮还值不值得信（能不能省掉问引擎）。

    两种情况不算「已经找到了」：
      · `lib_fail_streak >= 1`：这条地址失败过（404 / 正文判假回流，2026-12-14）；
      · `cooldown_left(url) > 0`：域名正被**我们自己的**本地冷却锁着
        （2026-12-26）。冷却期内 `fetch_text` 第一行就抛 `LocalCooldown`，
        这个地址必然开不出页，可旧判据只看失败史 → 命中即 return →
        引擎一次不问 → 该域名下**每一本**库里存着的书在窗口内都是
        `候选=1 可读=0`。《人类简史》@xyyuedu.com 一次瞬态 ConnectError
        被锁 90s 就是这个形态（2 分钟后同代码 2 候选 2 可读）。
        冷却只是我们自己的保护，**不写 fail_streak**（不把好书记死），
        只让这一轮照常去问引擎。
    """
    if int(getattr(r, "lib_fail_streak", 0) or 0) >= 1:
        return True
    return cooldown_left(getattr(r, "url", "") or "") > 0


class DiscoveredSource(Source):
    """联网发现的书籍来源。"""

    name = "web"
    display = "联网发现"
    kind = "discovered"
    engine = "search+fetch"
    priority = 90
    homepage = ""
    has_search = True
    lazy = True          # 不参与常规搜索扇出，只在本地搜不到时被引擎显式唤起
    PROBE_BASE = 6
    FAIL_FAST = 4

    # 最近一次 `search()` 的核实账本（cands / hit / fetch_fail / not_toc …）。
    # engine 读它写进 search.done 的 `联网核=` 一格 —— 「核实 5 个、0 命中」
    # 这句话本身没有信息量，得说清 5 个分别死在哪（2026-10-31）。
    last_tally: dict = {}

    # ------------------------------------------------------------------
    # 搜索
    # ------------------------------------------------------------------
    def search(self, keyword: str) -> list[BookResult]:
        # 1) 先看来源库 —— 搜过一次的书不用再上网搜
        hit = discovery.from_registry(keyword)
        # 「库里有」只有**这条地址没失败过**时才算「已经找到了」（2026-12-14）。
        # 旧写法是「命中即 return」：库里躺着一条 404 的书页（`ok=9/33章`，
        # 标题还带全书名），每轮都先命中 → 整轮搜索引擎**一次不问** →
        # 唯一候选就是那条死链 → `候选=1 成书=1 可读=0`，日志还写 `联网核=-`
        # （"-" 的定义是"没跑过"，于是"跑了但被库挡住"与"压根没跑"合成一笔，
        #  与 11-19 / 12-03 同一母题）。
        # 更要命的是**重试也救不回来**：引擎的"本地没一条可读、出去找"这条路
        # 调的还是这个 `search()`，于是又命中同一条死链 —— 结构性死循环，
        # 只有连着失败 3 次把那本书摘掉才出得去（而失败只在有人搜它时才记）。
        stale = [r for r in hit if _lib_unusable(r)]
        failed_n = sum(1 for r in stale
                       if int(getattr(r, "lib_fail_streak", 0) or 0) >= 1)
        cooled_n = len(stale) - failed_n
        if hit and not stale:
            if self.log:
                try:
                    self.log("来源库命中", f"{len(hit)} 本（联网发现攒下来的）", True)
                except Exception:  # noqa: BLE001
                    pass
            # 不要把账清成 `{}`：那会被渲染成 `联网核=-`，而这一轮**确实拿到了
            # 候选**（只是没跑引擎）。一格 `库命中=N` 才能把两件事分开。
            self.last_tally = {"registry_hit": len(hit)}
            return hit
        if stale:
            # 命中但地址失败过 / 域名在本地冷却 → 照样出去找。库命中仍然带回去
            # （也许只是偶发 404，或冷却很快就到期），但**不许拿它当
            # "不用再问了"的理由**。
            log_event(logger, "book.stale", 书名=keyword[:30],
                      库里=len(hit), 曾失败=failed_n, 冷却中=cooled_n,
                      地址=(stale[0].url or "")[:90])
        # 2) 库里没有 / 命中的都不可用 → 出去找
        out = discovery.discover(keyword, log=self.log)
        self.last_tally = discovery.last_tally()
        # 账本要能回答"这轮的候选是谁给的"：库 / 引擎各几条，别混成一笔。
        self.last_tally["registry_hit"] = len(hit)
        if failed_n:
            self.last_tally["registry_stale"] = failed_n
        if cooled_n:
            self.last_tally["registry_cooled"] = cooled_n
        return _merge_by_url(hit, out)

    # ------------------------------------------------------------------
    # 目录
    # ------------------------------------------------------------------
    def read_toc(self, result: BookResult, *, full: bool = False) -> list[Chapter]:
        # `full=True`（下载）要整本目录；`full=False`（探测/抽样）只跟 3 页
        # （见 webfetch.TOC_MERGE_PAGES）—— 探测跟到底会把搜索预算吃穿。
        data = discovery.page_of(result.url, full=full)
        if data.get("kind") != "toc":
            raise RuntimeError("这个地址不是目录页（没解析到章节列表）")

        if data.get("title") and not result.title:
            result.title = discovery.clean_book_title(data["title"])
        if data.get("author") and not result.author:
            result.author = data["author"]
        if data.get("intro") and not result.intro:
            result.intro = data["intro"]
        # 目录片段提示要一路带下去（首次发现时由 discovery._verify 带上，
        # 这里再兜一次：来源库命中那条路径不会经过 _verify）。
        if data.get("chapter_note") and not result.chapter_note:
            result.chapter_note = str(data["chapter_note"])

        toc = data.get("toc") or []
        return [Chapter(index=i, title=c["title"], url=c["url"])
                for i, c in enumerate(toc, 1)]

    def get_chapters(self, result: BookResult) -> list[Chapter]:
        """交付给用户的目录：整本（分页跟到底）。"""
        return self.read_toc(result, full=True)

    # ------------------------------------------------------------------
    # 单章
    # ------------------------------------------------------------------
    def fetch_chapter(self, chapter: Chapter) -> str:
        """抓一章正文。

        这里**不走** `analyze()` 的页面类型判定 —— 正文页上常常也挂着
        「推荐阅读」之类的同模板链接，够多的话会被误判成目录页。
        直接按正文容器抽，更稳。

        「一章被拆成多页」由 `webfetch.fetch_reading_pages` 统一处理：
        有的站用页眉的「第(1/3)页」，有的站只在 JS 里声明
        `var hhekgv='/3_3316/817762_1.html'`（实测 zxs8）——
        不拼的话每章只有前一半，而界面上完全看不出来。
        """
        url = chapter.url
        host = host_of(url)
        last: dict[str, str] = {}

        def one(u: str) -> tuple[str, str]:
            try:
                html = fetch_text(u)
            except Exception as e:  # noqa: BLE001
                # 判据收在 `registry.site_fault_why()` 一处：连不上才算站的账，
                # 读超时记 slow，**本地限流冷却不记**（一个请求都没发）。
                registry.note_fetch_fail(host, e)
                raise
            last["html"] = html
            site = registry.known_site(host_of(u))
            body = webfetch.clean_body(
                webfetch.extract_content(html, hint=site.get("content_hint") or ""))
            if len(body) < 60:
                # 学到的容器名过期了（站点改版）→ 放低门槛再试一次
                body = webfetch.clean_body(webfetch.extract_content(html, min_chars=0))
            return body, html

        body = webfetch.fetch_reading_pages(url, one)
        body = tidy_content(body, chapter.title)
        ok, why = check_content_quality(body)
        if not ok:
            # 抓到的是「阅读器骨架 / 登录提示 / 章节不存在」之类 —— 宁可当失败。
            # 不拦的话，付费站（正文是 JS 渲染的）会交出满页 UI 文字，
            # 而用户看着「下载成功」却读不到一个字。
            # why=gated：页面**打开了**，是要登录/JS，不是站挂了。
            registry.note_site(host, ok=False, why=registry.FAIL_GATED)
            return ""

        # 学一手：这次命中的是什么容器，下次直接用
        hint = webfetch.extract_content_hint(last.get("html") or "")
        registry.note_site(host, ok=True, **({"content_hint": hint} if hint else {}))
        return body

    # ------------------------------------------------------------------
    # 整本
    # ------------------------------------------------------------------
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
    # 抽样校验
    # ------------------------------------------------------------------
    def sample(self, result: BookResult, chapters: list | None = None) -> dict:
        """抽一章正文，并且**自己判定**，不交给基类的默认实现。

        为什么必须覆写：基类的默认 `sample()` 在「单章接口返回空」时会
        返回 `ok=None` —— 那是给单页来源（维基文库 / Gutenberg）留的余地，
        它们本来就没有单章接口，不该被误判。

        但联网发现**是有**单章接口的，返回空只意味着一件事：**抓不到正文**。
        如果照抄基类逻辑，塔读这类正版站（目录页静态可读、正文要登录或
        JS 渲染）会被标成「可读」，用户点进去一个字都看不到 ——
        这正是「别显示可以下载最后假的」要拦住的情形。

        返回里 ok 只有 True / False 两种，没有 None。
        """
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

        # 第 1 章常常是「作品相关 / 版权声明」，第 2 章更像正文
        idx = 1 if len(chapters) > 2 else 0
        try:
            text = self.fetch_chapter(chapters[idx]) or ""
        except Exception as e:  # noqa: BLE001
            # 同 `fetch_chapter`：判据在 `registry.site_fault_why()`，这里只负责记账。
            registry.note_fetch_fail(host_of(result.url), e)
            return sample_error_info(e, t0)

        if not text.strip():
            if deadline_passed():
                return {"ok": None, "chars": 0, "inconclusive": True,
                        "note": "阶段预算用尽（未验完）", "ms": _ms(t0)}
            registry.note_site(host_of(result.url), ok=False, why=registry.FAIL_GATED)
            return {"ok": False, "chars": 0,
                    "note": "目录能打开，但正文抓不到（多半是付费站或 JS 渲染）",
                    "ms": _ms(t0)}

        ok, note = check_content_quality(text)
        if not ok:
            registry.note_site(host_of(result.url), ok=False, why=registry.FAIL_GATED)
        else:
            registry.note_book(
                result.url, title=result.title, author=result.author,
                host=host_of(result.url), intro=result.intro, ok=True)
        return {"ok": ok, "chars": len(text.strip()), "note": note, "ms": _ms(t0)}


def _ms(t0: float) -> int:
    return int((time.time() - t0) * 1000)


__all__ = ["DiscoveredSource"]
