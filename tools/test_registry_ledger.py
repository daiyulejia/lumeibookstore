# -*- coding: utf-8 -*-
"""「自有来源内部到底问了几个站」—— 这本账的判据（2026-12-09）。

为什么值得单独立一个测试
------------------------
自有来源（`RegistrySource`）背后是**一整池站**（今天 8 个可搜源），
而上层的 `search.done` 只把它记成**一行** `答=5/7`。于是两件完全不同的事
在账本上同形：

    · 8 个站问了 7 个，5 个答了「没这本书」；
    · 8 个站里 4 个被**我们自己的**限流冷却挡住（一个请求都没发），
      实际只问了 4 个。

后者是 12-08 的常态：`被本地限流冷却挡住` 98 次、`回了限速页` 96 次，
而**没有任何一行**说「这一轮问了几个、答了几个」。原来那两行
（`拿关键词去 N 个站里搜` / `自有来源命中 N 条`）走的是 `self.log()` ——
那是**前端进度通道**（NDJSON），app.log 里 `grep 拿关键词去` 在
12-07 / 12-08 / 12-09 三天 150+ 次搜索里 **0 行**。复盘读的是 app.log。

本套盯五件事：
  1. 每一轮自有来源搜索都留**一行** `自有来源账`，且带**关键词**
     （不带关键词的账归不了属 —— 12-07 的教训）；
  2. 四种结局各占一格，不许合并：`自限=`（我们没发请求）/
     `限速=`（打太快，站回了提示页）/ `挂=`（抓取真失败）/ `答=`；
  3. **一个站都没问成的时候不许记成「答了」** —— 抛 `LocalCooldown`，
     由上层落进 `自限=`（11-16 的分类，`is_local_cooldown()` 认）；
  4. 反向：只要有**任何一个**站真的问了（哪怕回了空），就不许抛；
  5. 停用（`search_bad` 攒满）的站要报数：库里有 8 个 ≠ 这一轮问 8 个。

用法：python tools/test_registry_ledger.py
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 与其它 registry 测试同样的护栏：导入期就把库指到临时目录。
_TMPDIR = Path(tempfile.mkdtemp(prefix="novel-regledger-test-"))
os.environ["NOVEL_REGISTRY"] = str(_TMPDIR / "registry.json")

from app import registry as R                           # noqa: E402
from app.errors import LocalCooldown, is_local_cooldown  # noqa: E402
from app.sources import registry_source as RS            # noqa: E402

OK = 0
BAD = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global OK, BAD
    if cond:
        OK += 1
        print(f"  ✓ {name}")
    else:
        BAD += 1
        print(f"  ✗ {name}  {extra}")


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
RESULT_PAGE = """<!doctype html><html><head><title>搜索_喵</title></head><body>
<div class="nav"><a href="/">首页</a><a href="/login.html">登录</a></div>
<ul class="result">
<li><h3><a href="/html/489/489427/">喵星纪事</a></h3><p>作者：<a href="/a/1/">甲</a></p></li>
</ul></body></html>"""

EMPTY_PAGE = """<!doctype html><html><head><title>搜索_喵</title></head><body>
<div class="nav"><a href="/">首页</a><a href="/login.html">登录</a></div>
<p>没有找到与「喵」相关的内容。</p></body></html>"""

BUSY_PAGE = """<html><body><script>alert("搜索间隔: 30 秒");</script></body></html>"""


def seed(host: str, *, bad: int = 0) -> dict:
    """造一个「健康 + 有可搜模板」的站（可选：已攒 N 票停用）。"""
    R.note_site(host, ok=True, name=host)
    R.note_search_tpl(host, "/?s={kw}")
    R.note_site(host, ok=True)
    if bad:
        with R._lock:
            db = R._load()
            cur = db["sites"][host]
            cur["search_bad"] = int(bad)
            cur["search_bad_at"] = R._now() - 3600
            # 顺手把试用名额占掉：本套只测「账」，不测试用通道
            cur["probation_at"] = R._now()
            R._dirty = True
        R.flush()
    return R.known_site(host)


class Captured:
    """抓 `novel.registry_source` 的 INFO 行（复盘 grep 的就是这一本）。"""

    def __init__(self) -> None:
        self.rows: list[str] = []
        self._h = logging.Handler()
        self._h.emit = lambda rec: self.rows.append(rec.getMessage())

    def __enter__(self):
        lg = logging.getLogger("novel.registry_source")
        self._old = lg.level
        lg.setLevel(logging.INFO)
        lg.addHandler(self._h)
        return self

    def __exit__(self, *a):
        lg = logging.getLogger("novel.registry_source")
        lg.removeHandler(self._h)
        lg.setLevel(self._old)
        return False

    def ledger(self) -> str:
        for row in self.rows:
            if row.startswith("自有来源账"):
                return row
        return ""


def run_search(keyword: str, mapping: dict, hosts: list[str]):
    """把 `fetch_text` 换成按 host 决定结局的桩，返回 (结果, 异常, 账本行)。

    `mapping[host]` 取：
        "ok"      → 一页有书的搜索结果
        "empty"   → 一页「没有找到」
        "busy"    → 一页「搜索间隔: 30 秒」
        "cool"    → 抛 LocalCooldown（`fetch_text` 一个请求都没发）
        "down"    → 抛 403（抓取真失败）
    """
    meta = {"search_tpl": "/?s={kw}"}
    orig_searchable = R.searchable_sites
    orig_probation = R.probation_sites
    orig_fetch = RS.fetch_text
    R.searchable_sites = lambda: {h: dict(meta) for h in hosts}
    R.probation_sites = lambda *a, **k: {}

    def fake_fetch(url, *a, **k):
        host = [h for h in hosts if h in url]
        kind = mapping.get(host[0] if host else "", "empty")
        if kind == "cool":
            raise LocalCooldown("该站点刚被限流，冷却中（还剩 61s）")
        if kind == "down":
            raise RuntimeError("HTTP 403")
        page = {"ok": RESULT_PAGE, "empty": EMPTY_PAGE,
                "busy": BUSY_PAGE}.get(kind, EMPTY_PAGE)
        return page, url

    RS.fetch_text = fake_fetch
    try:
        with Captured() as cap:
            err = None
            try:
                RS.RegistrySource().search(keyword)
            except Exception as e:  # noqa: BLE001
                err = e
            return err, cap.ledger(), cap.rows
    finally:
        R.searchable_sites = orig_searchable
        R.probation_sites = orig_probation
        RS.fetch_text = orig_fetch


# ---------------------------------------------------------------------------
# §1 账本行本身
# ---------------------------------------------------------------------------
def g1_line() -> None:
    print("\n── 1. 每一轮都留一行 `自有来源账`，且带关键词 ──")
    seed("a-led.test")
    seed("b-led.test")
    err, line, _ = run_search("喵", {"a-led.test": "ok", "b-led.test": "empty"},
                              ["a-led.test", "b-led.test"])
    check("不抛异常（两个站都真的问了）", err is None, repr(err))
    check("留了一行账", bool(line), "没有找到 `自有来源账` 行")
    check("账带关键词（否则多本书的账归不了属）", "关键词=喵" in line, line)
    check("问=2", "问=2 " in line, line)
    check("答=2（空结果也是答）", "答=2 " in line, line)
    check("有产=1（只有 a 站交回候选）", "有产=1 " in line, line)
    check("命中条数写进账", "命中=" in line, line)
    check("自限/限速/挂 三格都在（零也要有格子）",
          "自限=0" in line and "限速=0" in line and "挂=0" in line, line)


# ---------------------------------------------------------------------------
# §2 四种结局各占一格
# ---------------------------------------------------------------------------
def g2_buckets() -> None:
    print("\n── 2. 四种结局不许合并 ──")
    seed("ok-led.test")
    seed("cool-led.test")
    seed("busy-led.test")
    seed("down-led.test")
    err, line, _ = run_search(
        "活着",
        {"ok-led.test": "ok", "cool-led.test": "cool",
         "busy-led.test": "busy", "down-led.test": "down"},
        ["ok-led.test", "cool-led.test", "busy-led.test", "down-led.test"])
    check("不抛异常（有站真的问了）", err is None, repr(err))
    check("自己冷却记在「自限」并点名", "自限=1(cool-led.test)" in line, line)
    check("限速页记在「限速」并点名（不是自限）",
          "限速=1(busy-led.test)" in line, line)
    check("抓取失败记在「挂」并点名", "挂=1(down-led.test)" in line, line)
    check("三格互不串（各 1 个）", line.count("=1(") == 3, line)
    check("问=4（三个失败也占名额）", "问=4" in line, line)
    # ⚠ 上线冒烟时当场抓到过一行自相矛盾的账：`答=8 自限=2` ——
    #   被我们自己挡掉的站也"返回了"，于是被数进「答」。这一条钉住它：
    #   4 个站里 1 个被挡、1 个抓取失败 → 真问到并交卷的只有 2 个。
    check("答只数真的问到并交卷的（挡掉的不算，答=2）", "答=2 " in line, line)


# ---------------------------------------------------------------------------
# §3 「一个站都没问成」不许记成「答了」
# ---------------------------------------------------------------------------
def g3_all_blocked() -> None:
    print("\n── 3. 全被我们自己的冷却挡住 → 不是「答了」 ──")
    seed("c1-led.test")
    seed("c2-led.test")
    err, line, _ = run_search("围城", {"c1-led.test": "cool", "c2-led.test": "cool"},
                              ["c1-led.test", "c2-led.test"])
    check("抛了异常（不许静默 return []）", isinstance(err, LocalCooldown), repr(err))
    check("上层用 `is_local_cooldown()` 认得出（会落进 `自限=`）",
          is_local_cooldown(err))
    check("异常里点名了被挡的站",
          "c1-led.test" in str(err) and "c2-led.test" in str(err), str(err))
    check("**先记账再抛**（收手不许沉默）", "自限=2(" in line, line)


def g3b_one_alive() -> None:
    print("\n── 3b. 反向：只要有一个站真的问了，就不许抛 ──")
    seed("d1-led.test")
    seed("d2-led.test")
    err, line, _ = run_search("边城", {"d1-led.test": "cool", "d2-led.test": "busy"},
                              ["d1-led.test", "d2-led.test"])
    check("不抛（限速页＝真的问了，站回了话）", err is None, repr(err))
    check("账上仍如实写 1 个自限", "自限=1(d1-led.test)" in line, line)


# ---------------------------------------------------------------------------
# §4 停用站报数
# ---------------------------------------------------------------------------
def g4_parked() -> None:
    print("\n── 4. 库里有几个 ≠ 这一轮问几个 ──")
    seed("live-led.test")
    seed("park1-led.test", bad=R.SEARCH_BAD_MAX)
    seed("park2-led.test", bad=R.SEARCH_BAD_MAX)
    err, line, _ = run_search("受活", {"live-led.test": "ok"}, ["live-led.test"])
    check("不抛（还有能问的站）", err is None, repr(err))
    check("停用数写进账（停用=2）", "停用=2" in line, line)
    check("停用站不占「问」的名额", "问=1" in line, line)

    print("\n── 4b. 全部停用且没有试用名额 → 也不许记成「答了」 ──")
    R.searchable_sites_orig = R.searchable_sites
    orig = R.searchable_sites
    R.searchable_sites = lambda: {}
    try:
        with Captured() as cap:
            err2 = None
            try:
                RS.RegistrySource().search("一句顶一万句")
            except Exception as e:  # noqa: BLE001
                err2 = e
        line2 = cap.ledger()
    finally:
        R.searchable_sites = orig
    check("抛 LocalCooldown", isinstance(err2, LocalCooldown), repr(err2))
    check("账上问=0（不补 0 之外的假数）", "问=0" in line2, line2)
    check("账上写明「库里没有可搜站」", "库里没有可搜站" in line2, line2)


# ---------------------------------------------------------------------------
# §5 这条账为什么以前没抓到（结构闸门）
# ---------------------------------------------------------------------------
def g5_structure() -> None:
    print("\n── 5. 结构闸门：账必须写进 app.log，不是前端通道 ──")
    src = (ROOT / "app" / "sources" / "registry_source.py").read_text(encoding="utf-8")
    check("汇总行用的是 logger.info", 'logger.info("%s", tally.line(' in src)
    # 注：按**代码**认（`why=f"自有来源 {tally.asked}`），不按那句中文 ——
    # 中文字样在注释里也出现过一次（12-09 自己的坑：注释命中最前面）。
    check("汇总行排在 `raise LocalCooldown` 之前（先点名再处置）",
          0 < src.find('logger.info("%s", tally.line(')
          < src.find('why=f"自有来源 {tally.asked}'))
    check("三条结局都有记账点",
          src.count('tally.note("blocked"') == 1
          and src.count('tally.note("throttled"') == 1
          and src.count('tally.note("failed"') == 1)
    check("「答」只数真正交卷的（fut.result 成功）",
          "tally.completed += 1" in src)
    check("「答」扣掉被我们自己挡掉的站（否则一行里 `答=8 自限=2` 自相矛盾）",
          "self.completed - len(set(self.blocked))" in src)
    check("前端进度通道没有被删掉（那条路还有用户在看）",
          "拿关键词去" in src and "self.log(" in src)
    # 判据只许一份：`search_bad >= MAX` 之类不许在别处再手写一遍
    bad_sites = re.findall(r"search_parked\(", (ROOT / "app" / "registry.py").read_text(encoding="utf-8"))
    check("停用判据只由 search_parked() 一份给出（registry.py 里 4 处消费）",
          len(bad_sites) >= 3, f"{len(bad_sites)} 处")


def main() -> int:
    print("自有来源内部账本判据（2026-12-09）")
    try:
        g1_line()
        g2_buckets()
        g3_all_blocked()
        g3b_one_alive()
        g4_parked()
        g5_structure()
    finally:
        shutil.rmtree(_TMPDIR, ignore_errors=True)
    print(f"\n{'✅ 全部通过' if not BAD else '❌ 有失败'}（{OK} 通过 / {BAD} 失败）")
    return 1 if BAD else 0


if __name__ == "__main__":
    raise SystemExit(main())
