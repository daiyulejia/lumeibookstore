# -*- coding: utf-8 -*-
"""「站内搜索还值不值得每轮都问」—— 停用/复活这本账的判据测试（2026-12-08）。

为什么值得单独立一个测试
------------------------
这个问题已经连续四天出现在日报欠账里（12-04 / 12-05 / 12-06 / 12-07 的
「源池 N 个里 M 个长期死」），而它的成因**不是**"站坏了"——`is_healthy`
对可搜源用的是**终身比值** `fail_down > ok*2`，所以一个历史很成功的站
（实测 `www.384g.com` ok=1515 / fail_down=804，搜索页三次全 403）
永远有本钱失败，永远留在扇出里，每轮先吃掉 5 秒预算。

本套盯六件事：
  1. 攒够 `SEARCH_BAD_MAX` 次**隔得开的**观察才停用；少一次都不行；
  2. **同一场风暴只算一次**（锚点=第一枪，不能滑动 —— 11-28 的教训）；
  3. 停用之后 `is_searchable` / `searchable_sites` / `stats` 三个消费方一起变；
  4. 停用**不是终判**：试用通道能把它捞回来，一次成功就清账；
  5. 空结果（站里没这本书）与"我们自己的限流冷却"**都不许**记这本账；
  6. 记账点只有两处且都在 registry_source 里（异常分支在冷却判断**之后**、
     超预算分支在日志**之后**）—— 判据只许有一份。

用法：python tools/test_search_park.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 与 test_registry.py 同样的护栏：导入期就把库指到临时目录，全程不碰生产库。
_TMPDIR = Path(tempfile.mkdtemp(prefix="novel-park-test-"))
os.environ["NOVEL_REGISTRY"] = str(_TMPDIR / "registry.json")

from app import registry as R  # noqa: E402

ok_n = 0
fail_n = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global ok_n, fail_n
    if cond:
        ok_n += 1
        print(f"  ✓ {name}")
    else:
        fail_n += 1
        print(f"  ✗ {name} {extra}")


# 假时钟：这本账全部依赖"隔了多久"，用真实时间就得真等 5 分钟。
_CLOCK = {"t": 1_800_000_000}
_real_now = R._now


def _fake_now() -> int:
    return _CLOCK["t"]


def advance(sec: int) -> None:
    _CLOCK["t"] += sec


def seed(host: str) -> dict:
    """造一个「健康 + 有可搜模板」的站，并把内存缓存丢掉重读。

    ⚠ 必须 `flush()` 再丢缓存：`_maybe_save()` 是**节流**的（`SAVE_MIN_INTERVAL`），
    刚写完就 `_cache=None` 会让下一次 `_load()` 从盘上读到**旧内容**，
    把刚造的夹具冲掉 —— 断言于是测的是"夹具没了"，不是被测逻辑。
    """
    R.note_site(host, ok=True, name=host)
    R.note_search_tpl(host, "/?s={kw}")
    R.note_site(host, ok=True)
    R.flush()
    R._cache = None
    return R.known_site(host)


def main() -> int:
    print(f"\n临时库：{R._DB}")
    R._now = _fake_now
    try:
        # ---------------------------------------------------------------
        print("\n—— 1. 前提：健康的可搜站一开始是可搜的 ——")
        seed("park-a.com")
        s = R.known_site("park-a.com")
        check("前提：它健康", R.is_healthy(s), str(s.get("ok")))
        check("前提：它可搜", R.is_searchable(s))
        check("前提：这本账是空的", R.search_bad_count(s) == 0)
        check("前提：没被停用", not R.search_parked(s))

        # ---------------------------------------------------------------
        print("\n—— 2. 同一场风暴只算一次（锚点=第一枪）——")
        n1 = R.note_search_bad("park-a.com", why="抓取失败(HTTP 403)")
        check("第一次记 1", n1 == 1, str(n1))
        n2 = R.note_search_bad("park-a.com", why="抓取失败(HTTP 403)")
        n3 = R.note_search_bad("park-a.com", why="抓取失败(HTTP 403)")
        check("同一秒连记两次只算一次（共 1 次）", n2 == 1 and n3 == 1, f"{n2}/{n3}")
        advance(R.SEARCH_BAD_GAP // 2)
        n4 = R.note_search_bad("park-a.com", why="抓取失败(HTTP 403)")
        check(f"{R.SEARCH_BAD_GAP // 2}s 后仍在窗口内，仍算一次", n4 == 1, str(n4))
        # 锚点必须停在第一枪：如果实现里"被合并的观察也刷新 at"，
        # 下面这一枪（距第一枪已 2*GAP）就会被永远推回窗口内 —— 票数停在 0。
        advance(R.SEARCH_BAD_GAP // 2 + 1)
        n5 = R.note_search_bad("park-a.com", why="抓取失败(HTTP 403)")
        check("隔满一个窗口后算第二次（锚点没有滑动）", n5 == 2, str(n5))

        # ---------------------------------------------------------------
        print("\n—— 3. 攒够 4 次才停用，第 3 次还留着 ——")
        advance(R.SEARCH_BAD_GAP + 1)
        n6 = R.note_search_bad("park-a.com", why="预算内没答完(5s)")
        check("第 3 次：还没停用", n6 == 3 and not R.search_parked(R.known_site("park-a.com")),
              f"n={n6}")
        check("第 3 次：仍算可搜", R.is_searchable(R.known_site("park-a.com")))
        advance(R.SEARCH_BAD_GAP + 1)
        n7 = R.note_search_bad("park-a.com", why="预算内没答完(5s)")
        s = R.known_site("park-a.com")
        check("第 4 次：停用", n7 == R.SEARCH_BAD_MAX and R.search_parked(s), f"n={n7}")
        check("停用后 is_searchable 为假", not R.is_searchable(s))
        check("停用后不在扇出名单里", "park-a.com" not in R.searchable_sites())
        st = R.stats()
        check("统计口径同步（stats 里的可搜数不含它）",
              st["sites_searchable"] == sum(1 for x in R.sites().values()
                                            if R.is_searchable(x)),
              str(st["sites_searchable"]))
        check("停用原因留了痕", "403" in str(s.get("search_bad_why"))
              or "预算" in str(s.get("search_bad_why")), str(s.get("search_bad_why")))
        check("它仍然是『健康站』（书页不受影响）", R.is_healthy(s))

        # ---------------------------------------------------------------
        print("\n—— 4. 停用不是终判：试用通道能捞回来 ——")
        check("停用的站进试用通道（否则永远回不来）",
              "park-a.com" in R.probation_sites())

        # ---------------------------------------------------------------
        print("\n—— 5. 一次真搜出东西就清账 ——")
        R.note_search_result("park-a.com", hits=2, raw=5)
        s = R.known_site("park-a.com")
        check("清账", R.search_bad_count(s) == 0, str(R.search_bad_count(s)))
        check("重新可搜", R.is_searchable(s))
        check("不再占试用名额", "park-a.com" not in R.probation_sites())

        # ---------------------------------------------------------------
        print("\n—— 6. raw>0 / hits=0 也是『它开口了』（站里有别的书）——")
        seed("park-b.com")
        for _ in range(R.SEARCH_BAD_MAX):
            R.note_search_bad("park-b.com", why="抓取失败(HTTP 403)")
            advance(R.SEARCH_BAD_GAP + 1)
        s = R.known_site("park-b.com")
        check("前提：它被停用", R.search_parked(s))
        R.note_search_result("park-b.com", hits=0, raw=3)
        check("抽到 3 条书链接（虽不含关键词）也算恢复",
              R.search_bad_count(R.known_site("park-b.com")) == 0)

        # ---------------------------------------------------------------
        print("\n—— 7. 空结果 / 我们自己限流，都不许记这本账 ——")
        seed("park-c.com")
        R.note_search_result("park-c.com", hits=0, raw=0, empty_page=True)
        check("空结果页（站里没这本书）不动这本账",
              R.search_bad_count(R.known_site("park-c.com")) == 0)
        R.note_search_result("park-c.com", hits=0, raw=0)
        check("形态失败也不动这本账（那是 search_shape 的活）",
              R.search_bad_count(R.known_site("park-c.com")) == 0)

        # ---------------------------------------------------------------
        print("\n—— 8. 行为：超预算被扔下的站会被记一笔 ——")
        src_ok = _behaviour_budget_drop()
        check("超预算分支真的调了记账函数", src_ok)

        # ---------------------------------------------------------------
        print("\n—— 9. 结构闸门：记账点只有两处，且顺序不能反 ——")
        _structural_gates()

    finally:
        R._now = _real_now
        shutil.rmtree(_TMPDIR, ignore_errors=True)

    print(f"\n{'✅ 全部通过' if not fail_n else '❌ 有失败'}（{ok_n} 通过 / {fail_n} 失败）")
    return 1 if fail_n else 0


def _behaviour_budget_drop() -> bool:
    """把 search() 的两个站做成「一个快、一个永远不回来」，
    看它是否给慢站记了账（而不是只打一行日志）。"""
    from app.sources.registry_source import RegistrySource

    host_fast, host_slow = "fast-park.test", "slow-park.test"
    meta = {"search_tpl": "/?s={kw}"}
    orig_searchable = R.searchable_sites
    orig_probation = R.probation_sites
    R.searchable_sites = lambda: {host_fast: meta, host_slow: dict(meta)}
    R.probation_sites = lambda *a, **k: {}
    src = RegistrySource()

    def fake_search_one(host, meta_, kw, **k):
        if host == host_slow:
            time.sleep(6.0)   # 远超 SEARCH_BUDGET
        return []

    src._search_one = fake_search_one
    try:
        t0 = time.time()
        src.search("三体")
        took = time.time() - t0
        s = R.known_site(host_slow)
        got = R.search_bad_count(s)
        print(f"    （search() 用了 {took:.1f}s，慢站 search_bad={got}）")
        # 只断言"记了一笔"与"被点名的才是它"，不断言耗时阈值（会随机器负载漂）。
        return got == 1 and R.search_bad_count(R.known_site(host_fast)) == 0
    finally:
        R.searchable_sites = orig_searchable
        R.probation_sites = orig_probation


def _structural_gates() -> None:
    src = (ROOT / "app" / "sources" / "registry_source.py").read_text(encoding="utf-8")
    hits = [m.start() for m in re.finditer(r"registry\.note_search_bad\(", src)]
    check("记账点正好两处（异常 + 超预算）", len(hits) == 2, f"找到 {len(hits)} 处")
    # 两处按**用途**定位，不按行号顺序：`search()` 整段写在 `_search_one` 之前。
    i_fetch = src.find('why=f"抓取失败(')
    i_budget = src.find('why=f"预算内没答完(')
    check("两处各有各的原因字样（复盘能分辨是哪一类）",
          i_fetch > 0 and i_budget > 0, f"fetch={i_fetch} budget={i_budget}")
    if i_fetch > 0:
        # 认**调用点**而不是注释里那句同样的中文（注释在上面也出现过一次）。
        i_cooldown = src.find('logger.info("自有来源 %s 本轮被本地限流冷却挡住')
        check("『我们自己没发请求』那条路在记账之前 return（不记站的账）",
              0 <= i_cooldown < i_fetch, f"cooldown={i_cooldown} fetch={i_fetch}")
    if i_budget > 0:
        check("超预算那次记账排在『没答完的是』日志之后（先点名再处置）",
              src.find("没答完的是") < i_budget)

    # 「停用」的判据只许写一份：别处再写 `search_bad >= N` 就会出现两套口径。
    bad = []
    for p in (ROOT / "app").rglob("*.py"):
        if p.name == "registry.py":
            continue
        t = p.read_text(encoding="utf-8")
        if re.search(r"search_bad\s*[>=]", t) or re.search(r"search_bad\"\)\s*>=", t):
            bad.append(p.name)
    check("阈值比较只写在 registry.search_parked 一处", not bad, str(bad))


if __name__ == "__main__":
    sys.exit(main())
