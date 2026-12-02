"""榜单持久化 + 定时调度的回归（纯离线，不联网）。

为什么这两件事要一起测
----------------------
它们是一体的：落盘是为了「重启后立刻有内容」，定时是为了「内容一直是新的」。
单独测任何一半都测不出真问题 —— 比如「落盘了但时间戳被重置」这种 bug，
只看落盘文件是好的，只有把「读回来的 age 必须还是老样子」断言上才抓得住。

所以这里**全部假造抓取**（monkeypatch `_fetch_one`），不碰网络：
  · 快、稳、不依赖站点心情
  · 能精确构造「抓到了」「抓到空」「抛异常」三种情况

覆盖面：
  A. 落盘 → 读回（含「时间戳不能重置」这个关键语义）
  B. 空结果不覆盖好缓存（落盘版也要成立）
  C. refresh(force=True/False) 的选择性
  D. 调度线程：真的会跑、能被叫醒、能干净停掉、异常不会把线程弄死
  E. 关掉开关就不启动
"""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ⚠ 必须在 import app.ranks 之前设：模块级就把 _DB 定死了。
_TMP = Path(tempfile.mkdtemp(prefix="nd-ranks-"))
os.environ["NOVEL_RANKS"] = str(_TMP / "ranks.json")
os.environ["NOVEL_SCHED"] = "0"          # 默认别让调度线程自己跑起来


def main() -> int:
    from app import ranks
    from app import sched

    fails: list[str] = []

    def check(label: str, cond: bool) -> None:
        print(f"  {'✓' if cond else '✗'} {label}")
        if not cond:
            fails.append(label)

    def fake_fetch(mapping):
        """把 _fetch_one 换成查表；表里没写的 kind 返回空。"""
        def _f(kind):
            v = mapping.get(kind, [])
            if isinstance(v, Exception):
                raise v
            return list(v)
        return _f

    def item(t: str) -> dict:
        return {"title": t, "author": "某人", "url": "", "source": "384g",
                "source_display": "新笔趣阁", "words": "1字", "updated": "2026-01-01",
                "status": "连载中", "kind": "allvisit"}

    # =====================================================================
    print("== A. 落盘 → 读回（时间戳不能重置）==")
    ranks.clear_cache()
    old_ts = time.time() - 600          # 假装 10 分钟前抓的
    ranks._CACHE["allvisit"] = (old_ts, [item("落盘书")])
    ranks._save_to_disk()
    check("落盘文件已生成", Path(os.environ["NOVEL_RANKS"]).exists())

    # 模拟重启：清内存、允许重新加载
    ranks._CACHE.clear()
    ranks._loaded = False
    ranks._load_from_disk()
    got = ranks._CACHE.get("allvisit")
    check("读回后条目还在", bool(got) and got[1][0]["title"] == "落盘书")
    check("⚠ 时间戳保持原样（不是「刚刚」）", bool(got) and abs(got[0] - old_ts) < 1.0)

    st = ranks.cache_status()
    age = st["kinds"]["allvisit"]["age"]
    check(f"体检报告里的 age 也是老的（{age}s，应≈600）", age is not None and age >= 590)
    check("该榜单仍算新鲜（600 < 1800 的 TTL）", st["kinds"]["allvisit"]["fresh"] is True)

    # 过期的情况：读回来就该是「不新鲜」，下次访问自然触发刷新
    ranks._CACHE.clear()
    ranks._loaded = False
    ranks._CACHE["allvisit"] = (time.time() - 99999, [item("老书")])
    ranks._save_to_disk()
    ranks._CACHE.clear()
    ranks._loaded = False
    ranks._load_from_disk()
    check("超 TTL 的缓存读回来标记为不新鲜",
          ranks.cache_status()["kinds"]["allvisit"]["fresh"] is False)

    # =====================================================================
    print()
    print("== B. 空结果不覆盖好缓存（落盘版也要成立）==")
    ranks.clear_cache()
    ranks._fetch_one = fake_fetch({"allvisit": [item("好书")]})
    ranks.get_rank("allvisit")
    check("先抓到一条", ranks._CACHE["allvisit"][1][0]["title"] == "好书")

    ranks._CACHE["allvisit"] = (0.0, ranks._CACHE["allvisit"][1])   # 强制过期
    ranks._fetch_one = fake_fetch({"allvisit": []})                 # 站点抽风返回空
    ranks.get_rank("allvisit")
    check("抓到空时旧数据还在（没被空列表冲掉）",
          ranks._CACHE["allvisit"][1][0]["title"] == "好书")

    # =====================================================================
    print()
    print("== C. refresh 的 force 语义 ==")
    ranks.clear_cache()
    calls: list[str] = []

    def counting_fetch(kind):
        calls.append(kind)
        return [item(f"{kind}-书")]

    ranks._fetch_one = counting_fetch
    rep = ranks.refresh(["allvisit", "allvote"], force=True)
    check(f"force=True 两类都抓了（{rep['ok']}）", rep["ok"] == 2 and rep["failed"] == 0)
    check("确实调用了两次抓取", sorted(calls) == ["allvisit", "allvote"])

    calls.clear()
    rep = ranks.refresh(["allvisit", "allvote"], force=False)
    check("force=False 且都新鲜 → 全跳过",
          rep["skipped"] == 2 and rep["ok"] == 0 and not calls)

    ranks._CACHE["allvisit"] = (0.0, ranks._CACHE["allvisit"][1])    # 弄过期一个
    calls.clear()
    rep = ranks.refresh(["allvisit", "allvote"], force=False)
    check("force=False 只补过期的那个", rep["ok"] == 1 and calls == ["allvisit"])

    # 抓取抛异常不能把 refresh 带崩
    ranks.clear_cache()
    ranks._fetch_one = fake_fetch({"allvisit": RuntimeError("站点炸了"),
                                   "allvote": [item("正常的")]})
    rep = ranks.refresh(["allvisit", "allvote"], force=True)
    check("一类抛异常，另一类照常成功", rep["ok"] == 1 and rep["failed"] == 1)

    # =====================================================================
    print()
    print("== D. 调度线程 ==")
    ranks.clear_cache()
    ticks: list[float] = []

    def tick_fetch(kind):
        ticks.append(time.time())
        return [item("定时书")]

    ranks._fetch_one = tick_fetch
    os.environ["NOVEL_SCHED"] = "1"
    os.environ["NOVEL_SCHED_FIRST_DELAY"] = "0.05"

    ok = sched.start(interval=0.4)
    check("调度线程起来了", ok is True)
    check("状态显示 running", sched.status()["running"] is True)

    # ⚠ 这里的"一轮"必须**从 SUPPORTED 推**，不能写死 6。
    #   加一类榜单（2026-10-12 加了 weekvisit）时写死的 6 不会报红 ——
    #   它只是从"一轮 = 全部"悄悄变成"一轮 ≥ 6"，判据就废了。
    N = len(ranks.SUPPORTED)
    deadline = time.time() + 6
    while time.time() < deadline and len(ticks) < N * 2:
        time.sleep(0.1)
    check(f"自动跑过至少一轮（抓了 {len(ticks)} 次）", len(ticks) >= N)
    check(f"一轮 = 全部 {N} 类", len(ticks) >= N)

    before = len(ticks)
    sched.wake()                       # 手动叫醒，应立刻再来一轮
    deadline = time.time() + 4
    while time.time() < deadline and len(ticks) < before + N:
        time.sleep(0.1)
    check(f"wake() 能催出下一轮（{before} → {len(ticks)}）", len(ticks) >= before + N)

    st = sched.status()
    check("status 里有 runs 计数", st["runs"] >= 2)
    check("status 记录上次结果", st["last_ok"] is not None)

    sched.stop()
    time.sleep(0.3)
    check("stop() 之后线程停了", sched.status()["running"] is False)
    n_after_stop = len(ticks)
    time.sleep(0.8)
    check("停掉之后不再抓（真停了）", len(ticks) <= n_after_stop + 6)

    # 抓取抛异常，线程必须活着（不能一崩就死）
    print()
    print("== D2. 抓取一直失败，线程不能死 ==")
    def boom(kind):
        raise RuntimeError("永远失败")
    ranks._fetch_one = boom
    os.environ["NOVEL_SCHED_FIRST_DELAY"] = "0.05"
    sched.start(interval=0.3)
    time.sleep(1.2)
    check("一直失败但线程仍活着", sched.status()["running"] is True)
    check("错误被记进 last_error", bool(sched.status()["last_error"]))
    sched.stop()
    time.sleep(0.3)

    # =====================================================================
    print()
    print("== F. 撞预算收手：日志 / status / last_error 都必须点名 ==")
    # 2026-11-15 本地实例实测：一晚三次「刷新超预算（25s），先收手：已完成 6/7」，
    # 而调用方那行写的是「成功 6 / 失败 0，耗时 25.01s」——
    # 少了哪一类、到底有没有少，一个字都没有。`pending` 只存在于
    # refresh() 的返回值里，而定时任务是**直接调它**的（不走 /api/ranks/refresh
    # 那条带日志的入口），于是这层信息在唯一的真实调用路径上被丢掉了。
    #
    # ⚠ 2026-12-02 改：原来的断言 `redirect_stdout` 抓的是 **stdout** ——
    #   "喊出来了"证明了，"留了档"没证明。定时线程的账当时正是走 print，
    #   落到 serve.py 重定向的 `logs/server-*.log`；本机实例 216 轮刷新，
    #   `logs/app.log` 里 0 行。判据测的是人能看见的那条路，不是复盘要
    #   grep 的那条路，所以它绿了一整天而账本根本不存在。
    #   现在改成抓 `novel.ranks` 的 logging 记录（app.log 侧同一份）。
    import logging  # noqa: PLC0415

    class _Cap(logging.Handler):
        def __init__(self) -> None:
            super().__init__()
            self.lines: list[str] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.lines.append(record.getMessage())

    N = len(ranks.SUPPORTED)
    slow_kind = ranks.SUPPORTED[-1]["kind"]

    def one_slow(kind):
        if kind == slow_kind:
            time.sleep(0.6)
        return [item(f"{kind}-书")]

    orig_budget = ranks.RANKS_REFRESH_BUDGET
    ranks._fetch_one = one_slow
    ranks.RANKS_REFRESH_BUDGET = 0.25
    cap = _Cap()
    _lg = logging.getLogger("novel.ranks")
    old_level = _lg.level
    _lg.addHandler(cap)
    _lg.setLevel(logging.INFO)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rep = sched.run_once()
    finally:
        ranks.RANKS_REFRESH_BUDGET = orig_budget
        _lg.removeHandler(cap)
        _lg.setLevel(old_level)
    logs = "\n".join(cap.lines)
    # 收尾那一行单独取出来 —— 断言必须落在**这一行**上：
    # 别的行（「刷新超预算…还欠 X」）也带类名，混着看就会替它背锅。
    summary = next((l for l in cap.lines if l.startswith("ranks.refresh")), "")
    out = buf.getvalue()
    st = sched.status()
    pend = int(rep.get("pending") or 0)
    print(f"     pending={pend} kinds={rep.get('pending_kinds')} "
          f"logger={summary[:120] or '(空)'}")
    print(f"     status={ {k: st.get(k) for k in ('last_pending', 'last_pending_kinds', 'last_error')} }")
    check(f"确实有一类撞预算没跑完（pending={pend}）", pend == 1)
    check(f"收尾那行本身点名了欠的那一类（{slow_kind}）",
          "没跑完=1" in summary and slow_kind in summary)
    # 这一条是本次的主判据：账必须进 logging（→ app.log），不许只 print。
    # 反向意义：把 sched 里的 log_summary 换成 print，这里立刻红。
    check("账本进了结构化日志（不是只 print 到 stdout）",
          any(l.startswith("ranks.refresh") for l in cap.lines))
    if not any(l.startswith("ranks.refresh") for l in cap.lines):
        print(f"     logger 捕获：{cap.lines or '(空)'} / stdout：{out[:100]!r}")
    check("账本点名了触发方（触发=sched）", "触发=sched" in logs)
    check("status 能看见 pending（不只在日志里）",
          st.get("last_pending") == pend)
    check("status 能看见是哪几类",
          st.get("last_pending_kinds") == [slow_kind])
    check("last_error 不再空着（「成功 6 / 失败 0」不许说没事）",
          slow_kind in (st.get("last_error") or ""))

    # 反向：没有欠账时不许恒真地报 pending / 报错
    ranks._fetch_one = fake_fetch({k: [item("都好")] for k in
                                   [d["kind"] for d in ranks.SUPPORTED]})
    cap2 = _Cap()
    _lg.addHandler(cap2)
    _lg.setLevel(logging.INFO)
    try:
        sched.run_once()
    finally:
        _lg.removeHandler(cap2)
        _lg.setLevel(old_level)
    logs2 = "\n".join(cap2.lines)
    st = sched.status()
    check("没有欠账时 pending=0", st.get("last_pending") == 0
          and not st.get("last_pending_kinds"))
    check("没有欠账时 last_error 清空", st.get("last_error") == "")
    check("没有欠账时日志不提「没跑完」", "没跑完=0" in logs2
          and "没跑完=1" not in logs2)

    # =====================================================================
    print()
    print("== E. 开关 ==")
    os.environ["NOVEL_SCHED"] = "0"
    check("NOVEL_SCHED=0 时 start 返回 False", sched.start(interval=1) is False)
    check("status.enabled = False", sched.status()["enabled"] is False)
    os.environ["NOVEL_SCHED"] = "1"
    check("恢复后 enabled = True", sched.status()["enabled"] is True)
    sched.stop()

    print()
    if fails:
        print(f"✗ {len(fails)} 项失败：")
        for f in fails:
            print(f"    {f}")
        return 1
    print("✓ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
