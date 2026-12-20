"""正文容器选块：不许被「名字里带 content 的小块」截胡。

现场（2026-12-20，本机当前代码探针《追风筝的人》@www.kepub.net）：

    search.done 书名=追风筝的人 候选=1 可达=1 可读=0
      正文=验1/真0/假1(www.kepub.net:目录能打开，但正文抓不到)
    book.unreadable 地址=https://www.kepub.net/book/31015/10001
      原因="目录能打开，但正文抓不到（多半是付费站或 JS 渲染）"

真实页面：`<div class="main" id="TextContent">` / `<div id="content">` 里是
**5109 字**的完整正文（第二章直接 curl 就有 5399 可见字）；但同页还有一个
211 字的广告弹窗 `<div id="mini-window-content">`（也含 `content`）。

`extract_content()` 第 2 步「常见命名，同一个名字命中多层则取最内层（最短）」
把 211 字的广告块当成了最内层正文 → 抽出 99 字 → `check_content_quality`
判「正文只有 99 字」→ 抽样 `ok=False` → 好书写回 `book.unreadable`、
fail_streak 还会随每次搜索上涨（3 次就从来源库摘掉）。

判据三问：
  ① 只看纯文本长度/密度，不依赖耗时或网络，环境怎么漂都不变；
  ② 把「按密度选块」拆回「取最短」，第 1/2 组立刻红；
  ③ 两个方向都验：广告块在前 / 在后都要选正文；同名多层时仍要选内层、
     不把外层导航带进来；不足 min_chars 的空页仍返回空串。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import webfetch as W                                   # noqa: E402
from app.sources.web import check_content_quality, tidy_content  # noqa: E402

_passed = 0
_fail: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    global _passed
    if ok:
        _passed += 1
        print(f"  ✓ {name}")
    else:
        _fail.append(name)
        print(f"  ✗ {name}" + (f"（{detail}）" if detail else ""))
    return ok


REAL_PARA = "他沿着河岸一直走到天色发白，才在一棵老槐树下坐下来歇脚。"
REAL_TEXT = REAL_PARA * 24          # ~700 字
AD_TEXT = "手机扫码下载官方客户端随身阅读进度同步安全安装打开下载页立即体验" * 7  # ~210 字
assert len(REAL_TEXT) >= 600 and 200 <= len(AD_TEXT) < 300


def _kepub_page(ad_first: bool) -> str:
    """照抄 kepub 章节页的嵌套形状：正文 3 层同名 content，旁边一个广告弹窗。"""
    ad = (f'<div class="ad-b" id="mini-window-content">'
          f'<p>{AD_TEXT}</p><a href="/app">打开下载页</a></div>')
    body = (
        '<div class="block">'
        '  <div class="view_block_1" id="view_block">'
        '    <div class="item_top"><span>追风筝的人</span><span>第二章</span></div>'
        '    <div class="main" id="TextContent">'
        '      <div id="content">'
        f'        <p>{REAL_TEXT}</p>'
        '      </div>'
        '    </div>'
        '  </div>'
        '</div>'
    )
    return (f"<html><body>{ad}{body}</body></html>" if ad_first
            else f"<html><body>{body}{ad}</body></html>")


def main() -> int:
    print("== A. 广告块在前 / 在后，都必须选出真正的正文 ==")
    for label, html in (("广告在前", _kepub_page(True)), ("广告在后", _kepub_page(False))):
        got = W.extract_content(html)
        check(f"{label}：选中的是正文（不是 211 字广告块）",
              REAL_PARA in got and AD_TEXT[:12] not in got and len(got) >= 500,
              f"len={len(got)} head={got[:30]!r}")
        body = W.clean_body(got)
        ok, why = check_content_quality(tidy_content(body, "第二章"))
        check(f"{label}：走完整清洗/质量门是「可读」", ok, why or f"len={len(body)}")
        hint = W.extract_content_hint(html)
        check(f"{label}：学到的容器名可用且带出正文（不是空/不是广告）",
              bool(hint) and REAL_PARA in W.extract_content(html, hint=hint),
              f"hint={hint!r}")
        check(f"{label}：extract_content_hint 不把广告块学成正文",
              "mini-window" not in hint, repr(hint))

    print("\n== B. 反向：同名多层但只有正文（外层带导航链接），仍选内层、不带导航 ==")
    nav = "".join(f'<a href="/c/{i}">分类{i}</a>' for i in range(15))
    nested = (
        '<div id="content-wrap">'
        f'  <div class="nav">{nav}</div>'
        '  <div id="content">'
        f'    <p>{REAL_TEXT}</p>'
        '  </div>'
        '</div>'
    )
    got_nested = W.extract_content(nested)
    check("外层的分类导航没有被拼进正文",
          REAL_PARA in got_nested and "分类0" not in got_nested,
          f"len={len(got_nested)}")
    check("内层正文完整取出", len(got_nested) >= 600, f"len={len(got_nested)}")

    print("\n== C. 反向：高优先级容器名不再压过内容量（word_read 小块 vs article 正文）==")
    prio = (
        '<div class="word_read">'
        f'  <p>{AD_TEXT}</p>'
        '</div>'
        '<div class="article">'
        f'  <p>{REAL_TEXT}</p>'
        '</div>'
    )
    got_prio = W.extract_content(prio)
    check("选的是长正文，不是 210 字的 word_read 小块",
          REAL_PARA in got_prio and AD_TEXT[:12] not in got_prio,
          f"len={len(got_prio)} head={got_prio[:30]!r}")

    print("\n== D. 反向：太短的块不算正文（没有可读正文的页面仍返回空）==")
    tiny = f'<div id="content"><p>{AD_TEXT[:120]}</p></div>'
    check("不足 min_chars 的块不返回", W.extract_content(tiny) == "",
          repr(W.extract_content(tiny)[:40]))
    check("不足 min_chars 的块也学不出 hint", W.extract_content_hint(tiny) == "",
          repr(W.extract_content_hint(tiny)))

    print("\n== E. 反向：最优块不含已知容器名时不瞎学（宁可空，不学错）==")
    unknown = (
        '<div class="word_read">'
        f'  <p>{AD_TEXT[:210]}</p>'
        '</div>'
        '<div class="plain-box">'
        f'  <p>{REAL_TEXT}</p>'
        '</div>'
    )
    check("主块没有已知容器名 → hint 返回空串",
          W.extract_content_hint(unknown) == "",
          repr(W.extract_content_hint(unknown)))
    check("但不给 hint 时仍能按密度选到长正文",
          REAL_PARA in W.extract_content(unknown),
          f"len={len(W.extract_content(unknown))}")

    print("\n" + "=" * 62)
    print(f"通过 {_passed} · 失败 {len(_fail)}")
    for f in _fail:
        print("  ✗ " + f)
    print("=" * 62)
    return 1 if _fail else 0


if __name__ == "__main__":
    sys.exit(main())
