# -*- coding: utf-8 -*-
"""搜索「总预算」测试：整轮搜索最多花多少秒。**纯逻辑 + 假源，不联网。**

为什么必须有这条
----------------
对外说的是"搜一本书最多等 20 秒"，而线上实测（2026-10-21）这条契约被违反了：

    02:11:56  search.done 书名=重生之爷太重口了 耗时ms=20771
    02:13:59  search.done 书名=重生之爷太重口了 耗时ms=20577
    02:17:47  search.done 书名=重生之爷太重口了 耗时ms=30313   ← 30 秒

根因不是某个源变慢了，而是**三段各有各的预算、谁也不看前面花了多少**：

    扇出  SEARCH_HARD_DEADLINE  20s
    探测  PROBE_BUDGET          12s
    抽样  SAMPLE_BUDGET         10s     最坏 42s

每段都"在自己预算内正常完成"，所以**一条错都不报** —— 这种违约最难发现。

所以这里验的不是"某段快不快"，而是三个因果问题：
  ① 剩余预算算得对不对（含"时间过冲时不能返回负数"）
  ② 预算给多少就真的只花多少（给 0.2 秒的探测预算，不能验出 5 个）
  ③ 预算用完时**说出来**了吗（静默跳过 = 把"没验"伪装成"验过但不行"）

用法：python tools/test_engine_budget.py
"""
from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.engine as E  # noqa: E402
from app.errors import LocalCooldown  # noqa: E402
from app.models import BookResult  # noqa: E402
from app.sources.base import Source  # noqa: E402

ok_n = 0
fail_n = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global ok_n, fail_n
    if cond:
        ok_n += 1
        print(f"  ✓ {name}")
    else:
        fail_n += 1
        print(f"  ✗ {name}")
        if extra:
            print(f"      {extra}")


class _Cap(logging.Handler):
    """抓日志。判「跳过要说明」只能靠它 —— 静默跳过不留任何痕迹。"""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, rec: logging.LogRecord) -> None:
        try:
            self.lines.append(rec.getMessage())
        except Exception:  # noqa: BLE001
            pass

    def text(self) -> str:
        return "\n".join(self.lines)


def _cap(logger_name: str = "novel.engine"):
    h = _Cap()
    lg = logging.getLogger(logger_name)
    lg.addHandler(h)
    old = lg.level
    lg.setLevel(logging.DEBUG)
    return h, lg, old


def _uncap(h, lg, old):
    lg.removeHandler(h)
    lg.setLevel(old)


class _Slow(Source):
    """搜索慢、但会回一条候选的源（用来把扇出时间烧掉）。"""

    name = "slow_src"
    display = "慢源"
    priority = 1
    enabled = True
    delay = 0.4
    calls = 0

    def search(self, keyword):
        type(self).calls += 1
        time.sleep(type(self).delay)
        return [BookResult(title=keyword, url="http://slow/1", source="slow_src",
                           source_display="慢源", author="某人")]

    def probe(self, r):
        r.available = True
        r.chapter_count = 10
        return {}

    def sample(self, r):
        r.sample_ok = True
        return {"chars": 900}

    def get_chapters(self, url): return []
    def fetch(self, *a, **k): raise AssertionError("不该走到这")


class _SlowProbe(Source):
    """搜索秒回，但**探测很慢** —— 专门用来验"探测预算给多少就花多少"。"""

    name = "slowprobe_src"
    display = "探测慢的源"
    priority = 2
    enabled = True
    probe_s = 1.0
    probed = 0

    def search(self, keyword):
        return [BookResult(title=f"{keyword}{i}", url=f"http://sp/{i}",
                           source="slowprobe_src", source_display="探测慢的源",
                           author="某人") for i in range(5)]

    def probe(self, r):
        type(self).probed += 1
        time.sleep(type(self).probe_s)
        r.available = False          # 反正验不出可用，重点是"验了几个"
        return {}

    def sample(self, r):
        return {}

    def get_chapters(self, url): return []
    def fetch(self, *a, **k): raise AssertionError("不该走到这")


class _SlowSample(Source):
    """搜索快、探测快、**抽样很慢** —— 专门验"抽样那段也认总预算"。"""

    name = "slowsample_src"
    display = "抽样慢的源"
    priority = 3
    enabled = True
    sample_s = 1.0

    def search(self, keyword):
        return [BookResult(title=f"{keyword}{i}", url=f"http://ss/{i}",
                           source="slowsample_src", source_display="抽样慢的源",
                           author="某人") for i in range(3)]

    def probe(self, r):
        # ⚠ 必须回 {"ok": True}：引擎是按 `bool(info.get("ok"))` 定 available 的，
        #   回空字典等于"探测失败" —— 抽样只挑 available 为真的候选，
        #   于是抽样一条都不会跑，而「一本都没验成」那条判据会**恒绿**。
        return {"ok": True, "chapters": 20, "ms": 1}

    def sample(self, r):
        time.sleep(type(self).sample_s)
        # 同理必须回 ok=True：引擎按 `info.get("ok")` 记 sample_ok，
        # 回空字典会让「验成几本」永远是 0 —— 判据于是恒绿。
        return {"ok": True, "chars": 1200}

    def get_chapters(self, url): return []
    def fetch(self, *a, **k): raise AssertionError("不该走到这")


def main() -> int:
    # --------------------------------------------------------------
    print("\n—— ① 剩余预算怎么算 ——")
    now = time.time()
    check("刚开跑时给满额", abs(E.budget_slice(now, 12.0) - 12.0) < 0.01)
    check("已耗 3 秒、本阶段要 30 秒 → 只给 (总量-3)",
          abs(E.budget_slice(now - 3.0, 30.0) - (E.SEARCH_TOTAL_BUDGET - 3.0)) < 0.2,
          str(E.budget_slice(now - 3.0, 30.0)))
    check("已耗 3 秒、本阶段只要 12 秒 → 仍给满 12（剩余比满额多时不多给也不克扣）",
          abs(E.budget_slice(now - 3.0, 12.0) - 12.0) < 0.2,
          str(E.budget_slice(now - 3.0, 12.0)))
    check("本阶段满额大于剩余时，按剩余给（不能多给）",
          E.budget_slice(now - (E.SEARCH_TOTAL_BUDGET - 2.0), 12.0) <= 2.2)
    check("预算已用光 → 返回 0", E.budget_slice(now - 99.0, 12.0) == 0.0)
    # ⚠ 反向：时间过冲（时钟跳变 / 已耗超总预算）时**不许返回负数**。
    #   负数传给 as_completed 会立刻抛 TimeoutError，看着像"超时"，
    #   实际是"算出了个不可能的值" —— 这种静默错误最难追。
    check("时间过冲时返回 0 而不是负数", E.budget_slice(now - 9999.0, 12.0) >= 0.0,
          str(E.budget_slice(now - 9999.0, 12.0)))
    check("总预算可被显式覆盖（测试/特殊场景要用，且证明它读的是入参不是常量）",
          abs(E.budget_slice(now - 5.0, 12.0, total=8.0) - 3.0) < 0.2)
    # 这一条是给「改模块常量当突变靶点」那个坑上的保险：
    # 默认值必须是 None 才会在现场读常量，写死在 def 里的话下面这条恒绿。
    _old = E.SEARCH_TOTAL_BUDGET
    E.SEARCH_TOTAL_BUDGET = 1.0
    try:
        check("改模块常量后 budget_slice 立刻跟着变（说明没在 def 时求值）",
              E.budget_slice(now, 12.0) <= 1.01, str(E.budget_slice(now, 12.0)))
    finally:
        E.SEARCH_TOTAL_BUDGET = _old

    # --------------------------------------------------------------
    print("\n—— ② 探测：给多少预算就只花多少 ——")
    _SlowProbe.probed = 0
    eng = E.Engine(sources=[_SlowProbe])
    cands = _SlowProbe().search("预算书")
    t0 = time.time()
    out = eng.probe_all(cands, top=5, budget=0.25)
    spent = time.time() - t0
    check("预算 0.25s，实际没有拖到满额 1s", spent < 0.9, f"实际花了 {spent:.2f}s")
    check("超预算的候选保持「未验证」(available is None)，不是被标成不可用",
          sum(1 for r in out if r.available is None) >= 1,
          f"未验证 {sum(1 for r in out if r.available is None)} / {len(out)}")
    check("没有把「没验」说成「验过不可用」",
          all(r.available is not False or r.note for r in out),
          "有候选被标成不可用却没有任何原因")

    # --------------------------------------------------------------
    print("\n—— ③ 探测预算为 0：立刻返回，且不谎报「验过」 ——")
    _SlowProbe.probed = 0
    _SlowProbe.probe_s = 1.0
    reported: list[BookResult] = []
    eng0 = E.Engine(sources=[_SlowProbe])
    cands0 = _SlowProbe().search("零预算")
    t0 = time.time()
    eng0.probe_all(cands0, top=5, budget=0.0, on_verified=reported.append)
    spent0 = time.time() - t0
    # 提交给线程池的 future 已经在跑了，撤不回来 —— 但**必须立刻返回**，
    # 不能把用户一起拖到探测结束。这里验的是"不阻塞"，不是"线程没启动"。
    check("budget=0 时立刻返回，不等那 1 秒的探测",
          spent0 < 0.6, f"实际等了 {spent0:.2f}s")
    check("budget=0 时没有回调任何「已验」事件（不谎报）",
          len(reported) == 0, f"回调了 {len(reported)} 条")

    # --------------------------------------------------------------
    print("\n—— ④ 引擎级：总预算用光时跳过探测，并打日志说出来 ——")
    _old_total, _old_deadline = E.SEARCH_TOTAL_BUDGET, E.SEARCH_HARD_DEADLINE
    _old_reserve = E.SAMPLE_RESERVE
    # 把总预算压到"扇出还没跑完就用光"。扇出受 SEARCH_HARD_DEADLINE 管，
    # 这里把它一起压小，让这一轮必然在预算边缘结束。
    E.SEARCH_TOTAL_BUDGET = 0.3
    E.SAMPLE_RESERVE = 5.0        # 让探测那笔预算直接算成负数
    _Slow.delay = 0.5             # 扇出比总预算还慢
    h, lg, old = _cap()
    try:
        eng2 = E.Engine(sources=[_Slow])
        stats: dict = {}
        res = eng2.search("预算书", stats=stats, discover=False, sample=False)
    finally:
        _uncap(h, lg, old)
        E.SEARCH_TOTAL_BUDGET, E.SEARCH_HARD_DEADLINE = _old_total, _old_deadline
        E.SAMPLE_RESERVE = _old_reserve
    txt = h.text()
    check("预算给的数被如实报进 stats", stats.get("budget_s") == 0.3,
          str(stats.get("budget_s")))
    check("stats 里有 over_budget 这个判据字段", "over_budget" in stats, str(sorted(stats)))
    check("预算用光时打了「跳过探测」的日志（不是静默跳过）",
          "跳过探测" in txt, f"日志里没有：\n{txt[-500:]}")
    check("跳过探测时日志给出了已耗时间（复盘要能算账）",
          "已耗" in txt)
    # ⚠ 2026-11-02 上线后第一笔搜索就撞上的那种"说反话"：
    #   「跳过探测：总预算 22s 已用完（已耗 18.5s）」——
    #   22 秒的预算在 18.5 秒时用完，一句话自相矛盾。
    #   真相是这一段的上限不是 22s，而是 22 - 6（给抽样预留）= 16s。
    #   两个数字摆在一起，日报只会去查一个不存在的"预算被突破"。
    check("★ 文案不许说反话（「总预算」与「已用完」不许同时出现）",
          not ("总预算" in txt and "已用完" in txt),
          f"日志原文：\n{txt[-400:]}")
    check("跳过探测时要说明「这一段的上限」和预留了多少（否则读成总预算被突破）",
          "这一段的上限" in txt and "抽样留了" in txt,
          f"日志原文：\n{txt[-400:]}")

    # --------------------------------------------------------------
    print("\n—— ⑤ 正常预算下别把功能改坏 ——")
    E.SEARCH_TOTAL_BUDGET = 22.0
    _SlowProbe.probe_s = 0.0
    _SlowProbe.probed = 0
    eng3 = E.Engine(sources=[_SlowProbe])
    stats3: dict = {}
    got = eng3.search("正常书", stats=stats3, discover=False, sample=False)
    check("总预算充足时探测照常跑（真验了，不是被跳过）",
          _SlowProbe.probed >= 1, f"probed={_SlowProbe.probed}")
    check("总预算充足时不会误报超预算", stats3.get("over_budget") is False,
          str(stats3.get("over_budget")))
    check("正常路径仍有结果", bool(got), f"拿到 {len(got)} 条")

    # --------------------------------------------------------------
    print("\n—— ⑥ 抽样那一段也认总预算（不是只有探测认） ——")
    # 为什么单独验：②⑤ 只证明"探测"这一段被管住。抽样是**另一段**
    # 各自满额 10 秒的代码，产品上完全可以只给探测接预算、把抽样漏掉 ——
    # 那种情况下总耗时照样能到 30 秒，而上面所有判据全绿。
    #
    # ⚠ 这里踩了一次"恒真判据"：最初写成「把总预算调到 0.8 秒，
    #   断言抽样一本都没验成」。结果它不是抓住了"抽样不看预算"，
    #   而是**总预算太小导致探测先被跳过**，没有 available 的候选，
    #   抽样本来就不会跑 —— 也就是说这条判据在任何实现下都是绿的。
    #   反证当场把它抓出来了（第 6 条突变漏网）。
    #   所以必须分两层：先单测 verify_samples 自己认不认 budget，
    #   再单测引擎有没有把 budget 传下去。
    _SlowSample.sample_s = 1.0
    eng4 = E.Engine(sources=[_SlowSample])
    cands4 = _SlowSample().search("抽样书")
    for r in cands4:
        r.available = True          # 直接给好前提，绕开探测
    t0 = time.time()
    eng4.verify_samples(cands4, budget=0.3)
    spent4 = time.time() - t0
    done4 = sum(1 for r in cands4 if getattr(r, "sample_ok", None))
    check("verify_samples(预算 0.3s) + 抽样要 1s → 一本都没验成",
          done4 == 0, f"验成 {done4} 本 —— 抽样没看 budget 参数")
    check("verify_samples(预算 0.3s) 立刻返回，不等满额",
          spent4 < 0.9, f"花了 {spent4:.2f}s")

    # 反向：预算充足时必须真能验出正文 —— 否则上面那条"0 本"可能只是
    # 因为抽样压根没实现（恒为 0 的判据没有牙）。
    cands5 = _SlowSample().search("抽样书")
    for r in cands5:
        r.available = True
    _SlowSample.sample_s = 0.0
    eng5 = E.Engine(sources=[_SlowSample])
    eng5.verify_samples(cands5, budget=10.0)
    done5 = sum(1 for r in cands5 if getattr(r, "sample_ok", None))
    check("预算充足时抽样真能验出正文（反证上面那条不是恒真）",
          done5 >= 1, f"验成 {done5} 本")

    # —— 第二层：引擎真的把预算传下去了吗 ——
    # 单测 verify_samples 认 budget 还不够：引擎完全可以照旧按满额调用它
    # （= 抽样那段永远拿 10 秒），而所有"verify_samples 认 budget"的判据全绿。
    seen: dict = {}

    def _spy(results, **kw):
        seen.update(kw)
        return False

    _SlowSample.sample_s = 0.0
    eng6 = E.Engine(sources=[_SlowSample])
    eng6.verify_samples = _spy          # 猴补在实例上，engine 里是 self.xxx
    eng6.search("抽样书", stats={}, discover=False, sample=True)
    check("引擎调用抽样时**传了** budget", "budget" in seen,
          f"实际参数：{sorted(seen)}")
    check("传下去的 budget 不超过本段满额（真的被总预算约束，不是抄了个大数）",
          float(seen.get("budget", 1e9)) <= E.SAMPLE_BUDGET + 0.001,
          f"budget={seen.get('budget')} 满额={E.SAMPLE_BUDGET}")

    # --------------------------------------------------------------
    print("\n—— ⑦ 搜索账目要能复盘（日志里看得见丢了什么） ——")
    # 动机：`search.rank 原始=14 去噪后=2` 这一行只能看出"丢了 12 条"，
    # 看不出那 12 条是"站点返回了别的书"还是"规则把好结果挤掉了"。
    # 前者该换源，后者该改规则 —— 处置相反，而它们在那行日志里长得一模一样。
    class _Noisy(Source):
        name = "noisy_src"
        display = "返回一堆无关书的源"
        priority = 4
        enabled = True

        def search(self, keyword):
            out = [BookResult(title=keyword, url="http://noisy/1",
                              source="noisy_src", source_display="返回一堆无关书的源",
                              author="某人")]
            out += [BookResult(title=f"完全无关的书{i}", url=f"http://noisy/n{i}",
                               source="noisy_src", source_display="返回一堆无关书的源",
                               author="路人") for i in range(6)]
            return out

        def probe(self, r): return {"ok": True, "chapters": 5, "ms": 1}
        def sample(self, r): return {"ok": True, "chars": 500}
        def get_chapters(self, url): return []
        def fetch(self, *a, **k): raise AssertionError("不该走到这")

    h, lg, old = _cap()
    try:
        eng7 = E.Engine(sources=[_Noisy])
        eng7.search("复盘书", stats={}, discover=False, sample=False)
    finally:
        _uncap(h, lg, old)
    txt7 = h.text()
    check("丢弃明细有独立事件 search.rank.drop", "search.rank.drop" in txt7,
          "日志里只有 search.rank，没法复盘 —— 这就是本轮要修的")
    check("明细里带上了被丢的标题（不是只有个数字）",
          "完全无关的书" in txt7, f"日志：\n{txt7[-400:]}")
    check("明细里分开了「低于门槛」和「非确切命中被挤掉」两类",
          "低于门槛" in txt7 and "非确切命中" in txt7)

    # --------------------------------------------------------------
    print("\n—— ⑧ 源账要对得上（谁没回来，日志里得有名字） ——")
    # 动机是线上 2026-10-22 00:10 那一行：
    #
    #     答=3/7 超=4 挂=wikisource,xbqg5200
    #
    # `答` 数的是「把结果交回来的源」，交回来的可以是 403 的源；
    # `超` 数的是「收手时还没回来的源」；而 `挂` 里的源**又混在这两个数里**。
    # 于是 3 + 4 = 7 已经等于总数，再挂两个名字就是 9 > 7 —— 账加不起来，
    # 复盘还得回头翻散落的 source.fail。更关键的是：那些没回来的源
    # 多半只是慢（10 次真机搜索里 9 次都有 1~2 个），名字一个都没留，
    # 「到底谁在拖」永远查不出来。
    #
    # 所以这里钉三条：
    #   ① 答/挂/未回 三格互斥，加起来等于总数
    #   ② 没回来的源必须留下名字（提前收手时也要留，不能只在撞满墙钟时留）
    #   ③ 「撞满墙钟」要有确定性布尔量 —— 耗时阈值会随机器负载漂，不能当判据
    class _OkSrc(Source):
        name = "ledger_ok"
        display = "真的答话"
        priority = 1
        enabled = True

        def search(self, keyword):
            return [BookResult(title=keyword, url="http://ledger/1",
                               source="ledger_ok", source_display="真的答话",
                               author="某人")]

        def get_chapters(self, url): return []
        def fetch(self, *a, **k): raise AssertionError("不该走到这")

    class _Bad403(Source):
        name = "ledger_403"
        display = "返回 403"
        priority = 2
        enabled = True

        def search(self, keyword):
            raise RuntimeError("抓取失败: https://x/ (HTTP 403)")

        def get_chapters(self, url): return []
        def fetch(self, *a, **k): raise AssertionError("不该走到这")

    class _Empty(Source):
        name = "ledger_empty"
        display = "答话了但没这本书"
        priority = 3
        enabled = True

        def search(self, keyword):
            return []          # 正常业务结果，不是挂

        def get_chapters(self, url): return []
        def fetch(self, *a, **k): raise AssertionError("不该走到这")

    class _HangA(Source):
        name = "ledger_hang"
        display = "很慢但会回来"
        priority = 4
        enabled = True

        def search(self, keyword):
            time.sleep(1.5)    # 比本轮墙钟长，但有限 —— 测试进程能退干净
            return []

        def get_chapters(self, url): return []
        def fetch(self, *a, **k): raise AssertionError("不该走到这")

    class _HangB(Source):
        name = "ledger_hang2"
        display = "永远回不来"
        priority = 4
        enabled = True

        def search(self, keyword):
            time.sleep(1.5)
            return []

        def get_chapters(self, url): return []
        def fetch(self, *a, **k): raise AssertionError("不该走到这")

    from app.sourcehealth import HEALTH as _H
    _old_e = (E.SEARCH_HARD_DEADLINE, E.SEARCH_MIN_WAIT, E.SEARCH_SOFT_DEADLINE,
              E.SEARCH_GRACE, E.SEARCH_ENOUGH)
    E.SEARCH_HARD_DEADLINE = 0.7
    E.SEARCH_MIN_WAIT = 0.05
    E.SEARCH_SOFT_DEADLINE = 0.5
    E.SEARCH_GRACE = 0.1
    E.SEARCH_ENOUGH = 999          # 别让"候选够了"提前收手，本轮不测那条
    try:
        # ---- 场景 A：有结果 → 提前收手（没撞满墙钟），慢源仍要留名 ----
        _H.reset()
        stA: dict = {}
        E.Engine(sources=[_OkSrc, _Bad403, _Empty, _HangA]).search(
            "账目甲", stats=stA, discover=False, probe=False, sample=False)
        check("A1 答只数**真的答话**的源（403 的不许混进来）",
              stA.get("sources_answered") == 2,
              f"答={stA.get('sources_answered')} 总共={stA.get('sources_total')}"
              " —— 旧实现把挂掉的源也算进「答」，读者无从分辨")
        check("A2 挂了的源单独一格且带名字",
              stA.get("failed_returned_sources") == ["ledger_403"],
              str(stA.get("failed_returned_sources")))
        check("A3 ★ 提前收手时，没回来的源也留下名字",
              stA.get("unreturned_sources") == ["ledger_hang"],
              f"未回={stA.get('unreturned_sources')} —— "
              "只留个数的话「谁在拖」永远查不出来")
        _accA = (stA.get("sources_answered", 0) + stA.get("sources_failed", 0)
                 + stA.get("sources_unreturned", 0))
        check("A4 ★ 账要加得起来：答 + 挂 + 未回 == 扇出总数",
              _accA == stA.get("sources_total") == 4,
              f"答={stA.get('sources_answered')} 挂={stA.get('sources_failed')} "
              f"未回={stA.get('sources_unreturned')} 总共={stA.get('sources_total')}")
        _led = E.source_ledger(stA)
        check("A5 日志字段把名字打出来了（未回里能读到是谁）",
              "ledger_hang" in _led["未回"] and "ledger_403" in _led["挂"],
              str(_led))
        # ⚠ 2026-10-24：收手加了「到 SEARCH_MIN_WAIT 就醒来重判」+「没确切命中
        #   就等到软截止」之后，**有确切命中的轮子不再靠撞满墙钟收手**，
        #   于是这个场景里 hit_deadline 已经是 False —— 这条断言本身仍然成立
        #   （有结果就必须报「否」），但它不再是 `hit_deadline 且 kept` 的样本。
        #   那个组合现在由 tools/test_search_recall.py 场景③ 顶住
        #   （撞满 0.7s、kept=12、tight=0），反证的靶点也改指那边了。
        check("A6 ★ 有结果的那轮不许报「卡满」（判据是 kept 不是耗时）",
              _led["卡满"] == "否" and stA.get("kept", 0) > 0,
              f"卡满={_led['卡满']} kept={stA.get('kept')} —— "
              "hit_deadline 本身只说明「最后一次等待空手而归」，"
              "有结果时它也是 True，拿它当「慢到没结果」会误伤正常提速")

        # ---- 场景 B：一条结果都没有 → 真的撞满墙钟 ----
        # 反向判据：上面那条 A6 是"否"，这条必须是"是"。
        # 两条一起才说明这个布尔量是量出来的，不是恒为某一值。
        _H.reset()
        stB: dict = {}
        E.Engine(sources=[_HangB, _Empty]).search(
            "账目乙", stats=stB, discover=False, probe=False, sample=False)
        check("B1 ★ 一点结果都没有时，如实记为「撞满墙钟」",
              stB.get("hit_deadline") is True and E.source_ledger(stB)["卡满"] == "是",
              f"hit_deadline={stB.get('hit_deadline')} 卡满={E.source_ledger(stB)['卡满']}")
        check("B2 撞满墙钟时没回来的源也带名字",
              stB.get("unreturned_sources") == ["ledger_hang2"],
              str(stB.get("unreturned_sources")))
        check("B3 空结果（答话了但没这本书）不算挂",
              stB.get("sources_failed") == 0
              and stB.get("sources_answered") == 1,
              f"挂={stB.get('sources_failed')} 答={stB.get('sources_answered')}")

        # ---- 场景 C：目标源**全在熔断里** → 账必须说出「熔断=N(名字)」 ----
        # 线上真事（2026-10-24 09:04:59）：连点两次「只在这个源里搜」，
        # 第一轮该源 403 被熔断，第二轮直接 `答=0/0 候选=0 耗时ms=2` ——
        # 一个请求都没发出去，可这行和"搜遍了都没有"长得一模一样。
        # 今天要钉的是：**"该搜而没搜"必须单独占一格并带名字**。
        _H.reset()
        # 把 ledger_403 连续挂两次 → 熔断（OPEN_AFTER=2）
        _H.note_fail("ledger_403", "HTTP 403")
        _H.note_fail("ledger_403", "HTTP 403")
        check("C0 前置：ledger_403 确实处于熔断中（否则下面两条是空转）",
              _H.is_open("ledger_403"), f"open={_H.open_sources()}")
        stC: dict = {}
        _capC, _lgC, _oldC = _cap()
        try:
            resC = E.Engine(sources=[_Bad403]).search(
                "账目丙", stats=stC, discover=False, probe=False, sample=False)
        finally:
            _uncap(_capC, _lgC, _oldC)
        _ledC = E.source_ledger(stC)
        check("C1 ★ 全在熔断时，账里能读到「熔断=1(ledger_403)」而不是 0/0",
              resC == [] and _ledC["熔断"] == "1(ledger_403)",
              f"熔断={_ledC['熔断']} 答={_ledC['答']} 结果={resC}")
        check("C2 ★ 分母含被跳过的源（应搜 1 个，不是 0 个）",
              stC.get("sources_total") == 1 and stC.get("sources_answered") == 0,
              f"总共={stC.get('sources_total')} 答={stC.get('sources_answered')} —— "
              "分母是 0 的话，这行账加得起来但什么信息都没有")
        check("C3 五格仍然加得起来：答+挂+未回+熔断 == 应搜",
              (stC.get("sources_answered", 0) + stC.get("sources_failed", 0)
               + stC.get("sources_unreturned", 0)
               + stC.get("sources_breaker", 0)) == stC.get("sources_total"),
              f"{_ledC}")
        check("C4 日志必须明说「一个源都没能搜」，不许沉默地返回 0 条",
              "全部在熔断中" in _capC.text(),
              _capC.text()[-300:] or "(没抓到日志)")

        # ---- 场景 D：总预算用完时，联网兜底**真的不跑**且如实说出来 ----
        # 病灶（2026-10-25 复盘时读到）：这段原先是
        #     elif web is not None:
        #         logger.info("跳过联网兜底：总预算已用完")
        #         extra = self._discover(...)      ← 说跳过，然后又跑了
        #     elif web is not None:                ← 死分支，永远到不了
        # 后果有两个，都不报错：① 日志撒谎；② `over_budget` 按 32s 算，
        # 这里真跑起来就是"承诺 32 秒、实际 42 秒"。
        # 判据不看耗时，只看**联网源有没有被调用**。
        from app.sources import DISCOVER_SOURCE as _DS

        class _WebSrc(Source):
            name = _DS
            display = "联网发现"
            priority = 99
            enabled = True
            lazy = True
            calls = 0

            def search(self, keyword):
                type(self).calls += 1
                return [BookResult(title=keyword, url="http://web/x",
                                   source=self.name, source_display=self.display)]

            def get_chapters(self, url): return []
            def fetch(self, *a, **k): raise AssertionError("不该走到这")

        _old_db = E.DISCOVER_TOTAL_BUDGET
        _H.reset()
        _WebSrc.calls = 0
        E.DISCOVER_TOTAL_BUDGET = 0.0      # 预算一上来就没了 → wb <= 0
        stD: dict = {}
        _capD, _lgD, _oldD = _cap()
        try:
            resD = E.Engine(sources=[_Empty, _WebSrc]).search(
                "账目丁", stats=stD, discover=True, probe=False, sample=False)
        finally:
            _uncap(_capD, _lgD, _oldD)
            E.DISCOVER_TOTAL_BUDGET = _old_db
        check("D1 ★ 预算用完时联网兜底真的没跑（不许「说跳过、实际照跑」）",
              _WebSrc.calls == 0,
              f"联网源被调用 {_WebSrc.calls} 次 —— 说跳过就必须真的跳过")
        check("D2 ★ 跳过这件事要进 stats（否则「没联网」和「联网没找到」一样）",
              stD.get("web_skipped_budget") is True,
              f"web_skipped_budget={stD.get('web_skipped_budget')}")
        check("D3 日志说的是「本轮不联网」，不是含糊的「跳过」",
              "本轮不联网" in _capD.text(),
              _capD.text()[-300:] or "(没抓到日志)")
        check("D4 结果仍然是空（这条场景本来就没有书，别把断言写成「有结果」）",
              resD == [], str(resD))
    finally:
        _H.reset()
        (E.SEARCH_HARD_DEADLINE, E.SEARCH_MIN_WAIT, E.SEARCH_SOFT_DEADLINE,
         E.SEARCH_GRACE, E.SEARCH_ENOUGH) = _old_e

    # --------------------------------------------------------------
    print("\n—— ⑨ 同一批候选不许被探两遍（重复探测 = 白等一整段预算） ——")
    # 动机（线上 2026-11-02 01:24:22，搜《情欲超市全集》）：
    #
    #     search.done 书名=情欲超市全集 候选=1 可读=0 确切=0 联网=preempt \
    #                 答=5/7 卡满=否 耗时ms=28008
    #     01:24:10 探测超预算   ← 第 1 轮，1 个候选，12 秒
    #     01:24:22 探测超预算   ← 第 2 轮，还是那 1 个候选，又 12 秒
    #
    # 28 秒里有一半是纯重复。而它**没有任何判据会红**：
    # `over_budget` 按 32 秒（走了联网兜底）算，28 < 32 → False。
    # 根因：`search()` 里两处 probe_all —— 扇出之后的通用探测，和
    # 「并行联网兜底已跑过」那段各探一次；后者拿到的是 rank 之后的全量，
    # 把前面刚探过（`available` 已有值）的候选又探了一遍。
    class _CountProbe(Source):
        name = "probe_count"
        display = "数探测次数的源"
        priority = 1
        enabled = True
        calls = 0

        def search(self, keyword):
            return [BookResult(title=keyword, url=f"http://pc/{i}",
                               source=self.name, source_display=self.display)
                    for i in range(2)]

        def probe(self, r):
            type(self).calls += 1
            return {"ok": True, "chapters": 3, "ms": 1}

        def get_chapters(self, url): return []
        def fetch(self, *a, **k): raise AssertionError("不该走到这")

    _H.reset()
    _CountProbe.calls = 0
    engP = E.Engine(sources=[_CountProbe])
    candsP = _CountProbe().search("探两遍")
    tal: dict = {}
    engP.probe_all(candsP, tally=tal)
    first_round = _CountProbe.calls
    check("⑨-1 第一轮：2 个候选各探一次（反证下面那条不是「压根不探」）",
          first_round == 2, f"探了 {first_round} 次")
    engP.probe_all(candsP, tally=tal)
    check("⑨-2 ★ 已探过的候选不再探第二遍（线上那 12 秒就死在这）",
          _CountProbe.calls == first_round,
          f"第二轮又多探了 {_CountProbe.calls - first_round} 次")
    check("⑨-3 账本记下「几轮 / 探几个 / 跳过几个已验」（search.done 的 探测=）",
          tal.get("rounds") == 2 and tal.get("probed") == 2
          and tal.get("skipped") == 2,
          f"tally={tal}")

    # ---- ⑨b：**超预算被扔下**的候选也不许被第二处 probe_all 重探 ----
    # 2026-12-06《人类简史》线上现场：
    #     search.done 书名=人类简史 候选=1 可读=0 耗时ms=27591 \
    #                  探测=2轮/探2个/跳过已验0
    # 第一轮 12 秒超预算，候选停在「未验证」（available 仍是 None）→
    # 第二处 probe_all 用 `available is not None` 判重，看它"没验过" → 再探 12 秒。
    # 关键在于：**「试过」和「验完」是两件事**，拿后者冒充前者，去重等于没装。
    started = threading.Event()

    class _HangProbe(Source):
        name = "probe_hang"
        display = "探测卡住的源"
        priority = 1
        enabled = True
        calls = 0

        def search(self, keyword):
            return [BookResult(title=keyword, url=f"http://ph/{i}",
                               source=self.name, source_display=self.display)
                    for i in range(2)]

        def probe(self, r):
            type(self).calls += 1
            started.set()
            time.sleep(1.0)          # 一定超过下面给的 0.2s 预算
            return {"ok": True, "chapters": 3, "ms": 1}

        def get_chapters(self, url): return []
        def fetch(self, *a, **k): raise AssertionError("不该走到这")

    _HangProbe.calls = 0
    started.clear()
    engH = E.Engine(sources=[_HangProbe])
    candsH = _HangProbe().search("探卡住")
    talH: dict = {}
    engH.probe_all(candsH, top=2, budget=0.2, tally=talH)
    started.wait(1.0)
    check("⑨b-1 第一轮超预算后候选保持「未验证」（本组的前提，先证明它真没验完）",
          all(r.available is None for r in candsH),
          f"available={[r.available for r in candsH]}")
    check("⑨b-2 试过的候选被记为「试过」（available 答不了这个问题）",
          all(r.probe_tried for r in candsH),
          f"probe_tried={[r.probe_tried for r in candsH]}")
    before = _HangProbe.calls
    engH.probe_all(candsH, top=2, budget=0.2, tally=talH)
    check("⑨b-3 ★ 第二轮不许重探「试过但没验完」的候选（线上那 12 秒死在这）",
          _HangProbe.calls == before,
          f"第二轮又多探了 {_HangProbe.calls - before} 次")
    check("⑨b-4 账本把这批算进「跳过已验」（否则「跳过=0」看着像去重没生效）",
          talH.get("skipped") == 2, f"tally={talH}")

    # --------------------------------------------------------------
    print("\n—— ⑨c 探测失败要分清「站不行」和「我们自己锁了 90 秒」 ——")
    # 现场（2026-12-06 本机复现《人类简史》）：唯一候选的备注是
    # 「该站点刚被限流，冷却中（还剩 61s）」—— 而那个站 1 分钟前还是好的，
    # 是我们自己探测超时给它上的锁。`可读=0` 与"页面打不开"在账本上一模一样，
    # 处置却相反：前者等 90 秒再搜就有，后者要换源/修解析。
    class _CooledProbe(Source):
        name = "cooled_src"
        display = "被本地冷却的源"
        priority = 1
        enabled = True

        def search(self, keyword):
            return [BookResult(title=keyword, url="http://cooled.example/1",
                               source=self.name, source_display=self.display)]

        def probe(self, r):
            raise LocalCooldown(61.0, "cooled.example")

        def get_chapters(self, url): return []
        def fetch(self, *a, **k): raise AssertionError("不该走到这")

    class _BadPageProbe(_CooledProbe):
        name = "badpage_src"
        display = "页面真坏的源"

        def probe(self, r):
            raise RuntimeError("这个地址不是目录页（没解析到章节列表）")

    talC: dict = {}
    engC = E.Engine(sources=[_CooledProbe])
    outC = engC.probe_all(_CooledProbe().search("冷却书"), tally=talC)
    check("⑨c-1 冷却导致的失败仍标「不可用」（本轮确实读不到，不谎报可用）",
          outC and outC[0].available is False)
    check("⑨c-2 但它被单独标记为「卡在我们的冷却上」",
          outC and outC[0].probe_cooled is True,
          f"note={outC[0].note if outC else '-'}")
    check("⑨c-3 账本点名冷却次数与域名",
          talC.get("cooled") == 1
          and "cooled.example" in ",".join(talC.get("cooled_hosts") or []),
          f"tally={talC}")
    check("⑨c-4 search.done 的 探测= 里写得出「冷却1(域名)」",
          "冷却1" in E.probe_ledger(talC)["探测"]
          and "cooled.example" in E.probe_ledger(talC)["探测"],
          E.probe_ledger(talC)["探测"])

    talD: dict = {}
    engD = E.Engine(sources=[_BadPageProbe])
    outD = engD.probe_all(_BadPageProbe().search("坏页书"), tally=talD)
    check("⑨c-5 ★ 反向：页面真的坏了**不许**记成冷却（否则这条判据在撒谎）",
          outD and outD[0].probe_cooled is False
          and int(talD.get("cooled", 0)) == 0,
          f"tally={talD}")

    # --------------------------------------------------------------
    print("\n—— ⑩ 客户端断开要立刻停探测（不许等满一个候选的详情页） ——")
    # 动机（线上 2026-11-02 01:23:54，搜《情欲超市全集》）：
    #
    #     01:23:54 客户端已断开，扇出收手：已返回 2/7 个源
    #     01:24:06 探测超预算            ← 断开后 12 秒
    #     01:24:10 探测超预算            ← 断开后 16 秒
    #     01:24:18 跳过正文抽样（已耗 25.8s）
    #     01:24:18 search.done ... aborted=True 耗时ms=25810
    #
    # 根因：`for fut in as_completed(futs, timeout=budget)` 把 `should_stop()`
    # 检查写在**循环体**里，而循环体要等第一个候选探完才进得去 ——
    # 一个卡住的详情页就能把"断连止损"拖满整个探测预算。
    # 判据刻意避开耗时阈值（会随机器负载漂），只看**机制**：
    #   · 断开发生在进入探测之前 → 一个候选都不该被提交（次数为 0，确定性）
    #   · 断开发生在探测途中     → 必须显著早于 budget 返回（2s 预算，<1s 返回）
    gate = threading.Event()

    class _BlockProbe(Source):
        name = "probe_block"
        display = "详情页卡住的源"
        priority = 1
        enabled = True
        calls = 0

        def search(self, keyword):
            return [BookResult(title=keyword, url=f"http://pb/{i}",
                               source=self.name, source_display=self.display)
                    for i in range(3)]

        def probe(self, r):
            type(self).calls += 1
            gate.wait(30)          # 假装这个详情页永远打不开
            return {"ok": True, "chapters": 3, "ms": 1}

        def get_chapters(self, url): return []
        def fetch(self, *a, **k): raise AssertionError("不该走到这")

    _H.reset()
    _BlockProbe.calls = 0
    engB = E.Engine(sources=[_BlockProbe])
    candsB = _BlockProbe().search("断开了")
    _t = time.time()
    engB.probe_all(candsB, should_stop=lambda: True, budget=2.0)
    spent1 = time.time() - _t
    check("⑩-1 ★ 进来时已经没有订阅者 → 一个候选都不提交（不烧详情页）",
          _BlockProbe.calls == 0,
          f"还是提交了 {_BlockProbe.calls} 个探测")
    check("⑩-2 立刻返回，不等探测预算", spent1 < 0.5, f"花了 {spent1:.2f}s")

    _stop_at = time.time() + 0.05
    _BlockProbe.calls = 0
    _t = time.time()
    engB.probe_all(candsB, should_stop=lambda: time.time() >= _stop_at,
                   budget=2.0)
    spent2 = time.time() - _t
    check("⑩-3 ★ 探到一半断开也要早收（2s 预算，不能等满）",
          spent2 < 1.0, f"花了 {spent2:.2f}s（旧写法会等满 2.0s）")
    gate.set()                 # 放开卡住的探测线程，别让测试进程退不出去

    # 反向：没断开时必须真能探出结果 —— 否则上面两条"不探/早退"
    # 可能只是因为探测压根不工作（恒真的判据没有牙）。
    _H.reset()
    _BlockProbe.calls = 0
    candsC = _BlockProbe().search("没断开")
    engC = E.Engine(sources=[_BlockProbe])
    talC: dict = {}
    outC = engC.probe_all(candsC, should_stop=lambda: False, budget=2.0,
                          tally=talC)
    check("⑩-4 反向：没断开时 3 个候选都探到了（证明上面不是恒真）",
          _BlockProbe.calls == 3
          and sum(1 for r in outC if r.available) == 3,
          f"探了 {_BlockProbe.calls} 次、可用 {sum(1 for r in outC if r.available)}")
    check("⑩-5 账本在正常路径也要有数（rounds=1 / 探3个 / 跳过0）",
          talC.get("rounds") == 1 and talC.get("probed") == 3
          and talC.get("skipped") == 0,
          f"tally={talC}")

    # --------------------------------------------------------------
    print("\n—— ⑪ 正文抽样也有同一个病灶（断连要立刻停，不许等满一本） ——")
    # 今天（2026-11-02）只修 probe_all 的话就是"半修"：`verify_samples` 里
    # 是一模一样的 `for fut in as_completed(futs, timeout=budget)` +
    # 循环体内 `should_stop()`。今天它没被踩到纯属运气 ——
    # 两笔断连都在探测阶段就把预算烧完了，抽样被整段跳过。
    _H.reset()
    gateS = threading.Event()

    class _SampleGate(Source):
        name = "sample_gate"
        display = "正文页卡住的源"
        priority = 1
        enabled = True
        calls = 0

        def search(self, keyword):
            return [BookResult(title=keyword, url=f"http://sg/{i}",
                               source=self.name, source_display=self.display)
                    for i in range(2)]

        def probe(self, r): return {"ok": True, "chapters": 3, "ms": 1}

        def sample(self, r):
            type(self).calls += 1
            gateS.wait(30)
            r.sample_ok = True
            return {"ok": True, "chars": 500}

        def get_chapters(self, url): return []
        def fetch(self, *a, **k): raise AssertionError("不该走到这")

    def _ready(kw):
        cands = _SampleGate().search(kw)
        for r in cands:
            r.available = True
        return cands

    _SampleGate.calls = 0
    engS = E.Engine(sources=[_SampleGate])
    ab0 = engS.verify_samples(_ready("抽样甲"), should_stop=lambda: True,
                              budget=2.0)
    check("⑪-1 ★ 进来时已无订阅者 → 一本都不抽", _SampleGate.calls == 0,
          f"还是抽了 {_SampleGate.calls} 本")
    check("⑪-2 这种情况要如实报 aborted（断连止损靠它判红）", ab0 is True,
          f"aborted={ab0}")

    _stop_at2 = time.time() + 0.05
    _SampleGate.calls = 0
    _t = time.time()
    ab1 = engS.verify_samples(_ready("抽样乙"),
                              should_stop=lambda: time.time() >= _stop_at2,
                              budget=2.0)
    spent3 = time.time() - _t
    check("⑪-3 ★ 抽到一半断开也要早收（2s 预算，不能等满）", spent3 < 1.0,
          f"花了 {spent3:.2f}s（旧写法会等满 2.0s）")
    check("⑪-4 中途断开也要报 aborted", ab1 is True, f"aborted={ab1}")
    gateS.set()

    # 反向：没断开时抽样必须真的跑（否则上面三条"不抽/早退"可能只是没实现）
    _H.reset()
    _SampleGate.calls = 0
    ab2 = engS.verify_samples(_ready("抽样丙"), should_stop=lambda: False,
                              budget=2.0)
    check("⑪-5 反向：没断开时 2 本都抽了、且没误报 aborted",
          _SampleGate.calls == 2 and ab2 is False,
          f"抽了 {_SampleGate.calls} 本、aborted={ab2}")

    print("\n" + "=" * 62)
    if fail_n == 0:        print(f"通过 {ok_n} · 失败 0\n✓ 全部通过")
    else:
        print(f"通过 {ok_n} · 失败 {fail_n}\n✗ 有 {fail_n} 项没过")
    print("=" * 62)
    return 1 if fail_n else 0


if __name__ == "__main__":
    sys.exit(main())
