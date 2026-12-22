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

print("— 结构性闸门：判据只许一份（别再手写第二道 len>=8）—")
import inspect  # noqa: E402
_src_ext = inspect.getsource(W.extract_toc)
_src_ana = inspect.getsource(W.analyze)
ok("extract_toc 调 short_toc_clean", "short_toc_clean(" in _src_ext)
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
