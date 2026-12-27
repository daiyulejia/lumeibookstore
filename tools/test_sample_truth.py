#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
锁定「正文抽样」判据的三分法（2026-12-15）
============================================================================
线上真机复现《鬼吹灯》（本机 8123，当前代码）：

    search.done 书名=鬼吹灯 候选=6 可达=4 可读=4
                正文=验4/真2/假0/未验2 … 耗时ms=16925
    日志：     抽样校验超预算，部分候选未做正文验证

`可读=4` 里有 **2 本根本没验出结论**：

  ① wyshu 的 472 章：目录能开、章节页 `<article class="article-post">` 是空的
     （472 章抽 5 章全是 0 字），`fetch_chapter` 把空串/异常吞成 `""` →
     基类 `sample()` 把空串当成「这个来源没有单章接口」→ 返回 `ok=None` →
     `BookResult.readable` 的「抽过但没结论 = 可读」把**空壳书**放行。
     同样形状还有 kunnu8 / xbqg5200 / web 模板 —— 凡是 `fetch_chapter`
     实现了却返回 `""` 的源，抓取失败都会被当成"没有单章接口"。
  ② 抽样预算到点还在跑的候选：旧 `_sample_one` 在调 `sample()` **之前**
     就写死 `sampled=True`，`sample_ok` 仍是 None → 同样命中「抽过但无结论」
     → 被算成可读；而日志的 `未验2` 与 `可读=4` 放在一起读，像 4 本都验过。

约定（修后）：
  · 来源**没实现** `fetch_chapter`（Gutenberg 这类单页来源）→ `ok=None`，
    抽过算可读（保持原样，这是给它们的口子）。
  · 来源**实现了** `fetch_chapter` 却返回空串 / 抛异常 → `ok=False`，
    点名判假，`readable=False`。
  · 预算/提前收手/断开时还没跑完的 → `sample_cut`、`sampled=False`，
    `readable=False`，账本单开 `未抽=N`（不再混进 `未验`）。
  · `_sample_one` 抛异常 → `sample_ok=False`（没拿到正面证据就是不可读），
    不再留 `ok=None`。

为什么用桩源、不跑真网络：要复现「预算到点还没跑完」只能让抽样挂住；
真站点行为不可控，测试会变成碰运气。
============================================================================
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

# 来源库一定要隔离在临时目录：本节会写 book.unreadable 的失败账，
# 不隔离就会污染真实 cache/registry.json（与 test_discover_async 同法）。
os.environ["NOVEL_REGISTRY"] = str(
    Path(tempfile.mkdtemp(prefix="nd-sample-truth-")) / "registry.json")

from app import engine as E                              # noqa: E402
from app import registry as R                            # noqa: E402
from app import utils as U                               # noqa: E402
from app.models import Book, BookResult, Chapter         # noqa: E402
from app.sources.base import Source                      # noqa: E402

ok_n = 0
bad_n = 0


def ok(m):
    global ok_n
    ok_n += 1
    print(f"  ✓ {m}")


def bad(m):
    global bad_n
    bad_n += 1
    print(f"  ✗ {m}")


def section(t):
    print(f"\n── {t} " + "─" * max(0, 56 - len(t)))


KW = "鬼吹灯"
LONG_TEXT = "白纸人和鼠友。胡八一摸了摸怀里的罗盘，又看了看远处黑黢黢的山影。" * 30


class _FakeBase(Source):
    """最小可用的造假源：目录 3 章，探测可开。"""

    display = "假源"
    priority = 1
    enabled = True

    def search(self, kw):
        return [BookResult(title=kw, author="天下霸唱", source=self.name,
                           url=f"http://{self.name}/1")]

    def probe(self, r):
        return {"ok": True, "chapters": 3, "note": "", "ms": 1}

    def probe_limit(self):
        return 4

    def note_probe(self, ms):
        pass

    def get_chapters(self, r):
        return [Chapter(index=i, title=f"第{i}章", url=f"http://{self.name}/{i}")
                for i in (1, 2, 3)]

    def fetch(self, r, progress=None, limit=None, stop=None):
        return Book(title=r.title, source=self.name, url=r.url)


class EmptyChapterSrc(_FakeBase):
    """实现了 `fetch_chapter` 却永远返回空串 —— wyshu 空壳书 / 吞异常的源。"""
    name = "silentempty"

    def fetch_chapter(self, chapter):
        return ""


class GoodTextSrc(_FakeBase):
    """反向：正文能读出来 → 必须判真。"""
    name = "goodtext"

    def fetch_chapter(self, chapter):
        return LONG_TEXT


class NoApiSrc(_FakeBase):
    """**不**实现 `fetch_chapter` —— Gutenberg 这类单页来源，照旧 ok=None。

    没有它，上面的修复可以被改成「空串一律判假」而测试照样绿，
    那会把单页来源全都打成不可读。
    """
    name = "noapi"


class BoomSampleSrc(_FakeBase):
    """`sample()` 自己抛**确定性**异常（页面不存在）—— 必须判假。"""
    name = "boomsample"

    def sample(self, r, chapters=None):
        raise RuntimeError("HTTP 404：页面不存在")


class TransientSampleSrc(_FakeBase):
    """`sample()` 自己抛**瞬时**异常（连接被远程关闭）—— 无结论，不判假。"""
    name = "transientsample"

    def sample(self, r, chapters=None):
        raise RuntimeError("连接被远程关闭")


class SlowSampleSrc(_FakeBase):
    """抽样挂住（等 Event），用来复现「预算到点还没跑完」。"""
    name = "slowsample"

    def __init__(self):
        self.release = threading.Event()
        self.finished = threading.Event()

    def sample(self, r, chapters=None):
        self.release.wait(30)
        self.finished.set()
        return {"ok": True, "chars": 999, "note": ""}


class HangFetchSampleSrc(_FakeBase):
    """抽样真的走 fetch_text，访问一个只 accept 不回包的本机端口。"""
    name = "hangfetch"

    def __init__(self, url):
        self.url = url

    def sample(self, r, chapters=None):
        from app.sources.base import sample_error_info
        try:
            text = U.fetch_text(self.url)
        except Exception as e:  # noqa: BLE001
            return sample_error_info(e)
        return {"ok": True, "chars": len(text or ""), "note": ""}


class HangFetchProbeSrc(_FakeBase):
    """探测真的走 fetch_text（和真实来源的 probe 同一条路）。"""
    name = "hangprobe"

    def probe(self, r):
        U.fetch_text("https://hang.test/toc/1")
        return {"ok": True, "chapters": 1, "note": "", "ms": 1}


class BaseProbeCoolSrc(Source):
    """**不覆写** probe，走基类 `Source.probe` → read_toc 抛本地冷却。"""
    name = "baseprobecool"
    display = "基类探测冷却"
    priority = 1
    enabled = True

    def search(self, kw):
        return [BookResult(title=kw, source=self.name,
                           url="http://baseprobecool/1")]

    def read_toc(self, result, *, full=False):
        from app.errors import LocalCooldown
        raise LocalCooldown(30.0, "baseprobecool.test")

    def get_chapters(self, r): return []
    def fetch(self, *a, **k): raise AssertionError("不该走到这")


class BaseProbeBudgetSrc(BaseProbeCoolSrc):
    """**不覆写** probe，走基类 `Source.probe` → read_toc 抛 BudgetSpent。"""
    name = "baseprobebudget"
    display = "基类探测预算"
    priority = 1

    def search(self, kw):
        return [BookResult(title=kw, source=self.name,
                           url="http://baseprobebudget/1")]

    def read_toc(self, result, *, full=False):
        from app.errors import BudgetSpent
        raise BudgetSpent("模拟：探测段墙钟到点")


class LateProbeSrc(Source):
    """探测会晚点返回 ok=True —— 用来抓「超预算后后台线程又回写 available」。"""
    name = "lateprobe"
    display = "晚回探测源"
    priority = 1
    enabled = True

    def search(self, kw):
        return [BookResult(title=kw, source=self.name, url="http://lateprobe/1")]

    def probe(self, r):
        time.sleep(0.35)
        return {"ok": True, "chapters": 3, "note": "", "ms": 350}

    def get_chapters(self, r): return []
    def fetch(self, *a, **k): raise AssertionError("不该走到这")


class _HangClient:
    """替身 HTTP 客户端：按传进来的 timeout 睡满再抛读超时。

    为什么不连本机端口：`fetch_text` 的安全闸门会拒绝内网地址
    （`BlockedURL`），那样测的是安全策略而不是墙钟。这里把客户端换掉，
    记录**每次请求实际拿到的 timeout**——这就是被墙钟夹过的证据。
    """

    def __init__(self, cap: float = 30.0):
        self.timeouts: list = []
        self.stop = threading.Event()
        self.called = threading.Event()
        self.cap = cap

    def get(self, url, **kw):
        to = kw.get("timeout")
        self.timeouts.append(to)
        self.called.set()
        wait = float(to) if isinstance(to, (int, float)) else 4.0
        self.stop.wait(min(wait, self.cap))
        raise httpx.ReadTimeout("timed out")

    def close(self):
        self.stop.set()


def _run() -> int:
    print("=" * 62)
    print("正文抽样判据：空壳 / 无接口 / 异常 / 预算截断")
    print("=" * 62)

    # -----------------------------------------------------------------
    section("1. 基类 sample() 三态分家（纯逻辑）")
    r = BookResult(title=KW, source="silentempty", url="http://silentempty/1")
    r.available = True      # 目录可达；可读性只看正文抽样
    info = EmptyChapterSrc().sample(r)
    if info.get("ok") is False:
        ok(f"实现了 fetch_chapter 却返回空串 → ok=False（{info.get('note')}）")
    else:
        bad(f"空壳章节页得到 ok={info.get('ok')!r}、note={info.get('note')!r} —— "
            f"旧行为是 None，会被 readable 当可读放行")
    r.sample_ok = info.get("ok")
    r.sampled = True
    if r.readable is False:
        ok("空壳书 readable=False（用户不会看到绿标点进去一个字没有）")
    else:
        bad("空壳书 readable 仍为 True —— 判据还能放行空正文")

    r2 = BookResult(title=KW, source="goodtext", url="http://goodtext/1")
    r2.available = True
    info2 = GoodTextSrc().sample(r2)
    r2.sample_ok = info2.get("ok")
    r2.sampled = True
    if info2.get("ok") is True and r2.readable is True:
        ok(f"正文能读到 {len(LONG_TEXT)} 字 → ok=True 且 readable=True（反向，没把好源一起打死）")
    else:
        bad(f"正常正文被误判：{info2!r} readable={r2.readable}")

    r3 = BookResult(title=KW, source="noapi", url="http://noapi/1")
    r3.available = True
    info3 = NoApiSrc().sample(r3)
    r3.sample_ok = info3.get("ok")
    r3.sampled = True
    if info3.get("ok") is None and r3.readable is True:
        ok("没实现 fetch_chapter 的单页来源 → ok=None 且按约定算可读（照旧）")
    else:
        bad(f"单页来源口子被堵死了：ok={info3.get('ok')!r} readable={r3.readable} —— "
            f"Gutenberg 这类来源会被误判不可读")

    # -----------------------------------------------------------------
    section("2. 引擎端到端：空壳源 / 正常源 / 抽异常源")
    # 压掉扇出等待（与 test_discover_fallback 同法）
    E.SEARCH_HARD_DEADLINE = 2.0
    E.SEARCH_SOFT_DEADLINE = 1.0
    E.SEARCH_MIN_WAIT = 0.2
    E.SEARCH_GRACE = 0.5

    st: dict = {}
    res = E.Engine(sources=[EmptyChapterSrc()]).search(
        KW, probe=True, sample=True, discover=False, stats=st)
    if st.get("readable") == 0 and res and all(not x.readable for x in res):
        ok(f"空壳源整轮 可读={st.get('readable')}（不再把空壳算可读）")
    else:
        bad(f"空壳源整轮 可读={st.get('readable')} res.readable="
            f"{[x.readable for x in res]} —— 用户仍会拿到假绿标")
    fails = st.get("sample_failed") or []
    if (len(fails) == 1 and fails[0][0] == "silentempty"
            and "正文抓不到" in (fails[0][1] or "")):
        ok(f"判假点名 host+原因：{fails[0]}")
    else:
        bad(f"sample_failed={fails!r} —— 判假没点名/原因丢了，"
            f"复盘看不出是哪个站、为什么")
    if st.get("sample_unverified") == 0:
        ok("sample_unverified=0（空壳不再混进「无结论」那一格）")
    else:
        bad(f"sample_unverified={st.get('sample_unverified')} —— 空壳被记成无结论")

    st2: dict = {}
    res2 = E.Engine(sources=[GoodTextSrc()]).search(
        KW, probe=True, sample=True, discover=False, stats=st2)
    if (st2.get("readable") == 1 and st2.get("sample_ok_n") == 1
            and not (st2.get("sample_failed") or [])):
        ok(f"正常源整轮 可读=1 真=1（反向）")
    else:
        bad(f"正常源被误伤：readable={st2.get('readable')} "
            f"sample_ok_n={st2.get('sample_ok_n')} failed={st2.get('sample_failed')}")

    st3: dict = {}
    res3 = E.Engine(sources=[BoomSampleSrc()]).search(
        KW, probe=True, sample=True, discover=False, stats=st3)
    if (st3.get("readable") == 0 and st3.get("sample_ok_n") == 0
            and len(st3.get("sample_failed") or []) == 1):
        ok("sample() 抛异常 → 判假点名（不留 ok=None 当可读）")
    else:
        bad(f"抽样异常被吞成可读/无结论：readable={st3.get('readable')} "
            f"failed={st3.get('sample_failed')}")

    # 瞬时网络异常（连接被重置/超时）→ 无结论，不是判假；不算可读、不点名到假
    st4: dict = {}
    res4 = E.Engine(sources=[TransientSampleSrc()]).search(
        KW, probe=True, sample=True, discover=False, stats=st4)
    inconc4 = st4.get("sample_inconclusive") or []
    if (st4.get("readable") == 0 and not (st4.get("sample_failed") or [])
            and len(inconc4) == 1 and "transientsample" in inconc4[0][0]
            and "连接" in inconc4[0][1]):
        ok(f"瞬时异常 → 无结论点名（不算假、不算可读）：{inconc4[0]}")
    else:
        bad(f"瞬时异常被算成假或可读：readable={st4.get('readable')} "
            f"failed={st4.get('sample_failed')} inconclusive={inconc4}")
    r4t = [x for x in res4 if x.url.startswith("http://transientsample")][0]
    if (r4t.sample_ok is None and r4t.sample_inconclusive
            and r4t.readable is False):
        ok("瞬时异常候选：sample_ok=None / inconclusive=True / readable=False")
    else:
        bad(f"瞬时异常候选状态不对：ok={r4t.sample_ok} "
            f"inconc={r4t.sample_inconclusive} readable={r4t.readable}")

    # -----------------------------------------------------------------
    section("3. 预算到点还没跑完 → 标截断、不算可读、之后也不回写")
    slow = SlowSampleSrc()
    eng = E.Engine(sources=[slow])
    r4 = BookResult(title=KW, author="天下霸唱", source="slowsample",
                    url="http://slowsample/1")
    r4.available = True
    t0 = time.time()
    aborted = eng.verify_samples([r4], budget=0.3)
    dt = time.time() - t0
    if dt < 3.0:
        ok(f"verify_samples 到点就收（{dt:.2f}s，没等挂住的正文）")
    else:
        bad(f"verify_samples 拖了 {dt:.1f}s —— 预算没生效")
    if r4.sampled is False and r4.sample_cut is True and r4.readable is False:
        ok("被预算截断的候选：sampled=False / sample_cut=True / readable=False")
    else:
        bad(f"截断候选 sampled={r4.sampled} cut={r4.sample_cut} "
            f"readable={r4.readable} —— 没验完的不许算可读")
    slow.release.set()
    slow.finished.wait(5)
    time.sleep(0.15)   # 让后台线程把回过神来的那一步走完
    if r4.sampled is False and r4.sample_ok is None:
        ok("截断之后后台线程跑完也不回写（不会翻供成可读）")
    else:
        bad(f"截断候选事后被写回：sampled={r4.sampled} sample_ok={r4.sample_ok}")

    # 整轮搜索的账本：可达但被预算砍掉的候选必须落在 `未抽=` 里、不算可读
    old_budget = E.SAMPLE_BUDGET
    E.SAMPLE_BUDGET = 0.4
    slow2 = SlowSampleSrc()
    st_cut: dict = {}
    try:
        E.Engine(sources=[slow2]).search(
            KW, probe=True, sample=True, discover=False, stats=st_cut)
    finally:
        slow2.release.set()
        slow2.finished.wait(5)
        E.SAMPLE_BUDGET = old_budget
    line = E.sample_ledger(st_cut).get("正文", "")
    if st_cut.get("sample_unsampled", 0) >= 1 and "未抽" in line:
        ok(f"整轮搜索账本把被砍的候选写出来：{line}")
    else:
        bad(f"整轮搜索账本没记被砍的候选：sample_unsampled="
            f"{st_cut.get('sample_unsampled')!r} 正文={line!r}")
    if st_cut.get("readable") == 0:
        ok("被砍的候选不算可读：可读=0")
    else:
        bad(f"被砍的候选仍被算成可读：可读={st_cut.get('readable')}")

    # -----------------------------------------------------------------
    section("4. 账本 `正文=` 的格子：未抽单开一格，不沉默截断")
    led = E.sample_ledger
    v = led({"sampled": 2, "sample_ok_n": 2, "sample_failed": [],
             "sample_unverified": 0, "sample_unsampled": 2})["正文"]
    if "未抽2" in v and "验2/真2/假0/未验0" in v:
        ok(f"有截断候选时账本写出来：{v}")
    else:
        bad(f"截断候选在账本里看不见：{v!r}")

    v2 = led({"sampled": 2, "sample_ok_n": 1, "sample_failed": [("h.com", "x")],
              "sample_unverified": 0, "sample_unsampled": 0})["正文"]
    if "未抽" not in v2:
        ok(f"没有截断时不打未抽（不制造噪声）：{v2}")
    else:
        bad(f"没有截断却打了未抽：{v2!r}")

    v3 = led({"sampled": 0, "sample_ok_n": 0, "sample_failed": [],
              "sample_unverified": 0, "sample_unsampled": 2})["正文"]
    if v3 != "-" and "未抽2" in v3:
        ok(f"全部被截断（sampled=0）不再装成「没跑过 -」：{v3}")
    else:
        bad(f"全部被截断时账本写 {v3!r} —— 会被读成「压根没抽样」")

    if led(None) == {"正文": "-"}:
        ok("没跑抽样（stats=None）仍是 '-'")
    else:
        bad(f"sample_ledger(None)={led(None)!r}")

    v4 = led({"sampled": 1, "sample_ok_n": 0, "sample_failed": [],
              "sample_unverified": 0, "sample_unsampled": 0,
              "sample_inconclusive": [("slow.test", "响应超时")]})["正文"]
    if "无结论1(slow.test:响应超时)" in v4 and "假0" in v4:
        ok(f"抽过但无结论单开一格并点名：{v4}")
    else:
        bad(f"无结论候选在账本里看不见/混进判假：{v4!r}")

    # 恒等式：可读 <= 真 + 未验；验 = 真 + 假 + 未验
    full = st  # 空壳源那一轮
    lhs = full.get("sampled", 0)
    rhs = (full.get("sample_ok_n", 0) + len(full.get("sample_failed") or [])
           + full.get("sample_unverified", 0))
    if lhs == rhs and full.get("readable", 0) <= (
            full.get("sample_ok_n", 0) + full.get("sample_unverified", 0)):
        ok(f"账本恒等式成立：验{lhs} = 真+假+未验{rhs}，可读≤真+未验")
    else:
        bad(f"账本算术不平：验={lhs} 真+假+未验={rhs} "
            f"可读={full.get('readable')}")

    # -----------------------------------------------------------------
    section("5. 正文抽样判假 → 回流来源库失败账（2026-12-16）")
    # 现场：`book.washai.net` 的条目在库里 ok=2/fail=None，本轮 verify.ok
    # 目录章=100，抽样判假（目录能开、正文抓不到），库里却纹丝不动 →
    # 下一轮仍 `lib_fail_streak=0`，"库里有"继续把搜索引擎挡掉。
    reg_url = "https://book.washai.net/book/indexList-1262260513468563744.html"
    R.note_book(reg_url, title="假书", host="book.washai.net", chapters=100,
                ok=True)
    b0 = R.known_book(reg_url)
    if int(b0.get("fail", 0) or 0) == 0 and int(b0.get("fail_streak", 0) or 0) == 0:
        ok("种子：库条目 ok=1 / fail_streak=0（健康的假书页）")
    else:
        bad(f"种子失败：{b0!r}")

    eng5 = E.Engine(sources=[EmptyChapterSrc()])
    r5 = BookResult(title="假书", source="silentempty", url=reg_url)
    r5.available = True
    eng5._sample_one(r5)
    b1 = R.known_book(reg_url)
    if (r5.sample_ok is False and int(b1.get("fail_streak", 0) or 0) == 1
            and int(b1.get("fail", 0) or 0) == 1):
        ok(f"抽样判假写回：fail_streak=1 / fail=1（{r5.sample_note[:16]}…）")
    else:
        bad(f"抽样判假没写回：sample_ok={r5.sample_ok} 库={b1!r}")

    from app import discovery as D
    from app.sources import web as W
    hit = D.from_registry("假书")
    if hit and int(hit[0].lib_fail_streak or 0) == 1:
        ok("from_registry 带出 lib_fail_streak=1（下一轮不再短路联网）")
    else:
        bad(f"from_registry 未带出失败次数：{[getattr(x, 'lib_fail_streak', None) for x in hit]}")

    called: list = []
    old_discover = D.discover
    try:
        D.discover = lambda *a, **k: (called.append(1) or [])
        W.DiscoveredSource().search("假书")
    finally:
        D.discover = old_discover
    if called:
        ok("库命中但曾失败 → 仍出去问引擎（不是命中即 return）")
    else:
        bad("库命中后直接 return：引擎一次没问，死书永远占唯一候选")

    # 抽样抛异常的那条路也要回流（不是只有 normal 分支）
    boom_url = "https://book.washai.net/book/boom.html"
    R.note_book(boom_url, title="异常书", host="book.washai.net", chapters=3, ok=True)
    r5b = BookResult(title="异常书", source="boomsample", url=boom_url)
    r5b.available = True
    E.Engine(sources=[BoomSampleSrc()])._sample_one(r5b)
    b1b = R.known_book(boom_url)
    if (r5b.sample_ok is False and int(b1b.get("fail_streak", 0) or 0) == 1):
        ok("sample() 抛异常判假也写回失败账")
    else:
        bad(f"异常分支没写回：sample_ok={r5b.sample_ok} 库={b1b!r}")

    # 反向：瞬时异常（超时/连接被重置）不能回流失败账（不是判假）
    trans_url = "https://book.washai.net/book/transient.html"
    R.note_book(trans_url, title="瞬时书", host="book.washai.net",
                chapters=3, ok=True)
    r5c = BookResult(title="瞬时书", source="transientsample", url=trans_url)
    r5c.available = True
    E.Engine(sources=[TransientSampleSrc()])._sample_one(r5c)
    b1c = R.known_book(trans_url)
    if (r5c.sample_ok is None and r5c.sample_inconclusive
            and r5c.readable is False
            and int(b1c.get("fail", 0) or 0) == 0
            and int(b1c.get("fail_streak", 0) or 0) == 0):
        ok("反向：瞬时异常 → 无结论（不回流失败账、不算可读）")
    else:
        bad(f"瞬时异常被写成假/写回库：kind={r5c.sample_ok} "
            f"inconc={r5c.sample_inconclusive} lib={b1c!r}")

    # 反向 1：正文能读 → 不许记失败
    good_url = "https://book.washai.net/book/good.html"
    R.note_book(good_url, title="好书", host="book.washai.net", chapters=3, ok=True)
    eng5b = E.Engine(sources=[GoodTextSrc()])
    r6 = BookResult(title="好书", source="goodtext", url=good_url)
    r6.available = True
    eng5b._sample_one(r6)
    b2 = R.known_book(good_url)
    if b2 and int(b2.get("fail", 0) or 0) == 0 and not b2.get("fail_streak"):
        ok("反向：正文正常的库条目不被记失败（不误杀好源）")
    else:
        bad(f"正常正文被记了失败账：{b2!r}")

    # 反向 2：不在库里的临时候选 → 不凭空造一条失败记录
    ghost = "https://ghost.example.com/book/1/"
    r7 = BookResult(title="幽灵", source="silentempty", url=ghost)
    r7.available = True
    E.Engine(sources=[EmptyChapterSrc()])._sample_one(r7)
    if R.known_book(ghost) == {} and r7.sample_ok is False:
        ok("反向：库外候选只判假、不往库里造幽灵失败记录")
    else:
        bad(f"库外候选被写进库：{R.known_book(ghost)!r} sample_ok={r7.sample_ok}")

    # 反向 3：域名正在我们自己的限流冷却里 → 空正文可能是本地保护，不记失败
    cool_url = "https://cool.test/book/1/"
    R.note_book(cool_url, title="冷却书", host="cool.test", chapters=3, ok=True)
    U.mark_blocked(cool_url, 60, why="测试冷却")
    r8 = BookResult(title="冷却书", source="silentempty", url=cool_url)
    r8.available = True
    E.Engine(sources=[EmptyChapterSrc()])._sample_one(r8)
    b3 = R.known_book(cool_url)
    if int(b3.get("fail", 0) or 0) == 0 and int(b3.get("fail_streak", 0) or 0) == 0:
        ok("反向：本地冷却期间的抽样假不回流失败账（不把自己的保护记成站死）")
    else:
        bad(f"本地冷却被记成书死：{b3!r}")
    U.cooldown_clear()

    # -----------------------------------------------------------------
    section("6. 抽样墙钟：单请求超时不许超过整段预算；到点是无结论")
    from app.errors import BudgetSpent
    from app.registry import site_fault_why
    from app.sources.base import sample_error_inconclusive

    # 6A. 墙钟已过 → fetch_text 立刻 BudgetSpent（不再发请求）；不算站点的账
    with U.wall_deadline(time.time() - 0.1), U.fast_mode(retries=0, timeout=5.0):
        try:
            U.fetch_text("http://127.0.0.1:9/never")
            e_recip = None
        except Exception as e:  # noqa: BLE001
            e_recip = e
    if isinstance(e_recip, BudgetSpent) and site_fault_why(e_recip) is None:
        ok("墙钟用尽 → BudgetSpent，且 site_fault_why=None（不记站死）")
    else:
        bad(f"墙钟用尽没抛 BudgetSpent / 被记成站账：{e_recip!r}")

    # 6B. 单请求超时被夹到剩余墙钟内（fast_mode 仍是 12s）
    hc = _HangClient()
    old_get_client = U.get_client
    try:
        U.get_client = lambda *a, **k: hc
        t0 = time.time()
        with U.wall_deadline(time.time() + 0.35), U.fast_mode(
                retries=0, timeout=12.0):
            try:
                U.fetch_text("https://hang.test/chapter/1")
                e_hang = None
            except Exception as e:  # noqa: BLE001
                e_hang = e
        dt_hang = time.time() - t0
    finally:
        U.get_client = old_get_client
        hc.close()
    got_to = hc.timeouts[0] if hc.timeouts else None
    if (dt_hang < 3.0 and e_hang is not None and got_to is not None
            and float(got_to) <= 0.6
            and sample_error_inconclusive(e_hang)):
        ok(f"慢响应按剩余墙钟收手（{dt_hang:.2f}s，传给客户端 timeout={got_to} "
           f"而不是 12s）且归为无结论")
    else:
        bad(f"单请求超时没认墙钟：dt={dt_hang:.2f}s timeout={got_to!r} "
            f"err={e_hang!r}")

    # 6C. _sample_one 收到墙钟：挂住的正文 → 很快返回、无结论、不写回
    hc2 = _HangClient()
    hang_url = "https://book.washai.net/book/hang.html"
    try:
        U.get_client = lambda *a, **k: hc2
        R.note_book(hang_url, title="慢书", host="book.washai.net",
                    chapters=3, ok=True)
        r9 = BookResult(title="慢书", source="hangfetch", url=hang_url)
        r9.available = True
        eng6 = E.Engine(sources=[HangFetchSampleSrc(
            "https://hang.test/chapter/1")])
        t0 = time.time()
        eng6._sample_one(r9, deadline=time.time() + 0.35)
        dt_one = time.time() - t0
        b9 = R.known_book(hang_url)
    finally:
        U.get_client = old_get_client
        hc2.close()
    if (dt_one < 3.0 and r9.sampled is True and r9.sample_ok is None
            and r9.sample_inconclusive is True and r9.readable is False):
        ok(f"_sample_one 按墙钟收手（{dt_one:.2f}s）→ 无结论、不算可读")
    else:
        bad(f"_sample_one 没认墙钟/判成别的：dt={dt_one:.2f} ok={r9.sample_ok} "
            f"inconc={r9.sample_inconclusive} readable={r9.readable}")
    if int(b9.get("fail", 0) or 0) == 0 and int(b9.get("fail_streak", 0) or 0) == 0:
        ok("墙钟到点的慢书不回流失败账（超时≠判假）")
    else:
        bad(f"慢书被写回死账：{b9!r}")

    # 6D. 单本抽样上限：整段预算还有 10s，也不许一个慢候选吃满它
    hc3 = _HangClient()
    old_book_to = E.SAMPLE_BOOK_TIMEOUT
    try:
        U.get_client = lambda *a, **k: hc3
        E.SAMPLE_BOOK_TIMEOUT = 0.35
        r10 = BookResult(title="慢书2", source="hangfetch",
                         url="https://book.washai.net/book/hang2.html")
        r10.available = True
        eng7 = E.Engine(sources=[HangFetchSampleSrc(
            "https://hang.test/chapter/2")])
        t0 = time.time()
        eng7._sample_one(r10, deadline=time.time() + 10.0)
        dt_cap = time.time() - t0
    finally:
        E.SAMPLE_BOOK_TIMEOUT = old_book_to
        U.get_client = old_get_client
        hc3.close()
    if (dt_cap < 3.0 and r10.sampled is True and r10.sample_ok is None
            and r10.sample_inconclusive is True):
        ok(f"单本上限生效：整段还剩 10s 时 {dt_cap:.2f}s 就收手（无结论）")
    else:
        bad(f"单本上限没生效：dt={dt_cap:.2f}s ok={r10.sample_ok} "
            f"inconc={r10.sample_inconclusive}")

    # -----------------------------------------------------------------
    section("7. 探测墙钟：整段预算要传到每一跳；到点=未验完，不是打不开")
    # 2026-12-27 现场《快穿·繁花》：
    #   search.done 书名=快穿·繁花 候选=1 成书=1 确切=0 可达=0 可读=0
    #               探测=2轮/探1个/跳过已验1/冷却0 耗时ms=16019
    #   09:06:21 探测开始 → 09:06:31 探测超预算 → 后台线程还在跑（跑完零 verify 账）
    # 根因：`_probe_one` 只 `fast_mode()`（默认 12s + 1 次重试），不认整段墙钟；
    # `probe_all` 的 deadline 只用于"等不等它"。12-18 只修了抽样那一段。
    from app.errors import BudgetSpent, LocalCooldown

    # 7A. `_probe_one` 收到 deadline：慢请求按剩余墙钟收手、未验完、不发第二枪
    hc = _HangClient(cap=1.0)
    old_get_client = U.get_client
    try:
        U.get_client = lambda *a, **k: hc
        engA = E.Engine(sources=[HangFetchProbeSrc()])
        rA = BookResult(title="探测慢书", source="hangprobe",
                        url="http://hangprobe/1")
        t0 = time.time()
        engA._probe_one(rA, deadline=time.time() + 0.35)
        dtA = time.time() - t0
    finally:
        U.get_client = old_get_client
        hc.close()
    got_to = hc.timeouts[0] if hc.timeouts else None
    if (dtA < 1.2 and got_to is not None and float(got_to) <= 0.6
            and rA.available is None and rA.probe_cut is True
            and len(hc.timeouts) == 1):
        ok(f"探测按整段墙钟收手（{dtA:.2f}s，传给客户端 timeout={got_to}），"
           f"只发一枪不重试 → 未验证且 probe_cut=True")
    else:
        bad(f"探测没认整段墙钟：dt={dtA:.2f}s timeout={got_to!r} "
            f"n={len(hc.timeouts)} available={rA.available} "
            f"cut={rA.probe_cut} note={rA.note!r}")

    # 7B. 基类 `Source.probe` 必须把 BudgetSpent / LocalCooldown 放出来
    #     （原来 `except Exception` 全吞成 ok=False → 冷却不进账、无结论被当判假）
    engB = E.Engine(sources=[BaseProbeCoolSrc(), BaseProbeBudgetSrc()])
    talB: dict = {}
    outB_cool = engB.probe_all(
        BaseProbeCoolSrc().search("基类冷却"), tally=talB)
    outB_bud = engB.probe_all(
        BaseProbeBudgetSrc().search("基类预算"), tally=talB)
    rBc = outB_cool[0] if outB_cool else None
    rBb = outB_bud[0] if outB_bud else None
    if (rBc is not None and rBc.available is False
            and rBc.probe_cooled is True and talB.get("cooled") == 1
            and "冷却1" in E.probe_ledger(talB)["探测"]):
        ok("基类 probe 的本地冷却不再被吞：available=False、probe_cooled=True、"
           f"账本 {E.probe_ledger(talB)['探测']}")
    else:
        bad(f"基类 probe 吞了本地冷却：avail={getattr(rBc, 'available', None)} "
            f"cooled_flag={getattr(rBc, 'probe_cooled', None)} tally={talB}")
    if (rBb is not None and rBb.available is None and rBb.probe_cut is True
            and talB.get("cut") == 1 and "未验1" in E.probe_ledger(talB)["探测"]):
        ok("基类 probe 的 BudgetSpent → available=None(未验证) + 账本 "
           f"{E.probe_ledger(talB)['探测']}")
    else:
        bad(f"BudgetSpent 被当成判假：avail={getattr(rBb, 'available', None)} "
            f"cut={getattr(rBb, 'probe_cut', None)} tally={talB}")

    # 7C. 预算到点后后台线程晚点跑完，也不许回写 available（像 sample_cut 一样）
    late = LateProbeSrc()
    engC = E.Engine(sources=[late])
    rC = BookResult(title="晚回书", source="lateprobe", url="http://lateprobe/1")
    talC: dict = {}
    t0 = time.time()
    engC.probe_all([rC], budget=0.1, tally=talC)
    dtC = time.time() - t0
    time.sleep(0.45)
    if (dtC < 0.8 and rC.available is None and rC.probe_cut is True
            and talC.get("cut") == 1 and "未验1" in E.probe_ledger(talC)["探测"]):
        ok(f"超预算 {dtC:.2f}s 返回；晚到的 probe 结果不覆盖状态（available 仍 None）、"
           f"账本点名 未验1")
    else:
        bad(f"超预算候选被后台回写/账本没记：dt={dtC:.2f}s "
            f"available={rC.available} cut={rC.probe_cut} tally={talC}")

    # 7C2. probe_all 的整段 deadline 必须**传进 worker**（不是只用于"等不等"）
    #      旧代码只 `fast_mode()` 默认 12s 超时 → 请求拿到的 timeout 是 12s
    hc2 = _HangClient(cap=1.0)
    old_get_client = U.get_client
    try:
        U.get_client = lambda *a, **k: hc2
        engC2 = E.Engine(sources=[HangFetchProbeSrc()])
        rC2 = BookResult(title="整段慢书", source="hangprobe",
                         url="http://hangprobe/2")
        talC2: dict = {}
        t0 = time.time()
        engC2.probe_all([rC2], budget=0.2, tally=talC2)
        dtC2 = time.time() - t0
        hc2.called.wait(0.5)
        time.sleep(0.05)
    finally:
        U.get_client = old_get_client
        hc2.close()
    toC2 = hc2.timeouts[0] if hc2.timeouts else None
    if (dtC2 < 0.9 and toC2 is not None and float(toC2) <= 0.5
            and rC2.available is None and rC2.probe_cut is True
            and talC2.get("cut") == 1):
        ok(f"probe_all 把整段 deadline 传进了 worker：单请求 timeout={toC2} "
           f"（不是 12s）、{dtC2:.2f}s 返回、未验完")
    else:
        bad(f"probe_all 没把墙钟传进 worker：dt={dtC2:.2f}s timeout={toC2!r} "
            f"available={rC2.available} cut={rC2.probe_cut} tally={talC2}")

    # 7D. 反向：预算充足的正常探测必须照旧可用，且不误标未验
    rD = BookResult(title="正常书", source="goodtext", url="http://goodtext/1")
    engD2 = E.Engine(sources=[GoodTextSrc()])
    talD: dict = {}
    outD = engD2.probe_all([rD], budget=1.0, tally=talD)
    if (outD and outD[0].available is True and outD[0].probe_cut is False
            and "未验" not in E.probe_ledger(talD)["探测"]):
        ok(f"正常探测照旧 available=True，账本无误标的未验：{E.probe_ledger(talD)['探测']}")
    else:
        bad(f"正常探测被误伤：{outD} tally={talD}")

    # 7E. 日志不许再说反话：`不可抽样` 三种原因分开写，只有"没探测"才 warn
    import logging as _logging

    class _LRec(_logging.Handler):
        def __init__(self):
            super().__init__()
            self.recs: list[tuple[int, str]] = []

        def emit(self, rec):
            try:
                self.recs.append((rec.levelno, rec.getMessage()))
            except Exception:  # noqa: BLE001
                pass

    hL = _LRec()
    lgE = _logging.getLogger("novel.engine")
    old_lev = lgE.level
    try:
        lgE.addHandler(hL)
        lgE.setLevel(_logging.DEBUG)
        engE = E.Engine(sources=[])
        r_down2 = BookResult(title="坏书2", source="x", url="http://x/11")
        r_down2.available = False
        engE.verify_samples([r_down2], budget=0.1)
        rec_down = list(hL.recs)
        hL.recs.clear()
        r_cut2 = BookResult(title="慢书2", source="x", url="http://x/12")
        r_cut2.available = None
        r_cut2.probe_tried = True
        engE.verify_samples([r_cut2], budget=0.1)
        rec_cut = list(hL.recs)
        hL.recs.clear()
        r_never2 = BookResult(title="没探书2", source="x", url="http://x/13")
        r_never2.available = None
        r_never2.probe_tried = False
        engE.verify_samples([r_never2], budget=0.1)
        rec_never = list(hL.recs)
    finally:
        lgE.removeHandler(hL)
        lgE.setLevel(old_lev)
    m_down = " ".join(m for _, m in rec_down)
    m_cut = " ".join(m for _, m in rec_cut)
    m_never = " ".join(m for _, m in rec_never)
    if ("probe=0" not in m_down and "探测不可用1" in m_down
            and all(lv != _logging.WARNING for lv, _ in rec_down)):
        ok(f"全不可用不再谎报 probe=0，且是 INFO：{m_down[:80]}")
    else:
        bad(f"全不可用仍被写成 probe=0 / warn：{m_down!r}")
    if "probe=0" not in m_cut and "探测未完成1" in m_cut:
        ok(f"探测未完成如实写：{m_cut[:80]}")
    else:
        bad(f"探测未完成被写成 probe=0：{m_cut!r}")
    if ("probe=0" in m_never and "未探测1" in m_never
            and any(lv == _logging.WARNING for lv, _ in rec_never)):
        ok(f"真没探测才是 WARNING + probe=0：{m_never[:80]}")
    else:
        bad(f"真 probe=0 没被点出：{m_never!r}")

    print(f"\n结果：通过 {ok_n} · 失败 {bad_n}")
    return 1 if bad_n else 0


if __name__ == "__main__":
    sys.exit(_run())
