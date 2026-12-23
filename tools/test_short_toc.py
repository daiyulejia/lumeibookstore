"""3~7 章的短书目被两处「至少 8 条」挡在门外（2026-12-22 复盘《繁花》）。

现场
----
真机探针 20 本，《繁花》唯一 `可读=0`：`候选=1 成书=1 确切=1 可达=0 可读=0`，
`verify.fail 源=registry 原因=这个地址不是目录页`。候选是塔读书页
`https://www.tadu.com/book/1039584/`（繁花 / lin林子，全书 6 章，页面自己
写着「目录（6章）」）。抓下来看，6 条章节链接都在 HTML 里，只是：

  A. `extract_toc(min_items=8)`：这一组只有 6 条 < 8 → 直接跳过 → 0 章。
  B. `analyze()`：`if len(toc) >= 8:` 是第二道同样硬的门 → 就算前面放行，
     也只会落到 chapter/unknown。
  C. 同一 URL 模板组里还混着「免费阅读」按钮 `/book/1039584/1/?isfirstpart=true`
     （`_template` 忽略 query，和章节地址 `/book/<id>/<章id>/` 同组）→ 被当成
     第 1 章或最后 1 章。长书（快穿·繁花 322 章）同样带着这个伪条目。

修法
----
`short_toc_clean()` 做**唯一判据**：3~7 章、标题里的章号恰好 1..N 连续无缺，
返回只含这些章号的列表（顺手清掉伪条目）；否则 None。
`extract_toc` 与 `analyze` 都调它，不认「条目凑够 8 条」的总量门槛。
只认 1..N 连续 —— 只挂「最新章节」的页面（第 10~15 章）首项不是 1，不会被误认。

⚠ 本文件自带全部 HTML 与临时来源库，不依赖本机 registry。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMPDIR = Path(tempfile.mkdtemp(prefix="novel-short-toc-"))
os.environ["NOVEL_REGISTRY"] = str(_TMPDIR / "registry.json")

from app import webfetch as W                              # noqa: E402

ok_n = 0
bad_n = 0
fails: list[str] = []


def ok(name: str, cond: bool, detail="") -> None:
    global ok_n, bad_n
    if cond:
        ok_n += 1
        print(f"  ✓ {name}" + (f"  {detail}" if detail != "" else ""))
    else:
        bad_n += 1
        fails.append(name)
        print(f"  ✗ {name}  {detail}")


def _page(links: list[tuple[str, str]], extra: str = "") -> str:
    body = "".join(f'<a href="{u}">{t}</a>\n' for u, t in links)
    return f"<html><head><title>某书</title></head><body>{body}{extra}</body></html>"


BASE = "https://www.tadu.com/book/1039584/"
# 照抄塔读实测结构：6 条章节 + 同一个 URL 模板组里的「免费阅读」按钮
# （`/book/<id>/1/?isfirstpart=true`，锚文本是书名，`_template` 忽略 query）
TADU_SHORT = _page(
    [(f"https://www.tadu.com/book/1039584/10226967{i}/", f"第{i - 7}章 标题{i - 7}")
     for i in range(8, 14)]
    + [("https://www.tadu.com/book/1039584/1/?isfirstpart=true", "繁花")]
    + [("https://www.tadu.com/book/1039584/1/?isfirstpart=true", "免费阅读")]
    + [("/", "首页"), ("/book/rank", "排行")]
)

print("— 短目录识别（extract_toc）—")
_t = W.extract_toc(TADU_SHORT, BASE)
ok("6 章的塔读书页认成目录（不再 0 章）", len(_t) == 6, f"len={len(_t)}")
ok("章号是 1..6 且顺序正确",
   [c["title"].split()[0] for c in _t] == [f"第{i}章" for i in range(1, 7)],
   str([c["title"] for c in _t]))
ok("「免费阅读」按钮（伪条目）被清掉，不在 6 章里",
   all("繁花" != c["title"] and "免费阅读" != c["title"] for c in _t),
   str([c["title"] for c in _t]))

for n in (3, 8):
    h = _page([(f"https://x.test/b/1/{i}.html", f"第{i}章 题")
               for i in range(1, n + 1)])
    r = W.extract_toc(h, "https://x.test/b/1/")
    ok(f"{n} 章（1..{n} 连续）认成目录", len(r) == n, f"len={len(r)}")

h2 = _page([(f"https://x.test/b/1/{i}.html", f"第{i}章 题") for i in (1, 2)])
ok("2 章（低于短目录下限 3）不认（宁可不认）",
   len(W.extract_toc(h2, "https://x.test/b/1/")) == 0)

h3 = _page([(f"https://x.test/b/1/{i}.html",
             f"第{i}章 题" if i != 4 else "第5章 跳了")
            for i in range(1, 7)])
ok("章号有缺口（1,2,3,5,6,7）不认（可能是残目录）",
   len(W.extract_toc(h3, "https://x.test/b/1/")) == 0)

h4 = _page([(f"https://x.test/b/1/{i}.html", f"第{i + 9}章 题")
            for i in range(1, 8)])
ok("只挂「最新章节」第 10~16 章：首项不是 1 → 不认",
   len(W.extract_toc(h4, "https://x.test/b/1/")) == 0)

h5 = _page([(f"https://x.test/book/{i}.html", f"推荐作品 {i}")
            for i in range(1, 7)])
ok("6 条链接但标题不像章节 → 不认",
   len(W.extract_toc(h5, "https://x.test/book/1/")) == 0)

h5v = _page([(f"https://x.test/vod/{i}.html", f"第{i}集 剧集")
             for i in range(1, 6)])
ok("5 条「第N集」剧集列表 → 不认（别把短剧集当短书目）",
   len(W.extract_toc(h5v, "https://x.test/vod/1/")) == 0)

h6 = _page([(f"https://x.test/b/1/{i}.html", f"第{n}章 题")
            for i, n in enumerate([1, 1, 2, 3, 4, 5], 1)])
ok("章号有重复（1,1,2,3,4,5）→ 不认",
   len(W.extract_toc(h6, "https://x.test/b/1/")) == 0)

print("— 第二道门（analyze 也要放行，不能只修 extract_toc）—")
_orig_fetch = W.fetch_text
try:
    W.fetch_text = lambda url, **kw: (TADU_SHORT, url)
    _d = W.analyze(BASE)
    ok("analyze(6 章塔读书页) → kind=toc 且 6 章",
       _d.get("kind") == "toc" and len(_d.get("toc") or []) == 6,
       f"kind={_d.get('kind')} toc={len(_d.get('toc') or [])}")
    ok("analyze 也清掉伪条目", all(c["title"] != "繁花" for c in _d.get("toc") or []))

    W.fetch_text = lambda url, **kw: (h4, url)
    _d4 = W.analyze("https://x.test/b/1/")
    ok("analyze(最新 10~16 章) 不认成目录（反向）",
       _d4.get("kind") != "toc", f"kind={_d4.get('kind')}")

    W.fetch_text = lambda url, **kw: (h2, url)
    _d2 = W.analyze("https://x.test/b/1/")
    ok("analyze(2 章) 不认成目录（反向）",
       _d2.get("kind") != "toc", f"kind={_d2.get('kind')}")
finally:
    W.fetch_text = _orig_fetch

print("— 长目录里的「书名 / 免费阅读」按钮伪条目（2026-12-23 塔读长书）—")
# 照抄塔读长书实测：详情页顶上的书名链接/免费阅读按钮都指向
# `/book/<id>/1/?isfirstpart=true`，被 `_template`（忽略 query）和章节分进同一组
LONG_MIX = (
    '<html><head><title>某书_作者的小说_某书免费阅读_塔读免费小说</title>'
    '<meta property="og:novel:book_name" content="某书"></head><body>'
    + '<a href="https://www.tadu.com/book/408691/1/?isfirstpart=true" class="bkNm">某书</a>\n'
    + '<a href="https://www.tadu.com/book/408691/1/?isfirstpart=true" class="read">免费阅读</a>\n'
    + "".join(
        f'<a href="https://www.tadu.com/book/408691/{25336980 + i}/">'
        f'第{i}章 标题{i}</a>\n' for i in range(1, 13))
    + "</body></html>"
)
_l = W.extract_toc(LONG_MIX, "https://www.tadu.com/book/408691/")
ok("12 章长目录：混进来的书名链接/免费阅读按钮被剔掉",
   len(_l) == 12, f"len={len(_l)} titles={[c['title'] for c in _l[:3]]}")
ok("第 1 条就是真的第 1 章（不是书页按钮）",
   bool(_l) and _l[0]["title"] == "第1章 标题1"
   and "isfirstpart" not in _l[0]["url"],
   f"first={_l[0] if _l else None}")
ok("内部标记 _raw 不外泄", all("_raw" not in c for c in _l))

# 章号不完整（「第43 小姑娘」少个「章」+ 真实的「上架公告」）也要能剔伪条目，
# 但**不能**顺手剔掉不带章号的真实条目
LONG_GAP = _page(
    [("https://www.tadu.com/book/1051643/1/?isfirstpart=true", "虞运")]
    + [(f"https://www.tadu.com/book/1051643/{102579638 + i}/",
        f"第{i}章 题{i}" if i != 2 else "第2 题二") for i in range(1, 11)]
    + [("https://www.tadu.com/book/1051643/102579999/", "上架公告"),
       ("https://www.tadu.com/book/1051643/102579998/", "番外 后记")],
).replace("<title>某书</title>",
          '<title>虞运_某作者的小说</title>'
          '<meta property="og:novel:book_name" content="虞运">')
_lg = W.extract_toc(LONG_GAP, "https://www.tadu.com/book/1051643/")
ok("章号写法不齐（缺「章」字）仍剔掉书名伪条目",
   all(c["title"] != "虞运" for c in _lg), str([c["title"] for c in _lg[:3]]))
ok("真实的「上架公告 / 番外」不是导航词也不是书名 → 保留",
   any(c["title"] == "上架公告" for c in _lg) and any(c["title"] == "番外 后记" for c in _lg),
   str([c["title"] for c in _lg]))

# 书名只能从 <title> 首段拿到时（没有 og meta）也要剔
LONG_TITLE_ONLY = (
    '<html><head><title>星河旧梦_某人_星河旧梦最新章节</title></head><body>'
    + '<a href="https://x.test/book/7/1/?from=btn">星河旧梦</a>\n'
    + "".join(f'<a href="https://x.test/book/7/{100 + i}/">第{i}章 题</a>\n'
              for i in range(1, 10))
    + "</body></html>"
)
_lt = W.extract_toc(LONG_TITLE_ONLY, "https://x.test/book/7/")
ok("无 og meta 时按 <title> 首段认书名，伪条目仍被剔",
   len(_lt) == 9 and all(c["title"] != "星河旧梦" for c in _lt),
   f"len={len(_lt)}")

# 只有「免费阅读」按钮（地址与章节不同、锚文本是纯导航词）—— 靠 _raw 认出它是导航词
NAV_ONLY = _page(
    [("https://x.test/book/9/1/?btn=read", "免费阅读")]
    + [(f"https://x.test/book/9/{300 + i}/", f"第{i}章 题") for i in range(1, 11)]
)
_no = W.extract_toc(NAV_ONLY, "https://x.test/book/9/")
ok("只有「免费阅读」按钮（独立地址）也被剔掉",
   len(_no) == 10 and all(c["title"] != "免费阅读" for c in _no),
   f"len={len(_no)}")

# 反向：一组几乎全是无章号推荐链接时，不按「书中同名」乱剔
NO_CHAIN = _page(
    [("https://x.test/book/8/1/", "星河旧梦")]
    + [(f"https://x.test/book/8/{200 + i}/", f"推荐作品 {i}") for i in range(1, 10)]
).replace("<title>某书</title>",
          '<title>星河旧梦_某作者</title>'
          '<meta property="og:novel:book_name" content="星河旧梦">')
_nc = W.extract_toc(NO_CHAIN, "https://x.test/book/8/")
ok("反向：整组都没有章号（不是真目录）→ 不拿「书名相同」乱剔",
   any(c["title"] == "星河旧梦" for c in _nc), str([c["title"] for c in _nc[:3]]))

print("— 结构性闸门：判据只许一份（别再手写第二道 len>=8）—")
import inspect  # noqa: E402
_src_ext = inspect.getsource(W.extract_toc)
_src_ana = inspect.getsource(W.analyze)
ok("extract_toc 调 short_toc_clean", "short_toc_clean(" in _src_ext)
ok("extract_toc 调 _drop_toc_buttons（长目录同一个入口，别另写一份）",
   "chapters = _drop_toc_buttons(chapters, _book_keys)" in _src_ext)
ok("extract_toc 返回前 pop 掉内部标记 _raw",
   'c.pop("_raw", None)' in _src_ext)
ok("analyze 的门口认 short_toc_clean(toc)",
   "short_toc_clean(toc)" in _src_ana, _src_ana[:_src_ana.find("quality")][-160:])
ok("analyze 不再有孤零零的 `if len(toc) >= 8:` 硬门槛",
   "if len(toc) >= 8:" not in _src_ana)

print("=" * 62)
print(f"{'全部通过' if not fails else '有失败'}（{ok_n} 通过 / {bad_n} 失败）")
if fails:
    for f in fails:
        print("  ✗", f)
print("=" * 62)
sys.exit(1 if fails else 0)
