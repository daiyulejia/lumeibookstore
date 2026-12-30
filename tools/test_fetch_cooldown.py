"""抓取层的「重试」与「冷却」订单：一次失败只许发一枪。

为什么单独一套（2026-12-06 复盘）
--------------------------------
线上《人类简史》那一轮是 `候选=1 可读=0 耗时ms=27591`，探测账写着
`2轮/探2个/跳过已验0`。翻日志才看清两件事叠在一起：

  ① `fetch_text` 在**连接级失败**（ConnectTimeout）时先 `mark_blocked` 把这个
     域名锁 90 秒，**然后睡 0.5 秒又敲一次门** —— 第二枪必然落空，
     但要再等一个完整超时（12s）。一次探测因此 25 秒，而探测预算 12 秒。
  ② 冷却检查只在**进函数时**看一次，重试那一枪根本不查 ——
     「刚宣布封锁，转身又发请求」。同一个坑的老形态见 11-04 那条缝：
     先查状态、后动手，中间隔一次 await 就是一道缝。

这两条都不报错、不崩，只表现为"慢"和"这本书读不了"，人工回归必漏。

判定要点（判据三问）
--------------------
① 不用耗时阈值（"25 秒太慢"会随机器负载漂）—— 数**发了几个请求**。
② 把功能拆掉这条还红吗：把 `break` 改回重试，请求数立刻变 2 → 红。
③ 正反都验：连接失败**不许**重试；而 5xx 抖动**必须**照旧重试
   （改这一处最容易顺手把退避重试一起砍掉）。
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import utils as U  # noqa: E402
from app.errors import LocalCooldown, is_local_cooldown  # noqa: E402


OK = 0
FAILS: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    global OK
    if cond:
        OK += 1
        print(f"  ✓ {name}")
    else:
        FAILS.append(name)
        print(f"  ✗ {name}" + (f"  [{extra}]" if extra else ""))


class _Cap(logging.Handler):
    """把 novel.utils 的日志收进来 —— 判据要看"说没说清为什么"。"""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())

    def text(self) -> str:
        return "\n".join(self.lines)


def _install(handler):
    """把 httpx 的"真发请求"换成本地动作，并统计调用次数。"""
    n = {"calls": 0}

    def h(request: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        return handler(request, n)

    def _mock_make(*, verify: bool, use_proxy: bool):
        return httpx.Client(transport=httpx.MockTransport(h), verify=verify,
                            trust_env=False)

    U.close_clients()
    U._make_client = _mock_make          # type: ignore[assignment]
    return n


def main() -> int:
    orig_make = U._make_client
    orig_interval = U.MIN_INTERVAL
    U.MIN_INTERVAL = 0.0                 # 别为了跑测试白等同域限速
    U.cooldown_clear()
    cap = _Cap()
    lg = logging.getLogger("novel.utils")
    lg.addHandler(cap)
    old_level = lg.level
    lg.setLevel(logging.INFO)
    try:
        # ----------------------------------------------------------
        print("\n—— ① 连接级失败：只许发一枪，然后锁域名 ——")

        def die(request, n):
            raise httpx.ConnectTimeout("timed out", request=request)

        n = _install(die)
        U.cooldown_clear()
        cap.lines.clear()
        err = None
        try:
            U.fetch_text("http://conn-dead.invalid/a", retries=2)
        except Exception as e:  # noqa: BLE001
            err = e
        check("连接超时会抛错（不是静默返回空正文）", err is not None,
              type(err).__name__ if err else "-")
        check("★ 只发了一个请求（原来 mark_blocked 之后还会再敲一次门）",
              n["calls"] == 1, f"实际发了 {n['calls']} 个")
        check("域名被锁（90s）—— 这是「别再撞」的执行部分",
              U.cooldown_left("http://conn-dead.invalid/a") > 0,
              str(U.cooldown_left("http://conn-dead.invalid/a")))
        # 判据要能自己解释自己：只写"域名 X 进入冷却"看不出为什么
        check("冷却日志写清了原因（连不上/哪种异常）",
              "进入冷却" in cap.text() and "连不上" in cap.text(),
              cap.text()[-300:])
        check("失败原因保留原始类型，没有被冷却文案顶掉",
              not is_local_cooldown(err), f"{type(err).__name__}: {err}")

        # ----------------------------------------------------------
        print("\n—— ② 冷却期内：一个请求都不许发，且必须是 LocalCooldown ——")
        n2 = _install(die)
        err2 = None
        try:
            U.fetch_text("http://conn-dead.invalid/a", retries=2)
        except Exception as e:  # noqa: BLE001
            err2 = e
        check("★ 冷却期内零请求（不是「再试一次看看」）", n2["calls"] == 0,
              f"实际发了 {n2['calls']} 个")
        check("冷却期内抛的是 LocalCooldown（不是裸 RuntimeError）",
              isinstance(err2, LocalCooldown),
              type(err2).__name__ if err2 else "-")

        # ----------------------------------------------------------
        print("\n—— ③ 冷却检查在**每次尝试之前**（不是只在进函数时）——")
        # 构造：第一次请求返回 500（会触发退避重试），但同时把域名锁上
        # （模拟"另一个线程/另一个候选刚把它判成被拦"）。第二次尝试必须
        # 一枪不发、直接抛 LocalCooldown。
        def lock_then_500(request, n):
            U.mark_blocked(str(request.url), 90, why="测试：中途锁上")
            return httpx.Response(500, text="boom", request=request)

        n3 = _install(lock_then_500)
        U.cooldown_clear()
        err3 = None
        try:
            U.fetch_text("http://mid-lock.invalid/b", retries=2)
        except Exception as e:  # noqa: BLE001
            err3 = e
        check("★ 中途被锁后不再发第二枪", n3["calls"] == 1,
              f"实际发了 {n3['calls']} 个")
        check("中途被锁时以 LocalCooldown 收场（归因正确）",
              isinstance(err3, LocalCooldown),
              type(err3).__name__ if err3 else "-")

        # ----------------------------------------------------------
        print("\n—— ④ 反向：5xx 抖动仍要照旧重试（别把退避一起砍掉）——")

        def flaky(request, n):
            if n["calls"] < 3:
                return httpx.Response(503, text="busy", request=request)
            return httpx.Response(200, text="终于好了", request=request)

        n4 = _install(flaky)
        U.cooldown_clear()
        got = U.fetch_text("http://flaky.invalid/c", retries=3)
        check("★ 5xx 抖动重试到成功（原有退避行为没被改坏）",
              got == "终于好了" and n4["calls"] == 3,
              f"calls={n4['calls']} text={got[:20]!r}")
        check("抖动成功之后不留下冷却",
              U.cooldown_left("http://flaky.invalid/c") == 0.0)

        # ----------------------------------------------------------
        print("\n—— ⑤ 反向：429 仍按 5xx 那档重试（不要误判成「被封」）——")

        def busy(request, n):
            if n["calls"] < 2:
                return httpx.Response(429, text="slow down", request=request)
            return httpx.Response(200, text="ok", request=request)

        n5 = _install(busy)
        U.cooldown_clear()
        got5 = U.fetch_text("http://busy.invalid/d", retries=3)
        check("429 会重试（不是 FatalHTTP 直接放弃）",
              got5 == "ok" and n5["calls"] == 2,
              f"calls={n5['calls']}")

        # ----------------------------------------------------------
        print("\n—— ⑥ 403：先换一次移动 UA 再判死（且只换一次）——")
        # 2026-12-21 实测：mele6 章节页 / wyshu 分类页对桌面 UA 回 403「访问受限」，
        # 同一秒换 iPhone UA 就 200。只补某个来源会漏掉其它入口 —— 修在 fetch_text。

        def ua_gate(request, n):
            ua = request.headers.get("user-agent", "")
            if "iPhone" in ua:
                return httpx.Response(200, text="移动页正文", request=request)
            return httpx.Response(403, text="访问受限", request=request)

        n6 = _install(ua_gate)
        U.cooldown_clear()
        got6 = ""
        try:
            got6 = U.fetch_text("http://ua-gate.invalid/f", retries=3)
        except Exception:  # noqa: BLE001
            got6 = ""
        check("★ 桌面 UA 403 → 换移动 UA 成功拿到正文",
              got6 == "移动页正文" and n6["calls"] == 2,
              f"calls={n6['calls']} text={got6[:20]!r}")

        def always403(request, n):
            return httpx.Response(403, text="访问受限", request=request)

        n6b = _install(always403)
        U.cooldown_clear()
        err6b = None
        try:
            U.fetch_text("http://deny.invalid/e", retries=3)
        except Exception as e:  # noqa: BLE001
            err6b = e
        check("★ 两次 403 就停手（不是无限重试）",
              n6b["calls"] == 2 and err6b is not None,
              f"calls={n6b['calls']} err={type(err6b).__name__ if err6b else '-'}")
        check("最终报错仍是 403（换 UA 不吞掉原判据）",
              "403" in str(err6b), str(err6b))

        # ----------------------------------------------------------
        print("\n—— ⑥b 反向：其它 4xx 仍立刻放弃（不换 UA）——")

        def not_found(request, n):
            return httpx.Response(404, text="no", request=request)

        n6c = _install(not_found)
        U.cooldown_clear()
        try:
            U.fetch_text("http://gone.invalid/g", retries=3)
        except Exception:  # noqa: BLE001
            pass
        check("404 只发一枪（4xx 不重试）", n6c["calls"] == 1,
              f"实际发了 {n6c['calls']} 个")
        # ----------------------------------------------------------
        print("\n—— ⑦ 闸门装在所有入口上：任何 mark_blocked 都必须说「为什么」——")
        # 今天为《人类简史》那笔冷却翻日志，只看到「域名 X 进入冷却 90s」，
        # 是靠"两条记录相隔 13 秒"才反推出是连接超时。全仓有 3 个调用点
        # （fetch_text / 自有来源限速页 / xbqg5200 空壳页），补一处没用 ——
        # 共同点要按共同点收敛，否则下次新增一处又静默。
        import ast
        from pathlib import Path as _P
        ROOT = _P(__file__).resolve().parent.parent
        missing: list[str] = []
        sites = 0
        # 2026-12-30：搜索限速页的冷却拆成 `mark_search_blocked`（只锁搜索接口，
        # 不锁书页）。它也是冷却入口，同样必须写 `why=`，不然闸门漏一半。
        for f in sorted((ROOT / "app").rglob("*.py")):
            try:
                tree = ast.parse(f.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                name = getattr(fn, "id", None) or getattr(fn, "attr", None)
                if name not in ("mark_blocked", "mark_search_blocked"):
                    continue
                sites += 1
                if not any(k.arg == "why" for k in node.keywords):
                    missing.append(f"{f.relative_to(ROOT)}:{node.lineno}")
        check("找到了全部调用点（不是扫了个空目录就变绿）", sites >= 3,
              f"只找到 {sites} 处")
        check("★ 每个调用点都写了冷却原因（why=）", not missing,
              "、".join(missing))

    finally:
        U._make_client = orig_make       # type: ignore[assignment]
        U.MIN_INTERVAL = orig_interval
        U.cooldown_clear()
        U.close_clients()
        lg.removeHandler(cap)
        lg.setLevel(old_level)

    print()
    if FAILS:
        print(f"❌ {len(FAILS)} 项未通过：")
        for f in FAILS:
            print(f"   - {f}")
        return 1
    print(f"✅ 全部通过（{OK} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
