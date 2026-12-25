# -*- coding: utf-8 -*-
"""「整站只搜不可读」退池判据测试（2026-12-24）。

现场：塔读 `www.tadu.com` 是站内可搜源（有 `search_tpl`），搜《繁花》
回 6 章目录 `verify.ok`，正文抽样却回 `假1(www.tadu.com:目录能打开，
但正文抓不到)` → `候选=1 可读=0`。`is_searchable` 只看「有模板 + 健康」，
而它的成功计数被目录撑高 → 永远留在可搜池，每轮命中、占核实/抽样名额。
书账（`note_unreadable_book`）也记不到它：搜出来的书页从未进过
`registry["books"]`。

本套盯六件事：
  1. 连续 **3 本不同的书** 判假才退池，第 2 本还留着；
  2. 同一本书反复判假只算 1 本（不按请求数；**交错** A,B,A 也只算 2 本）；
  3. 退池后 `is_searchable` / `searchable_sites` / `stats` 三个消费方一起变；
  4. 中途抽到一本可读 → 连续计数清零；已退池的也能恢复；
  5. 7 天到期自动回池（不是永久拉黑），窗口外的旧账不续算；
  6. 引擎接线：`sample_ok is None`（无结论）与自己保护（`probe_cooled`）
     **都不记站账**；三个抽样落点都走同一个入口 `note_sample_outcome`。
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMPDIR = Path(tempfile.mkdtemp(prefix="novel-cgate-test-"))
os.environ["NOVEL_REGISTRY"] = str(_TMPDIR / "registry.json")

from app import registry as R  # noqa: E402
from app import engine as E  # noqa: E402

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


_CLOCK = {"t": 1_800_000_000}
R._now = lambda: _CLOCK["t"]


def advance(sec: int) -> None:
    _CLOCK["t"] += sec


EVENTS: list[tuple[str, dict]] = []
_real_log_event = R.log_event


def _rec_log_event(logger, name, **fields):
    EVENTS.append((name, dict(fields)))
    return _real_log_event(logger, name, **fields)


R.log_event = _rec_log_event


def events_of(name: str) -> list[dict]:
    return [f for n, f in EVENTS if n == name]


def seed(host: str) -> dict:
    R.note_site(host, ok=True, name=host)
    R.note_search_tpl(host, "/?s={kw}")
    R.note_site(host, ok=True)
    R.flush()
    R._cache = None
    return R.known_site(host)


def book(host: str, n: int) -> str:
    return f"https://{host}/book/{n}/"


def main() -> int:
    print(f"\n临时库：{R._DB}")
    E.cooldown_left = lambda url: 0.0
    try:
        # ---------------------------------------------------------------
        print("\n—— 1. 前提 + 3 本不同书才退池 ——")
        seed("gate-a.com")
        s = R.known_site("gate-a.com")
        check("前提：可搜", R.is_searchable(s))
        check("前提：未退池", not R.site_content_gated(s))
        check("前提：连续本数 0", R.unread_streak(s) == 0)
        base_n = R.stats()["sites_searchable"]

        n1 = R.note_sample_unreadable("gate-a.com", book("gate-a.com", 1), why="正文抓不到")
        s = R.known_site("gate-a.com")
        check("第 1 本：记 1、仍可搜", n1 == 1 and R.is_searchable(s) and not R.site_content_gated(s), str(n1))

        n_dup = R.note_sample_unreadable("gate-a.com", book("gate-a.com", 1), why="正文抓不到")
        s = R.known_site("gate-a.com")
        check("同一本书再判假：只算 1 本", n_dup == 1 and R.unread_streak(s) == 1, str(n_dup))

        n2 = R.note_sample_unreadable("gate-a.com", book("gate-a.com", 2), why="正文抓不到")
        s = R.known_site("gate-a.com")
        check("第 2 本：还没退池", n2 == 2 and R.is_searchable(s) and not R.site_content_gated(s), str(n2))
        check("退池前没有 content_gated 事件", len(events_of("site.gated")) == 0)

        n3 = R.note_sample_unreadable("gate-a.com", book("gate-a.com", 3), why="目录能打开，但正文抓不到")
        s = R.known_site("gate-a.com")
        check("第 3 本：退池", n3 == 3 and R.site_content_gated(s), str(n3))
        check("退池后 is_searchable False", not R.is_searchable(s))
        check("退池后 searchable_sites 不含它", "gate-a.com" not in R.searchable_sites())
        check("stats.sites_searchable 少 1", R.stats()["sites_searchable"] == base_n - 1,
              f"{base_n}→{R.stats()['sites_searchable']}")
        check("stats.sites_content_gated ≥1", R.stats()["sites_content_gated"] >= 1)
        ev = events_of("site.gated")
        check("只打一条退池事件且点名域名/原因", len(ev) == 1 and ev[0].get("域") == "gate-a.com"
              and "正文抓不到" in str(ev[0].get("原因")), str(ev[:1]))

        R.note_sample_unreadable("gate-a.com", book("gate-a.com", 4), why="正文抓不到")
        check("已退池再判假不重复打退池事件", len(events_of("site.gated")) == 1)

        # ---------------------------------------------------------------
        print("\n—— 1b. 去重按窗口内**全部** URL：A,B,A 只算 2 本 ——")
        # 昨天只记得「最后一本」：A 判假 → B 判假 → 又搜到 A，与最后一本 B
        # 不等就被当成第 3 本不同书 → 只有两本书的站提前退池 7 天。
        seed("gate-mix.com")
        ma, mb, mc = (book("gate-mix.com", i) for i in (1, 2, 3))
        R.note_sample_unreadable("gate-mix.com", ma, why="正文抓不到")
        R.note_sample_unreadable("gate-mix.com", mb, why="正文抓不到")
        n = R.note_sample_unreadable("gate-mix.com", ma, why="正文抓不到")
        s = R.known_site("gate-mix.com")
        check("A,B,A：仍算 2 本、未退池", n == 2 and R.unread_streak(s) == 2
              and R.is_searchable(s) and not R.site_content_gated(s), f"n={n} streak={R.unread_streak(s)}")
        n = R.note_sample_unreadable("gate-mix.com", mc, why="正文抓不到")
        check("再补第 3 本不同书才退池",
              n == 3 and R.site_content_gated(R.known_site("gate-mix.com")), str(n))

        # 窗口外判过假的 URL 不占名额：A（8 天前）+ B（4 天前）后，再来一本
        # 新的 C = B + C 共 2 本（过期 A 不续算），不是 3 本、也不该退池。
        seed("gate-win.com")
        wa, wb, wc, wd = (book("gate-win.com", i) for i in (1, 2, 3, 4))
        R.note_sample_unreadable("gate-win.com", wa, why="正文抓不到")
        advance(4 * 86400)
        R.note_sample_unreadable("gate-win.com", wb, why="正文抓不到")
        advance(4 * 86400)
        n = R.note_sample_unreadable("gate-win.com", wc, why="正文抓不到")
        s = R.known_site("gate-win.com")
        check("窗口外旧 A 不占名额：B+C 只算 2 本、不误退池",
              n == 2 and R.is_searchable(s) and not R.site_content_gated(s), str(n))
        n = R.note_sample_unreadable("gate-win.com", wd, why="正文抓不到")
        check("窗口内再满 3 本不同书 → 退池",
              n == 3 and R.site_content_gated(R.known_site("gate-win.com")), str(n))

        # 旧库只有单值 unread_url/unread_at/unread_streak（没有 unread_urls）：
        # 读进来当已见的第 1 本，补新书 = 2 本；同一旧书再判假仍 = 2。
        seed("gate-old.com")
        oa, ob = book("gate-old.com", 1), book("gate-old.com", 2)
        cur_old = R._load()["sites"]["gate-old.com"]
        cur_old.update({"unread_streak": 1, "unread_at": R._now(),
                        "unread_url": oa, "unread_urls": None})
        n_new = R.note_sample_unreadable("gate-old.com", ob, why="正文抓不到")
        n_same = R.note_sample_unreadable("gate-old.com", oa, why="正文抓不到")
        check("旧单值账迁移：旧书仍算已见、补新书 = 2 本、旧书不再涨",
              n_new == 2 and n_same == 2
              and R.unread_streak(R.known_site("gate-old.com")) == 2, f"{n_new},{n_same}")

        # ---------------------------------------------------------------
        print("\n—— 2. 抽到可读 → 计数清零 ——")
        seed("gate-b.com")
        R.note_sample_unreadable("gate-b.com", book("gate-b.com", 1))
        R.note_sample_unreadable("gate-b.com", book("gate-b.com", 2))
        check("前提：2 本", R.unread_streak(R.known_site("gate-b.com")) == 2)
        R.note_sample_readable("gate-b.com")
        s = R.known_site("gate-b.com")
        check("可读后计数归零", R.unread_streak(s) == 0 and not R.site_content_gated(s))
        R.note_sample_unreadable("gate-b.com", book("gate-b.com", 3))
        s = R.known_site("gate-b.com")
        check("清零后重新从 1 数（第 3 本不触发退池）", R.unread_streak(s) == 1 and R.is_searchable(s),
              str(R.unread_streak(s)))
        check("未退池的站不产生 resumed 事件", len(events_of("site.ungated")) == 0)

        # ---------------------------------------------------------------
        print("\n—— 3. 已退池的站抽到可读 → 当场恢复 ——")
        for i in range(1, 4):
            R.note_sample_unreadable("gate-b.com", book("gate-b.com", 10 + i))
        s = R.known_site("gate-b.com")
        check("前提：gate-b 已退池", R.site_content_gated(s) and not R.is_searchable(s))
        R.note_sample_readable("gate-b.com")
        s = R.known_site("gate-b.com")
        check("可读后恢复可搜", R.is_searchable(s) and not R.site_content_gated(s))
        rv = events_of("site.ungated")
        check("恢复打一条 resumed 事件并点名", len(rv) == 1 and rv[0].get("域") == "gate-b.com", str(rv))

        # ---------------------------------------------------------------
        print("\n—— 4. 7 天到期自动回池（不是永久拉黑）——")
        seed("gate-c.com")
        for i in range(1, 4):
            R.note_sample_unreadable("gate-c.com", book("gate-c.com", i))
        s = R.known_site("gate-c.com")
        check("前提：已退池", R.site_content_gated(s))
        advance(R.SITE_UNREAD_COOLDOWN - 1)
        check("冷却差 1 秒：仍退池", R.site_content_gated(R.known_site("gate-c.com")))
        advance(1)
        s = R.known_site("gate-c.com")
        check("满 7 天：自动回池", not R.site_content_gated(s) and R.is_searchable(s))
        gate_ev_before = len(events_of("site.gated"))
        for i in range(1, 4):
            R.note_sample_unreadable("gate-c.com", book("gate-c.com", 20 + i))
        check("回池后再连续 3 本 → 再次退池",
              R.site_content_gated(R.known_site("gate-c.com"))
              and len(events_of("site.gated")) == gate_ev_before + 1)

        # ---------------------------------------------------------------
        print("\n—— 5. 窗口外的旧账不续算 ——")
        seed("gate-d.com")
        R.note_sample_unreadable("gate-d.com", book("gate-d.com", 1))
        R.note_sample_unreadable("gate-d.com", book("gate-d.com", 2))
        advance(R.SITE_UNREAD_WINDOW + 1)
        check("窗口过期：读接口 unread_streak 自己回 0（不靠下一次判假）",
              R.unread_streak(R.known_site("gate-d.com")) == 0)
        n = R.note_sample_unreadable("gate-d.com", book("gate-d.com", 3))
        check("隔超 7 天后重新从 1 数", n == 1 and R.unread_streak(R.known_site("gate-d.com")) == 1, str(n))

        # ---------------------------------------------------------------
        print("\n—— 6. 引擎接线：只有「判假」才记站账 ——")
        seed("gate-w.com")
        E.cooldown_left = lambda url: 0.0

        def R_of(ok, cooled=False, note=""):
            return SimpleNamespace(url=book("gate-w.com", 1), sample_ok=ok,
                                   probe_cooled=cooled, sample_note=note,
                                   title="书", source="x", info="")

        E.note_sample_outcome(R_of(None))
        check("无结论（None）不记站账", R.unread_streak(R.known_site("gate-w.com")) == 0)
        E.note_sample_outcome(R_of(False, cooled=True))
        check("我们自己的探测冷却（probe_cooled）不记站账",
              R.unread_streak(R.known_site("gate-w.com")) == 0)
        E.cooldown_left = lambda url: 30.0
        E.note_sample_outcome(R_of(False))
        check("本地限流冷却中也跳过", R.unread_streak(R.known_site("gate-w.com")) == 0)
        E.cooldown_left = lambda url: 0.0
        E.note_sample_outcome(R_of(False, note="目录能打开，但正文抓不到"))
        check("库外书页判假也记站账（塔读那条路）",
              R.unread_streak(R.known_site("gate-w.com")) == 1)
        E.note_sample_outcome(R_of(True))
        check("抽到可读清零", R.unread_streak(R.known_site("gate-w.com")) == 0)

        # ---------------------------------------------------------------
        print("\n—— 7. 结构闸门：唯一判据只写一处 ——")
        reg_src = (ROOT / "app" / "registry.py").read_text(encoding="utf-8")
        i0 = reg_src.find("def is_searchable(site: dict) -> bool:")
        i1 = reg_src.find("def _tpl_can_search(", i0)
        body = reg_src[i0:i1] if 0 <= i0 < i1 else ""
        check("is_searchable 消费 site_content_gated", "and not site_content_gated(site)" in body)
        eng_src = (ROOT / "app" / "engine.py").read_text(encoding="utf-8")
        check("engine 里 note_unreadable_book 只剩定义 + 入口调用两处",
              len(re.findall(r"note_unreadable_book\(", eng_src)) == 2,
              str(len(re.findall(r"note_unreadable_book\(", eng_src))))
        check("note_sample_outcome 被 3 个抽样落点调用",
              len(re.findall(r"note_sample_outcome\(r\)", eng_src)) == 3,
              str(len(re.findall(r"note_sample_outcome\(r\)", eng_src))))
        check("note_sample_outcome 里调了站账与可读两函数",
              "note_sample_readable(host)" in eng_src and "note_sample_unreadable(host" in eng_src)
        main_src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
        check("/api/registry 暴露 content_gated 与 unread_streak",
              '"content_gated": registry.site_content_gated(s)' in main_src
              and '"unread_streak": registry.unread_streak(s)' in main_src)
    finally:
        pass

    print(f"\n结果：{ok_n} 通过，{fail_n} 失败")
    return 0 if fail_n == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
