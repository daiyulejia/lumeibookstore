"""反证工具：**故意破坏产品代码**，看测试是不是真的会报红。

为什么要有这个工具
------------------
本项目最高频的坑不是"没写测试"，而是**写了没牙的测试**（已抓到 13+ 次
"看着在测、其实恒真"）。而那种测试只有一种办法能暴露：**破坏一次**产品代码，
看它会不会红。手工做这件事的问题有两个 —— 容易漏（只反证一半）、
容易忘还原（把源码留在被破坏的状态）。

所以把「替换源码 → 跑测试 → 还原 → 报存活项」固化成常驻工具：

  · **存活** = 那条断言没有牙，必须重写。
  · **片段找不到** = 测试与代码已经脱节（改了实现却没更新反证），也必须修。
  · 无论成败都在 `finally` 里还原；退出时再按内容哈希复核一遍，
    确认源码和进来时**逐字节一致**。

用法::

    .venv/Scripts/python.exe tools/mutate.py              # 全部
    .venv/Scripts/python.exe tools/mutate.py toc          # 只跑某一组
    .venv/Scripts/python.exe tools/mutate.py --list       # 只看清单

⚠ **别在 `tools/ship.py` 跑的时候手动跑它** —— 两边都会替换源码。
"""
from __future__ import annotations

import argparse
import atexit
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")

WEB = ROOT / "app" / "webfetch.py"
BASE = ROOT / "app" / "sources" / "base.py"
CONF = ROOT / "app" / "sources" / "configured.py"
ADAP = ROOT / "app" / "sources" / "adapter.py"
SHOT = ROOT / "tools" / "shot.py"
# 品牌层（静态资源）—— 2026-10-15 起也纳入反证。
# ⚠ 这一层原来完全没被反证覆盖：它的失败方式全是**静默**的
#   （文案变长了、JS 不再写那句话、兜底文案和平时不是同一句），
#   而静态检查自己也可能写着恒真的判据。不破坏一次就不知道有没有牙。
ART_JS = ROOT / "app" / "static" / "js" / "art.js"
INDEX_HTML = ROOT / "app" / "static" / "index.html"

# 榜单层（多来源聚合）—— 2026-10-15 纳入反证。
# ⚠ 它的失败方式同样全静默：交错退化成"按来源拼接"、去重失效、
#   某个字段悄悄丢了、来源表漏一项 —— 都不报错，只是榜单悄悄变单薄。
RANKS = ROOT / "app" / "ranks.py"
MAIN = ROOT / "app" / "main.py"
RANKS_VUE = ROOT / "frontend" / "src" / "components" / "RanksPanel.vue"
# 发现页组件（空态里的「去推荐逛逛」就在这里）
DISC_VUE = ROOT / "frontend" / "src" / "components" / "DiscoverPanel.vue"

# 来源库的「目录可能不全」备注 —— 2026-10-15 纳入反证。
# ⚠ 它的失败方式：把"这次没看目录"和"这次看过、目录是全的"混成一个语义，
#   于是**顺手记一笔**的调用会把体检刚写下的警告擦掉；反过来，
#   清警告时若写成 `pop`，合并落盘时又会让旧警告从盘上**复活**。
#   两种都不报错，只表现为"警告该有的时候没有 / 该撤的时候撤不掉"。
REGISTRY = ROOT / "app" / "registry.py"
DISCOVERY = ROOT / "app" / "discovery.py"
# 来源库面板（旧 JS，不经 Vite 构建；改动后要同步推线上静态资源）
SOURCES_JS = ROOT / "app" / "static" / "js" / "sources.js"
# 自有来源搜索链路（学到的模板 → 真的能搜出书）
REGSRC = ROOT / "app" / "sources" / "registry_source.py"
SITELEARN = ROOT / "app" / "sitelearn.py"
# 学站适配（新站推导搜索模板）。2026-11-30：它原来自带一份「搜索间隔」判据，
# 盲区和 sitelearn 那份**不在同一处**（它认方括号不认冒号）。
ADAPTER = ROOT / "app" / "sources" / "adapter.py"
# 引擎的"断开收手"记账 —— 2026-10-15 纳入反证。
# ⚠ 失败方式：`aborted` 只由**采样**一个阶段回答，断开落在扇出/探测/联网
#   阶段时收手明明发生了却报 False。它不报错，只是让真机断连测试
#   变成"取决于掐断落在哪个窗口"的偶发假红。
ENGINE = ROOT / "app" / "engine.py"
# 联网发现（搜索引擎抽候选）—— 2026-11-04 纳入反证。
# ⚠ 失败方式全静默：名额被一个引擎的噪声吃光、桶内不排序、
#   名字截断不说还剩几个 —— 全都只表现为"搜不到"。
WEBSEARCH = ROOT / "app" / "websearch.py"
WEBSEARCH_TEST = ROOT / "tools" / "test_websearch.py"
PARK_TEST = ROOT / "tools" / "test_search_park.py"
# 整站只搜不可读 → 退池（tools/test_content_gate.py）—— 2026-12-24。
# ⚠ 失败方式：只剩「候选=1 可读=0」这一种症状，塔读永远留在池里占名额。
CGATE_TEST = ROOT / "tools" / "test_content_gate.py"
SRCLEDGER_TEST = ROOT / "tools" / "test_registry_ledger.py"
# 「推荐」独立 tab 的接线 —— 2026-10-15 纳入反证。
# ⚠ 失败方式全是静默：导航少一格（手机进不去）、#view-ranks 丢失
#   （切过去白页）、深链不认（分享的链接落到发现页）、点书名不切页
#   （搜索跑完了眼前却什么都没有）。判据在 tools/test_ranks.py P 段。
SHELL_JS = ROOT / "app" / "static" / "js" / "shell.js"
MAIN_JS = ROOT / "app" / "static" / "js" / "main.js"
DISCOVER_JS = ROOT / "app" / "static" / "js" / "discover.js"
RANKS_JS = ROOT / "app" / "static" / "js" / "ranks.js"
APP_CSS = ROOT / "app" / "static" / "css" / "app.css"

TOC_TEST = ROOT / "tools" / "test_toc_full.py"
# 正文选块（2026-12-20）：名字带 content 的 211 字广告块 vs 5109 字正文。
PICK_TEST = ROOT / "tools" / "test_content_pick.py"
# 目录识别 + 联网账本（`web_ledger` 的 `拒=` 那一格在这里验）。
ANCHOR_TEST = ROOT / "tools" / "test_toc_anchor.py"
SAVE_TEST = ROOT / "tools" / "test_adapt_save.py"
LAUNCH_TEST = ROOT / "tools" / "test_chrome_launcher.py"
DIRECT_TEST = ROOT / "tools" / "test_adapt_direct.py"
MOTION_TEST = ROOT / "tools" / "test_motion.py"
RANKS_TEST = ROOT / "tools" / "test_ranks.py"
OFFTOPIC_TEST = ROOT / "tools" / "test_offtopic.py"
REGISTRY_TEST = ROOT / "tools" / "test_registry.py"
# 联网来源（`app/sources/web.py`）—— 2026-12-14 纳入反证。
# ⚠ 失败方式全静默：库里命中一条 404 就把整轮引擎关掉，日志只写
#   `联网核=-`（"-"= 没跑过），读起来与"本地够用、不必联网"一模一样。
WEBSRC = ROOT / "app" / "sources" / "web.py"
# 夜间复核的终点 + 站点限速（tools/test_reverify.py）—— 2026-11-12。
# ⚠ 失败方式：6 个站每夜 3 轮、36+ 请求、零结论，日志写着"没结论 6"，
#   看起来像"这批站有点怪"，实际是**判据自己没有终点**，外加把站点的
#   「搜索间隔 30 秒」提示页当成了"请求失败"。
REVERIFY_TEST = ROOT / "tools" / "test_reverify.py"
REGSRC_TEST = ROOT / "tools" / "test_registry_source.py"
# 源熔断（含「源自己吞了异常也要熔断」，见 app/sources/base.py::note_error）
HEALTH_TEST = ROOT / "tools" / "test_source_health.py"
# 启动横幅的编码加固（2026-11-13）—— Windows GBK 控制台下 `⇄` 会打死进程，
# Linux 上永远复现不出来，只能靠这条判据守着。
RUN_PY = ROOT / "run.py"
STARTUP_TEST = ROOT / "tools" / "test_startup_encoding.py"
# 熔断器本体（冷却退避 + 跨重启落盘）
HEALTH_PY = ROOT / "app" / "sourcehealth.py"
# 源自己的墙钟上限（tools/test_source_budget.py）
WIKI = ROOT / "app" / "sources" / "wikisource.py"
BUDGET_SRC_TEST = ROOT / "tools" / "test_source_budget.py"
# 正文抽样判据（tools/test_sample_truth.py）—— 2026-12-15。
# ⚠ 失败方式全静默：空壳章节页 / 预算截断都落到 ok=None，被 readable 当可读，
#   日志写 `可读=4 正文=真2/未验2` 读起来像 4 本都验过。
SAMPLE_TEST = ROOT / "tools" / "test_sample_truth.py"
# wyshu 是第二条「没有自带上限」的源 —— 建索引 8 次 + 拼音兜底 8 次
# 串行无上限，卡住时能把整轮搜索拖满 20s（见 tools/test_source_budget.py ⑥~⑩）
WYSHU = ROOT / "app" / "sources" / "wyshu.py"
WIKISOURCE = ROOT / "app" / "sources" / "wikisource.py"
KUNNU8 = ROOT / "app" / "sources" / "kunnu8.py"
# 收手判据不许被噪声骗（tools/test_search_recall.py）
RECALL_TEST = ROOT / "tools" / "test_search_recall.py"
# 目录识别：slug 章节 id / 散文集目录（tools/test_toc_anchor.py）
TOC_ANCHOR_TEST = ROOT / "tools" / "test_toc_anchor.py"
# 3~7 章短书目（tools/test_short_toc.py）—— 2026-12-22 复盘《繁花》。
SHORT_TOC_TEST = ROOT / "tools" / "test_short_toc.py"
DISCOVERY = ROOT / "app" / "discovery.py"
# 自有来源（学到的模板 → 真的能搜出书）
REGISTRY_SOURCE = ROOT / "app" / "sources" / "registry_source.py"
FALLBACK_TEST = ROOT / "tools" / "test_discover_fallback.py"
LEDGER_TEST = ROOT / "tools" / "test_search_ledger.py"
# 联网核实的账目（tools/test_discover_async.py 第 4 组）—— 「超预算」那条
# ⚠ 失败方式：日志只剩「超预算」半句话，复盘分不清"全核完了只是都不可用"
#   和"还有 N 个压根没核"，两者处置相反。
DISCOVER_ASYNC_TEST = ROOT / "tools" / "test_discover_async.py"
# 搜索总预算 + 搜索账目（tools/test_engine_budget.py）
BUDGET_TEST = ROOT / "tools" / "test_engine_budget.py"
# 抓取层「一次失败只许发一枪」（tools/test_fetch_cooldown.py）—— 2026-12-06。
# ⚠ 失败方式全是"慢"和"读不了"：连接失败后还重试、冷却只在入口查一次。
#   不报错、不崩，一天里只表现为某本书 `可读=0` 且耗时 27 秒。
FETCH_TEST = ROOT / "tools" / "test_fetch_cooldown.py"
REL_TEST = ROOT / "tools" / "test_relevance.py"
RELEVANCE = ROOT / "app" / "relevance.py"
# HTTP 客户端复用（tools/test_http_client.py）
UTILS = ROOT / "app" / "utils.py"
HTTP_TEST = ROOT / "tools" / "test_http_client.py"
# 学站吞吐（tools/test_registry.py 的「学站吞吐」组）
DISCOVERY = ROOT / "app" / "discovery.py"
# 可搜源「是不是真的在按关键词搜」（tools/test_search_trust.py）
TRUST_TEST = ROOT / "tools" / "test_search_trust.py"
# 上线链条本身（tools/test_ship_chain.py）—— 破坏的是"上线动作"而不是产品。
# ⚠ 这一组是"判据的判据"：清单漏项、突变脱节、推送丢失，三者都表现为
#   "所有测试绿、该做的事没做"。改 ship.py 时顺手验一下它还有没有牙。
SHIP_PY = ROOT / "tools" / "ship.py"
CHAIN_TEST = ROOT / "tools" / "test_ship_chain.py"

# 同一个查询的**在飞**请求合并（tools/test_search_flight.py）
FLIGHT = ROOT / "app" / "searchflight.py"
FLIGHT_TEST = ROOT / "tools" / "test_search_flight.py"
# 榜单定时任务的「撞预算收手」账本 —— 2026-11-15 纳入反证。
# ⚠ 这个文件**早就存在、断言也写得不差，但一直没登记进 ship 的 STATIC_SUITES**
#   → 每天都不跑，等于不存在。今天补登记，连同这套反证一起钉住。
SCHED_TEST = ROOT / "tools" / "test_sched.py"
RANKS_REFRESH_TEST = ROOT / "tools" / "test_ranks_refresh.py"
SITELEARN_TEST = ROOT / "tools" / "test_sitelearn.py"
# 定时刷新那一层（`run_once` 的账目）
SCHED = ROOT / "app" / "sched.py"
# 「我们自己的限流冷却」被当成「源挂了」（tools/test_self_throttle.py）——
# 2026-11-16。⚠ 失败方式：冷却期内每次搜索记一次失败 → 熔断 5 分钟 >
# 冷却 2 分钟 → 一个健康的站被自己的保护机制越封越久，且日报写"这个站坏了"。
THROTTLE_TEST = ROOT / "tools" / "test_self_throttle.py"
ERRORS = ROOT / "app" / "errors.py"
# 「这次失败该记谁的账」+「越线之后能不能回来」（tools/test_site_fault.py）——
# 2026-11-17。⚠ 失败方式：把我方限流记成站挂了 → 可搜源单向缩水；
# 越过死亡线即永久冻结（`down == 2*ok+1`）→ 缩到 0 之后没有自动化能找回来。
SITE_FAULT_TEST = ROOT / "tools" / "test_site_fault.py"
# 「同一个页面/目录被并发抓 N 遍」（tools/test_page_flight.py）—— 2026-11-23。
# ⚠ 反证要点：单飞**退化成缓存**是最像"修好了"的坏法（所有合并断言都绿），
#   所以专门有一条「跑完不摘牌」的突变，靠"下一次必须重跑"那条反向判据抓它。
PAGE_FLIGHT_TEST = ROOT / "tools" / "test_page_flight.py"
# 反证工具**自己**的残留还原（tools/test_ship_chain.py 的「残留」组）。
# ⚠ 这条是"判据的判据"：它坏了的表现是别的测试莫名基线红，而它自己不报错。
MUTATE_SELF = ROOT / "tools" / "mutate.py"


@dataclass
class Mutation:
    group: str
    name: str          # 破坏了什么（说实话，别美化）
    path: Path
    old: str
    new: str
    test: Path

    @property
    def why(self) -> str:
        return self.name


MUTATIONS: list[Mutation] = [
    # ---------------- 目录/正文读不全（tools/test_toc_full.py）----------------
    Mutation("toc", "`_page_variant` 不剥已有的 `_N`（从续页出发套娃成 `_1_1`）",
             WEB,
             'return f"{m.group(1)}_{n}{m.group(3)}"',
             'return f"{m.group(1)}_{n}{m.group(2)}"',
             TOC_TEST),
    Mutation("toc", "续页只认 `_1.._6`（等于允许往回拼 / 拼自己）",
             WEB,
             "for k in range(cur_n + 1, cur_n + 7):",
             "for k in range(1, 7):",
             TOC_TEST),
    Mutation("toc", "拼到更多章节却仍不完整时，把刚拼到的丢掉（旧行为）",
             WEB,
             "        toc, base = merged, m_url\n",
             "        toc, base = toc, base\n",
             TOC_TEST),
    Mutation("toc", "跟页全失败时保持沉默（不告诉用户『可能不全』）",
             WEB,
             "    if still or partial:\n"
             '        return toc, base, why2 or why or "这份目录可能不完整，只含部分章节"\n'
             '    return toc, base, ""',
             '    return toc, base, ""',
             TOC_TEST),
    Mutation("toc", "判据 C 不认『章号在前』的写法（只认关键词在前）",
             WEB,
             '    re.compile(r"第\\s*(\\d{1,5})\\s*[章节][^第\\n]{0,16}?(?:最新章节|最新更新)"),',
             "",
             TOC_TEST),
    Mutation("toc", "生僻字替换门槛提到 99（几乎不替换）",
             BASE,
             "_subst_min = 3",
             "_subst_min = 99",
             TOC_TEST),
    # ⚠ 2026-11-30：这一条**已退休**（原来打的是 `adapter._SEARCH_COOLDOWN_RE`
    #   少写收括号）。那份正则已经不在了 —— 学站适配改成调
    #   `sitelearn.throttle_wait()`，同一个语义（"收括号必须可选匹配"）由
    #   `[限速判据] 唯一实现丢了方括号写法` 覆盖，留着这条只会变成脱节噪声。
    #   注意：这不是"靶点找不到就删"，是"靶点搬家了、新家已有等价靶点"——
    #   原用例（tools/test_toc_full.py G 段的反证 G1）仍然保留，它验的是那个
    #   正则写法本身的性质，不依赖它挂在哪个模块。
    Mutation("toc", "「搜索间隔」正则少写收括号（历史 bug：永匹配不上）",
             SITELEARN,
             r"[^0-9]{0,8}(\d{1,3})\s*[】\]）)]?\s*秒",
             r"[^0-9]{0,8}(\d{1,3})\s*秒",
             TOC_TEST),
    Mutation("toc", "`page_url` 不剥已有的 `_N`（从续页拼出 `_1_2`）",
             BASE,
             '    m = re.match(r"^([\\s\\S]*?)(?:_(\\d+))?(\\.[a-z]+)$", url or "", re.I)\n'
             "    if not m:\n"
             "        return None\n"
             '    return f"{m.group(1)}_{n}{m.group(3)}"',
             '    m = re.match(r"^([\\s\\S]*)(\\.[a-z]+)$", url or "", re.I)\n'
             "    if not m:\n"
             "        return None\n"
             '    return f"{m.group(1)}_{n}{m.group(2)}"',
             TOC_TEST),
    Mutation("toc", "续页只走模板式，丢掉声明式兜底",
             CONF,
             "u = webfetch.reading_next_url(cur_html, cur_url) or page_url(cur_url, n + 1)",
             "u = page_url(cur_url, n + 1)",
             TOC_TEST),
    Mutation("toc", "续页只走声明式，丢掉模板式（`(x/y)页` 的站就残了）",
             CONF,
             "u = webfetch.reading_next_url(cur_html, cur_url) or page_url(cur_url, n + 1)",
             "u = webfetch.reading_next_url(cur_html, cur_url)",
             TOC_TEST),
    Mutation("toc", "续页不判『内容没变』（页码越界会把同一页拼 N 遍）",
             CONF,
             "            if not key or key in seen:\n                break",
             "            if not key:\n                break",
             TOC_TEST),
    # 2026-12-21：mele6 移动页用 `<a rel="next" href="…_2.html">下一页</a>` 声明续页
    # （没有 JS 变量）→ 只认 JS 变量时每章只取到第 1/2 页，且静默。
    Mutation("toc", "续页只认 JS 变量、不认锚点（锚点声明的站每章丢后半）",
             WEB,
             '    for raw in _ANCHOR_HREF_RE.findall(html or ""):\n'
             '        u = urljoin(base_url, raw.strip()).split("#")[0].rstrip("/")\n'
             "        if u in want:\n"
             "            return want[u]",
             '    for raw in []:\n'
             '        u = urljoin(base_url, raw.strip()).split("#")[0].rstrip("/")\n'
             "        if u in want:\n"
             "            return want[u]",
             TOC_TEST),
    Mutation("toc", "`_merge_paged` 撞页数上限也不标 pending（静默截断）",
             WEB,
             "    more = _next_page_url(cur_html, cur_base, org)\n"
             "    if more:\n"
             "        pending = True",
             "    more = _next_page_url(cur_html, cur_base, org)\n"
             "    if False:\n"
             "        pending = True",
             TOC_TEST),
    # ---- 2026-11-22：长书只下到前 100 章（三种分页形状一个都不认）----
    Mutation("toc", "分页只认同模板（`_2` / `/2/` / `index_2.html` 全不认）",
             WEB,
             "    pages = _paged_siblings(html, base_url, origin)\n"
             "    if pages:\n"
             "        return pages[min(pages)]",
             "    pages = _paged_siblings(html, base_url, origin)\n"
             "    if False:\n"
             "        return pages[min(pages)]",
             TOC_TEST),
    Mutation("toc", "「最新九章」和「章节目录」不分开（第 101 章被挤到书末）",
             WEB,
             "    return best, latest",
             "    return full, []",
             TOC_TEST),
    Mutation("toc", "下载时也用核实阶段的 3 页预算（只交付全书 1/10）",
             WEB,
             "        budget=TOC_MERGE_FULL_PAGES if full else TOC_MERGE_PAGES,",
             "        budget=TOC_MERGE_PAGES,",
             TOC_TEST),
    Mutation("toc", "下载直接吃核实阶段那份残目录缓存",
             DISCOVERY,
             '                if not (full and old.get("toc_pending")):',
             "                if True:",
             TOC_TEST),
    Mutation("toc", "探测也跟分页到底（一个候选吃掉整个搜索预算）",
             BASE,
             "            # 只取\"够判定\"的那份目录，不跟分页到底（见 read_toc）。\n"
             "            chapters = self.read_toc(result)",
             "            # 只取\"够判定\"的那份目录，不跟分页到底（见 read_toc）。\n"
             "            chapters = self.get_chapters(result)",
             TOC_TEST),
    Mutation("toc", "配置源正则一读就收手（看着完整就不再跟分页）",
             CONF,
             "        if len(merged) <= len(chapters):\n"
             "            return chapters, toc_note",
             "        return chapters, toc_note",
             TOC_TEST),
    Mutation("toc", "配置源丢掉「还有几页没跟完」的提示（不全=- 假的完整）",
             CONF,
             "            for i, c in enumerate(merged, 1)\n"
             "        ], toc_note",
             "            for i, c in enumerate(merged, 1)\n"
             '        ], ""',
             TOC_TEST),
    Mutation("toc", "配置源 _load_detail 不回传目录提示（中间层吞掉）",
             CONF,
             '        return {"title": title, "author": author, "chapters": chapters,\n'
             '                "chapter_note": chapter_note}',
             '        return {"title": title, "author": author, "chapters": chapters,\n'
             '                "chapter_note": ""}',
             TOC_TEST),
    Mutation("toc", "配置源 read_toc/get_chapters 不把目录提示挂到结果上",
             CONF,
             "        if note and not result.chapter_note:\n"
             "            result.chapter_note = note",
             "        if False:\n"
             "            result.chapter_note = note",
             TOC_TEST),
    Mutation("toc", "自有来源 read_toc 丢掉目录不全提示（只有 web 那条路看得见）",
             REGSRC,
             '        if data.get("chapter_note") and not result.chapter_note:\n'
             '            result.chapter_note = str(data["chapter_note"])',
             '        if False:\n'
             '            result.chapter_note = str(data["chapter_note"])',
             TOC_TEST),
    Mutation("toc", "库命中丢掉存下来的「目录可能不全」警告",
             DISCOVERY,
             '        if b.get("note"):\n'
             '            r.chapter_note = str(b["note"])',
             '        if False:\n'
             '            r.chapter_note = str(b["note"])',
             TOC_TEST),
    Mutation("toc", "「目录可能不全」只写日志、不写进用户看得见的那一步",
             ADAP,
             '               (f"用你给的那一页（{len(d_html)} 字节 · {len(d_toc)} 章）" if same_page\n'
             '                else f"用你给的那一章的目录页（{len(d_html)} 字节 · {len(d_toc)} 章）")\n'
             '               + (f" —— {d_toc_note}" if d_toc_note else ""))',
             '               (f"用你给的那一页（{len(d_html)} 字节 · {len(d_toc)} 章）" if same_page\n'
             '                else f"用你给的那一章的目录页（{len(d_html)} 字节 · {len(d_toc)} 章）"))',
             TOC_TEST),
    Mutation("toc", "`upgrade_toc` 忽略 pending（把被自己停下当完整目录）",
             WEB,
             "        if pending:\n"
             '            return toc, base, m_why or "这个站的目录分了页，还有几页没跟完，可能只含部分章节"\n',
             "",
             TOC_TEST),
    # 2026-12-31：配置源 fast 目录不缓存 → verify 刚爬完 3 页分页，抽样又爬一遍
    # → 4.5s 单本抽样预算被重爬吃光，「阶段预算用尽（未验完）」。
    Mutation("toc", "配置源 fast 目录不回缓存（verify→sample 同一轮重爬一遍）",
             CONF,
             "        data = self._fast_detail(result)\n"
             '        if data.get("title"):',
             "        data = self._load_detail(result, fast=True)\n"
             '        if data.get("title"):',
             TOC_TEST),
    Mutation("toc", "配置源 fast 目录写进整本缓存（下载拿到只跟 3 页的残目录）",
             CONF,
             '            f"tocfast:{self.name}:{result.url}",',
             '            f"toc:{self.name}:{result.url}",',
             TOC_TEST),

    # ---------------- Chrome 启动器（tools/test_chrome_launcher.py）----------------
    # ⚠ 这条要**复现旧代码的判断顺序**（先看进程活不活、再看端口文件），
    #   不是单纯改个常量 —— 只把 GRACE 调小是**没有牙**的：端口文件已经在
    #   第一轮循环里被读到了，根本走不到那个分支（被 mutate 自己抓出来过）。
    Mutation("chrome", "先判『启动器活着吗』再看端口文件（Chrome 155 detach → 全红）",
             SHOT,
             "    while time.time() < deadline:\n"
             "        try:\n"
             "            with open(port_file, \"r\", encoding=\"utf-8\") as f:",
             "    while time.time() < deadline:\n"
             "        if proc.poll() is not None:\n"
             "            raise SystemExit(f\"Chrome 起来就退了（exit={proc.returncode}）\")\n"
             "        try:\n"
             "            with open(port_file, \"r\", encoding=\"utf-8\") as f:",
             LAUNCH_TEST),

    # ---------------- sites.json 落盘（tools/test_adapt_save.py）----------------
    Mutation("save", "读不出本地站点表也照写（把整份配置改写成一条）",
             ADAP,
             "    if LOCAL_SITES.exists():",
             "    if False:",
             SAVE_TEST),
    Mutation("save", "不检查结构（`{whatever:1}` 也会被覆盖成 sites 列表）",
             ADAP,
             '        if not isinstance(data, dict) or not isinstance(data.get("sites"), list):',
             "        if False:",
             SAVE_TEST),
    Mutation("save", "不用原子写（退回先清空再写的 `write_text`）",
             ADAP,
             "        _atomic_write_text(\n"
             '            LOCAL_SITES, json.dumps(data, ensure_ascii=False, indent=2)\n'
             "        )",
             "        LOCAL_SITES.write_text(\n"
             '            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"\n'
             "        )",
             SAVE_TEST),
    Mutation("save", "运行时站点写回 `app/`（部署一覆盖，用户加的站就没了）",
             ADAP,
             "        _atomic_write_text(\n"
             "            LOCAL_SITES, json.dumps(data, ensure_ascii=False, indent=2)\n",
             "        _atomic_write_text(\n"
             "            CONFIG_FILE, json.dumps(data, ensure_ascii=False, indent=2)\n",
             SAVE_TEST),
    Mutation("save", "加载端只读内置站点表（用户加的站看不见）",
             CONF,
             "    for cfg in _read_sites(CONFIG_FILE) + _read_sites(LOCAL_FILE):",
             "    for cfg in _read_sites(CONFIG_FILE):",
             SAVE_TEST),
    Mutation("save", "同名时内置赢（把用户在向导里改过的盖回去）",
             CONF,
             "    for cfg in _read_sites(CONFIG_FILE) + _read_sites(LOCAL_FILE):",
             "    for cfg in _read_sites(LOCAL_FILE) + _read_sites(CONFIG_FILE):",
             SAVE_TEST),
    Mutation("save", "同名不覆盖而是一直追加（站点列表越滚越长）",
             ADAP,
             '    sites = [s for s in sites if not (isinstance(s, dict) and s.get("name") == cfg["name"])]',
             "    sites = list(sites)",
             SAVE_TEST),

    # ---- 适配向导的「责任划分」：用户只管粘地址，剩下我来兜 ----
    Mutation("direct", "用户给章节页时，先「就当它是书页」（把章节页认成书页）",
             ADAP,
             "        direct = (\n"
             "            _detail_via_chapter(given_url, given_html, ad)\n"
             "            or _detail_via_page(given_url, given_html)\n"
             "        )",
             "        direct = (\n"
             "            _detail_via_page(given_url, given_html)\n"
             "            or _detail_via_chapter(given_url, given_html, ad)\n"
             "        )",
             DIRECT_TEST),
    Mutation("direct", "顺着「目录」入口跳时不再判『入口是我上一级』（书页也乱跳）",
             ADAP,
             "        if not _is_under(given_url, target):\n"
             "            continue      # 入口不是我上一级 → 我多半本来就是书页，别乱跳",
             "        if not target:\n"
             "            continue",
             DIRECT_TEST),
    Mutation("direct", "样例/质量判定用未收口的原文（用户看到反爬生僻字）",
             ADAP,
             '    shown = tidy_content(strip_page_mark(text), probe_ch["title"])',
             "    shown = strip_page_mark(text)",
             DIRECT_TEST),
    Mutation("direct", "直接路径不再顺手认搜索结果结构（来源等于没有搜索）",
             ADAP,
             "            s_pat, s_items = _pick_best_link_pattern(\n"
             "                s_html, SEARCH_ITEM_PATTERNS, min_hits=5, chapterish=False\n"
             "            )",
             "            s_pat, s_items = \"\", []",
             DIRECT_TEST),
    Mutation("direct", "试搜一律用向导默认关键词（站里没那本书就判成『没搜索』）",
             ADAP,
             "    probe_kw = book_title or keyword",
             "    probe_kw = keyword",
             DIRECT_TEST),
    Mutation("direct", "拿到试搜页后又重打一次搜索（白白多撞一次限速）",
             ADAP,
             "            if not _looks_like_search_result(s_html, keyword):\n"
             "                s_html, _ = _search_fetch(s_url, s_data)",
             "            s_html, _ = _search_fetch(s_url, s_data)",
             DIRECT_TEST),

    # ---- 品牌层（静态资源）：文案 / 轮换 / 兜底 ----
    Mutation("brand", "首页短句池里塞一句超长的（用户说过『不要太长』）",
             ART_JS,
             '  "书中自有草木香",',
             '  "书中自有草木香，一盏灯下读旧书，窗外风来的时候正好翻到那一页",',
             MOTION_TEST),
    Mutation("brand", "rotateHeroArt 不再把短句写进气泡（池子变死代码）",
             ART_JS,
             '    const line = heroLineFor();\n'
             '    if (line) say.textContent = line;',
             '    const line = heroLineFor();\n'
             '    if (line) say.dataset.line = line;',
             MOTION_TEST),
    Mutation("brand", "index.html 的兜底短句改成池子外的文案（两种气质）",
             INDEX_HTML,
             '<span class="lu-say">书中自有草木香</span>',
             '<span class="lu-say">噜噜噜噜噜</span>',
             MOTION_TEST),

    # ------------- 榜单多来源聚合（tools/test_ranks.py）--------------
    # 这一组的共同点：全是"按一个网站抓"时代留下的写法，改回去**不报任何错**，
    # 只是榜单悄悄退回单一来源 —— 正是用户说的"太单薄"。
    Mutation("ranks", "多来源按顺序拼接，不再交错（旧写法：extend + 截断）",
             RANKS,
             "    return _interleave(buckets, MAX_ITEMS)",
             "    return [x for b in buckets for x in b][:MAX_ITEMS]",
             RANKS_TEST),
    Mutation("ranks", "只抓声明的头 3 个来源（第 4 个声明了却从不去抓）",
             RANKS,
             '    srcs = [s for s in _SOURCES if kind in s["kinds"]]',
             '    srcs = [s for s in _SOURCES if kind in s["kinds"]][:3]',
             RANKS_TEST),
    Mutation("ranks", "结果按**完成顺序**拼桶（名次随响应快慢跳，不报错）",
             RANKS,
             "            buckets = [got.get(i, []) for i in range(len(srcs))]",
             "            buckets = list(got.values())",
             RANKS_TEST),
    Mutation("ranks", "跨来源去重失效（同一本书出现两次）",
             RANKS,
             "            if not key or key in seen:",
             "            if not key:",
             RANKS_TEST),
    Mutation("ranks", "书名归一化形同虚设（《斗破苍穹》与斗破苍穹算两本）",
             RANKS,
             "    s = re.sub(r'[《》「」【】\\s·・.。、,，:：!！?？\\'\"“”‘’()（）\\[\\]\\-—_~～]', \"\", s or \"\")",
             "    s = (s or \"\").strip()",
             RANKS_TEST),
    Mutation("ranks", "xbiquge 按 `</dd>` 逐条切（把「作者：」那一行当成一本书）",
             RANKS,
             '    for chunk in re.split(r"<dd\\s*>\\s*<h3\\s*>", html)[1:]:',
             '    for chunk in re.split(r"</dd>", html)[1:]:',
             RANKS_TEST),
    Mutation("ranks", "xbiquge 不剥书名的 `[分类]` 前缀",
             RANKS,
             '        cat_m = re.match(r"^\\[([^\\]]{1,6})\\]\\s*(.*)$", raw)',
             "        cat_m = None",
             RANKS_TEST),
    Mutation("ranks", "xbiquge 假定每个榜单页的书名都带 `[分类]` 前缀（分类榜会整页空）",
             RANKS,
             '        cat_m = re.match(r"^\\[([^\\]]{1,6})\\]\\s*(.*)$", raw)',
             '        cat_m = re.match(r"^\\[([^\\]]{1,6})\\]\\s*(.*)$", raw)\n'
             '        if not cat_m:\n'
             '            continue',
             RANKS_TEST),
    Mutation("ranks", "xbiquge 悄悄丢掉更新时间字段",
             RANKS,
             '            "updated": _clean(up.group(1)) if up else "",',
             '            "updated": "",',
             RANKS_TEST),
    Mutation("ranks", "xbqg5200 把分类塞进 status（前端会当成『连载/完结』）",
             RANKS,
             '            "category": cat_m.group(1) if cat_m else "",\n'
             '            "words": "",\n'
             '            "updated": "",\n'
             '            "status": "",\n'
             '            "kind": kind,',
             '            "category": cat_m.group(1) if cat_m else "",\n'
             '            "words": "",\n'
             '            "updated": "",\n'
             '            "status": cat_m.group(1) if cat_m else "",\n'
             '            "kind": kind,',
             RANKS_TEST),
    Mutation("ranks", "xbqg5200 的 li 用全等 class 匹配（站点改哈希就整页解析不出）",
             RANKS,
             'r\'<li[^>]*class="[^"]*\\blist-group-item\\b[^"]*"[^>]*>([\\s\\S]*?)</li>\', html',
             'r\'<li[^>]*class="list-group-item item-34e68100"[^>]*>([\\s\\S]*?)</li>\', html',
             RANKS_TEST),
    Mutation("ranks", "xbqg5200 的 url 不拼站点域名（相对地址直接透出）",
             RANKS,
             '            "url": "https://www.xbqg5200.com" + href if href.startswith("/") else href,',
             '            "url": href,',
             RANKS_TEST),
    Mutation("ranks", "周榜的来源被漏掉（目录里有标签却没人供数据）",
             RANKS,
             '    {\n'
             '        "key": "xbiquge-week", "display": "xbiquge.info",\n'
             '        "url": "https://www.xbiquge.info/top/week_0_1.html",\n'
             '        "parser": parse_xbiquge,\n'
             '        "kinds": {"weekvisit"},\n'
             '    },\n',
             "",
             RANKS_TEST),
    Mutation("ranks", "/api/ranks 不再返回 sources（页脚『综合 N 个站点』退化成老文案）",
             MAIN,
             '        "sources": srcs,',
             '        "sources": [],',
             RANKS_TEST),
    Mutation("ranks", "Vue 色相表少一项（与降级 JS 那份不一致）",
             RANKS_VUE,
             "const HUE = { allvisit: 22, weekvisit: 315, allvote: 350",
             "const HUE = { allvisit: 22, allvote: 350",
             RANKS_TEST),

    # ------------- 榜单来源「抓到了」≠「抓到了东西」（tools/test_ranks.py U 组）------
    # 2026-12-01：384g.com 整站改版后解析恒为 0 条，而 `_note_ok()` 在解析前
    # 就按 HTTP 200 把它记成健康 → 170 轮 845 行零产出、收尾账永远是
    # 「成功 7 / 失败 0」、页脚永远写「综合 4 个站」。
    # 这一组钉的是"这笔账记在哪儿、门槛多少、怎么回来、怎么落盘"。
    Mutation("ranksyield", "产出账改记「HTTP 有没有拿到」（= 今天这个 bug 本身）",
             RANKS,
             '    _note_yield(src["key"], kind, len(items))',
             '    _note_yield(src["key"], kind, 1 if html else 0)',
             RANKS_TEST),
    Mutation("ranksyield", "零产出门槛拔到 99999 分钟（永远判不出「长期」）",
             RANKS,
             "YIELD_DEAD_MIN = 90.0",
             "YIELD_DEAD_MIN = 99999.0",
             RANKS_TEST),
    Mutation("ranksyield", "出条也不清零点（只进不出，源永远回不来）",
             RANKS,
             '        if n > 0:\n            rec["since"] = 0.0',
             '        if n > 0:\n            rec["since"] = rec["since"] or now',
             RANKS_TEST),
    Mutation("ranksyield", "有效来源不看零产出（页脚继续把死源当卖点）",
             RANKS,
             '    return [s["display"] for s in _SOURCES\n'
             '            if kind in s["kinds"] and s["key"] not in dead]',
             '    return [s["display"] for s in _SOURCES\n'
             '            if kind in s["kinds"]]',
             RANKS_TEST),
    Mutation("ranksyield", "产出账不落盘（每次重启 streak 清零，门槛永远攒不够）",
             RANKS,
             '            payload[_YIELD_KEY] = {k: dict(v) for k, v in _YIELD.items()}',
             '            payload[_YIELD_KEY] = {}',
             RANKS_TEST),

    # ------------- 长期零产出必须「停手」（tools/test_ranks.py V）-------------
    # 2026-12-04：`ranks.blank` 把 384g 报了 2830 分钟，而它每 30 分钟仍被
    # 按 5 个类目各打一次（≈240 请求/天、零收益）。判据**报得出、处置没做**——
    # 这跟 11-27「记了 58 次、全仓零读取」是同一个母题的镜像形态：
    # 那边是没人读，这边是没人执行。"判中"等于没判。
    Mutation("零产出停手", "停手判据拆掉（回到每轮都白打 = 今天这个 bug 本身）",
             RANKS,
             '    held_min = _probe_hold(src["key"])',
             '    held_min = None',
             RANKS_TEST),
    Mutation("零产出停手", "不看「已零产出多久」就停手（抖一次就把能活的源打死）",
             RANKS,
             "        if dead_min < YIELD_DEAD_MIN:",
             "        if False:",
             RANKS_TEST),
    Mutation("零产出停手", "到了探测间隔也不放行（永久拉黑，源永远回不来）",
             RANKS,
             "        if held_min >= YIELD_PROBE_MIN:",
             "        if False:",
             RANKS_TEST),
    Mutation("零产出停手", "停手只写 debug（= 沉默地收手，复盘时看不见）",
             RANKS,
             '        _log.info("%s 长期零产出 %d 分钟，%s 这一轮不重试"',
             '        _log.debug("%s 长期零产出 %d 分钟，%s 这一轮不重试"',
             RANKS_TEST),
    Mutation("零产出停手", "「我们不问」记成「抓失败了」（五类榜全挂的假警报）",
             RANKS,
             '                return "hold"       # type: ignore[return-value]',
             "                return False",
             RANKS_TEST),
    Mutation("零产出停手", "账本去掉 `零产出跳过=`（停手了但账上读不出来）",
             RANKS,
             '        零产出跳过=_v(rep.get("held")),',
             '        # 零产出跳过=_v(rep.get("held")),',
             RANKS_TEST),
    # 2026-12-05：门槛改成了分钟，**放行却还是按类目各判一次**（12-01 的同一个单位错误）。
    # 384g 供 5 个类目、刷新 3 类并发 → 一个间隔放行 2 次，实测 2 个请求。
    Mutation("零产出停手", "放行不写占位（一个源按类目各放行一次 = 今天这个 bug 本身）",
             RANKS,
             '            rec["at"] = now             # 占位：这个间隔只放行**一个**类目',
             "            pass                        # 占位拆掉",
             RANKS_TEST),
    Mutation("零产出停手", "账本只写类目数、丢掉源次数（省了 5 个请求，账上写 0）",
             RANKS,
             '        零产出停源=_v(rep.get("held_sources")),',
             '        # 零产出停源=_v(rep.get("held_sources")),',
             RANKS_TEST),


    # ------------- 定时刷新的账必须进 app.log（tools/test_sched.py F / test_ranks.py ⑤）------
    # 2026-12-02：本机实例 216 轮刷新，`logs/app.log` 里 `[ranks]/[sched]` **0 行**、
    # `ranks.refresh` **0 条** —— 218 行「榜单刷新完成」全在
    # `logs/server-2026-11-27.log`（serve.py 重定向的原始 stdout）。
    # 旧判据用 `redirect_stdout` 断言，只证明"喊了"，不证明"留了档"。
    # 这一组钉的是：账**必须**走那唯一一份实现，且两个入口都得调。
    Mutation("刷新账", "定时线程退回 print（= 今天这个 bug 本身）",
             SCHED,
             '            _rk.log_summary(rep, source="sched")',
             '            print(f"  [sched] 榜单刷新完成：成功 {rep[\'ok\']}")',
             SCHED_TEST),
    Mutation("刷新账", "账本去掉「触发」字段（分不清是定时还是手动）",
             RANKS,
             "        触发=source,",
             "        # 触发=source,",
             RANKS_TEST),
    Mutation("刷新账", "事件名改成 ranks.summary（口径漂移，grep 不到）",
             RANKS,
             '        _log, "ranks.refresh",',
             '        _log, "ranks.summary",',
             RANKS_TEST),
    Mutation("刷新账", "手动接口不记账（只剩定时那一个入口有账）",
             MAIN,
             '    _rk.log_summary(rep, source="api")',
             '    pass  # 账本被拆走',
             RANKS_TEST),

    # ------------- 非小说站拦截（tools/test_offtopic.py）--------------
    # ⚠ 这一组之前**一条反证都没有**（漏项）。它的失败方式全是静默的：
    #   漫画/音乐站混在候选池里、轻小说站被误清掉、判据能匹配空串 ——
    #   都不报错，只表现为"搜索里混进一堆给不出书的站"或者"某个小说站
    #   用着用着就不见了"。
    Mutation("offtopic", "判据表里混进「动漫」（哔哩轻小说这类站被清掉）",
             REGISTRY,
             r'r"漫画|漫畫|音乐|音樂|影视|电影|剧集|视频|壁纸|写真|"',
             r'r"漫画|动漫|漫畫|音乐|音樂|影视|电影|剧集|视频|壁纸|写真|"',
             OFFTOPIC_TEST),
    Mutation("offtopic", "漫画/音乐站完全不判（旧行为，它们继续占着候选位）",
             REGISTRY,
             r'r"漫画|漫畫|音乐|音樂|影视|电影|剧集|视频|壁纸|写真|"',
             r'r""',
             OFFTOPIC_TEST),
    Mutation("offtopic", "只看 host 不看站名（教程站/漫画站全放回来）",
             REGISTRY,
             '    return bool(_OFFTOPIC_NAME_RE.search(str(site.get("name") or "")))',
             "    return False",
             OFFTOPIC_TEST),
    Mutation("offtopic", "站名是空串就判成非小说站（爬不到名字的站全被误杀）",
             REGISTRY,
             '    return bool(_OFFTOPIC_NAME_RE.search(str(site.get("name") or "")))',
             '    _n = str(site.get("name") or "")\n'
             '    return (not _n) or bool(_OFFTOPIC_NAME_RE.search(_n))',
             OFFTOPIC_TEST),

    # ------------- hodei 一页十榜（tools/test_ranks.py R/S 段）--------------
    # ⚠ 这一组的共同点：改错**不会报错**，只是四个标签点开是同一份数据
    #   （或者悄悄变成"把默认序当总推荐榜"）。判据必须钉"四份数据不同"。
    Mutation("rankhodei", "按 id 取第一个 tabData 块（四个榜全是「总点击」那一份）",
             RANKS,
             "    for name, rows in blocks:\n"
             "        if name == tab:                 # ⚠ 整串相等，不许用 `in`\n"
             "            picked = rows\n"
             "            break",
             "    for name, rows in blocks:\n"
             "        picked = rows\n"
             "        break",
             RANKS_TEST),
    Mutation("rankhodei", "周榜的块名映射写错（那个来源静默空掉）",
             RANKS,
             '    "weekvisit": "周点击",',
             '    "weekvisit": "本周期",',
             RANKS_TEST),
    Mutation("rankhodei", "默认序冒充榜单的守卫失效（把站点的默认入库序当总收藏榜给用户）",
             RANKS,
             "        same = ([r[\"title\"] for r in dflt] == [r[\"title\"] for r in picked])",
             "        same = False",
             RANKS_TEST),
    Mutation("rankhodei", "守卫一刀切（名单不同也判没数据，那一榜永远是空的）",
             RANKS,
             "        same = ([r[\"title\"] for r in dflt] == [r[\"title\"] for r in picked])",
             "        same = True",
             RANKS_TEST),
    Mutation("rankhodei", "把站点的最近更新日期丢了（榜单上看不到「更新」）",
             RANKS,
             '                "updated": _clean(hit.group(1)) if hit else "",',
             '                "updated": "",',
             RANKS_TEST),
    Mutation("rankhodei", "作者没解析出来（榜单只剩书名）",
             RANKS,
             '                "author": _clean(au.group(1)) if au else "",\n'
             '                "url": "https://www.hodei.net" + tag.group(1),',
             '                "author": "",\n'
             '                "url": "https://www.hodei.net" + tag.group(1),',
             RANKS_TEST),
    Mutation("rankhodei", "「一页多榜」的 HTML memo 失效（7 类刷新把同一页抓 4 遍）",
             RANKS,
             '    if once:\n        now = time.time()',
             '    if False:\n        now = time.time()',
             RANKS_TEST),
    Mutation("rankhodei", "所有来源都当 once 用（榜单内容永远停在一小时前）",
             RANKS,
             '    once = bool(src.get("once"))',
             "    once = True",
             RANKS_TEST),
    Mutation("rankhodei", "清缓存时不清 HTML memo（点「刷新」内容不变）",
             RANKS,
             "        _MEMO.clear()\n",
             "",
             RANKS_TEST),

    # ------------- 来源表本身（tools/test_ranks.py L/S 段）--------------
    # ⚠ 这一组改的都是**配置**，改错不报错、只表现为"某类榜单少一家/抓错页"。
    #   2026-10-22 线上实测就是靠逐类数 source 集合才发现的。
    Mutation("ranksource", "落霞 5 个类目共用一个地址（抓错页：/top.html 是热门混排）",
             RANKS,
             '        "url": "https://www.luoxiaks.net/rank/{kind}/",',
             '        "url": "https://www.luoxiaks.net/top.html",',
             RANKS_TEST),
    Mutation("ranksource", "落霞少声明一类（allvote 退回单源，页脚却照写 N 家）",
             RANKS,
             '        "kinds": {"allvisit", "allvote", "weekvisit", "monthvisit", "goodnum"},',
             '        "kinds": {"allvisit", "weekvisit", "monthvisit", "goodnum"},',
             RANKS_TEST),
    Mutation("ranksource", "hodei 的月点击映射成总点击（月榜 = 总榜的复制品）",
             RANKS,
             '    "monthvisit": "月点击",',
             '    "monthvisit": "总点击",',
             RANKS_TEST),
    Mutation("ranksource", "把空壳页也声明成来源（384g 的月榜是 4471 字节 0 条）",
             RANKS,
             '        "kinds": {"allvisit", "allvote", "goodnum", "postdate", "lastupdate"},',
             '        "kinds": {"allvisit", "allvote", "goodnum", "monthvisit",'
             ' "postdate", "lastupdate"},',
             RANKS_TEST),
    Mutation("ranksource", "把数据造假的「总字数榜」加回目录（唯一来源的字数列自相矛盾）",
             RANKS,
             '    {"kind": "monthvisit", "label": "本月热读", "desc": "这一个月被点开最多的"},',
             '    {"kind": "monthvisit", "label": "本月热读", "desc": "这一个月被点开最多的"},\n'
             '    {"kind": "size", "label": "总字数榜", "desc": "篇幅最长的"},',
             RANKS_TEST),

    # ------- 榜单抓取接熔断器（tools/test_ranks.py T 段）-------
    # ⚠ 这一组的失败方式全是**静默**的：坏源照旧每 30 分钟重撞一次，
    #   只是定时刷新偶尔撞满预算、有几类榜不更新，日志里查不出来。
    Mutation("ranksbreaker", "熔断检查形同虚设（打不通的站照样每轮重撞）",
             RANKS,
             "    if not HEALTH.allows(_breaker_key(src[\"key\"])):",
             "    if False:",
             RANKS_TEST),
    Mutation("ranksbreaker", "榜单和搜索共用一本账（一方成功就把另一方的退避清零）",
             RANKS,
             '    return f"ranks:{key}"',
             "    return key",
             RANKS_TEST),
    Mutation("ranksbreaker", "抓取失败不记账（熔断永远不会触发）",
             RANKS,
             '            _note_fail(src["key"], kind, e)',
             "            pass",
             RANKS_TEST),
    Mutation("ranksbreaker", "抓取成功不清账（抖动的源被一路按 8 小时冷却）",
             RANKS,
             '        _note_ok(src["key"])',
             "        pass",
             RANKS_TEST),
    Mutation("ranksbreaker", "刷新账不写「哪几类没跑完」（事后查不出漏哪类）",
             RANKS,
             '        欠=(",".join(rep.get("pending_kinds") or []) or "-"),',
             '        欠="-",',
             RANKS_TEST),
    Mutation("ranksource", "把被 JS 挑战墙拦住的站加回来源表（页脚多数一个站、每轮白撞）",
             RANKS,
             "    # ⚠ 2026-10-22 摘掉 xbqg5200：整站被 JS 挑战墙拦住"
             "（`/top.html` 与 `/` 都",
             '    {"key": "xbqg5200", "display": "xbqg5200.com",'
             ' "url": "https://www.xbqg5200.com/top.html",'
             ' "parser": parse_xbqg5200, "kinds": {"allvisit"}},\n'
             "    # ⚠ 2026-10-22 摘掉 xbqg5200：整站被 JS 挑战墙拦住"
             "（`/top.html` 与 `/` 都",
             RANKS_TEST),

    # ------- 模板复核（reverify）的时间上限（tools/test_search_trust.py）-------
    # ⚠ 这一组的失败方式是"接口越跑越久"：线上实测 211.7 秒一条请求，
    #   而日志里只有 `ms="211711 慢"`，看不出时间花在哪一段。
    Mutation("reverifybudget", "复核不再检查时限（又变成一秒上限都没有）",
             DISCOVERY,
             "        if deadline is not None and time.monotonic() >= deadline:",
             "        if False:",
             TRUST_TEST),
    Mutation("reverifybudget", "撞预算收手时不报「还欠几个」（悄悄收手）",
             DISCOVERY,
             "            pending = len(todo) - idx",
             "            pending = 0",
             TRUST_TEST),
    Mutation("reverifybudget", "复核预算没有封顶（站一多就线性变慢）",
             DISCOVERY,
             "               min(_REVERIFY_BUDGET_MAX,\n"
             "                   _REVERIFY_BUDGET_PER_SITE * max(n_targets, 1)))",
             "               _REVERIFY_BUDGET_PER_SITE * max(n_targets, 1))",
             TRUST_TEST),
    Mutation("reverifybudget", "学站接口不埋点（只剩一行 ms=211711 慢）",
             MAIN,
             '    log_event(logger, "source.learn",\n',
             '    log_event(logger, "source.learn.nope",\n',
             TRUST_TEST),
    Mutation("reverifybudget", "复核拿不到结果就收工（假站多活 24 小时）",
             DISCOVERY,
             "_REVERIFY_ATTEMPTS = 2",
             "_REVERIFY_ATTEMPTS = 1",
             TRUST_TEST),
    Mutation("reverifybudget", "复核重试时不等（同域限速还没解除，等于白问）",
             DISCOVERY,
             "_REVERIFY_RETRY_WAIT = 1.0",
             "_REVERIFY_RETRY_WAIT = 0.0",
             TRUST_TEST),

    # ------- 「目录可能不全」备注（tools/test_registry.py）-------
    Mutation("registry", "「这次不评价目录」和「这次查过、目录是全的」混成一个语义"
                         "（顺手记一笔的调用会擦掉体检刚写下的警告）",
             REGISTRY,
             "        if note is not None:",
             "        if note:",
             REGISTRY_TEST),
    Mutation("registry", "清警告用 pop（落盘合并时从盘上复活，警告永远撤不掉）",
             REGISTRY,
             '            cur["note"] = note[:120]',
             '            cur.pop("note", None) if not note else cur.update({"note": note[:120]})',
             REGISTRY_TEST),
    Mutation("registry", "发现流程不再交出目录结论（界面上永远没有那句警告）",
             DISCOVERY,
             '                       note=str(data.get("chapter_note") or ""))\n'
             "    r.score = score_result(r, keyword)",
             "                       )\n"
             "    r.score = score_result(r, keyword)",
             REGISTRY_TEST),
    Mutation("registry", "目录结论不再挂到返回结果上（接口/界面拿不到）",
             DISCOVERY,
             '    if data.get("chapter_note"):\n'
             '        r.chapter_note = str(data["chapter_note"])',
             '    if data.get("chapter_note"):\n'
             "        pass",
             REGISTRY_TEST),
    # ⚠ 2026-12-08 重锚：`is_searchable` 多了「最近答不出搜索就停用」这一条，
    #   靶点必须跟着改 —— 搬走/改写实现而不同步靶点，反证会静默失效
    #   （ship 第 1 分钟就报"脱节"，这是它存在的理由）。
    Mutation("registry", "『可搜源』的判据漏掉健康度（坏站又被算成资产）",
             REGISTRY,
             "    return (has_search_tpl(site) and _tpl_can_search(site)\n"
             "            and is_healthy(site) and not search_parked(site)\n"
             "            and not site_content_gated(site))",
             "    return (has_search_tpl(site) and _tpl_can_search(site)\n"
             "            and not search_parked(site)\n"
             "            and not site_content_gated(site))",
             REGISTRY_TEST),
    Mutation("registry", "总览的『可搜源』不走统一判据（数模板不管健康，与列表对不上）",
             REGISTRY,
             "        searchable = sum(1 for s in s_all.values() if is_searchable(s))",
             "        searchable = sum(1 for s in s_all.values() if has_search_tpl(s))",
             REGISTRY_TEST),
    Mutation("registry", "搜索扇出又把判据写了一遍（数模板不管健康，坏站进扇出）",
             REGISTRY,
             "    return {h: s for h, s in sites().items() if is_searchable(s)}",
             "    return {h: s for h, s in sites().items() if has_search_tpl(s)}",
             REGISTRY_TEST),

    # ------- 自有来源搜索链路（tools/test_registry_source.py）-------
    Mutation("regsrc", "抽链接不分组不评分（导航/章节全混进结果）",
             REGSRC,
             "    if not links:\n        return []",
             "    if not links:\n        return []\n    return _dedup_pairs(links)",
             REGSRC_TEST),
    Mutation("regsrc", "章节页不再被排除（最新章节列表冒充搜索结果）",
             REGSRC,
             "    if _CHAPTER_TAIL.search(_path_tpl_of(u)):\n        return False\n"
             "    if _BOOK_PATH.search(_path_tpl_of(u)):\n        return True",
             "    if _BOOK_PATH.search(_path_tpl_of(u)):\n        return True",
             REGSRC_TEST),
    Mutation("regsrc", "build_url 把完整 URL 模板拼到 host 后面（必 404，还记成 fail_down）",
             SITELEARN,
             "    if re.match(r\"^https?://\", tpl, re.I):\n        return path\n"
             "    base = f\"{scheme}://{host}\"",
             "    base = f\"{scheme}://{host}\"",
             REGSRC_TEST),
    Mutation("registry", "/api/registry 的 searchable 退回旧口径（总览与列表两个数字）",
             MAIN,
             '             "searchable": registry.is_searchable(s),',
             '             "searchable": bool((s.get("search_tpl") or "").strip()),',
             REGISTRY_TEST),
    Mutation("registry", "来源库面板不亮「能搜」徽标（攒的资产看不见）",
             SOURCES_JS,
             "    s.searchable\n"
             "      ? `<span class=\"tag ok\" title=\"学过它的站内搜索：搜书时会直接来这个站找，不用再联网\">能搜</span>`\n"
             "      : \"\",",
             "    \"\",",
             REGISTRY_TEST),
    Mutation("registry", "总览统计不显示可搜源数（夜间学的资产没处看）",
             SOURCES_JS,
             "      <span><span class=\"dot ok\"></span>${num(st.sites_searchable)} 能搜</span>\n",
             "",
             REGISTRY_TEST),
    Mutation("registry", "statRow 的计数退回直接插值（绕过 num() 防注入纪律）",
             SOURCES_JS,
             "      <span><span class=\"n\">${num(st.sites)}</span> 个站</span>",
             "      <span><span class=\"n\">${st.sites || 0}</span> 个站</span>",
             REGISTRY_TEST),
    Mutation("registry", "书行不显示「⚠ 可能不全」（章节数会冒充全书）",
             SOURCES_JS,
             '`${b.chapters} 章${b.note ? " ⚠ 可能不全" : ""}</span>`',
             '`${b.chapters} 章</span>`',
             REGISTRY_TEST),

    # ------- 断开收手记账（tools/test_discover_fallback.py）-------
    Mutation("engine", "`aborted` 只认采样阶段（断开落在扇出/探测阶段就不记）",
             ENGINE,
             '                "aborted": bool(aborted or cut_short),',
             '                "aborted": bool(aborted),',
             FALLBACK_TEST),
    Mutation("engine", "`_stop()` 不再置位（收手发生了但没人记账）",
             ENGINE,
             "            if should_stop and should_stop():\n"
             "                cut_short = True\n"
             "                return True",
             "            if should_stop and should_stop():\n"
             "                return True",
             FALLBACK_TEST),
    # ⚠ 靶点别写 `should_stop=_stop)` —— 那个收尾括号会随"给调用加个参数"
    #   而消失（本轮加 budget= 就踩了，突变报"源码脱节"）。锚在**参数本身**上。
    Mutation("engine", "探测阶段直接透传原始 should_stop（绕过唯一的记账点）",
             ENGINE,
             "                               should_stop=_stop, budget=pb, tally=probe_tally)",
             "                               should_stop=should_stop, budget=pb, tally=probe_tally)",
             FALLBACK_TEST),

    # ------- 搜索总预算 + 搜索账目（tools/test_engine_budget.py）-------
    # 线上实测的违约：对外说"最多等 20 秒"，实际 30.3 秒（`耗时ms=30313`）。
    # 三段各有各的满额预算、谁也不看前面花了多少 —— 每段都"正常完成"，
    # 一条错都不报。下面几条专打「某一段偷偷不受总预算约束」。
    Mutation("budget", "预算算成负数（时间过冲时不钳到 0）",
             ENGINE,
             "    left = total - (time.time() - t_start)\n"
             "    return max(0.0, min(want, left))",
             "    left = total - (time.time() - t_start)\n"
             "    return min(want, left)",
             BUDGET_TEST),
    Mutation("budget", "总预算默认值在 def 时求值（之后改常量全不生效）",
             ENGINE,
             "def budget_slice(t_start: float, want: float,\n"
             "                 total: float | None = None) -> float:",
             "def budget_slice(t_start: float, want: float,\n"
             "                 total: float | None = 22.0) -> float:",
             BUDGET_TEST),
    Mutation("budget", "探测永远用满额（不看这一轮还剩多少）",
             ENGINE,
             "        deadline = time.time() + budget\n"
             "        pool = ThreadPoolExecutor(max_workers=min(PROBE_WORKERS, len(head)))\n"
             "        futs = {pool.submit(self._probe_one, r, deadline): r for r in head}\n"
             "        ok = 0\n"
             "        waiting = set(futs)",
             "        deadline = time.time() + PROBE_BUDGET\n"
             "        pool = ThreadPoolExecutor(max_workers=min(PROBE_WORKERS, len(head)))\n"
             "        futs = {pool.submit(self._probe_one, r, deadline): r for r in head}\n"
             "        ok = 0\n"
             "        waiting = set(futs)",
             BUDGET_TEST),
    Mutation("budget", "预算用光时静默跳过探测（把「没验」伪装成「验过不可用」）",
             ENGINE,
             "            if pb <= 0.0:",
             "            if False:",
             BUDGET_TEST),
    Mutation("budget", "stats 里不报预算数值（超了也没人知道）",
             ENGINE,
             '                "budget_s": _allow_s,',
             '                "budget_s": 0,',
             BUDGET_TEST),
    Mutation("budget", "抽样那段不看预算（回到各段各自满额的老写法）",
             ENGINE,
             "                aborted = self.verify_samples(results, on_verified=on_verified,\n"
             "                                              should_stop=_stop, budget=sb)",
             "                aborted = self.verify_samples(results, on_verified=on_verified,\n"
             "                                              should_stop=_stop)",
             BUDGET_TEST),

    # ------- 搜索账目：说清楚「候选是怎么没的」-------
    # `search.rank 原始=14 去噪后=2` 说不出那 12 条是什么、为什么被丢，
    # 于是「这本书搜不到」永远无法复盘。
    Mutation("ledger", "被丢的候选不记标题（只留个数字，等于没记）",
             RELEVANCE,
             '            "below_cut": [(r.title[:24], round(r.score, 1))\n'
             '                          for r in ordered if r.score < cut][:8],',
             '            "below_cut": [],',
             REL_TEST),
    Mutation("ledger", "什么都没丢也报丢弃（日志全是噪声，真信号被淹）",
             RELEVANCE,
             '            "below_cut_n": sum(1 for r in ordered if r.score < cut),',
             '            "below_cut_n": 1,',
             REL_TEST),
    Mutation("ledger", "不报门槛值（复盘时判不出是不是阈值太高）",
             RELEVANCE,
             '            "cut": round(cut, 1),',
             '            "cut": 0.0,',
             REL_TEST),
    Mutation("ledger", "不传 report 时就不干活（埋点污染了主流程）",
             RELEVANCE,
             "    if report is not None:\n"
             "        report.clear()",
             "    if report is None:\n"
             "        return []\n"
             "    if report is not None:\n"
             "        report.clear()",
             REL_TEST),
    Mutation("ledger", "引擎不发丢弃明细事件",
             ENGINE,
             'logger, "search.rank.drop", 关键词=keyword,',
             'logger, "search.rank", 关键词=keyword,',
             BUDGET_TEST),
    Mutation("ledger", "把「同站重名去重」算成「非确切命中被挤掉」（账目错比没账目更坏）",
             RELEVANCE,
             '            "loose": [(r.title[:24], round(r.score, 1)) for r in loose][:8],',
             '            "loose": [(r.title[:24], round(r.score, 1)) for r in deduped][:8],',
             REL_TEST),
    Mutation("ledger", "丢弃明细里不带标题",
             ENGINE,
             '                例子=[t for t, _ in (rpt.get("below_cut") or [])[:3]]\n'
             '                     + [t for t, _ in (rpt.get("loose") or [])[:3]])',
             '                例子=[])',
             BUDGET_TEST),

    # ------- 源账：谁答了、谁挂了、谁没回来，必须加得起来 -------
    # 线上 2026-10-22 00:10 的 `答=3/7 超=4 挂=wikisource,xbqg5200`
    # 三个数加起来是 9 > 7 —— 账加不起来，复盘还是得回头翻散落的 source.fail。
    Mutation("源账", "「答」退回数「交回 future 的源」（403 的源也混进答里）",
             ENGINE,
             '                "sources_answered": _ok_n,',
             '                "sources_answered": done_count,',
             BUDGET_TEST),
    Mutation("源账", "没回来的源只留个数、不留名字（等于没记）",
             ENGINE,
             '                "unreturned_sources": _unret_names + _skip_names,',
             '                "unreturned_sources": [],',
             BUDGET_TEST),
    Mutation("源账", "只在撞满墙钟时记未回（提前收手的那批静默消失）",
             ENGINE,
             "                if fut.cancelled():\n"
             '                    _mark(src.name, "skip")\n'
             "                elif not fut.done():\n"
             '                    _mark(src.name, "hang")',
             "                pass",
             BUDGET_TEST),
    # ⚠ 2026-10-24 换靶：这条原来是打在 test_engine_budget 的场景 A 上。
    #   给收手加了「到 SEARCH_MIN_WAIT 就醒来重判」之后，场景 A 不再靠撞满
    #   墙钟收手（命中条件满足了就立刻走），于是 `hit_deadline=True 且有结果`
    #   这个组合在那边消失了 —— 突变实施后测试仍全绿 = 断言失去牙。
    #   现在在 tools/test_search_recall.py 场景③ 里重建了这个组合
    #   （撞满 0.7s 软截止、kept=12、tight=0），靶点改指过去。
    #   ⚠ 2026-10-26 换靶 + 加靶：判据从 `kept` 改成 `pushed`（弱匹配带会
    #   出现 kept>0 而 pushed=0），原来的靶点字符串已经不存在，改成挂在
    #   续行上；另外补两条，分别反证「退回 kept」和「用 kept 冒充 pushed」。
    Mutation("源账", "「卡满」判据退回成只看 hit_deadline（有结果也报卡满）",
             ENGINE,
             '                          and not stats.get("pushed")) else "否",',
             '                          ) else "否",',
             RECALL_TEST),
    Mutation("源账", "「卡满」判据退回 kept（弱匹配带上空等满墙钟也被报成「否」）",
             ENGINE,
             '                          and not stats.get("pushed")) else "否",',
             '                          and not stats.get("kept")) else "否",',
             RECALL_TEST),
    Mutation("源账", "推送数用最终候选数冒充（空等满墙钟那一类从此看不见）",
             ENGINE,
             '                "pushed": streamed,',
             '                "pushed": len(results),',
             RECALL_TEST),
    Mutation("源账", "收手日志退回两态「仍无结果」（原始候选摆在眼前也这么说）",
             ENGINE,
             '                         (f"原始 {len(raw)} 条但没有一条够推送门槛"',
             '                         ("仍无结果"',
             RECALL_TEST),
    Mutation("源账", "学站撞预算只报个数（不知道是哪几个站没学）",
             DISCOVERY,
             '                    len(todo) - finished, ", ".join(left_hosts) or "-")',
             '                    len(todo) - finished, "-")',
             REGISTRY_TEST),
    Mutation("源账", "自有源撞预算只报个数（不知道是哪个站慢）",
             REGISTRY_SOURCE,
             '                        ", ".join(left_hosts) or "-")',
             '                        "-")',
             REGSRC_TEST),
    # ------- 源账补格：「该搜而没搜」必须单独占一格（2026-10-25） -------
    # 线上 10-24 09:04:59《红楼梦》《剑来》：`答=0/0 候选=0 耗时ms=2`。
    # 一个请求都没发出去，却和"搜遍了都没有"长得一模一样。
    Mutation("源账", "熔断跳过的源不进账（全灭时又退回「答=0/0」的假干净）",
             ENGINE,
             '        "熔断": _pack(stats.get("sources_breaker", 0), names_brk),',
             '        "熔断": _pack(0, []),',
             BUDGET_TEST),
    Mutation("源账", "分母不含熔断跳过的源（应搜 1 个被写成 0 个）",
             ENGINE,
             '                "sources_total": len(targets) + len(skipped),',
             '                "sources_total": len(targets),',
             BUDGET_TEST),
    Mutation("源账", "全灭时不吭声（沉默地返回 0 条）",
             ENGINE,
             "                logger.info(\"本轮一个源都没能搜：目标源全部在熔断中（%s）——\"\n"
             "                            \"结果为空不代表没有这本书\", \", \".join(skipped))",
             "                pass",
             BUDGET_TEST),
    Mutation("源账", "联网兜底没跑却不记账（「没联网」和「联网没找到」混为一谈）",
             ENGINE,
             # ⚠ 靶点必须带上下文（2026-11-26 重锚）：原文只写
             #   `web_skipped_budget = True` 一行，而那天新增的「正文全判假 →
             #   补一次联网」分支里也有一行同样的赋值 → 同一句命中 2 处，
             #   反证基线当场红（`test_ship_chain` 抓到）。锚到 logger 文案上，
             #   因为只有这句是**串行联网**那条路独有的。
             '                web_skipped_budget = True\n'
             '                web_skip = "budget"\n'
             '                logger.info(\n'
             '                    "跳过联网兜底：总预算',
             '                web_skipped_budget = False\n'
             '                web_skip = "budget"\n'
             '                logger.info(\n'
             '                    "跳过联网兜底：总预算',
             BUDGET_TEST),

    # ------- 探测：不许重探 / 断连要立刻停（2026-11-02 复盘，tools/test_engine_budget.py ⑨⑩）
    # 线上原样（01:24:22 搜《情欲超市全集》）：
    #     search.done 候选=1 可读=0 联网=preempt 耗时ms=28008
    #   22 秒的常规上限走到 28 秒，而 `over_budget=False`（走了联网，额度 32s）
    #   → **没有任何判据会红**。翻日志才发现同一个候选被探了两遍
    #   （01:24:10 / 01:24:22 各「探测超预算」一次，每次 12 秒）。
    # 另一半（01:23:54 断开）：断连后仍探了 24 秒才收手 ——
    #   `should_stop()` 检查在"取到一个已完成的候选之后"，卡住的详情页把它废掉了。
    Mutation("重复探", "已探过的候选照样再探一遍（同一本书打开两次详情页）",
             ENGINE,
             # 2026-12-06 重锚：去重条件加了「试过」那一半（超预算被扔下的候选）。
             "            if r.available is not None or r.probe_tried:\n"
             "                skipped_probed += 1\n"
             "                continue",
             "            if False:\n"
             "                skipped_probed += 1\n"
             "                continue",
             BUDGET_TEST),
    Mutation("重复探", "断连时不看有没有人听，照样提交整批探测",
             ENGINE,
             "        if should_stop and should_stop():\n"
             "            logger.info(\"客户端已断开，跳过探测（%d 个候选保持未验证）\",\n"
             "                        len(results))\n"
             "            return results",
             "        if False:\n"
             "            logger.info(\"客户端已断开，跳过探测（%d 个候选保持未验证）\",\n"
             "                        len(results))\n"
             "            return results",
             BUDGET_TEST),
    Mutation("重复探", "等待不切片轮询（一次等到预算用尽，断连要等满一个详情页）",
             ENGINE,
             "                    waiting, timeout=min(0.2, left),\n"
             "                    return_when=FIRST_COMPLETED)\n"
             "                hit_enough = False\n"
             "                for fut in done_now:\n"
             "                    try:\n"
             "                        r = fut.result()\n"
             "                    except Exception as e:  # noqa: BLE001\n"
             "                        r = futs[fut]\n"
             "                        r.available = False",
             "                    waiting, timeout=left,\n"
             "                    return_when=FIRST_COMPLETED)\n"
             "                hit_enough = False\n"
             "                for fut in done_now:\n"
             "                    try:\n"
             "                        r = fut.result()\n"
             "                    except Exception as e:  # noqa: BLE001\n"
             "                        r = futs[fut]\n"
             "                        r.available = False",
             BUDGET_TEST),
    Mutation("重复探", "探测账本不记轮次（重复探测在日志里看不出来）",
             ENGINE,
             "            tally[\"rounds\"] = int(tally.get(\"rounds\", 0)) + 1",
             "            tally[\"rounds\"] = 1",
             BUDGET_TEST),
    # 正文抽样是同一个病灶的第二处（今天只修探测就是"半修"）：
    # 今天它没被踩到纯属运气 —— 两笔断连都在探测阶段就把预算烧完了。
    Mutation("重复探", "抽样入口不看有没有人听（照旧提交整批正文页）",
             ENGINE,
             "        if should_stop and should_stop():\n"
             "            logger.info(\"客户端已断开，跳过正文抽样（%d 个候选保持「正文未验证」）\",\n"
             "                        len(targets))\n"
             "            return True",
             "        if False:\n"
             "            logger.info(\"客户端已断开，跳过正文抽样（%d 个候选保持「正文未验证」）\",\n"
             "                        len(targets))\n"
             "            return True",
             BUDGET_TEST),
    Mutation("重复探", "抽样等待不切片轮询（断连要等满一本正文）",
             ENGINE,
             "                    waiting, timeout=min(0.2, left),\n"
             "                    return_when=FIRST_COMPLETED)\n"
             "                hit_enough = False\n"
             "                for fut in done_now:\n"
             "                    try:\n"
             "                        r = fut.result()\n"
             "                    except Exception as e:  # noqa: BLE001\n"
             "                        # 抽样线程自己炸了：瞬时/我方原因 → 无结论（不算可读、\n"
             "                        # 不回流失败账）；其余才判假。",
             "                    waiting, timeout=left,\n"
             "                    return_when=FIRST_COMPLETED)\n"
             "                hit_enough = False\n"
             "                for fut in done_now:\n"
             "                    try:\n"
             "                        r = fut.result()\n"
             "                    except Exception as e:  # noqa: BLE001\n"
             "                        # 抽样线程自己炸了：瞬时/我方原因 → 无结论（不算可读、\n"
             "                        # 不回流失败账）；其余才判假。",
             BUDGET_TEST),

    # ------- 目录识别：slug 章节 id / 散文集目录（2026-10-31） -------
    # 线上原样（《我的阿勒泰》）：`候选=1 确切=1 可读=0`，联网说「站点都打不开」。
    # 真相是 cn.shubaoc.com 是**真的书页**，40 章目录，
    # 但章节 id 是 base32（`1u0ri`）→ 模板被拆成 42 份 → 0 章；
    # 而目录标题不叫「第N章」→ 就算归对了模板也只给 0.35 分。
    # 三本书（乡土中国 / 素食者 / 我的阿勒泰）全是这一类。
    Mutation("目录锚点", "模板退回只认 \\d+（slug 站 42 章拆成 42 个单条组）",
             WEB,
             'return p.netloc + "/".join(_norm_seg(s) for s in p.path.split("/"))',
             'return p.netloc + re.sub(r"\\d+", "#", p.path)',
             TOC_ANCHOR_TEST),
    Mutation("目录锚点", "toc_quality 不认页面目录区标记（散文集目录永远 0.35）",
             WEB,
             '    anchored = sum(1 for c in head if c.get("_anchor"))',
             "    anchored = 0.0",
             TOC_ANCHOR_TEST),
    Mutation("目录锚点", "排序不再优先「挂在这本书下」（猜你喜欢顶掉真目录）",
             WEB,
             "    cands.sort(key=lambda c: (c[2] == hint, c[4] >= 0.8, c[0] >= 0.55, c[0], c[1]),",
             "    cands.sort(key=lambda c: (c[2] == hint, c[0] >= 0.55, c[0], c[1]),",
             TOC_ANCHOR_TEST),
    Mutation("目录锚点", "「不是目录」不记账（核实 5 个、日志只有 2 条失败）",
             DISCOVERY,
             '        _bump(tally, "not_toc", host)',
             "        pass",
             TOC_ANCHOR_TEST),
    Mutation("目录锚点", "「不是目录」的日志降成 debug（线上 INFO 级别下静默消失）",
             DISCOVERY,
             '        logger.info("候选不是目录 %s: kind=%s 标题=《%s》 %s",',
             '        logger.debug("候选不是目录 %s: kind=%s 标题=《%s》 %s",',
             TOC_ANCHOR_TEST),

    # ------- 联网核实账本（2026-10-31） -------
    # 线上原样：`local variable 'web' referenced before assignment` ——
    # preempt（并行预取）分支读了一个**只在串行分支赋值**的局部变量，
    # 所有「本地全灭 + 并行兜底」的搜索 500 到前端。
    # 这条路径此前一条测试都没有（grep preempt tools/test_*.py 是空的）。
    Mutation("联网账本", "preempt 分支误用只在串行分支存在的 `web`（未赋值就崩）",
             ENGINE,
             '            web_tally = getattr(web_target, "last_tally", None) or None\n'
             '            if results and probe:',
             '            web_tally = getattr(web, "last_tally", None) or None\n'
             '            if results and probe:',
             FALLBACK_TEST),
    Mutation("联网账本", "没跑过联网时把账本打成空串（`0→0` 会被读成「核了 0 个」）",
             ENGINE,
             '        return {"联网核": "-"}',
             '        return {"联网核": ""}',
             TOC_ANCHOR_TEST),

    # ------- 目录结构证据 + 死站复核（2026-11-21） -------
    # 线上原样：《乡土中国》在 `www.tyshu.cc/wenhua/8127/` 有 17 篇真目录
    # （序言/乡土本色/…/后记，地址连续），但那一页**不写「目录」**、
    # 标题也不叫「第N章」→ 判 unknown → 三次 shape 失败 → 整站永久跳过。
    # 书在那里、我们也能读，用户搜到的却是 `候选=0`。
    Mutation("目录结构", "去掉「书本路径至少两段」→ 分类页会被认成目录",
             WEB,
             '    if len([s for s in prefix.split("/") if s]) < 2:',
             "    if False:",
             TOC_ANCHOR_TEST),
    Mutation("目录结构", "toc_quality 不认结构证据 → 不写目录的散文集永远 0.35",
             WEB,
             '    owned = sum(1 for c in head if c.get("_own"))',
             "    owned = 0",
             TOC_ANCHOR_TEST),
    Mutation("目录结构", "extract_toc 不再走结构证据（页面不写目录就抽不出章节）",
             WEB,
             "        elif q < 0.55 and _own_toc_block(doc, base_url, chapters):",
             "        elif False and _own_toc_block(doc, base_url, chapters):",
             TOC_ANCHOR_TEST),
    Mutation("死站复核", "活候选够多时也去复核死站（每轮白花一个槽）",
             DISCOVERY,
             "    if live_n >= RECHECK_MAX_LIVE:",
             "    if False:",
             TOC_ANCHOR_TEST),
    Mutation("死站复核", "复核成功也不结账 → 判死的站永远差一次（单向缩水）",
             REGISTRY,
             '        cur["fail_shape"] = 0',
             '        cur["fail_shape"] = n',
             TOC_ANCHOR_TEST),

    # ------- 联网兜底的门：有结果但一条可读都没有（2026-10-27） -------
    # 线上原样（《我的阿勒泰》）：`候选=1 成书=1 确切=1 可读=0 联网发现=0`。
    # 唯一候选是确切命中（100 分）但是个死链，收手门 1.5s 就被它喂饱 →
    # exhausted 恒假 → 「本地交不出能读的 → 出去找」这条分支一次都进不去。
    Mutation("联网门", "把「全不可读」这一类的门票退回 exhausted（死链挡住联网兜底）",
             ENGINE,
             "            and not any(r.available for r in results))",
             "            and False)",
             FALLBACK_TEST),
    Mutation("联网门", "「有没有验过」不认 probe（probe=0 时把未验证当成全打不开）",
             ENGINE,
             "            bool(results) and bool(probe)",
             "            bool(results)",
             FALLBACK_TEST),
    Mutation("联网门", "该联网却没跑时不记原因（web_skip 恒空 → 与「跑过」同形）",
             ENGINE,
             '        web_skip = web_skip_label(need_web=need_web, web_gave=web_gave,\n'
             '                                  web_ran=web_ran, web_hung=web_hung)',
             '        web_skip = ""',
             FALLBACK_TEST),
    # ---- 「并行那一路跑没跑」不许被 `return []` 掩盖（2026-12-03 复盘） ----
    # 《城南旧事》：并行那一路 3 秒就跑了、核了 4 个页面、一个可用都没交回，
    # 主行写成 `联网=not_needed 联网核=-`（"本地够用、一次都没跑"）。
    Mutation("联网账", "退回只看「交回几条」：跑了但零产出 ≡ 没跑（not_needed 说反话）",
             ENGINE,
             '    return "preempt" if web_gave else "preempt0"',
             '    return "preempt" if web_gave else "not_needed"',
             FALLBACK_TEST),
    Mutation("联网账", "「没等到」与「跑完没命中」合并成一格（处置相反却同形）",
             ENGINE,
             "    if web_hung:\n        return \"preempt_hang\"",
             "    if False:\n        return \"preempt_hang\"",
             FALLBACK_TEST),
    Mutation("联网账", "web_ran 永远 False（跑过的那一路在账上等于没跑）",
             ENGINE,
             "            web_ran = True",
             "            web_ran = False",
             FALLBACK_TEST),
    Mutation("联网账", "核实账只在「本地全灭」时才挂（最该复盘的那行账最空）",
             ENGINE,
             "        if web_tally is None and web_ran and not web_hung "
             "and web_target is not None:",
             "        if False:",
             FALLBACK_TEST),

    # ------- 并行联网兜底也要守总预算（2026-12-17） -------
    # 《素食者》联网 1.5s 就交回候选，主循环只看本地 streamed → 等到硬上限
    # 20s → 探测/抽样预算被吃光 → `可达=1 可读=0 未抽1 耗时ms=22018`。
    # 《同桌是个体育生》(12-16) 本地早有结果，却 join 联网线程到 13s。
    Mutation("兜底预算", "联网交回候选不算「有结果」→ 仍等本地硬上限 20s",
             ENGINE,
             "                ceiling = (SEARCH_SOFT_DEADLINE\n"
             "                           if (streamed or _web_n) else SEARCH_HARD_DEADLINE)",
             "                ceiling = SEARCH_SOFT_DEADLINE if streamed else SEARCH_HARD_DEADLINE",
             FALLBACK_TEST),
    Mutation("兜底预算", "主循环不轮询预取线程 → 联网交回了也没人知道（仍等到硬上限）",
             ENGINE,
             "                if web_thread is not None and not _web_n and web_thread.is_alive():\n"
             "                    wait = min(wait, 0.2)",
             "                if False:\n"
             "                    wait = min(wait, 0.2)",
             FALLBACK_TEST),
    Mutation("兜底预算", "按软截止收手也记 hit_deadline → 给还在跑的慢源记失败",
             ENGINE,
             "                    if _web_n and not streamed:\n"
             "                        logger.info(",
             "                    if False:\n"
             "                        logger.info(",
             FALLBACK_TEST),
    Mutation("兜底预算", "本地已有结果仍无限等联网线程（总预算被它吃穿）",
             ENGINE,
             "                grace = max(0.0, SEARCH_SOFT_DEADLINE - (time.time() - t_search))\n"
             "                web_thread.join(timeout=grace)",
             "                web_thread.join(timeout=SEARCH_HARD_DEADLINE + 5)",
             FALLBACK_TEST),

    # ------- 召回：收手判据不许被噪声骗（2026-10-24） -------
    # 线上真机复现：搜《兄弟》扇出 1.76s 收手、候选 4 条全是「嘿兄弟/兄弟盟」，
    # 而 kunnu8 恰好在 1.76s 带着正主《兄弟》回来 —— 被弃。
    # 用户看到"4 条候选、没一本是那本书"= 搜不到，日志里 `候选=4` 却像成功。
    Mutation("召回", "收手不再要求「有确切命中」（噪声满屏就收手，正主被弃）",
             ENGINE,
             "                    _tight_ok = tight_streamed > 0",
             "                    _tight_ok = True",
             RECALL_TEST),
    Mutation("召回", "收手条件①②③永久关掉（一律等满软截止，召回回来了但慢 4.5s）",
             ENGINE,
             "                    _tight_ok = tight_streamed > 0",
             "                    _tight_ok = False",
             RECALL_TEST),
    Mutation("召回", "确切命中从不计数（等于那道门永远关着）",
             ENGINE,
             "                            if it.tight:\n"
             "                                tight_streamed += 1",
             "                            pass",
             RECALL_TEST),
    # ⚠ 2026-10-25 换靶：`tight_hits` 的口径从「扇出阶段累加值」改成
    #   「最终结果集里 tight 的条数」，旧靶点（`"tight_hits": tight_streamed,`）
    #   已经不存在。新靶点直接**复原今天这个 bug 本身**：
    #   把最终结果集换成扇出的累加值 → 联网兜底救回的正主又被记成 0。
    #   牙在 test_search_recall.py 场景⑤（本地全空、只有联网那条正主）。
    Mutation("召回", "确切只数扇出阶段（联网兜底救回的正主被记成 0 条）",
             ENGINE,
             '                "tight_hits": sum(1 for r in results if r.tight),',
             '                "tight_hits": tight_streamed,',
             RECALL_TEST),
    Mutation("召回", "收手日志里的确切条数写错（复盘时看不出是 0 条确切还是 13 条）",
             ENGINE,
             "                            len(raw), streamed, tight_streamed, elapsed,",
             "                            len(raw), streamed, streamed, elapsed,",
             RECALL_TEST),
    Mutation("召回", "收手判断没有唤醒机制（条件满足了也要等到下一个源回来）",
             ENGINE,
             "                wake = min(ceiling, SEARCH_MIN_WAIT) if elapsed < SEARCH_MIN_WAIT else ceiling",
             "                wake = ceiling",
             RECALL_TEST),
    Mutation("召回", "「醒来重判」被当成「等到底了」（0.1s 就收手并喂熔断器）",
             ENGINE,
             "                    if time.time() - t_search < ceiling - 0.02:\n"
             "                        continue",
             "                    if False:\n"
             "                        continue",
             RECALL_TEST),

    # ------- 源墙钟：wyshu 是「第二个没有上限的源」（2026-10-24） -------
    # 线上实测搜《我们猫猫不能听这些》：01:0x 耗时 20040ms 候选=0 未回=wyshu，
    # 5 分钟后同一本 7840ms 候选=1。差的就是 wyshu 这轮回没回来。
    Mutation("源墙钟", "wyshu 建索引到点照发下一次请求（8 个分类串行无上限）",
             WYSHU,
             "            if deadline is not None and time.time() >= deadline:\n"
             "                complete = False",
             "            if False:\n"
             "                complete = False",
             BUDGET_SRC_TEST),
    Mutation("源墙钟", "拼音兜底不认 deadline（第二段还是 8 次请求）",
             WYSHU,
             "            if left is not None and left <= 0.05:\n"
             "                logger.info(\"拼音兜底到点收手",
             "            if False:\n"
             "                logger.info(\"拼音兜底到点收手",
             BUDGET_SRC_TEST),
    # ------- 「声明了 6s，调用方只等 1.5s」+「预算不是墙钟」（2026-11-15） -------
    # 实测 12 本真实书名只 2 本命中；同步建索引 4.25s 而引擎 1.5s 就收手 →
    # 每轮都被截断 → 不落盘 → 永远冷 → 100% 白跑。修法：搜索只读缓存 + 后台建。
    Mutation("源墙钟", "冷索引改回同步建（必然被引擎 1.5s 收手整批扔掉，且永不落盘）",
             WYSHU,
             "        index = self._cached_index()\n"
             "        if index is None:\n"
             "            self._kick_build()\n",
             "        index = self._cached_index()\n"
             "        if index is None:\n"
             "            index = self._load_index(deadline=time.time() + self.SEARCH_BUDGET)\n"
             "        if False:\n",
             BUDGET_SRC_TEST),
    Mutation("源墙钟", "后台建索引没有单飞闸门（每轮搜索各起一份，同时压 8 个分类页）",
             WYSHU,
             '        if _BUILD_STATE["running"] or now - _BUILD_STATE["last"] < BUILD_RETRY:',
             "        if False:",
             BUDGET_SRC_TEST),
    Mutation("源墙钟", "单请求超时不跟剩余预算缩（常量上限 = 预算又变成纸糊的）",
             WYSHU,
             "                    with fast_mode(retries=0,\n"
             "                                   timeout=max(0.2, min(left, self.PINYIN_REQ_TIMEOUT))):",
             "                    with fast_mode(retries=0,\n"
             "                                   timeout=self.PINYIN_REQ_TIMEOUT):",
             BUDGET_SRC_TEST),
    # wikisource 同一母题的第二处：请求超时夹过了，但**退避睡眠**没夹 ——
    # 于是 6s 预算实测 7.33s（3 本真书 3/3，且 3/3 都是 0 条）。
    Mutation("源墙钟", "退避睡眠不夹剩余预算（声明 6s 实测 7.33s）",
             WIKISOURCE,
             "            seconds = min(seconds, left)",
             "            seconds = seconds",
             BUDGET_SRC_TEST),
    Mutation("源墙钟", "残缺索引也写缓存（缺口被固化 24 小时，而且最难被怀疑）",
             WYSHU,
             "        if books and complete:",
             "        if books:",
             BUDGET_SRC_TEST),
    Mutation("源墙钟", "索引为空也静默返回（熔断器永远学不到，每轮还在付时间）",
             WYSHU,
             '            self.note_error(RuntimeError("索引为空：分类页全部抓取失败"))',
             "            pass",
             BUDGET_SRC_TEST),
    # ---- kunnu8 搜索两通路无上限（2026-12-30，结清 12-29 欠账）----
    # ① 通路 1 不吃 fast_mode/墙钟 → 退回 fetch_text 默认 25s×2；
    # ② 通路 2 不传 timeout → 客户端默认 25s；
    # ③ 墙钟吃光了照发通道 2。
    Mutation("源墙钟", "kunnu8 通路 1 不吃墙钟/短超时（退回默认 25s×2）",
             KUNNU8,
             "            with wall_deadline(deadline), fast_mode(retries=0,\n"
             "                                                   timeout=SEARCH_BUDGET):\n"
             "                html = fetch_text(",
             "            if True:\n"
             "                html = fetch_text(",
             BUDGET_SRC_TEST),
    Mutation("源墙钟", "kunnu8 通路 2 不传 timeout（退回客户端默认 25s）",
             KUNNU8,
             "                    r = get_client().get(\n"
             '                        API_SEARCH, params={"search": keyword, "per_page": 20},\n'
             "                        timeout=_to)",
             "                    r = get_client().get(\n"
             '                        API_SEARCH, params={"search": keyword, "per_page": 20})',
             BUDGET_SRC_TEST),
    Mutation("源墙钟", "kunnu8 墙钟吃光了照发 WP REST（两通路共用预算形同虚设）",
             KUNNU8,
             "        if left <= 0.2:\n"
             '            logger.info("kunnu8 搜索两通路共用 %.1fs 预算已用完，"',
             "        if left <= -999:\n"
             '            logger.info("kunnu8 搜索两通路共用 %.1fs 预算已用完，"',
             BUDGET_SRC_TEST),

    # ---- 探针墙钟：wikisource._api 不认阶段墙钟 + BudgetSpent 被吞（2026-12-28）----
    # 12-27 把整段 deadline 传进 `_probe_one`，但 wikisource 的 probe 走
    # `_subpages → _api` / `_batch_texts → _api`，两处都没传 deadline，`_api`
    # 也不读 `current_deadline()` —— 5 次重试 + 递增退避照样能绕过 10s 探测段；
    # 两个包装又用 `except Exception` 把 BudgetSpent 吞成「没有子页面 / 正文」。
    Mutation("探针墙钟", "_api 不认阶段墙钟（probe 路径 5 次重试+退避绕过整段预算）",
             WIKISOURCE,
             "        cur = current_deadline()\n"
             "        wall_bound = cur is not None and (deadline is None or cur < deadline)\n"
             "        if wall_bound:\n"
             "            deadline = cur",
             "        cur = None\n"
             "        wall_bound = False",
             BUDGET_SRC_TEST),
    Mutation("探针墙钟", "墙钟到点抛 RuntimeError 而不是 BudgetSpent（被 probe 吞成 ok=False）",
             WIKISOURCE,
             "        return BudgetSpent(f\"阶段墙钟已用尽（维基文库 API）：{last or '预算用完'}\")",
             "        return RuntimeError(f\"阶段墙钟已用尽（维基文库 API）：{last or '预算用完'}\")",
             BUDGET_SRC_TEST),
    Mutation("探针墙钟", "入口处墙钟已过期时 break 成 RuntimeError（不发请求这件事对了，归因错了）",
             WIKISOURCE,
             "                if wall_bound:\n"
             "                    raise self._wall_spent(last)\n"
             "                last = last or TimeoutError(\"搜索预算用完，没再发请求\")",
             "                if wall_bound:\n"
             "                    break\n"
             "                last = last or TimeoutError(\"搜索预算用完，没再发请求\")",
             BUDGET_SRC_TEST),
    Mutation("探针墙钟", "_subpages_raw 吞掉 BudgetSpent（probe 从「未验完」变成 ok=False）",
             WIKISOURCE,
             "        except (BudgetSpent, LocalCooldown):\n"
             "            # 阶段墙钟到点 / 本地冷却：不是\"没有子页面\"，原样交给上层归因。\n"
             "            raise",
             "        except ():\n"
             "            # 阶段墙钟到点 / 本地冷却：不是\"没有子页面\"，原样交给上层归因。\n"
             "            raise",
             BUDGET_SRC_TEST),
    Mutation("探针墙钟", "_batch_texts 吞掉 BudgetSpent（probe 从「未验完」变成 ok=False）",
             WIKISOURCE,
             "            except (BudgetSpent, LocalCooldown):\n"
             "                raise\n"
             "            except Exception as e:  # noqa: BLE001\n"
             "                logger.debug(\"批量抓取失败: %s\", e)",
             "            except ():\n"
             "                raise\n"
             "            except Exception as e:  # noqa: BLE001\n"
             "                logger.debug(\"批量抓取失败: %s\", e)",
             BUDGET_SRC_TEST),

    # ------- 学站吞吐：单站成本必须与预算同量级 -------
    # 线上实测：120 秒预算只学完 0~1 个站（还剩 23 个），因为抓首页没走
    # fast_mode，一个死站最坏 200 秒。见 app/discovery.py 的注释。
    Mutation("learn", "学站抓首页不走 fast_mode（死站最坏 200 秒）",
             DISCOVERY,
             "            with fast_mode(retries=0, timeout=_LEARN_FETCH_TIMEOUT):\n"
             "                try:\n"
             "                    html, final = fetch_text(page_url, with_url=True)\n"
             "                except Exception:  # noqa: BLE001\n"
             "                    page_url = f\"http://{host}/\"      # 老站只有 http\n"
             "                    html, final = fetch_text(page_url, with_url=True)",
             "            try:\n"
             "                html, final = fetch_text(page_url, with_url=True)\n"
             "            except Exception:  # noqa: BLE001\n"
             "                page_url = f\"http://{host}/\"      # 老站只有 http\n"
             "                html, final = fetch_text(page_url, with_url=True)",
             REGISTRY_TEST),
    Mutation("learn", "每站预算比最坏单站成本还小（「还剩 N 个」变成假数）",
             DISCOVERY,
             "_LEARN_BUDGET_PER_SITE = 16.0",
             "_LEARN_BUDGET_PER_SITE = 8.0",
             REGISTRY_TEST),

    # ------- 联网兜底也要认「客户端已断开」（test_discover_fallback §6）-------
    # 这一段原先完全不认 should_stop，而它是最贵的一段（3~10 秒）。
    # 后果：用户走了还在往外搜，且 aborted 漏报 → 断连测试偶发假红。
    # ⚠ 只在 `_discover` 内部检查一次就够了（外层再查是死代码，已删）；
    #   这条突变就是"内部不检查"——反证能抓住。
    Mutation("discstop", "多词联网兜底中途断了也不停（继续搜下一个词）",
             ENGINE,
             "                if should_stop and should_stop():\n"
             "                    logger.info(\"客户端已断开，联网兜底提前收手（还有 %d 个词没搜）\",\n"
             "                                len(looks) - i_look)\n"
             "                    break",
             "                if False:\n"
             "                    logger.info(\"客户端已断开，联网兜底提前收手（还有 %d 个词没搜）\",\n"
             "                                len(looks) - i_look)\n"
             "                    break",
             FALLBACK_TEST),

    # ------- HTTP 客户端：切换 verify 不许关掉别人的 client -------
    # 线上实证（02:54 搜《斗破苍穹》）：两个不同的源在同一秒报
    # `Cannot send a request, as the client has been closed.` ——
    # 一个自签站触发 TLS 降级，把并发线程正在用的 client 关了。
    Mutation("httpclient", "切 verify 时把别的槽位一起关掉（老实现，跨线程关死）",
             UTILS,
             "        cur = _make_client(verify=verify, use_proxy=use_proxy)\n",
             "        for _c in list(_clients.values()):\n"
             "            _c.close()\n"
             "        _clients.clear()\n"
             "        cur = _make_client(verify=verify, use_proxy=use_proxy)\n",
             HTTP_TEST),
    Mutation("httpclient", "拿到已关闭的 client 也不重建（请求必然报 client closed）",
             UTILS,
             "        if cur is not None and not cur.is_closed:\n"
             "            return cur",
             "        if cur is not None:\n"
             "            return cur",
             HTTP_TEST),

    # ------- 「推荐」独立 tab 的接线（tools/test_ranks.py P 段）-------
    Mutation("rankstab", "底栏没有「推荐」入口（手机上永远进不去推荐页）",
             INDEX_HTML,
             '  <button data-nav="ranks"><i>🏆</i>推荐</button>\n',
             "",
             RANKS_TEST),
    Mutation("rankstab", "#view-ranks 被改名（nav() 切过去找不到页，白屏）",
             INDEX_HTML,
             '<section id="view-ranks" class="hidden" data-view>',
             '<section id="view-ranks-x" class="hidden" data-view>',
             RANKS_TEST),
    Mutation("rankstab", "nav() 的页面清单漏了 ranks（推荐页永远切不进去）",
             SHELL_JS,
             '["home", "ranks", "shelf", "files"]',
             '["home", "shelf", "files"]',
             RANKS_TEST),
    Mutation("rankstab", "深链 #ranks 落到发现页（分享出去的推荐页链接失效）",
             MAIN_JS,
             'else if (h === "#ranks") nav("ranks");',
             'else if (h === "#ranks") nav("home");',
             RANKS_TEST),
    Mutation("rankstab", "searchFromHash 不再切回发现页（推荐页点书名像没反应）",
             DISCOVER_JS,
             '  nav("home");\n  $("#q").value = kw;',
             '  $("#q").value = kw;',
             RANKS_TEST),
    Mutation("rankstab", "降级 JS 点书名绕开 searchFromHash（不切回发现页）",
             RANKS_JS,
             "      searchFromHash(t);",
             '      $("#q").value = t;',
             RANKS_TEST),
    Mutation("rankstab", "把折叠样式加回来（死代码复活，没人会发现）",
             APP_CSS,
             ".ranks[hidden]{display:none}",
             ".ranks[hidden]{display:none}\n.ranks.folded .rk-body{display:none}",
             RANKS_TEST),
    Mutation("rankstab", "推荐页拿不到目录时不说话（点进去一片空白）",
             RANKS_VUE,
             '    <div v-if="!kinds.length" class="rk-err" id="ranksKindsErr">\n'
             '      {{ kindsError || "榜单暂时取不到。" }}\n'
             '      <n-button id="ranksKindsRetry" size="tiny" quaternary @click="retryKinds">重试</n-button>\n'
             '    </div>\n',
             "",
             RANKS_TEST),
    Mutation("rankstab", "降级路径退回静默留白（hidden 掉整块）",
             RANKS_JS,
             "  } catch {\n"
             "    box.hidden = false;\n"
             "    box.innerHTML = '<div class=\"rk-err\" id=\"ranksKindsErr\">'\n"
             "      + \"榜单目录没拿到 —— 可能是网络不通，或访问令牌过期了。</div>\";\n"
             "  }",
             "  } catch {\n"
             "    box.hidden = true;\n"
             "  }",
             RANKS_TEST),
    Mutation("rankstab", "切页不回顶（落地上个页面的半截位置）",
             SHELL_JS,
             "  try { window.scrollTo(0, 0); } catch {}\n",
             "",
             RANKS_TEST),
    Mutation("rankstab", "首页空态的去处指错页（去推荐 → 去书架）",
             DISC_VUE,
             'location.hash = "#ranks"',
             'location.hash = "#shelf"',
             RANKS_TEST),
    Mutation("rankstab", "不记住上次看的榜单类别（每次回到总点击榜）",
             RANKS_VUE,
             '    PRE.set("ranksKind", kind);   // 换过类别就记住（见 cur 的注释）',
             "",
             RANKS_TEST),
    # ⚠ 这条不是"少个功能"，是"点了没反应"：nav() 用 replaceState 改 hash
    #   不触发 hashchange，main.js 的 _lastHash 靠这个广播才跟得上。
    #   删掉广播后，「推荐页 → 发现 → 再点去推荐逛逛」会静默不动。
    Mutation("rankstab", "nav() 不广播 hash（去推荐逛第二次点不动）",
             SHELL_JS,
             '  bus.emit("shell:nav", name);\n',
             "",
             RANKS_TEST),
    # ⚠ 极简档被删的后果不是"不好看"，是按钮掉到折线以下、用户看不见。
    #   真机侧由 test_buttons 固定两个真实视口钉住，这里钉住别把规则清掉。
    Mutation("rankstab", "首屏空态丢掉极简档（第二张插画把入口顶到折线以下）",
             DISC_VUE,
             "#homeEmpty.no-books .empty-art { display: none; }\n",
             "",
             RANKS_TEST),

    # ------------------------------------------------------------------
    # 可搜源必须真的在按关键词搜（tools/test_search_trust.py）
    # ------------------------------------------------------------------
    # 线上实测（2026-10-21）：21 个"已学会搜索"的站里 **9 个是假的**。
    # 它们形如 `/?q={kw}`，站点不认这个参数，照常返回首页/分类导航 ——
    # 首页当然有一堆"像章节的链接"，旧判据（数到 ≥3 条就算成）全放过。
    # 后果不是"搜出错书"，而是"综合 N 站"这个数字掺水：
    # 那 9 个站永远贡献不了结果，每次搜索却要多打它们一遍。
    Mutation("trust", "控制实验恒放行（等于没做控制实验，假模板照样学会）",
             SITELEARN,
             '    if not control_kw:\n        return "unknown"',
             '    if True:\n        return "unknown"',
             TRUST_TEST),
    Mutation("trust", "learn_site 跳过控制实验（只数链接就认）",
             SITELEARN,
             "        if control_says_fake(tpl, host, enc=enc, scheme=scheme, method=method,",
             "        if False and control_says_fake(tpl, host, enc=enc, scheme=scheme, method=method,",
             TRUST_TEST),
    Mutation("trust", "阈值放宽到 0.9（假站的分类导航页就漏过去了）",
             SITELEARN,
             "CONTROL_SAME_RATIO = 0.5",
             "CONTROL_SAME_RATIO = 0.9",
             TRUST_TEST),
    Mutation("trust", "scheme 写死 https（老站只有 http，明明有 form 也验不过）",
             SITELEARN,
             '        if s in ("http", "https"):\n            return s\n    return detect_scheme(host)',
             '        s = ""\n    return "https"',
             TRUST_TEST),
    Mutation("trust", "爆破表又把 `/?s=` 挪到后面（预算覆盖不到 = 表里没有）",
             SITELEARN,
             '    for path in ("/?s=", "/?q=", "/?search="):',
             '    for path in ("/?q=", "/?search="):',
             TRUST_TEST),
    # 线上实测：第一轮复核只撤掉 5 个（该撤 9 个），漏掉的都是"库里没有
    # 这本书的书名"或"这本书在这站搜不到"的站 —— 通用书名兜底就是补这个洞。
    Mutation("trust", "复核只用库里的书名探测（没书名的假站永远漏过去）",
             DISCOVERY,
             "        if sitelearn.CANARY_KW not in probes:\n"
             "            probes.append(sitelearn.CANARY_KW)",
             "        if False:\n"
             "            probes.append(sitelearn.CANARY_KW)",
             TRUST_TEST),
    # 线上实测：www.xxsy.net 上一轮"没判出结论"（站上那本书搜不到）却被盖了
    # 已核实的章，于是它带着假模板活到下一轮，再也不会被检查。
    # ⚠ 原先这里有一条「复核没结论也盖章」，现在由 `verdict` 组的同名突变负责
    #   （锚点更短、覆盖三态语义）—— 留两条只会有一条先脱节，白吵。

    # ------------------------------------------------------------------
    # 学站失败账必须带学习器版本号（tools/test_registry.py）
    # ------------------------------------------------------------------
    # 线上 92 个站没有搜索模板，其中 89 个 search_fail 顶到 3（永久放弃），
    # 而那批失败正是学习器自己的缺陷造成的。修好学习器却不动历史计数，
    # 那 89 个站仍然被挡在门外 —— 用户看到的可搜源**一个都不会变**。
    Mutation("learnver", "判失败次数时不看版本号（学习器改好了也救不回那 89 个站）",
             REGISTRY,
             '    if int(site.get("search_fail_ver") or 0) != LEARN_VER:\n'
             "        return 0\n"
             '    return int(site.get("search_fail") or 0)',
             '    return int(site.get("search_fail") or 0)',
             REGISTRY_TEST),
    Mutation("learnver", "换版本后第一次失败不重置计数（旧账立刻又被抄回来）",
             REGISTRY,
             '        if int(cur.get("search_fail_ver") or 0) != LEARN_VER:\n'
             '            cur["search_fail"] = 0\n',
             "",
             REGISTRY_TEST),
    Mutation("learnver", "复核清单挑不出旧模板（学好了也清不掉库里那 9 个假的）",
             REGISTRY,
             '        if int(s.get("search_ver") or 0) >= LEARN_VER:\n            continue',
             "        if True:\n            continue",
             REGISTRY_TEST),
    Mutation("learnver", "撤假模板时用 pop（合并落盘时又复活，撤了等于没撤）",
             REGISTRY,
             '        cur["search_tpl"] = ""\n        cur["search_enc"] = ""',
             '        cur.pop("search_tpl", None)\n        cur["search_enc"] = ""',
             REGISTRY_TEST),
    Mutation("learnver", "学站清单不按书页证据排序（船艇站/百科站排到小说站前面）",
             REGISTRY,
             '        out.append((-has_book, -has_toc, -int(site.get("ok") or 0), host))',
             '        out.append((0, -has_toc, -int(site.get("ok") or 0), host))',
             REGISTRY_TEST),
    Mutation("learnver", "探测词不剥页面标题的尾巴（拿「…最新章节列表」去搜，一搜一个空）",
             REGISTRY,
             "            if t.endswith(junk) and len(t) > len(junk) + 1:",
             "            if False and t.endswith(junk) and len(t) > len(junk) + 1:",
             REGISTRY_TEST),
    # ---------------- 上线链条本身（tools/test_ship_chain.py）----------------
    # ⚠ 这一组破坏的是 `tools/ship.py` —— 破坏"上线动作"本身。
    #   失败方式统一是「所有测试都绿，但该做的事没做」，没有一条会报错：
    #   不推送（GitHub 落后）、谎报推送成功、清单文件名写错（那套静默没跑）、
    #   推送这一步的 print 只剩注释里那份（判据用全文匹配就恒真了）。
    Mutation("chain", "链条里不调 push_github（线上是新代码、GitHub 还是旧的）",
             SHIP_PY,
             "            if not push_github():",
             "            if False:",
             CHAIN_TEST),
    Mutation("chain", "找不到 git 也当成功（谎报推送完成，重建服务器时才知道）",
             SHIP_PY,
             '        print(f"  ✗ 找不到 git，没法推送：{e}")\n        return False',
             '        print(f"  ✗ 找不到 git，没法推送：{e}")\n        return True',
             CHAIN_TEST),
    Mutation("chain", "工作区有改动没提交也当成功（线上新、GitHub 空，链条却报全绿）",
             SHIP_PY,
             '                  "再 `git push` 补一次即可，**不用重跑 ship**。")\n'
             '            return 1',
             '                  "再 `git push` 补一次即可，**不用重跑 ship**。")\n'
             '            return 0',
             CHAIN_TEST),
    Mutation("chain", "清单里文件名写错（那套测试静默没跑，清单却照样显示全绿）",
             SHIP_PY,
             '    ("test_ship_chain.py", "上线链条完整"),',
             '    ("test_ship_chainX.py", "上线链条完整"),',
             CHAIN_TEST),
    Mutation("chain", "清单项不写说明（清单是给人看的，空说明等于没写）",
             SHIP_PY,
             '    ("test_motion.py", "动效层规矩"),',
             '    ("test_motion.py", "   "),',
             CHAIN_TEST),
    Mutation("chain", "推送步骤的 print 删掉（`[4/4]` 只剩注释里那份 → 全文匹配恒真）",
             SHIP_PY,
             '    print("\\n[4/4] 推送到 GitHub")',
             '    print("\\n推送到 GitHub")',
             CHAIN_TEST),
    # ---------------- 搜索模板必须真能带关键词（tools/test_registry.py）----------------
    # ⚠ 背景：线上 14 个「可搜源」里 6 个的模板是 `/search.html` 这种裸路径，
    #   关键词根本没发给站点，打开的是搜索页/首页（本来就有一堆书）——
    #   所以"链接数够多"判真、控制实验也判不了假，全静默。
    #   这一组破坏的就是那道防线：判据、写入口、自愈、扇出结构性矛盾。
    Mutation("kwless", "`tpl_carries_kw` 恒真（裸路径也算能搜 → 假站全放进来）",
             SITELEARN,
             '    if "{kw}" in (tpl or ""):\n        return True',
             "    if True:\n        return True",
             REGISTRY_TEST),
    Mutation("kwless", "`is_searchable` 不再校验模板能不能带关键词（库里假模板变回可搜）",
             REGISTRY,
             "    return (has_search_tpl(site) and _tpl_can_search(site)\n"
             "            and is_healthy(site) and not search_parked(site)\n"
             "            and not site_content_gated(site))",
             "    return (has_search_tpl(site) and is_healthy(site)\n"
             "            and not search_parked(site)\n"
             "            and not site_content_gated(site))",
             REGISTRY_TEST),
    Mutation("kwless", "`note_search_tpl` 来者不拒（裸路径模板照样进库）",
             REGISTRY,
             '    if not tpl_carries_kw(tpl, method=method, body=body):\n'
             '        logger.info("拒收带不了关键词的搜索模板 %s：%s", host, tpl)\n'
             '        return False',
             "    if False:\n        return False",
             REGISTRY_TEST),
    Mutation("kwless", "自愈不清带不了关键词的模板（库里 6 个假站永远留着）",
             REGISTRY,
             '        if tpl_carries_kw(tpl, method=(site.get("search_method") or "get"),\n'
             '                          body=site.get("search_body")):\n'
             "            continue",
             "        if True:\n            continue",
             REGISTRY_TEST),
    # ⚠ 这里**故意没有**「清理不同步 updated」这条突变：
    #   实测它单独破坏不会红 —— `_read_disk()` 落盘前也会跑一遍自愈，
    #   盘上那份已经被清过了，于是 merge 两边一致。两处互为兜底，
    #   破坏任一处都不坏事，反证测不出来。硬塞一条只会变成"存活"的噪声。
    #   对应的行为判据在 tools/test_registry.py「清理结果真落了盘」。
    # ---------------- 自有来源扇出的结构性矛盾（tools/test_registry_source.py）----------------
    Mutation("kwless", "并发退回 6（14 个站要跑 3 轮，结构上必然超预算）",
             REGISTRY_SOURCE,
             "SEARCH_WORKERS = 24",
             "SEARCH_WORKERS = 6",
             REGSRC_TEST),
    Mutation("kwless", "单站超时退回 8s（比总预算 7s 还长 —— 一个慢站拖垮整批）",
             REGISTRY_SOURCE,
             "SEARCH_SITE_TIMEOUT = 3.5",
             "SEARCH_SITE_TIMEOUT = 8.0",
             REGSRC_TEST),
    Mutation("kwless", "超预算日志只说「先用已有结果」（看不出卡在几个站）",
             REGISTRY_SOURCE,
             '            logger.info("自有来源搜索超预算（%d/%d 个站已答完、%.1fs），先用已有结果 %d 条；"\n'
             '                        "没答完的是 %s",\n'
             "                        done, len(ordered), time.time() - t0, len(results),\n"
             '                        ", ".join(left_hosts) or "-")',
             '            logger.info("自有来源搜索超预算，先用已有结果")',
             REGSRC_TEST),
    # ---------------- 源吞异常也要熔断（tools/test_source_health.py）----------------
    # ⚠ 线上实测：熔断器一天**一次都没触发**，因为源自己 catch 掉异常后 return []，
    #   引擎当成"答话了、只是没这本书"→ note_ok 清零。
    #   结果 wikisource 110 次 SSL 超时 + xbqg5200 55 次 403，全部白等。
    Mutation("kwless", "引擎忽略源吞掉的异常（熔断器永远收不到失败）",
             ENGINE,
             "                if items or not err:",
             "                if True:",
             HEALTH_TEST),
    # ---------------- 控制实验三态：两轮定案（tools/test_search_trust.py）----------------
    # ⚠ 背景：单次采样判真假会翻着玩 —— `www.zxs8.net` 上一轮因为限流吐静态页、
    #   两次结果集不同 → 判"真"→ 盖了"已核实"章 → 再也不查；这一轮实测
    #   真书名 9 条 / 搜不到的书名 9 条、Jaccard 1.00（铁假）。
    #   现在：两轮都判假才撤、两轮都判真才盖章、有分歧=没结论（下次再查）。
    Mutation("verdict", "请求失败也算真站证据（打不开的站会被当成「已核实」盖章）",
             SITELEARN,
             '        if state == "error":',
             '        if state == "error":\n            diff_rounds += 1',
             TRUST_TEST),
    Mutation("verdict", "一轮判假就撤（单次采样翻转就误撤真站）",
             SITELEARN,
             "    if same_rounds >= need:",
             "    if same_rounds >= 1:",
             TRUST_TEST),
    Mutation("verdict", "「请求成功但 0 条」当成请求失败（真站全被判成没结论，每晚白查）",
             SITELEARN,
             '        return 0, set(), "empty", 0\n    return len(toc), urls, "ok", 0',
             '        return 0, set(), "error", 0\n    return len(toc), urls, "ok", 0',
             TRUST_TEST),
    Mutation("verdict", "复核把「没结论」也盖章（假站从此免检 —— xxsy/zxs8 就是这么躲过去的）",
             DISCOVERY,
             "        if real:",
             "        if True:",
             TRUST_TEST),
    Mutation("verdict", "学到的模板直接盖「已核实」章（学过=核实过，单轮翻转的假站直接上岗）",
             REGISTRY,
             '        cur["search_ver"] = 0\n'
             '        cur["search_fail"] = 0          # 学会了，失败账清零',
             '        cur["search_ver"] = LEARN_VER\n'
             '        cur["search_fail"] = 0          # 学会了，失败账清零',
             REGISTRY_TEST),
    Mutation("verdict", "真实探测 0 条也去跑控制实验（「控制词也 0 条」被当成真站证据 → 盖章）",
             SITELEARN,
             "    if not hits or not urls:",
             "    if False:",
             TRUST_TEST),
    # ---------------- 搜不出东西的站不许算「可搜源」（tools/test_registry.py）----------------
    # ⚠ 背景：线上 15 个「可搜源」里 **7 个拿任何关键词都抽不出一条书链接**
    #   （POST 落回「搜索_首页」/ 前端渲染 SPA / 吞掉 `?s=` 回首页 / 403），
    #   而界面照报 15 个 —— 数字是虚的，每次搜索还白占一个并发名额。
    #   这一组破坏的就是「如实记账 → 连记到顶 → 作废模板重学」这条链。
    Mutation("srchdead", "把所有「抽不到链接」的页面都当空结果页（坏模板永远不作废、永不重学）",
             REGISTRY_SOURCE,
             "        empty_page = (not items) and _looks_like_empty_result(html, keyword)",
             "        empty_page = (not items)",
             REGSRC_TEST),
    Mutation("srchdead", "raw=0 也记成 miss（形态失败永远攒不满 → 不作废、永不重学）",
             REGISTRY,
             "            if _now_ts - _last_shape > SHAPE_BURST_WINDOW:\n"
             "                cur[\"search_shape\"] = int(cur.get(\"search_shape\") or 0) + 1",
             "            if _now_ts - _last_shape > SHAPE_BURST_WINDOW:\n"
             "                cur[\"search_miss\"] = int(cur.get(\"search_miss\") or 0) + 1",
             REGISTRY_TEST),
    Mutation("srchdead", "攒到顶也留着坏模板（只清 search_ver，每晚白查、永远不重学）",
             REGISTRY,
             '            cur["search_tpl"] = ""\n',
             "",
             REGISTRY_TEST),
    Mutation("srchdead", "「搜出过一次」不再清零形态失败账（好站被偶发拦截慢慢判死）",
             REGISTRY,
             '            cur["search_hit"] = int(cur.get("search_hit") or 0) + 1\n'
             '            cur["search_shape"] = 0',
             '            cur["search_hit"] = int(cur.get("search_hit") or 0) + 1',
             REGISTRY_TEST),
    Mutation("srchdead", "不优先取「标题含关键词」的候选（正主排第 7 位就被截掉）",
             REGISTRY_SOURCE,
             "            items = keyed + rest",
             "            items = rest + keyed",
             REGSRC_TEST),
    # ⚠ 靶点重锚（2026-11-17）：异常分支里的 `if not slow:` 已换成
    #   `if why != registry.FAIL_SLOW:`（判据收进 `registry.site_fault_why()`），
    #   旧片段当场脱节 —— 由 `test_ship_chain` 的「★ 没有脱节的突变」提前发现，
    #   否则要等 17 分钟全量跑完才看见。
    Mutation("srchdead", "「抓取就打不开」不记形态失败（403 站永久赖在可搜源里）",
             REGISTRY_SOURCE,
             "            if why != registry.FAIL_SLOW:\n                registry.note_search_result(host, hits=0, raw=0)",
             "            if False:\n                registry.note_search_result(host, hits=0, raw=0)",
             REGSRC_TEST),
    Mutation("srchdead", "超时也记形态失败（我们自己等得不够，却把站作废了）",
             REGISTRY_SOURCE,
             "            if why != registry.FAIL_SLOW:\n                registry.note_search_result(host, hits=0, raw=0)",
             "            if True:\n                registry.note_search_result(host, hits=0, raw=0)",
             REGSRC_TEST),
    # 换个新模板 = 换了一次假设，旧模板的账不能接着算（否则新模板一定被挡死/护死）
    Mutation("srchdead", "重学不清形态失败账（新模板一上来就被旧账挡死，永远没机会）",
             REGISTRY,
             '        cur["search_hit"] = 0\n        cur["search_shape"] = 0',
             '        cur["search_hit"] = 0',
             REGISTRY_TEST),
    Mutation("srchdead", "重学不清「搜出过」（旧模板的成绩护着新坏模板，永久留着白打）",
             REGISTRY,
             '        cur["search_hit"] = 0\n        cur["search_shape"] = 0',
             '        cur["search_shape"] = 0',
             REGISTRY_TEST),
    # ---------------- 卡死/超时也必须兜住（tools/test_source_budget.py、
    #                  tools/test_source_health.py 的「卡死不返回」组）----------------
    # ⚠ 线上实测（2026-10-21）：`wikisource.search()` 单次 **186.9 秒**才返回。
    #   引擎 20 秒就收手，那个线程还活 167 秒 —— 占着线程和连接池，
    #   同期别的搜索偶发 0 条（同一本书 6 分钟内一次 0 条、一次 1 条）。
    #   两个缺口：① 源自己没有时间上限；② 收手时把卡死的源一丢了之，
    #   连熔断器都不知道它挂过（熔断器只统计"跑完但抛异常"的源）。
    Mutation("hung", "源不看 deadline（到点了还照发下一次请求）",
             WIKI,
             "            if deadline is not None and time.time() >= deadline:",
             "            if False:",
             BUDGET_SRC_TEST),
    Mutation("hung", "搜索预算用光仍串第二次查询（186 秒就是它串出来的）",
             WIKI,
             "        if not hits and time.time() < deadline:",
             "        if not hits:",
             BUDGET_SRC_TEST),
    Mutation("hung", "引擎收手时不清算「卡住没答话」的源（熔断器永远学不到）",
             ENGINE,
             "            if hit_deadline and pending and not _stop():",
             "            if False:",
             HEALTH_TEST),
    # ---------------- 冷却退避 + 跨重启记忆（tools/test_source_health.py）----------
    # ⚠ 2026-10-22 线上实测：维基文库是境外站，云端 SSL 握手**必**超时。
    #   固定 15 分钟冷却 = 每小时被放进来试 4 次，每次都让一次真实搜索陪它等；
    #   `cache` 里没有任何地方记着"这个源打不通"，每次 sync/重启又从头试一遍。
    #   四条改动全都不报错，只表现为"搜索一直慢、答不完"。
    Mutation("backoff", "冷却不退避（死源永远按最短的 15 分钟一轮回来）",
             HEALTH_PY,
             '                dur = min(base * (BACKOFF ** (s["streak"] - 1)), MAX_COOLDOWN)',
             "                dur = min(base, MAX_COOLDOWN)",
             HEALTH_TEST),
    Mutation("backoff", "冷却不封顶（连挂十几次 = 冷却涨到几年，等于永久拉黑）",
             HEALTH_PY,
             '                dur = min(base * (BACKOFF ** (s["streak"] - 1)), MAX_COOLDOWN)',
             '                dur = base * (BACKOFF ** (s["streak"] - 1))',
             HEALTH_TEST),
    Mutation("backoff", "答话一次不清连续轮数（抖动型的源被一路按 8 小时冷却）",
             HEALTH_PY,
             "            had = self._st.pop(name, None) is not None",
             "            _s = self._st.get(name)\n"
             "            had = _s is not None\n"
             "            if _s:\n"
             "                _s[\"until\"] = 0\n"
             "                _s[\"fails\"] = 0",
             HEALTH_TEST),
    Mutation("backoff", "熔断状态不落盘（每次重启都忘光，重启后第一搜又陪坏源等满一轮）",
             HEALTH_PY,
             # ⚠ 锚点别挂在 docstring 上：2026-10-26 改了 `_save` 的说明文字，
             #   旧靶点（连 docstring 一起匹配）当场脱节 —— 而 ship 的静态自检
             #   会因此把「有 7 个突变脱节」报成基线红。靶点要挂在**会变的行为**
             #   上（这里：`_save` 的前两行守卫 + 紧接着的第一句实现）。
             "        if not self._path:\n"
             "            return\n"
             "        now = time.time()\n"
             "        with self._lock:\n"
             "            data: dict[str, Any] = {}",
             "        if True:\n"
             "            return\n"
             "        now = time.time()\n"
             "        with self._lock:\n"
             "            data: dict[str, Any] = {}",
             HEALTH_TEST),
    Mutation("backoff", "读回落盘时不校验到期（旧文件里的过期条目被塞进内存账本）",
             HEALTH_PY,
             # ⚠ 必须带上下一行的注释来定位：2026-10-26 起 `if until <= now:`
             #   在读回（`_ensure_loaded`）和落盘（`_save`）各有一处，
             #   只写那一行会**多处命中**，反证就会改错地方（test_ship_chain 会红）。
             "                if until <= now:\n"
             "                    # 「丢」不等于「忘」：",
             "                if until <= 0:\n"
             "                    # 「丢」不等于「忘」：",
             HEALTH_TEST),

    # ---------------- 超时 ≠ 站点挂了（tools/test_registry_source.py）----------------
    # ⚠ 单站只给 3.5 秒，慢站必然超时；超时若记成 fail_down，
    #   `is_healthy` 的 `down >= 3 and down > ok*2` 会把慢站往死里推 ——
    #   线上 350.ooo 当时 ok=35 / fail_down=70，再超时一次就从可搜源里消失。
    Mutation("slow", "分类器把超时也当成站点故障（慢站被慢慢判死）",
             UTILS,
             '    if isinstance(e, httpx.TimeoutException):\n        return "slow"',
             '    if isinstance(e, httpx.TimeoutException):\n        return "other"',
             REGSRC_TEST),
    Mutation("slow", "分类器把「连不上」也算成慢（死站永远清不掉）",
             UTILS,
             "    if isinstance(e, _CONNECT_DEAD):\n        return \"connect\"",
             "    if isinstance(e, _CONNECT_DEAD):\n        return \"slow\"",
             REGSRC_TEST),
    Mutation("slow", "分类器不沿 __cause__ 下钻（永远只看到 RuntimeError → 全归 other）",
             UTILS,
             "    if isinstance(e, RuntimeError) and cause is not None:\n        e = cause",
             "    if False:\n        e = cause",
             REGSRC_TEST),

    # ---------------- 判据会不会说真话（2026-10-22 复盘）----------------
    # ⚠ 这一组的失败方式不是"功能坏了"，而是**日志/库在撒谎** ——
    #   复盘每天要靠这两处判断"这本书为什么没搜到"，它们一撒谎，
    #   排查方向就是错的。2026-10-22 实测：库里有 8 个站同时是
    #   `searchable=True` 和 `why=复核：模板不认关键词（假搜索）`，
    #   照着这句话去查「假站为什么还在扇出」白花半小时，最后证明
    #   那 8 个站的模板都真的带 `{kw}`（5 个走 POST body）—— 库是好的。
    Mutation("verdict", "重学成功后不清旧模板的死因（库同时说「能搜」和「假搜索」）",
             REGISTRY,
             '        cur["search_fail_why"] = ""',
             '        cur["search_fail_why"] = cur.get("search_fail_why") or ""',
             REGISTRY_TEST),
    Mutation("verdict", "核实超预算时不报「还剩几个没核」（悄悄收手）",
             DISCOVERY,
             "        left = max(0, len(futs) - checked)",
             "        left = 0",
             DISCOVER_ASYNC_TEST),
    Mutation("verdict", "读库自愈不清陈旧死因（模板已换、旧结论还在撒谎）",
             REGISTRY,
             '        site["search_fail_why"] = ""',
             '        site["search_fail_why"] = site.get("search_fail_why") or ""',
             REGISTRY_TEST),
    Mutation("verdict", "自愈不看有没有模板就清死因（把有效结论一起抹掉）",
             REGISTRY,
             '        if not (site.get("search_tpl") or "").strip():\n            continue',
             '        if False:\n            continue',
             REGISTRY_TEST),

    # ---------------- 三字以上「多粘一个字」不许算确切命中（2026-12-12 复盘）----
    # ⚠ 线上/本地实测：搜《白夜行》`候选=5 确切=5`，其中一本是《白夜行者》
    #   （葵花三式，tadu.com/book/825483/）—— 另一本书，却被判 tightness=1.0；
    #   《尘埃落定》里的《见尘埃落定》（16 章）同样冒充确切命中。
    #   根因是 `allow = max(1, len(kw)//3)` 这条**按字数**的容差：装饰（分类前缀/
    #   序号/括号/SEO 尾巴）早就剥干净了，剥完还剩的字就是书名本身。
    #   后果与 10-26「嘿兄弟」同源：rank() 只留 tight、收手门（_tight_ok）
    #   被假正主喂饱 → 慢源的真书没回来就收手，日志还写着 `确切=N`。
    #   ⚠ 靶点重锚：原来钉的是 `allow = ...` 与 `if extra <= allow:` 两行，
    #   2026-12-12 撤掉字数容差后那两行不存在了（脱节会被 test_ship_chain 抓到）。
    Mutation("tight", "多粘一个字也算确切命中（白夜行者冒充《白夜行》）",
             RELEVANCE,
             "    return 0.5 if extra == 1 else 0.0",
             "    return 1.0 if extra <= 1 else 0.0",
             REL_TEST),
    Mutation("tight", "退回按字数给容差（三字以上多 1 字全算确切命中）",
             RELEVANCE,
             "    return 0.5 if extra == 1 else 0.0",
             "    return 1.0 if extra <= max(1, len(kw) // 3) else 0.0",
             REL_TEST),
    Mutation("tight", "不剥括号尾巴（《微微一笑很倾城（顾漫 著）》被判成另一本）",
             RELEVANCE,
             "    s = _strip_tail_paren(s.strip())",
             "    s = s.strip()",
             REL_TEST),
    Mutation("tight", "剥尾剥空了也不退回（《全集》《小说》的归一化键直接消失）",
             RELEVANCE,
             "    s = tail_cut if len(tail_cut) >= 2 else s",
             "    s = tail_cut",
             REL_TEST),

    # ---------------- 假搜源：轮换列表要能在**源头**被挡住（2026-10-28 复盘）------
    # ⚠ 线上实测：`www.31xss.com` / `www.dushu.co` / `www.kepub.net` /
    #   `www.taishuaile.com` / `www.taiminc.com` 五站（14 个可搜源里的 5 个）的
    #   "搜索页"每次吐一批**不同的**无关书（搜「三体」回《全能大佬是团宠》）。
    #   控制实验比的是"换个词结果集变不变"，轮换列表每轮都变 → **恒判真**
    #   → 判假撤不掉（试过补「标题相关性」判假，实测会误杀 biqusa 这种真站，
    #   已否决）。所以改在源头：`RegistrySource._search_one` 里，标题和作者
    #   连一个搜索词都没有的条目**不许当候选**。
    #   这组突变要证明的是：这条过滤**真的有牙**（关掉它假站就灌回来），
    #   而且三个反向陷阱都钉住了（整串比对 / 只看标题 / 单字不回落）。
    Mutation("假搜源", "源头过滤关掉（假站 6 条无关书重新变成候选）",
             REGSRC,
             "            if terms and not _mentions(terms, title, author):",
             "            if False:",
             REGSRC_TEST),
    Mutation("假搜源", "作者命中不算数（搜作者名时全站清零）",
             REGSRC,
             "    return bool(na) and any(t in na for t in terms)",
             "    return False",
             REGSRC_TEST),
    Mutation("假搜源", "按**整串**关键词比对（搜「余华 活着」全站清零）",
             REGSRC,
             "        terms = kw_terms(kw_key)",
             "        terms = [_norm(kw_key)]",
             REGSRC_TEST),
    Mutation("假搜源", "不把「含关键词的」排在前面（正主被 PER_SITE 截掉）",
             REGSRC,
             "                (keyed if any(t in nt for t in terms) else rest).append(x)",
             "                (keyed if False else rest).append(x)",
             REGSRC_TEST),
    Mutation("假搜源", "单字词不回落（搜单字书名时过滤把一切都清掉）",
             RELEVANCE,
             "    return long_terms or terms",
             "    return long_terms",
             REGSRC_TEST),

    # ---------------- 空结果页 ≠ 模板坏了（2026-10-29 复盘）------
    # 线上实测：夜间刚学到的 8 个源在一次复盘探针里**全部** shape=3、模板被清空
    # （可搜源 22 → 14）。它们唯一的"错"是被拿去搜了几本冷门书 ——
    # 站上没这本书时搜索页回的是「没有找到 xx」空结果页，里一条书链接都没有，
    # 于是 raw=0，于是被算成"打开的不是搜索页"，连记 3 次就作废模板。
    # 用户搜三本冷门书 = 源池少三分之一，而且全程不报错。
    # 这组要证明的是：① 空结果页不再被算形态失败；② 真的"不是搜索页"仍然会死；
    # ③ 两条证据（空态文案 / 关键词回显）各自都真的接上了。
    Mutation("空结果页", "空结果页照旧算「不是搜索页」（8 个源一天内被自己判死）",
             REGSRC,
             "        empty_page = (not items) and _looks_like_empty_result(html, keyword)",
             "        empty_page = False",
             REGSRC_TEST),
    Mutation("空结果页", "判出来了却不告诉记账（等于没判）",
             REGSRC,
             "                                    empty_page=empty_page, kwblind=kwblind)",
             "                                    kwblind=kwblind)",
             REGSRC_TEST),
    Mutation("空结果页", "记账函数不认 empty_page（raw=0 一律记形态失败）",
             REGISTRY,
             "        elif raw <= 0 and not empty_page:",
             "        elif raw <= 0:",
             REGISTRY_TEST),
    Mutation("空结果页", "只认空态文案，不认关键词回显（POST 站的空结果页全判死）",
             REGSRC,
             "    return bool(kw) and kw in _norm(html[:20000])",
             "    return False",
             REGSRC_TEST),
    Mutation("空结果页", "只认关键词回显，不认空态文案",
             REGSRC,
             "    if any(m in low or m in visible for m in _EMPTY_MARKERS):",
             "    if False:",
             REGSRC_TEST),

    # ---------------- 导航链接不是书（2027-01-01 复盘）----------------
    # 线上实测：shenyeshu.org / sududu.cc 的「0 结果」页把 `/sort/1/1/` 这组
    # 分类导航抽成 7~8 条书链接 → 空结果页被记成 FAIL_EMPTY、每本书多打一次
    # 控制实验、控制词页也带同一组导航时还会被判成「模板不认关键词」作废。
    # 另一半：空态文案被标签切开（77shuku `共有<b> 0 </b>条结果`）或写成
    # 「未搜索到」（塔读）时认不出 → 真零结果页被记成「不是搜索页」。
    Mutation("导航链接", "导航路径又当书页（/sort/1/1/ 抽出 8 条分类）",
             REGSRC,
             '    if _is_nav_path(urlparse(u).path or ""):\n        return False\n',
             '    if False:\n        return False\n',
             REGSRC_TEST),
    Mutation("导航链接", "导航判据不认两段小编号（/sort/1/1/ 漏网）",
             REGSRC,
             "    return len(m.group(2)) <= 2 and len(m.group(3)) <= 2",
             "    return False",
             REGSRC_TEST),
    Mutation("导航链接", "导航判据一刀切（/index/153/153413/ 真实书页被误杀）",
             REGSRC,
             "    return len(m.group(2)) <= 2 and len(m.group(3)) <= 2",
             "    return True",
             REGSRC_TEST),
    Mutation("导航链接", "空态文案只在原始 HTML 里找（被标签切开的 0 条结果不中）",
             REGSRC,
             "    if any(m in low or m in visible for m in _EMPTY_MARKERS):",
             "    if any(m in low for m in _EMPTY_MARKERS):",
             REGSRC_TEST),
    Mutation("导航链接", "词表不认「未搜索到」（塔读空结果页又成不是搜索页）",
             REGSRC,
             '    "没有找到", "未找到", "找不到", "没有搜到", "未搜到", "未搜索到",',
             '    "没有找到", "未找到", "找不到", "没有搜到", "未搜到",',
             REGSRC_TEST),

    # ---------------- 「源池=A→B」：这次搜索顺手废掉了几个源（2026-10-30）------
    # 线上实测（10-30 09:21）：连搜三本冷门书，8 个站的搜索模板当场作废、
    # 可搜源 22 → 15，而当天 `search.done` 里只有「候选=0」—— 源池缩水
    # 一个字都没写，靠事后 diff registry.json 才发现。
    # 这组钉的是「这个字段真的会说话」：三条突变分别打字段缺失、差值造假、
    # 以及"取不到就补 0"（`0→0` 会被读成源池空了，是另一种说谎）。
    Mutation("源池", "stats 里不写 pool_note（源池缩水再次看不见）",
             ENGINE,
             '                "pool_note": _pool_note(_pool0),',
             '                "pool_note": None,',
             RECALL_TEST),
    Mutation("源池", "开搜前那个数抄成 0（差值恒为非 0，看着像每次都废了站）",
             ENGINE,
             "            _pool0 = len(_reg.searchable_sites())",
             "            _pool0 = 0",
             RECALL_TEST),
    Mutation("源池", "取不到源池时补 0（0→0 会被读成源池空了）",
             ENGINE,
             "    if not isinstance(pool_before, int) or pool_before < 0:\n"
             '        return "?"',
             "    if not isinstance(pool_before, int) or pool_before < 0:\n"
             '        return "0→0"',
             RECALL_TEST),

    # ---------------- 限速页 ≠ 缺书 ≠ 模板坏了（2026-10-30 复盘）------
    # 线上实证：杰奇 CMS 对同一 IP 限速 30 秒，超了回一页「两次搜索的间隔时间
    # 不得少于 30 秒」。这页空得像"不是搜索页"，于是**连搜三本冷门书就把站判死**；
    # 10-30 09:55 `www.jcxs.cc` 重学回来又被判死第二次（源池 15→14）。
    # 三条突变分别打：判据没接上 / 词表只剩一半 / 记账没被跳过。
    Mutation("限速页", "限速页照旧算「不是搜索页」（连搜三本书就废掉一个站）",
             REGSRC,
             "        if (not items) and (not empty_page) and _looks_like_busy_page(html):",
             "        if False:",
             REGSRC_TEST),
    Mutation("限速页", "限速词表只剩「间隔时间」（没写秒数的话术全漏 —— 13c 组）",
             REGSRC,
             '    "间隔时间", "两次搜索", "请稍后", "稍后再试", "秒后重试", "秒后再",\n'
             '    "访问过于频繁", "请求过于频繁", "操作过于频繁", "搜索过于频繁",\n',
             '    "间隔时间",\n',
             REGSRC_TEST),
    Mutation("限速页", "判出限速却不收手（照旧往下记账，等于没判）",
             REGSRC,
             # 2026-12-30 重锚：搜索限速页改用 `mark_search_blocked`（只锁搜索
             # 接口，不锁书页 —— 见下面 搜索冷却 组）。
             "            mark_search_blocked(url, min(max(5.0, float(_wait or 30) + 1.0), 120.0),\n"
             '                                why=f"站回了限速页（要求间隔 {_wait or 30} 秒）")\n'
             "            return []",
             "            mark_search_blocked(url, min(max(5.0, float(_wait or 30) + 1.0), 120.0),\n"
             '                                why=f"站回了限速页（要求间隔 {_wait or 30} 秒）")',
             REGSRC_TEST),
    # 2026-11-29 线上主线：`www.axxsw.net` 回的是 59 字节的
    #   <script>alert("搜索间隔: 30 秒");window.history.go(-1);</script>
    # 而实搜这条路的判据是**另写的一份短语表**（认「间隔时间」「两次搜索」），
    # 认不出「搜索间隔」→ 记成 FAIL_SHAPE（fail_shape=348）→ 又因 hit=34>0
    # 永不判死。同一个「站方要求间隔」全仓有三份实现，这里是第三份。
    # 三条突变分别打：判据没接唯一实现 / 限速不计账 / 不按要求的间隔退避。
    Mutation("限速页", "判据不接唯一实现（回去用那份认不出「搜索间隔」的短语表）",
             REGSRC,
             "    if sitelearn.throttle_wait(html):\n        return True",
             "    if False:\n        return True",
             REGSRC_TEST),
    Mutation("限速页", "限速页不记账（线上只剩一行 debug，复盘查不出白打了多少次）",
             REGSRC,
             "            registry.note_search_busy(host)\n",
             "",
             REGSRC_TEST),
    Mutation("限速页", "站方说了「隔 30 秒」，我们照旧立刻再撞",
             REGSRC,
             # 2026-12-30 重锚：搜索限速页改用 `mark_search_blocked`（只锁搜索
             # 接口，不锁书页 —— 见下面 搜索冷却 组）。
             "            mark_search_blocked(url, min(max(5.0, float(_wait or 30) + 1.0), 120.0),\n"
             '                                why=f"站回了限速页（要求间隔 {_wait or 30} 秒）")\n',
             "",
             REGSRC_TEST),
    Mutation("限速页", "扇出排序不扣被限速的轮次（它凭历史 ok 永远排最前、永远白打）",
             REGSRC,
             "        key=lambda kv: (-max(0, int(kv[1].get(\"ok\", 0))\n"
             "                             - registry.busy_count(kv[1])), kv[0]),",
             "        key=lambda kv: (-int(kv[1].get(\"ok\", 0)), kv[0]),",
             REGSRC_TEST),
    # 以下是「判据只许一份」那道闸门（tools/test_search_ledger.py §7）自己的牙。
    # 没有这两条，§7 的「只在 2 个已登记位置」可能只是"它什么都不看"。
    Mutation("限速页", "实搜判据彻底脱离唯一实现（只剩白名单）",
             REGSRC,
             "    if sitelearn.throttle_wait(html):\n"
             "        return True\n"
             "    low = html.lower()\n"
             "    return any(m in low for m in _BUSY_MARKERS)",
             "    low = html.lower()\n"
             "    return any(m in low for m in _BUSY_MARKERS)",
             LEDGER_TEST),
    Mutation("限速页", "又手写第四份「搜索间隔」正则（闸门必须抓出来）",
             REGSRC,
             "_BUSY_MARKERS = (",
             "_FOURTH = re.compile(r\"搜索间隔 (\\\\d+) 秒\")\n"
             "_BUSY_MARKERS = (",
             LEDGER_TEST),

    # ---------- 搜索限速冷却只锁搜索接口，不锁书页（2026-12-30）----------
    # 《置身事内》@www.bqg5555.com：同一轮搜索的扇出把 bqg5555 的搜索打成
    # 限速页 → 旧实现 `mark_blocked` 整站锁 11s → 紧接着探测来源库正主时
    # `cooldown_left>0` → 一个请求都不发 → `可达=0 可读=0`（实测书页 3/3 200）。
    # 两条突变：① 冷却又写回整站（书页被挡）；② 冷却期不再拦搜索（照旧撞）。
    Mutation("搜索冷却", "搜索限速冷却又写回整站封锁（同站书页被一起挡掉）",
             UTILS,
             "    with _search_cooldown_lock:\n"
             "        _search_cooldown[host] = max(_search_cooldown.get(host, 0.0),\n"
             "                                     time.time() + seconds)",
             "    with _cooldown_lock:\n"
             "        _cooldown[host] = max(_cooldown.get(host, 0.0), time.time() + seconds)",
             REGSRC_TEST),
    Mutation("搜索冷却", "搜索冷却期内不拦搜索（照旧白发一枪撞同一张限速页）",
             REGSRC,
             "            _cd_left = search_cooldown_left(host)\n"
             "            if _cd_left > 0:\n"
             "                raise LocalCooldown(_cd_left, host)",
             "            _cd_left = search_cooldown_left(host)\n"
             "            if False:\n"
             "                raise LocalCooldown(_cd_left, host)",
             REGSRC_TEST),

    # ---------- 同一件事的第二份副本 + 「限速页都很短」这个假设（2026-11-30）---------
    # 今天查出来的形态：两份判据的**盲区不在同一处** ——
    #   adapter 那份（`搜索间隔\s*[【…]?(\d+)`）认 `搜索间隔【5】秒`、**不认**
    #   `搜索间隔: 30 秒`（冒号不是空白）；sitelearn 那份反过来。
    # 于是"这个站算不算限速"取决于走的是哪条代码路径。合并成一份之后，
    # 唯一那份必须覆盖两边的话术，否则"合并"等于"窄的赢了"。
    # 第二件事：长度守卫 `len(html) > 4000` 把**整页给出提示**的站全放过去
    # （zxs8 夹具：HTML 5217 字节、可见文字 1031 字）—— 而它是唯一有夹具的一例。
    Mutation("限速判据", "学站适配不调唯一实现（回去用它那份不认冒号的正则）",
             ADAPTER,
             "    n = sitelearn.throttle_wait(html)",
             "    n = 0",
             TOC_TEST),
    Mutation("限速判据", "适配的封顶策略失效（站方说 30 秒就真睡 30 秒）",
             ADAPTER,
             "    return max(1, min(n, _SEARCH_COOLDOWN_MAX))",
             "    return max(1, min(n, 120))",
             TOC_TEST),
    Mutation("限速判据", "唯一实现丢了方括号写法（zxs8 的原话认不出）",
             SITELEARN,
             r'    re.compile(r"(?:搜索|查询|请求)\s*的?\s*间隔[^0-9]{0,8}(\d{1,3})\s*[】\]）)]?\s*秒"),',
             r'    re.compile(r"(?:搜索|查询|请求)\s*的?\s*间隔[^0-9]{0,8}(\d{1,3})\s*秒"),',
             TOC_TEST),
    Mutation("限速判据", "唯一实现不认「两次搜索的间隔时间…」（杰奇整句）",
             SITELEARN,
             r'(?:搜索|查询|请求)\s*的?\s*间隔[^0-9]{0,8}',
             r'(?:搜索|查询|请求)\s*间隔[^0-9]{0,8}',
             REVERIFY_TEST),
    Mutation("限速判据", "长度守卫退回按 HTML 体积（整页提示的站全被放过）",
             SITELEARN,
             '    if len(_TAG_RE.sub("", text)) > _VISIBLE_MAX:',
             "    if len(text) > _VISIBLE_MAX:",
             REVERIFY_TEST),

    # ---------------- 冷掉的账也要记得（2026-10-26 复盘）------
    # ⚠ 线上实测（三天，每次 ship 之后都倒退）：
    #     10-23 09:06 熔断 15 分钟 → 10:06 又 15 分钟
    #     10-24 09:04 熔断 30 分钟 → 09:51 退回 15 分钟
    #     10-25 09:07 熔断 30 分钟 → 09:50 退回 15 分钟（09:48:26 重启过）
    #   根因：落盘/读回都只认「仍在冷却中」的条目，冷却**到期那一刻**条目
    #   连 `streak` 一起消失 → 退避（15m→30m→60m…）永远涨不上去，
    #   死源每小时被放回名单试 4 次，每次都让一次真实搜索陪它等满 6 秒。
    #   两条突变分别打「写」和「读」两侧 —— 只修一侧 = 半修。
    Mutation("cold", "落盘只写仍在冷却的条目（到期即整条丢，streak 跟着没）",
             HEALTH_PY,
             "                    if int(v.get(\"streak\") or 0) <= 0:\n                        continue",
             "                    if True:\n                        continue",
             HEALTH_TEST),
    Mutation("cold", "读回时把到期的条目彻底忘掉（重启后从 15 分钟重新开始）",
             HEALTH_PY,
             "                    if streak > 0 and (now - at) <= FORGET_AFTER:",
             "                    if False:",
             HEALTH_TEST),
    Mutation("cold", "重挂时不接上一轮的 streak（半开试探也一并丢掉）",
             HEALTH_PY,
             "                     \"trial\": bool(mem), \"at\": 0.0,\n"
             "                     \"streak\": int((mem or {}).get(\"streak\") or 0),",
             "                     \"trial\": False, \"at\": 0.0,\n"
             "                     \"streak\": 0,",
             HEALTH_TEST),
    Mutation("cold", "答话只清账本、不清失败史（修好的站下次一挂就按封顶 8 小时）",
             HEALTH_PY,
             "            if self._memory.pop(name, None) is not None:\n                had = True",
             "            if False:\n                had = True",
             HEALTH_TEST),
    Mutation("cold", "失败史永不过期（一周前的死因决定今天的冷却）",
             HEALTH_PY,
             "                    if streak > 0 and (now - at) <= FORGET_AFTER:",
             "                    if streak > 0:",
             HEALTH_TEST),

    # ---------------- 同一个查询的在飞请求合并（tools/test_search_flight.py）----
    # ⚠ 失败方式：8 秒里 16 个重复请求各起一轮引擎 → 搜索引擎返回**别的页面**、
    #   来源站被同一关键词打限速进而模板被作废（2026-10-31 线上：8 轮里 7 轮
    #   `候选=0`，可搜源 23→19）。全程不报错，只在"搜不到"里显形。
    Mutation("合并", "启动不幂等（每个订阅者都起一轮引擎）",
             FLIGHT,
             "            if self._submitted or self._finished:\n"
             "                return False",
             "            if self._finished:\n"
             "                return False",
             FLIGHT_TEST),
    Mutation("合并", "一个订阅者走掉就收手（先断的那个把别人一起弄死）",
             FLIGHT,
             "            if not self._subs and not self._finished:",
             "            if not self._finished:",
             FLIGHT_TEST),
    Mutation("合并", "合并粒度不含「联网开关」（关掉联网的请求会捡别人的结果）",
             FLIGHT,
             "                bool(sample), bool(probe), bool(discover))",
             "                bool(sample), bool(probe), bool(probe))",
             FLIGHT_TEST),
    Mutation("合并", "迟到的订阅者不补课（它只等到超时，看不到任何事件）",
             FLIGHT,
             "            for ev in self._events:",
             "            for ev in ():",
             FLIGHT_TEST),
    # ⚠ 失败方式（2026-11-02 01:25 线上实证）：新请求的 acquire 先过、老请求
    #   随即断开把这一轮放弃、新请求这才 subscribe —— 挂到一具尸体上，
    #   引擎下一次判 should_stop() 立刻收手，用户 1.5 秒拿到「没找到」。
    #   日志写成 `合并=2 aborted=True`，看着像"客户端自己走了"，其实是我们
    #   把新请求交给了死掉的那一轮。
    Mutation("合并", "弃轮照收新订阅者（新请求挂到已经放弃的那一轮上）",
             FLIGHT,
             "            if self._abandoned:\n                return None\n            self.joined += 1",
             "            self.joined += 1",
             FLIGHT_TEST),
    Mutation("合并", "登记簿不再为弃轮换新的一轮（把回放当结果交出去）",
             FLIGHT,
             "                if cur is not None and cur.accepts():",
             "                if cur is not None:",
             FLIGHT_TEST),
    Mutation("合并", "请求路径退回 acquire + subscribe（那道缝又开出来了）",
             MAIN,
             "        flight, sub = _FLIGHTS.subscribe(_key, _make_flight, loop)",
             "        flight, _fresh = _FLIGHTS.acquire(_key, _make_flight)\n"
             "        sub = flight.subscribe(loop)",
             FLIGHT_TEST),
    Mutation("合并", "「就搜」又把正在跑的同名搜索掐掉重来",
             DISCOVER_JS,
             "    if (M.searching && M.confirmed === d.keyword) return;",
             "    if (false) return;",
             FLIGHT_TEST),

    # ---------------- 并发风暴不许把模板数死（tools/test_registry.py ⑧）--------
    # ⚠ 失败方式：一次连点/一次批量探针就把"连续 3 次不是搜索页"凑满，
    #   4 个站的模板当场作废、可搜源永久缩水 —— 而且账算在别的用户头上。
    Mutation("风暴", "形态失败不做观测去重（同一瞬间的 8 次各记一票）",
             REGISTRY,
             "            if _now_ts - _last_shape > SHAPE_BURST_WINDOW:",
             "            if True:",
             REGISTRY_TEST),
    Mutation("风暴", "去重窗口不记时间（等于没有窗口）",
             REGISTRY,
             '            cur["search_shape_at"] = _now_ts',
             '            cur["search_shape_at"] = 0',
             REGISTRY_TEST),

    # ---------------- 联网候选的名额分配（tools/test_websearch.py）--------------
    # ⚠ 失败方式：Bing 回一堆撞词新闻 → 吃掉 12 个名额里的 9 个 → 百度找回来的
    #   真书页只剩 3 个位置。表现只是"搜不到"，日志写 `联网发现=0`，
    #   和"网上真的没有这本书"完全一样。
    Mutation("名额", "名额退回「按引擎平铺再截断」（一个引擎的噪声吃光所有名额）",
             WEBSEARCH,
             "    buckets = [_buckets(items, per_host=per_host, keyword=keyword)\n"
             "               for items in per_engine]",
             "    buckets = [[x] for x in sum(per_engine, [])]",
             WEBSEARCH_TEST),
    Mutation("名额", "同一引擎内部不按「像不像这本书」排序（噪声占前排）",
             WEBSEARCH,
             '    groups.sort(key=lambda g: -max(_overlap(x.get("title") or "", keyword) for x in g))',
             "    pass",
             WEBSEARCH_TEST),
    Mutation("名额", "重合度退化成「包含书名」，书页标题不写全名就被判不相关",
             WEBSEARCH,
             "    return sum(1 for g in grams if g in t)",
             "    return len(grams) if kw in t else 0",
             WEBSEARCH_TEST),
    Mutation("名额", "名字截断后又不说还剩几个（沉默地吃掉 6 个名字）",
             ENGINE,
             '        return f"({head}+{len(names) - 5})" if len(names) > 5 else f"({head})"',
             '        return f"({head})"',
             WEBSEARCH_TEST),
    Mutation("名额", "「候选是谁给的」不记账（分不清没返回还是被截掉）",
             DISCOVERY,
             '        engines[k] = engines.get(k, 0) + 1',
             '        engines[k] = 0',
             WEBSEARCH_TEST),
    Mutation("名额", "同站上限退回「每个引擎各算一次」（一个站占走 4 个名额）",
             WEBSEARCH,
             '                    if host_n.get(it["host"], 0) >= per_host:',
             '                    if host_n.get(it["host"], 0) >= per_host * 2:',
             WEBSEARCH_TEST),
    Mutation("名额", "核实账那行截断名字却不说还剩几个（6 个名字凭空消失）",
             DISCOVERY,
             '        return f"{head}(+{len(names) - 6})" if len(names) > 6 else head',
             "        return head",
             WEBSEARCH_TEST),
    # ⚠ 2026-12-03 重锚：`web_skip_label` 的判据从「交回几条」扩成
    #   「跑没跑 + 没等到 + 交回几条」。这条突变保留原意 —— **只要本地有结果
    #   就一口咬定「一次都没联网」**，把 preempt/preempt0/hang 三种真相全抹平。
    Mutation("名额", "`联网=` 只看 need_web、不看联网有没有真给过东西",
             ENGINE,
             '    if not web_ran:\n'
             '        return "not_needed"\n'
             '    if web_hung:\n'
             '        return "preempt_hang"\n'
             '    return "preempt" if web_gave else "preempt0"',
             '    return "not_needed" if not need_web else ""',
             FALLBACK_TEST),

    # ---------------- 候选供给：一个引擎死了 + 只问一句 = 冷门书必挂（11-19）----
    # ⚠ 失败方式：百度被反爬（整个引擎没了）而日志只写 `百度=0`，
    #   Bing 又只认书名，第一屏留下 1 个可用站 → 3 个候选全不是目录 →
    #   `候选=0`，和"网上真的没有这本书"一模一样。实测《遥远的救世主》
    #   加问一句「书名 小说」就能拿到 fanqienovel 的 33 章。
    Mutation("候选供给", "候选再薄也只问一句（第二轮问法关掉）",
             WEBSEARCH,
             "    if first_n < SECOND_QUERY_MIN:",
             "    if False:",
             WEBSEARCH_TEST),
    Mutation("候选供给", "百度被反爬时当成「没搜到」（两个引擎的死法又混成一笔）",
             WEBSEARCH,
             "        wall_max=_BAIDU_WALL_MAX)\n"
             "    if why:",
             "        wall_max=_BAIDU_WALL_MAX)\n"
             "    if False:",
             WEBSEARCH_TEST),
    Mutation("候选供给", "新站第一笔账也判升降级（复活日志又变成噪声）",
             REGISTRY,
             "        if not is_new and was_ok != now_ok:",
             "        if was_ok != now_ok:",
             SITE_FAULT_TEST),

    # ---------------- 引擎拒绝 ≠ 引擎没结果（11-20 补必应那半个入口）--------
    # ⚠ 失败方式：11-19 只修了百度，必应那条 `if r.status_code != 200: return out`
    #   留了一整天。必应一旦 403/被拦，日志只剩 `Bing=0`，和"没这本书"同形。
    #   今天的闸门是「按 ENGINES 登记表对每个引擎各问一遍」，这四条分别拆掉
    #   判据的四个面：不判空壳、不判非 200、冷却失效、全员被拦时闭嘴。
    Mutation("引擎静默", "必应拿到「被拒」的响应也照旧返回空列表（又一个静默入口）",
             WEBSEARCH,
             "        _bing_refused(why, status, len(body))",
             "        pass",
             WEBSEARCH_TEST),
    Mutation("引擎静默", "取消体量判据（3KB 空壳当成「这本书没有」）",
             WEBSEARCH,
             "    if size < min_bytes:",
             "    if False:",
             WEBSEARCH_TEST),
    Mutation("引擎静默", "只看指纹不看体量（大结果页里夹着「验证码」就被判被拦）",
             WEBSEARCH,
             "    if size < (wall_max or min_bytes) and (in_url or any(m.lower() in low for m in marks)):",
             "    if in_url or any(m.lower() in low for m in marks):",
             WEBSEARCH_TEST),
    Mutation("引擎静默", "被拒之后不冷却（越打越死，还把同一件事刷满日志）",
             WEBSEARCH,
             "    if now < until:",
             "    if False:",
             WEBSEARCH_TEST),
    Mutation("引擎静默", "所有引擎都被拦时闭嘴（日志只剩 Bing=0 百度=0）",
             WEBSEARCH,
             "    if refused and len(refused) == len(ENGINES):",
             "    if False:",
             WEBSEARCH_TEST),

    # ---------------- 「抖动」不许当「被封」（tools/test_websearch.py ⑨）--------
    # 失败方式（2026-11-24 本机实测）：一次 HTTP 200 + 0 字节被当成「被反爬」
    # → 必应关 600 秒；百度本就死着 → 十分钟全网候选供给 0，日志只剩
    # `联网候选: 各引擎=Bing=0 百度=0` + `联网核=0→0`，和"网上没有这本书"同形。
    Mutation("引擎抖动", "把空壳/0 字节也当「被封」（一次抖动关掉引擎十分钟）",
             WEBSEARCH,
             '    return not why.startswith("被反爬")',
             "    return False",
             WEBSEARCH_TEST),
    Mutation("引擎抖动", "抖动不重试（第一次空壳就放弃，答案就在第二次）",
             WEBSEARCH,
             "        if not refused_transient(why) or attempt:",
             "        if True:",
             WEBSEARCH_TEST),
    Mutation("引擎抖动", "被拒之后不在账本里点名（`引擎=` 那格压根不打印）",
             WEBSEARCH,
             "    _LAST_REFUSED = list(refused)",
             "    _LAST_REFUSED = []",
             WEBSEARCH_TEST),
    Mutation("引擎抖动", "引擎请求不带墙钟（退回默认 25s，一次就吃穿联网预算）",
             WEBSEARCH,
             "                                 timeout=ENGINE_TIMEOUT)",
             "                                 )",
             WEBSEARCH_TEST),
    Mutation("引擎抖动", "`联网核` 里不写「谁拒了我们」（0→0 读成「网上没有」）",
             ENGINE,
             '    if refused:\n        s += " 拒=" + ",".join(refused)',
             "",
             ANCHOR_TEST),

    # ---------------- 「学会 → 被判死」循环要有终点（tools/test_registry.py ⑨）--
    # ⚠ 失败方式（2026-11-06 复盘）：5 个站每天 03:19 学会、22:51 被判死、
    #   次日再学会，连着 6 天一字不差。日志每次都写「已失败 1 次」，像头一回。
    #   代价是每晚白跑一遍学站 + 「综合 N 站」这个数字每天虚高一次。
    Mutation("学站循环", "闸门关掉（判死多少次都照样每晚重学）",
             REGISTRY,
             "    if tpl_dead_count(s, h) >= TPL_DEAD_MAX:\n"
             "        if _now() - tpl_dead_at(s, h) < TPL_DEAD_COOLDOWN:\n"
             "            return False\n",
             "",
             REGISTRY_TEST),
    Mutation("学站循环", "作废时不记站级账（tpl_dead 永远 0，闸门永不触发）",
             REGISTRY,
             '            cur["tpl_dead"] = int(cur.get("tpl_dead") or 0) + 1',
             '            cur["tpl_dead"] = 0',
             REGISTRY_TEST),
    Mutation("学站循环", "重学成功时把 tpl_dead 也清零（旧 bug 的等价写法）",
             REGISTRY,
             '        cur["search_hit"] = 0\n        cur["search_shape"] = 0',
             '        cur["search_hit"] = 0\n        cur["search_shape"] = 0\n'
             '        cur["tpl_dead"] = 0',
             REGISTRY_TEST),
    # 第二条入口（2026-11-11）：11-06 的闸门只堵了「连续 3 次不是搜索页」，
    # 漏了夜间复核判假 → `clear_search_tpl()` 撤模板 → 次日再学。
    # 线上 `www.hgcha.com` 一晚三轮、连跑三夜，`tpl_dead` 键根本没出现过。
    Mutation("学站循环", "复核判假撤模板时不记站级账（11-06 漏掉的那条入口）",
             REGISTRY,
             '        _dead_n = note_tpl_dead(h, why=why or "复核判假")',
             '        _dead_n = int(cur.get("tpl_dead") or 0)',
             REGISTRY_TEST),
    Mutation("学站循环", "冷却期设成 0（等于不冷却，判死完立刻又能学）",
             REGISTRY,
             "TPL_DEAD_COOLDOWN = 7 * 86400",
             "TPL_DEAD_COOLDOWN = 0",
             REGISTRY_TEST),

    # ---------------- 观测窗口的锚点（tools/test_registry.py ⑧b）--------------
    # ⚠ 失败方式（2026-11-28 现场）：www.axxsw.net / www.nana00.com **每一次**
    #   搜索都「打开的不是搜索页」，日志连打「距上次仅 13s / 22s / 6s ——
    #   按同一次观察合并」，而库里 search_shape 一直是 0、search_shape_at
    #   永远只比现在早 160 余秒。窗口是**滑动**的 → 只要失败间隔 < 180s，
    #   票永远凑不满 3 张 → 模板永不作废 → 可搜源里 2/7（29%）每轮白打一次。
    Mutation("观测窗口", "被合并的观察也刷新锚点（旧 bug：窗口往后滑，票永不满）",
             REGISTRY,
             '            else:\n'
             '                # 沉默地合并就等于"票数为什么没涨"永远查不出来，所以要说一句。',
             '            else:\n'
             '                cur["search_shape_at"] = _now_ts\n'
             '                # 沉默地合并就等于"票数为什么没涨"永远查不出来，所以要说一句。',
             REGISTRY_TEST),
    Mutation("观测窗口", "窗口设成几乎无穷大（等于永不作废）",
             REGISTRY,
             "SHAPE_BURST_WINDOW = 180",
             "SHAPE_BURST_WINDOW = 10 ** 9",
             REGISTRY_TEST),

    # ---------------- 「不认关键词」必须有出口（tools/test_registry.py ⑨e）----
    # ⚠ 失败方式（2026-11-27 复盘）：`sk.3qdu.org/.com/.net`（同一个站的 3 个
    #   host）被判中「不认关键词」31/47/58 次，却一直占着 10 个可搜源里的 3 个。
    #   病根是「命中过一次」= 两条出口同时关闭：既不再做控制实验，模板也永不
    #   作废。而这几个站实测对「三体」「斗破苍穹」「乱码词」返回同一页 42 条
    #   推荐位 —— 那次"命中"只是推荐位里恰好有这本书，不是模板认词的证据。
    Mutation("不认词出口", "判中「不认词」也不作废（回到只看 search_hit==0）",
             REGISTRY,
             "        _blind_dead = _kwblind_n >= KWBLIND_MAX",
             "        _blind_dead = False",
             REGISTRY_TEST),
    Mutation("不认词出口", "一票毙命（阈值降到 1，单个样本就撤模板）",
             REGISTRY,
             "KWBLIND_MAX = 2",
             "KWBLIND_MAX = 1",
             REGISTRY_TEST),
    Mutation("不认词出口", "死因两支合成一支（不认词也写「不是搜索页」）",
             REGISTRY,
             '            _why = ("模板不按关键词过滤" if _blind_dead\n'
             '                    else "模板打开的不是搜索页")',
             '            _why = "模板打开的不是搜索页"',
             REGISTRY_TEST),
    Mutation("不认词出口", "重学成功后不清 kwblind（新模板替旧模板背债）",
             REGISTRY,
             '        cur["search_shape"] = 0\n        cur["search_kwblind"] = 0',
             '        cur["search_shape"] = 0',
             REGISTRY_TEST),
    Mutation("不认词出口", "控制实验入口退回只看 search_hit（抓过一次就再也不问）",
             REGISTRY,
             '    return (int(s.get("search_hit") or 0) <= 0\n'
             '            or int(s.get("search_kwblind") or 0) > 0)',
             '    return int(s.get("search_hit") or 0) <= 0',
             REGISTRY_TEST),
    # 闸门本身：`search_kwblind` 11-18 起被记了 31/47/58 次却没有一个读者 ——
    # "埋点有、判据没有" 是这次排查花最久的一段。改个账本字段名却不改读者，
    # 是它最容易复发的形态（新字段一加、老判据还读旧名字）。
    Mutation("账本读者", "改账本字段名却不改读者（新字段只写不读）",
             REGISTRY,
             '            cur["search_kwblind"] = int(cur.get("search_kwblind") or 0) + 1',
             '            cur["search_kwblind_n"] = int(cur.get("search_kwblind_n") or 0) + 1',
             LEDGER_TEST),
    # 2026-11-11：体检会删站删书（全局状态变更），日志必须点名。
    # 原来只有一句推给客户端的进度，落盘日志零字段 —— 复盘时
    # 「某个站每晚被学一遍却不在库里」到底是没写进去还是被删了，只能猜。
    Mutation("体检点名", "体检汇总行只报数字、不点名（复盘查不出谁被删了）",
             DISCOVERY,
             '                ("（" + ", ".join(gone[:20]) + ("…" if len(gone) > 20 else "") + "）")\n'
             '                if gone else "")',
             '                "")',
             REGISTRY_TEST),
    Mutation("体检点名", "点名取「体检前全集」而不是差集（把活站也说成被删）",
             DISCOVERY,
             "        gone = sorted(_before_sites - set(registry.sites()))",
             "        gone = sorted(_before_sites)",
             REGISTRY_TEST),

    # ---------------- 「够用了」不许切断还在自己预算里的源（2026-11-09）--------
    # 现场：`RegistrySource` 内部要跑 3~5s（26~32 个站一起扇出），而 ②③ 两条
    # 收手条件在 1.5~3.5s 就成立 → 它每次半路被判「未回」，抓回来的候选全废。
    # 线上 11-06 的 17 次搜索里出现 12 次。
    # 2026-11-25：① 原来不在这条让路链上 —— 「原始条数够 12」就收手，
    # 而它数的是 `len(raw)`（撞词也算），于是「11 条噪声 + 1 条确切」在 1.5s
    # 就把还要跑 2~3s 的 registry 切断；收手行还自相矛盾地写着
    # 「放弃 registry …；按自身预算等过 registry」。牙在召回测试 H4/H5。
    Mutation("源预算让路", "① 「原始条数够」不再给声明预算的源让路（1.5s 就切断 registry）",
             ENGINE,
             "                        (_tight_ok and not _wait_honored\n"
             "                            and len(raw) >= SEARCH_ENOUGH)",
             "                        (_tight_ok\n"
             "                            and len(raw) >= SEARCH_ENOUGH)",
             RECALL_TEST),
    Mutation("源预算让路", "收手行把「等过」和「等到头仍未回来」混成一笔（自相矛盾）",
             ENGINE,
             "            if cut:\n"
             '                note += "；%s 等满预算仍未回来" % ", ".join(cut)',
             "            if cut:\n"
             '                note += "；按自身预算等过 %s" % ", ".join(cut)',
             RECALL_TEST),
    Mutation("源预算让路", "②③ 不再给「声明了预算的源」让路（回到每天扔掉 30 个站的老样子）",
             ENGINE,
             "                        or (_tight_ok and not _wait_honored\n"
             "                            and answered_ratio >= SEARCH_ANSWERED_RATIO)\n"
             "                        or (_tight_ok and not _wait_honored\n"
             "                            and enough_answered and elapsed >= SEARCH_GRACE)",
             "                        or (_tight_ok\n"
             "                            and answered_ratio >= SEARCH_ANSWERED_RATIO)\n"
             "                        or (_tight_ok\n"
             "                            and enough_answered and elapsed >= SEARCH_GRACE)",
             RECALL_TEST),
    Mutation("源预算让路", "让路判据不看到期（声明值变成无限期，预算过期了还在等）",
             ENGINE,
             "                if elapsed < float(bud):",
             "                if bud:",
             RECALL_TEST),
    Mutation("源预算让路", "「为谁多等了」不累计（日志永远看不出这笔时间是故意的）",
             ENGINE,
             "                        waited_for.update(_honored_names)",
             "                        pass",
             RECALL_TEST),
    Mutation("源预算让路", "自有来源不声明预算（引擎不会为它让路）",
             REGISTRY_SOURCE,
             "    budget_s = SEARCH_BUDGET",
             "    budget_s = None",
             BUDGET_SRC_TEST),
    Mutation("源预算让路", "总预算改回 7.0s（比引擎软截止还长 → 声明了也用不满）",
             REGISTRY_SOURCE,
             "SEARCH_BUDGET = 5.0",
             "SEARCH_BUDGET = 7.0",
             BUDGET_SRC_TEST),
    Mutation("源预算让路", "连接池缩回 10 条（30 个站被压成 3 批串行）",
             UTILS,
             "POOL_MAX_CONNECTIONS = 32",
             "POOL_MAX_CONNECTIONS = 10",
             BUDGET_SRC_TEST),
    # ---------------- 复核的终点 + 站点限速（2026-11-12）----------------
    # 现场：6 个站每夜 03:18/03:40/04:00 各被复核一轮、每站 4 个请求，
    # 连着三天名单一字不差，零信息。两个病必须分开修、也必须分开验：
    #   · 4 个站的第 2 个请求拿回 59 字节的
    #     `<script>alert("搜索间隔: 30 秒")…>` → 我们自己打太快
    #   · 2 个站连自己库里的书名都搜不到 / 整站 403 → 真的判不了
    # 前者要"等一等再问"，后者要"够了就撤"。混成一个 `unknown`，
    # 两种都治不好 —— 这就是下面这组突变要钉住的东西。
    Mutation("复核终点", "限速页不再被认出来（回到「请求失败」→ 永远判不出真假）",
             SITELEARN,
             '    text = html or ""\n'
             '    if len(_TAG_RE.sub("", text)) > _VISIBLE_MAX:',
             '    text = ""\n'
             '    if len(_TAG_RE.sub("", text)) > _VISIBLE_MAX:',
             REVERIFY_TEST),
    Mutation("复核终点", "限速混进「没结论」（等一等就有答案的站被推向撤模板）",
             SITELEARN,
             '        return "throttled"',
             '        return "unknown"',
             REVERIFY_TEST),
    Mutation("复核终点", "复核把限速记成「没结论」（我们打太快，却被算在站头上）",
             DISCOVERY,
             "            throttled_n += 1\n"
             '            logger.info("复核 %s 撞上站点限速（秒数见上一行），本轮不做结论", host)\n'
             "            continue",
             "            throttled_n += 1\n"
             '            logger.info("复核 %s 撞上站点限速（秒数见上一行），本轮不做结论", host)',
             REVERIFY_TEST),
    Mutation("复核终点", "「没结论」不再累计（判据没有终点，站永远留在队列里）",
             REGISTRY,
             '        cur["reverify_miss"] = int(cur.get("reverify_miss") or 0) + 1',
             '        cur["reverify_miss"] = 1',
             REVERIFY_TEST),
    Mutation("复核终点", "没结论的上限抬到 99（等于没有终点）",
             DISCOVERY,
             "_REVERIFY_MISS_MAX = 3",
             "_REVERIFY_MISS_MAX = 99",
             REVERIFY_TEST),
    Mutation("复核终点", "反复没结论不撤模板（每晚照旧查 4 个请求，永远）",
             DISCOVERY,
             "        if miss >= _REVERIFY_MISS_MAX:",
             "        if False:",
             REVERIFY_TEST),
    # ---------------- 判死账不许随删站消失（2026-11-12）----------------
    # 现场：`www.ddbiqvge.cc` 每晚 03:18 学三份模板、三份全判假，04:00 被体检
    # 当"不健康"删掉 —— 判死次数记在站条目上，**删站把账一起删了**，
    # 次日联网发现又捡回来、从 0 开始。判死记录的生命周期比对象短。
    Mutation("判死账", "判死次数只读站条目（删站就把账删了 → 次日重新学一遍）",
             REGISTRY,
             '    h = (host or "").strip().lower()\n'
             "    if h:\n"
             '        n = max(n, int((_dead_entry(h) or {}).get("n") or 0))\n'
             "    return n",
             '    h = (host or "").strip().lower()\n'
             "    return n",
             REGISTRY_TEST),
    Mutation("判死账", "冷却时间只读站条目（删一次站，7 天冷却就归零）",
             REGISTRY,
             '    h = (host or "").strip().lower()\n'
             "    if h:\n"
             '        at = max(at, int((_dead_entry(h) or {}).get("at") or 0))\n'
             "    return at",
             '    h = (host or "").strip().lower()\n'
             "    return at",
             REGISTRY_TEST),

    # ------------------------------------------------------------------
    # 启动阶段的输出编码（tools/test_startup_encoding.py）
    # ------------------------------------------------------------------
    # 2026-11-13：本地守护脚本每 60 秒重启一次，一上午 542 次、557KB
    # traceback。死因是横幅里的 `⇄` 在 GBK 管道里编码不了 —— 进程在
    # `uvicorn.run()` 之前就被一个装饰字符打死了，网页根本打不开。
    # 这类 bug 的阴险处：**Linux（UTF-8）上永远看不见，只有 Windows 用户
    # 双击时中招**，而栈里那行还是乱码，看不出是哪个字符。
    Mutation("启动编码", "main() 不做输出加固（GBK 控制台下 ⇄ 打死进程）",
             RUN_PY,
             "    _harden_stdio()\n",
             "",
             STARTUP_TEST),
    Mutation("启动编码", "编码不了也照旧 strict（加固等于没加）",
             RUN_PY,
             '            st.reconfigure(errors="replace")',
             '            st.reconfigure(errors="strict")',
             STARTUP_TEST),
    Mutation("启动编码", "探测用的符号改成编码得了的（永远不认为需要加固）",
             RUN_PY,
             "        _STARTUP_GLYPHS.encode(enc)",
             '        "ok".encode(enc)',
             STARTUP_TEST),
    Mutation("启动编码", "编码得了也强行 replace（为了一个箭头吞掉全程序的编码错误）",
             RUN_PY,
             "            continue  # 编码得了，别动它\n",
             "            pass\n",
             STARTUP_TEST),

    # ------------------------------------------------------------------
    # 榜单「撞预算」账本（tools/test_sched.py 的 F 组 / test_ranks_refresh.py）
    # ------------------------------------------------------------------
    # 2026-11-15 本地实例实测：一晚三次 `[ranks] 刷新超预算（25s），先收手：
    # 已完成 6/7`，紧跟一行 `[sched] 榜单刷新完成：成功 6 / 失败 0，耗时 25.01s`。
    # 「少了一类」这件事在日志里**一个字都没有**，因为 `pending` 只存在于
    # `refresh()` 的返回值里，而定时任务是直接调 `refresh()` 的。
    # 这一组反证盯的就是「收手可以，不许沉默地收手」这条规矩。
    Mutation("榜单账目", "sched 不记 pending（6 类成功 1 类放弃 → 报「全部成功」）",
             SCHED,
             '                self.last_pending = int(rep.get("pending") or 0)',
             "                self.last_pending = 0",
             SCHED_TEST),
    Mutation("榜单账目", "sched 记数不记名字（知道少了一类，不知道是哪一类）",
             SCHED,
             '                self.last_pending_kinds = list(rep.get("pending_kinds") or [])',
             "                self.last_pending_kinds = []",
             SCHED_TEST),
    Mutation("榜单账目", "pending 不算进 last_error（状态接口说「一切正常」）",
             SCHED,
             "                    if pend:\n"
             '                        parts.append(f"{pend} 类撞预算没跑完（{names}）")',
             "                    if False:\n"
             '                        parts.append(f"{pend} 类撞预算没跑完（{names}）")',
             SCHED_TEST),
    Mutation("榜单账目", "sched 账本不提没跑完（收手变成静默）",
             RANKS,
             '        没跑完=_v(rep.get("pending")),',
             '        没跑完=0,',
             SCHED_TEST),
    Mutation("榜单账目", "status 不暴露 pending（只有读日志的人知道）",
             SCHED,
             '                "last_pending": self.last_pending,',
             '                "last_pending": None,',
             SCHED_TEST),
    Mutation("榜单账目", "ranks 收手只报个数、不点名（还欠哪几类查不出）",
             RANKS,
             '                         len(left), "、".join(left))',
             '                         len(left), "")',
             RANKS_REFRESH_TEST),
    # ⚠ 「单源墙钟」这条：默认超时 25s 正好等于整轮预算 25s，于是
    #   一个慢源 = 一整类榜单停更一轮，而且不报错（连 `抓取失败` 都没有）。
    #   注意靶点必须落在**实参**上 —— 改 `RANKS_FETCH_TIMEOUT` 这个常量
    #   是恒真的（默认参数在 def 时已求值），只有把 `fast_mode(...)` 整个
    #   拿掉，判据才会真的红。
    Mutation("榜单账目", "单源抓取不夹墙钟（默认 25s = 整轮预算，慢一个源少一类）",
             RANKS,
             "            with fast_mode(retries=RANKS_FETCH_RETRIES,"
             " timeout=RANKS_FETCH_TIMEOUT):\n"
             "                html = fetch_text(url)",
             "            html = fetch_text(url)",
             RANKS_REFRESH_TEST),
    # ⚠ 靶点必须落在**实参**上：只改 `RANKS_FETCH_RETRIES` 那个常量的话，
    #   测试里"读常量算不等式"那条会红，但"实参真的是几"看不出来 ——
    #   把调用点写成 `retries=1`（常量仍是 0）就能绕过全部判据。
    Mutation("榜单账目", "单源重试一次（两批各拖长 6.8s → 必然少一类）",
             RANKS,
             "fast_mode(retries=RANKS_FETCH_RETRIES, timeout=RANKS_FETCH_TIMEOUT)",
             "fast_mode(retries=1, timeout=RANKS_FETCH_TIMEOUT)",
             RANKS_REFRESH_TEST),
    Mutation("榜单账目", "重试常量改成 1（调度算术不再平）",
             RANKS,
             "RANKS_FETCH_RETRIES = 0",
             "RANKS_FETCH_RETRIES = 1",
             RANKS_REFRESH_TEST),
    Mutation("榜单账目", "外部 JS 发现不夹墙钟（一条加分线吃掉学站 50 秒）",
             SITELEARN,
             "            with fast_mode(retries=0, timeout=JS_FETCH_TIMEOUT):\n"
             "                code = fetch_text(u)",
             "            code = fetch_text(u)",
             SITELEARN_TEST),
    # ⚠ 「自限流」这组有**两个入口**（2026-11-11 的教训：闸门装在一个入口上
    #   等于没装）：抛出来的（exactly 这条）和自己 catch 掉只留一句话的
    #   （`take_error()` 那条）。两条必须各有一条突变，否则漏掉的那条
    #   会静默继续把"我们打太快"记成"站坏了"。
    Mutation("自限流", "抛出来的那条不认自限流（冷却中又被记成源故障）",
             ENGINE,
             "                if is_local_cooldown(e):",
             "                if False:",
             THROTTLE_TEST),
    Mutation("自限流", "吞异常的那条不认自限流（另一条入口漏了）",
             ENGINE,
             "                elif is_local_cooldown(err):",
             "                elif False:",
             THROTTLE_TEST),
    Mutation("自限流", "只按异常类型认（take_error 交回来的是字符串 → 漏判）",
             ERRORS,
             "    return LOCAL_COOLDOWN_MARK in str(x or \"\")",
             "    return False",
             THROTTLE_TEST),
    Mutation("自限流", "统计里不报自限流（账上凭空少一个源）",
             ENGINE,
             '                "sources_selfthrottle": len(_throttle_names),',
             '                "sources_selfthrottle": 0,',
             THROTTLE_TEST),
    Mutation("自限流", "榜单侧也把自限流记成故障（同一母题第二处）",
             RANKS,
             "            if is_local_cooldown(e):",
             "            if False:",
             THROTTLE_TEST),

    # ---------------- 站点记账 / 试用复活（2026-11-17） ----------------
    # ⚠ 这一组的靶点**必须落在行为行上**，不能落常量：`site_fault_why` 的判据
    #   是一次函数调用，改常量（比如 PROBATION_MAX）测不出"冷却有没有被认出来"。
    Mutation("站点记账", "判据不认自限流/我方墙钟（6 个入口又把我们的保护记成站挂了）",
             REGISTRY,
             "    if is_local_cooldown(exc) or isinstance(exc, BudgetSpent):",
             "    if False:",
             SITE_FAULT_TEST),
    Mutation("站点记账", "记账那条把 None 也当成失败（冷却仍然涨 fail）",
             REGISTRY,
             "    if why is None:",
             "    if False:",
             SITE_FAULT_TEST),
    Mutation("站点记账", "降级/复活不点名（可搜源少了一个，日志里一个字都没有）",
             REGISTRY,
             "        if not is_new and was_ok != now_ok:",
             "        if False:",
             SITE_FAULT_TEST),
    Mutation("站点记账", "核实入口写回老写法（最常走的那条路漏了冷却判断）",
             DISCOVERY,
             "        registry.note_fetch_fail(host, e)\n        return None",
             "        registry.note_site(host, ok=False, why=registry.FAIL_DOWN)\n        return None",
             SITE_FAULT_TEST),
    Mutation("站点记账", "冷却时直接把异常抛出去（熔断器被我们自己的保护喂饱）",
             REGISTRY_SOURCE,
             '            if why is None:\n'
             '                logger.info("自有来源 %s 本轮被本地限流冷却挡住（不发请求、不记账）",\n'
             '                            host)\n'
             '                if tally is not None:\n'
             '                    tally.note("blocked", host)\n'
             '                return []',
             "            if False:\n"
             "                return []",
             SITE_FAULT_TEST),

    # ---------------- 试用通道（越线之后能不能回来） ----------------
    Mutation("站点复活", "试用通道不接进扇出（可搜源为 0 时整条资产直接空转）",
             REGISTRY_SOURCE,
             "        prob = registry.probation_sites()",
             "        prob = {}",
             SITE_FAULT_TEST),
    Mutation("站点复活", "试用不筛模板（没学过搜索的站也去试，白烧超时）",
             REGISTRY,
             "            if not has_search_tpl(s):\n"
             "                continue",
             "            if False:\n"
             "                continue",
             SITE_FAULT_TEST),
    Mutation("站点复活", "试用不认冷却（一轮搜索里同一个站被反复挑中）",
             REGISTRY,
             "            if now - int(s.get(\"probation_at\") or 0) < PROBATION_COOLDOWN:",
             "            if False:",
             SITE_FAULT_TEST),

    # ---------------- 「模板认不认关键词」（2026-11-18）----------------
    # 现场：`www.ldxs1.net` 搜「斗破苍穹」抽出 65 条书链接、换控制词 `zzqqxxv`
    # 抽出 62 条（95%），而真站 tadu/384g 对同一个词都是 0 条。
    # 旧代码把这种站记成 `search_miss`（"这站没这本书"）→ 模板永不作废。
    # 五条突变对应五个要害：闸门是否够窄、判中了有没有真的走形态账、
    # 阈值够不够保守、判不出来时会不会当判假、以及有没有留下能复盘的那一格。
    Mutation("认词", "闸门放宽成「所有站都做控制实验」（冷门书会给每个站多打一个请求）",
             REGISTRY,
             '    return (int(s.get("search_hit") or 0) <= 0\n'
             '            or int(s.get("search_kwblind") or 0) > 0)',
             "    return True",
             SITE_FAULT_TEST),
    Mutation("认词", "判中了仍按真实条数记 raw（只会记成 search_miss，模板永远作废不了）",
             REGISTRY_SOURCE,
             "                                    raw=0 if kwblind else len(items),",
             "                                    raw=len(items),",
             SITE_FAULT_TEST),
    Mutation("认词", "阈值退化成「控制词抽到 >0 条就判假」（真站的推荐位会被误杀）",
             REGISTRY_SOURCE,
             "        ignored = ctrl_n >= need",
             "        ignored = ctrl_n > 0",
             SITE_FAULT_TEST),
    Mutation("认词", "控制请求打不通也照样判假（把「没结论」当成「判假」）",
             REGISTRY_SOURCE,
             '            logger.debug("控制实验抓取失败 %s: %s（按「没结论」处理，不判假）",\n'
             "                         host, e)\n"
             "            return False",
             '            logger.debug("控制实验抓取失败 %s: %s（按「没结论」处理，不判假）",\n'
             "                         host, e)\n"
             "            return True",
             SITE_FAULT_TEST),
    Mutation("认词", "判中了不记 `search_kwblind`（复盘看不出这个站是不认词，还是没这本书）",
             REGISTRY,
             '            cur["search_kwblind"] = int(cur.get("search_kwblind") or 0) + 1',
             '            cur["search_kwblind"] = 0',
             SITE_FAULT_TEST),

    # ---------------- 同一个页面/目录被并发抓 N 遍（tools/test_page_flight.py）--
    # 2026-11-23。缓存只在**跑完之后**才有值，所以冷缓存下的并发请求会各自
    # 把同一件最贵的活重做一遍：长书目录 = 两份 21 页分页（线上一次 107 秒），
    # 而日志一直写 `候选=1 成书=1`。这条母题已经第三次出现（11-01 搜索、
    # 11-22 分页、今天 page_of/cached），所以每一处都要有独立的牙。
    Mutation("单飞", "`cached()` 不走单飞（并发未命中各自跑一遍 producer）",
             UTILS,
             "    val = single_flight(key, producer)",
             "    val = producer()",
             PAGE_FLIGHT_TEST),
    Mutation("单飞", "登记簿永远当「没人跑」（每个调用都自己当领跑者）",
             UTILS,
             "            cur = _flights.get(key)",
             "            cur = None",
             PAGE_FLIGHT_TEST),
    Mutation("单飞", "`page_of` 的 key 里没有 `full`（下载与探测合成一份）",
             DISCOVERY,
             'f"pg{int(bool(full))}:{url}"',
             'f"pg:{url}"',
             PAGE_FLIGHT_TEST),
    Mutation("单飞", "跑完不摘牌（单飞退化成缓存：新站学会了还返回旧空结果）",
             UTILS,
             "        mine.val = val\n"
             "        with _flight_lock:\n"
             "            if _flights.get(key) is mine:\n"
             "                _flights.pop(key, None)\n"
             "        mine.ev.set()",
             "        mine.val = val\n"
             "        mine.ev.set()",
             PAGE_FLIGHT_TEST),
    Mutation("单飞", "领跑的失败后不唤醒等着的人（请求挂到超时才回来）",
             UTILS,
             "            mine.ev.set()               # 先摘牌再唤醒：别让新来的人挂到尸首上",
             "            pass",
             PAGE_FLIGHT_TEST),
    Mutation("单飞", "缓存时间记成开始时刻（producer 比 TTL 慢时等于没缓存）",
             UTILS,
             "        _mem_cache[key] = (time.time(), val)",
             "        _mem_cache[key] = (now, val)",
             PAGE_FLIGHT_TEST),

    # ---------------- 反证残留回写（tools/test_ship_chain.py）---------------
    # 2026-11-23 实测：昨天的残留把今天新加的代码静默回滚，工具只打一行「已还原」。
    Mutation("残留", "过期残留照样回写（把今天的改动静默回滚成昨天那版）",
             MUTATE_SELF,
             # ⚠ 必须拼串：本文件里的突变清单也会被"唯一命中"扫描扫到，
             #   直接写成整句就会命中 2 处（定义 + 这条清单），基线当场红。
             "_RECOVER_FRESH = " + "60 * 60",
             "_RECOVER_FRESH = " + "10 ** 9",
             CHAIN_TEST),

    # ---------------- 账本的含义（tools/test_search_ledger.py）----------------
    # 2026-11-26。这一组破坏的全是**账**，不是行为：搜索照跑，只是
    # search.done 那一行开始说反话。日报每天照着它下结论，所以它比
    # 行为 bug 更危险 —— 行为 bug 用户会叫，账本说谎**没人会叫**。
    Mutation("账本", "`可读=` 数回目录可达（把「打不开正文」写成「能读」）",
             MAIN,
             "可读=sum(1 for r in results if r.readable),",
             "可读=sum(1 for r in results if r.available),",
             LEDGER_TEST),
    Mutation("账本", "判假的 host 不点名（只剩一个数字，复盘查不到是哪个站）",
             ENGINE,
             '    head = ",".join(f"{h}:{(w or \'\')[:12]}" for h, w in failed[:3])',
             '    head = ""',
             LEDGER_TEST),
    Mutation("账本", "判假超过 3 个时沉默截断（不写 +N）",
             ENGINE,
             '    tail = f"+{len(failed) - 3}" if len(failed) > 3 else ""',
             '    tail = ""',
             LEDGER_TEST),
    Mutation("账本", "并行兜底交回几条被默认值冲成 0（联网= 永远说「没跑」）",
             ENGINE,
             "            web_gave = len(web_extra)",
             "            web_gave = 0",
             FALLBACK_TEST),
    Mutation("账本", "正文全判假时不再补联网（用户只拿到一张读不了的卡）",
             ENGINE,
             "        late_evidence = (bool(results) and bool(sample) and not already_web\n"
             "                         and not any(r.readable for r in results)",
             "        late_evidence = (False and bool(results) and bool(sample) and not already_web\n"
             "                         and not any(r.readable for r in results)",
             FALLBACK_TEST),

    # ---------------- 「试过」不等于「验完」（tools/test_engine_budget.py ⑨b/⑨c）----
    # 2026-12-06《人类简史》：`探测=2轮/探2个/跳过已验0 耗时ms=27591`。
    # 第一轮超预算，候选停在 available=None，第二处 probe_all 判它"没验过"
    # → 同站再撞 12 秒。要"别重探"必须记「试过」，不能拿「验完」冒充。
    Mutation("探测去重", "去重只看「验完没」（超预算的候选被第二轮重探）",
             ENGINE,
             "            if r.available is not None or r.probe_tried:",
             "            if r.available is not None:",
             BUDGET_TEST),
    Mutation("探测去重", "动手时不记「试过」（去重条件拿到的是永假值）",
             ENGINE,
             "        r.probe_tried = True",
             "        r.probe_tried = False",
             BUDGET_TEST),
    Mutation("探测去重", "卡在自家冷却上不单记（和「页面打不开」混成一笔）",
             ENGINE,
             # ⚠ 不能只写 `            if is_local_cooldown(e):` ——
             #   12 个空格是上面那个 16 空格缩进处的**子串**，会命中 2 处、
             #   改掉引擎扇出那段（而这里原样未动）→ 突变"存活"，看着像没牙。
             #   带上注释与函数体，靶点才唯一。
             "            # 混为一谈：前者过 90 秒就能读，后者才是真的没有。账本单开一格点名。\n"
             "            if is_local_cooldown(e):\n"
             "                r.probe_cooled = True",
             "            # 混为一谈：前者过 90 秒就能读，后者才是真的没有。账本单开一格点名。\n"
             "            if False:\n"
             "                r.probe_cooled = True",
             BUDGET_TEST),
    Mutation("探测去重", "探测账本不写「冷却」（可读=0 又没有解释）",
             ENGINE,
             '    tail = f"/冷却{cooled}"',
             '    tail = ""',
             BUDGET_TEST),

    # ---------------- 一次失败只许发一枪（tools/test_fetch_cooldown.py）------------
    # 2026-12-06。连接级失败刚把域名锁 90 秒，转头睡 0.5 秒又敲一次门：
    # 第二枪必然落空，却要再等满一个超时（12s）→ 一次探测 25s > 12s 预算。
    Mutation("抓取重试", "锁了域名之后还再敲一次门（第二枪必然落空）",
             UTILS,
             '            mark_blocked(url, _BLOCK_SECONDS, why=f"连不上：{type(e).__name__}")\n'
             "            break",
             '            mark_blocked(url, _BLOCK_SECONDS, why=f"连不上：{type(e).__name__}")\n'
             "            if attempt >= min(retries, 1):\n"
             "                break\n"
             "            time.sleep(0.5)",
             FETCH_TEST),
    Mutation("抓取重试", "冷却只在进函数时查一次（重试那一枪不查）",
             UTILS,
             "        left = cooldown_left(url)",
             "        left = 0.0",
             FETCH_TEST),
    Mutation("抓取重试", "冷却日志不写原因（复盘只知道「进了冷却」，不知道为什么）",
             UTILS,
             '    logger.info("域名 %s 进入冷却 %.0fs%s", host, seconds,\n'
             '                f"（{why}）" if why else "")',
             '    logger.info("域名 %s 进入冷却 %.0fs%s", host, seconds, "")',
             FETCH_TEST),
    # 2026-12-21：mele6 章节页 / wyshu 分类页对桌面 UA 回 403、对移动 UA 回 200。
    # 修在 fetch_text（所有来源共用的入口），403 换一次移动 UA 再判死。
    Mutation("抓取重试", "403 不换移动 UA（桌面 UA 被挡的站整章/整个索引读不到）",
             UTILS,
             "            if code == 403 and not mobile_tried:",
             "            if False:",
             FETCH_TEST),
    Mutation("抓取重试", "换 UA 还是桌面 UA（换了等于没换）",
             UTILS,
             'MOBILE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)'
             ' AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"',
             "MOBILE_UA = UA",
             FETCH_TEST),
    # 闸门装在**所有入口**上：只盯 fetch_text 那一处，另外两个调用点
    # （自有来源限速页 / xbqg5200 空壳页）照样能静默进冷却。
    Mutation("抓取重试", "自有来源那条入口不写冷却原因（闸门只装在一个入口=没装）",
             REGISTRY_SOURCE,
             '                         why=f"站回了限速页（要求间隔 {_wait or 30} 秒）")',
             '                         )',
             FETCH_TEST),

    # ---------- 站内搜索/聚合页不是书页（tools/test_websearch.py G 组）---------
    # 现场（2026-12-07 本地真机《遥远的救世主》）：唯一的「像这本书」的候选是
    # fanqienovel.com/keyword/<id>（番茄关键词聚合页）。标题带全书名、域名是
    # 小说站 → score=84 > CONFIDENT=60 → rank() 认定"已找到高分结果"只留它
    # → 交付一张 0 章、点不开的卡，账上写 `候选=1 可读=0`。
    # 判据只看 URL 结构（路径段 + 查询串），不看页面文案。
    Mutation("搜索页", "过滤关掉（关键词聚合页重新占走冷门书的唯一名额）",
             WEBSEARCH,
             "    if _is_search_page(url):",
             "    if False:",
             WEBSEARCH_TEST),
    Mutation("搜索页", "只看路径段、不看查询串（?q= / ?wd= / ?searchkey= 全放行）",
             WEBSEARCH,
             "    for part in (p.query or \"\").split(\"&\"):\n"
             "        key = part.split(\"=\", 1)[0].strip().lower()\n"
             "        if key in _SEARCH_PARAM:\n"
             "            return True\n",
             "",
             WEBSEARCH_TEST),
    Mutation("搜索页", "剔了但不记账（剔除变成静默，复盘只看到候选莫名少一条）",
             WEBSEARCH,
             "        _SEARCH_PAGE_DROPS.append(host)",
             "        pass",
             WEBSEARCH_TEST),
    Mutation("搜索页", "联网候选账不带书名（14 本书的探针归不了属）",
             WEBSEARCH,
             'logger.info("联网候选: 书名=%s 去重前=%d 取=%d 各引擎=%s 搜索页=%d",\n'
             '                keyword, len(found), first_n,',
             'logger.info("联网候选: 去重前=%d 取=%d 各引擎=%s 搜索页=%d",\n'
             '                len(found), first_n,',
             WEBSEARCH_TEST),

    # --------- 来源库自己也不许把搜索/聚合页当书（tools/test_registry.py ⑨f/⑨g）----
    # 2026-12-13 现场（本机 8123，同一本《遥远的救世主》连搜三次）：
    #   09:21:54 候选=1 成书=1 确切=0 可读=0 联网发现=1
    #   09:21:58 verify.fail 源=web 书名="遥远的救世主原著免费 相关帖子"
    #            原因="页面不存在 (404)"
    # 这条"书"就是 12-07 那条番茄 `/keyword/<id>` 聚合页 —— 联网那条路当时
    # 剔干净了，**来源库这条路原样把它交回来**：`from_registry()` 命中即返回、
    # 连搜索引擎都不问，于是唯一候选是它，它 404，整轮交白卷。
    # 三处突变要证明：收录侧、读侧、连续失败出口各自都有牙。
    Mutation("书账", "收录侧不挡聚合页（醒来又是一条 404 占名额）",
             REGISTRY,
             '    if _is_search_page_url(url):\n'
             '        # 收录侧就挡住（2026-12-13）',
             '    if False:\n'
             '        # 收录侧就挡住（2026-12-13）',
             REGISTRY_TEST),
    Mutation("书账", "读侧不挡老数据（只装写入侧＝老脏数据天天照旧占名额）",
             REGISTRY,
             '        if _is_search_page_url(url):\n'
             '            stale_pages += 1',
             '        if False:\n'
             '            stale_pages += 1',
             REGISTRY_TEST),
    Mutation("书账", "连续失败不累加（死链永远 fail_streak=0、永远健康）",
             REGISTRY,
             '            cur["fail_streak"] = int(cur.get("fail_streak", 0)) + 1',
             '            cur["fail_streak"] = 0',
             REGISTRY_TEST),
    Mutation("书账", "健康判据不看连续失败（回到 fail>ok*2，等于要 19 次）",
             REGISTRY,
             '    if int(book.get("fail_streak", 0) or 0) >= BOOK_FAIL_STREAK_MAX:',
             '    if False:',
             REGISTRY_TEST),
    Mutation("书账", "探测失败不回流（verify.fail 只写日志，库里永远 fail=0）",
             ENGINE,
             '                        if book_address_gone(r):',
             '                        if False:',
             REGISTRY_TEST),
    Mutation("书账", "自限流也回流（把我们打太快记成「这本书没了」）",
             ENGINE,
             '    if getattr(r, "probe_cooled", False):\n        return False',
             '    if False:\n        return False',
             REGISTRY_TEST),

    # ------------- 站内搜索「停用 / 复活」（tools/test_search_park.py）-------------
    # 2026-12-08：`is_healthy` 对可搜源用的是**终身比值**，于是"成功后一直失败"
    # 的站永远判不死 —— 当天 8 个可搜源里 3 个（384g 每轮 403、xkushu 连不上、
    # aykanshu 8 秒才回）一条候选都交不回来，却每轮先吃掉 5 秒预算，
    # 17 次搜索里 15 次写着「没答完的是 www.384g.com…」，一次处置都没有。
    Mutation("搜索停用", "停用判据拆掉（回到终身比值，死了的站永久占名额）",
             REGISTRY,
             "    return (has_search_tpl(site) and _tpl_can_search(site)\n"
             "            and is_healthy(site) and not search_parked(site)\n"
             "            and not site_content_gated(site))",
             "    return (has_search_tpl(site) and _tpl_can_search(site)\n"
             "            and is_healthy(site)\n"
             "            and not site_content_gated(site))",
             PARK_TEST),
    Mutation("搜索停用", "同风暴不去重（一场风暴凑满 4 票，好站被秒停用）",
             REGISTRY,
             "        if at and now - at <= SEARCH_BAD_GAP:\n"
             "            return search_bad_count(cur)",
             "        if False:\n"
             "            return search_bad_count(cur)",
             PARK_TEST),
    Mutation("搜索停用", "锚点跟着最近一枪走（窗口滑动，票数永远凑不满）",
             REGISTRY,
             "        if at and now - at <= SEARCH_BAD_GAP:\n"
             "            return search_bad_count(cur)\n"
             "        n = search_bad_count(cur) + 1",
             "        if at and now - at <= SEARCH_BAD_GAP:\n"
             "            cur[\"search_bad_at\"] = now\n"
             "            return search_bad_count(cur)\n"
             "        n = search_bad_count(cur) + 1",
             PARK_TEST),
    Mutation("搜索停用", "搜出东西也不清账（停用变终身判决，没有出口）",
             REGISTRY,
             "        if (hits > 0 or raw > 0) and search_bad_count(cur):",
             "        if False:",
             PARK_TEST),
    Mutation("搜索停用", "只有 hits>0 才算开口（raw>0 也被判失败，冤枉真站）",
             REGISTRY,
             "        if (hits > 0 or raw > 0) and search_bad_count(cur):",
             "        if hits > 0 and search_bad_count(cur):",
             PARK_TEST),
    Mutation("搜索停用", "试用通道不收停用站（停了就永远回不来）",
             REGISTRY,
             "            if is_healthy(s) and not search_parked(s):",
             "            if is_healthy(s):",
             PARK_TEST),
    Mutation("搜索停用", "超预算只写日志不记账（今天这个 bug 本身）",
             REGSRC,
             "                registry.note_search_bad(\n"
             "                    h, why=f\"预算内没答完({SEARCH_BUDGET:.0f}s)\")",
             "                pass",
             PARK_TEST),
    Mutation("搜索停用", "我们自己限流冷却也记成站失败（拿保护去喂死刑）",
             REGSRC,
             "            why = registry.site_fault_why(e)\n"
             "            if why is None:",
             "            why = registry.site_fault_why(e)\n"
             "            registry.note_search_bad(host, why=\"冷却也算\")\n"
             "            if why is None:",
             PARK_TEST),

    # ---- 自有来源内部账（2026-12-09）---------------------------------------
    # 这一组盯的是「账写进了没人读的通道」：前端进度通道长得像日志，
    # 但 app.log 里一行都没有 —— 复盘永远看不到"这一轮问了几个站"。
    Mutation("自有来源账", "汇总行改回 self.log（前端通道，app.log 里没有）",
             REGSRC,
             '        logger.info("%s", tally.line(keyword, len(results), elapsed))',
             '        self.log("自有来源", tally.line(keyword, len(results), elapsed), True)',
             SRCLEDGER_TEST),
    Mutation("自有来源账", "全被自己冷却挡住也照旧 return []（记成「答了」）",
             REGSRC,
             "        if tally.all_blocked() and not results:",
             "        if False:",
             SRCLEDGER_TEST),
    Mutation("自有来源账", "有站真问了也抛（把「没问」扩大成「问不好」）",
             REGSRC,
             "        return bool(self.asked) and len(set(self.blocked)) >= self.asked",
             "        return bool(self.asked)",
             SRCLEDGER_TEST),
    Mutation("自有来源账", "把「我们自己的冷却」记成「抓取挂了」（拿保护去喂死刑）",
             REGSRC,
             '                if tally is not None:\n'
             '                    tally.note("blocked", host)',
             '                if tally is not None:\n'
             '                    tally.note("failed", host)',
             SRCLEDGER_TEST),
    Mutation("自有来源账", "停用站数不报（库里有 8 个 ≠ 这一轮问 8 个）",
             REGSRC,
             "            parked_n = len(registry.parked_sites())",
             "            parked_n = 0",
             SRCLEDGER_TEST),
    Mutation("自有来源账", "被我们自己挡掉的站也算「答了」（一行自相矛盾：答=8 自限=2）",
             REGSRC,
             "        return max(0, self.completed - len(set(self.blocked)))",
             "        return max(0, self.completed)",
             SRCLEDGER_TEST),

    # ---- 库命中短路（2026-12-14）------------------------------------------
    # 这一组盯的是「命中即 return」：库里一条 404 的书页，把整轮联网关掉，
    # 而重试走的是同一个 search()，于是结构性出不去。
    # 12-13 只把「聚合页」挡在收录/读取两处，治不了"站把 /book/123 删了"。
    Mutation("库短路", "命中即返回（一条死链又能把整轮联网关掉）",
             WEBSRC,
             "        if hit and not stale:",
             "        if hit:",
             REGISTRY_TEST),
    Mutation("库短路", "不看失败史（把「曾失败过」当成「已经找到了」）",
             WEBSRC,
             '        stale = [r for r in hit if _lib_unusable(r)]',
             "        stale = []",
             REGISTRY_TEST),
    Mutation("库短路", "看不见本地冷却（域名被锁期间库命中仍短路联网）",
             WEBSRC,
             '    return cooldown_left(getattr(r, "url", "") or "") > 0',
             "    return False",
             REGISTRY_TEST),
    Mutation("库短路", "快路把账清成 {}（联网核又变成 -，跑了与没跑合成一笔）",
             WEBSRC,
             '            self.last_tally = {"registry_hit": len(hit)}',
             "            self.last_tally = {}",
             REGISTRY_TEST),
    Mutation("库短路", "库命中不再带回去（引擎 0 条时比原来更差）",
             WEBSRC,
             "        return _merge_by_url(hit, out)",
             "        return out",
             REGISTRY_TEST),
    Mutation("库短路", "冷却中不算账（联网核不写 冷却→仍出去找）",
             WEBSRC,
             '        if cooled_n:\n            self.last_tally["registry_cooled"] = cooled_n',
             '        if cooled_n:\n            self.last_tally["registry_cooled"] = 0',
             REGISTRY_TEST),
    Mutation("库短路", "联网核 里不写「曾失败→仍出去找」（账上空一格）",
             ENGINE,
             '            s += f"(曾失败{tally[\'registry_stale\']}→仍出去找)"',
             '            s += ""',
             REGISTRY_TEST),
    Mutation("库短路", "联网核 里不写「冷却→仍出去找」（账上空一格）",
             ENGINE,
             '            s += f"(冷却{tally[\'registry_cooled\']}→仍出去找)"',
             '            s += ""',
             REGISTRY_TEST),

    # ---- 正文抽样判据（2026-12-15）----------------------------------------
    # 盯的是「空壳章节页 / 预算截断」被 readable 算成可读：
    # 线上《鬼吹灯》`可读=4 正文=真2/假0/未验2`，其中 wyshu 472 章每页 0 字。
    Mutation("抽样判据", "空壳章节页回到 ok=None（readable 又当可读放行）",
             BASE,
             "            if type(self).fetch_chapter is not Source.fetch_chapter:",
             "            if False:",
             SAMPLE_TEST),
    Mutation("抽样判据", "正文抓不到但不点名（判假只剩一个空原因）",
             BASE,
             '                        "note": "目录能打开，但正文抓不到（章节页为空或抓取失败）"}',
             '                        "note": ""}',
             SAMPLE_TEST),
    Mutation("抽样判据", "预算收手时不标截断（没验完的候选留在原地）",
             ENGINE,
             "            leftovers = [r for _f, r in futs.items() if not r.sampled]",
             "            leftovers = []",
             SAMPLE_TEST),
    Mutation("抽样判据", "截断标记写成 False（后台线程跑完还会写回成可读）",
             ENGINE,
             "                r.sample_cut = True",
             "                r.sample_cut = False",
             SAMPLE_TEST),
    Mutation("抽样判据", "账本不打「未抽=N」（被砍的候选沉默消失）",
             ENGINE,
             '        s += f"/未抽{unsampled}"',
             '        s += ""',
             SAMPLE_TEST),
    Mutation("抽样判据", "stats 的 sample_unsampled 恒 0（整轮搜索账本看不到未抽）",
             ENGINE,
             "                    1 for r in results if r.available and not r.sampled),",
             "                    0),",
             SAMPLE_TEST),

    # ---- 正文抽样判假回流来源库（2026-12-16）--------------------------------
    # 现场：`book.washai.net` 的库条目 ok=2/fail=None，verify.ok 目录正常，
    # 抽样 `假1(book.washai.net:目录能打开，但正文抓不到)`，但失败账纹丝不动
    # → lib_fail_streak 恒 0 → 下一轮「库里有」继续短路联网。
    Mutation("正文回流", "抽样判假不写回来源库（死书页仍 lib_fail_streak=0）",
             ENGINE,
             '    if r.sample_ok is not False or r.probe_cooled or not (r.url or "").strip():',
             "    if True:",
             SAMPLE_TEST),
    Mutation("正文回流", "本地限流冷却里的空正文也记成书死（把我们自己的保护记账）",
             ENGINE,
             "    if cooldown_left(r.url) > 0:",
             "    if False:",
             SAMPLE_TEST),
    Mutation("正文回流", "库外临时地址也写进来源库（造幽灵失败记录）",
             ENGINE,
             "    if not _reg.known_book(r.url):",
             "    if False:",
             SAMPLE_TEST),
    Mutation("正文回流", "写回时记成功（fail_streak 不涨，下一轮照旧短路）",
             ENGINE,
             "    _reg.note_book(r.url, host=host_of(r.url), ok=False)",
             "    _reg.note_book(r.url, host=host_of(r.url), ok=True)",
             SAMPLE_TEST),
    Mutation("正文回流", "抽样正常分支不回流（只有抛异常那条路写）",
             ENGINE,
             "        r.sample_note = info.get(\"note\", \"\") or \"\"\n"
             "        note_sample_outcome(r)\n        return r",
             "        r.sample_note = info.get(\"note\", \"\") or \"\"\n"
             "        return r",
             SAMPLE_TEST),
    Mutation("正文回流", "抽样抛异常分支不回流",
             ENGINE,
             "            r.sample_ok = info.get(\"ok\")\n"
             "            if r.sample_ok is None:\n"
             "                r.sample_inconclusive = True\n"
             "            r.sample_note = note_for_exception(e)\n"
             "            note_sample_outcome(r)\n"
             "            return r",
             "            r.sample_ok = info.get(\"ok\")\n"
             "            if r.sample_ok is None:\n"
             "                r.sample_inconclusive = True\n"
             "            r.sample_note = note_for_exception(e)\n"
             "            return r",
             SAMPLE_TEST),

    # ---- 正文抽样墙钟 + 超时≠判假（2026-12-18）-----------------------------
    # 现场：fast_mode 单请求 timeout=12s（还带重试）> SAMPLE_BUDGET=10s，
    # 一个慢候选吃穿整段 → 其它候选标「未抽」；而超时抛异常被包成 ok=False，
    # 既写回来源库失败账、又在 `正文=` 里报成「假」。
    Mutation("抽样墙钟", "fetch_text 不夹剩余墙钟（单请求仍按 12s 等）",
             UTILS,
             "            timeout = remain if timeout is None else min(timeout, remain)",
             "            timeout = base_timeout",
             SAMPLE_TEST),
    Mutation("抽样墙钟", "wall_deadline 不生效（线程局部仍写 None）",
             UTILS,
             "    _local.deadline = deadline\n",
             "    _local.deadline = None\n",
             SAMPLE_TEST),
    Mutation("抽样墙钟", "BudgetSpent 被记成站点故障（我们自己收手算对方挂了）",
             ROOT / "app" / "registry.py",
             "    if is_local_cooldown(exc) or isinstance(exc, BudgetSpent):",
             "    if is_local_cooldown(exc):",
             SAMPLE_TEST),
    Mutation("抽样墙钟", "瞬时抓取异常一律判假（超时/连接断也被当内容假）",
             BASE,
             "    if sample_error_inconclusive(e):\n"
             "        return {\"ok\": None, \"chars\": 0, \"note\": note,\n"
             "                \"inconclusive\": True, \"ms\": _ms(t0)}",
             "    if False:\n"
             "        return {\"ok\": None, \"chars\": 0, \"note\": note,\n"
             "                \"inconclusive\": True, \"ms\": _ms(t0)}",
             SAMPLE_TEST),
    Mutation("抽样墙钟", "_sample_one 不认墙钟（仍用 12s 默认超时）",
             ENGINE,
             "            with wall_deadline(book_deadline), fast_mode(\n"
             "                    retries=0, timeout=max(0.05, left)):",
             "            with fast_mode():",
             SAMPLE_TEST),
    Mutation("抽样墙钟", "单本抽样不夹上限（一个慢候选吃满整段 10s）",
             ENGINE,
             "        book_deadline = min(deadline, time.time() + SAMPLE_BOOK_TIMEOUT)",
             "        book_deadline = deadline",
             SAMPLE_TEST),
    Mutation("抽样墙钟", "无结论候选不标 inconclusive（readable 又当可读）",
             ENGINE,
             "        if r.sample_ok is None and info.get(\"inconclusive\"):\n"
             "            r.sample_inconclusive = True",
             "        if False:\n"
             "            r.sample_inconclusive = True",
             SAMPLE_TEST),
    Mutation("抽样墙钟", "readable 不认 inconclusive（无结论被算成可读）",
             ROOT / "app" / "models.py",
             "        if self.sample_inconclusive:\n"
             "            return False\n",
             "",
             SAMPLE_TEST),
    Mutation("抽样墙钟", "账本不打「无结论=N（host:原因）」",
             ENGINE,
             '        s += f"/无结论{len(inconc)}({ih}{it})"',
             '        s += ""',
             SAMPLE_TEST),

    # ---- 探测墙钟 + 异常分类（2026-12-27）---------------------------------
    # 现场《快穿·繁花》：`候选=1 可达=0 可读=0 探测=2轮/探1个/跳过已验1/冷却0
    # 耗时ms=16019`。`_probe_one` 只 `fast_mode()`（12s + 1 次重试）不认整段墙钟，
    # 引擎先返回可达=0，后台线程继续发请求且零 verify 账；基类 probe 又把
    # BudgetSpent/LocalCooldown 吞成 ok=False（未验完被猜成打不开、冷却不进账）。
    Mutation("探测墙钟", "_probe_one 不认整段墙钟（仍用 12s 默认超时+重试）",
             ENGINE,
             "            with wall_deadline(deadline), fast_mode(\n"
             "                    retries=0, timeout=max(0.05, left)):\n"
             "                info = src.probe(r)",
             "            with fast_mode():\n"
             "                info = src.probe(r)",
             SAMPLE_TEST),
    Mutation("探测墙钟", "probe_all 不把整段 deadline 传进 worker（只用来等）",
             ENGINE,
             "        futs = {pool.submit(self._probe_one, r, deadline): r for r in head}",
             "        futs = {pool.submit(self._probe_one, r): r for r in head}",
             SAMPLE_TEST),
    Mutation("探测墙钟", "BudgetSpent 被记成「不可用」（没验完被当成书打不开）",
             ENGINE,
             "            if isinstance(e, BudgetSpent) or time.time() >= deadline:\n"
             "                # 到点收手 = 没验完（无结论），不是\"这本书打不开\"。\n"
             "                r.probe_cut = True\n"
             "                r.note = note_for_exception(e)\n"
             "                return r",
             "            if isinstance(e, BudgetSpent) or time.time() >= deadline:\n"
             "                r.available = False\n"
             "                r.note = note_for_exception(e)\n"
             "                return r",
             SAMPLE_TEST),
    Mutation("探测墙钟", "基类 probe 吞掉 BudgetSpent/LocalCooldown（冷却不进账/未验当判假）",
             BASE,
             "        except (BudgetSpent, LocalCooldown):\n"
             "            # ⚠ 这两类不是「页面打不开」，不能吞成 ok=False：",
             "        except ():\n"
             "            # ⚠ 这两类不是「页面打不开」，不能吞成 ok=False：",
             SAMPLE_TEST),
    Mutation("探测墙钟", "截断后后台线程跑完仍回写 available（未验完翻供成可用）",
             ENGINE,
             "        if r.probe_cut:\n"
             "            return r\n"
             "        ok = info.get(\"ok\")",
             "        if False:\n"
             "            return r\n"
             "        ok = info.get(\"ok\")",
             SAMPLE_TEST),
    Mutation("探测墙钟", "账本不写「未验=N」（探了没结论的沉默混进探过）",
             ENGINE,
             "    if cut:\n"
             "        # 没探出结论的必须单列；不写就是沉默地把\"没验完\"混进\"探过了\"。\n"
             "        tail += f\"/未验{cut}\"",
             "    if False:\n"
             "        tail += f\"/未验{cut}\"",
             SAMPLE_TEST),
    Mutation("探测墙钟", "全不可用也写成「probe=0」并报警（今天两本被这条误报成关探测）",
             ENGINE,
             "                if never:\n"
             "                    logger.warning(",
             "                if True:\n"
             "                    logger.warning(",
             SAMPLE_TEST),

    # ---- 正文选块：名字带 content 的小广告块截胡正文（2026-12-20）----------
    # 现场《追风筝的人》@www.kepub.net：`<div id="content">` 里 5109 字正文，
    # 同页 `<div id="mini-window-content">` 211 字广告；"取最短（最内层）"选中广告
    # → 抽出 99 字 → 判「正文抓不到」→ 好书写回 book.unreadable / fail_streak 上涨。
    Mutation("正文选块", "命中容器名后又退回「取最短」（211 字广告夺走 5109 字正文）",
             WEB,
             "            near = [c for c in keyed if c[2] >= mx * 0.9]",
             "            near = list(keyed)",
             PICK_TEST),
    Mutation("正文选块", "学到 hint 时按文档顺序取第一个（广告先行时带出广告块）",
             WEB,
             "            sc = len(text) - 30 * links\n"
             "            key = (sc, -len(text))\n"
             "            if best_key is None or key > best_key:\n"
             "                best, best_key = text, key",
             "            key = (len(text), -links)\n"
             "            if best_key is None:\n"
             "                best, best_key = text, key",
             PICK_TEST),
    Mutation("正文选块", "非命中名的正文块再大也不回退（word_read 小广告压过 article）",
             WEB,
             "            if other is None or other[2] <= max(k_sc, 1) * 2.0:\n"
             "                return k_low, k_text",
             "            if True:\n"
             "                return k_low, k_text",
             PICK_TEST),
    Mutation("正文选块", "extract_content_hint 恒返回空串（学不到容器名）",
             WEB,
             "    low, _text = _choose_content_block(_content_cands(html), min_chars)\n"
             "    if not low:\n"
             "        return \"\"",
             "    low, _text = \"\", \"\"\n"
             "    if not low:\n"
             "        return \"\"",
             PICK_TEST),

    # ---- 3~7 章的短书目被两处「至少 8 条」挡死（2026-12-22 复盘《繁花》）----
    # 现场：塔读《繁花》6 章页 → kind=chapter toc=0 → verify.fail「不是目录页」。
    Mutation("短目录", "短目录下限改回 8（3~7 章短书全被拒）",
             WEB,
             "SHORT_TOC_MIN = 3",
             "SHORT_TOC_MIN = 8",
             SHORT_TOC_TEST),
    Mutation("短目录", "章号只要有就不查连续（残目录/重复章号混进来）",
             WEB,
             "    if nums != list(range(1, len(numbered) + 1)):",
             "    if not nums:",
             SHORT_TOC_TEST),
    Mutation("短目录", "短目录不清理伪条目（「免费阅读」按钮混进章节表）",
             WEB,
             "    return [c for _, c in sorted(numbered, key=lambda x: x[0])]",
             "    return list(chapters)",
             SHORT_TOC_TEST),
    Mutation("短目录", "extract_toc 仍按「至少 min_items 条」硬门槛（短书 0 章）",
             WEB,
             "        _short = short_toc_clean(chapters)\n"
             "        if len(chapters) < min_items:\n"
             "            if _short is None:\n"
             "                continue\n"
             "            chapters = _short\n"
             "        elif _short is not None:\n"
             "            chapters = _short",
             "        if len(chapters) < min_items:\n"
             "            continue",
             SHORT_TOC_TEST),
    Mutation("短目录", "analyze 第二道门仍写死 len(toc) >= 8（前面放行也白搭）",
             WEB,
             "    if len(toc) >= 8 or short_toc_clean(toc) is not None:",
             "    if len(toc) >= 8:",
             SHORT_TOC_TEST),

    # ---- 长目录里的「书名 / 免费阅读」按钮伪条目（2026-12-23 塔读长书 394→393）----
    Mutation("长目录", "extract_toc 不调 _drop_toc_buttons（长书伪条目照留）",
             WEB,
             "        chapters = _drop_toc_buttons(chapters, _book_keys)",
             "        pass",
             SHORT_TOC_TEST),
    Mutation("长目录", "不看「这一组本来像不像目录」就剔（无章号组里的同名条目也被删）",
             WEB,
             "    if numbered < max(3, len(chapters) // 2):\n"
             "        return chapters",
             "    if False:\n"
             "        return chapters",
             SHORT_TOC_TEST),
    Mutation("长目录", "只认导航词不认书名（书页主链接「书名」留下当第 1 章）",
             WEB,
             "        if _chapter_num_of(raw) is None:\n"
             "            if _is_nav_title(raw) or _title_key(raw) in book_keys:\n"
             "                continue",
             "        if _chapter_num_of(raw) is None:\n"
             "            if _is_nav_title(raw):\n"
             "                continue",
             SHORT_TOC_TEST),
    Mutation("长目录", "书名只读 og meta 不读 <title> 首段（无 meta 的站漏剔）",
             WEB,
             "    m = _TITLE_RE.search(_prep(html))\n"
             "    if m:\n"
             "        head = re.split(r\"[_\\-|—]\", _text_of(m.group(1)))[0]\n"
             "        if head:\n"
             "            keys.add(_title_key(head))",
             "    pass",
             SHORT_TOC_TEST),
    Mutation("长目录", "_build_chapters 不记原始锚文本（导航词洗完变成空串认不出）",
             WEB,
             "        raw = re.sub(r\"\\s+\", \" \", (txt or \"\").strip())",
             "        raw = title",
             SHORT_TOC_TEST),
    Mutation("长目录", "extract_toc 返回前不 pop 内部标记 _raw（泄漏给下游）",
             WEB,
             "        c[\"index\"] = i\n"
             "        c[\"_tpl\"] = tpl\n"
             "        c.pop(\"_raw\", None)",
             "        c[\"index\"] = i\n"
             "        c[\"_tpl\"] = tpl",
             SHORT_TOC_TEST),

    # ---- 整站只搜不可读 → 退池（2026-12-24《繁花》@www.tadu.com）-------------
    Mutation("整站不可读", "is_searchable 不认退池标记（退池了照样可搜）",
             REGISTRY,
             "            and not site_content_gated(site))",
             "            )",
             CGATE_TEST),
    Mutation("整站不可读", "退池门槛被改小（判 1 本就退）",
             REGISTRY,
             "SITE_UNREAD_MAX = 3",
             "SITE_UNREAD_MAX = 1",
             CGATE_TEST),
    Mutation("整站不可读", "同一本书反复判假也累加（按请求数不是按书数）",
             REGISTRY,
             "        if any(u == url[:200] for u, _ in recent):\n"
             "            return unread_streak(cur, now)",
             "        if False:\n"
             "            return unread_streak(cur, now)",
             CGATE_TEST),
    Mutation("整站不可读", "去重只跟最后一本比（A,B,A 交错被当成 3 本不同书）",
             REGISTRY,
             "        if any(u == url[:200] for u, _ in recent):\n"
             "            return unread_streak(cur, now)",
             "        if recent and recent[-1][0] == url[:200]:\n"
             "            return unread_streak(cur, now)",
             CGATE_TEST),
    Mutation("整站不可读", "窗口外判过假的 URL 不剔除（过期旧账仍占名额）",
             REGISTRY,
             "                if u and now - t <= SITE_UNREAD_WINDOW:",
             "                if u:",
             CGATE_TEST),
    Mutation("整站不可读", "旧库单值 unread_url 不迁移（升级后计数倒退）",
             REGISTRY,
             "    if (old and now - old_at <= SITE_UNREAD_WINDOW\n"
             "            and all(u != old for u, _ in rec)):",
             "    if False:",
             CGATE_TEST),
    Mutation("整站不可读", "窗口外的旧账继续累加（几个月前的判假仍算数）",
             REGISTRY,
             "    if at and now - at > SITE_UNREAD_WINDOW:\n"
             "        return 0",
             "    if False:\n"
             "        return 0",
             CGATE_TEST),
    Mutation("整站不可读", "抽到可读不清零连续计数",
             REGISTRY,
             "        cur[\"unread_streak\"] = 0\n"
             "        cur[\"unread_at\"] = 0",
             "        cur[\"unread_at\"] = 0",
             CGATE_TEST),
    Mutation("整站不可读", "退池没有到期日（永久拉黑，不会自动回池）",
             REGISTRY,
             "    return now - at < SITE_UNREAD_COOLDOWN",
             "    return at > 0",
             CGATE_TEST),
    Mutation("整站不可读", "引擎判假时不记站账（塔读你从未收录过书页，书账记不到）",
             ENGINE,
             "    elif (r.sample_ok is False and not r.probe_cooled and host\n"
             "          and cooldown_left(r.url) <= 0):",
             "    elif False:",
             CGATE_TEST),
    Mutation("整站不可读", "我们自己的探测冷却（probe_cooled）也记成站读不了",
             ENGINE,
             "    elif (r.sample_ok is False and not r.probe_cooled and host",
             "    elif (r.sample_ok is False and host",
             CGATE_TEST),
]


# ---------------------------------------------------------------- 还原保险
_ORIGINALS: dict[Path, str] = {}

# 被**外部改动**过的文件：本次进程缓存的原文已经过期，绝不能再往上写
# （见 `check_one` 的 finally —— 反证工具把别人刚保存的代码覆盖掉，
#   比"没还原"严重得多）。收尾的 `restore_all()` 也要跳过它们。
_CLOBBERED: set[Path] = set()

# ⚠ 一律用 `newline=""` 读写。为什么不是小事：
#   默认的文本模式会把 **CRLF 归一成 \n**（读）再把 \n **按平台写成 CRLF**（写）。
#   于是"读进来再写回去"看起来内容一样，磁盘上却可能**被换掉整份行尾**。
#   更要命的是 `restore_all()` 的复核用的是同一条归一化读法 —— 它会说
#   "逐字节一致 ✓"，而实际行尾已经变了。这个工具的本职就是"事后把源码
#   恢复原样"，恢复不干净等于把污染留在工作区里。
#   （`.py` 是 CRLF、`app/static/js/*.js` 是 LF，混着来 —— 正好会踩到。）
def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", newline="")


def _write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="")


# ------------------------------------------------------- 被强杀时的残留还原
# 为什么需要它（2026-10-15 真踩到，代价是一次莫名其妙的"基线全红"）：
#   `check_one()` 用 `try/finally` 还原，可 `finally` **只在 Python 能正常
#   退栈时才跑**。进程被 SIGTERM / 被工具超时杀掉时它不跑，`atexit` 也不跑
#   —— 那条突变就**留在了源码里**。
#   最阴的是下一步：工具紧接着再跑一次，而它是拿"**当前**内容"当基准的
#   （`_load` 第一次读盘就是基准），于是把上一次留下的污染**当成了基线**。
#   表现形式有两种，都不指向真因：
#     · "基线就是红的，跳过"（看着像测试烂了）
#     · 更糟 —— 反证全绿：被破坏的代码恰好和突变方向一致，突变等于没做。
#   对策：每写坏一个文件之前，把它的**原始内容**另存一份到 `_PENDING`；
#   跑完正常还原后把它**清空**；启动时若发现有内容，先还原再干活。
#
#   ⚠ 为什么是"清空"而不是"删除"：一轮全量反证会调它 50+ 次，`unlink()`
#     会撞上沙箱的**批量删除护栏**（实测：`SAFE_DELETE_BULK_CONFIRM_REQUIRED`，
#     整个反证步骤当场判失败 —— 而且报错出现在 mutate 的日志里，看起来像
#     测试烂了，其实是我自己在删文件）。留个空壳既等效，也不触发护栏。
_PENDING = ROOT / "dist" / "tmp" / "mutate_pending.json"
# 残留多久算「不可信」：崩掉的那一轮几分钟内就会被发现，一小时前的残留
# 说明这中间工作区大概率已经往前走了（见 `_recover_pending`）。
_RECOVER_FRESH = 60 * 60
# 上一次写进 `_PENDING` 的内容（内存里去重，避免上百次重复写盘）
_PENDING_LAST: str | None = None

# ------------------------------------------------------------------ 独占锁
# ⚠⚠ 为什么必须有它（2026-10-21 实测，代价是两个文件的源码被永久改坏）：
#   同一个仓库里**跑两个反证**（两个会话各跑一次 ship / 各自跑 mutate）时，
#   后启动那个进程的"基线"读到的是前一个**还没还原的突变版**，
#   于是它把"被改坏的源码"当成原文缓存下来；等它还原时，写回去的
#   就是这个坏版本 —— 突变变成了永久改动，还不报错。
#   当时的表现：`is_searchable()` 少了 `and is_healthy(site)`（坏站被算成
#   可搜资产）、`wikisource` 少了 deadline 判断，接着十几套测试"基线红"，
#   看上去像一堆测试同时烂了。
#   判据：**拿不到锁就不许改源码**。宁可让这次 ship 红，也不能把工作区改坏。
_LOCK = ROOT / "dist" / "tmp" / "mutate.lock"
_LOCK_FRESH = 20 * 60          # 秒。一轮全量反证约 5 分钟，20 分钟足够宽松


def _acquire_lock() -> bool:
    """拿到独占锁才能动源码。返回 False = 已经有一个反证在跑。"""
    try:
        if _LOCK.exists():
            age = time.time() - _LOCK.stat().st_mtime
            if age < _LOCK_FRESH:
                holder = ""
                try:
                    holder = _LOCK.read_text(encoding="utf-8").strip()
                except OSError:
                    pass
                print(f"✗ 已经有一个反证在跑（{holder or '?'}，"
                      f"{int(age)} 秒前留下的锁）—— 两个反证同时跑会把源码改坏。")
                print(f"  等它跑完再试；确认是残留的话删掉 {_LOCK.relative_to(ROOT)}")
                return False
            print(f"⚠ 捡到一个过期锁（{int(age / 60)} 分钟前），当残留处理")
        _LOCK.parent.mkdir(parents=True, exist_ok=True)
        _LOCK.write_text(f"pid={os.getpid()} at={time.strftime('%H:%M:%S')}",
                         encoding="utf-8")
        return True
    except OSError as e:
        # 写不了锁文件（只读目录之类）—— 不该因此把反证停掉，
        # 但要说出来：这种情况下"两个反证同时跑"的护栏就没有了。
        print(f"⚠ 拿不到锁文件（{e}）—— 这一轮没有并发保护")
        return True


def _release_lock() -> None:
    try:
        _LOCK.unlink(missing_ok=True)
    except OSError:
        pass


def _save_pending() -> None:
    """记下"已经动过、还没还原"的那些文件的原始内容。"""
    global _PENDING_LAST
    try:
        payload = json.dumps({str(p): t for p, t in _ORIGINALS.items()},
                             ensure_ascii=False)
    except (TypeError, ValueError):
        return
    # 内容没变就别再写 —— 一轮全量反证会调它上百次，而内容只在
    # "第一次碰某个文件"时才会变。少写 100 次纯属顺带。
    if payload == _PENDING_LAST:
        return
    try:
        _PENDING.parent.mkdir(parents=True, exist_ok=True)
        _PENDING.write_text(payload, encoding="utf-8", newline="")
        _PENDING_LAST = payload
    except OSError:
        pass          # 记不下来也不该让反证跑不成（正常退出还会还原）


def _clear_pending() -> None:
    global _PENDING_LAST
    if _PENDING_LAST == "{}":
        return
    try:
        _PENDING.write_text("{}", encoding="utf-8", newline="")
        _PENDING_LAST = "{}"
    except OSError:
        pass


def _recover_pending() -> list[str]:
    """上次跑了一半被杀？先把残留的突变还原掉，再拿干净内容当基准。

    ⚠ **过期残留不许回写**（2026-11-23 真被它吃掉一次）：
      `_PENDING` 存的是"写坏之前的原文"，它只对**同一轮**有意义。
      昨天的残留意味着这中间工作区可能已经往前走了 —— 照着昨天的原文
      回写，等于把今天的改动**静默回滚**，而工具只打一行「已还原」。
      实测代价：`app/discovery.py` 里刚加的一段单飞改动当场消失，
      报错却是"基线就是红的，跳过"，看起来像测试烂了。
      所以超过 `_RECOVER_FRESH` 的残留只点名、不回写，让人自己看 `git diff`。
    """
    try:
        data = json.loads(_PENDING.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not data:
        return []
    try:
        age = time.time() - _PENDING.stat().st_mtime
    except OSError:
        age = 0.0
    if age > _RECOVER_FRESH:
        try:
            names = " / ".join(str(Path(p).relative_to(ROOT)) for p in data)
        except ValueError:
            names = " / ".join(data)
        print(f"⚠ 残留突变是 {int(age / 60)} 分钟前的（超过 "
              f"{int(_RECOVER_FRESH / 60)} 分钟）—— **不回写**，它当时保存的是"
              f"更早的原文，回写会把今天的改动静默回滚。")
        print(f"  请自己核对这几个文件的 `git diff`：{names}")
        _clear_pending()
        return []
    fixed: list[str] = []
    for p, text in data.items():
        path = Path(p)
        try:
            if _read(path) != text:
                _write(path, text)
                fixed.append(f"{path.relative_to(ROOT)}")
        except OSError:
            pass
    _clear_pending()
    return fixed


def _load(path: Path) -> str:
    if path not in _ORIGINALS:
        _ORIGINALS[path] = _read(path)
    return _ORIGINALS[path]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _to_lf(text: str) -> str:
    """把 CRLF 归一成 LF，**只在内存里**做替换匹配用。

    ⚠ 为什么必须分两步（匹配用 LF、写盘用原样式）：
      · 突变里的 `old`/`new` 片段是照 `\\n` 写的（人写代码就是敲回车）；
      · 而仓库里的 `.py` 在工作区是 **CRLF**、`app/static/js/*.js` 是 LF。
      如果拿 `\\n` 的片段去 CRLF 的原文里 `in`，**永远找不到** ——
      工具会报"脱节"，而真相是它自己读错了行尾（刚踩过：
      一次全量 5 条 `detached`，看着像测试烂了）。
    """
    return text.replace("\r\n", "\n")


def _in_style(lf_text: str, sample: str) -> str:
    """按 `sample` 的行尾样式把 LF 文本还原（写盘用）。"""
    return lf_text.replace("\n", "\r\n") if "\r\n" in sample else lf_text


def restore_all() -> list[str]:
    """把动过的文件按原内容写回；返回"没能还原"的文件名。"""
    bad: list[str] = []
    for path, text in _ORIGINALS.items():
        if path in _CLOBBERED:
            # 这个文件在跑的过程中被别人改过 —— 我们手里的原文是旧的，
            # 写回去就是覆盖别人的改动。跳过并在下面如实说出来。
            continue
        try:
            if _read(path) != text:
                _write(path, text)
            if _read(path) != text:
                bad.append(str(path))
        except OSError:
            bad.append(str(path))
    return bad


atexit.register(restore_all)


def _sigterm(signum, frame):   # noqa: ARG001
    """被 SIGTERM 杀掉时也要还原。

    ⚠ 只拦 SIGTERM：SIGKILL 谁也拦不住（那种只能靠 `_PENDING` 兜底），
      SIGINT 交给 Python 默认处理 —— KeyboardInterrupt 会正常退栈、
      走进 `finally`，用不着这里插手。
    """
    left = restore_all()
    _clear_pending()
    print("\n⚠ 被 SIGTERM 终止 —— 已把源码还原回去"
          + (f"（**未能还原**：{left}）" if left else ""), flush=True)
    raise SystemExit(3)


def run_test(test: Path) -> tuple[bool, list[str]]:
    p = subprocess.run([PY, str(test)], cwd=str(ROOT), capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    reds = [ln.strip() for ln in p.stdout.splitlines() if ln.strip().startswith("✗")]
    return p.returncode == 0, reds


def check_one(m: Mutation) -> tuple[str, str]:
    """返回 (结果, 说明)。结果见下面四处 return。"""
    src = _load(m.path)                      # 原样（可能带 CRLF）
    flat = _to_lf(src)                       # 匹配与替换都在 LF 上做
    if m.old not in flat:
        return "detached", "要替换的片段在源码里找不到 —— 测试与代码已脱节"
    if m.old == m.new:
        return "detached", "突变前后一样，等于没改"
    patched = flat.replace(m.old, m.new, 1)
    if patched == flat:
        return "detached", "替换没有改动内容"
    after: str | None = None
    try:
        # ⚠⚠ 先把"原文"记进待还原清单，**再**动源码。
        #   反过来的顺序（先写、后记）有一个要命的时间窗：进程恰好在这两步
        #   之间被强杀 → 源码被改坏、清单里却没有它 → 下次启动也还原不了，
        #   于是**产品代码永久坏着**。2026-10-21 就这样把
        #   `save_adapted()` 的"同名覆盖"整行弄丢过（表现成 test_adapt_save
        #   红，看着像测试烂了，其实是产品真的会写重复条目）。
        #   记在前面不会造成"白还原一遍"：`_recover_pending()` 是**按内容比对**
        #   的，没真被改过的文件它跳过、不写。
        _save_pending()
        _write(m.path, _in_style(patched, src))
        if _to_lf(_read(m.path)) == flat:
            # 替换"没落盘"是最隐蔽的假反证：看起来跑过了，其实产品代码没变。
            return "detached", "替换没有真正落盘（源码没变）"
        ok, reds = run_test(m.test)
        # ⚠⚠ 跑完之后必须确认"突变还在盘上"。为什么：
        #   两个 mutate 进程同时跑（同一个仓库、两个会话 / 两次 ship），
        #   或者另一个会话正拿着自己的缓冲区保存这个文件时，**对方会把源码
        #   写回它缓存的那一份** —— 于是这一条测试其实跑在**没被破坏的代码**
        #   上，结果被报成「存活」，看上去像"断言没牙"，其实什么都没测到。
        #   这不是设想：2026-10-21 两个会话同时在这个仓库里跑反证，
        #   engine 那条连着两次报存活，单独跑又稳稳抓住。
        after = _to_lf(_read(m.path))
    finally:
        # ⚠⚠ 只在"我们的突变仍然在盘上"时才写回原文。
        #   无条件写回会把**别人刚保存的改动整份覆盖掉**（`src` 是本次进程
        #   第一次读到的内容，早就过期了）—— 反证工具把产品代码改坏一版，
        #   还理直气壮说"已逐字节还原"，这比不还原更糟。
        try:
            if _to_lf(_read(m.path)) == patched:
                _write(m.path, src)
            else:
                # 被别人改过了 —— 别碰它，也别在收尾时再"还原"一次。
                _CLOBBERED.add(m.path)
        except OSError:
            pass
        _clear_pending()
    if after is not None and after != patched:
        return "touched", ("测试期间源码被外部改动（另一个进程/会话在写同一个"
                           "文件），这一条不算数 —— 重跑一次")
    if ok:
        return "survived", "突变后测试仍然全绿 —— 断言没有牙"
    return "caught", " · ".join(reds[:2])[:150]


def main() -> int:
    ap = argparse.ArgumentParser(description="反证（突变）测试")
    ap.add_argument("groups", nargs="*", help="只跑这些组；缺省=全部")
    ap.add_argument("--list", action="store_true", help="只列出清单")
    args = ap.parse_args()

    groups = args.groups or sorted({m.group for m in MUTATIONS})
    todo = [m for m in MUTATIONS if m.group in groups]
    unknown = set(args.groups) - {m.group for m in MUTATIONS}
    if unknown:
        print(f"没有这些组：{sorted(unknown)}（现有：{sorted({m.group for m in MUTATIONS})}）")
        return 2

    if args.list:
        for m in todo:
            print(f"[{m.group}] {m.name}\n      {m.path.relative_to(ROOT)} → {m.test.name}")
        print(f"共 {len(todo)} 条")
        return 0

    try:
        signal.signal(signal.SIGTERM, _sigterm)
    except (ValueError, OSError, AttributeError):
        pass     # 非主线程 / 平台不支持 —— 还有 `_PENDING` 兜底

    # ⚠⚠ 先抢锁，再碰源码。顺序不能反：`_recover_pending()` 会**写源码**，
    #   而另一个反证可能正跑到一半 —— 我去"还原"它正在改的文件，就是把它的
    #   突变成永久改动（这个事故真发生过，见 `_acquire_lock` 的注释）。
    if not _acquire_lock():
        return 4
    atexit.register(_release_lock)

    # ⚠ 先清掉上一次被强杀留下的残留突变，再拿基准。
    #   顺序不能反：`_load()` 第一次读盘就是基准，读到的若是污染内容，
    #   整轮反证就全建在错的基线上（轻则"基线就红"，重则全绿而其实没测）。
    leftovers = _recover_pending()
    if leftovers:
        print("⚠ 上一次没跑完，源码里还留着突变 —— 已还原："
              + "、".join(leftovers))
        print("  （`finally` 只在正常退栈时才跑，被强杀时不跑；"
              "而本工具是拿「当前内容」当基准的，残留会被误当成基线。）")

    print(f"反证 {len(todo)} 条（组：{'/'.join(sorted({m.group for m in todo}))}）")
    print("=" * 70)
    bad: list[tuple[str, str, str]] = []
    base_cache: dict[Path, tuple[bool, list[str]]] = {}
    for m in todo:
        # 先确认改动前的基线是绿的 —— 否则"突变后被抓住"毫无意义。
        if m.test not in base_cache:
            base_cache[m.test] = run_test(m.test)
        base_ok, base_reds = base_cache[m.test]
        if not base_ok:
            print(f"?  [{m.group}] 基线就是红的，跳过：{m.name}")
            bad.append((m.group, m.name, f"基线红：{base_reds[:1]}"))
            continue
        got, why = check_one(m)
        if got == "caught":
            print(f"✓ 被抓住  [{m.group}] {m.name}")
            print(f"      {why}")
        elif got == "touched":
            # ⚠ 和"存活"分开报：存活说的是"断言没牙"（产品问题），
            #   这个说的是"这一条根本没测到"（环境问题）。混在一起报，
            #   下次真出现没牙的断言时，人会以为是并发干扰而放过它。
            print(f"!  被外部改动  [{m.group}] {m.name}")
            print(f"      {why}")
            bad.append((m.group, m.name, why))
        else:
            tag = "✗ 存活  " if got == "survived" else "? 脱节  "
            print(f"{tag}[{m.group}] {m.name}")
            print(f"      {why}")
            bad.append((m.group, m.name, why))

    left = restore_all()
    _clear_pending()
    print("=" * 70)
    print(f"突变 {len(todo)} 条 · 问题 {len(bad)} 条")
    for g, n, w in bad:
        print(f"  ✗ [{g}] {n} —— {w}")
    if left:
        print("⚠ 以下文件没能还原，请手动检查：", left)
        return 3
    # 内容哈希复核：确认源码逐字节回到原样。
    # ⚠ 必须用 `_read`（`newline=""`）—— 用默认读法会把 CRLF 归一成 \n，
    #   跟进来时那份**原始字节**文本比就会**误报不一致**；
    #   反过来更糟：真被改坏了行尾它也看不出来。它就是靠这条复核取信的。
    drift = [str(p.relative_to(ROOT)) for p, t in _ORIGINALS.items()
             if _sha(_read(p)) != _sha(t)]
    if drift:
        print("⚠ 源码与进入前不一致：", drift)
        return 3
    print("源码已逐字节还原 ✓")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
