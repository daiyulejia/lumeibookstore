"""来源库：把「联网发现」找到的站点和书攒起来，越用越大。

为什么要单独存一份
------------------
搜索引擎每次都能重新找一遍，但那意味着**每次搜书都要联网、要解析、
要赌一次**。把找到的结果记下来之后：

  · 下次搜同一本书 → 秒出，不用再走搜索引擎
  · 同一个站第二次抓 → 直接用它上次的容器名，不用重新猜
  · 攒久了能做健康筛选 → 把死站清掉，让本地命中率越来越高

这正是「不断壮大、后续定期筛选」要的东西。

存哪、存什么
------------
`cache/registry.json`::

    {
      "sites": {
        "www.29zw.com": {
          "name": "29中文小说网",
          "toc_hint": "",             # 学到的目录容器名
          "content_hint": "htmlcontent",
          "ok": 12, "fail": 0,        # 成功/失败计数
          "last_ok": 1760000000,
          "first_seen": 1759900000,
          "updated": 1760000000
        }
      },
      "books": {
        "https://www.29zw.com/info_68516/": {
          "title": "药鼎仙途", "author": "寒香寂寞",
          "host": "www.29zw.com",
          "chapters": 4543,
          "ok": 3, "fail": 0,
          "last_ok": 1760000000,
          "last_check": 1760000000
        }
      }
    }

并发
----
搜索池 + 探测池会同时写这个文件，所以：
  · 一把进程内锁保证读改写是原子的
  · 写盘用「临时文件 + os.replace」，避免读到半个 JSON
  · 内存里缓存一份，只有内容真的变了才落盘
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from .logging_setup import log_event

logger = logging.getLogger("novel.registry")

_ROOT = Path(__file__).resolve().parent.parent
# 库文件的落点。`NOVEL_REGISTRY` 可以让测试 / 命令行工具用另一份，
# 免得跑一次测试就把生产库里攒的站点洗掉（真踩过，见 README「来源库」一节）。
_DB = Path(os.environ.get("NOVEL_REGISTRY") or (_ROOT / "cache" / "registry.json"))

_lock = threading.RLock()
_cache: Optional[dict] = None
_dirty = False
_last_save = 0.0

# 被删掉的键。合并写盘时靠它把「删除」这个意图表达出来 ——
# 单纯取并集会把删掉的键又捞回来。
_tomb: dict[str, set[str]] = {"sites": set(), "books": set()}

# 落盘节流：来源库一次联网会写好几次，但每次写盘都是「读改写一个 JSON」。
# 网络请求本身就 100ms 起，所以每秒最多写一次完全不影响写入及时性，
# 又能避免并发核实 6 个站时把同一个文件来回覆盖 6 遍。
SAVE_MIN_INTERVAL = 1.0

# 站点「不健康」的判定门槛：成功过 0 次、失败 ≥ 3 次
UNHEALTHY_FAILS = 3

# 书连续失败几次就摘掉（2026-12-13）。
#
# ⚠ 为什么需要它：`fail >= 3 and fail > ok*2` 这条比值线只服务"从成功过的书"。
#   一本历史上 ok=9 的书后面永久 404 时，要 **19 次**失败才越线 —— 而一次失败
#   只有在"有人搜到它、并且我们去开它的页"时才发生。于是它一天最多记 1~2 笔，
#   十来天里每一轮都稳稳占走候选名额（2026-12-13《遥远的救世主》唯一候选
#   就是一条 404 的聚合页，`ok=9 fail=0`）。
#   判据要问"它怎么回来"（11-17 母题）：连续失败是**当下**的事实，
#   不该被两个月前的成功史稀释；连续成功一次就清零（`note_book(ok=True)`）。
BOOK_FAIL_STREAK_MAX = 3

# 「模板打开的根本不是搜索结果页」—— 连续几次、且从没搜出过东西，就作废这个模板。
#
# ⚠ 这条修的是「可搜源数量是虚的」（2026-10-22 线上实测）。
#   当时 `searchable_sites()` 报 15 个，逐个拿同一个关键词去搜，**7 个一条
#   书链接都抽不出来**，而且是**确定性的**（换成别的关键词、换成它自己站上
#   有的书名，一样 0 条）：
#     · `www.xizids.com` / `www.itiandixs.com`  POST 落回「小说搜索_首页」——
#       参数名不对，站根本没执行搜索
#     · `fanqienovel.com`                       前端渲染的 SPA，HTML 里没有书链接
#     · `www.biquhui.vip`                       把 `?s=` 吞掉、直接回首页
#     · `m.kudushu.org`                         403（拦爬虫）
#     · `www.guazimanhua.com`                   漫画站，本来就不该在这份名单里
#     · `wap.jjwxc.net`                         编码错 → 标题是乱码，全被过滤
#   这和以前「界面说能搜 6 个、实际只问 3 个」是同一类病：**数字不代表能力**。
#   修法：搜索时如实记「抽出几条链接」——
#     · 抽出 0 条      → 这不是搜索页（`search_shape` +1）
#     · 抽出 N 条但全被过滤 → 这才是"站里没这本书"（`search_miss` +1，永不淘汰）
#   连续 `SEARCH_SHAPE_MAX` 次"不是搜索页"且**从来没搜出过东西** → 作废模板、
#   记一次学站失败，让它用修好的学习器重学。重学仍不行就由
#   `SEARCH_LEARN_MAX_TRIES` 自然放弃 —— 有终点，不会每晚白查。
SEARCH_SHAPE_MAX = 3

# 「不按关键词过滤」判中几次就作废模板（2026-11-27）。
#
# 为什么这条不能跟 `search_shape` 合并（线上实测，本地实例 `sites_searchable=10`）：
#   `sk.3qdu.org` / `.com` / `.net` 是同一个站（3Q中文网）的三个 host，
#   各被判中「不认关键词」31 / 47 / 58 次，**却一直占着 10 个可搜源里的 3 个**
#   （30%）。实测它对本轮的三组问法给的是同一页：
#       三体 / 斗破苍穹 / zzqqxxbukCunZaiDeShu → 都是 42 条书链接、
#       标题都是「推荐小说 / 玄幻小说 / 仙侠小说 / 都市小说」
#   也就是说它回的是整站推荐位，跟关键词毫无关系。于是每次搜索白打 3 个请求、
#   白解析 3 页，`raw` 被这堆推荐位灌到 35（`kept` 只有 5），而界面上的
#   「10 个可搜源」实际只有 7 个能用。
#
# 为什么它们死不掉 —— **两个出口被同一次偶然命中一起关上了**：
#   ① 作废条件要求 `search_hit == 0`（"这份模板从来没搜出过东西"）。
#      不认词的站回的是整站最新更新，用户搜的那本书**碰巧在列表里**时
#      `search_hit` 就会 +1。此后无论被判中多少次，模板永久免疫。
#   ② `needs_keyword_control()` 同样要求 `search_hit == 0` → 判中过一次之后
#      连"再问一句控制词"都不做了，所以票数再也涨不上去。
#   命中一次 = 两条出口同时关闭，而那次命中根本不是"模板认词"的证据。
#
# 判中给**两票**才作废（不是一票）：`_ignores_keyword()` 的判定是保守的
# （控制词要抽回真词的 80% 且 ≥8 条），但它终究只是两次抓页的比对；
# 留一票的余量，宁可让一个真坏的模板多白打一轮，也别把好源错杀。
KWBLIND_MAX = 2

# 「连续 N 次」的观测去重窗口（秒）：同一个站在这么短的时间内重复失败，
# 只算**一次**观察。
#
# 为什么必须有（2026-10-31 线上）：用户连点搜索 → 8 秒内 16 个相同请求同时
# 扇出 → 每个站被同一关键词打十几次 → 回限速页 → 每次各记一票 →
# **一次观察就凑满 3 票** → 4 个站的模板当场作废，可搜源 23→19。
# 这类"我们自己打太快"的失败不该算在模板头上（和 `_looks_like_busy_page`、
# `_looks_like_empty_result` 是同一族判据，只是这一条按**时间**去重而不是按页面）。
# 取 3 分钟：足够盖住一次风暴/一次连点/一次批量探针，
# 又短到"真坏的模板在下一次搜索里照样能凑满票"。
SHAPE_BURST_WINDOW = 180

# 「学会 → 被判死」这个循环跑几轮之后就该停（2026-11-06 复盘）。
#
# 上面那段写着「重学仍不行就由 `SEARCH_LEARN_MAX_TRIES` 自然放弃 ——
# 有终点，不会每晚白查」。**这句话是假的**，线上连着 6 天打脸：
#   · 固定的 5 个站（`m.kudushu.org` / `www.jcxs.cc` / `www.xizids.com` /
#     `www.xuanhuanbiquge.com` / `www.itiandixs.com`）每天走一遍同一个圈：
#       03:19 学会模板 → 22:37~22:51 被 3 次「不是搜索页」作废 → 次日 03:19 再学会
#   · 10-31 / 11-01 / 11-02 / 11-04(两次) / 11-05 的作废清单里，这 5 个一字不差。
#   终点之所以到不了：`save_search_tpl()` 会 `search_fail = 0`（「学会了，
#   失败账清零」），而 `should_try_learn()` 用的**正是**这个计数当放弃门槛 ——
#   于是它永远停在 0/1，门槛是 3，永远够不到。日志也跟着撒谎：每次作废都写
#   「已失败 1 次」，看着像头一回。
#
# 病根是把两本账记成了一个：
#   · `search_hit` / `search_shape` —— 「**这一份模板**行不行」。换模板＝换假设，
#     证据该重采（对，这条设计没错）。
#   · `tpl_dead` —— 「**这个站的搜索页**对我们到底有没有用」。它跨模板累计，
#     `save_search_tpl()` **不许**清它。放弃门槛必须记在这本账上。
#
# 判定代价不对称：误停 7 天 → 少一个本来也搜不出东西的源（它 `search_hit`
# 恒为 0，从没交过一条真结果）；不停 → 每晚白跑一遍学站 + 可搜源数每天
# 撒谎一次（30→26→30 是账面假象，不是真资产）。
TPL_DEAD_MAX = 2
# 判死这么多次之后，隔多久再给它一次机会（秒）。
# 7 天：真改回静态搜索页的站，一周内必然被看见；而每晚重学一次是
# 「0 收益 + 占学站预算 + 让『综合 N 站』这个数字虚高」。
TPL_DEAD_COOLDOWN = 7 * 86400

# 失败原因分类 —— 传给 `note_site(..., why=...)`。
# 为什么必须分类：`fail` 是个混装桶，"站点真的连不上"和"我们 URL 猜错了"
# 都只让它 +1。于是 is_healthy 的比值判据会把猜错路径算成"这个站不行"，
# 好站被慢慢判死；而真挂掉的站如果历史成功多，比值也压不下去。
# 分类之后「定期排查坏源」才能只盯 FAIL_DOWN 那一类（见 FAIL_WHY_* 命名）。
FAIL_DOWN = "down"      # 网络层失败：连不上/5xx —— 站点可能真的挂了
FAIL_EMPTY = "empty"    # 打开了但没内容：模板能开、搜不出（多半改版了）
FAIL_SHAPE = "shape"    # 打开了但不是章节目录：URL 猜错 / 页面形态不符
FAIL_VIDEO = "video"    # 判为影视站（剧集列表冒充章节目录）—— 主动否决，非故障
FAIL_GATED = "gated"    # 正文要登录 / 靠 JS 渲染，只拿到一屏控件 —— 不是挂了
# 「我们给的时间不够」—— 和「站点挂了」必须分开（2026-10-22 补）。
#   扇出时单站只给 3.5 秒（`SEARCH_SITE_TIMEOUT`），慢站必然超时；
#   而超时原先一律记成 FAIL_DOWN「网络层失败」，`is_healthy` 的
#   `down >= 3 and down > ok*2` 就把它往死里推。
#   线上实测 `350.ooo`：ok=35 / fail_down=**70** —— 刚好卡在 `70 > 70` 不成立
#   的临界点上，**再超时一次就判死**，然后悄悄从可搜源里消失。
#   而它其实只是慢：同一轮里它照样能返回结果。所以超时单独一类，不算站故障。
FAIL_SLOW = "slow"      # 超时（我们给的时间太短）—— 不是站点故障
FAIL_WHY_ALL = (FAIL_DOWN, FAIL_EMPTY, FAIL_SHAPE, FAIL_VIDEO, FAIL_GATED,
                FAIL_SLOW)

# 哪些原因**不该**算作「这个站挂了」。
# is_healthy 目前仍是旧的"总 fail"判据（纯增量改动，先不动线上行为），
# 但「定期排查坏源」要按这份名单算：只有 DOWN 才说明站点真出问题了，
# 其余几类都在说"这次抓法不对 / 我们给的时间不够"，站点本身可能是好的。
FAIL_WHY_SITE_FAULT = (FAIL_DOWN,)

# ---------------------------------------------------------------------------
# 「这个站现在还能不能参加站内搜索」—— 只看最近的证据，不看终身比值
# ---------------------------------------------------------------------------
# 为什么必须单独一本账（2026-12-08 本机实测，这是拖了三周的老债）：
#
#   `is_healthy()` 对**可搜源**用的是终身比值 `fail_down > ok*2`。于是
#   「历史上很成功、从某天起再也搜不出来」的站永远判不死 —— 成功次数越多，
#   越有本钱一直失败。当天实测的可搜源 8 个里 **3 个**是这样的：
#       www.384g.com     搜索页 HTTP **403**（3.62 / 1.13 / 0.51s，三次全 403）
#                        ok=1515 fail_down=804 → 比值判据永远不成立
#       www.xkushu.org   搜索页 **连不上**（超时 10s × 3）
#                        ok=595  fail=233   → 同上
#       www.aykanshu.com 能打开但 **8.0~10.3s**，远超单站上限 3.5s
#                        → 每轮都被 5.0s 预算扔下（候选一条也留不下）
#
#   代价不是"多打一个请求"，是**每次搜索先等满 5 秒**：当天 17 次真实搜索里
#   **15 次**写了「自有来源搜索超预算，没答完的是 www.384g.com…」，而这三个站
#   一条候选都没交回来。同一个站被点名 9 次、一次处置都没有 —— 这正是
#   12-04「判据报得出、但不处置」和 11-27「写 58 次全仓零读取」的同一个病，
#   只是换了一本账。
#
# 判据口径（为什么这样选）：
#   · **只数「站内搜索」这一件事**，不碰 `is_healthy`：384g 的书页也许还能开，
#     把它从「健康站」降级会影响联网核实的落点（那是召回），代价不对等。
#     这里只回答"还值不值得在每一轮搜索里排它"。
#   · 不数 `FAIL_EMPTY`（站里没这本书，是正常业务结果）也不数我们自己的
#     限流冷却（`site_fault_why() is None` 那条路根本不记账）。
#   · **同一场风暴只算一次**（11-28 的教训：观测去重窗口的锚点必须是第一枪，
#     不能是最近一枪，否则间隔短的连续失败永远凑不满票）。
SEARCH_BAD_MAX = 4        # 攒够几次「隔得开的」失败就停用
SEARCH_BAD_GAP = 300      # 两次观察至少隔这么久（秒），否则按同一场风暴合并


def search_bad_count(site: dict) -> int:
    """站内搜索「最近连续失败」攒了几次（每次至少隔 `SEARCH_BAD_GAP`）。"""
    return int((site or {}).get("search_bad") or 0)


def search_parked(site: dict) -> bool:
    """这个站的站内搜索眼下是不是**停用**了（留了复活通道，不是永封）。"""
    return search_bad_count(site) >= SEARCH_BAD_MAX


def note_search_bad(host: str, *, why: str = "") -> int:
    """记一次「这个站答不出站内搜索」—— 返回累计次数。

    调用点只有两个，都在 `sources/registry_source.py`：
      · 抓取直接失败（403 / 连不上 / 超时）；
      · 到预算还没答完（被 `search()` 扔下的那几个站，日志里点名过）。

    停用之后靠**试用通道**回来（`probation_sites()`）：每 6 小时单独试一次，
    一次成功就 `search_bad=0`。所以这不是终身判决 —— 与 `is_healthy` 那条
    「只进不出」的判据正相反，它的出口写在同一个文件里。
    """
    host = (host or "").strip().lower()
    if not host:
        return 0
    with _lock:
        db = _load()
        cur = db["sites"].setdefault(host, {})
        now = _now()
        at = int(cur.get("search_bad_at") or 0)
        # 窗口内重复 → 合并，但**锚点不动**（否则一场风暴永远结束不了）。
        if at and now - at <= SEARCH_BAD_GAP:
            return search_bad_count(cur)
        n = search_bad_count(cur) + 1
        cur["search_bad"] = n
        cur["search_bad_at"] = now
        if why:
            cur["search_bad_why"] = why[:60]
        cur["updated"] = now
        global _dirty
        _dirty = True
        _maybe_save()
        if n == SEARCH_BAD_MAX:
            # 停用是一次**全局状态变更**，必须点名（11-17 的教训：跨线静默，
            # 事后只能 diff 库文件才看得出来，而复盘要的是"谁、什么时候、为什么"）。
            try:
                log_event(logger, "search.park", 域=host,
                          名=cur.get("name") or host,
                          原因=why or "-", 次数=n,
                          说明="站内搜索停用，改走试用通道（每 6 小时一次）")
            except Exception:  # noqa: BLE001
                pass
        return n


# ---------------------------------------------------------------------------
# 「整站只搜不可读」退池（2026-12-24）
# ---------------------------------------------------------------------------
# 为什么需要（不在 0 条名单里，在每一本的可读上）：
#   `search_bad` 只数「站内搜索答不出」；另有一类站**搜得出来、目录也开
#   得出来，但每一本正文都拿不到**。现场（2026-12-24《繁花》@本地 8123）：
#   `verify.ok 源=registry 章=6` → `正文=验1/真0/假1(www.tadu.com:目录能
#   打开，但正文抓不到)` → `候选=1 可读=0`。塔读章节页是登录墙；它在
#   `is_searchable` 里只看「有模板 + 健康」，而「目录给得出来」让它的
#   `ok` 一直涨 → 永远留在可搜池：每轮搜索都命中、占掉核实/抽样名额，
#   还把「候选=1」撑成看起来"找到了"。用户读不到一个字。
#
# 判据口径（为什么这样定）：
#   · **按站累计、按书去重**：同一本书反复判假只算 1 本（不是按请求数）；
#   · 只在 `sample_ok is False`（抽样真的下了结论）时记 —— 超时、被拦、
#     无结论是「我们没打开」，不是「站不给正文」（2026-12-18 三态教训）；
#   · 连续 3 本**不同的书**都判假 → 退池 7 天，到期自动回池（不是永久拉黑）；
#   · 中途任何一本抽到可读（`note_sample_readable`）→ 连续计数立刻清零。
SITE_UNREAD_MAX = 3
SITE_UNREAD_COOLDOWN = 7 * 86400
SITE_UNREAD_WINDOW = 7 * 86400
# 窗口内最多记多少个「判过假的 URL」。7 天里一个可搜源通常只会被翻到几十本；
# 上限只是防止内存/盘上字段无限长（超限仍按最近 N 本判，不会清空计数）。
SITE_UNREAD_KEEP = 50


def _unread_recent(cur: dict, now: int) -> list[list]:
    """7 天窗口内判过假的**不同书 URL**（[[url, at], ...]，按首次判假先后）。

    为什么不只看 `unread_url` 这一个值（2026-12-25）：
      昨天的判据写的是「同一个 URL 只算 1 本”，却只拿新 URL 跟**最后一本**
      比。搜索是交错的：A 判假 → B 判假 → 再搜到 A，第三次与最后一本 B
      不等，于是 A 被当成第 3 本不同的书 → 只有 2 本书的站也被退池。
      契约是「3 本不同的书」，去重就必须记住窗口里**全部**见过的 URL。
    旧库只有单值 `unread_url`：读进来当窗口内的第 1 本，下次写回新账时
    自然迁移成列表，不用专门跑迁移脚本。
    """
    rec: list[list] = []
    raw = cur.get("unread_urls")
    if isinstance(raw, list):
        for it in raw:
            if isinstance(it, (list, tuple)) and len(it) == 2:
                u = str(it[0] or "")
                try:
                    t = int(it[1] or 0)
                except (TypeError, ValueError):
                    t = 0
                if u and now - t <= SITE_UNREAD_WINDOW:
                    rec.append([u, t])
    old = str(cur.get("unread_url") or "")
    try:
        old_at = int(cur.get("unread_at") or 0)
    except (TypeError, ValueError):
        old_at = 0
    if (old and now - old_at <= SITE_UNREAD_WINDOW
            and all(u != old for u, _ in rec)):
        rec.append([old, old_at])
    return rec[-SITE_UNREAD_KEEP:]


def site_content_gated(site: dict, now: Optional[int] = None) -> bool:
    """这个站是不是因为「整站只搜不可读」被退池了（到期自动恢复）。"""
    if not site:
        return False
    at = int(site.get("content_gated_at") or 0)
    if at <= 0:
        return False
    if now is None:
        now = _now()
    return now - at < SITE_UNREAD_COOLDOWN


def unread_streak(site: dict, now: Optional[int] = None) -> int:
    """连续几本（去重后）判「正文读不了」；超过窗口自动从 0 起算。"""
    if not site:
        return 0
    if now is None:
        now = _now()
    at = int(site.get("unread_at") or 0)
    if at and now - at > SITE_UNREAD_WINDOW:
        return 0
    return int(site.get("unread_streak") or 0)


def note_sample_readable(host: str) -> None:
    """这个站有一本书正文真的抽到了 → 连续计数清零（已退池的也恢复）。"""
    host = (host or "").strip().lower()
    if not host:
        return
    with _lock:
        db = _load()
        cur = db["sites"].get(host)
        if not cur:
            return
        was_gated = site_content_gated(cur)
        was_n = int(cur.get("unread_streak") or 0)
        if not was_gated and not was_n:
            return
        cur["unread_streak"] = 0
        cur["unread_at"] = 0
        cur["unread_url"] = ""
        cur["unread_urls"] = []
        cur["content_gated_at"] = 0
        cur["updated"] = _now()
        global _dirty
        _dirty = True
        _maybe_save()
        if was_gated:
            try:
                log_event(logger, "site.ungated", 域=host,
                          名=cur.get("name") or host,
                          说明="正文抽样又抽到可读，恢复可搜")
            except Exception:  # noqa: BLE001
                pass


def note_sample_unreadable(host: str, url: str, *, why: str = "") -> int:
    """记一本「这站搜出来了、目录开了、正文读不了」—— 返回连续本数。"""
    host = (host or "").strip().lower()
    url = (url or "").strip()
    if not host or not url:
        return 0
    with _lock:
        db = _load()
        cur = db["sites"].setdefault(host, {})
        now = _now()
        was_gated = site_content_gated(cur, now)
        # 同一本书反复判假只算 1 本，且必须看窗口里**所有**判过假的 URL ——
        # 只跟最后一本比的话，A/B/A 交错会被当成 3 本不同书（见 _unread_recent）。
        recent = _unread_recent(cur, now)
        if any(u == url[:200] for u, _ in recent):
            return unread_streak(cur, now)
        recent.append([url[:200], now])
        recent = recent[-SITE_UNREAD_KEEP:]
        n = len(recent)
        cur["unread_streak"] = n
        cur["unread_at"] = now
        cur["unread_url"] = url[:200]
        cur["unread_urls"] = recent
        if why:
            cur["unread_why"] = why[:60]
        cur["updated"] = now
        global _dirty
        _dirty = True
        _maybe_save()
        if n >= SITE_UNREAD_MAX and not was_gated:
            cur["content_gated_at"] = now
            cur["unread_streak"] = 0
            cur["unread_url"] = ""
            cur["unread_urls"] = []
            try:
                log_event(logger, "site.gated", 域=host,
                          名=cur.get("name") or host,
                          连续=n, 原因=why or "-",
                          冷却=f"{SITE_UNREAD_COOLDOWN // 86400}天",
                          说明="整站只搜不可读（目录能开、正文抽不到）→ 退出可搜池，到期自动回池")
            except Exception:  # noqa: BLE001
                pass
        return n


# 写盘前的「缩水护栏」：盘上至少这么多条、且新内容不到原来一半时，先留一份备份。
SHRINK_GUARD_MIN = 5
SHRINK_GUARD_RATIO = 0.5

# 影视站的路径特征（和 webfetch._VIDEO_PATH_RE 同一套词表）。
# 为什么来源库这里也要判：库里的站点是**踩着历史成功记录**走缓存命中的，
# 根本不会再走一遍 `analyze()` —— 所以 webfetch 里新加的否决拦不到**已经
# 学坏了的**条目。实测：`hbsjob.cn`（首播网）ok=4 蹲在库里，搜「余华 活着」
# 时直接命中缓存，把一部韩国丧尸片的剧集列表当成《活着》的章节目录端出来。
# 所以读数时要顺手清一遍 —— 这叫「自愈」，不然脏数据永远洗不掉。
_VIDEO_PATH_RE = re.compile(
    r"/(?:vod(?:detail|play|type|show|search|list)?|show|play|detail|"
    r"movie|film|dianshiju|dongman|zongyi|variety)(?:/|$|\?|\.html)",
    re.I,
)


def _is_video_site(host: str, site: dict) -> bool:
    """这个站点条目是不是影视站（该被剔除）。"""
    tpl = str(site.get("toc_tpl") or "")
    if tpl and _VIDEO_PATH_RE.search("/" + tpl.lstrip("/")):
        return True
    name = str(site.get("name") or "")
    # 站名判据要**同时**有影视特征词和「章节数偏多且不像章」才成立，
    # 但站名能骗人的地方多（轻小说站自称「动漫」），所以这里只认最硬的
    # 「影视/电影/影院/剧场/追剧」——不含「动漫」（动漫是合法小说分类）。
    if re.search(r"影视|电影|影院|剧场|追剧|播放器", name):
        return True
    return False


def _is_video_book(url: str) -> bool:
    """这本书的地址是不是影视站的详情页。"""
    try:
        p = urlparse(url).path or ""
    except Exception:  # noqa: BLE001
        p = url or ""
    return bool(_VIDEO_PATH_RE.search(p))


# ---------------------------------------------------------------------------
# 非小说站（教程/词典/博客/商城/文档站…）
# ---------------------------------------------------------------------------
# 为什么也要在来源库里判 —— 和影视站同一个道理，而且更隐蔽：
#   这些站**不是坏站**，它们健康得很（菜鸟教程 ok=35、MDN ok=13），
#   所以 `is_healthy` 永远放行；它们的页面也确实有"正文"，于是
#   `analyze()` 会给它们学一个 `content_hint`，看起来完全正常。
#   但用户搜的是小说，这些站永远不可能给出小说 —— 它们只会：
#     · 占着搜索结果的位子（把真小说站挤下去）
#     · 拖慢探测（每个候选都要真打一次）
#   实测：178 个站里有 22 个是这类（12%），包括菜鸟教程、爱词霸、MDN、
#   博客园、小红书、森海塞尔商城…全是「搜索引擎顺手给的通用结果」。
#
# 判据只用**站名里的强特征词**：宁可漏判也不能误杀 ——
#   小说站起名很花（"XX书屋"、"XX阅读"、"XX阁"），任何"像不像小说站"
#   的正面判据都会误杀；反过来，"教程/词典/商城"这类词几乎没有小说站会用。
_OFFTOPIC_NAME_RE = re.compile(
    r"教程|词典|辞典|翻译|文档|百科|问答|社区|论坛|博客|Blog|Docs|"
    r"商城|购物|旗舰店|官方网站|招聘|课程|教育|培训|"
    r"软件|源码|下载站|图库|素材|安全资讯|"
    # ⚠ 2026-10-22 线上实测补的一类：**漫画 / 音乐 / 影视**站。
    #   它们和教程站一样"合法混进来"—— 健康、有正文、分析得出一堆字段，
    #   但用户搜的是小说，它们永远给不出。实测被这类放过的：
    #   guazimanhua（漫画）、doubaomanhua、manhuazhan、5nd.com、kugou（音乐）。
    #   拿线上 178 站全量预演过：这批词**零误杀**（真小说站名一个都不命中）。
    #
    # ⚠⚠ **"动漫"绝对不能进这张表。** 「XX动漫」是轻小说站常见的自称
    #   （哔哩轻小说、轻之文库那一类），加进去等于把真小说站清掉 ——
    #   tools/test_offtopic.py 第 3 节专门守着这条。
    r"漫画|漫畫|音乐|音樂|影视|电影|剧集|视频|壁纸|写真|"
    r"Wiki|GitHub|Stack|MDN",
    re.I,
)
# 少数"通用大站"没有明显中文特征词，但显然不是小说站，单独列白名单拦掉。
_OFFTOPIC_HOST_RE = re.compile(
    r"^(?:github\.com|developer\.mozilla\.org|stackoverflow\.com|"
    r"zhihu\.com|baidu\.com|youtube\.com|wikipedia\.org|"
    r"bilibili\.com|csdn\.net|juejin\.cn|cnblogs\.com)$",
    re.I,
)
# 主机名里就能看出用途的（工具站 / 文档站 / SaaS）。
# 为什么用 host 而不是 name：这些站的 name 往往是空的（爬不到 og:site_name），
# 只剩 host 可判 —— 实测 svgtool.cn / svgview.com / kancloud.cn 都是这样。
_OFFTOPIC_HOST_SUB_RE = re.compile(
    r"(?:^|\.)(?:svgtool|svgview|svg-gen|kancloud|motionsites|"
    r"seowebchecker|scriptcat|runoob|iciba)\.|"
    r"^cloud\.tencent\.com$|^docs\.|^wiki\.",
    re.I,
)


def _is_offtopic_site(host: str, site: dict) -> bool:
    """这个站点条目是不是「非小说站」（该被剔除）。"""
    h = (host or "").strip().lower()
    if _OFFTOPIC_HOST_RE.match(h) or _OFFTOPIC_HOST_SUB_RE.search(h):
        return True
    return bool(_OFFTOPIC_NAME_RE.search(str(site.get("name") or "")))



def _scrub(db: dict) -> int:
    """把库里识别为影视站 / 非小说站的条目判死（自愈）。返回清理条数。

    **不移除条目**，只把 `ok` 归零、打上 `fail` 计数和原因 ——
    这样：
      · `is_healthy()` 会否掉它，不再被当候选（达到目的）
      · 记录还在，排查时能看到"这个站曾经被学过、后被判定为影视站"
      · 万一判错了（比如某个小说站的路径恰好含 /show/），
        后续真实访问成功会重新累加 `ok`，能自己爬回来
    """
    n = 0
    for host, site in list((db.get("sites") or {}).items()):
        if not isinstance(site, dict):
            continue
        if site.get("video_blocked"):
            continue
        if _is_video_site(host, site):
            site["ok"] = 0
            site["fail"] = max(int(site.get("fail") or 0), UNHEALTHY_FAILS)
            site["video_blocked"] = 1
            site["blocked_why"] = "影视站（路径/站名特征）"
            n += 1
            continue
        # 非小说站（教程/词典/博客/商城/文档站…）。
        # 用独立的 `offtopic_blocked` 旗标而不是复用 video_blocked ——
        # 两者原因不同，排查时要能分辨；`is_healthy()` 只看 ok/fail，
        # 所以两种旗标都能达成效力，旗标只影响可读性。
        if site.get("offtopic_blocked"):
            continue
        if _is_offtopic_site(host, site):
            site["ok"] = 0
            site["fail"] = max(int(site.get("fail") or 0), UNHEALTHY_FAILS)
            site["offtopic_blocked"] = 1
            site["blocked_why"] = "非小说站（教程/词典/博客/商城等特征）"
            n += 1
    for url, b in list((db.get("books") or {}).items()):
        if not isinstance(b, dict):
            continue
        if b.get("video_blocked"):
            continue
        if _is_video_book(url):
            b["ok"] = 0
            b["fail"] = max(int(b.get("fail") or 0), UNHEALTHY_FAILS)
            b["video_blocked"] = 1
            b["blocked_why"] = "影视站（路径特征）"
            n += 1
    return n


def _scrub_kwless(db: dict) -> int:
    """清掉「带不了关键词」的搜索模板（自愈）。返回清理条数。

    为什么必须清（2026-10-21 线上实测）：
      14 个「可搜源」里有 6 个的模板是 `/search.php` `/search` `/search.html`
      这类**不带 `{kw}` 占位**的裸路径。`build_url()` 只做 `{kw}` 替换，
      没有占位就等于关键词没发出去 —— 打开的是站点的搜索页/首页，
      那一页本来就有一堆书，于是验证时"链接数够多"判真、控制实验也判不了假
      （换任何词打开的都是同一页，只是动态链接略有不同）。

      它们每次搜索都白占预算（14 站 / 6 并发 / 单站 8s 超时 / 总预算 7s，
      结构上必然超时），把真能搜的站挤到收手之后 —— 这是「热门书也搜不到」
      的一大半原因。

    清掉之后**站不会丢**：它只是回到「还没学会搜索」的状态，
    下一轮学站会重新爆破（线上 384g 的正确模板是 `POST /search.php`，
    旧的那份是 GET 裸路径）。所以顺便把失败账也清零，别让旧账挡住重学。

    ⚠ 必须写 `""` 而不是 `pop`：落盘走 `_merge()` 逐键覆盖，
      内存里没有的键会从盘上**复活**（这个坑踩过一次，见 clear_search_tpl）。
    """
    from .sitelearn import tpl_carries_kw

    n = 0
    for host, site in list((db.get("sites") or {}).items()):
        if not isinstance(site, dict):
            continue
        tpl = (site.get("search_tpl") or "").strip()
        if not tpl:
            continue
        if tpl_carries_kw(tpl, method=(site.get("search_method") or "get"),
                          body=site.get("search_body")):
            continue
        site["search_tpl"] = ""
        site["search_enc"] = ""
        site["search_body"] = {}
        site["search_method"] = ""
        site["search_ver"] = 0
        site["search_fail"] = 0        # 旧模板的失败不该挡住重学
        site["search_fail_ver"] = 0
        # ⚠ 必须把 `updated` 推到**比原来更新**：`_merge()` 合并同名条目时
        #   按 updated 比新旧，不同步这个时间戳，盘上那份（模板还在）会赢，
        #   于是这次清理在落盘时被静默丢弃 —— 下次启动模板又回来了。
        #   也不能只写 `_now()`：盘上那份可能刚被别的进程（命令行工具）更新过，
        #   时间戳比"现在"还新，同秒比较也会让它赢。所以取两者较大值 +1。
        # ⚠ `updated` 推到比原来更新是**防御性**写法：`_merge()` 合并同名条目
        #   时按 updated 比新旧，不推就可能让盘上那份（模板还在）赢。
        #   诚实说明：实测这条**单独破坏不会出事** —— 因为 `_read_disk()` 里
        #   同样跑 `_scrub_and_log()`，落盘前盘上那份已经被清过一遍了。
        #   两处互为兜底，所以这里也不配一条单独的突变（它测不出来），
        #   行为判据在 tools/test_registry.py「清理结果真落了盘」。
        #   取两者较大值 +1 而不是只写 `_now()`：盘上那份可能刚被别的进程
        #   （命令行工具）更新过，时间戳比"现在"还新。
        site["updated"] = max(_now(), int(site.get("updated") or 0) + 1)
        logger.info("清掉带不了关键词的搜索模板（站回到重学队列）：%s %s", host, tpl)
        n += 1
    return n


def _scrub_stale_why(db: dict) -> int:
    """清掉「模板还在、旧模板的死因还挂着」的结论，返回清了几条。

    为什么写入口修了还不够（2026-10-22 复盘）：
      `search_fail_why` 说的是「**那一个**模板为什么被撤」，重学成功后它就该失效
      （写入口 `save_search_tpl()` 现在会清）。但**历史数据清不掉**，而且这类站
      永远不会再走一遍重学 —— `save_search_tpl()` 见到已有模板直接 return False，
      `should_try_learn()` 也不会挑它们。于是旧结论会**永久**挂在新模板上，
      `/api/registry` 长期同时说「能搜」和「假搜索」。
      线上实测：16 个可搜源里 8 个是这个形状。复盘照着这句"证据"去查
      「8 个假站为什么还在扇出」，白花半小时，最后证明 16 个站的模板
      **全部真的带 `{kw}`**（其中 5 个走 POST body，URL 上本来就看不到）——
      库是好的，是这一行在撒谎。

    判据为什么安全（「模板非空」与「记过死因」在写入侧互斥）：
      · `note_search_result()` 记「模板打开的不是搜索页」时，**同一块代码**
        把 `search_tpl` 写成空串；
      · `clear_search_tpl()` 记「复核判假」时也是先清模板再记；
      · `note_search_fail()`（学不出接口）只对**没有模板**的站调用
        （`should_try_learn()` 会把有模板的站跳过）。
    所以「模板在 + why 在」只可能是被撤掉的那条旧模板留下的。
    """
    n = 0
    for site in (db.get("sites") or {}).values():
        if not isinstance(site, dict):
            continue
        if not (site.get("search_tpl") or "").strip():
            continue
        if not (site.get("search_fail_why") or "").strip():
            continue
        # ⚠ 写 `""` 不 `pop`：落盘 `_merge()` 逐键覆盖，内存里没的键会从盘上复活
        #   （和 `note_book(note=)` 那条三态教训同一个坑）。
        site["search_fail_why"] = ""
        n += 1
    return n


def _scrub_and_log(db: dict) -> None:
    """跑自愈并**留一条日志**（原先是静默的）。

    为什么要留痕：自愈会在**读库时**悄悄把条目判死（ok 归零）。
    静默的话，用户看到"这个站怎么突然不出现了"，翻日志却什么都找不到 ——
    正是需求里说的"方便线上拉日志定位问题"要解决的问题。
    另外记录**分类数量**（影视站 vs 非小说站），
    这样线上能一眼看出"库里垃圾是哪种更多"。

    异常仍然吞掉（不能因为自愈失败就整个读库失败），但降级为 warning 留痕。
    """
    try:
        n_why = _scrub_stale_why(db)
        n_kw = _scrub_kwless(db)
        n = _scrub(db)
    except Exception as e:  # noqa: BLE001
        try:
            from .logging_setup import get_logger
            get_logger("novel.registry").warning("来源库自愈失败（已忽略）：%s", e)
        except Exception:  # noqa: BLE001
            pass
        return
    if n or n_kw or n_why:
        # 清模板是**写操作**（`_scrub` 原来只改内存、靠后续写入顺带落盘，
        # 但清模板不会伴随任何写入，不主动置脏就等于重启后又回来）。
        #
        # ⚠ 这里**不能**直接 `_maybe_save()`：本函数是在 `_load()` 里被调的，
        #   那时 `_cache` 还没赋值，`_save()` 的 `_merge(disk, _cache or _empty())`
        #   会拿空库去合并 —— 写回去等于什么都没改（清模板白清）。
        #   置脏就够了：下一次真实写入或进程退出时的 `flush()` 会带上。
        global _dirty
        _dirty = True
    if not n:
        if n_kw or n_why:
            try:
                from .logging_setup import get_logger, log_event
                log_event(get_logger("novel.registry"), "registry.scrub",
                          新判死=0, 影视站=0, 非小说站=0, 空模板=n_kw,
                          陈旧死因=n_why)
            except Exception:  # noqa: BLE001
                pass
        return
    try:
        from .logging_setup import get_logger, log_event
        blocked = (db.get("sites") or {}).values()
        video = sum(1 for s in blocked if isinstance(s, dict) and s.get("video_blocked"))
        off = sum(1 for s in blocked if isinstance(s, dict) and s.get("offtopic_blocked"))
        log_event(get_logger("novel.registry"), "registry.scrub",
                  新判死=n, 影视站=video, 非小说站=off, 空模板=n_kw,
                  陈旧死因=n_why)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 读 / 写
# ---------------------------------------------------------------------------
def _empty() -> dict:
    return {"sites": {}, "books": {}, "dead": {}}


def _load() -> dict:
    global _cache
    if _cache is not None:
        return _cache
    try:
        raw = json.loads(_DB.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
    except Exception:  # noqa: BLE001
        raw = {}
    raw.setdefault("sites", {})
    raw.setdefault("books", {})
    raw.setdefault("dead", {})
    if not isinstance(raw["sites"], dict):
        raw["sites"] = {}
    if not isinstance(raw["books"], dict):
        raw["books"] = {}
    if not isinstance(raw["dead"], dict):
        raw["dead"] = {}
    # 自愈：把影视站 / 非小说站条目判死，见 _scrub 注释
    _scrub_and_log(raw)
    _cache = raw
    return _cache


def _read_disk() -> dict:
    """直接读盘，不走内存缓存。"""
    try:
        raw = json.loads(_DB.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _empty()
    except Exception:  # noqa: BLE001
        return _empty()
    raw.setdefault("sites", {})
    raw.setdefault("books", {})
    raw.setdefault("dead", {})
    if not isinstance(raw["sites"], dict):
        raw["sites"] = {}
    if not isinstance(raw["books"], dict):
        raw["books"] = {}
    if not isinstance(raw["dead"], dict):
        raw["dead"] = {}
    # 自愈：把影视站 / 非小说站条目判死，见 _scrub 注释
    _scrub_and_log(raw)
    return raw


def _merge(disk: dict, mine: dict) -> dict:
    """把内存里这份和磁盘上那份合并。

    为什么不能直接覆盖：来源库是**进程内缓存 + 退出时落盘**的。
    如果有第二个进程也动过这个文件（命令行工具、另一个服务实例），
    直接覆盖就会把它写进去的东西整片抹掉 —— 实测踩过，
    一个只读过空库的进程退出时，能把攒了几十站的库清成空文件。

    合并规则：键取并集；同一个键两份都有时，比 `updated`（站点）/
    `last_check`（书）谁新用谁。

    **删除要单独记**（`_tomb`）：并集天然会把删掉的键又捞回来，
    所以被删的键进墓碑，合并时从两边都剔除。
    """
    out = _empty()
    for bucket, stamp in (("sites", "updated"), ("books", "last_check")):
        merged: dict = dict(disk.get(bucket) or {})
        for k, v in (mine.get(bucket) or {}).items():
            old = merged.get(k)
            if old is None:
                merged[k] = v
                continue
            if int(v.get(stamp, 0) or 0) >= int(old.get(stamp, 0) or 0):
                # 新的一份未必带着旧的一份学到的东西，补齐了再放
                keep = dict(old)
                keep.update(v)
                for f in ("first_seen",):
                    if f in old and f not in v:
                        keep[f] = old[f]
                merged[k] = keep
        for k in _tomb[bucket]:
            merged.pop(k, None)
        out[bucket] = merged
    # 判死台账（第三桶）：**不做墓碑**，取「次数多、时间新」的那份。
    # 为什么它单独一个桶：站被删掉之后它必须还在（见 `note_tpl_dead`）。
    dead: dict = dict(disk.get("dead") or {})
    for k, v in (mine.get("dead") or {}).items():
        old = dead.get(k)
        if not isinstance(old, dict):
            dead[k] = v
            continue
        new_n = int((v or {}).get("n") or 0)
        old_n = int(old.get("n") or 0)
        if (new_n > old_n or (new_n == old_n
                              and int((v or {}).get("at") or 0) >= int(old.get("at") or 0))):
            keep_dead = dict(old)
            keep_dead.update(v or {})
            dead[k] = keep_dead
    out["dead"] = dead
    return out


def _count(db: dict) -> int:
    return len(db.get("sites") or {}) + len(db.get("books") or {})


def _backup_if_shrunk(disk: dict, merged: dict) -> None:
    """写盘前的护栏：这次要写的内容比盘上那份缩水一大半，就先留一份备份。

    正常清理是**逐条**删的（清失效站），不会一下砍掉一半以上；
    真的出现这种量级的缩水，多半是事故 —— 比如某个只读过空库的进程退出时
    把整份快照覆盖回去（实测踩过）。一份 `registry.bak.json` 成本极低，
    但能把「不可逆的丢失」变成「可逆的」。

    注意判据里**不看墓碑**：用户主动点「清空」时墓碑是满的，
    那种情况同样值得留一份底。
    """
    before, after = _count(disk), _count(merged)
    if before < SHRINK_GUARD_MIN or after >= before * SHRINK_GUARD_RATIO:
        return
    try:
        bak = _DB.with_name(_DB.stem + ".bak.json")
        shutil.copy2(_DB, bak)
    except Exception:  # noqa: BLE001
        pass


def _save(force: bool = False) -> None:
    global _dirty, _cache
    if not _dirty and not force:
        return
    disk = _read_disk()
    merged = _merge(disk, _cache or _empty())
    _backup_if_shrunk(disk, merged)
    tmp = _DB.with_suffix(".json.tmp")
    try:
        _DB.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, _DB)          # 原子替换，不会读到半个文件
        _cache = merged
        _tomb["sites"].clear()        # 墓碑随写盘一起失效
        _tomb["books"].clear()
        _dirty = False
    except Exception:  # noqa: BLE001
        try:
            tmp.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass


def flush() -> None:
    """把内存里的改动落盘（进程退出前调一次）。"""
    with _lock:
        _save(force=True)


def _maybe_save() -> None:
    """节流落盘：有改动、且距上次写盘超过 SAVE_MIN_INTERVAL 才写。

    写完置 _save_min 时间戳；不写的话改动留在内存，等下一次或 flush。
    """
    global _last_save
    if not _dirty:
        return
    now = time.time()
    if now - _last_save < SAVE_MIN_INTERVAL:
        return
    _last_save = now
    _save(force=True)


atexit.register(flush)


def _now() -> int:
    return int(time.time())


# ---------------------------------------------------------------------------
# 站点
# ---------------------------------------------------------------------------
def note_site(host: str, *, ok: bool = True, name: str = "", why: str = "",
              **fields) -> None:
    """记一次站点的抓取结果。

    ok=True 计入成功、ok=False 计入失败；其余字段直接合并进去。

    `why` —— **失败原因分类**，这是给「定期排查坏源」用的（见下方长注释）。
    只在 ok=False 时有意义，取值遵循下面的 FAIL_* 常量。
    """
    host = (host or "").strip().lower()
    if not host:
        return
    with _lock:
        db = _load()
        cur = db["sites"].setdefault(host, {})
        # 「降级 / 复活」是一次**全局状态变更**，必须点名落日志（2026-11-17）。
        # 原来跨过死亡线是**完全静默**的：可搜源从 16 变 15 没有任何一行日志，
        # 只能事后 diff 库文件才看得出来 —— 和 10-30「源池 22→15 零字段」、
        # 11-11「删站删书零字段」是同一个病。
        #
        # ⚠ 但**第一次见到这个站**不是升降级（2026-11-19）。`is_healthy({})`
        #   返回 False，于是新站的第一笔账只要不是失败，就会被判成"越过死亡线
        #   回来了"，打出一行
        #       site.revive 域=m.laidula.com 成功=0 挂=1 原因=成功一次
        #   —— 成功 0 次、挂 1 次，却说"靠一次成功复活"，自相矛盾。
        #   线上 11-18 23:06 那一批里就有三条（还有两条 成功=0 挂=0 的）。
        #   危害不只是日志难看：11-17 的试用通道就是拿 `site.revive` 当验收
        #   判据的（"站点靠哪一次成功回来的"），新站噪声一多，这条判据就废了。
        #   正常解法是**先判断有没有旧账**，有旧账才谈得上"变了"。
        is_new = not cur
        was_ok = is_healthy(cur)
        # 站名只在「还没学过」时填。**`name` 等于 host 也算没学过** ——
        # 早先发现流程拿 host 当占位名写进去过，那种值是没信息量的，
        # 遇到真名字要让它覆盖掉，否则界面上永远是 `www.xxx.com`。
        if name and not cur.get("name"):
            cur["name"] = name
        elif name and cur.get("name") in (host, host.replace("www.", "")):
            cur["name"] = name
        for k, v in fields.items():
            if v not in (None, ""):
                cur[k] = v
        if ok:
            cur["ok"] = int(cur.get("ok", 0)) + 1
            cur["last_ok"] = _now()
        else:
            cur["fail"] = int(cur.get("fail", 0)) + 1
            # 按原因分类单独计数。为什么要单独记而不是只加 fail：
            # `fail` 是个**混装桶** —— 网络错、URL 猜错、真的一条结果都没有，
            # 三者都只会让它 +1。于是 `is_healthy` 的
            # 「fail > ok*2」判据把「我们自己 URL 猜错」也算成"这个站不行"，
            # 一个好好的站会因为猜错路径被慢慢判死；反过来，
            # 一个真正挂掉的站只要历史上成功过很多次，比值也压不下去。
            # 分桶之后，「定期排查坏源」才能只看 FAIL_DOWN 那一类。
            # ⚠ 本字段是**纯增量**：目前不改任何健康判定（避免动线上行为），
            #   先攒数据；等数据够了再让 registry.check 用它做决策。
            if why:
                key = f"fail_{why}"
                cur[key] = int(cur.get(key, 0)) + 1
                cur["fail_last_why"] = why
        if "first_seen" not in cur:
            cur["first_seen"] = _now()
        cur["updated"] = _now()
        now_ok = is_healthy(cur)
        if not is_new and was_ok != now_ok:
            # ⚠ 事件名写成字面量、两支分开：`tools/test_events_registry.py` 是
            #   按字面量扫调用点的，写成 `"a" if x else "b"` 会让它只看见前一个，
            #   把另一个判成"登记了但没人发"的死条目（踩过一次）。
            try:
                if now_ok:
                    log_event(logger, "site.revive", 域=host,
                              名=cur.get("name") or host,
                              成功=cur.get("ok", 0), 挂=cur.get("fail_down", 0),
                              原因="成功一次")
                else:
                    log_event(logger, "site.demote", 域=host,
                              名=cur.get("name") or host,
                              成功=cur.get("ok", 0), 挂=cur.get("fail_down", 0),
                              原因=why or "-")
            except Exception:  # noqa: BLE001
                pass
        global _dirty
        _dirty = True
        _maybe_save()


def site_fault_why(exc: BaseException) -> Optional[str]:
    """这次抓取失败该记成「站点的账」吗？返回 `FAIL_*`，或 `None` = **不记账**。

    ⚠ 为什么必须收敛成一处（2026-11-17 复盘）：
      下面这两行原本在 **6 个地方**各写了一遍 ——
      `discovery._verify` / `discovery` 的坏源排查（sweep） /
      `registry_source._search_one` / `registry_source.fetch_chapter` /
      `web.fetch_chapter` / `web.probe`：

          slow = classify_fetch_error(e) == "slow"
          why  = FAIL_SLOW if slow else FAIL_DOWN

      2026-11-16 给引擎装了「本地限流冷却不是源故障」（`errors.LocalCooldown`），
      只改了 engine 和 ranks —— 上面 6 处**一处都没改**。于是同一件事在
      6 个入口上得出相反结论：`fetch_text` 在同域冷却期里**一个请求都不发**
      （我方保护），`classify_fetch_error` 把它归到 "other"（不是 slow）
      → 记 `FAIL_DOWN`「站点网络层失败」。闸门装在两个入口上，等于没装。

    `None` 的语义是「**我们自己决定不做这个动作**」：
      没发请求，就谈不上"对方坏了"；不记账，也不许喂熔断器。
    """
    from .errors import BudgetSpent, is_local_cooldown
    from .utils import classify_fetch_error

    if is_local_cooldown(exc) or isinstance(exc, BudgetSpent):
        # 本地限流冷却、或我们自己的阶段墙钟到点（都是"我方不再等/不再发"）：
        # 不是对方坏了，不记站的账、不喂熔断器。
        return None
    if classify_fetch_error(exc) == "slow":
        return FAIL_SLOW
    return FAIL_DOWN


def note_fetch_fail(host: str, exc: BaseException) -> bool:
    """抓取失败时记账。返回 `True` = 记了站的账，`False` = 不该记（我方保护）。

    把「判原因」和「记账」也收进一处：调用方拿不到 `why` 就没法再手写一遍。
    `False` 时**只留痕不涨账** —— 留痕是为了复盘时看得见"这一轮少了一个站
    是限流还是真挂"，涨账则是把好站往死亡线上推。
    """
    why = site_fault_why(exc)
    if why is None:
        log_event(logger, "site.skip", 域=host,
                  原因="本地限流冷却（我方保护，不记站的账）")
        return False
    note_site(host, ok=False, why=why)
    return True


def known_site(host: str) -> dict:
    host = (host or "").strip().lower()
    with _lock:
        return dict(_load()["sites"].get(host) or {})


def sites() -> dict:
    with _lock:
        return {k: dict(v) for k, v in _load()["sites"].items()}


def healthy_sites() -> dict:
    return {h: s for h, s in sites().items() if is_healthy(s)}


def searchable_sites() -> dict:
    """能**站内搜索**的站 —— 学过 `search_tpl` 且还健康的。

    这是 L 源升级的核心：来源库从「记着哪本书在哪」变成
    「记着哪些站可以拿任意关键词去搜」。有了它，
    `sources/registry_source.py` 就能拿新书的关键词直接搜这些站，
    不用每次都重新走搜索引擎。

    ⚠ 判据必须走 `is_searchable()`，**不许在这里再写一遍**「健康 且 有模板」：
      这是全项目「可搜源」的**第三个消费方**（stats 总览 / /api/registry
      徽标 / 本函数给搜索扇出）。曾经各写一份，线上实测 3 vs 6 ——
      界面说"能搜 6 个"，实际搜索只问 3 个，用户看到的资产是虚的。
    """
    return {h: s for h, s in sites().items() if is_searchable(s)}


def parked_sites() -> dict:
    """站内搜索眼下被**停用**的站（`search_bad` 攒满，只走试用通道）。

    为什么要单独一本名单（2026-12-09 复盘）：
      `searchable_sites()` 把它们排除掉之后，"库里有 8 个学过模板的站"
      和"这一轮只问了 6 个"在日志里长得一模一样 —— 复盘只能看到
      `问=6`，却不知道为什么少 2 个、少的是谁。
      停用是一次**全局状态变更**（11-17 的教训），状态变了就得点名；
      这个函数只负责"说出是谁"，判据仍然只有 `search_parked()` 一份。
    """
    return {h: s for h, s in sites().items()
            if has_search_tpl(s) and search_parked(s)}


# ---------------------------------------------------------------------------
# 「试用」通道：越过死亡线的站靠一次成功就能回来（2026-11-17）
# ---------------------------------------------------------------------------
# 为什么必须有（这是今天最强的一条证据）：
#   `is_healthy` 只有**死亡线**（`down >= 3 and down > ok*2`），没有复活路径。
#   一旦越线，站同时被两处排除 —— `searchable_sites()`（不再扇出）
#   和 `discovery._verify`（"跳过已失效站点"）—— 于是**永远拿不到下一次成功**
#   来记 `ok`，计数就冻结在越线那一刻。
#   冻结时的取值必然是 `down == 2*ok + 1`（刚好越过 `down > ok*2` 的最小整数）。
#   实测库里 4 个有搜索模板的站 **4/4** 都停在这个值上：
#       www.tadu.com      ok= 60 down=121   (2*60+1=121)
#       www.384g.com      ok=386 down=773   (2*386+1=773)
#       www.biqugela.cc   ok=  6 down= 13   (2*6+1=13)
#       www.ldxs1.net     ok=  7 down= 15   (2*7+1=15)
#   四个数量级完全不同的站分子分母都恰好落在这个式子上 —— 这是"越线即冻结"
#   的指纹，不是巧合。后果是「可搜源」只会**单向缩水**，缩到 0 之后没有任何
#   自动化能把它找回来（本地库现在就是 `sites_searchable=0`，自有来源整条
#   资产对每次搜索的贡献是零）。
#
# 代价控制（为什么要限额）：
#   · 每次搜索最多带 `PROBATION_MAX` 个，排在正常站**之后**；
#   · 同一个站 `PROBATION_COOLDOWN` 内只试一次 —— 一次成功就够
#     （`ok+1` 就能让 `down <= 2*ok` 重新成立：386/773 只要一次 387 就回来）；
#   · 只放「有模板、非影视/非小说站否决」的站，没学过搜索的站不占名额。
PROBATION_MAX = 2
PROBATION_COOLDOWN = 6 * 3600


def probation_sites(limit: int = PROBATION_MAX) -> dict:
    """挑几个「有模板但不健康」的站出来试用。**

    ⚠ 它们**不算进** `searchable_sites()` / `stats["sites_searchable"]`：
      那个数字是「已确认的资产」，试用站是「待证的假设」。混进去就又变成
      11-01 那种"账面 16 个、实际能搜的没几个"的虚高。

    被选中即记 `probation_at`（而不是等结果回来再记）：否则一轮搜索里
    同一个站会被反复挑中，"限额"等于没有。
    """
    now = _now()
    picked: dict[str, dict] = {}
    global _dirty
    with _lock:
        db = _load()
        cands = []
        for host, s in db["sites"].items():
            if not has_search_tpl(s):
                continue
            # 两类站都从试用通道回来：
            #   ① 不健康的（11-17：越过死亡线后不再被扇出，永远拿不到下一次成功）；
            #   ② **健康但站内搜索被停用的**（12-08）：403/连不上/8 秒才回的站，
            #      `is_healthy` 的终身比值判据拦不住它（成功越多越有本钱失败），
            #      停用由 `search_bad` 这本最近的账来判，出口也必须在这里。
            if is_healthy(s) and not search_parked(s):
                continue
            if s.get("video_blocked") or s.get("offtopic_blocked"):
                continue
            if now - int(s.get("probation_at") or 0) < PROBATION_COOLDOWN:
                continue
            cands.append((host, s))
        # 成功次数多的先试：它们更可能是"被一次坏天气误杀"，不是真死。
        cands.sort(key=lambda kv: (-int(kv[1].get("ok", 0)), kv[0]))
        for host, s in cands[:max(0, int(limit))]:
            s["probation_at"] = now
            picked[host] = dict(s)
        if picked:
            _dirty = True
            _maybe_save()
    return picked


# ---------------------------------------------------------------------------
# 「这个模板到底认不认关键词」—— 只在**可疑站**上问（2026-11-18）
# ---------------------------------------------------------------------------
# 为什么需要（这是 10-28「假站过滤」留下的口子）：
#   `_search_one` 把「结果页里抽到一堆书链接、但按关键词过滤后一条不剩」
#   记成 `FAIL_EMPTY`（＝"这个站只是没有这本书"）。对**真搜索页**这是对的 ——
#   10-29 的教训就是错判成形态失败，一天之内废掉 8 个模板（可搜源 22→14）。
#   但有一类站长得一模一样：它**根本不按关键词过滤**，收下 `?q=` 却回一整页
#   「最新更新」。这时 `raw > 0`，于是既不记 `shape`（模板永不作废）、
#   也不涨任何能触发处置的计数 —— 它就永远赖在库里，每 6 小时被试用通道
#   拖出来打一次，永远救不回来。可搜源越缩越少的时候，这种站占的就是
#   别人的名额。
#
# 判得出来吗？今天（本机 11-18）实测，差别是断崖式的：
#     www.ldxs1.net  真词抽出 65 条 / 控制词 zzqqxxv 抽出 62 条（95%）→ 不认词
#     www.tadu.com   真词抽出 88 条 / 控制词 0 条                     → 认词
#     www.384g.com   真词抽出 100 条 / 控制词 0 条                    → 认词
#   真站的"没这本书"页**一条书链接都没有**，假站照吐一页 —— 这与
#   `sitelearn.judge_by_control` 判不出来的那种（轮换列表）不同：
#   轮换列表换词也换页，而这里问的是"**控制词能不能也抽回一屏**"。
#
# 成本与风险（为什么只对 `search_hit == 0` 的站做）：
#   · 这辈子没搜出过一本书的站才是可疑资产，真资产不做 —— 不为"偶尔没这本书"
#     多打一个请求；
#   · 判中三次 `search_shape` 模板就作废 → 成本**自终止**，不会每轮都多打；
#   · 阈值取「控制词 ≥ 真词的 80% 且至少 8 条」，保守方向：宁可留一个坏模板
#     （白打一次请求），也别把好模板作废（召回直接消失）。
CONTROL_MIN_LINKS = 8
CONTROL_RATIO = 0.8


def needs_keyword_control(host: str) -> bool:
    """这个站要不要做一次「换掉关键词，还抽得回一屏吗」的控制实验。

    条件只有一条：**有搜索模板、且 `search_hit == 0`**（从来没搜出过一本书）。

    ⚠ 不许放宽成"所有零命中的站"：线上一次搜索会问十几个站，冷门书让
      大多数站零命中，那样每轮会凭空多出十几个请求，而它们中的绝大多数
      只是"真的没有这本书"。

    ⚠ 但**已经被判中过一次的站要接着问**（2026-11-27）。原来只看
      `search_hit == 0`，于是「被控制实验抓过一次 + 后来偶然命中一次」的站
      从此既不再被问、也永远凑不满 `KWBLIND_MAX` 票 —— 一次偶然命中就把
      两条出口同时关上。问它的成本是有界的：`search_kwblind` 一到
      `KWBLIND_MAX` 模板就作废，之后要么重学一遍，要么被 `tpl_dead` 关 7 天。
    """
    s = known_site(host)
    if not (s.get("search_tpl") or "").strip():
        return False
    return (int(s.get("search_hit") or 0) <= 0
            or int(s.get("search_kwblind") or 0) > 0)


def note_search_tpl(host: str, tpl: str, *, enc: str = "utf-8", via: str = "",
                    method: str = "get", body: Optional[dict] = None) -> bool:
    """把一个站学到的搜索模板记下来。返回**这次是否真的写进去了**。

    只记**新学到**的（已有就不覆盖）—— 搜索模板一旦验证可用就是稳定的，
    偶尔一次爆破失误不该把好模板冲掉。想强制换用 `note_site(..., search_tpl=...)`。

    返回值刻意是 bool：并发场景下调用方需要知道「这次学到的是新的，还是
    别人已经先学到了」—— 这比事后再读一遍库更准（读的时候可能又被别人改了）。

    `method="post"` 时 `body` 是请求体模板（值里带 `{kw}`），
    因为有些站的搜索只认 POST（实测 384g 就是）。
    """
    host = (host or "").strip().lower()
    tpl = (tpl or "").strip()
    if not host or not tpl:
        return False
    # ⚠ 带不了关键词的模板**拒收**（2026-10-21 补）。
    #   以前只判"空不空"，于是 `/search.html` 这种裸路径被当成搜索接口存下来：
    #   请求出去关键词根本没发，打开的是搜索页/首页，验证时"链接数够多"就判真。
    #   拦在写入口比事后复核便宜得多 —— 复核一次要打两次真站点。
    from .sitelearn import tpl_carries_kw
    if not tpl_carries_kw(tpl, method=method, body=body):
        logger.info("拒收带不了关键词的搜索模板 %s：%s", host, tpl)
        return False
    notes = {"search_tpl": tpl, "search_enc": (enc or "utf-8")}
    if via:
        notes["search_via"] = via
    if (method or "get").lower() == "post":
        notes["search_method"] = "post"
        notes["search_body"] = body or {"s": "{kw}"}
    with _lock:
        # 「判空」和「写入」在同一把锁里完成。
        #
        # 原来的写法是：锁内判空、`return`（**锁在这里就释放了**），
        # 然后锁外调 `note_site` 写入。理论上并发学同一个站时，两个线程
        # 可以同时通过判空，后写的把先写的好模板覆盖掉。
        #
        # ⚠ 诚实说明：我**没能构造出稳定复现**这个竞态。
        #   因为 `_load()` 返回的是缓存引用（同一份 dict），判空与写入之间
        #   只隔几条字典操作，GIL 的调度粒度下这个窗口极窄 ——
        #   用 threading.Barrier 强行撑开窗口试了三种写法都没测出来。
        #   但"检查与写入不在同一临界区"本身是明确的坏味道，
        #   而改成锁内写入是**零成本、零行为变化**的（note_site 的其余语义
        #   这里用不到：name 覆盖规则、fail 计数都不涉及），
        #   所以按防御性加固保留。返回 bool 是为了让调用方能区分
        #   「我学到的是新的」还是「别人已经先学到了」（并发下事后重读库不可靠）。
        db = _load()
        cur = db["sites"].setdefault(host, {})
        if (cur.get("search_tpl") or "").strip():
            return False     # 已经学过，不重复学
        for k, v in notes.items():
            if v not in (None, ""):
                cur[k] = v
        # ⚠ **学到的模板不盖「已核实」的章**（2026-10-21 深夜改）。
        #   写 0 而不是 LEARN_VER，是为了让它一定进一次完整复核
        #   （`reverify_candidates()` 只挑 `search_ver < LEARN_VER` 的）。
        #
        #   为什么必须这样：「学过」和「核实过」是两件事。
        #   学站阶段为了省请求只做**单轮**控制实验（`rounds=1`），
        #   而单轮会翻转 —— 实测 `www.zxs8.net` 限流吐静态页那一轮就被判成"真"，
        #   盖上当前版本的章之后**一整个复核轮次都没查它**，直到我手动实测
        #   Jaccard=1.00 才发现它是铁假。
        #   现场还能看到同样的复发：这一轮学站又学出 `www.xxsy.net` /
        #   `www.whxss.com`（都是以前判过假的），它们带着"已核实"章直接上岗。
        #   所以信任链收紧成：学过 = 候选，连夜复核（两轮）判真才免检。
        #   盖章只发生在 `discovery.reverify_sites()` 的 `real` 分支。
        cur["search_ver"] = 0
        cur["search_fail"] = 0          # 学会了，失败账清零
        cur["search_fail_ver"] = LEARN_VER
        # ⚠ 但 `tpl_dead` **不许**在这里清零（2026-11-06）。
        #   上面那句"学会了，失败账清零"清的是 `search_fail`，它说的是
        #   "**这份**模板学了几次没学会"；一旦清零，而 `should_try_learn()`
        #   又拿它当放弃门槛，就出现了线上那个死循环：
        #   每晚学会 → 白天被判死 → 夜里 fail 归零 → 再学一遍，永不终止。
        #   `tpl_dead` 说的是"这个站的搜索**页**对我们有没有用"，
        #   换模板不会改变这个事实（jcxs 的搜索页靠 JS 渲染、
        #   m.kudushu 整站 Cloudflare 403 —— 都不是换一份模板能救的）。
        # ⚠ 上一条模板的**死因**也要一起清掉（2026-10-22 复盘）。
        #   `search_fail_why` 说的是「**那一个**模板为什么被撤」，不是
        #   「这个站行不行」。重学成功换了新模板，旧结论就失效了 ——
        #   留着会让 `/api/registry` 同一行里同时出现
        #   `searchable=True` 和 `why=复核：模板不认关键词（假搜索）`。
        #   这不是显示问题：2026-10-22 的复盘就是被这句话骗去查了半小时
        #   「8 个假站还在扇出」，最后证明 8 个站的模板都真的带 `{kw}`
        #   （5 个走 POST body），**库是好的，是判据自己在撒谎**。
        #   复盘靠的就是这一行，它必须只说自己有资格说的那句话。
        cur["search_fail_why"] = ""
        # ⚠ **换了新模板，搜索产出的账必须从头记**（2026-10-22）。
        #   `search_hit` / `search_shape` 说的是「**这个模板**行不行」，不是
        #   「这个站行不行」。不清的话会两头出错：
        #     · 旧模板攒满 `search_shape` → 作废 → 重学出新模板 → 计数还停在 3，
        #       新模板一上来就被判"搜不出东西"的站，永远没机会证明自己；
        #     · 旧模板曾经搜出过东西（`search_hit > 0`）→ 新模板再烂也不会被
        #       作废（判据要求 `search_hit == 0`），坏模板永久留着、每次搜索白打。
        #   所以学到一个**新**模板 = 一次新假设 = 证据重采。
        #   `search_kwblind` 同理（2026-11-27）：它是「**这份**模板不按关键词
        #   过滤」的证据，不清就会让学到的第一份模板替上一份背债 —— 新模板
        #   只要被问一句控制词就直接满票作废，等于根本没给它机会。
        #   站级的"判死几次"另外记在 `tpl_dead` 里，不受这里影响。
        cur["search_hit"] = 0
        cur["search_shape"] = 0
        cur["search_kwblind"] = 0
        cur["ok"] = int(cur.get("ok", 0)) + 1
        cur["last_ok"] = _now()
        if "first_seen" not in cur:
            cur["first_seen"] = _now()
        cur["updated"] = _now()
        global _dirty
        _dirty = True
        _maybe_save()
        return True


def note_search_result(host: str, *, hits: int, raw: int,
                       empty_page: bool = False, kwblind: bool = False) -> None:
    """记一次「拿关键词去这个站搜」的**真实产出**（只由 `_search_one` 调）。

    参数是两个不同层次的数量，**不能合成一个**：
      · `raw`  = 结果页里抽出几条**书链接**（还没过滤）
      · `hits` = 过滤后真正交给上层的条数

    为什么要分开记（线上实测，2026-10-22）：
      `_search_one` 原先只看「最后有没有结果」，于是两种完全相反的情况
      记成了同一笔 `FAIL_EMPTY`：
        ① 页面对、站里就是没这本书（`raw > 0`，全被过滤）→ 正常业务结果
        ② **打开的根本不是搜索页**（`raw == 0`）→ 模板/抓法坏了
      表现是 15 个「可搜源」里 7 个对任何关键词都 0 条，而库里看不出来区别。
      分开之后 `search_shape`（②）才有资格当「这站算不算可搜源」的判据，
      `search_miss`（①）**永远不参与**任何淘汰 —— "没这本书"不是站的错。

    ⚠ `empty_page`（2026-10-29 补，线上实证）：`raw == 0` 还有**第三种**情况 ——
      页面确实是搜索页（它回了"没有找到 xx"这种空结果页），只是这本书它没有。
      空结果页里一条书链接都没有，于是 `raw == 0`，于是被算成"打开的不是搜索页"，
      连记 3 次 → **模板被作废**。线上当天实测：夜间刚学到的 8 个源
      （hbsjob / m.kudushu / gashuw / itiandixs / jcxs / mingchaonaxieshier /
      xizids / xuanhuanbiquge）在一次复盘探针里全部 `shape=3`、模板清空 ——
      **22 个可搜源掉到 14 个**，而它们唯一的"错"是被拿去搜了几本冷门书。
      用户搜冷门书就会触发同一件事：搜三本冷门书，源池少三分之一。
      所以 `empty_page=True` 时按 `search_miss` 记账、**绝不碰 `search_shape`**。
      判据在 `registry_source._looks_like_empty_result()`（页面里有没有空态文案 /
      有没有回显这次的关键词），"我判不出来"一律当 `search_shape` 不动 ——
      宁可留一个坏模板（只是白打一次请求），也别把好模板作废（召回直接消失）。

    另一个方向也要清账：**只要搜出过东西，`search_shape` 就归零**。
    站点会临时拦爬虫、会偶发 403，一次两次形态失败不该累积成死刑；
    而"搜出过结果"是模板确实可用的**硬证据**。
    """
    host = (host or "").strip().lower()
    if not host:
        return
    with _lock:
        db = _load()
        cur = db["sites"].setdefault(host, {})
        hits = max(0, int(hits or 0))
        raw = max(0, int(raw or 0))
        # 「答出来了」= 站内搜索在这台机器上确实能用 → 停用标记清零。
        # 这是 `search_bad` 的**唯一出口**，所以写在入口（而不是 hits>0 分支）：
        # `raw>0` 但一条都没通过关键词过滤（站里有别的书）同样是"它开口了"，
        # 不能因为"这次没这本书"继续数它的失败票。
        if (hits > 0 or raw > 0) and search_bad_count(cur):
            was_parked = search_parked(cur)
            cur["search_bad"] = 0
            cur["search_bad_at"] = 0
            if was_parked:
                try:
                    log_event(logger, "search.unpark", 域=host,
                              名=cur.get("name") or host,
                              原因=f"搜出 {max(hits, raw)} 条（raw={raw}）")
                except Exception:  # noqa: BLE001
                    pass
        if kwblind:
            # 单独一格：这个模板「换一个肯定没人写过的词，也抽回一屏书」——
            # 那不是"站里没这本书"，是模板压根不按关键词过滤（见
            # `needs_keyword_control` 的实测）。不计这一格的话，
            # "零命中" 里两种完全不同的病因在库里长得一模一样，
            # 复盘只能猜，而处置正好相反（补书 vs 作废模板重学）。
            cur["search_kwblind"] = int(cur.get("search_kwblind") or 0) + 1
        if hits > 0:
            cur["search_hit"] = int(cur.get("search_hit") or 0) + 1
            cur["search_shape"] = 0
            cur["search_last"] = _now()
        elif raw <= 0 and not empty_page:            # ⚠ 「连续 3 次」必须是**三次独立的观察**，不能是同一瞬间被数三遍。
            #
            # 线上实证（2026-10-31 23:14）：用户连点搜索，8 秒里 16 个一模一样的
            # 请求同时扇出。来源站被同一关键词打了十几遍 → 回限速页/空页 →
            # 每个请求各记一次 `search_shape` → **一次观察凑满 3 票** →
            # 模板当场作废。那一晚 `www.itiandixs.com` / `m.kudushu.org` /
            # `www.xuanhuanbiquge.com` / `www.xizids.com` 四个站就是这么死的，
            # 可搜源池 23→19，而且这笔账算在**别的用户**头上（永久）。
            #
            # 判据不是"耗时阈值"，是**观测去重**：短窗口内的重复失败只算一次。
            # 真坏掉的模板会在下一次（几分钟/几小时后）的搜索里继续失败，
            # 票照样能凑满；被我们打限速的站则不会。
            # 宁可晚一点判死（白打几次请求），也别把好模板错杀（召回直接消失）。
            _now_ts = _now()
            _last_shape = int(cur.get("search_shape_at") or 0)
            if _now_ts - _last_shape > SHAPE_BURST_WINDOW:
                cur["search_shape"] = int(cur.get("search_shape") or 0) + 1
                # ⚠ 时间戳只能在**真记了一票**时往下锚（2026-11-28）。
                #   原来这行写在 if 外面，被合并的观察也会把它刷成"刚刚" ——
                #   于是窗口是**滑动**的：同一个站每 10 秒失败一次，
                #   每一次都在"距上次仅 10 秒"里被合并，票数**永远停在 0**，
                #   而日志每轮都写一句"按同一次观察合并，不计入死刑"。
                #   现场（本机 11-28 09:23:55~09:24:01，三次搜索）：
                #     www.axxsw.net / www.nana00.com 每次都"打开的不是搜索页"，
                #     库里 search_shape 却一直是 0（axxsw hit=31/fail=0），
                #     search_shape_at 永远比现在只早 160 余秒 —— 窗口被推着走。
                #   后果：可搜源 7 个里至少 2 个（29%）每次搜索白打一次请求、
                #   没有任何产出，却因为"凑不满 3 票"永不作废，
                #   `已返回 N/M 个源` 也被它们撑得像"源还很多"。
                #   窗口的语义是"同一场风暴只算一次"，所以锚点必须是**那一场
                #   风暴的第一枪**，不能是最近一枪 —— 否则风暴永远不结束。
                cur["search_shape_at"] = _now_ts
            else:
                # 沉默地合并就等于"票数为什么没涨"永远查不出来，所以要说一句。
                logger.info("站 %s 又一次打开的不是搜索页，但距上次仅 %ds"
                            "（< %ds 窗口）—— 按同一次观察合并，不计入死刑",
                            host, _now_ts - _last_shape, SHAPE_BURST_WINDOW)
        else:
            cur["search_miss"] = int(cur.get("search_miss") or 0) + 1
        # 连续「不是搜索页」到顶，且从来没搜出过 → 模板作废、回重学队列。
        # ⚠ 为什么是「清掉」而不是「留着但不用」：
        #   留着的话它每晚都要进 `reverify_candidates()`，而控制实验对
        #   "真词 0 条、控制词 0 条"的站**判不出结论**（见 `judge_by_control`
        #   的三态），于是它会永远在队列里转圈、永远不干活。既然实测已经
        #   是"拿任何关键词都抽不出链接"，这个模板就是**确定无用**的 ——
        #   清掉，让学站器用修好的逻辑（`tpl_carries_kw` + 控制实验）重学一遍。
        #   重学失败会记 `search_fail`，顶到 `SEARCH_LEARN_MAX_TRIES` 就自然放弃。
        # ⚠ 写 `""` 不 `pop` —— 落盘 `_merge()` 逐键覆盖，内存里没的键会从盘上复活
        #   （和 `note_book(note=)` 那条三态教训同一个坑）。
        # ⚠ 两种死刑互相独立，不能合成一个条件（2026-11-27）：
        #   · `shape` 说的是「打开的不是搜索页」—— 它必须配 `search_hit == 0`：
        #     一个真能搜出书的模板偶尔开错页（拦截页/限速页）不该被弄死。
        #   · `kwblind` 说的是「打开的是页面，但它不认关键词」—— **它不配
        #     `search_hit == 0`**。不认词的站回的是整站推荐位，用户搜的那本
        #     碰巧在列表里就会记一次命中，于是"命中过"被当成了"这模板认词"，
        #     模板从此永久免疫（线上 3 个 host 各被判中 31/47/58 次却一直在池子里）。
        #     何况判中过之后 `needs_keyword_control()` 也不再问它，
        #     票数根本涨不上去 —— 两条出口被同一次偶然命中一起关上了。
        _kwblind_n = int(cur.get("search_kwblind") or 0)
        _blind_dead = _kwblind_n >= KWBLIND_MAX
        _shape_dead = (int(cur.get("search_hit") or 0) == 0
                       and int(cur.get("search_shape") or 0) >= SEARCH_SHAPE_MAX)
        if ((_shape_dead or _blind_dead)
                and (cur.get("search_tpl") or "").strip()):
            dead_tpl = (cur.get("search_tpl") or "").strip()
            # 死因必须只说自己有资格说的那句话：被判中「不认词」的模板
            # 打开的是**正常搜索页**，写「打开的不是搜索页」会让复盘
            # 去查一个根本不存在的拦截问题。
            _why = ("模板不按关键词过滤" if _blind_dead
                    else "模板打开的不是搜索页")
            cur["search_tpl"] = ""
            cur["search_ver"] = 0
            cur["search_fail"] = int(cur.get("search_fail") or 0) + 1
            cur["search_fail_ver"] = LEARN_VER
            cur["search_fail_why"] = _why
            # ⚠ 站级账：跨模板累计，`save_search_tpl()` **不清**它。
            #   `search_fail` 会在重学成功时清零（那是对的，它说的是"这份
            #   模板失败了几次"），所以放弃门槛不能读它 —— 见 `TPL_DEAD_MAX`。
            # ⚠ 2026-11-12：收进 `note_tpl_dead()`（同时写台账，见那里的注释）。
            _dead_n = note_tpl_dead(host, why=_why)
            if _dead_n >= TPL_DEAD_MAX:
                _tail = "（已到上限：%d 天内不再为它花学站预算）" % (TPL_DEAD_COOLDOWN // 86400)
            else:
                _tail = ""
            if _blind_dead:
                logger.info("站 %s 被判中「不认关键词」%d 次（控制词抽回的条数与真词持平，"
                            "模板 %s），作废该模板让它重学（该站累计被判死 %d 次%s）",
                            host, _kwblind_n, dead_tpl[:60], _dead_n, _tail)
            else:
                logger.info("站 %s 连续 %d 次打开的不是搜索页（模板 %s），"
                            "作废该模板让它重学（本次模板已失败 %d 次，该站累计被判死 %d 次%s）",
                            host, int(cur.get("search_shape") or 0), dead_tpl[:60],
                            int(cur.get("search_fail") or 0), _dead_n, _tail)
        cur["updated"] = _now()
        global _dirty
        _dirty = True
        _maybe_save()


def note_search_busy(host: str) -> None:
    """记一次「这个站回了限速页 / 要求搜索间隔」。

    为什么单独一格、不并进 `fail`（2026-11-29 线上实证）：
      `www.axxsw.net` 的搜索页回的是 **59 字节**的
          <script>alert("搜索间隔: 30 秒");window.history.go(-1);</script>
      这不是站的失败，是我们 30 秒内问了它两次。并进 `fail` 会让
      `is_healthy` 的 `down > ok*2` 把活站判死（11-16 栽过一次，
      那次把"我们自己限流"记成"源挂了"，处置正好相反）；
      完全不记又会让"这个站每轮搜索都白打一个并发槽"永远查不出来 ——
      原来这条路径只有一行 `logger.debug`，而线上日志级别是 INFO。

    它**不参与** `search_shape`（那是"模板坏了"），也不参与 `fail`。
    唯一的读者是扇出排序（见 `busy_count`）。
    """
    host = (host or "").strip().lower()
    if not host:
        return
    with _lock:
        db = _load()
        cur = db["sites"].setdefault(host, {})
        cur["search_busy"] = int(cur.get("search_busy") or 0) + 1
        cur["search_busy_at"] = _now()
        cur["updated"] = _now()
        global _dirty
        _dirty = True
        _maybe_save()


def busy_count(site: dict) -> int:
    """这个站累计「回了限速页」几次（0 = 从没被限速）。

    唯一读者是扇出排序（`sources/registry_source.py`）：被限速越多的站
    越该往后排 —— 它没坏，只是不适合在每一轮搜索里第一个被问。
    排在后面 ≠ 不搜它：预算够就照样会轮到它。
    """
    return int((site or {}).get("search_busy") or 0)


def note_search_fail(host: str, *, reason: str = "") -> None:
    """记一次「这个站学不出搜索接口」。

    不是为了惩罚它，而是为了**下次别重复爆破** —— 爆破一次要发好几个请求，
    而同一批站里总有那么几个真的没有站内搜索（纯静态站）。
    记下来之后 `should_try_learn` 会跳过它。

    ⚠ 失败次数上要盖一个**学站逻辑版本号**（`LEARN_VER`）——
    见 `should_try_learn()` 里那段长注释：不盖版本号的话，学习器自己的
    缺陷会把健康的小说站**永久**钉死，改好学习器也救不回来。
    """
    host = (host or "").strip().lower()
    if not host:
        return
    with _lock:
        db = _load()
        cur = db["sites"].setdefault(host, {})
        # ⚠ 换过版本就**从头记**，不能接着旧的次数往上加。
        #   否则"旧版记了 3 次"的站只要再用新版失败 1 次，计数就变成 4，
        #   立刻又满额被放弃 —— 等于版本号根本没起作用（`should_try_learn()`
        #   虽然不算旧账，但这里又把它抄回来了）。
        if int(cur.get("search_fail_ver") or 0) != LEARN_VER:
            cur["search_fail"] = 0
        cur["search_fail"] = int(cur.get("search_fail", 0)) + 1
        cur["search_fail_ver"] = LEARN_VER
        if reason:
            cur["search_fail_why"] = reason[:60]
        cur["updated"] = _now()
        global _dirty
        _dirty = True
        _maybe_save()


# 一个站最多爆破几次。3 次都不成就认命 —— 它多半真的没有站内搜索。
SEARCH_LEARN_MAX_TRIES = 3

# 学站逻辑的版本号。**每次改「怎么学」都要 +1。**
#
# 学站逻辑的版本号。**每次改「怎么学」都要 +1。**
#
# 为什么需要它（线上实测，2026-10-21）：来源库 92 个站没有搜索模板，
# 其中 **89 个的 `search_fail` 已经顶到 3** —— 也就是"永久放弃"。
# 后来查出这批失败是学习器自己的缺陷造成的：
#   · 验证一律按 https，而老的小说站大量只有 http → 永远验不过
#   · 爆破预算 6 条，而高频的 `/?s=` 排在候选表第 17 位 → 永远轮不到
# 也就是说这 89 条"认命"记录里混着一大批**本来能学会**的站。
# 把学习器修好却不动历史计数，修了等于没修 —— 用户看到的可搜源数量
# 一个都不会变。所以计数必须带版本号：老版本记的失败自动不计入，
# 升级后那批站重新回到候选里，用**新的**学习器再试 3 次。
#
# v3（2026-10-21 晚）：复核要「两个探测词」且「没结论不盖已核实的章」。
#   v2 判真的条件太松（拿站上那本书探不到就跳过后又盖了章），
#   于是 www.xxsy.net 这种"永远返回同一批书"的假模板被盖成了"已核实"，
#   再也不会被检查。v3 让它重新进复核队列。
#
# v4（2026-10-21 深夜）：复核改成**三态 + 两轮采样**。
#   单次采样会翻转 —— `www.zxs8.net` 上一轮因为限流吐静态页、两次结果集
#   不同 → 判"真"→ 盖章 → 从此不再复核。这一轮实测：真书名 9 条、
#   搜不到的书名 9 条，Jaccard **1.00**（铁假）。v4 要两轮都判假才撤、
#   两轮都判真才盖章，有分歧就算"没结论"（下次再查）。
#
# v5（2026-10-21 深夜）：**学到的模板不再盖「已核实」章**。
#   v4 之前 `note_search_tpl()` 一学会就写 `search_ver=LEARN_VER`，等于
#   "学过 = 已核实" —— 可学站阶段为了省请求只做单轮控制实验，会翻转。
#   实测后果：手动学一轮又学出 `www.xxsy.net` / `www.whxss.com`（都是以前判过假的），
#   它们带着 v4 章直接上岗、不进复核队列。v5 起学到的模板写 `search_ver=0`，
#   必须过一夜的两轮复核才盖章免检；版本号升上来让带 v4 章的重新排队。
LEARN_VER = 5


def should_try_learn(host: str) -> bool:
    """还要不要为这个站花预算去学搜索接口。

    ⚠ 失败计数**只算当前学习器版本记下的那些**。
      老版本记的失败一律不计入 —— 因为那些失败可能正是学习器自己的缺陷
      造成的（见 `LEARN_VER`）。不加版本号的话，修好学习器之后这批站
      仍然被历史计数挡在门外，「修好了」在用户那里**一点感觉都没有**：
      可搜源数量一个都不变。实测就踩过：92 个无模板站里 89 个顶到 3 次。
    """
    h = (host or "").strip().lower()
    if not h:
        return False
    s = known_site(h)
    if not s:
        return False                    # 没见过的站先别学
    if (s.get("search_tpl") or "").strip():
        return False                    # 已经会了
    # 「学会 → 被判死」循环的闸门（2026-11-06）：这个站的搜索页已经被
    # 证伪过 `TPL_DEAD_MAX` 次，冷却期内不再为它花预算重学。
    # ⚠ 读的是 `tpl_dead`（跨模板累计）而**不是** `search_fail`（重学即清零）——
    #   后者正是"每晚重学一遍、永远够不到放弃门槛"的原因，见 `TPL_DEAD_MAX`。
    if tpl_dead_count(s, h) >= TPL_DEAD_MAX:
        if _now() - tpl_dead_at(s, h) < TPL_DEAD_COOLDOWN:
            return False
    return learn_tries(s) < SEARCH_LEARN_MAX_TRIES


def tpl_dead_count(site: dict, host: str = "") -> int:
    """这个站的搜索模板一共**被判死过几次**（跨模板累计，学站成功不清零）。

    和 `learn_tries()` 是两本账，别混：
      · `learn_tries()` —— 「学不会」失败了几次（学习器自己没找到接口）
      · 本函数        —— 「学会了但用不了」失败了几次（模板被作废）
    线上每天循环的正是后者，而放弃门槛原来只盯前者，于是永远不触发。

    ⚠ 带 `host` 时**取站上和台账里更大的那个数**（2026-11-12）。
      为什么不能只读站字段：`www.ddbiqvge.cc` 的实证 —— 它每晚 03:18 被学
      三份模板、全部判假、04:00 被体检当"不健康"删掉，而判死次数是记在
      站条目上的，**删站把账一起删了** → 次日它又被联网发现捡回来、
      从 0 开始学一遍。台账（`note_tpl_dead`）活在 `db["dead"]` 里，
      不随站删除，所以门槛第一次真正够得到（11-12 线上：删站后
      `tpl_dead` 从"消失"变成可持续累计）。
    """
    n = int((site or {}).get("tpl_dead") or 0) if isinstance(site, dict) else 0
    h = (host or "").strip().lower()
    if h:
        n = max(n, int((_dead_entry(h) or {}).get("n") or 0))
    return n


def _dead_entry(host: str) -> dict:
    """台账里这个站的判死记录（没有就回空 dict）。"""
    h = (host or "").strip().lower()
    if not h:
        return {}
    d = (_load().get("dead") or {}).get(h)
    return d if isinstance(d, dict) else {}


def tpl_dead_at(site: dict, host: str = "") -> int:
    """最近一次判死的时间戳（冷却期从这儿算）。

    ⚠ 同样要读台账：站被删后重建，站上的 `tpl_dead_at` 是空的，
      只看它会让"7 天冷却"变成"删一次就立刻重来"。
    """
    at = int((site or {}).get("tpl_dead_at") or 0) if isinstance(site, dict) else 0
    h = (host or "").strip().lower()
    if h:
        at = max(at, int((_dead_entry(h) or {}).get("at") or 0))
    return at


def note_tpl_dead(host: str, *, why: str = "") -> int:
    """记一次「这个站的搜索页对我们没用」，返回累计次数。

    ⚠ 这是**唯一写入口**。原来有两处各自 `+1`（`note_search_result()` 的
      「连续 3 次不是搜索页」和 `clear_search_tpl()` 的复核判假），11-11 的
      复盘就是因为新加了一道闸门却只装在其中一个入口上，线上 hgcha 一夜
      三轮、`tpl_dead` 这个键从没被创建过。凡"这件事有几个入口"先数一遍，
      然后让它们调同一个函数。
    ⚠ 同时写两份：站条目（老字段，界面/复盘在看）+ 台账（不随删站消失）。
    """
    h = (host or "").strip().lower()
    if not h:
        return 0
    with _lock:
        db = _load()
        n = 0
        cur = db["sites"].get(h)
        if isinstance(cur, dict):
            cur["tpl_dead"] = int(cur.get("tpl_dead") or 0) + 1
            cur["tpl_dead_at"] = _now()
            n = int(cur["tpl_dead"])
        dead = db.setdefault("dead", {})
        old = dead.get(h) if isinstance(dead.get(h), dict) else {}
        old_n = int(old.get("n") or 0)
        old_at = int(old.get("at") or 0)
        entry = {"n": max(old_n + 1, n), "at": max(old_at, _now()),
                 "why": (why or old.get("why") or "")[:60]}
        dead[h] = entry
        global _dirty
        _dirty = True
        _maybe_save()
        return int(entry["n"])


def note_reverify_miss(host: str) -> int:
    """复核一次**没拿到结论**（结论性：真词 0 条 / 两轮打架）。返回连续次数。

    ⚠ 为什么必须有这个计数（2026-11-12 线上）：
      复核有两条终点（判假→撤模板、判真→盖章），但「没结论」这条
      **只 `unjudged += 1` 然后就没了** —— 站留在 `reverify_candidates()`
      里，每夜重查。线上 6 个站因此每夜被查 3 轮、36+ 请求、零信息，
      连着好几天一字不差。判据有终点、`没结论` 没有终点，
      这和 11-06 的「学会→判死→再学」是同一个母题。
    ⚠ 限速（站点自己的"搜索间隔 N 秒"）**不许**记在这里 —— 那是我们
      打太快，不是站的问题（`judge_by_control` 会回 `throttled`）。
    """
    h = (host or "").strip().lower()
    with _lock:
        cur = _load()["sites"].get(h)
        if not isinstance(cur, dict):
            return 0
        cur["reverify_miss"] = int(cur.get("reverify_miss") or 0) + 1
        cur["reverify_miss_at"] = _now()
        global _dirty
        _dirty = True
        _maybe_save()
        return int(cur["reverify_miss"])


def clear_reverify_miss(host: str) -> None:
    """复核拿到结论（判真）→ 连续次数清零。"""
    h = (host or "").strip().lower()
    with _lock:
        cur = _load()["sites"].get(h)
        if not isinstance(cur, dict):
            return
        if cur.get("reverify_miss"):
            cur["reverify_miss"] = 0
            global _dirty
            _dirty = True
            _maybe_save()


def learn_tries(site: dict) -> int:
    """这个站**在当前学习器版本下**失败过几次。"""
    if int(site.get("search_fail_ver") or 0) != LEARN_VER:
        return 0
    return int(site.get("search_fail") or 0)


def reverify_candidates() -> list[str]:
    """有搜索模板、但那是**旧版学习器**学出来的站 —— 需要复核一遍。

    为什么必须有这条：旧判据只问"这一页像不像结果页"，不问"结果是不是由
    关键词筛出来的"。实测线上 21 个已学模板里 9 个是假的（站点根本不认
    那个参数，照常吐首页/分类页）。这批假模板已经写进库里了，
    光把学习器改好**清不掉它们** —— 它们带着 `search_tpl` 蹲在那里，
    每次搜索都会被打一遍，还把"综合 N 站"这个数字撑大。
    所以要有"按版本挑出来复核"的入口，见 `discovery.reverify_sites()`。
    """
    out: list[str] = []
    for host, s in sites().items():
        if not isinstance(s, dict):
            continue
        if not (s.get("search_tpl") or "").strip():
            continue
        if int(s.get("search_ver") or 0) >= LEARN_VER:
            continue
        out.append(host)
    return sorted(out)


# 书名后面常见的"尾巴"。来源库里 `title` 存的是**页面标题**（`<title>`），
# 所以长这样：`药鼎仙途最新章节列表` / `《神通者》-天蚕土豆-章节目录` /
# `欢迎进入梦魇直播间笔趣阁`。拿这种串当探测词去搜站内搜索，**一搜一个空**，
# 于是明明有搜索接口的站也会被判成"学不会"。
# 实测（2026-10-21，29 个站演练）：探测词全是这种脏标题，只学会 3 个。
_TITLE_JUNK = (
    "最新章节列表", "最新章节", "章节目录", "章节列表", "全文阅读", "全文免费阅读",
    "无弹窗", "免费阅读", "免费全文阅读", "在线阅读", "笔趣阁", "小说阅读网",
    "小说", "阅读", "全文", "目录", "列表",
)
_TITLE_SEP_RE = re.compile(r"[-_|—–~·:：,，/\\]|\s{2,}")


def clean_book_title(title: str) -> str:
    """把页面标题收拾成**能拿去搜**的书名。收拾不出来就回空串。"""
    t = (title or "").strip()
    if not t:
        return ""
    t = t.replace("《", "").replace("》", "").replace("〈", "").replace("〉", "")
    # 页面标题常常是「书名 - 作者 - 站点」，取第一段就是书名
    head = _TITLE_SEP_RE.split(t, 1)[0].strip()
    if len(head) >= 2:
        t = head
    # 反复剥尾巴（"…最新章节列表笔趣阁"要剥两层）
    changed = True
    while changed:
        changed = False
        for junk in _TITLE_JUNK:
            if t.endswith(junk) and len(t) > len(junk) + 1:
                t = t[: -len(junk)].strip()
                changed = True
            elif t.startswith(junk) and len(t) > len(junk) + 1:
                t = t[len(junk):].strip()
                changed = True
    t = t.strip(" -_|—–~·:：,，/\\!！?？")
    # 太短/只剩符号的不要（"活着"两个字是合法书名，所以门槛是 2）
    if len(t) < 2:
        return ""
    if not re.search(r"[\u4e00-\u9fffA-Za-z]", t):
        return ""
    return t[:40]


def probe_title(host: str) -> str:
    """这个站上**确实有**的一本书的书名 —— 学站时拿它当探测词。

    为什么不能随口用「小说」或"这次搜的书名"当探测词：
      · 用「小说」：搜出来的是一堆书名里不含"小说"的书，没法判断相关性；
      · 用"这次搜的书名"：这本书可能根本**不在这站上**（它是从别的站搜来的），
        于是这站明明有搜索接口，也会因为"搜不到"被记成学不会。
    拿站上真实的书名去探，才既搜得到、又对得上。

    ⚠ 必须过 `clean_book_title()` —— 库里的 `title` 是页面标题，
      直接拿去搜基本必空（实测踩过，见 `_TITLE_JUNK` 的注释）。
      另外要排除"书名其实就是本站站名"的记录（那是抓页面标题时抓成了站名）。
    """
    h = (host or "").strip().lower()
    if not h:
        return ""
    label = site_label(h)
    best, best_ok = "", -1
    for b in books().values():
        if not isinstance(b, dict):
            continue
        if (b.get("host") or "").strip().lower() != h:
            continue
        t = clean_book_title(str(b.get("title") or ""))
        if not t or t == label or t == h:
            continue
        ok = int(b.get("ok") or 0)
        if ok > best_ok:
            best, best_ok = t, ok
    return best


def clear_search_tpl(host: str, *, why: str = "") -> bool:
    """把一个**验证不成立**的搜索模板撤掉。返回是否真的撤掉了。

    ⚠ 键必须写 `""` 而不是 `pop` —— 落盘走 `_merge()`，内存里没有的键
      会从盘上复活（和 `note_book(note="")` 同一个坑，见那里的注释）。

    `search_fail` 同时 +1 并盖版本号：撤掉之后这个站会回到"待学"队列，
    但不会立刻又被学一遍（要等 `SEARCH_LEARN_MAX_TRIES` 用完）。
    """
    h = (host or "").strip().lower()
    if not h:
        return False
    with _lock:
        db = _load()
        cur = db["sites"].get(h)
        if not isinstance(cur, dict) or not (cur.get("search_tpl") or "").strip():
            return False
        cur["search_tpl"] = ""
        cur["search_enc"] = ""
        cur["search_body"] = {}
        cur["search_ver"] = 0
        cur["search_fail"] = int(cur.get("search_fail") or 0) + 1
        cur["search_fail_ver"] = LEARN_VER
        if why:
            cur["search_fail_why"] = why[:60]
        # ⚠ 站级账：**撤模板也算这个站被判死一次**（2026-11-11）。
        #   这是「学会 → 判死 → 再学」的第二条入口，11-06 的闸门漏了它：
        #   当时只让 `note_search_result()` 的「连续 3 次不是搜索页」记
        #   `tpl_dead`，而夜间复核判假走的是**这里** —— 清了模板、
        #   `search_fail` 记 1，然后下一轮 `save_search_tpl()` 又把它清零，
        #   于是 `TPL_DEAD_MAX` 永远够不到。
        #   线上实证：`www.hgcha.com` 11-09/10/11 三晚，每晚
        #   03:18 学会 → 03:18:41 复核判假撤掉 → 03:39 再学会 → 再撤，
        #   一晚上三轮，`tpl_dead` 这个键从头到尾没出现过。
        #   `search_fail` 说的是"这份模板学了几次没学会"（换模板就重记），
        #   `tpl_dead` 说的是"这个站的搜索页对我们有没有用"（换模板不改变）。
        # ⚠ 2026-11-12：+1 的动作收进 `note_tpl_dead()`，因为它现在要同时写
        #   站条目和**不随删站消失的台账**（ddbiqvge 每晚"删站→重学"就是这么来的）。
        _dead_n = note_tpl_dead(h, why=why or "复核判假")
        logger.info("撤掉搜索模板 %s（%s）—— 该站累计被判死 %d 次%s",
                    h, (why or "-")[:40], _dead_n,
                    "（已到上限：%d 天内不再为它花学站预算）"
                    % (TPL_DEAD_COOLDOWN // 86400) if _dead_n >= TPL_DEAD_MAX else "")
        cur["updated"] = _now()
        global _dirty
        _dirty = True
        _maybe_save()
        return True


def site_label(host: str) -> str:
    """给一个 host，返回**给人看**的站名；没学到就退回 host。

    界面上「来自 落霞读书」比「来自 www.luoxiaks.net」好认太多。
    早先发现流程拿 host 本身当过占位名，那种值等同于没有 —— 一并挡掉。
    """
    host = (host or "").strip().lower()
    if not host:
        return ""
    name = str(known_site(host).get("name") or "").strip()
    if not name or name.lower() in (host, host.removeprefix("www.")):
        return host
    return name


def learn_candidates() -> list[str]:
    """**值得**花预算去学站内搜索的站（按"最可能学会"排前面）。

    ⚠ 为什么不能直接用 `should_try_learn()` 的全集：它只问「有没有模板 /
    有没有放弃过」，**不问这个站是不是还活着、是不是小说站**。线上实测
    拿它当清单跑批量学习，12 个目标里混进了
    `www.kugou.com`（音乐）、`wulin2.games.wanmei.com`（游戏）、
    `mzh.moegirl.org.cn`（萌娘百科）、`www.chagushici.com`（诗词）——
    每个都要花首页抓取 + 最多 6 次爆破，**真正的小说站反而排不上队**。
    学完了也没用：非小说站学到的搜索接口永远不会出现在搜书结果里。

    所以这里加两道筛：① `is_healthy()`（已经判死的不学）
    ② `_is_offtopic_site` / `_is_video_site`（分类都不对的，活着也不学）。

    排序理由：**已经成功抓到过目录的站优先**（`toc_tpl` 在）——
    它证明过「这个站能给整本书」，学会了搜索就是直接变可用源；
    只 ok 过几次的站次之。同档内按成功次数降序。

    ⚠ 排序**就是**筛选：一批只跑得完十几个站（`_LEARN_BUDGET_MAX=120s`），
    而线上有 92 个待学站。所以"谁排前面"直接决定"这轮学的是不是有用的站"。
    实测：70 个没有 `toc_tpl` 的站里混着企查查 / 酷狗音乐 / 豆包漫画 /
    wikiwand / 大英百科 / 船艇网 —— 它们永远学不出能用的搜索，但只要
    排在真小说站前面，就要白花一次预算。现在用「有书页证据 > 有目录模板 >
    历史成功数」三级排序，这 42 个已证明能读整本书的站稳稳排在最前。
    """
    book_hosts = {
        (b.get("host") or "").strip().lower()
        for b in books().values() if isinstance(b, dict)
    }
    out: list[tuple[int, int, int, str]] = []
    for host, site in sites().items():
        if not isinstance(site, dict):
            continue
        if not should_try_learn(host):
            continue
        if not is_healthy(site):
            continue
        if _is_offtopic_site(host, site) or _is_video_site(host, site):
            continue
        has_book = 1 if host in book_hosts else 0
        has_toc = 1 if (site.get("toc_tpl") or "").strip() else 0
        out.append((-has_book, -has_toc, -int(site.get("ok") or 0), host))
    return [h for _, _, _, h in sorted(out)]


def is_healthy(site: dict) -> bool:
    """一个站点还算不算「能用」。

    ⚠ 改动（本轮）：计入了两件事，它们各自都在真实数据上验证过影响面。

    ① **`offtopic_blocked` 也要否**（原来只查 `video_blocked`）。
       `_scrub()` 早就给非小说站打了 `offtopic_blocked` 并置 `ok=0`，
       但 `is_healthy` 不看这个旗标 —— 于是那些站只要**历史上攒过 ok**
       （实测 `www.kancloud.cn` ok=32），`fail > ok*2` 就不成立，**又活回来**。
       修完实测：正确否掉 16 个（腾讯云/有道翻译/爱词霸/博客园/DeepL/
       森海塞尔商城/小红书/SVG 工具站/文档站…），**逐个人工核实全部该否**。

    ② **有 `search_tpl` 的站在比值判据上放宽**（只计 `fail_down`）。
       「能不能拿关键词搜到这个站」和「我们抓某本书正文时猜没猜对路径」
       是两件事，但它们被混在同一个 `fail` 桶里 —— 结果是可搜源
       被"猜错路径"慢慢拖死。实测被误杀的两个：
         · `www.tadu.com`   ok=39 fail=79（**只超阈值 1**），
                            实测 HTTP 200 / 45KB，站活得好好的；
         · `www.biqugela.cc` ok=6 fail=15
       两者 `fail_down` 都是 **0** —— 从没有过网络层失败，纯粹是抓法问题。
       放宽后 `sites_searchable` 从 **1 → 3**，且**零非小说站混入**。
       （判据仍守住底线：`fail_down` 高的一样否，非小说站一样否。）
    """
    if not site:
        return False
    # 被判为影视站 / 非小说站的，一律不健康 —— 这条要放在最前面，
    # 因为下面的计数判据在「它恰好最近访问成功」时可能放行它。
    if site.get("video_blocked") or site.get("offtopic_blocked"):
        return False
    ok = int(site.get("ok", 0))
    fail = int(site.get("fail", 0))
    if ok == 0 and fail >= UNHEALTHY_FAILS:
        return False
    down = int(site.get("fail_down") or 0)
    # 真正挂掉的：**网络层**失败多，且压过成功次数 —— 一律否。
    # 用 fail_down 而不是混装的 fail：混装桶里"我们自己猜错路径"也算失败，
    # 拿它判站是冤枉（见上面 ② 的实测）。
    if down >= 3 and down > ok * 2:
        return False
    # 可搜源（学过站内搜索接口）只要没被网络层失败压死就保留 ——
    # 它能搜，就是 L 源的资产，不该因为抓某本书时猜错路径被丢掉。
    if (site.get("search_tpl") or "").strip():
        return True
    # 其余站维持原比值判据（混装 fail 也认 —— 保守，避免放过未知的新站）
    if fail >= 3 and fail > ok * 2:
        return False
    return True


def worth_recheck(site: dict) -> bool:
    """这个被判死的站，**值不值得再打开一次**（2026-11-21）。

    为什么要有它：`is_healthy()` 是一条**只进不出**的判据 ——
    越线之后，`_verify()` 见到它就 `return None`，一个请求都不发。
    于是「被判死」等于「永远拿不到下一次机会」，而它当初凭什么被判死，
    恰恰有一半是**我们自己的解析没认出来**。

    今天的第一例（线上 + 真机复现）：
      `www.tyshu.cc` 是《乡土中国》的真书目页（15 篇、地址连续），
      但那一页既不写「目录」，标题也不叫「第N章」→ 三次 `FAIL_SHAPE`
      → 永久跳过。书在那里，用户搜不到。

    所以这里把「谁判死的原因」分开看：
      · 失败里**有网络层失败**（`fail_down>0`）→ 站真的连不上，不值得复核；
      · 被判成影视站 / 非小说站 → 是我们**主动否决**的，不值得复核；
      · 失败**只在「形状」上**（页打开了、只是没认出目录）→ 值得复核，
        因为那正是"我们可能判错了"的那一类。

    ⚠ 它只是"值得"，不是"一定做"：`discovery._verify()` 每轮最多放一个进来，
      而且只在**活候选几乎没有**的时候（见 `RECHECK_MAX_LIVE`）——
      核一个候选要占一个并发槽和最多 10 秒，不能拿它换掉有希望的候选。
    """
    if not site:
        return False
    if site.get("video_blocked") or site.get("offtopic_blocked"):
        return False
    if int(site.get("fail_down") or 0) > 0:
        return False
    if int(site.get("fail_shape") or 0) <= 0:
        return False
    return True


def note_recheck_ok(host: str) -> int:
    """复核成功之后，把「形状失败」那笔账**结掉**。返回原本记了几次。

    为什么不是简单 `ok += 1`（2026-11-21）：
      `www.tyshu.cc` 的《乡土中国》有 17 篇真目录，我们三次没认出来
      （`fail_shape=3`、`ok=0`）→ 判死。今天认出来了、也核实成功了，
      但 `ok=1 / fail=4` 仍然 `fail > ok*2` → **还是死的**。
      于是「复核」变成了每轮都要重花 10 秒的常设开支，
      而且下一轮若撞上反爬，它就再记一笔形状失败 —— 越试越死。

      `FAIL_SHAPE` 的含义是「**我们**在这一页上没认出目录」，不是「站不行」。
      既然刚在这一站上认出来了，那些旧账就是**判据自己的错**，该结。
      这和 11-06「计数被谁清零」不是一回事：那里清的是「放弃门槛」，
      清了就等于永不放弃；这里清的是「我们判错的次数」，清完还有
      `ok` 兜着，站再坏三次照样会被重新判死。

    ⚠ 只清 `fail_shape`，且**同步扣减**混装桶 `fail` —— 只清分桶不扣总数，
      健康判据读的是 `fail`，账就结不掉（两套口径漂移，11-17 吃过一次）。
      `fail_down` / `fail_video` 一概不碰：那不是我们的错。
    """
    host = (host or "").strip().lower()
    if not host:
        return 0
    with _lock:
        db = _load()
        cur = db["sites"].get(host)
        if not cur:
            return 0
        n = int(cur.get("fail_shape") or 0)
        if n <= 0:
            return 0
        cur["fail_shape"] = 0
        cur["fail"] = max(0, int(cur.get("fail") or 0) - n)
        cur["recheck_ok_at"] = _now()
        global _dirty
        _dirty = True
        _maybe_save()
    logger.info("站点评级: 复核成功，结掉 %s 的 %d 次「不是目录」（那是我方判据的错）",
                host, n)
    return n


def is_searchable(site: dict) -> bool:
    """这个站现在**能不能直接站内搜** —— 全项目唯一判据。

    ⚠ 为什么必须收敛到一处（线上实测抓到的口径漂移）：
      以前「可搜源」有两套口径 ——
        · `stats()["sites_searchable"]` 数的是「健康 **且** 有 search_tpl」
        · `/api/registry` 每项给界面的 `searchable` 只看「有没有 search_tpl」
      实测差了一倍（3 vs 6），多出来的三个
      （`www.xizids.com` / `big5.cctv.com` / `350.ooo`）**都已经被判为不健康**。
      于是同一句「有 N 个可搜源」，看总览是 3、按站点列表数是 6，
      用户没法知道该信哪个 —— 更糟的是**坏站被算进了资产**。
      两处各写一遍判据就一定会再漂，所以只留这一个函数。

    2026-10-21 又补了一条：模板**必须真的能把关键词带出去**。
    14 个"可搜源"里有 6 个的模板是 `/search.php` `/search` `/search.html`
    这类**不带 `{kw}` 占位**的路径 —— `build_url()` 只做 `{kw}` 替换，
    没有占位就等于关键词没发给站点，打开的是搜索页/首页（那儿本来就有一堆书），
    所以验证时"数到十几条链接"也判真。详见 `sitelearn.tpl_carries_kw`。
    ⚠ 判据仍然只在这一处 —— 界面、总览、扇出、复核全都调它。
    ⚠ 「搜不出东西」不在这里判：到顶那一刻模板已经在 `note_search_result()`
      里被清空了，`has_search_tpl()` 自然返回 False。再加一条
      `search_shape >= MAX` 是**冗余**的（反证实测：把它改成恒假，全部测试
      照样绿）—— 冗余判据还会带来真危害：重学出新模板后计数若没清零，
      新模板会被立刻挡死。所以这里只留一条真实生效的判据。

    2026-12-08 再加一条：**最近答不出搜索的站要停用**（`search_parked`）。
    这与上面那句不矛盾：`search_shape` 说的是"模板认不认词"，`search_bad`
    说的是"这个站还能不能在我们的 5 秒里开口" —— 403、连不上、8 秒才回，
    三种都在允许的模板下发生，`has_search_tpl` 一条都拦不住。

    2026-12-24 再加一条：**整站只搜不可读的站退池**（`site_content_gated`）。
    塔读那种「搜索/目录都正常、正文每本都登录墙」的站，`is_healthy` 的
    成功计数反而被目录撑高 —— 只有抽样判假的站级账说得出它为什么该离开。
    """
    return (has_search_tpl(site) and _tpl_can_search(site)
            and is_healthy(site) and not search_parked(site)
            and not site_content_gated(site))


def _tpl_can_search(site: dict) -> bool:
    """库里的模板是不是一个"真能带关键词出去"的搜索接口。

    单独拿出来是为了让 `is_searchable` 的注释说清一件事：
    「学过模板」和「模板能搜」是两件事，中间差的就是这个函数。
    """
    from .sitelearn import tpl_carries_kw   # 函数内 import：registry 不反向依赖上层

    return tpl_carries_kw((site.get("search_tpl") or "").strip(),
                          method=(site.get("search_method") or "get"),
                          body=site.get("search_body"))


def has_search_tpl(site: dict) -> bool:
    """有没有学过站内搜索接口（**不管站还健不健康**）—— 只给诊断用。

    界面该说「能搜」= `is_searchable`；这个只用来区分
    「模板压根没学过」和「模板有、但站已经不行了」——
    两者的修法完全不同（前者去学站，后者去清库/换域名）。
    """
    return bool((site.get("search_tpl") or "").strip())


def forget_site(host: str) -> bool:
    host = (host or "").strip().lower()
    with _lock:
        db = _load()
        hit = db["sites"].pop(host, None) is not None
        if hit:
            _tomb["sites"].add(host)
            global _dirty
            _dirty = True
            _maybe_save()
        return hit


def site_fault_breakdown() -> dict:
    """按**失败原因**统计各站，给「定期排查坏源」用。**只读，不动任何数据。**

    为什么需要它（而不是继续用 is_healthy）：
      `is_healthy` 看的是混装的 `fail` 总数比 —— 分不清"站挂了"和
      "我们这次抓法不对"。这里只看 `fail_down`（网络层失败），
      那才是"站点可能真的坏了"的证据。

    返回值：
      {
        "suspects": [ {host, down, ok, last_why, healthy}, ... ],  # down 多、ok 少
        "victims":  [ {host, shape, empty, gated, ok}, ... ],     # 失败多但都是抓法问题
        "no_data":  int,     # 一次都没记过 fail_* 的站（分类之前的老数据）
      }

    ⚠ 刻意**不自动清理**：这个函数只报告。删数据是 `prune` 的事，
      而"哪些算坏源"的阈值需要先拿真实数据校准（见 fail_* 为什么不改判定）。
    """
    # ⚠ 变量名别叫 `sites` —— 会把下面的模块函数 `sites()` 遮蔽掉，
    #    报 UnboundLocalError（本函数第一版就是这么挂的）。
    all_sites = sites()
    suspects, victims = [], []
    no_data = 0
    for host, s in all_sites.items():
        down = int(s.get("fail_down") or 0)
        ok = int(s.get("ok") or 0)
        shape = int(s.get("fail_shape") or 0)
        empty = int(s.get("fail_empty") or 0)
        gated = int(s.get("fail_gated") or 0)
        video = int(s.get("fail_video") or 0)
        if not any((down, shape, empty, gated, video)):
            # 分类之前的老记录：只有混装的 fail，没有 fail_*
            if int(s.get("fail") or 0):
                no_data += 1
            continue
        # 判据：网络层失败数 ≥ 2 且多于成功数 —— 说明它不是偶尔抽风
        if down >= 2 and down > ok:
            suspects.append({
                "host": host, "name": s.get("name") or host,
                "down": down, "ok": ok,
                "last_why": s.get("fail_last_why") or "",
                "healthy": is_healthy(s),
            })
        elif (shape + empty + gated) > down and ok > 0:
            # 失败基本都是"抓法不对"（形态/搜不出/要登录），而站还能成功
            # → 站是好的，是模板/启发式要修。这类**不该**被当坏源清掉。
            victims.append({
                "host": host, "name": s.get("name") or host,
                "shape": shape, "empty": empty, "gated": gated, "ok": ok,
            })
    suspects.sort(key=lambda x: (-x["down"], x["host"]))
    victims.sort(key=lambda x: -(x["shape"] + x["empty"] + x["gated"]))
    return {"suspects": suspects, "victims": victims, "no_data": no_data}


# ---------------------------------------------------------------------------
# 书
# ---------------------------------------------------------------------------
def _is_search_page_url(url: str) -> bool:
    """这条 URL 是站内搜索/聚合页吗？—— **委托** `websearch._is_search_page`。

    ⚠ 判据只许有一份（2026-12-13）。12-07 把"聚合页不能占候选名额"的判据
      装在了 `websearch._add()` 上，而这条 URL 早就在**来源库**里躺着
      （`fanqienovel.com/keyword/7340416196564551731`，`ok=9`、33 章，
       标题「遥远的救世主原著免费 相关帖子」）。联网那条路剔干净了，
       库这条路原样把它交回来 —— 同一个判据装在两个入口中的一个上，
       等于没装（11-06 母题）。这里不复制实现，只做委托：
       改口径只需要改 `websearch._is_search_page` 一处。
    """
    from .websearch import _is_search_page

    return _is_search_page(url)


def note_book(
    url: str,
    *,
    title: str = "",
    author: str = "",
    intro: str = "",
    host: str = "",
    chapters: int = 0,
    note: Optional[str] = None,
    ok: bool = True,
) -> None:
    r"""把一本「联网发现」的书记下来。

    `note` 是**三态**，别把它简化成字符串默认值：

      None（缺省） = 「这次调用不评价目录完整性」→ **不动**已有的 note
      ""           = 「这次查过，目录是完整的」→ **清掉**已有的 note
      "非空串"      = 「这次查过，目录只拿到一部分」→ 写上原因

    ⚠ 为什么必须区分 None 和 ""：写这句话的调用方有两类 ——
    体检（`discovery._check_book`，真的去抓过目录、有资格下结论）和
    顺手记录（`web.py` 的抓正文成功、`discovery` 的失败记账，**没看目录**）。
    如果 "" 和 None 一个语义，第二类调用就会把第一类刚写下的
    「目录可能不全」**顺手擦掉** —— 于是那条警告在库里的存在时间取决于
    调用顺序，而不是取决于目录到底全不全。

    ⚠ 反过来同样要防：**目录后来变全了，警告必须能消失**。
    只写不清（`if note:` 那种写法）的话，一条过早写下的警告会永远挂在
    那本书上，用户看到的是一个早就修好的假问题。所以体检那条路
    每次都把结论（哪怕是空串）交上来。
    """
    url = (url or "").strip()
    if not url:
        return
    if _is_search_page_url(url):
        # 收录侧就挡住（2026-12-13）。不挡住的话，这条"书"会被 `find_books()`
        # 当成真书页交回候选池：它标题里带全书名，`score()` 给满分，
        # `rank()` 认为"已经找到高分结果"不再凑数 —— 唯一名额被一条 404 占走，
        # 日志写 `候选=1 成书=1` 读起来像"找到了"，用户一个字都读不到。
        # 收手可以，不许沉默：点名 + 落事件，复盘时能看见"谁被婉拒"。
        log_event(logger, "book.reject", 地址=url[:90],
                  标题=(title or "")[:30], 理由="搜索/聚合页（开不出目录）")
        return
    with _lock:
        db = _load()
        cur = db["books"].setdefault(url, {})
        if title:
            cur["title"] = title[:80]
        if author and not cur.get("author"):
            cur["author"] = author[:40]
        if intro and not cur.get("intro"):
            cur["intro"] = intro[:200]
        if host:
            cur["host"] = host
        if chapters:
            cur["chapters"] = int(chapters)
        if note is not None:
            # ⚠ 清掉警告时必须写**空串**，不能 `pop` 掉这个键。
            #   落盘走 `_merge()`，它对同一个键是「先取盘上那份、再用内存那份
            #   逐个键覆盖」，而**内存那份没有这个键时不会覆盖** ——
            #   于是 `pop` 掉的 note 会在合并时从盘上复活，
            #   用户看到的警告永远撤不掉（"目录其实已经修好了"也撤不掉）。
            #   写空串就落在"覆盖"这一侧，合并之后仍然是空的。
            cur["note"] = note[:120]
        if ok:
            cur["ok"] = int(cur.get("ok", 0)) + 1
            cur["last_ok"] = _now()
            # 成功一次就清零 —— 判据问的是"**连续**失败"，不是"历史失败"。
            # 不清零的话，几个月前那 3 笔旧账会把一本刚修好的书永远挡在外面。
            cur["fail_streak"] = 0
        else:
            cur["fail"] = int(cur.get("fail", 0)) + 1
            cur["fail_streak"] = int(cur.get("fail_streak", 0)) + 1
        if "first_seen" not in cur:
            cur["first_seen"] = _now()
        cur["last_check"] = _now()
        global _dirty
        _dirty = True
        _maybe_save()


def known_book(url: str) -> dict:
    with _lock:
        return dict(_load()["books"].get((url or "").strip()) or {})


def books() -> dict:
    with _lock:
        return {k: dict(v) for k, v in _load()["books"].items()}


def healthy_books() -> dict:
    return {u: b for u, b in books().items() if is_book_healthy(b)}


def is_book_healthy(book: dict) -> bool:
    if not book:
        return False
    # 影视站的书一律不健康（同 is_healthy）
    if book.get("video_blocked"):
        return False
    # 连续失败到底就摘掉 —— 与下面的终身比值**两回事**（2026-12-13）：
    # 比值问"这条地址长期表现如何"，连续失败问"它现在还活着吗"。
    # 一条 404 的地址，历史 ok 再多也开不出目录。
    if int(book.get("fail_streak", 0) or 0) >= BOOK_FAIL_STREAK_MAX:
        return False
    ok = int(book.get("ok", 0))
    fail = int(book.get("fail", 0))
    if ok == 0 and fail >= UNHEALTHY_FAILS:
        return False
    if fail >= 3 and fail > ok * 2:
        return False
    return True


def forget_book(url: str) -> bool:
    url = (url or "").strip()
    with _lock:
        db = _load()
        hit = db["books"].pop(url, None) is not None
        if hit:
            _tomb["books"].add(url)
            global _dirty
            _dirty = True
            _maybe_save()
        return hit


# ---------------------------------------------------------------------------
# 查书：从本地库里找匹配的书
# ---------------------------------------------------------------------------
_TITLE_NOISE = re.compile(r"[\s\u3000《》〈〉“”‘’'\"()（）\[\]【】:：;；,，.。!！?？·、\-—_~～|/\\]+")


def _norm(s: str) -> str:
    return _TITLE_NOISE.sub("", (s or "")).lower()


def find_books(keyword: str, *, limit: int = 10) -> list[dict]:
    """在库里找和关键词对得上的书。

    排序：书名完全相等 > 包含关键词 > 其它。同分的按健康度和章节数。
    只返回**健康**的条目。
    """
    kw = _norm(keyword)
    if not kw:
        return []
    out: list[tuple[tuple, str, dict]] = []
    stale_pages = 0
    for url, b in books().items():
        if not is_book_healthy(b):
            continue
        # 读侧也要挡（2026-12-13）：写入侧今天是新装的闸门，而库里已经躺着
        # 12-07 之前收录的聚合页 —— 只装写入侧 = 老数据天天照旧占名额。
        # 挡住要留痕（数字 + 一个例子），否则"候选怎么少了一条"又只能靠猜。
        if _is_search_page_url(url):
            stale_pages += 1
            continue
        t = _norm(b.get("title", ""))
        if not t:
            continue
        if t == kw:
            rank = 0
        elif kw in t or t in kw:
            rank = 1
        else:
            continue
        out.append(((rank, -int(b.get("chapters", 0)), -int(b.get("ok", 0))), url, b))
    if stale_pages:
        logger.info("来源库跳过搜索/聚合页 %d 条（历史脏数据，开不出目录）",
                    stale_pages)
    out.sort(key=lambda x: x[0])
    res = []
    for _k, url, b in out[:limit]:
        item = dict(b)
        item["url"] = url
        res.append(item)
    return res


# ---------------------------------------------------------------------------
# 统计 / 健康筛选
# ---------------------------------------------------------------------------
def stats() -> dict:
    with _lock:
        db = _load()
        s_all, b_all = db["sites"], db["books"]
        s_ok = sum(1 for s in s_all.values() if is_healthy(s))
        b_ok = sum(1 for b in b_all.values() if is_book_healthy(b))
        by_host: dict[str, int] = {}
        for b in b_all.values():
            h = b.get("host", "")
            if h:
                by_host[h] = by_host.get(h, 0) + 1
        top = sorted(by_host.items(), key=lambda kv: -kv[1])[:8]
        # 「可搜源」的统计一并给出来 —— 界面用来说明 L 源到底长了多少。
        # ⚠ 判据走 `is_searchable()`，和 `/api/registry` 每项那个旗标**同一个函数**；
        #   两处各写一遍就会出现「总览说 3、列表数出 6」这种没法解释的差。
        searchable = sum(1 for s in s_all.values() if is_searchable(s))
        gated = sum(1 for s in s_all.values() if site_content_gated(s))
        return {
            "sites": len(s_all),
            "sites_ok": s_ok,
            "sites_searchable": searchable,
            "sites_content_gated": gated,
            "books": len(b_all),
            "books_ok": b_ok,
            "top_sites": [{"host": h, "books": n} for h, n in top],
            "path": str(_DB),
        }


def dead() -> dict:
    """列出不健康的站点和书（给「定期筛选」用）。"""
    with _lock:
        db = _load()
        return {
            "sites": {h: s for h, s in db["sites"].items() if not is_healthy(s)},
            "books": {u: b for u, b in db["books"].items() if not is_book_healthy(b)},
        }


def prune(*, only_dead: bool = True, confirm: bool = False) -> dict:
    """清理来源库。

    only_dead=True（默认）只清不健康的；
    only_dead=False 会清空整库 —— 这种操作**必须**显式传 confirm=True，
    否则直接报错拒绝。

    为什么要这道闸：`prune(only_dead=False)` 是唯一一个「一次调用能删光全库」
    的入口，而它曾经被测试脚本顺手调过一次，把生产库里攒的站点全清了
    （见 README「来源库」一节）。默认参数越危险，越要让人打出来。
    返回被清掉的条数。
    """
    if not only_dead and not confirm:
        raise ValueError("清空整个来源库需要 confirm=True")
    with _lock:
        db = _load()
        if not only_dead:
            n_s, n_b = len(db["sites"]), len(db["books"])
            _tomb["sites"].update(db["sites"])
            _tomb["books"].update(db["books"])
            db["sites"], db["books"] = {}, {}
        else:
            n_s = n_b = 0
            for h in [h for h, s in db["sites"].items() if not is_healthy(s)]:
                db["sites"].pop(h, None)
                _tomb["sites"].add(h)
                n_s += 1
            for u in [u for u, b in db["books"].items() if not is_book_healthy(b)]:
                db["books"].pop(u, None)
                _tomb["books"].add(u)
                n_b += 1
        if n_s or n_b:
            global _dirty
            _dirty = True
        _save(force=True)
        return {"sites_removed": n_s, "books_removed": n_b}
