"""热门榜单：从已适配的小说站抓「点击/推荐/收藏」这类榜单。

为什么做这个
------------
「发现」页原本只能靠书名去搜 —— 你得先知道想读什么。但很多时候人
只是想「看看有什么好看的」。榜单正好填这个空缺：别人已经替你筛过一遍了。

数据源怎么选的（2026-10-11 首次、2026-10-15 扩到多源）
------------------------------------------------------
来源库里当时有 9 个站点，逐个探过：

  ✅ **384g.com** —— 榜单数据最全：`<table id="rankinglist">` 是干净的结构化
     表格，字段有 书名 / 最新章节 / 作者 / 字数 / 更新时间 / 连载状态，
     而且 10 个榜页（总点击 / 月点击 / 总推荐 / 总收藏 / 总字数…）
     **排名各不相同** —— 是真榜单，不是同一张列表换个标题。
     唯一要注意的是编码是 **GBK**。
     ⚠ 但"有 10 个榜页"不等于"10 个都能用"：月点击 / 周点击是**空壳页**
       （HTTP 200、4471 字节、0 条），总字数榜是按一列**自相矛盾的字数**
       排的（见下面 SUPPORTED 那段）。真要加类目，先抓一页数条数。

  ❌ **xbqg5200.com** —— 曾经是 `/top.html`（`li.list-group-item`，54 条，
     书名带 `[玄幻]` 分类前缀）。**2026-10-22 又一轮线上实测：整站被
     JS 挑战墙拦住了** —— `/top.html` 和 `/` 都 302 到
     `/GE/CC/VALIDATOR?key=…`（带时间戳的一次性验证页），站内搜那边一直是
     403。解析器（`parse_xbqg5200`）和它的样本测试都留着，哪天撤墙一行就能接回来，
     但**来源声明必须摘掉**：声明一个永远 0 条的站，页脚"综合 5 个站"就是
     在撒谎，而且每轮刷新都要为它白花一次请求。
     判据见 `test_ranks.py` S 段「被挑战墙拦住的站不许声明」。

  ✅ **xbiquge.info** —— `/top/`（总榜）、`/top/week_0_1.html`（周榜）…
     每本是一个 `<dd><h3>` 块 + 若干 `<dd class="book_other">` 行，
     带 作者 / 状态 / 更新时间 / 最新章节。**周榜 384g 上是空的，这里有人做。**

  ✅ **luoxiaks.net**（落霞读书）—— `<li class="hot-book2">` 里带书名和作者。
     字段比 384g 少（没有字数、状态），但能在 384g 抽风时兜底。

  ❌ 29zw / tadu / qidian —— 没有稳定的榜单页，或首页是 JS 渲染（HTML 抓不到东西）
  ❌ wyshu / kunnu8 —— 主页上"榜"字只出现在书名里，没有榜单页

⚠ **单一来源 = 只有一家站的书。** 这正是最初版本的毛病：所有标签看着
  不一样，点开全是 384g 那一份 —— 用户翻到底也只看过一家站。所以现在
  每类榜单可以挂**多个来源**（`_SOURCES` 表里按 kind 声明），并且必须
  **按来源交错**（round-robin）合并，见 `_interleave()`。

⚠⚠ **2026-10-22 线上实测：这功能当时仍然是假的。** 逐类数
  `cache/ranks.json` 里的 `source` 集合 —— 7 类里有 **6 类只有一个元素**
  （`384g`）。声明写了 4 家，实际只有 1 家出力，页脚照旧写"综合 4 个站点"。
  原因不是交错写错，而是**别的来源根本没有这几类榜**：
  · xbqg5200 首页 502（服务器自己坏了）、luoxiaks 只有一张综合榜、
  · xbiquge 只有总榜/周榜，没有"字数/推荐/最近更新"。
  这一轮补的是**真能抓到内容**的两个站：
  · **hodei.net/paihang.html** —— 一个页面 10 个榜单块，实测有真数据的 5 类
    （总点击 / 月点击 / 周点击 / 收藏数 / 入库时间），解析要注意的坑见 `parse_hodei`。
  · **xbiquge.info 的 `/lastupdate/` 与 `/lastpost/`** —— 不是榜单页，是列表页，
    但 HTML 结构与 `/top/` 完全一致，直接复用 `parse_xbiquge`。

⚠ **再一轮（2026-10-22 晚）线上实测：还漏了两件事。**
  ① 落霞读书只用了 `/top.html`，而站点导航里「总排行榜」其实是
     `/rank/allvisit/` —— 前者是热门混排（首条《情欲超市全集》，夹成人向书名），
     抓错了页等于挂了个名不副实的榜单。`rank/` 下还有 allvote / monthvisit /
     weekvisit / goodnum 四页，实测内容各不相同 → 四类榜单各多一家来源。
  ② 「总字数榜」的唯一来源 384g 字数列自相矛盾（同一本 4551 章的书两个条目
     差 5 倍），而它的 size 榜正是按这个字段排的 → 顺序和数字都是假的。
     这个类别已下线，换成有真数据的 **本月热读（monthvisit）**。
  现状：`allvisit` 4 家、`weekvisit` 3 家、`allvote` 2 家、`goodnum` 3 家、
  `monthvisit` 2 家、`postdate` 3 家、`lastupdate` 2 家 —— **没有单源类别**了。
  测试里"每类至少两个来源"不再有例外（`SINGLE_OK` 已清空）。
  ⚠ 之后又摘掉了 xbqg5200（整站挑战墙），`allvisit` 由 5 家变 4 家。

⚠ **为什么必须交错、不能"主源在前、辅源接在后面"**（这是真踩过的坑）：
  旧写法是 `items.extend(384g)` 然后 `items.extend(luoxiaks)`，最后
  `items[:MAX_ITEMS]`。而 384g 一源就出满 20 条 —— 截断之后**辅源一条都
  看不见**，`cache/ranks.json` 里 allvisit 的 source 集合永远是 `{'384g'}`。
  不报错、不报警，只是"多来源"这个功能**从未生效过**。交错之后
  4 个来源在第 4 条就能全部露脸。

设计取舍
--------
* **缓存 30 分钟**。榜单变化很慢，而抓一次要跑好几个请求。
  更重要的是：别把人家站点当 CDN 刷 —— 这是免费的公开资源，
  高频拉取既不礼貌也容易被封。30 分钟对「看看有什么好书」完全够。
* **一站点失败不能拖垮整体**。每个来源独立 try，返回一部分也比全空好。
* **只抓每个来源的第 1 页**。翻页收益低、请求多，先不做。
* **抓不到就降级**，不留空白页 —— 见 main.py 里 /api/ranks 的 fallback。
* **`source_display` 用域名，不用站点自称的名字。** 三个站都管自己叫
  「新笔趣阁」—— 一律显示"新笔趣阁"的话，用户根本看不出这是**四个不同
  的站**，"综合多来源"就白做了。域名是来源唯一诚实的标识。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Optional

# 复用现有的抓取器：它已经处理了编码猜测（GBK→gb18030）、
# 同域限速、指数退避重试。自己再写一套只会两边不一致。
from .sourcehealth import HEALTH
from .errors import is_local_cooldown
from .logging_setup import get_logger, log_event
from .utils import fast_mode, fetch_text

_log = get_logger("novel.ranks")

# 缓存落盘的位置。为什么要落盘：进程一重启内存缓存就没了，
# 而「榜单」是那种**没人点也该是热的**东西 —— 用户打开发现页
# 不该先等 3 秒联网。落盘之后重启也能立刻出内容。
# `NOVEL_RANKS` 允许测试用另一份，别把生产缓存搅了。
_ROOT = Path(__file__).resolve().parent.parent
_DB = Path(os.environ.get("NOVEL_RANKS") or (_ROOT / "cache" / "ranks.json"))

# ---------------------------------------------------------------------------
# 榜单定义
# ---------------------------------------------------------------------------
# 只列出**真能抓到内容**的。384g 的 monthvisit / weekvisit 实测是空表
# （站点自己没数据），所以不放进来 —— 放进来只会让用户点开看到一片空白，
# 还以为是程序坏了。
#
# ⚠ weekvisit 后来加回来了：384g 没有，但 **xbiquge.info 的周榜是有内容的**。
#   「哪一类榜单」和「哪个站有这一类」是两件事，别混。见下面 _SOURCES。
#
# ⚠⚠ **「总字数榜」（size）已下线，换成本月热读（monthvisit）。**
#   2026-10-22 线上实测：`/api/ranks?kind=size` 返回的 24 条里，前三名是
#   同一本书的三个马甲条目，字数是 **910063888 / 682460826 / 456249205**，
#   而它们分别只有 432 / 270 / 1404 章 —— 折合每章 1~200 万字，物理上不可能。
#   继续查下去发现 384g 的「字数」整列都不可信，同一本书在两个条目里差 5 倍：
#       · 医婿（4551 章）→ 67436106 字
#       · 医婿叶凡唐若雪（4551 章）→ 13516110 字
#   而 `/paihang/size_1.html` 恰恰**按这个字段排序** —— 也就是说这个标签的
#   **顺序和数字都是假的**，用户点开它看到的是编出来的榜单。
#   按本项目的老规矩（"不完整靠说出来，不靠少给"；宁可少一个标签，也不编数据），
#   直接把这个类别摘掉，换成有真数据的一类：**月点击（monthvisit）**。
#   hodei 的「月点击」块与总点击/周点击/日点击/收藏数互不相同（实测重合 4~9/15），
#   落霞读书也有 `/rank/monthvisit/` —— 换上来是实打实的两个来源。
SUPPORTED: list[dict[str, str]] = [
    {"kind": "allvisit",   "label": "总点击榜", "desc": "各个站点里被点开最多的"},
    {"kind": "weekvisit",  "label": "本周热读", "desc": "这周读者点开最多的"},
    {"kind": "allvote",    "label": "总推荐榜", "desc": "读者主动推荐最多的"},
    {"kind": "goodnum",    "label": "总收藏榜", "desc": "被收藏最多的"},
    {"kind": "monthvisit", "label": "本月热读", "desc": "这一个月被点开最多的"},
    {"kind": "postdate",   "label": "最新入库", "desc": "站点新收录的"},
    {"kind": "lastupdate", "label": "最近更新", "desc": "更新最勤的"},
]
_KINDS = {d["kind"] for d in SUPPORTED}

# ---------------------------------------------------------------------------
# 来源表
# ---------------------------------------------------------------------------
# ⚠ 定义在文件**后面**（`_SOURCES`），因为它的每一项都要指向一个解析函数。
# 那里的注释说明了"为什么按来源写、不按榜单写"。

# 每类榜单最终给多少条。
# 原先 20 —— 那是"只有一个来源"时代的数字。现在一个标签后面可能有 4 个来源，
# 20 条会让每个来源只露 5 条、末尾来源被截掉；30 条大约每源 7~8 条，
# 既"选择更多"又不至于把手机页面拉太长。
MAX_ITEMS = 30


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def _clean(s: str) -> str:
    """去掉标签和多余空白，顺便把 &nbsp; 这类实体处理掉。"""
    s = re.sub(r"<[^>]+>", "", s)
    s = (s.replace("&nbsp;", " ").replace("&amp;", "&")
          .replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"'))
    return re.sub(r"\s+", " ", s).strip()


def _norm_title(s: str) -> str:
    """书名归一化，**只用于去重比较**，不写回数据。

    ⚠ 必须和前端 `RanksPanel.vue::normTitle()` 用同一套规则。
    那边用它判断"这本书是不是已在你书架里"，这边用它判断
    "两个来源给的是不是同一本书"。两边不一致的后果是：
    榜单上同一本书出现两次（一次标着 384g、一次标着 xbqg5200），
    或者用户明明收了这本书、榜单却还写着"找这本 ›"。

    去掉的是"同一本书在不同站写法不同"的那些差异：书名号、间隔号、
    各种标点、空白，以及大小写。
    """
    s = re.sub(r'[《》「」【】\s·・.。、,，:：!！?？\'"“”‘’()（）\[\]\-—_~～]', "", s or "")
    return s.lower()


def parse_384g(html: str, kind: str) -> list[dict[str, Any]]:
    """解析 384g 的榜单表格。

    结构（实测）:
        <table id="rankinglist">
          <tr><th>小说书名</th><th>最新章节</th>...</tr>
          <tr>
            <td><p><a href="/html/195/195679/">赵氏嫡女</a></p></td>
            <td><p><a href="/html/195/195679/118.html">第..章</a></p></td>
            <td><p>粽爷萌萌哒</p></td>
            <td><p>1057824字</p></td>
            <td><p>2023-09-10</p></td>
            <td><p>连载中</p></td>
          </tr>

    为什么按 `<tr>` 整行切、而不是按 `<td>` 抓：
    因为列的顺序是站点自己定的，某天加一列就会整体错位。
    按行切之后**靠「链接 + 内容特征」认列**，加列不容易崩。

    ⚠ 认作者这一列踩过坑：一开始的写法是「剩下的短文本里第一个当作者」，
    结果把「最新章节」那一格当成了作者 —— 因为像 `新书来了~` 这种
    章节名很短、也不带「第..章」的形状，启发式拦不住，
    页面上就出现了「作者：新书来了~」。
    现在改成**先按位置定位**：第一个 `td` 是书名、第二个是章节、
    第三个是作者 —— 这比猜内容形状可靠得多。特征识别只作为兜底。
    """
    m = re.search(r'id="rankinglist"([\s\S]*?)</table>', html)
    if not m:
        return []
    body = m.group(1)

    out: list[dict[str, Any]] = []
    for row in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", body):
        # 跳过表头
        if "<th" in row:
            continue

        # 书名 = 该行第一个指向书籍详情页的链接
        title_m = re.search(r'<a[^>]+href="(/html/\d+/\d+/?)"[^>]*>([^<]{1,60})</a>', row)
        if not title_m:
            continue
        url = "https://www.384g.com" + title_m.group(1)
        title = _clean(title_m.group(2))
        if not title:
            continue

        # ⚠ 关于「书名里带着作者名」：**这是源站自己的数据脏，不是解析 bug。**
        #   实测 size 榜前几行，站方把作者名拼进了标题链接文字里：
        #       <a href="/html/.../">乡下千金她又掉马甲了茶鸢</a>
        #   而它旁边那格才是作者「孙宝珠」——所以 title 和 author 并不重复，
        #   只是站方书名本身就写歪了（`茶鸢` 是笔名，被粘进了书名）。
        #   这里**故意不做**「把作者从书名尾巴上剪掉」这类清洗：第 3 行标题
        #   叫`茶鸢厉九泽`（笔名+男主名），剪掉`茶鸢`反而更错；而且任何
        #   按字符匹配的剪法都会误伤名字里恰好含这几个字的正常书。
        #   原样透出 + 交给用户判断，比「猜着修」诚实。

        cells = [_clean(c) for c in re.findall(r"<td[^>]*>([\s\S]*?)</td>", row)]

        # --- 按位置认列（主判据）---
        #   实测列序： 书名 | 最新章节 | 作者 | 字数 | 更新 | 状态
        #   但「最新章节」那一格偶尔会缺，所以不能死认第 3 个下标。
        #   做法：把「字数/日期/状态」这几格先挑出来（它们形状唯一、
        #   不会误判），剩下的格子按原顺序排，第 2 个才是作者。
        words = ""
        updated = ""
        status = ""
        rest: list[str] = []
        for c in cells:
            if not c:
                continue
            if re.fullmatch(r"\d+\s*字", c):
                words = c
            elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", c):
                updated = c
            elif c in ("连载中", "已完结", "完结", "全本"):
                status = c
            else:
                rest.append(c)

        # rest 里的顺序就是页面顺序：书名, 最新章节, 作者, ...
        # 书名已经单独拿过了，所以作者是「跳过书名后的第 2 个」。
        author = ""
        others = [c for c in rest if c != title]
        if len(others) >= 2:
            author = others[1]          # 0=最新章节, 1=作者
        elif len(others) == 1:
            # 只有一格：说明这行没给最新章节，那它就是作者。
            # 但要防它是「最新章节」而不是作者 —— 用长度和章节形状筛一下。
            cand = others[0]
            if not re.search(r"第.{0,8}[章节]|大结局|番外|^第[0-9一二三四五六七八九十百千]+", cand):
                author = cand

        out.append({
            "title": title,
            "author": author,
            "url": url,
            "source": "384g",
            # ⚠ 显示名用**域名**而不是"新笔趣阁"。三个来源站都自称"新笔趣阁"，
            #   一律显示中文名的话，用户看到的还是"一个网站"——多来源就白做了。
            "source_display": "384g.com",
            "words": words,
            "updated": updated,
            "status": status,
            "kind": kind,
        })
        if len(out) >= MAX_ITEMS:
            break
    return out


def parse_luoxiaks(html: str, kind: str = "hot") -> list[dict[str, Any]]:
    """解析落霞读书的榜单。

    结构（实测）:
        <li class="hot-book2">
          <a href="https://www.luoxiaks.net/book_88745/" title="叶凡司空嫣然">
            <h2 class="pop-tit">叶凡司空嫣然</h2>
            <span class="pop-intro">家有绝色小姨</span>
          </a>
        </li>

    注意 `<h2 class="pop-tit">` 里是**书名**，`pop-intro` 里是**作者**
    （名字有点误导，实测确认过：斗罗大陆II绝世唐门 → 唐家三少）。
    """
    out: list[dict[str, Any]] = []
    for m in re.finditer(r'<li class="hot-book2">([\s\S]*?)</li>', html):
        block = m.group(1)
        hm = re.search(r'<h2 class="pop-tit">([^<]{1,60})</h2>', block)
        if not hm:
            continue
        title = _clean(hm.group(1))
        if not title:
            continue
        url_m = re.search(r'href="(https?://[^"]*/book_\d+/?[^"]*)"', block)
        url = url_m.group(1) if url_m else ""
        im = re.search(r'<span class="pop-intro">([^<]{1,40})</span>', block)
        author = _clean(im.group(1)) if im else ""

        out.append({
            "title": title,
            "author": author,
            "url": url,
            "source": "luoxiaks",
            "source_display": "落霞读书",
            "words": "",
            "updated": "",
            "status": "",
            "kind": kind,
        })
        if len(out) >= MAX_ITEMS:
            break
    return out


def parse_xbqg5200(html: str, kind: str = "allvisit") -> list[dict[str, Any]]:
    """解析 xbqg5200.com 的 `/top.html`。

    结构（实测）:
        <li class="list-group-item item-34e68100">
          <span class="name">[玄幻] <a href="/2/2201/" title="玩家请上车">玩家请上车</a></span>
          <span class="author">海晏山</span>
        </li>

    ⚠ 两处要留神：

    1. **书名去 `<a>` 的 `title` 属性，不去它的文字。** 页面里
       `[玄幻]` 这个分类前缀写在 `<span class="name">` 里、`<a>` 外面，
       取文字是对的；但有些行的 `[分类]` 会跟着钻进 `<a>` 里
       （站点模板不统一）。`title` 属性永远是干净书名，优先用它，
       取不到再退回文字 + 剥前缀。
    2. `li` 的 class 里有个随机后缀（`item-34e68100`）—— 只能**包含匹配**
       `list-group-item`，不能全等匹配，否则站点一改哈希就整页解析不出来。
    """
    out: list[dict[str, Any]] = []
    for m in re.finditer(
        r'<li[^>]*class="[^"]*\blist-group-item\b[^"]*"[^>]*>([\s\S]*?)</li>', html
    ):
        block = m.group(1)

        a_tag = re.search(r"<a\b[^>]*>", block)
        if not a_tag:
            continue
        tag = a_tag.group(0)
        href = (re.search(r'href="([^"]+)"', tag) or [None, ""])[1]
        if not href:
            continue

        t_attr = re.search(r'title="([^"]{1,60})"', tag)
        if t_attr:
            title = _clean(t_attr.group(1))
        else:
            inner = re.search(r"<a\b[^>]*>([^<]{1,60})</a>", block)
            title = _clean(inner.group(1)) if inner else ""
            # 兜底路径：文字里可能带着 `[玄幻]` 前缀，剥掉
            title = re.sub(r"^\[[^\]]{1,6}\]\s*", "", title)
        if not title:
            continue

        cat_m = re.search(r"\[([^\]]{1,6})\]\s*<a\b", block)
        author_m = re.search(r'<span[^>]*class="[^"]*\bauthor\b[^"]*"[^>]*>([^<]{0,40})</span>', block)

        out.append({
            "title": title,
            "author": _clean(author_m.group(1)) if author_m else "",
            "url": "https://www.xbqg5200.com" + href if href.startswith("/") else href,
            "source": "xbqg5200",
            "source_display": "xbqg5200.com",
            # 分类放 category，**不要塞进 status** —— status 在前端会和
            # 「连载中/已完结」混在一起显示，把分类塞进去会让用户以为
            # 那是更新状态。categories 也可能被别的来源填，先留着备用。
            "category": cat_m.group(1) if cat_m else "",
            "words": "",
            "updated": "",
            "status": "",
            "kind": kind,
        })
        if len(out) >= MAX_ITEMS:
            break
    return out


def parse_xbiquge(html: str, kind: str = "allvisit") -> list[dict[str, Any]]:
    r"""解析 xbiquge.info 的榜单页（`/top/` 总榜、`/top/week_0_1.html` 周榜…）。

    结构（实测）:
        <dd><h3><a href="/11/11913/">[其他]夫人每天都在线打脸</a></h3></dd>
        <dd class="book_other">作者：<span><a href="/search.php?q=…">南之情</a></span></dd>
        <dd class="book_other">状态：完本</dd>
        <dd class="book_other">更新时间：09-08 15:50:59</dd>
        <dd class="book_other">最新章节：<a href="…">第1105章 …</a></dd>

    做法是**按 `<dd><h3>` 切块**：一块 = 一本书。块内的字段用中文标签定位。

    ⚠ 为什么不用 `re.findall(r'<dd>([\s\S]*?)</dd>')` 逐 `<dd>` 取：
    一本书占 5 个 `<dd>`，逐条取会得到"只有书名的一行"和"只有作者的一行"，
    还得再按顺序拼回去 —— 那个拼法在"某本书缺了状态行"时会整体错位。
    按书名块切天然不会有这个问题（字段缺失就只是缺失）。

    ⚠ 书名前的 `[分类]` 前缀写在 `<h3>` 文字里（**在 `<a>` 里面**，
    和 xbqg5200 不一样），所以必须主动剥掉；分类本身保留在 category。
    """
    out: list[dict[str, Any]] = []
    # 第一段是页头（`<dd><h3>` 之前的所有内容），丢掉
    for chunk in re.split(r"<dd\s*>\s*<h3\s*>", html)[1:]:
        link = re.search(r'<a\b[^>]*href="([^"]+)"[^>]*>([^<]{1,80})</a>', chunk)
        if not link:
            continue
        href, raw = link.group(1), _clean(link.group(2))

        cat_m = re.match(r"^\[([^\]]{1,6})\]\s*(.*)$", raw)
        if cat_m:
            cat, title = cat_m.group(1), cat_m.group(2).strip()
        else:
            cat, title = "", raw
        if not title:
            continue

        # 作者：`作者：<span><a …>名字</a></span>`；有的页直接把名字写在冒号后
        author = ""
        a_m = re.search(r"作者[：:]\s*(?:<[^>]+>\s*)*<a\b[^>]*>([^<]{1,40})</a>", chunk)
        if a_m:
            author = _clean(a_m.group(1))
        else:
            a_m = re.search(r"作者[：:]\s*([^<]{1,40})", chunk)
            if a_m:
                author = _clean(a_m.group(1))

        st = re.search(r"状态[：:]\s*([^<]{1,10})", chunk)
        up = re.search(r"更新时间[：:]\s*([^<]{1,20})", chunk)

        out.append({
            "title": title,
            "author": author,
            "url": "https://www.xbiquge.info" + href if href.startswith("/") else href,
            "source": "xbiquge",
            "source_display": "xbiquge.info",
            "category": cat,
            "words": "",
            "updated": _clean(up.group(1)) if up else "",
            "status": _clean(st.group(1)) if st else "",
            "kind": kind,
        })
        if len(out) >= MAX_ITEMS:
            break
    return out


# ---------------------------------------------------------------------------
# hodei.net（好读小说网）—— 一个页面里挂了 10 个榜单块
# ---------------------------------------------------------------------------
# 为什么值得为它单独写解析：**它是唯一一个"总点击/周点击/收藏/入库"四类
# 都有真数据"的站**。加上它之前，7 类榜单里 6 类只有 384g 一家（线上的
# `cache/ranks.json` 里 source 集合就一个元素）—— 用户翻完榜单只见识过
# 一家站，「综合多来源」形同虚设。
#
# 但要小心两个坑（都是实测踩出来的）：
#
# ⚠⚠ **坑一：10 个块的 id 全都一样，id 完全不能当判据。**
#   整页 `id="top_all_1"` 出现 10 次、`id="tabData_1"` 也出现 10 次。
#   按 id 选块 = 永远拿到第 1 块（总点击），于是"周点击"和"总点击"
#   是同一份数据 —— 不报错、不报警，四个标签点开一模一样。
#   唯一可靠的锚是块标题的文字（`<div class="toptab"><span>总点击</span>`）。
#
# ⚠⚠ **坑二：块名高度相似，必须整串相等，不能"包含"。**
#   总点击 / 月点击 / 周点击 / 日点击 四个都带「点击」。
#   用 `"点击" in tab` 之类的写法会把 4 个块当成一类。
#
# ⚠ **坑三：有 4 个 tab 是空的，站方拿默认序冒充榜单。**
#   实测 推荐数 / 下载数 / 评论数 / 评分 四块抽出来的书名**一字不差**
#   （都是 `/book/1/`、`/book/2/`… 的默认入库序）。这不是榜单，
#   是模板兜底。所以：**推荐数不给 allvote 用**，并且解析时拿这个
#   默认序当指纹 —— 目标块的名单跟它一模一样就直接判"这榜没数据"，
#   宁可不给，也不把默认序当"总推荐榜"递给用户。
_HODEI_TABS: dict[str, str] = {
    "allvisit": "总点击",
    "weekvisit": "周点击",
    # ⚠ 「月点击」和「日点击」是两块**不同的真数据**（与总点击/周点击/收藏数
    #   的首条各不相同，两两重合度只有 4~9/15）。这里只认「月点击」，
    #   因为我们的类目叫 monthvisit；别为了凑数把「日点击」也映射过来。
    "monthvisit": "月点击",
    "goodnum": "收藏数",
    "postdate": "入库时间",
}

# 拿它当"默认序指纹"（见上面坑三）。
_HODEI_DEFAULT_TAB = "下载数"


def _hodei_blocks(html: str) -> list[tuple[str, list[dict[str, Any]]]]:
    """把 hodei 的榜单页切成 `[(块标题, 条目列表), …]`，保持页面顺序。

    结构与切法（实测）:
        <div class="index_toplist mright mbottom">
          <div class="toptab" id="top_all_1"><span>总点击</span></div>
          <div id="tabData_1">
            <div class="topbooks"><ul>
              <li><span class="hits">05-17</span><span class="num">1.</span>
                  <a href="/book/19797/" title="我在精神病院学斩神" target="_blank">…</a>
                  / <a href="/author/sanjiuyinyu.html">三九音域</a></li>
              …
            </ul></div>
          </div>
        </div>

    按 `<div class="index_toplist"` 切块：块与块之间是并列关系，
    切出来的每一段里**只含自己的那一份列表**（下一个块从下一次 split 开始）。
    """
    out: list[tuple[str, list[dict[str, Any]]]] = []
    for chunk in re.split(r'<div class="index_toplist', html)[1:]:
        tm = re.search(r'<div class="toptab"[^>]*>\s*<span>\s*([^<]{1,12}?)\s*</span>',
                       chunk)
        if not tm:
            continue
        tab = tm.group(1)

        ul = re.search(r"<ul[^>]*>([\s\S]*?)</ul>", chunk)
        if not ul:
            out.append((tab, []))
            continue

        rows: list[dict[str, Any]] = []
        for li in re.findall(r"<li[^>]*>([\s\S]*?)</li>", ul.group(1)):
            # 书籍链接：href 和 title 在同一个 <a> 标签里，但属性顺序不保证，
            # 所以先整段取出标签再分别找，别写 `href…title` 这种定序正则。
            tag = re.search(r'<a\b[^>]*href="(/book/\d+/)"[^>]*>', li)
            if not tag:
                continue
            raw_tag = tag.group(0)
            t_attr = re.search(r'title="([^"]{1,60})"', raw_tag)
            if t_attr:
                title = _clean(t_attr.group(1))
            else:
                inner = re.search(r"<a\b[^>]*>([^<]{1,60})</a>", li)
                title = _clean(inner.group(1)) if inner else ""
            if not title:
                continue

            au = re.search(r'href="/author/[^"]*"[^>]*>([^<]{1,20})</a>', li)
            # `<span class="hits">` 其实是**这本书的最近更新日期**（形如 05-17），
            # 不是本榜的名次值 —— 实测同一本书在不同块里这个值相同。
            hit = re.search(r'class="hits"[^>]*>([^<]{1,12})<', li)

            rows.append({
                "title": title,
                "author": _clean(au.group(1)) if au else "",
                "url": "https://www.hodei.net" + tag.group(1),
                "source": "hodei",
                "source_display": "hodei.net",
                "words": "",
                "updated": _clean(hit.group(1)) if hit else "",
                "status": "",
                "kind": "",          # 由 parse_hodei 统一盖，见下
            })
        out.append((tab, rows))
    return out


def parse_hodei(html: str, kind: str) -> list[dict[str, Any]]:
    """解析 hodei.net 的 `/paihang.html`：按**块标题文字**选块。

    `kind` 不在 `_HODEI_TABS` 里（比如 allvote / lastupdate）→ 空列表：
    这个站确实没有那几类榜，别硬凑（更别拿默认序冒充，见文件里坑三）。
    """
    tab = _HODEI_TABS.get(kind)
    if not tab:
        return []

    blocks = _hodei_blocks(html)
    picked: Optional[list[dict[str, Any]]] = None
    for name, rows in blocks:
        if name == tab:                 # ⚠ 整串相等，不许用 `in`
            picked = rows
            break
    if picked is None:
        return []

    # 默认序冒充的守卫（坑三）：跟「下载数」那块一模一样 → 这榜没真数据
    dflt = next((rows for name, rows in blocks if name == _HODEI_DEFAULT_TAB), None)
    if dflt and len(dflt) > 1:
        same = ([r["title"] for r in dflt] == [r["title"] for r in picked])
        if same:
            _log.warning("hodei %s（%s）抽出来是站点的默认序，不是真榜单，跳过",
                         kind, tab)
            return []

    out = picked[:MAX_ITEMS]
    for it in out:
        it["kind"] = kind
    return out


# ---------------------------------------------------------------------------
# 来源表（定义在这里，因为每一项要指向上面这些解析函数）
# ---------------------------------------------------------------------------
# 每一项 = 一个**榜单页**。同一个站点有几种榜就写几项 —— 比如 xbiquge.info
# 的总榜和周榜是两个不同 URL，就是两条（`key` 也不能重）。
#
# 为什么按「来源 → 它能供哪几类榜单」写，而不是「榜单 → 它有哪些来源」：
#   前者的约束是"这个页面上到底排的是什么"，站点写什么就是什么；
#   后者写着写着就会变成"我这类榜单缺数据，把它的总榜塞进去吧" —— 那是**编数据**。
#
# `url` 里的 `{kind}` 目前 384g（`/paihang/{kind}_1.html`）和落霞
# （`/rank/{kind}/`）在用 —— 一个站把各类榜放在同一套路径规则下时，
# 一条记录声明 5 个 kind 就够了，不必写 5 条。
_SOURCES: list[dict[str, Any]] = [
    {
        "key": "384g", "display": "384g.com",
        "url": "https://www.384g.com/paihang/{kind}_1.html",
        "parser": parse_384g,
        # ⚠ 不声明 monthvisit / weekvisit：那两页实测是**空壳**
        #   （HTTP 200、4471 字节、0 条数据，标题还是站点名）——
        #   声明了就是"声明 3 家、实际 2 家"，页脚会撒谎。
        # ⚠ 也不声明 size：它的字数列自相矛盾，见文件头 SUPPORTED 上面那段。
        "kinds": {"allvisit", "allvote", "goodnum", "postdate", "lastupdate"},
    },
    {
        # 落霞读书原来只挂 `allvisit` 用的 `/top.html`。实测那页是**热门混排**
        # （首条《情欲超市全集》，还夹着成人向书名），而站点导航里
        # 「总排行榜」指的是 `/rank/allvisit/`（首条《深夜书屋》）。
        # 抓错页 = 名不副实的榜单，顺手改对。
        #
        # 更关键的是：它 `rank/` 下还有 allvote / monthvisit / weekvisit / goodnum
        # 四页，实测**各自内容互不相同**（30 条/页，同一套 `<li class="hot-book2">`
        # 模板，`parse_luoxiaks` 直接能吃）—— 于是四类榜单各多一家来源，
        # 全站「单源榜单」从 4 类降到 0 类。
        "key": "luoxiaks", "display": "落霞读书",
        "url": "https://www.luoxiaks.net/rank/{kind}/",
        "parser": parse_luoxiaks,
        "kinds": {"allvisit", "allvote", "weekvisit", "monthvisit", "goodnum"},
    },
    # ⚠ 2026-10-22 摘掉 xbqg5200：整站被 JS 挑战墙拦住（`/top.html` 与 `/` 都
    #   302 到 `/GE/CC/VALIDATOR?key=…`，站内搜 403）。声明它 = 每轮刷新白花
    #   一次请求 + 页脚"综合 N 个站"里多一个**永远**不出数据的名字。
    #   解析器 `parse_xbqg5200` 与样本测试保留（撤墙后一行接回来），
    #   但**来源表里不许再出现** —— 判据见 test_ranks.py S 段。
    #   要接回来就写：
    #     {"key": "xbqg5200", "display": "xbqg5200.com",
    #      "url": "https://www.xbqg5200.com/top.html",
    #      "parser": parse_xbqg5200, "kinds": {"allvisit"}},
    {
        "key": "xbiquge", "display": "xbiquge.info",
        "url": "https://www.xbiquge.info/top/",
        "parser": parse_xbiquge,
        "kinds": {"allvisit"},
    },
    {
        "key": "xbiquge-week", "display": "xbiquge.info",
        "url": "https://www.xbiquge.info/top/week_0_1.html",
        "parser": parse_xbiquge,
        "kinds": {"weekvisit"},
    },
    {
        # ⚠ 这两条不是「榜单页」，是站点的**列表页**（首页右上角「更多」跳过去
        #   的那两页）。它们的 HTML 结构和 `/top/` **完全一样**（`<dd><h3>` 块 +
        #   中文标签字段），所以直接复用 `parse_xbiquge` —— 实测 20 条能正常解出。
        #
        #   为什么要它们：`lastupdate`（最近更新）和 `postdate`（最新入库）
        #   原来都只有 384g 一家。这两类数据几乎每个小说站都有，只是不一定
        #   叫「榜」—— 找的时候别只盯着带「排行」二字的页面。
        "key": "xbiquge-lastupdate", "display": "xbiquge.info",
        "url": "https://www.xbiquge.info/lastupdate/",
        "parser": parse_xbiquge,
        "kinds": {"lastupdate"},
    },
    {
        "key": "xbiquge-lastpost", "display": "xbiquge.info",
        "url": "https://www.xbiquge.info/lastpost/",
        "parser": parse_xbiquge,
        "kinds": {"postdate"},
    },
    {
        # 一个页面挂 10 个榜单块 —— 只声明**实测有真数据**的那 5 类。
        # 推荐数 / 下载数 / 评论数 / 评分 四块是默认序冒充（四块名单一字不差：
        # 首条都是《太后娇贵[重生]》），不给 allvote 用。
        # `once`：页面不随 kind 变，一轮刷新里只抓一次（见 _fetch_source）。
        "key": "hodei", "display": "hodei.net",
        "url": "https://www.hodei.net/paihang.html",
        "parser": parse_hodei,
        "once": True,
        "kinds": {"allvisit", "weekvisit", "monthvisit", "goodnum", "postdate"},
    },
]


def sources_for(kind: str) -> list[str]:
    """某一类榜单**声明**会去哪些站点抓（返回展示名）。

    这是"该去哪几个站"，不是"这一轮谁真的出了条"。两者的区别见
    `sources_effective()` 与 `cache_status()["kinds"][k]["got"]`。
    """
    return [s["display"] for s in _SOURCES if kind in s["kinds"]]


def sources_effective(kind: str) -> list[str]:
    """声明来源里**不处于长期零产出**的那些（返回展示名）。

    ⚠ 为什么界面上「综合 N 个站点」要用它、而不是 `sources_for()`：
      384g.com 整站改版后 `parse_384g()` 恒返回 0 条（实测 845 行、
      170 轮无缝），而页脚一直写着「4 个站」—— 代码注释里那句
      「页脚是多来源唯一的可见证据，写错了比不写更糟」说的就是这个。

    ⚠ 为什么也不直接用 `got`（本轮实际出条的站）：它随抽风抖动，
      某站今天抖一下页脚就少一个 → 那是**降级**，不是设计
      （见 `main.py` 里 `/api/ranks` 那段注释）。这里的门槛是
      「连续 `YIELD_DEAD` 轮」，抖动一两次不会掉出来。
    """
    dead = _zero_yield_keys()
    return [s["display"] for s in _SOURCES
            if kind in s["kinds"] and s["key"] not in dead]


# ---------------------------------------------------------------------------
# 抓取 + 缓存
# ---------------------------------------------------------------------------
_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_TTL = 1800.0          # 30 分钟
_lock = threading.Lock()

# 「一个页面挂多个榜」的来源，抓回来的 HTML 短时间留一份（见 `_fetch_source`）。
# 只按 **URL** 存，不按 kind —— 存的本来就是同一个页面。TTL 比一次刷新
# 预算长得多、又远小于榜单缓存，够覆盖"7 类连着刷"这一阵子。
_MEMO: dict[str, tuple[float, str]] = {}
_MEMO_TTL = 180.0
# 抓取中标记：同一个人连点两次不该触发两次抓取
_inflight: set[str] = set()
_loaded = False

# ---------------------------------------------------------------------------
# 来源产出账：**「抓到了」不等于「抓到了东西」**
# ---------------------------------------------------------------------------
# ⚠⚠ 这个账本修的是什么（2026-12-01 实测，不是推测）：
#
#   384g.com 整站改版了 —— 现在返回的是「新笔趣阁」那套模板（17KB、PWA、
#   没有 `<table id="rankinglist">`），`parse_384g()` 恒返回 []。
#   但 `_fetch_source()` 是在**解析之前**就 `_note_ok(src["key"])` 的
#   （HTTP 200 就算这个站健康），于是：
#     · 熔断器里它一直是"好站"（从没记过一次失败）；
#     · 列表页每轮照样写「384g.com」这个来源；
#     · 唯一的痕迹是 `print("解析出 0 条")` —— 而 print 进的是 uvicorn 的
#       stdout（`logs/server-*.log`），`logs/app.log` 里一个字都没有。
#   实测规模：**170 轮刷新 × 5 个类目 = 845 行「解析出 0 条」，零例外**，
#   而每轮收尾账都写「成功 7 / 失败 0」。没有这条账，这个源可以死一年
#   而看起来一切正常。
#
# 记账口径（三档，别混）：
#   · `sources`（声明）     —— 这一类**该**去哪几个站。稳定，不随抖动变。
#   · `sources_effective`   —— 声明 - **长期零产出**的站。界面「综合 N 个站点」用这个。
#   · `got`（本轮实际）     —— 从 items 里数出来的。只在体检里看，不给界面用
#                              （它随抽风抖动，说出来等于把故障当卖点）。
#
# ⚠ 「长期」= **连续零产出超过 `YIELD_DEAD_MIN` 分钟**。**不做永久拉黑**：源仍在抓，
#   一旦出条立刻清零、自动回到有效来源里 —— 只进不出的判据
#   （2026-11-17 `is_healthy`）已经栽过一次，这里不能再犯。
#
# ⚠⚠ 为什么按**时间**而不是按"连续 N 次"：第一版写成 `YIELD_DEAD = 3`（"连续 3 轮"），
#   实测每刷新一轮 streak 涨 **5** —— 因为 384g 一个源供 5 个类目，每个类目各记
#   一笔。于是"3 轮"实际是"3 次抓取"= 半轮就判死，而不同源供的类目数还不一样
#   （luoxiaks 供 6 个）→ 同一个门槛对不同源含义不同。这正是本项目最高频的
#   母题「一个词只许指一件事」（11-26/11-30 各栽一次）。改成记"从什么时候开始
#   一条都没出"，单位只有一个：分钟。
YIELD_DEAD_MIN = 90.0     # 连续零产出超过 90 分钟才算「长期」（≈3 轮刷新）
# ⚠⚠ 「长期零产出」这份账**原来只有读者、没有执行者**（2026-12-04 复盘结清）：
#   它被 `ranks.blank` 报出来、被 `zero_yield_report()` 交出去、被页脚扣掉，
#   但**没有一个地方因此少发一个请求**。线上实测：384g 连续零产出 2830 分钟
#   （47 小时），每 30 分钟仍被按 5 个类目各打一次 ≈ **240 请求/天，零收益**。
#   而同一轮里「抓取失败」的 hodei 是有停手通道的（熔断器 120/240 分钟）——
#   两类「这一轮没出东西」两种待遇，偏偏零产出这一类是**结构性改版**，
#   比抖动更不该高频重试。
#
#   所以：超过 `YIELD_DEAD_MIN` 后从"每轮都问"降到"每 `YIELD_PROBE_MIN` 分钟探测一次"。
#   ⚠ 这不是永久拉黑（11-17「只进不出」栽过一次）：源始终留在名单里，
#     探测到一条就 `since=0`、立刻恢复全速。
YIELD_PROBE_MIN = 120.0   # 长期零产出后的探测间隔（≈每 4 轮问一次）
# kind -> 本轮有几个源因为「探测间隔没到」被跳过。`refresh()` 用它把
# "我们自己决定这轮不问"和"抓了但是空的"分开 —— 混成一笔就是 11-16 那个
# 「本地保护记成远端故障」的老坑。
_PROBE_SKIPS: dict[str, int] = {}
_YIELD_KEY = "__yield__"  # 落盘时的保留键（旧版本读到会当未知 kind 跳过）
# key -> {"since": 本轮连续零产出的起点(0=正在出条), "last": 上一次解析出的条数,
#         "at": 最近一次记账时刻, "kind": 最近一次记在哪个类目上}
_YIELD: dict[str, dict[str, Any]] = {}


def _zero_minutes(rec: dict[str, Any], now: Optional[float] = None) -> float:
    """这条记录已经连续零产出多少分钟（`since` 为 0 表示正在出条）。"""
    since = float(rec.get("since") or 0.0)
    if not since:
        return 0.0
    return max(0.0, ((now if now is not None else time.time()) - since) / 60.0)



def _probe_hold(key: str) -> Optional[int]:
    """这个源这一轮该不该跳过。返回 `None` = 照常抓；返回分钟数 = 跳过并点名。

    只在「连续零产出已过 `YIELD_DEAD_MIN`」且「距上次实际抓取还没过
    `YIELD_PROBE_MIN`」时跳过。两个条件都用**记过的墙钟**判，不看轮次 ——
    "连续 N 轮"这个单位在本文件里已经坑过一次（见 `YIELD_DEAD_MIN` 的注释：
    一个源供 5 个类目，一轮记 5 笔，门槛会随源供的类目数变义）。

    ⚠ 判据依赖 `rec["at"]`（上一次**真的抓了**的时刻）。跳过的轮次不更新它，
      所以时间一到自然放行 —— 不需要额外的"下一轮别忘了问"标记。

    ⚠⚠ 放行必须**在同一把锁里写占位**（2026-12-05 实测）：一个源常供多个类目
      （384g 供 5 个：allvisit/allvote/goodnum/postdate/lastupdate），而刷新是
      **3 类并发**的 —— 第一次放行后要等它抓完、解析完 `_note_yield()` 才更新
      `rec["at"]`，那 1~3 秒的窗口里同一批的第二、第三个类目都读到旧的 `at`，
      于是**各放行一次**。实测（假网络 0.35s 延迟）一次探测打 **2 个请求**
      （allvisit + allvote），而注释写的是"每 120 分钟探测一次"。
      这是 12-01「一个源供 5 个类目、各记一笔」的同一个单位错误：**门槛改成了
      分钟，放行却还是按类目各判一次**。
      所以：到点就把 `at` 立刻推进（占位），后来者看到 `held_min≈0` 自然跳过。
      抓取失败也不回退占位 —— 这个源本来就在长期零产出，一个间隔只该试一次。
    """
    now = time.time()
    with _lock:
        rec = _YIELD.get(key)
        if not rec:
            return None
        dead_min = _zero_minutes(rec, now)
        if dead_min < YIELD_DEAD_MIN:
            return None                 # 抖一两次不算长期，照抓（对照组）
        last_at = float(rec.get("at") or 0.0)
        if not last_at:
            return None                 # 没记过抓取时刻 = 无法判间隔，宁可抓
        held_min = (now - last_at) / 60.0
        if held_min >= YIELD_PROBE_MIN:
            rec["at"] = now             # 占位：这个间隔只放行**一个**类目
            return None                 # 到点了：这一轮去探一次
        return int(dead_min)


def _note_probe_skip(kind: str) -> None:
    with _lock:
        _PROBE_SKIPS[kind] = int(_PROBE_SKIPS.get(kind) or 0) + 1


def _reset_probe_skips() -> None:
    with _lock:
        _PROBE_SKIPS.clear()


def _probe_skips_of(kind: str) -> int:
    """这一轮这个类目有几个源被「探测间隔」跳过（读 `_PROBE_SKIPS`）。"""
    with _lock:
        return int(_PROBE_SKIPS.get(kind) or 0)


def _load_from_disk() -> None:
    """把上次落盘的榜单读回内存（只读一次，启动时用）。

    ⚠ 这里**故意不重置时间戳** —— 保留原抓取时刻，这样如果落盘
    至今已超过 TTL，读回来就是"过期"状态，下次访问会自然触发刷新。
    如果把它写成"刚刚抓的"，就会拿一份陈旧数据骗用户 30 分钟。
    """
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        raw = json.loads(_DB.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return          # 没有 / 坏了都当没有，下次抓
    if not isinstance(raw, dict):
        return
    for kind, blk in raw.items():
        if kind not in _KINDS or not isinstance(blk, dict):
            continue
        items = blk.get("items")
        ts = blk.get("ts")
        if isinstance(items, list) and items and isinstance(ts, (int, float)):
            _CACHE[kind] = (float(ts), [i for i in items if isinstance(i, dict)])
    # 来源产出账也要跟着落盘/读回：进程重启一次就把 streak 清零的话，
    # 「连续 3 轮零产出」永远攒不够 —— 而线上每天都会重启（ship 部署）。
    ys = raw.get(_YIELD_KEY)
    if isinstance(ys, dict):
        for k, v in ys.items():
            if isinstance(k, str) and isinstance(v, dict):
                _YIELD[k] = {"since": float(v.get("since") or 0.0),
                             "last": int(v.get("last") or 0),
                             "at": float(v.get("at") or 0.0),
                             "kind": str(v.get("kind") or ""),
                             "warn_at": float(v.get("warn_at") or 0.0)}


def _save_to_disk() -> None:
    """原子落盘。失败不抛 —— 缓存写不进去不该影响接口返回。"""
    try:
        _DB.parent.mkdir(parents=True, exist_ok=True)
        payload = {k: {"ts": ts, "items": items} for k, (ts, items) in _CACHE.items()}
        # 产出账用保留键 `__yield__`：`_load_from_disk` 会跳过所有不认识的
        # kind，所以旧版本读到也不会炸（向后兼容）。
        with _lock:
            payload[_YIELD_KEY] = {k: dict(v) for k, v in _YIELD.items()}
        tmp = _DB.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _DB)          # 原子替换，不会读到半个文件
    except Exception as e:  # noqa: BLE001
        _log.warning("缓存落盘失败（不影响使用）：%s", e)


def _note_yield(key: str, kind: str, n: int) -> None:
    """记下「这个来源这次解析出几条」。`n` 必须是**解析后**的条数。

    ⚠ 调用点必须在 `src["parser"](html, kind)` **之后**。放在这之前
      （`_note_ok` 就在那儿）等于又在数"HTTP 是不是 200"——今天这个 bug
      正是这么来的：页面 200、模板改版、解析 0 条，账本一路写"健康"。
    """
    now = time.time()
    with _lock:
        rec = _YIELD.setdefault(key, {"since": 0.0, "last": 0, "at": 0.0,
                                      "kind": "", "warn_at": 0.0})
        was_min = _zero_minutes(rec, now)
        if n > 0:
            rec["since"] = 0.0
            rec["warn_at"] = 0.0
        elif not float(rec.get("since") or 0.0):
            rec["since"] = now          # 第一笔零产出：从这一刻开始数
        rec["last"] = int(n)
        rec["at"] = now
        rec["kind"] = kind
        now_min = _zero_minutes(rec, now)
        warn_at = float(rec.get("warn_at") or 0.0)
        # 「该不该喊」用**记过的分钟数**判，不用"刚刚越线"：
        # 进程重启 / 手动改起点 / 第一次跑到就已经超线，这几种情况
        # "越线那一刻"根本观测不到，而"还没喊过"永远成立。
        should_warn = (now_min >= YIELD_DEAD_MIN
                       and (warn_at <= 0 or now_min - warn_at >= 60))
        if should_warn:
            rec["warn_at"] = now_min

    if n > 0:
        # 复活也是要说的：不记的话"某天突然又出条了"没人知道，
        # 也就没人去查当初为什么死。
        if was_min >= YIELD_DEAD_MIN:
            log_event(_log, "ranks.revive", 来源=key, 类目=kind, 条数=n,
                      此前零产出分钟=int(was_min))
        return
    # 只在**超线后第一次**和之后每 60 分钟各说一次：每次抓取都喊会把日志刷满
    # （384g 一个源一轮就 5 条），"第一次"才是需要人看见的那一条。
    if should_warn:
        log_event(_log, "ranks.blank", 来源=key, 类目=kind,
                  零产出分钟=int(now_min), 门槛分钟=int(YIELD_DEAD_MIN),
                  说明="页面抓取成功但解析出 0 条，疑似站点改版")


def zero_yield_report() -> list[dict[str, Any]]:
    """长期零产出的来源名单（给状态接口 / 收尾日志用）。"""
    now = time.time()
    out: list[dict[str, Any]] = []
    with _lock:
        for key, rec in _YIELD.items():
            mins = _zero_minutes(rec, now)
            if mins >= YIELD_DEAD_MIN:
                out.append({"key": key,
                            "minutes": int(mins),
                            "last": int(rec.get("last") or 0),
                            "kind": str(rec.get("kind") or "")})
    out.sort(key=lambda d: (-d["minutes"], d["key"]))
    return out


def _zero_yield_keys() -> set[str]:
    return {d["key"] for d in zero_yield_report()}


def cache_status() -> dict[str, Any]:
    """给界面/接口看的缓存体检：每类几条、多久前抓的、是否还新鲜。

    定时任务和界面上的「x 分钟前更新」都靠它。
    """
    _load_from_disk()
    now = time.time()
    out: dict[str, Any] = {"ttl": int(_TTL), "kinds": {}}
    dead_keys = _zero_yield_keys()      # 取一次，别每类都抢一次锁
    for d in SUPPORTED:
        k = d["kind"]
        hit = _CACHE.get(k)
        # 三个词，各指一件事（2026-12-01 定的，别再混）：
        #   · `declared` —— 这一类**该**去哪几个站（稳定，不随抖动变）
        #   · `sources`  —— declared 去掉**长期零产出**的（界面「综合 N 个站」用）
        #   · `got`      —— 这一份缓存里**实际**出过条的（体检用，随抽风抖动）
        # `got` 和 `sources` 数量对不上通常只是抽风；但 `declared` 与
        # `sources` 对不上 = 有源已经连续多轮零产出了，那是"改版"，不是抖动。
        declared = sources_for(k)
        srcs = [s["display"] for s in _SOURCES
                if k in s["kinds"] and s["key"] not in dead_keys]
        dead = [s["display"] for s in _SOURCES
                if k in s["kinds"] and s["key"] in dead_keys]
        got: list[str] = []
        if hit:
            for it in hit[1]:
                s = it.get("source_display") or it.get("source") or ""
                if s and s not in got:
                    got.append(s)
        if hit:
            age = now - hit[0]
            out["kinds"][k] = {
                "count": len(hit[1]),
                "age": int(age),
                "fresh": age < _TTL,
                "updated_at": int(hit[0]),
                "declared": declared,
                "sources": srcs,
                "dead": dead,
                "got": got,
            }
        else:
            out["kinds"][k] = {"count": 0, "age": None, "fresh": False,
                               "updated_at": None, "declared": declared,
                               "sources": srcs, "dead": dead, "got": []}
    ages = [v["age"] for v in out["kinds"].values() if v["age"] is not None]
    out["stale_count"] = sum(1 for v in out["kinds"].values() if not v["fresh"])
    out["oldest_age"] = max(ages) if ages else None
    out["total"] = sum(v["count"] for v in out["kinds"].values())
    # 「长期零产出」必须是**全局可见**的一份名单：它不属于某一类榜单，
    # 而是"这个源已经废了"这件事本身。收尾日志和 /api/ranks/status 都读它。
    out["zero_yield"] = zero_yield_report()
    return out


def _breaker_key(key: str) -> str:
    """榜单来源在熔断器里的名字。

    ⚠ 为什么加 `ranks:` 前缀、而**不**跟搜索侧共用 `xbqg5200` 这个名字：
      同一个站的两条通路（站内搜索 vs 排行榜页）挂的原因经常不一样 ——
      `xbqg5200` 站内搜 403，但它的 `/top.html` 可能好好地活着。
      共用一本账的话，榜单每 30 分钟成功一次就会 `note_ok()` 把搜索侧的
      退避计数清零，于是"连挂 4 轮才升到 1 小时"永远攒不够，退避等于没做。
      两本账各记各的：谁挂了谁自己退避，互不抵消。
    """
    return f"ranks:{key}"


def _note_fail(key: str, kind: str, exc: BaseException) -> None:
    """记一次榜单抓取失败（复用搜索那套熔断器，见 `_breaker_key`）。"""
    cd = HEALTH.note_fail(_breaker_key(key), exc)
    if cd:
        _log.warning("来源 %s 连续失败，熔断 %d 分钟（%s 这一类这轮不更新）",
                     key, int(cd // 60) or 1, kind)


def _note_ok(key: str) -> None:
    HEALTH.note_ok(_breaker_key(key))


def _fetch_source(src: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    """抓单个来源。**吞掉异常**并打印 —— 返回 [] 而不是往上抛。

    为什么吞：一个站抽风不该让整类榜单变空。调用方拿到的是"其他来源的并集"，
    少一家总比一条都没有强。

    `src["once"] = True` 的来源（页面不随 kind 变化，比如 hodei 一个页面挂
    10 个榜）**同一轮里只抓一次**：7 类榜单并发刷新时，不然同一个 49KB 页面
    会被抓 4 遍 —— 同域限速把那 4 次排成一条队（每次至少 0.3s 间隔），
    白等两三秒，还可能把整次刷新顶过预算（预算到点就收手，剩下的类别
    这一轮就不更新了）。
    """
    url = src["url"].format(kind=kind)

    # ⚠ 熔断：打不通的站别再占预算。
    #   线上实测（2026-10-22）：榜单是每 30 分钟由定时任务全类目刷新的，
    #   而 `xbqg5200.com` 那个站站内搜 403、榜单页 502 —— 搜索侧早就熔断了，
    #   **榜单侧完全不知道**，每次刷新都要把它从名单里再撞一遍（重试+退避
    #   一路等到超时）。11:02 那次刷新正好撞满 25 秒预算（1500 秒 × 1/60），
    #   到点收手 → 后面没跑的类目这一轮就不更新了。
    #   现在两边各记一本账（见 `_breaker_key`）：它挂了，榜单也不再等它。
    if not HEALTH.allows(_breaker_key(src["key"])):
        _log.info("%s 熔断中，%s 这一轮跳过", src["key"], kind)
        return []

    # ⚠ 「长期零产出」也是要停手的，而且必须**点名**（见 `YIELD_PROBE_MIN`）。
    #   原来这里只有熔断一条通道：抓取失败的源会停手，页面 200 但模板改版的源
    #   永远不会 —— 而后者才是"结构性死亡"，更不该每 30 分钟去撞一次。
    #   跳过时**不更新** `rec["at"]`，所以到点自然放行；出条则 `since=0` 恢复全速。
    held_min = _probe_hold(src["key"])
    if held_min is not None:
        _note_probe_skip(kind)
        _log.info("%s 长期零产出 %d 分钟，%s 这一轮不重试"
                  "（每 %d 分钟探测一次，出条即恢复）",
                  src["key"], held_min, kind, int(YIELD_PROBE_MIN))
        return []

    # ⚠ 一个来源要不要走 memo，只在**这一处**决定（读写共用这个变量）。
    #   分开写两个 `if src.get("once")` 的话，改错一处只影响一半：
    #   比如"写"那半也放开 —— 所有来源都会被当成"一轮只抓一次"，
    #   榜单内容就永远停在一小时前，而且不报错。反证脚本正是靠这一行
    #   来验"只有声明过的来源才复用"的。
    once = bool(src.get("once"))

    html: Optional[str] = None
    if once:
        now = time.time()
        with _lock:
            hit = _MEMO.get(url)
        if hit and now - hit[0] < _MEMO_TTL:
            html = hit[1]

    if html is None:
        try:
            # ⚠ 必须夹墙钟：见 `RANKS_FETCH_TIMEOUT` 的注释 —— 不夹的话
            #   一个慢源能吃掉整轮预算，代价是"某一类榜单这一轮不更新"。
            with fast_mode(retries=RANKS_FETCH_RETRIES, timeout=RANKS_FETCH_TIMEOUT):
                html = fetch_text(url)
        except Exception as e:  # noqa: BLE001
            # ⚠ 同一母题的第二处（2026-11-16）：被**我们自己的**同域限流冷却
            #   挡住时，`fetch_text` 抛的是 `LocalCooldown`，一个请求都没发。
            #   把它记成"榜单来源连续失败"会喂熔断器（5 分钟 > 冷却 2 分钟），
            #   于是同一轮刷新里这个源的所有类目一起被判死 ——
            #   而我们真正该做的是"等它"，不是"封它"。
            if is_local_cooldown(e):
                _log.info("%s %s 本地限流冷却中，跳过（不算故障）：%s",
                          src["key"], kind, e)
                return []
            _log.warning("%s %s 抓取失败：%s", src["key"], kind, e)
            _note_fail(src["key"], kind, e)
            return []
        if once:
            with _lock:
                _MEMO[url] = (time.time(), html)
        _note_ok(src["key"])

    try:
        items = src["parser"](html, kind)
    except Exception as e:  # noqa: BLE001
        _log.warning("%s %s 解析失败：%s", src["key"], kind, e)
        # 解析器自己抛了 —— 这也是"页面在手却一条没出"，一样要记账。
        _note_yield(src["key"], kind, 0)
        return []
    # ⚠ 记在**解析之后**：页面 200 但结构变了，这里拿到的是 0 条，
    #   而 `_note_ok()` 早就把这个站记成"健康"了（它在上面、解析之前）。
    #   不记这一笔，源可以死一整年而账本全绿（2026-12-01 的 384g）。
    _note_yield(src["key"], kind, len(items))
    if not items:
        _log.warning("%s %s 解析出 0 条（站点改版？）", src["key"], kind)
    return items


def _interleave(buckets: list[list[dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
    """把多个来源的结果**按来源轮流取一条**，合并去重后截断。

    ⚠ 这里是整个多来源功能的命门，改成"按来源顺序一段一段拼"就退化回
    单一来源了（`items[:20]` 会把后面的来源全切掉，且**不报任何错**）。
    所以 tools/test_ranks.py 和 tools/mutate.py 都盯着"交错"这个性质。

    顺序：A1 B1 C1 D1 A2 B2 C2 D2 …（A/B/C/D 是来源）
    去重：按 `_norm_title(title)`（书名归一化，见上），保留**先出现**的那条
      —— 先出现 = 排名更靠前的那个来源，它的 author/字数等字段也更全。
    """
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    if not buckets:
        return out

    depth = max(len(b) for b in buckets)
    for i in range(depth):
        for b in buckets:
            if i >= len(b):
                continue
            it = b[i]
            title = it.get("title") or ""
            key = _norm_title(title)
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(it)
            if len(out) >= limit:
                return out
    return out


def _fetch_one(kind: str) -> list[dict[str, Any]]:
    """抓某一类榜单：把 `_SOURCES` 里声明支持它的来源**并行**跑一遍，
    交错合并去重，截到 MAX_ITEMS。

    * 并行：不同域名，`utils.fetch_text` 的同域限速互不影响，所以并行是安全的；
      串行的话 4 个源排在一条线上，最慢的那个决定总耗时（实测能到十几秒）。
    * 单源失败不抛 —— 见 `_fetch_source`。
    * 未知 kind / 没有来源支持 → 空列表（不是异常）。
    """
    srcs = [s for s in _SOURCES if kind in s["kinds"]]
    if not srcs:
        return []

    buckets: list[list[dict[str, Any]]] = []
    if len(srcs) == 1:
        # 一个来源就别起线程池了，纯属开销
        buckets.append(_fetch_source(srcs[0], kind))
    else:
        # 按**声明顺序**收结果（as_completed 的完成顺序不可预测，
        # 用它会导致"谁是第一个来源"在两次刷新之间跳来跳去，
        # 交错出来的次序也跟着乱 —— 排行榜最忌讳名次随机变）。
        with ThreadPoolExecutor(max_workers=min(4, len(srcs))) as ex:
            futs = {ex.submit(_fetch_source, s, kind): idx for idx, s in enumerate(srcs)}
            got: dict[int, list[dict[str, Any]]] = {}
            for f in as_completed(futs):
                try:
                    got[futs[f]] = f.result()
                except Exception as e:  # noqa: BLE001
                    _log.warning("来源 %s %s 异常：%s", futs[f], kind, e)
                    got[futs[f]] = []
            buckets = [got.get(i, []) for i in range(len(srcs))]

    return _interleave(buckets, MAX_ITEMS)


def get_rank(kind: str) -> list[dict[str, Any]]:
    """取某一类榜单（带缓存）。未知 kind 返回空列表。

    ⚠ 缓存策略是 **stale-while-revalidate（先给旧的，后台再去抓）**。
    改这里之前先读下面这段 —— 它修的是一个真实的首屏体验问题：

      原来：缓存过期后**同步**去抓（全量榜单要十几秒甚至几十秒）。
        症状：用户打开首页，榜单区一直转圈；服务冷启动 + 机器忙时
        实测能到 60 秒以上（ship 的并发真机测试就是被这个打红的）。
      现在：只要手上有上一份数据（哪怕过期很久），**立刻返回**，
        同时起一个后台线程去刷新。用户 0 秒看到榜单，几十秒后
        界面上的「x 分钟前更新」会自然变成"刚刚更新"。

    边界处理：
      · 从没有过缓存（首次部署）→ 只能同步等，没有别的选择；
      · 已有人在抓 → 不重复抓，直接把旧数据给他；
      · 抓取失败 → 旧数据留在缓存里不动（下面 `if items` 那句守着）。
    """
    if kind not in _KINDS:
        return []

    _load_from_disk()
    now = time.time()
    hit = _CACHE.get(kind)
    if hit and now - hit[0] < _TTL:
        return hit[1]

    # —— 缓存过期，但手上有旧数据 ——
    # 立刻还给用户，抓取丢后台。
    if hit and hit[1]:
        _kick_bg_refresh(kind)
        return hit[1]

    # —— 从来没有过缓存：只能同步等 ——
    # 已有别人在抓这一类 → 等它，别重复抓
    with _lock:
        hit = _CACHE.get(kind)
        if hit and now - hit[0] < _TTL:
            return hit[1]
        if hit and hit[1]:
            # 刚才那一瞬别人抓回来了，直接用
            return hit[1]
        if kind in _inflight:
            return hit[1] if hit else []
        _inflight.add(kind)

    try:
        items = _fetch_one(kind)
        if items:      # 只在真拿到东西时才覆盖缓存 ——
            _CACHE[kind] = (time.time(), items)   # 空的别把上次的好数据冲掉
            _save_to_disk()
            return items
        # ⚠ 抓空了（站点限流 / 抽风）—— **别急着返回空**。
        #   手上那份**过期**缓存对用户仍然远比空白页有价值。
        #
        #   踩过：384g.com 与 luoxiaks.net 双双进入冷却时，明明 cache/ranks.json
        #   里躺着 20 条旧榜，「总推荐榜」标签却是一片空白。原因就在上面那行
        #   `return items` —— 它把 stale 缓存彻底无视了。
        #   注意上面那句注释「空的别把上次的好数据冲掉」只管住了**写入**，
        #   没管住**返回**，于是文件头「抓不到就降级，不留空白页」的承诺
        #   在这里破了个洞。（这个洞**不报错**，只表现为"标签点开是空的"，
        #   人工回归很容易漏 —— 所以另配了 tools/test_ranks_stale.py。）
        if hit and hit[1]:
            return hit[1]
        return items
    finally:
        with _lock:
            _inflight.discard(kind)


# 后台刷新线程集合：防同一类榜单被同时刷两遍。
# 用 _lock 保护（和 _inflight 共用同一把锁，避免两套互斥量打架）。
_BG: set[str] = set()


def _kick_bg_refresh(kind: str) -> None:
    """起一个后台线程去刷新某一类榜单（不阻塞调用方）。

    ⚠ 为什么必须是 daemon 线程：服务被 Ctrl-C / 被 systemd 重启时，
    不能让一个抓取中的线程把进程吊住不退出（用户会遇到"关不掉"）。
    抓一半被杀没有副作用 —— 缓存要么是旧的完整数据、要么还没写入。
    """
    import threading

    with _lock:
        if kind in _inflight or kind in _BG:
            return          # 已经有人在抓了，别重复
        _BG.add(kind)

    def _work() -> None:
        try:
            items = _fetch_one(kind)
            if items:
                with _lock:
                    _CACHE[kind] = (time.time(), items)
                _save_to_disk()
                _log.info("后台刷新 %s：%d 条", kind, len(items))
            else:
                _log.info("后台刷新 %s：没抓到，保留旧数据", kind)
        except Exception as e:  # noqa: BLE001
            _log.warning("后台刷新 %s 失败：%s", kind, e)
        finally:
            with _lock:
                _BG.discard(kind)

    threading.Thread(target=_work, name=f"ranks-bg-{kind}", daemon=True).start()


# 「立即刷新」的总预算与并发度。
# ⚠ 为什么要这两条（线上实测 2026-10-21）：
#   `/api/ranks/refresh` 两次分别用了 **47.2 秒 / 33.0 秒**
#   （日志：`status=200 ms="47229 慢"`，其中一次正好在 01:00 榜单定时任务之后）。
#   调用方是**定时任务（不带 kind = 全部 7 类）**；界面上的「刷新」按钮
#   只带一个 kind（单类并发抓 3~4 个源），所以按钮本身并不慢。
#   根因：refresh() 把 7 个类别**串行**跑 —— 每个类别内部虽然并发，
#   但类别之间一个接一个，总时长 = 7 份单类耗时相加 ≈ 40 秒，和实测对得上。
#   这直接拖长夜间任务的窗口（顺带挤占同一时段的学习任务带宽）。
#   现在类别之间也并发（3 个一批，和 get_many 用同一个并发度），
#   并且给整次刷新一个总预算：到点就收手，**已经抓到的照样写缓存**，
#   没跑完的如实放进 `pending` 返回（收手可以，不许沉默地收手）。
RANKS_REFRESH_BUDGET = 25.0
RANKS_REFRESH_WORKERS = 3

# 单个来源的墙钟上限。
# ⚠ **一次抓取的默认超时（25s）等于整轮刷新的预算（25s），所以只要一个源慢，
#   整轮就必然少更新一类** —— 2026-11-15 本地实例实测：同一台机器上 13 个
#   （来源×类目）里正常的 0.2~2.4s（最慢 384g 的 lastupdate 2.39s），
#   但间歇性有源卡住，那一刻日志只有两行：
#       [ranks] 刷新超预算（25s），先收手：已完成 6/7
#       [sched] 榜单刷新完成：成功 6 / 失败 0，耗时 25.01s
#   —— 慢的那一元凶既不报错、也没名字（`抓取失败` 一行都没有），
#   而"成功 6 / 失败 0"读起来像是好消息。
#   取 6.0：是实测最慢源（2.39s）的 2.5 倍，且远小于「25s 预算 ÷ 3 并发 = 8.3s/类」。
#   配 `retries=1`：最坏 6 + 0.8 退避 + 6 = 12.8s < 25s，仍然回得来 ——
#   把"少一类"换成"慢 10 秒但七类都在"。榜单页是公开的列表页，
#   少一次重试的代价远小于让一整类榜单停更一轮。
#   同一类判断在 `app/discovery.py`（`_LEARN_FETCH_TIMEOUT`）早已如此，
#   这里只是漏了 —— 别把"声明了预算"当成"真的有上限"。
RANKS_FETCH_TIMEOUT = 6.0

# 单源的重试次数。**必须是 0**（2026-11-16 复盘，本地实例日志算出来的）。
#
# 上面那段"最坏 6 + 0.8 退避 + 6 = 12.8s < 25s，仍然回得来"只算对了**一类**。
# 一次全量刷新是 7 类、3 个并发 → 分 **3 批**，所以真正的最坏值是
#
#     3 批 × (6 + 0.8 + 6) = 38.4s  ≫  25s 预算
#
# 一个源抖一下，后面那一批就别想开始了。本地实例实测（2026-11-16 22:47）：
#
#     [ranks] xbiquge allvisit 抓取失败：…(The read operation timed out)
#     [ranks] xbiquge-lastpost postdate 抓取失败：…(The read operation timed out)
#     [ranks] 刷新超预算（25s），先收手：已完成 6/7，还欠 1 类（lastupdate）
#     —— 同机逐类实测正常只要 0.39~3.97s，全 7 类串起来 13.5s。
#
# 也就是说：**不是站慢，是"重试一次"把两批各拖长了 6.8s**。
# 拿掉重试，最坏 3 × 6 = 18s < 25s —— 账才真的平。
# 代价：单源一次抖就少它这一类的贡献（下轮 30 分钟后还会再来），
# 收益：不会因为一个源抖而让**另一整类榜单停更一轮**。后者更贵。
RANKS_FETCH_RETRIES = 0


def refresh(kinds_: Optional[list[str]] = None, force: bool = True) -> dict[str, Any]:
    """主动刷新榜单。给定时任务和「立即刷新」按钮用。

    force=True 时**无视 TTL 重抓**（定时任务要的就是这个）；否则只补过期的。
    返回一份结果摘要，方便定时任务打日志。

    `pending` = 撞总预算收手时**还没跑完**的类别（这些的缓存保持旧值）。
    """
    _load_from_disk()
    want = [k for k in (kinds_ or [d["kind"] for d in SUPPORTED]) if k in _KINDS]
    started = time.time()
    now = time.time()
    targets = want if force else [
        k for k in want
        if not (_CACHE.get(k) and now - _CACHE[k][0] < _TTL)
    ]

    ok, failed, skipped, held = 0, 0, len(want) - len(targets), 0
    _reset_probe_skips()            # 这一轮的"按探测间隔跳过"从零数

    def _one(k: str) -> Optional[bool]:
        """抓一类。返回 True=成功 / False=失败 / None=跳过（别人正在抓）。"""
        # ⚠ 别和后台自动刷新撞车：同一类榜单同时在抓两次，纯属浪费
        #   （第三方站有速率限制，多抓一次就多一分被限流的风险）。
        #   已经有后台线程在刷 → 跳过，等它写完缓存就是最新的了。
        with _lock:
            if k in _BG or k in _inflight:
                return None
            _inflight.add(k)
        try:
            items = _fetch_one(k)
            if items:
                with _lock:
                    _CACHE[k] = (time.time(), items)
                return True
            # ⚠ 空结果有两种，处置相反（11-16「我们自己的保护 ≠ 远端故障」）：
            #   · 声明支持的源**全被**按探测间隔跳过 → 是我们决定这轮不问（"hold"）；
            #   · 真去抓了、抓回来是空的 → 失败。
            #   混成一笔的话，零产出源一停手，收尾账就变成"失败=5"，
            #   读起来像"五个榜全挂了"，而我们其实一个请求都没发。
            decl = len([s for s in _SOURCES if k in s["kinds"]])
            if decl and _probe_skips_of(k) >= decl:
                return "hold"       # type: ignore[return-value]
            # 抓到空：多半是站点抽风。不覆盖旧缓存，计入 failed。
            return False
        except Exception as e:  # noqa: BLE001
            _log.warning("refresh %s 失败：%s", k, e)
            return False
        finally:
            with _lock:
                _inflight.discard(k)

    done: dict[str, Optional[bool]] = {}
    if targets:
        pool = ThreadPoolExecutor(
            max_workers=min(RANKS_REFRESH_WORKERS, len(targets)))
        futs = {pool.submit(_one, k): k for k in targets}
        try:
            for f in as_completed(futs, timeout=RANKS_REFRESH_BUDGET):
                k = futs[f]
                try:
                    # ⚠ 必须是三态原样保存：True=成功 / False=失败 / None=跳过。
                    #   写 `bool(f.result())` 会把 None 压成 False ——
                    #   "别人正在抓、我跳过"就被算成"抓失败了"，
                    #   统计上凭空多出一批失败（实测就是这么被测试抓到的）。
                    done[k] = f.result()
                except Exception:  # noqa: BLE001
                    done[k] = False
        except Exception:  # noqa: BLE001  超预算（含 futures.TimeoutError）
            # ⚠ 必须点名：这句原来是「已完成 6/7」，而"还欠哪一类"只有
            #   `refresh()` 的返回值里有，而定时任务是**直接调本函数**的
            #   （不经过 /api/ranks/refresh），那一层日志也被丢掉了
            #   —— 于是线上看到"成功 6 / 失败 0"，谁也不知道少了哪一类。
            left = [k for k in targets if k not in done]
            _log.warning("刷新超预算（%.0fs），先收手：已完成 %d/%d，还欠 %d 类（%s）",
                         RANKS_REFRESH_BUDGET, len(done), len(targets),
                         len(left), "、".join(left))
        finally:
            # 不等没回来的慢源 —— 它们在后台自然结束（每次抓取都有 timeout），
            # 这一轮的调用方不该陪着它们等。
            pool.shutdown(wait=False, cancel_futures=True)

    for r in done.values():
        if r is None:
            skipped += 1
        elif r == "hold":
            held += 1
        elif r:
            ok += 1
        else:
            failed += 1
    pending = [k for k in targets if k not in done]
    if ok:
        _save_to_disk()
    # 这一轮真正省下的**源次**（384g 供 5 个类目全停手就是 5）。和 `held`
    # （整类榜完全停手的**类目数**）不是一个单位 —— 见 `log_summary` 那段。
    held_sources = sum(_PROBE_SKIPS.values())
    return {
        "ok": ok, "failed": failed, "skipped": skipped,
        # 「按探测间隔跳过」单列一格：它不是失败，也不该藏在「跳过」里
        # （那个词已经被"别人正在抓"占了）。收尾账必须写出来，否则
        # 一类榜单停止更新会看起来像"一切正常"——这正是 12-01 藏了 170 轮的病。
        "held": held,
        "held_sources": held_sources,
        "pending": len(pending), "pending_kinds": pending,
        "targets": targets, "elapsed": round(time.time() - started, 2),
        # 「成功 7 / 失败 0」不等于"七个榜都是新鲜的"：某个源可能页面 200、
        # 模板改版、解析 0 条（384g 就是这么死了 170 轮）。它既不算成功
        # 也不算失败 —— 必须单独一格，否则收尾那行读起来是"一切正常"。
        "zero_yield": zero_yield_report(),
        "status": cache_status(),
    }


def log_summary(rep: dict[str, Any], source: str = "sched",
                error: str = "") -> None:
    """把一轮刷新的账写进**结构化日志** —— 全仓唯一实现，两个入口都调这里。

    为什么必须收成一份（2026-12-02 实测）
    ------------------------------------
    同一件事原来有两份手写：
      · `/api/ranks/refresh`（手动按钮）→ `log_event(ranks.refresh, …)`，进 app.log；
      · 进程内定时线程（`app/sched.py`）→ `print("  [sched] 榜单刷新完成…")`，
        进的是 serve.py 重定向的**原始 stdout**（`logs/server-*.log`）。
    而生产上每 30 分钟真的在跑的是**后者**。本机实例 11-27 21:16 起到今天
    跑了 216 轮：`logs/app.log` 里 `[ranks]/[sched]` 一共 **0 行**、
    `ranks.refresh` **0 条**；218 行「榜单刷新完成」全躺在
    `logs/server-2026-11-27.log` 里。日报和巡检 grep 的是 app.log ——
    于是"某一类榜单停止更新"在 app.log 侧完全不可见（12-01 那个 384g
    死了 170 轮就是这么藏住的）。

    ⚠ 别再拆成两份写。两份手写的结果不是"多一处保险"，而是"只有被坏数据
      喂过的那一份是对的"（11-29/11-30 的限速话术就是这么分家的）。
    """
    zy = rep.get("zero_yield") or []
    # 取不到的字段写 `?`，**不补 0** —— 补 0 会把"这一轮根本没跑出账"
    # 混成"跑了、成功 0"，两种处置完全相反（11-19/11-24 的老坑）。
    def _v(v: Any) -> str:
        return "?" if v is None else str(v)

    log_event(
        _log, "ranks.refresh",
        logging.ERROR if error else logging.INFO,
        触发=source,
        成功=_v(rep.get("ok")), 失败=_v(rep.get("failed")),
        跳过=_v(rep.get("skipped")),
        # 「零产出停手」是两个口径，必须分开写（2026-12-05 线上实测）：
        #   `零产出跳过` = 整类榜**完全**被停手的类目数（用于把"失败"和"我们不问"分开）；
        #   `零产出停源` = 这一轮真正省下的**源次**（一个源供 5 个类目就算 5 次）。
        # 只写前者会撒谎：384g 的 5 个类目全停了、一个请求都没发，而同一轮里
        # 落霞/笔趣阁照样出条 → 这类榜不算"全停手" → 账上写 `零产出跳过=0`，
        # 读起来是"一切正常、什么都没省"。同一个"源"与"类目"的单位混淆，
        # 也是今天修的那个放行 bug（见 `_probe_hold`）的第二次现身。
        零产出跳过=_v(rep.get("held")),
        零产出停源=_v(rep.get("held_sources")),
        没跑完=_v(rep.get("pending")),
        # 「没跑完」和「谁没跑完」必须同一行：只报个数的话，
        # 运维还得去翻另一行才知道少了哪一类。
        欠=(",".join(rep.get("pending_kinds") or []) or "-"),
        零产出=len(zy),
        零产出源=(",".join(
            "%s×%s分钟" % (d.get("key"), d.get("minutes")) for d in zy) or "-"),
        耗时=_v(rep.get("elapsed")),
        **({"错误": error} if error else {}),
    )


def get_many(kinds: list[str]) -> dict[str, list[dict[str, Any]]]:
    """并发取多类榜单。用于「一次把所有标签的角标都填上」。"""
    _load_from_disk()
    kinds = [k for k in kinds if k in _KINDS]
    if not kinds:
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    # 3 个线程够了 —— 一共就 6 个请求，而且 utils 里有同域限速，
    # 开更多只会一起排队，反而更容易触发对方的风控。
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = {ex.submit(get_rank, k): k for k in kinds}
        for f in as_completed(futs):
            k = futs[f]
            try:
                out[k] = f.result()
            except Exception:  # noqa: BLE001
                out[k] = []
    return out


def kinds() -> list[dict[str, str]]:
    """榜单目录，给前端渲染标签用。"""
    return [dict(d) for d in SUPPORTED]


def clear_cache() -> None:
    """清空内存+磁盘缓存。测试用；也留给「强制重来一次」。"""
    global _loaded
    with _lock:
        _CACHE.clear()
        # ⚠ `_MEMO` 也要清 —— 它缓存的是**抓回来的 HTML**。不清的话
        #   "强制重来一次"仍可能拿到上一次的页面（对用户就是"点了刷新
        #   内容没变"），测试里换一份假网络也会读到上一份假页面。
        _MEMO.clear()
        _loaded = True
        try:
            _DB.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
