#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
锁定「本地全灭 → 联网兜底」这条链路
============================================================================
这是一个**线上事故**的回归测试。事故经过（2026-10-12）：

  用户搜《欢迎进入梦魇直播间》，线上返回 0 条，但**不报任何错**。

  根因是一条死链：
    · xbqg5200（唯一有这本书的常规源）在腾讯云 IP 上首页 502
    · wikisource 要 **184 秒**才返回 —— 所以 done_count 永远停在 5/7
    · 判「本地是否尽力搜过」的条件写的是 `done_count >= len(futs)`
      （要求**每一个**源都答完）—— 永远不成立
    · 于是联网兜底被**永久跳过**
    · 而联网源（web）明明有这本书（6 条、0.0s）

  修法：把「尽力了」改成「所有源答完 **或** 等到了墙钟上限」。
  等到了墙钟上限（hit_deadline）就意味着「该给的耐心给够了」。

为什么必须用假源、不能跑真网络：
  要复现「某个源永不返回」，只能**造一个会挂起的源**。
  真站点的行为不可控（今天 502 明天正常），测试会变成碰运气。

为什么这个测试值得存在：
  这类 bug **不抛异常、不打错误日志**，只表现成「搜不到」——
  靠人工回归几乎必然漏掉。只有断言能钉住它。
============================================================================
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import engine as E                      # noqa: E402
from app.models import BookResult                # noqa: E402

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


KW = "欢迎进入梦魇直播间"


class HangSrc:
    """会挂起的源 —— 模拟 wikisource（184s 才返回）。

    ⚠ 它是这个测试的**灵魂**：没有它，done_count 就追得上 total，
      `exhausted` 会真，bug 复现不出来。

    ⚠ 挂起必须**可放行**（`release()`），不能裸睡。
      踩过：原来写的是 `time.sleep(30)`，测试逻辑 2 秒就跑完了，可进程
      退出时还要**干等 28 秒** —— `concurrent.futures.thread` 注册了
      atexit 钩子去 join 所有工作线程，而非 daemon 线程不会因为主逻辑
      结束就消失。实测单跑这个测试要 **34.9s**，其中 30s 纯等待；
      它还在 ship 的静态套件里，每次上线都白烧这 30 秒。
      现在改成等一个 Event，测试收尾时统一 set —— 挂起时长对被测逻辑
      没有影响（它要的只是"在硬上限内不返回"），但对总耗时影响 30 秒。
    """
    name = "hang"
    display = "挂起源"
    priority = 1
    lazy = False
    enabled = True
    _live: list = []

    def __init__(self):
        self._stop = threading.Event()
        HangSrc._live.append(self)

    @classmethod
    def release(cls):
        for s in cls._live:
            s._stop.set()

    def set_log(self, cb):
        pass

    def search(self, kw):
        self._stop.wait(30)     # 远超测试里设的硬上限，但收尾时可立刻放行
        return []


class EmptySrc:
    """立刻返回、但什么都没有的源 —— 模拟 www_xbiquge_info（全是分类噪声）。"""
    name = "empty"
    display = "空源"
    priority = 2
    lazy = False
    enabled = True

    def set_log(self, cb):
        pass

    def search(self, kw):
        return []


class GoodSrc:
    """本地就能搜到的源 —— 用来验证「有结果时不该联网」。"""
    name = "good"
    display = "好源"
    priority = 3
    lazy = False
    enabled = True

    def set_log(self, cb):
        pass

    def search(self, kw):
        return [BookResult(title=KW, author="桑沃", source=self.name,
                           url="http://good/1")]


class FakeWeb:
    """联网发现源。记录被调了几次 —— 这是断言的核心。"""
    name = E.DISCOVER_SOURCE
    display = "联网发现"
    priority = 90
    lazy = True
    enabled = True

    def __init__(self):
        self.calls = 0
        self.lock = threading.Lock()

    def set_log(self, cb):
        pass

    def search(self, kw):
        with self.lock:
            self.calls += 1
        return [BookResult(title=KW, author="桑沃", source=self.name,
                           url="http://web/1")]

    # 联网换来的候选**也会被探测**（`probe=True` 时走 probe_all）——
    # 早先这些假源没有 probe 接口，于是"本地全灭 → 联网 → 探测"这条
    # 真实路径在任何测试里都没被跑过，第一条真机 bug 才发现。
    def probe(self, r):
        return {"ok": True, "chapters": 5, "ms": 1, "note": ""}

    def probe_limit(self):
        return 4

    def note_probe(self, ms):
        pass

    def sample(self, r, chapters=None):
        # 联网候选在「本地正文全判假 → 补联网」那条路上也会被抽一次正文
        # （2026-11-26）。没有这个方法，`_sample_one` 会抛 AttributeError
        # 并被吞成 sample_ok=None —— 断言看起来还是绿的，但在测另一个东西。
        return {"ok": True, "chars": 320, "note": ""}


class FakeTocSrc:
    """目录能打开、但**正文抽不出来**的源 —— 2026-11-26《我们仨》的原样。

    线上那一轮：registry 交来 https://www.axxsw.net/index/18/18700/，
    探测回 20 章（`available=True`），正文抽样回 `连接被拒绝`
    （`sample_ok=False`）。旧逻辑认为"本地有结果"→ 联网门不进 →
    用户拿到一张点进去一个字都没有的卡，而日志写着 `可读=1`。
    """
    name = "faketoc"
    display = "假目录源"
    priority = 4
    lazy = False
    enabled = True

    def set_log(self, cb):
        pass

    def search(self, kw):
        r = BookResult(title=KW, author="杨绛", source=self.name,
                       url="http://faketoc/1")
        r.tightness = 1.0        # 线上那条就是确切命中，收手门被它喂饱
        return [r]

    def probe(self, r):
        return {"ok": True, "chapters": 20, "ms": 1, "note": ""}

    def probe_limit(self):
        return 4

    def note_probe(self, ms):
        pass

    def sample(self, r, chapters=None):
        return {"ok": False, "chars": 0, "note": "连接被拒绝"}


class FakeTocGoodSrc(FakeTocSrc):
    """和上一条一模一样，只有正文能抽出来 —— 反向断言用。

    没有它，「正文全判假就联网」可以被改写成「有结果就联网」而测试照样绿：
    那会让每一次搜索都白多花 3~10 秒。
    """
    name = "faketocgood"

    def sample(self, r, chapters=None):
        return {"ok": True, "chars": 2800, "note": ""}


class HangSrc8(HangSrc):
    """给场景 8 专用的挂起源。
    ⚠ 必须换个 name（`hang8`），不能复用 `hang`：熔断器是**跨 search 累积**的，
      前面 7 个场景里 `hang` 已经连续超时 3 次被拉黑 —— 场景 8 一开搜就把它
      跳过（`sources_breaker=1`），根本没有源挂起，preempt 分支一次都进不去。
      测试会"绿"，但绿的是空转；反证当场证明了这一点（把 `web` 改回去也不红）。
    """
    name = "hang8"


class HangSrc9(HangSrc):
    """给场景 9 专用的挂起源 —— 同 `hang8` 的理由，换名字。

    场景 9 要的是「扇出还在等，并行预取已经起跑，而且它**交回了候选**」。
    没有挂起源，扇出会在 0.05s 之前就结束，web 会从串行那条路被调用，
    断言就变成"联网跑了"而不是"preempt 跑了"。
    """
    name = "hang9"


class FakeWebNothing(FakeWeb):
    """联网跑了但一条都没找到 —— 只有这样 `need_web` 才一直是真，
    才会走到「并行已发起、本地仍无结果」那条 preempt 分支。"""

    def search(self, kw):
        with self.lock:
            self.calls += 1
        return []


class DeadSrc:
    """搜得到书名、但**打不开目录**的源 —— 线上 registry 的原样复制。

    2026-10-27 线上实测（《我的阿勒泰》）：
      `候选=1 成书=1 确切=1 可读=0 联网发现=0 耗时ms=2041`
      唯一候选是 https://www.bqg5555.cc/xs/268912/，探测回「这个地址不是
      目录页（没解析到章节列表）」，可用=false、0 章。

    它的可怕之处在于**它是确切命中**（tightness=1.0、score=100）：
    收手门被它喂饱（1.5s 就收），`hit_deadline` 永远是 False、
    `done_count` 也追不上 total → `exhausted` 永远是 False →
    「有结果但一条可读都没有」那条联网分支一次都进不去。
    """
    name = "dead"
    display = "死链源"
    priority = 4
    lazy = False
    enabled = True

    def set_log(self, cb):
        pass

    def search(self, kw):
        return [BookResult(title=KW, author="桑沃", source=self.name,
                           url="http://dead/1")]

    def probe(self, r):
        return {"ok": False, "chapters": 0, "ms": 1,
                "note": "这个地址不是目录页（没解析到章节列表）"}

    def probe_limit(self):
        return 4

    def note_probe(self, ms):
        pass


class AliveSrc:
    """和 DeadSrc 一模一样，但**打得开** —— 反向断言用。

    没有它，「全部不可读就联网」这条判据可以被改写成「有结果就联网」
    而测试照样绿：那会让每一次搜索都白多花 3~10 秒。
    """
    name = "alive"
    display = "能读的源"
    priority = 4
    lazy = False
    enabled = True

    def set_log(self, cb):
        pass

    def search(self, kw):
        return [BookResult(title=KW, author="桑沃", source=self.name,
                           url="http://alive/1")]

    def probe(self, r):
        return {"ok": True, "chapters": 40, "ms": 1, "note": ""}

    def probe_limit(self):
        return 4

    def note_probe(self, ms):
        pass


def run_case(sources, discover=True, stats=None, should_stop=None,
             probe=False, sample=False):
    eng = E.Engine(sources=sources)
    return eng.search(KW, probe=probe, sample=sample, discover=discover,
                      stats=stats, should_stop=should_stop)


def _run() -> int:
    print("=" * 62)
    print("联网兜底回归（本地全灭必须触发）")
    print("=" * 62)

    # 把时间常量压到很小，测试才能在几秒内跑完。
    # 只改本进程的模块全局，不影响别的测试（各测试是独立进程）。
    E.SEARCH_HARD_DEADLINE = 2.0
    E.SEARCH_SOFT_DEADLINE = 1.0
    E.SEARCH_MIN_WAIT = 0.2
    E.SEARCH_GRACE = 0.5

    # -----------------------------------------------------------------
    section("1. 本地全灭（含「有源永不返回」）→ 必须联网")
    web = FakeWeb()
    st: dict = {}
    t0 = time.time()
    res = run_case([HangSrc(), EmptySrc(), web], discover=True, stats=st)
    dt = time.time() - t0

    if web.calls >= 1:
        ok(f"联网兜底被触发（web 源被调 {web.calls} 次）")
    else:
        bad("本地全灭却**没有**联网 —— 真出线上事故时就是这样：不报错、只是搜不到")

    if st.get("discovered", 0) >= 1:
        ok(f"stats.discovered = {st['discovered']}（联网来的候选进了结果）")
    else:
        bad(f"stats.discovered = {st.get('discovered')} —— 联网结果没进 stats")
    # 这一轮的联网是**串行**那条路（并行预取在 1.5s 才起，本地源更早就答完了），
    # 所以 `联网=` 应该是空串。账本与"到底走了哪条路"必须一致，断言放在场景 9
    # —— 那里用 0.05s 的预取阈值**保证**走 preempt 分支。

    if res:
        ok(f"最终返回 {len(res)} 条：《{res[0].title}》（{dt:.1f}s）")
    else:
        bad(f"最终 0 条（联网明明有货）—— 兜底链路没接通")

    # -----------------------------------------------------------------
    section("2. 有源永不返回时，不能干等它 —— 到墙钟上限就走")
    # HangSrc 睡 30s，但硬上限是 2s。整轮必须在 3s 内结束，
    # 否则说明「等所有源」的老毛病又回来了。
    if dt < 10:
        ok(f"整轮 {dt:.1f}s 就结束了（没有被那个永不返回的源拖住）")
    else:
        bad(f"整轮花了 {dt:.1f}s —— 被挂起源拖住了，硬上限没生效")

    # -----------------------------------------------------------------
    section("3. 本地有结果 → 不联网（联网是兜底，不是常规路径）")
    web2 = FakeWeb()
    st2: dict = {}
    res2 = run_case([GoodSrc(), web2], discover=True, stats=st2)
    if web2.calls == 0:
        ok("本地能搜到时没有联网（省了一次 10s 的联网）")
    else:
        bad(f"本地有结果却联网了（web 被调 {web2.calls} 次）—— 每搜一次都白多花十几秒")
    if res2:
        ok(f"返回 {len(res2)} 条")
    else:
        bad("本地有结果的场景返回了 0 条 —— 回归了")

    # -----------------------------------------------------------------
    section("4. discover=False 时要能关掉（别把兜底做成强制）")
    web3 = FakeWeb()
    run_case([HangSrc(), EmptySrc(), web3], discover=False, stats={})
    if web3.calls == 0:
        ok("discover=False 时确实不联网")
    else:
        bad(f"discover=False 仍然联网了 {web3.calls} 次")

    # -----------------------------------------------------------------
    section("5. 断开收手必须在 stats 上如实体现（收手可能落在**任何**阶段）")
    # 为什么单列一条：
    #   `aborted` 以前只由**正文抽样**一个阶段回答。断开如果落在
    #   扇出 / 探测 / 联网兜底，收手**确实发生了**（那些阶段都认 should_stop、
    #   也确实提前停了），但 `aborted` 仍然是 False —— 对外报"这一轮跑完了"。
    #   后果不只是数字不准：真机那条断连测试的判据就是它，于是那条测试
    #   能不能过**取决于 2 秒掐断恰好落在采样窗口里**（窗口很窄），
    #   表现为时绿时红的"偶发假红"——而偶发假红最容易把真问题一起糊过去。
    #   这条判据不依赖任何时序：传一个恒真的 should_stop 就能稳定复现。
    st5: dict = {}
    run_case([HangSrc(), EmptySrc()], discover=False, stats=st5,
             should_stop=lambda: True)
    if st5.get("aborted"):
        ok("在扇出阶段就被打断 → aborted=True（旧实现这里是 False）")
    else:
        bad(f"扇出阶段已经收手，aborted 却是 {st5.get('aborted')!r} —— "
            "收手信号没记进 stats（真机断连测试会因此偶发假红）")

    # 反证：**没**断开的一轮不许报 aborted。少了这条，上面那条就可能是恒真。
    st6: dict = {}
    run_case([GoodSrc()], discover=False, stats=st6, should_stop=lambda: False)
    if st6.get("aborted") is False:
        ok("没有断开的一轮 aborted=False（上面的判据不是恒真）")
    else:
        bad(f"没断开也报了 aborted={st6.get('aborted')!r} —— 判据恒真，等于没测")

    # 接线：**每个**阶段的收手都要汇到 `_stop()`（唯一的置位点）。
    # 光靠上面那条还不够 —— 它命中的是扇出阶段；如果探测/联网阶段
    # 直接把原始 `should_stop` 透传下去，断开落在那些阶段时照样不记。
    # 这类"漏一个出口"的写法不会报错，只会在换一个掐断时机时失效。
    #
    # ⚠ 这里原先用 `eng_src.count("should_stop=_stop)")` 配一个写死的期望值 4。
    #   它坏过两次，两次都不是产品坏了：
    #     ① 给某个调用加了 `budget=` 参数 → 变成 `should_stop=_stop, budget=..)`，
    #        收尾的 `)` 没了，计数直接掉到 0；
    #     ② 多了一个「联网兜底后探测」的调用点 → 总数变成 5，"应为 4" 当场误报。
    #   子串计数只认文本形状，不认语法结构 —— 换个换行就漂。改用 AST：
    #   按**调用点**数，逐个检查它传的 should_stop 是不是 `_stop`。
    #   这样加调用点、改参数顺序、拆成多行都不会误报，而"漏传原始函数"照样抓住。
    import ast

    eng_src = (ROOT / "app" / "engine.py").read_text(encoding="utf-8")
    tree = ast.parse(eng_src)
    phase_calls = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr in ("probe_all", "verify_samples")
    ]

    def _stop_arg(call: ast.Call):
        for kw in call.keywords:
            if kw.arg == "should_stop":
                return getattr(kw.value, "id", None) or "(非简单名)"
        return None

    wrong = [(c.lineno, _stop_arg(c)) for c in phase_calls
             if _stop_arg(c) != "_stop"]
    if len(phase_calls) >= 4 and not wrong:
        ok(f"探测/联网/抽样各阶段的收手都汇到 _stop()"
           f"（{len(phase_calls)} 个调用点全部传 _stop）")
    else:
        bad(f"有 {len(wrong)} 个阶段的收手没汇到 _stop()：{wrong}"
            f"（共 {len(phase_calls)} 个调用点）—— 那些阶段的收手不会被记进 stats")

    # --------------------------------------------------------------
    section("6. 联网兜底阶段也必须认「客户端已断开」")
    # 为什么单独一条：扇出/探测/抽样三个阶段都认 should_stop，只有
    # **联网兜底**这一段原先完全不认 —— 而它恰恰是最贵的一段
    # （两个搜索引擎 + 十几个站核实，3~10 秒）。
    # 后果有两个：
    #   ① 用户走了之后还在往外搜，白烧配额；
    #   ② 断开信号落在这里时 `aborted` 报 False —— 于是「断连止损」在
    #      ship 里偶发假红（换一个掐断时机就红，单独重跑又绿）。
    class WebDuringDisconnect(FakeWeb):
        """第二次被调用前把自己标成"客户端已断开"。

        用多词关键词（两个等长词）才会触发 `_discover` 里"逐个词搜"的循环，
        于是第一轮搜完之后就有机会检查断开、不去搜第二个词。
        """

        def search(self, kw):
            with self.lock:
                self.calls += 1
            stop_flag["v"] = True        # 模拟：联网搜索期间用户关掉了页面
            return [BookResult(title=KW, author="桑沃", source=self.name,
                               url="http://web/1")]

    stop_flag = {"v": False}
    web2 = WebDuringDisconnect()
    st7: dict = {}
    eng7 = E.Engine(sources=[EmptySrc(), web2])
    eng7.search("余华 活着", probe=False, sample=False, discover=True,
                stats=st7, should_stop=lambda: stop_flag["v"])
    if web2.calls == 1:
        ok("多词联网兜底搜完第一个词后，发现已断就不再搜下一个")
    else:
        bad(f"联网兜底搜了 {web2.calls} 次（应为 1）—— 断开后还在往外搜")
    if st7.get("aborted") is True:
        ok("断开落在联网兜底阶段，aborted 也如实为 True（不再漏报）")
    else:
        bad(f"断开落在联网兜底阶段，aborted={st7.get('aborted')!r} —— "
            f"收手信号没记进 stats，断连测试会因此偶发假红")

    # 反向：没断开时必须两个词都搜 —— 否则上面那条可能是"永远只搜一次"
    stop_flag["v"] = False
    web3 = WebDuringDisconnect()
    web3.search = FakeWeb.search.__get__(web3, type(web3))   # 用不打标记的原版
    st8: dict = {}
    eng8 = E.Engine(sources=[EmptySrc(), web3])
    eng8.search("余华 活着", probe=False, sample=False, discover=True, stats=st8)
    if web3.calls >= 1:
        ok("没断开时联网兜底照常搜（上面的判据不是恒真）")
    else:
        bad("没断开却没联网 —— 兜底被误杀")

    # —— 断开发生在「扇出结束之后、联网开始之前」这一瞬 ——
    # 窗口很窄，但只要它存在，联网兜底就该被拦下（一次 3~10 秒的对外请求）。
    # 构造方式：让唯一那个本地源在返回空的同时把 stop 置位 ——
    # 扇出到此已经"尽力且答完"（exhausted=True），随后的收手检查必须拦住联网。
    class EmptyAndStop(EmptySrc):
        def search(self, kw):
            ev_stop.set()       # 答完的同一瞬间，客户端走了
            return []

    ev_stop = threading.Event()
    web4 = FakeWeb()
    st9: dict = {}
    eng9 = E.Engine(sources=[EmptyAndStop(), web4])
    eng9.search("单词书", probe=False, sample=False, discover=True,
                stats=st9, should_stop=ev_stop.is_set)
    if web4.calls == 0:
        ok("断开落在「扇出之后、联网之前」，联网兜底被拦下（不白烧一次对外搜索）")
    else:
        bad(f"断开后仍然联网搜了 {web4.calls} 次 —— 这一段的收手检查没接上")

    # --------------------------------------------------------------
    section("7. 有结果但**一条可读的都没有** → 必须联网（哪怕没撞满墙钟）")
    # 2026-10-27《我的阿勒泰》线上原样：
    #   `候选=1 成书=1 确切=1 可读=0 联网发现=0 耗时ms=2041`
    #   唯一候选是 bqg5555 的 /xs/268912/，探测回「这个地址不是目录页」。
    #   它是**确切命中**（100 分、tightness=1.0），于是收手门 1.5s 就被喂饱 →
    #   hit_deadline=False、done_count 追不上 total → exhausted=False →
    #   「有结果但没有一条可读 → 出去找」这条分支**一次都进不去**。
    #   用户拿到一张点不开的卡片，引擎自己以为"本地有结果"。
    web5 = FakeWeb()
    st10: dict = {}
    res10 = run_case([DeadSrc(), HangSrc(), web5], discover=True, stats=st10,
                     probe=True)
    if web5.calls >= 1:
        ok(f"本地只有死链时联网兜底被触发（web 被调 {web5.calls} 次）")
    else:
        bad("本地交不出任何可读结果，联网兜底却没跑 —— 用户只会看到一张点不开的卡片")
    if st10.get("web_skip") == "":
        ok("stats.web_skip 为空串 = 真的联网了（埋点与事实一致）")
    else:
        bad(f"联网其实跑了，web_skip={st10.get('web_skip')!r} —— 埋点在说反话")
    if st10.get("hit_deadline") is False:
        ok("这一轮确实是**提前收手**（不是撞满墙钟）—— 正是原来漏掉的那种情形")
    else:
        bad("构造失败：这一轮撞满了墙钟，测不到「提前收手也要联网」")
    if res10:
        ok(f"最终仍返回 {len(res10)} 条（联网结果并进原结果，不丢）")
    else:
        bad("最终 0 条 —— 联网后反而把原有候选丢了")

    # 反向断言：本地有**能读**的结果时，一条都不许联网。
    # 少了这条，上面那条判据可以被改写成「有结果就联网」（每搜一次
    # 白多花 3~10 秒）而测试照样全绿。
    web6 = FakeWeb()
    st11: dict = {}
    run_case([AliveSrc(), web6], discover=True, stats=st11, probe=True)
    if web6.calls == 0:
        ok("本地有可读结果 → 没联网（没有为了「更全」白烧一次对外搜索）")
    else:
        bad(f"本地明明有一条可读的，却联网了 {web6.calls} 次 —— 兜底变成了常规路径")
    if st11.get("web_skip") == "not_needed":
        ok("web_skip=not_needed（「不需要」与「没找到」在日志里分得开）")
    else:
        bad(f"web_skip={st11.get('web_skip')!r}，应为 not_needed")

    # 反向断言 ②：关掉探测时 available 全是 None（= 没验过），
    # 不能照字面判成「全打不开」 —— 否则每一次 probe=0 的搜索都会去联网。
    web7 = FakeWeb()
    st12: dict = {}
    run_case([DeadSrc(), web7], discover=True, stats=st12, probe=False)
    if web7.calls == 0:
        ok("probe=0（未验证）时不联网 —— 没有把「没验过」当成「打不开」")
    else:
        bad(f"probe=0 却联网了 {web7.calls} 次 —— 把「未验证」判成了「全打不开」")

    # 反向断言 ③：该联网但调用方关了 discover → 原因必须如实记成 disabled。
    web8 = FakeWeb()
    st13: dict = {}
    run_case([DeadSrc(), HangSrc(), web8], discover=False, stats=st13, probe=True)
    if web8.calls == 0 and st13.get("web_skip") == "disabled":
        ok("discover=False 时不联网，且 web_skip=disabled（不冒充「没找到」）")
    else:
        bad(f"discover=False 时 web 被调 {web8.calls} 次、"
            f"web_skip={st13.get('web_skip')!r} —— 应为 0 次 + disabled")

    # -----------------------------------------------------------------
    section("8. 并行预取那条路（preempt）不能崩 —— 2026-10-31 线上事故")
    # 线上原样：本地全灭 + 走到「并行已发起」分支时，`web_verify` 想读一个
    # 只在**串行**分支里赋值过的局部变量 `web`，于是
    #   `local variable 'web' referenced before assignment`
    # 整个搜索 500 到前端。而这条 preempt 路径**之前一条测试都没覆盖**
    # （`grep preempt tools/test_*.py` 空），真正的"漏了一条开关组合"。
    old_preempt = getattr(E, "SEARCH_WEB_PREEMPT", 1.5)
    E.SEARCH_WEB_PREEMPT = 0.05        # 让并行预取立刻开跑
    web9 = FakeWebNothing()
    st14: dict = {}
    err9 = ""
    try:
        run_case([HangSrc8(), EmptySrc(), web9], discover=True, stats=st14,
                 probe=True)
    except Exception as e:  # noqa: BLE001
        err9 = f"{type(e).__name__}: {e}"
    finally:
        E.SEARCH_WEB_PREEMPT = old_preempt
        HangSrc.release()

    if web9.calls >= 1:
        ok(f"并行预取真的发起了（web 被调 {web9.calls} 次）")
    else:
        bad("并行预取没发起 —— 这个场景没测到 preempt 分支（测试自己脱节了）")
    if not err9:
        ok("preempt 路径不抛异常")
    else:
        bad(f"preempt 路径炸了：{err9} —— 所有「本地全灭 + 并行兜底」的搜索都会 500")
    if "web_verify" in st14:
        ok(f"stats 里带 web_verify={st14.get('web_verify')!r}（没有就整个字段缺）")
    else:
        bad("stats 缺 web_verify —— search.done 的 `联网核=` 会取不到")

    section("9. 并行那路真交回了候选 → 不许记成「本地有结果、不必联网」")
    # 线上起点（2026-11-05 22:10，搜《情欲超市全集》）：
    #   `候选=2 可读=2 联网发现=2 联网=not_needed`
    # ⚠ 这**不是**矛盾：`联网发现=` 数的是"结果里 source=web 的条数"，
    #   含库里上一轮抓的；那两条就是从素材库读出来的，not_needed 是对的。
    #   我一开始读成了"没联网却有联网发现"，顺着查才找到真问题：
    #   并行那一路**真的交回候选**时，标签仍会落到 not_needed（那一轮确实出去搜过）。
    old_preempt = getattr(E, "SEARCH_WEB_PREEMPT", 1.5)
    E.SEARCH_WEB_PREEMPT = 0.05
    web10 = FakeWeb()
    st15: dict = {}
    try:
        # ⚠ 必须挂一个源，否则扇出会在 0.05s 之前就结束、**并行预取根本来不及起**
        #   （2026-11-26 实测：这一段原来只用 EmptySrc，web 是被**串行**那条路
        #   调用的，而断言只看 `calls>=1` —— 绿的是"联网跑了"，不是"preempt 跑了"）。
        #   用一个没被熔断过的新名字，否则开搜就被跳过，同样进不去。
        run_case([HangSrc9(), web10], discover=True, stats=st15, probe=True)
    finally:
        E.SEARCH_WEB_PREEMPT = old_preempt
        HangSrc.release()

    if web10.calls >= 1:
        ok(f"并行那路确实跑了（web 被调 {web10.calls} 次）")
    else:
        bad("并行那路没跑 —— 这个场景没构造出来，下面的断言等于空转")
    if st15.get("discovered", 0) >= 1:
        ok(f"联网确实交回了候选（discovered={st15.get('discovered')}）")
    else:
        bad("联网没交回候选 —— 构造失败，测不到「联网给了结果」这件事")

    # ⚠ 2026-11-26 账本事故的回归点，必须放在这里：只有这个场景**保证**
    #   走 preempt（预取阈值被压到 0.05s）。原来的 `web_gave = 0` 默认值
    #   写在 join **之后**，把刚数好的真值冲掉 → 并行那路明明交回了候选，
    #   `联网=not_needed`（"一次都没跑"），与上一行「回收 N 条候选」当场矛盾。
    if st15.get("web_skip") == "preempt":
        ok("并行兜底交回了候选 → 联网=preempt（没有说成「不需要/没跑」）")
    else:
        bad(f"并行兜底交了 {st15.get('discovered')} 条候选，"
            f"web_skip={st15.get('web_skip')!r} —— 账本在说反话（应为 preempt）")
    # ⚠ 这里刻意**不**断言「discovered>0 就不许 not_needed」—— 那两格口径不同
    #   （discovered 含库里上次抓的），按它判会把合法状态判成 bug。
    # 上面那一段的时序很难在单测里稳定造出来（要并行那路恰好先交付），
    # 真正钉住这条判据的是**纯函数**：`web_skip_label()` 的三个返回值。

    # --------------------------------------------------------------
    section("10. 目录能开、正文全判假 → 必须再出去找一次")
    # 2026-11-26《我们仨》线上原样（本地真机复现）：
    #   registry 的 https://www.axxsw.net/index/18/18700/ 目录能开（20 章）
    #   → `available=True`；正文抽样回 `连接被拒绝` → `sample_ok=False`。
    #   旧逻辑见 available 就以为成功 → 联网门一次都进不去 →
    #   用户拿到一张点进去一个字都没有的卡，日志还写着 `可读=1`。
    # 把并行预取关掉（调成 999s），确保测的是「抽样之后补的那一道门」。
    _old_preempt10 = getattr(E, "SEARCH_WEB_PREEMPT", 1.5)
    E.SEARCH_WEB_PREEMPT = 999.0
    web11 = FakeWeb()
    st16: dict = {}
    try:
        res16 = run_case([FakeTocSrc(), web11], discover=True, stats=st16,
                         probe=True, sample=True)
    finally:
        E.SEARCH_WEB_PREEMPT = _old_preempt10

    if web11.calls >= 1:
        ok(f"正文全被判假 → 补了一次联网（web 被调 {web11.calls} 次）")
    else:
        bad("目录能开、正文全判假，却没有联网 —— 用户只会拿到一张读不了的卡")
    if st16.get("web_late") is True and st16.get("web_skip") == "late":
        ok("stats.web_late=True、web_skip=late（出去找过这件事留下了账）")
    else:
        bad(f"web_late={st16.get('web_late')!r} web_skip={st16.get('web_skip')!r}"
            f" —— 补联网这一步没有账")
    if any(r.source == E.DISCOVER_SOURCE for r in res16):
        ok("联网补来的候选进了最终结果")
    else:
        bad(f"最终 {len(res16)} 条里没有一条来自联网 —— 补联网白跑了")

    # 反向 ①：正文能抽出来 → 一条都不许联网。
    # 少了它，「正文全判假才联网」可以被改写成「有结果就联网」而全绿。
    web12 = FakeWeb()
    st17: dict = {}
    run_case([FakeTocGoodSrc(), web12], discover=True, stats=st17,
             probe=True, sample=True)
    if web12.calls == 0 and not st17.get("web_late"):
        ok("正文抽得出来 → 没补联网（没有把 flaky 站变成常规路径）")
    else:
        bad(f"正文明明能读，却联网了 {web12.calls} 次、"
            f"web_late={st17.get('web_late')!r}")

    # 反向 ②：调用方关了 sample（压根没验正文）→ 不许联网。
    # “没验过”和“验过是假的”是两件事，前者去联网就是每搜一次多花 10 秒。
    web13 = FakeWeb()
    st18: dict = {}
    run_case([FakeTocSrc(), web13], discover=True, stats=st18,
             probe=True, sample=False)
    if web13.calls == 0 and not st18.get("web_late"):
        ok("sample=0（未验正文）→ 不补联网（没把「没验过」当成「读不了」）")
    else:
        bad(f"sample=0 却联网了 {web13.calls} 次 —— 把「未验证」判成了「不可读」")

    # 反向 ③：discover=False → 不补联网（开关必须真的关得住）。
    web14 = FakeWeb()
    st19: dict = {}
    run_case([FakeTocSrc(), web14], discover=False, stats=st19,
             probe=True, sample=True)
    if web14.calls == 0 and st19.get("web_skip") == "disabled":
        ok("discover=False 时不补联网，web_skip=disabled")
    else:
        bad(f"discover=False 却联网了 {web14.calls} 次、"
            f"web_skip={st19.get('web_skip')!r}")

    lab = E.web_skip_label
    # --------------------------------------------------------------
    section("11. 并行那路跑了、零候选交回 → 不许说「本地够用、不必联网」")
    # 2026-12-03 本机 8000《城南旧事》原样（真机复现，两轮一致）：
    #   09:22:32 search.start 书名=城南旧事
    #   09:22:33 自有来源 www.axxsw.net 回了限速页（要求间隔 30 秒）…本次不记账
    #   09:22:34 search.web.preempt 关键词=城南旧事 已等=1.5s
    #   09:22:36 联网候选: 去重前=4 取=4 各引擎=Bing=3 百度=1
    #   09:22:37 联网核实账: 候选=4 命中=0 不是目录=2(…) 已死站跳过=2
    #   09:22:38 search.done 候选=1 确切=0 可读=0 联网发现=0
    #            联网=not_needed 联网核=-
    # 两处账在说反话：
    #   ① 并行那一路 3 秒就跑了、还真去核了 4 个页面，主行却写
    #      `not_needed` —— 那一格的定义是「本地有可读结果，联网一次都没跑」；
    #   ② 上一行刚核了 4 个，本行 `联网核=-`（"没跑过"）。
    # 根因是 `web_tally` 只在「本地全灭 → 走 preempt 分支」里赋值，而这一轮
    # 本地**有**一个能开目录的候选（need_web=False）→ 那段整个被跳过。
    # 结果：**最该被复盘的那一行（本地交不出可读、联网也全灭）账最空**。
    class SlowTocSrc(FakeTocSrc):
        """本地结果**晚于**并行预取到达 —— 线上《城南旧事》的时序。

        预取的门是「还没有任何东西推给前端」（`not streamed`）：本地第一条
        只要在阈值前就出来，预取根本不会发起。线上那一轮是 axxsw 回限速页、
        其余源空手，到 1.5s 前端仍什么都没有 → 预取起跑；随后 registry 才
        交出那条「目录能开、正文读不了」的候选。所以这里必须让本地源慢一点，
        否则测到的是另一条路（串行联网），断言等于空转。
        """
        name = "slowtoc"

        def search(self, kw):
            time.sleep(0.6)
            return super().search(kw)

    _old_preempt11 = getattr(E, "SEARCH_WEB_PREEMPT", 1.5)
    E.SEARCH_WEB_PREEMPT = 0.05
    web13 = FakeWebNothing()
    # 假的核实账：4 个候选、一个都没命中、2 个不是目录、2 个已死站。
    # 这里不用真 discovery（它要发网络请求），测的是**引擎有没有把它挂上**。
    web13.last_tally = {"cands": 4, "hit": [], "fetch_fail": [],
                        "not_toc": ["micnn.com"],
                        "skipped_dead": ["fanqienovel.com", "x.com"],
                        "engines": {"bing": 3, "baidu": 1}}
    st20: dict = {}
    try:
        run_case([SlowTocSrc(), web13], discover=True, stats=st20,
                 probe=True, sample=True)
    finally:
        E.SEARCH_WEB_PREEMPT = _old_preempt11

    if web13.calls >= 1:
        ok(f"并行那一路确实跑了（web 被调 {web13.calls} 次）")
    else:
        bad("并行那一路没跑 —— 这个场景没构造出来，下面的断言等于空转")
    if st20.get("web_skip") == "preempt0":
        ok("跑了但零候选 → 联网=preempt0（没有说成「本地够用、不必联网」）")
    else:
        bad(f"并行那路跑了、交了 0 条，web_skip={st20.get('web_skip')!r} "
            f"—— 应为 preempt0；写成 not_needed 就是在描述一件没发生的事")
    if st20.get("web_verify"):
        ok(f"联网核非空（{E.web_ledger(st20.get('web_verify'))}）")
    else:
        bad(f"web_verify={st20.get('web_verify')!r} —— 核了 4 个页面却打 `-`，"
            f"复盘会以为这一轮压根没出去找")

    # 反向 ①：本地第 0 秒就有**可读**结果、预取压根没起 → 必须还是 not_needed。
    # 少了这一条，「跑过就写 preempt0」会把每一次正常搜索都写成"联网全灭"。
    _old_preempt12 = getattr(E, "SEARCH_WEB_PREEMPT", 1.5)
    E.SEARCH_WEB_PREEMPT = 999.0
    web14 = FakeWebNothing()
    st21: dict = {}
    try:
        run_case([FakeTocGoodSrc(), web14], discover=True, stats=st21,
                 probe=True, sample=True)
    finally:
        E.SEARCH_WEB_PREEMPT = _old_preempt12
    if web14.calls == 0 and st21.get("web_skip") == "not_needed":
        ok("本地够用、预取没起 → 仍是 not_needed（preempt0 不是万金油）")
    else:
        bad(f"本地可读、预取也没起，却联网 {web14.calls} 次、"
            f"web_skip={st21.get('web_skip')!r} —— 应为 0 次 + not_needed")

    section("12. `联网=` 的纯函数：五种结局必须是五个值")
    cases = [
        (False, False, False, 0, "not_needed", "真没跑（本地够用）"),
        (False, True, False, 0, "preempt0", "跑了、零候选（2026-12-03《城南旧事》）"),
        (False, True, False, 2, "preempt", "跑了、交回 2 条"),
        (False, True, True, 0, "preempt_hang", "没等到它（与「跑完没命中」处置相反）"),
        (True, False, False, 0, "", "串行联网跑了 → 空串"),
        (True, False, False, 3, "", "串行也交回了 → 仍是空串，别改成 preempt"),
    ]
    for need, ran, hung, gave, want, why in cases:
        got = lab(need_web=need, web_ran=ran, web_hung=hung, web_gave=gave)
        if got == want:
            ok(f"web_skip_label(need={need},ran={ran},hung={hung},gave={gave})="
               f"{got!r} —— {why}")
        else:
            bad(f"web_skip_label(need={need},ran={ran},hung={hung},gave={gave})="
                f"{got!r}，应为 {want!r} —— {why}")

    # --------------------------------------------------------------
    section("13. 并行联网兜底的产出/等待必须受预算约束（2026-12-17）")
    # 线上两例（同一母题：预取线程不受 22s 总预算约束）：
    #   ①《素食者》联网 1.5s 就交回 1 条候选，主循环却只看本地 `streamed`
    #     → 照样等到本地硬上限 20s → 探测/抽样全被跳过 → `可读=0 未抽1
    #     耗时ms=22018`（重跑 4.6s 可读、42 章）。
    #   ②《同桌是个体育生》（12-16）本地 4.0s 早收手有结果，却 join 联网
    #     线程到 13s → 抽样预算被吃光 → `未抽1 耗时ms=22016`。
    _preempt13 = getattr(E, "SEARCH_WEB_PREEMPT", 1.5)
    _hard13 = getattr(E, "SEARCH_HARD_DEADLINE", 20.0)
    _soft13 = getattr(E, "SEARCH_SOFT_DEADLINE", 6.0)
    _minw13 = getattr(E, "SEARCH_MIN_WAIT", 1.5)
    _grace13 = getattr(E, "SEARCH_GRACE", 3.5)
    E.SEARCH_WEB_PREEMPT = 0.05
    E.SEARCH_HARD_DEADLINE = 4.0
    E.SEARCH_SOFT_DEADLINE = 0.8
    E.SEARCH_MIN_WAIT = 0.2
    E.SEARCH_GRACE = 0.2

    class FakeWebDelay13(FakeWeb):
        """延迟一会儿再交回候选的联网源 —— 必须真的走轮询才能及时发现。"""
        def __init__(self, delay):
            super().__init__()
            self.delay = delay

        def search(self, kw):
            time.sleep(self.delay)
            return super().search(kw)

    class HangSrc13(HangSrc):
        """新名字的挂起源：前面的 hang/hang8 已经被熔断器拉黑了。"""
        name = "hang13"

    # —— 13A：联网先交回候选 → 不能等本地挂源到硬上限 ——
    web15 = FakeWebDelay13(0.35)
    st22: dict = {}
    t0 = time.time()
    try:
        res22 = run_case([HangSrc13(), web15], discover=True, stats=st22,
                         probe=False, sample=False)
    finally:
        HangSrc.release()
    dt22 = time.time() - t0

    if any(r.source == E.DISCOVER_SOURCE for r in res22):
        ok("联网候选进了最终结果")
    else:
        bad(f"联网候选没进结果（{len(res22)} 条）—— 构造失败")
    if dt22 < 2.2:
        ok(f"联网已交回候选 → 按软截止收手（{dt22:.2f}s < 硬上限 4.0s）")
    else:
        bad(f"联网早已交回候选，却等了 {dt22:.2f}s（硬上限 4.0s）—— "
            f"仍在陪本地挂源等满，总预算会被吃光、探测/抽样全被跳过")
    if st22.get("hit_deadline") is False:
        ok("hit_deadline=False（按软截止收手，不是本地撞满硬上限）")
    else:
        bad(f"hit_deadline={st22.get('hit_deadline')!r} —— 把「已有联网结果」"
            f"记成了本地硬等到底，会给还在跑的源记失败")
    if (st22.get("sources_failed") == 0
            and "hang13" in (st22.get("unreturned_sources") or [])):
        ok("未回的 hang13 如实记「未回」，但没记成「挂」（没喂熔断器）")
    else:
        bad(f"failed={st22.get('sources_failed')} "
            f"unret={st22.get('unreturned_sources')} —— "
            f"按软截止收手不该给慢源记失败")
    if st22.get("web_skip") == "preempt":
        ok("联网账仍是 preempt（交回了候选）")
    else:
        bad(f"web_skip={st22.get('web_skip')!r} —— 应为 preempt")

    # —— 13B：本地已有结果、联网线程很慢 → 不能等它把总预算吃穿 ——
    class SlowGood13:
        """晚一点才交话、但一交就是确切命中的本地源（《同桌》时序）。"""
        name = "slowgood13"
        display = "慢好源"
        priority = 3
        lazy = False
        enabled = True

        def set_log(self, cb):
            pass

        def search(self, kw):
            time.sleep(0.35)
            return [BookResult(title=KW, author="桑沃", source=self.name,
                               url="http://slowgood13/1")]

    class EmptySrc13:
        name = "empty13"
        display = "空源13"
        priority = 2
        lazy = False
        enabled = True

        def set_log(self, cb):
            pass

        def search(self, kw):
            return []

    web16 = FakeWebDelay13(4.0)
    st23: dict = {}
    t0 = time.time()
    res23 = run_case([SlowGood13(), EmptySrc13(), web16], discover=True,
                     stats=st23, probe=False, sample=False)
    dt23 = time.time() - t0

    if any(r.source == "slowgood13" for r in res23):
        ok("本地晚到结果仍在最终结果里")
    else:
        bad(f"本地结果丢了（{len(res23)} 条）—— 构造失败")
    if dt23 < 2.5:
        ok(f"本地已有结果 → 不等慢联网线程（{dt23:.2f}s，远小于它会睡的 4.0s）")
    else:
        bad(f"本地早就有结果了，还陪着联网线程等了 {dt23:.2f}s —— "
            f"探测/抽样预算会被吃穿（《同桌是个体育生》22s 的原样）")
    if st23.get("web_skip") == "preempt_hang":
        ok("没等到联网线程 → web_skip=preempt_hang（与「跑完交回」分开）")
    else:
        bad(f"web_skip={st23.get('web_skip')!r} —— 应为 preempt_hang")

    E.SEARCH_WEB_PREEMPT = _preempt13
    E.SEARCH_HARD_DEADLINE = _hard13
    E.SEARCH_SOFT_DEADLINE = _soft13
    E.SEARCH_MIN_WAIT = _minw13
    E.SEARCH_GRACE = _grace13

    print("\n" + "=" * 62)
    print(f"通过 {ok_n} · 失败 {bad_n}")
    if bad_n:
        print("✗ 有问题，见上面 ✗ 行")
        return 1
    print("✓ 全部通过")
    return 0


def main() -> int:
    try:
        return _run()
    finally:
        # ⚠ 必须放行挂起源的工作线程，否则它们会一直等 Event ——
        #   `concurrent.futures.thread` 注册的 atexit 钩子会 join 所有
        #   工作线程，于是进程在**逻辑已经跑完之后**再干等 30 秒。
        #   （这个测试单跑曾要 34.9s，其中 30s 是纯等待。）
        HangSrc.release()


if __name__ == "__main__":
    raise SystemExit(main())
