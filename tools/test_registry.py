# -*- coding: utf-8 -*-
"""来源库（app/registry.py）的行为测试。

为什么值得单独立一个测试：来源库是**进程内缓存 + 退出时落盘**的，
而落盘那一步一旦写错，用户攒了几个月的站点会在一瞬间被清空 ——
这种 bug 平时看不出来，出事就是不可逆的数据丢失。

盯四件事：
  1. 落盘时不能把「别的进程写进去的数据」抹掉
  2. 删除要真的删掉（不能因为合并的并集语义又冒出来）
  3. 健康筛选认得准
  4. **测试自己不许碰生产库**（这条是被真事故逼出来的，见下）

关于第 4 条
-----------
这份测试最早是直接改 `cache/registry.json` 的：先备份、测完写回去。
看着没问题，实际上 `prune(only_dead=False)` 会把真库里的每个键**记进墓碑**
并立刻落盘 —— 备份只救回了文件，救不回已经写进去的墓碑语义；
叠加上「进程退出时 atexit 又 flush 一次」，
一次测试就能把攒好的来源库洗成只剩测试夹具。

所以现在：
  · 测试一开始就把 `registry._DB` 指到临时目录，**全程不碰生产库**
  · 生产库路径只读一次，用「它有没有被改动」当断言

用法：python tools/test_registry.py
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

# 双保险：直接在导入期就把库文件指到临时位置。
# （registry 支持 NOVEL_REGISTRY 环境变量，就是为这个场景加的）
_TMPDIR = Path(tempfile.mkdtemp(prefix="novel-registry-test-"))
os.environ["NOVEL_REGISTRY"] = str(_TMPDIR / "registry.json")

from app import registry as R  # noqa: E402

PROD_DB = ROOT / "cache" / "registry.json"
_prod_before: bytes | None = None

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


def disk() -> dict:
    return json.loads(R._DB.read_text(encoding="utf-8"))


def main() -> int:
    global _prod_before
    print(f"\n临时库：{R._DB}")

    try:
        print("\n—— 基础读写 ——")
        R.note_site("a.com", ok=True)
        R.note_book("http://a.com/1", title="甲", host="a.com", chapters=10)
        R.flush()
        d = disk()
        check("写入后能落盘", "a.com" in d["sites"] and "http://a.com/1" in d["books"])
        check("成功/失败计数记对了", d["sites"]["a.com"]["ok"] == 1
              and "fail" not in d["sites"]["a.com"], str(d["sites"]["a.com"]))

        print("\n—— 多进程：不能抹掉别人写的 ——")
        d["sites"]["b.com"] = {"host": "b.com", "ok": 7, "updated": int(time.time()) + 50}
        d["books"]["http://b.com/2"] = {"title": "乙", "host": "b.com",
                                        "chapters": 20, "last_check": int(time.time()) + 50}
        R._DB.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        R.note_site("a.com", ok=True)
        R._save(force=True)
        d2 = disk()
        check("别的进程写的站点保住了", "b.com" in d2["sites"])
        check("别的进程写的书保住了", "http://b.com/2" in d2["books"])
        check("自己写的那条还在", "a.com" in d2["sites"])
        check("同键取新的那份", int(d2["sites"]["b.com"]["ok"]) == 7)

        print("\n—— 删除语义 ——")
        R.forget_site("b.com")
        R.forget_book("http://b.com/2")
        R.flush()
        d3 = disk()
        check("删掉的站点没被并集捞回来", "b.com" not in d3["sites"])
        check("删掉的书没被并集捞回来", "http://b.com/2" not in d3["books"])

        print("\n—— 健康判定 ——")
        R.note_site("flaky.com", ok=True)
        check("成功过的站算健康", R.is_healthy(R.known_site("flaky.com")))
        for _ in range(3):
            R.note_site("dead.com", ok=False)
        check("连续失败 3 次的站算失效", not R.is_healthy(R.known_site("dead.com")))
        check("失效站被 healthy_sites 排除", "dead.com" not in R.healthy_sites())

        print("\n—— 搜索模板必须真能带关键词 ——")
        # 2026-10-21 线上实测：14 个「可搜源」里 6 个的模板是 `/search.html`
        # 这种**不带 `{kw}` 占位**的裸路径。`build_url()` 只做占位替换，
        # 没有占位 = 关键词根本没发给站点，打开的是搜索页/首页（本来就有一堆书），
        # 于是"链接数够多"判真、控制实验也判不了假 —— 全静默。
        R.note_site("good.com", ok=True)
        check("带 {kw} 的模板照常收下",
              R.note_search_tpl("good.com", "/?s={kw}") is True)
        R.note_site("bare.com", ok=True)
        check("★ 裸路径模板被拒收（写不进去）",
              R.note_search_tpl("bare.com", "/search.html") is False)
        check("★ 拒收之后库里没有模板",
              not (R.known_site("bare.com").get("search_tpl") or ""))
        R.note_site("post.com", ok=True)
        check("POST + body 里带 {kw} 照常收下",
              R.note_search_tpl("post.com", "/search.php", method="post",
                                body={"s": "{kw}"}) is True)

        check("★ is_searchable 否掉无占位的模板",
              not R.is_searchable({"search_tpl": "/search.html", "ok": 50}))
        check("is_searchable 认可带 {kw} 的模板",
              R.is_searchable({"search_tpl": "/?s={kw}", "ok": 50}))
        check("★ 库里的假模板进不了可搜清单",
              "bare.com" not in R.searchable_sites())

        # 自愈：库里的旧假模板要被清掉，且**站不许丢**（回到重学队列）
        R.note_site("legacy.com", ok=True)
        R.flush()
        d = disk()
        d["sites"]["legacy.com"].update({"search_tpl": "/search.html",
                                         "search_enc": "utf-8",
                                         "search_ver": 9,
                                         "search_fail": 3,
                                         "search_fail_ver": R.LEARN_VER,
                                         # 故意比"现在"更新：模拟另一个进程刚写过。
                                         # 清理若只写 `_now()`，合并时会被这份赢回去。
                                         "updated": int(time.time()) + 60})
        R._DB.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        R._cache = None                       # 让下一次读库重跑自愈
        s = R.known_site("legacy.com")
        check("★ 自愈把带不了关键词的模板清掉了",
              not (s.get("search_tpl") or ""), repr(s.get("search_tpl")))
        check("★ 站没被丢掉（只是回到重学队列）", bool(s))
        check("★ 失败账清零（否则旧账挡住重学）",
              int(s.get("search_fail") or 0) == 0
              and int(s.get("search_fail_ver") or 0) == 0,
              f"fail={s.get('search_fail')} ver={s.get('search_fail_ver')}")
        R.flush()
        d2 = disk()
        check("★ 清理结果真落了盘（updated 要盖过盘上那份）",
              (d2["sites"]["legacy.com"].get("search_tpl") or "") == "",
              repr(d2["sites"]["legacy.com"].get("search_tpl")))
        R.forget_site("legacy.com")

        r = R.prune(only_dead=True)
        check("清失效只清失效的", r["sites_removed"] == 1 and "flaky.com" in R.sites(),
              str(r))

        print("\n—— 查书 ——")
        R.note_book("http://x.com/book/1", title="药鼎仙途", author="寒香寂寞",
                    host="x.com", chapters=4000)
        R.note_book("http://x.com/book/2", title="药鼎仙途外传", host="x.com", chapters=50)
        R.note_book("http://x.com/book/3", title="完全无关", host="x.com", chapters=5)
        hits = [b["title"] for b in R.find_books("药鼎仙途")]
        check("精确命中排最前", hits and hits[0] == "药鼎仙途", str(hits))
        check("包含关键词的也能找到", "药鼎仙途外传" in hits, str(hits))
        check("无关的不返回", "完全无关" not in hits, str(hits))
        check("带《》也认", bool(R.find_books("《药鼎仙途》")))
        check("不存在的书返回空", R.find_books("压根没有这本书") == [])

        # -----------------------------------------------------------------
        print("\n—— 「目录可能不全」的备注（三态语义）——")
        # 为什么盯这件事：来源库面板会把这句和「12 章」并排显示。
        # 单看一个「12 章」和「这本书就是 12 章」长得一模一样，
        # 而实测那本《我们猫猫不能听这些》全书 119 章、第一页只有 12 章 ——
        # 用户按数字判断要不要下，下完才发现是零头。
        U = "http://y.com/book/1"
        warn = "这份目录可能不完整，只含部分章节"
        R.note_book(U, title="大部头", host="y.com", chapters=12, note=warn)
        check("写了 note 就能读到", R.known_book(U).get("note") == warn,
              str(R.known_book(U)))
        # ① 缺省（None）= 「这次没看目录」→ 不能擦掉别人的结论
        R.note_book(U, host="y.com", ok=True)
        check("不传 note 的调用不会擦掉已有警告",
              R.known_book(U).get("note") == warn, str(R.known_book(U)))
        # ② 落盘 + 合并之后警告还在（`_merge` 会拿盘上那份补键）
        R.flush()
        check("警告能落盘", (disk()["books"].get(U) or {}).get("note") == warn)
        R._cache = None                   # 丢掉内存缓存 → 下次访问从盘上重读
        check("从盘上重读后警告还在",
              R.known_book(U).get("note") == warn, str(R.known_book(U)))
        # ③ 传空串 = 「这次查过，目录是完整的」→ 警告必须消失，**且撤得掉**
        R.note_book(U, host="y.com", chapters=119, note="")
        check("目录变全后警告立刻消失（传空串清掉）", not R.known_book(U).get("note"),
              str(R.known_book(U)))
        check("章节数同时更新成新的", R.known_book(U).get("chapters") == 119,
              str(R.known_book(U).get("chapters")))
        R.flush()
        # ⚠ 这一条才是关键：落盘走 `_merge()`，同一键是「先取盘上那份、
        #   再用内存那份逐键覆盖」，**内存那份没有这个键时不会覆盖**。
        #   所以清警告如果写成 `pop("note")`，合并时它就从盘上**复活**了 ——
        #   界面上表现为"警告永远撤不掉"（连目录真修好了也撤不掉）。
        check("清掉的警告在落盘/合并后不会复活",
              not (disk()["books"].get(U) or {}).get("note"),
              str((disk()["books"].get(U) or {}).get("note")))
        # ④ 失败记账（压根没看目录）不许凭空造出警告
        R.note_book("http://y.com/book/2", host="y.com", ok=False)
        check("失败记账不会凭空写 note",
              not R.known_book("http://y.com/book/2").get("note"))
        # ⑤ 没传过 note 的书，字段是空的（不能默认成"不全"）
        check("没结论的书没有 note", not R.known_book("http://x.com/book/1").get("note"))

        # -----------------------------------------------------------------
        print("\n—— 接线：发现流程必须真的把「目录结论」交给来源库 ——")
        # 上面验的是 `note_book` **自己**对不对。可它再正确也没用：
        # 只要**调用方**忘了传 `note`，界面上照样永远看不到警告 ——
        # 而且同样是静默的（不会报错，只会少一句话）。
        # 这里做源码级接线检查（同 tools/test_ranks.py 的前端接线检查），
        # 配套 `tools/mutate.py` 的 discovery 突变：把参数删掉必须报红。
        disc_path = ROOT / "app" / "discovery.py"
        disc = disc_path.read_text(encoding="utf-8")
        # 发现（_verify_candidate）与体检（_check_book）**两处都要交**：
        # 只交一处的话，另一条路径下的书永远挂着过期的警告（或永远没有）。
        wires = re.findall(r'note\s*=\s*str\(\s*data\.get\(\s*"chapter_note"\s*\)[^\n]*',
                           disc)
        check("发现 / 体检两处都交出了目录结论", len(wires) == 2,
              f"找到 {len(wires)} 处：{[w[:40] for w in wires]}")
        # 结论还得**挂到返回结果上**才传得到接口和界面（r.chapter_note）。
        # 断言必须钉住「`data["chapter_note"]` 挂到 `r` 上」这一整块；
        # 宽成 `r.chapter_note = str(` 会被 `from_registry` 里的
        # `r.chapter_note = str(b["note"])` 喂成恒真 —— 突变删掉赋值仍绿（12-19 实测）。
        check("目录结论会挂到返回结果上（界面才拿得到）",
              bool(re.search(r'if data\.get\("chapter_note"\):\s*\n\s*r\.chapter_note\s*=\s*str\(data\["chapter_note"\]\)', disc)))

        # -----------------------------------------------------------------
        print("\n—— 「可搜源」全项目只有一个判据 ——")
        # 线上实测踩到的口径漂移：`stats()["sites_searchable"]` 数的是
        # 「健康 **且** 学过模板」（=3），而 `/api/registry` 每项给界面的旗标
        # 只看「有没有模板」（=6）—— 多出来那三个**已经判为不健康**。
        # 同一句话出现两个数字，用户不知道信哪个；更糟的是坏站被算成资产。
        # 判据只能有一个函数（is_searchable），两份写成断言钉住。
        tpl = "https://{h}/search.php?q={kw}"
        R.note_site("good.com", ok=True, name="好站",
                    search_tpl=tpl.format(h="good.com", kw="{kw}"))
        # 学过模板、但被判为影视站（不健康）—— 这是差值的来源
        R.note_site("bad.com", ok=False, name="坏站", video_blocked=True,
                    search_tpl=tpl.format(h="bad.com", kw="{kw}"))
        # 健康、但压根没学过模板 —— 不该算进可搜源
        R.note_site("plain.com", ok=True, name="普通站")
        R.flush()
        check("健康 + 有模板 → 可搜", R.is_searchable(R.sites()["good.com"]))
        check("不健康 + 有模板 → **不算**可搜（坏站不能算资产）",
              not R.is_searchable(R.sites()["bad.com"]))
        check("但它照样能被识别出『模板还在』（诊断用）",
              R.has_search_tpl(R.sites()["bad.com"]))
        check("健康 + 没模板 → 不算可搜", not R.is_searchable(R.sites()["plain.com"]))

        # —— 第三个消费方：**搜索扇出**（RegistrySource 拿关键词直接问这些站）。
        #    searchable_sites() 以前把「健康 且 有模板」又写了一遍 ——
        #    三处各写一份的结局就是漂（界面 6 个、实际只搜 3 个）。
        ss = R.searchable_sites()
        check("搜索扇出收下健康 + 有模板的站", "good.com" in ss, str(sorted(ss)))
        check("搜索扇出**不收**被判死的站（哪怕学过模板）",
              "bad.com" not in ss)
        check("搜索扇出不收没学过模板的站", "plain.com" not in ss)

        # 关键一条：接口返回的两个口径必须**是同一个数**。
        from fastapi.testclient import TestClient  # noqa: E402
        from app import main as M                  # noqa: E402
        api = TestClient(M.app)
        reg = api.get("/api/registry")
        check("GET /api/registry 200", reg.status_code == 200, str(reg.status_code))
        view = reg.json()
        n_list = sum(1 for s in view["sites"] if s["searchable"])
        check("总览的『可搜源』= 站点列表里标记可搜的条数",
              view["stats"]["sites_searchable"] == n_list,
              f"stats={view['stats']['sites_searchable']} vs 列表={n_list}")
        check("标了可搜的站一定健康",
              all(s["healthy"] for s in view["sites"] if s["searchable"]),
              str([s["host"] for s in view["sites"] if s["searchable"] and not s["healthy"]]))
        check("标了可搜的站一定有模板",
              all(s["has_search_tpl"] for s in view["sites"] if s["searchable"]))
        # 三个消费方必须是**同一个数**：总览统计、面板徽标、搜索扇出。
        # 漂移的真实后果：界面说「能搜 6 个」，实际每轮搜索只问 3 个。
        n_fan = len(R.searchable_sites())
        check("三个消费方同一个数（总览 / 徽标 / 搜索扇出）",
              view["stats"]["sites_searchable"] == n_list == n_fan,
              f"stats={view['stats']['sites_searchable']} 徽标={n_list} 扇出={n_fan}")

        # -----------------------------------------------------------------
        print("\n—— 接线：来源库面板要把「能搜」亮出来 ——")
        # 可搜源是这个库攒的**主要资产**（夜间自动学的就是它），
        # 但站点行原来只显示「目录模板已学 / 正文容器 / 成败次数」，
        # 从不说哪个站能搜 —— 用户看到的只是一串可用/失效，
        # 完全不知道搜索能力在长。徽标判据必须是接口的 `searchable`
        # （健康 + 有模板）：有模板但站已失效的不标，那是空头支票。
        # 静态检查（同上），配 mutate：删掉徽标必须报红。
        js = (ROOT / "app" / "static" / "js" / "sources.js").read_text(encoding="utf-8")
        check("站点行有「能搜」徽标（判据=接口的 searchable）",
              bool(re.search(r's\.searchable\s*\?\s*`<span class="tag ok"[^>]*>能搜</span>`\s*:\s*""',
                             js, re.S)),
              "徽标不在或判据不是 s.searchable")
        check("总览统计里能看到可搜源数（sites_searchable）",
              "num(st.sites_searchable)" in js,
              "statRow 没显示 sites_searchable")
        # 计数位必须过 num()（防注入纪律，见 sources.js 顶部的长注释；
        # statRow/tabsHTML 原来写 `${st.sites || 0}`，和自己定义的纪律不一致）。
        bad_num = re.findall(r"\$\{st\.\w+ \|\| 0\}", js)
        check(f"statRow/tabsHTML 的计数都走 num()（残留：{bad_num}）", not bad_num)
        # 书行的「⚠ 可能不全」也是这面板的一部分（上一轮加的）：章节数必须
        # 和目录结论一起出现 —— 「12 章」和「这本书就是 12 章」长得一模一样。
        check("书行的章节标签带「⚠ 可能不全」（判据=b.note）",
              bool(re.search(r"b\.note \? \" ⚠ 可能不全\"", js)),
              "⚠ 文案不在，或判据不是 b.note")

        # -----------------------------------------------------------------
        print("\n—— 学站清单：只挑「值得学」的站 ——")
        # 为什么这道筛子值得测：线上实测（2026-10-18）拿"所有没学过搜索模板
        # 的站"当目标跑批量学习，12 个目标里混进了 `www.kugou.com`（音乐）、
        # `wulin2.games.wanmei.com`（游戏）、`mzh.moegirl.org.cn`（萌娘百科）、
        # `www.chagushici.com`（诗词）。每个站都要花「抓首页 + 最多 6 次爆破」，
        # **真正的小说站反而排不上队**；而且非小说站学会了搜索也永远不会
        # 出现在搜书结果里 —— 纯烧预算。
        # `learn_candidates()` 就是那道筛子：健康 ∧ 不是非小说/影视站 ∧ 没学会
        # ∧ 没放弃，且**能拿目录的排前面**（它证明过"这个站能给整本书"）。
        for h in ("learn-toc.com", "learn-plain.com", "learn-dead.com",
                  "learn-junk.com", "learn-giveup.com"):
            R.note_site(h, ok=True)
        R.note_site("learn-toc.com", ok=True, toc_tpl="/mulu/")
        for _ in range(3):
            R.note_site("learn-dead.com", ok=False)     # 判死
        R.note_site("learn-junk.com", ok=True, name="菜鸟教程")  # 非小说站
        for _ in range(3):
            R.note_search_fail("learn-giveup.com")      # 当前版本下放弃过

        cand = R.learn_candidates()
        check("能拿目录的健康站入选", "learn-toc.com" in cand, str(cand))
        check("普通健康站也入选", "learn-plain.com" in cand, str(cand))
        check("判死的站不入选（活着才有意义）", "learn-dead.com" not in cand, str(cand))
        check("非小说站不入选（学了也用不上）", "learn-junk.com" not in cand, str(cand))
        check("放弃过的站不入选（不自作多情）", "learn-giveup.com" not in cand, str(cand))
        check("能拿目录的排在普通站前面（先学最可能成的）",
              ("learn-toc.com" in cand and "learn-plain.com" in cand
               and cand.index("learn-toc.com") < cand.index("learn-plain.com")),
              str(cand))
        R.note_search_tpl("learn-plain.com", "/search?q={kw}")
        check("已经会搜了的站不再入选", "learn-plain.com" not in R.learn_candidates(),
              str(R.learn_candidates()))

        # -----------------------------------------------------------------
        print("\n—— 学站失败计数：必须带学习器版本号，否则改好学习器也救不回来 ——")
        # 线上实测（2026-10-21）：92 个站没有搜索模板，其中 **89 个 search_fail
        # 已经顶到 3**（永久放弃）。而查下来那批失败正是学习器自己的缺陷：
        #   ① 验证一律按 https，老小说站大量只有 http
        #   ② 爆破预算 6 条，高频的 `/?s=` 排在候选表第 17 位，永远轮不到
        # 修好学习器却不动历史计数，那 89 个站仍然被挡在门外 ——
        # 用户看到的可搜源数量**一个都不会变**，等于白修。
        R.note_site("learn-oldfail.com", ok=True,
                    search_fail=3)             # 旧版本记的 3 次失败（没有 ver）
        check("旧版本记的失败不再挡人（学习器升级后自动复活）",
              R.should_try_learn("learn-oldfail.com"),
              str(R.known_site("learn-oldfail.com")))
        check("学习器升级后这类站重新进入学站清单",
              "learn-oldfail.com" in R.learn_candidates())
        for _ in range(R.SEARCH_LEARN_MAX_TRIES - 1):
            R.note_search_fail("learn-oldfail.com")
        check("当前版本下失败没满额时还算候选",
              R.should_try_learn("learn-oldfail.com"))
        R.note_search_fail("learn-oldfail.com")
        check("当前版本下满额才真的放弃",
              not R.should_try_learn("learn-oldfail.com"),
              str(R.known_site("learn-oldfail.com")))

        # -----------------------------------------------------------------
        print("\n—— 假搜索模板：旧版学出来的必须挑出来复核，假的要能撤掉 ——")
        # 线上实测 21 个已学模板里 9 个是假的（站点不认参数、照常吐首页）。
        # 光把学习器改好清不掉它们 —— 它们带着 search_tpl 蹲在库里，
        # 每次搜索都白打一遍，还把"综合 N 站"撑大。
        R.note_site("tpl-fresh.com", ok=True)
        R.note_search_tpl("tpl-fresh.com", "/?q={kw}")
        # ⚠ 这条判据原来是反的（「当前版本学出来的模板不需要复核」）——
        #   那是把当时的实现当成了规格。实际代价我踩到了：学站阶段为了省请求
        #   只做单轮控制实验，而单轮会翻转（zxs8 限流吐静态页被判"真"），
        #   盖上当前版本的章之后一整个复核轮次都没查它。
        #   现场复发：手动学一轮又学出 www.xxsy.net / www.whxss.com（以前判过假的）。
        #   信任链应当是：**学过 = 候选，两轮复核判真才免检**。
        check("★ 刚学到的模板**必须**进复核队列（学过 ≠ 核实过）",
              "tpl-fresh.com" in R.reverify_candidates(),
              str(R.reverify_candidates()))
        check("★ 学到的模板不盖「已核实」章（search_ver 写 0）",
              int(R.known_site("tpl-fresh.com").get("search_ver") or 0) == 0,
              str(R.known_site("tpl-fresh.com").get("search_ver")))
        # 复核判真之后才盖章，然后才不再复核
        R.note_site("tpl-fresh.com", ok=True, search_ver=R.LEARN_VER)
        check("复核判真（盖章）之后才免检",
              "tpl-fresh.com" not in R.reverify_candidates(),
              str(R.reverify_candidates()))
        saved_ver = R.LEARN_VER
        try:
            R.LEARN_VER = saved_ver + 1      # 模拟"学习器又改好了"
            check("★ 学习器升版后，旧模板进入待复核清单",
                  "tpl-fresh.com" in R.reverify_candidates(),
                  str(R.reverify_candidates()))
        finally:
            R.LEARN_VER = saved_ver

        R.note_site("tpl-bad.com", ok=True)
        R.note_search_tpl("tpl-bad.com", "/x?q={kw}")
        check("撤之前它确实是「可搜源」",
              bool((R.known_site("tpl-bad.com").get("search_tpl") or "")))
        check("撤掉返回 True", R.clear_search_tpl("tpl-bad.com", why="复核：假搜索"))
        check("★ 撤掉之后不再是可搜源",
              not (R.known_site("tpl-bad.com").get("search_tpl") or ""))
        check("撤掉算一次学习失败（别立刻又去学一遍）",
              R.learn_tries(R.known_site("tpl-bad.com")) == 1,
              str(R.known_site("tpl-bad.com")))
        R.flush()
        check("★ 落盘的是空串而不是「键消失」（键消失会在合并时从盘上复活）",
              disk()["sites"]["tpl-bad.com"].get("search_tpl") == "",
              str(disk()["sites"]["tpl-bad.com"].get("search_tpl")))
        check("撤掉后它回到待学队列（还能再学一次真的）",
              "tpl-bad.com" in R.learn_candidates())
        check("本来就没模板的站，撤掉返回 False（不能凭空记一次失败）",
              R.clear_search_tpl("tpl-fresh.com") is True
              and R.clear_search_tpl("learn-toc.com") is False)

        # -----------------------------------------------------------------
        print("\n—— 学站探测词：必须是从页面标题收拾出来的真书名 ——")
        # 库里的 title 存的是**页面标题**：`药鼎仙途最新章节列表` /
        # `《神通者》-天蚕土豆-章节目录`。拿这种串去搜，一搜一个空，
        # 于是明明有搜索接口的站也被记成"学不会"。
        # 实测：29 个站演练用脏标题只学会 3 个。
        R.note_book("http://pt.com/1", title="药鼎仙途最新章节列表",
                    host="pt.com", ok=True)
        check("★ 页面标题被收拾成能搜的书名",
              R.probe_title("pt.com") == "药鼎仙途", repr(R.probe_title("pt.com")))
        check("「书名-作者-站点」只取书名",
              R.clean_book_title("《神通者》-天蚕土豆-章节目录") == "神通者",
              repr(R.clean_book_title("《神通者》-天蚕土豆-章节目录")))
        check("短书名不许被当成噪声丢掉（「活着」是合法书名）",
              R.clean_book_title("活着") == "活着", repr(R.clean_book_title("活着")))
        R.note_site("pt2.com", ok=True, name="落霞读书")
        R.note_book("http://pt2.com/1", title="落霞读书", host="pt2.com", ok=True)
        check("书名其实就是站名的记录不拿来当探测词",
              R.probe_title("pt2.com") == "", repr(R.probe_title("pt2.com")))

        # -----------------------------------------------------------------
        print("\n—— 学站清单：读过整本书的站排最前 ——")
        # 一批只跑得完十几个站，而线上有 92 个待学站 —— 排序就是筛选。
        # 70 个没有目录模板的站里混着企查查/酷狗音乐/豆包漫画/大英百科。
        R.note_site("kb-book.com", ok=True)                     # 只有书，没目录
        R.note_book("http://kb-book.com/1", title="三体",
                    host="kb-book.com", ok=True)
        R.note_site("kb-toc.com", ok=True, toc_tpl="/mulu/")    # 只有目录，没书
        cand2 = R.learn_candidates()
        check("★ 有书页证据（真读过整本书）的排在只有目录模板的前面",
              "kb-book.com" in cand2 and "kb-toc.com" in cand2
              and cand2.index("kb-book.com") < cand2.index("kb-toc.com"),
              str(cand2))

        # -----------------------------------------------------------------
        print("\n—— 学站预算：撞上限必须报 pending ——")
        # 线上实测事故：12 个目标 + 固定 14 秒预算 + 3 线程，
        # 接口只回 `learned=0 / failed=5`，另外 7 个既不算成功也不算失败，
        # **凭空消失**。调用方看着像"都学完了只是没学会"。
        # `as_completed(timeout=)` 超时会直接抛异常跳出循环，剩下没拿到结果
        # 的 future 一个都不会被计数 —— 所以必须自己算 `pending`。
        from app import discovery as D
        check("预算随批量大小增长（12 个站不能还是 14 秒）",
              D._learn_budget(12) > 14.0, f"{D._learn_budget(12)}")
        check("预算有上限（不能无限等）",
              D._learn_budget(1000) <= D._LEARN_BUDGET_MAX,
              f"{D._learn_budget(1000)}")
        check("空批量也有下限（不会算出 0 秒）",
              D._learn_budget(0) >= D._LEARN_BUDGET_MIN,
              f"{D._learn_budget(0)}")
        # 真跑一遍：把预算压到 0.01 秒、让每个站的探测都卡住不返回，
        # 应当**一个都没跑完**，且 `pending` 如实等于目标数。
        saved = (D._learn_budget, D.registry.should_try_learn, D.fetch_text,
                 D.sitelearn.learn_site)

        # 顺手抓日志：撞预算那条日志不能只报个数（见下面的断言）
        import logging as _log

        class _Cap(_log.Handler):
            def __init__(self):
                super().__init__()
                self.lines: list[str] = []

            def emit(self, rec):        # noqa: D102
                self.lines.append(rec.getMessage())

        _cap = _Cap()
        _lg = _log.getLogger("novel.discovery")
        _lg.addHandler(_cap)
        _lg.setLevel(_log.DEBUG)
        try:
            hosts = ["stall1.com", "stall2.com", "stall3.com"]
            D._learn_budget = lambda n: 0.01
            D.registry.should_try_learn = lambda h: True
            # ⚠ 首页必须给**非空** HTML —— 空 HTML 现在会走"首页打不开"快路径
            #   直接失败返回（不爆破），那样三个站都在预算内跑完了，
            #   这条判据就永远测不到 pending。要测的是"学到一半撞预算"。
            D.fetch_text = lambda *a, **k: ("<html>" + "x" * 800 + "</html>",
                                            "https://x.com/")
            # 爆破那一步也必须卡住 —— 不然它会真的去连 stall1.com 这种不存在的域名
            D.sitelearn.learn_site = lambda *a, **k: (time.sleep(0.6), {})[1]
            rep = D.learn_sites(hosts)
            check("撞预算时 pending 等于没跑完的站数",
                  rep.get("pending") == len(hosts), str(rep))
            check("learned + failed + pending 必须等于目标数（一个都不许凭空消失）",
                  rep["learned"] + rep["failed"] + rep.get("pending", -1) == len(hosts),
                  str(rep))
            # ⚠ 只报「还剩 3 个」等于没报：复盘时不知道是哪 3 个，
            #   也就分不清"这些站天生学不会（该放弃）"和"预算不够（该加预算）"——
            #   两者处置相反。这和 search.done 里「未回只给数字」是同一类病
            #   （见 2026-10-23 日报）。
            _txt = "\n".join(_cap.lines)
            check("★ 撞预算时点名没学完的站（不是只给个数）",
                  all(h in _txt for h in hosts),
                  _txt[-240:] or "（这条日志压根没打）")
        finally:
            _lg.removeHandler(_cap)
            (D._learn_budget, D.registry.should_try_learn, D.fetch_text,
             D.sitelearn.learn_site) = saved

        # -----------------------------------------------------------------
        print("\n—— 学站吞吐：单站成本必须与预算假设同量级 ——")
        # 线上实测（2026-10-21 03:20）：
        #     `站点学习超预算，先收手（还剩 23 个没学完）`，接口耗时 120011ms
        # 一整批 120 秒只学完 0~1 个站。根因是抓首页那一步**没走 fast_mode**，
        # 用全站默认 retries=3 + timeout=25s → 一个死站最坏 100 秒（https 再
        # 叠 http 兜底 200 秒），而预算按"每站 8 秒"算。差了一个数量级。
        # 后果：113 个站里 97 个永远学不到模板（可搜源只有 16 个）。
        #
        # 判据不能写"耗时小于 X 秒"（随站点快慢漂），要验**抓首页时实际用的
        # 线程局部参数** —— retries 必须 0、timeout 必须有界。
        from app import utils as _U
        _seen: list[tuple[int, float | None]] = []

        def _probe_fetch(url, *a, **k):
            _seen.append((_U.current_retries(), _U.current_timeout()))
            raise RuntimeError("打不通")     # 模拟死站：走最短路径

        saved2 = (D.registry.should_try_learn, D.fetch_text,
                  D.sitelearn.learn_site, D._learn_budget)
        try:
            D.registry.should_try_learn = lambda h: True
            D.fetch_text = _probe_fetch
            D.sitelearn.learn_site = lambda *a, **k: {}
            D._learn_budget = lambda n: 5.0
            D.learn_sites(["dead1.com", "dead2.com"])
        finally:
            (D.registry.should_try_learn, D.fetch_text,
             D.sitelearn.learn_site, D._learn_budget) = saved2

        check("学站时真的去抓了首页（否则下面等于没测）", len(_seen) >= 2,
              f"抓了 {len(_seen)} 次")
        check("★ 抓首页不重试（retries=0）—— 死站不该被重试 3 次耗掉 100 秒",
              all(r == 0 for r, _ in _seen), f"{_seen}")
        check("★ 抓首页超时受控（≤ _LEARN_FETCH_TIMEOUT，不是全站默认 25 秒）",
              all((t or 99) <= D._LEARN_FETCH_TIMEOUT + 0.01 for _, t in _seen),
              f"{_seen}（上限 {D._LEARN_FETCH_TIMEOUT}）")
        # 预算假设必须与最坏单站成本同量级，否则 pending 数（"还剩 N 个"）
        # 就是假的：预算说能跑 15 个，实际一个都跑不完。
        worst_per_site = 2 * D._LEARN_FETCH_TIMEOUT      # https + http 兜底
        check("★ 每站预算 ≥ 最坏单站成本（https+http 两次抓取）",
              D._LEARN_BUDGET_PER_SITE >= worst_per_site - 0.01,
              f"每站预算 {D._LEARN_BUDGET_PER_SITE}s < 最坏成本 {worst_per_site}s —— "
              f"「还剩 N 个」这个数会失真")

        # -----------------------------------------------------------------
        print("\n—— 搜不出东西的站：不许算「可搜源」——")
        # 线上实测（2026-10-22）：`searchable_sites()` 报 15 个，逐个拿同一个
        # 关键词去搜，**7 个一条书链接都抽不出来**，而且是确定性的 ——
        # xizids/itiandixs 的 POST 落回「搜索_首页」、fanqienovel 是前端渲染、
        # biquhui 把 `?s=` 吞掉回首页。界面照报 15 个，资产是虚的。
        # 判据分两层：抽出 0 条 = 不是搜索页（search_shape）；
        # 抽出 N 条全被过滤 = 站里没这本书（search_miss，永不参与淘汰）。

        def _mk(host: str, **extra) -> dict:
            R.note_site(host, name=host, search_tpl="/?s={kw}",
                        search_method="get", search_ver=R.LEARN_VER, **extra)
            return R.known_site(host)

        def _obs(host: str, *, hits: int = 0, raw: int = 0,
                 empty_page: bool = False) -> None:
            """记一次**独立的**「拿关键词去搜」观察。

            ⚠ 为什么不能直接连着调：`note_search_result` 会把
            `SHAPE_BURST_WINDOW` 内的重复形态失败合并成一次观察
            （2026-10-31 线上被并发风暴误杀 4 个站之后加的）。
            这里要测的是「攒够 N 次独立观察才判死」，
            所以每次调用前把上一次的时间戳推远 —— 否则测的就不是死刑，
            而是去重本身，两条判据会互相掩盖。
            """
            cur = R._load()["sites"].get(host)
            if isinstance(cur, dict):
                cur["search_shape_at"] = 0
            R.note_search_result(host, hits=hits, raw=raw, empty_page=empty_page)

        alive = _mk("alive.example.com")
        check("前提：模板合法、已核实 → 算可搜源", R.is_searchable(alive),
              str(alive))

        R.note_search_result("alive.example.com", hits=3, raw=40)
        alive = R.known_site("alive.example.com")
        check("搜出结果 → search_hit +1", int(alive.get("search_hit") or 0) == 1,
              str(alive.get("search_hit")))
        check("搜出结果不该被记成 miss/shape",
              not alive.get("search_miss") and not alive.get("search_shape"),
              f"miss={alive.get('search_miss')} shape={alive.get('search_shape')}")

        # ① 抽出 N 条、过滤后 0 条 = "站里没这本书"，**永远不淘汰**
        _mk("miss.example.com")
        for _ in range(6):
            R.note_search_result("miss.example.com", hits=0, raw=12)
        miss = R.known_site("miss.example.com")
        check("抽出链接但没这本书 → 记 search_miss",
              int(miss.get("search_miss") or 0) == 6, str(miss.get("search_miss")))
        check("★ 搜了 6 次都没有这本书，仍然算可搜源（这不是站的错）",
              R.is_searchable(miss),
              f"shape={miss.get('search_shape')} tpl={miss.get('search_tpl')!r}")

        # ② 抽出 0 条 = 打开的不是搜索页 → 连记到顶就作废模板
        _mk("dead.example.com")
        for i in range(R.SEARCH_SHAPE_MAX):
            _obs("dead.example.com")
            st = R.known_site("dead.example.com")
            if i < R.SEARCH_SHAPE_MAX - 1:
                check(f"第 {i + 1} 次「不是搜索页」还留着模板（别一棒子打死）",
                      bool((st.get("search_tpl") or "").strip()),
                      str(st.get("search_tpl")))
        dead = R.known_site("dead.example.com")
        check("★ 连续到顶 → 模板作废（写空串，不 pop）",
              dead.get("search_tpl") == "", repr(dead.get("search_tpl")))
        check("★ 作废后不再算可搜源", not R.is_searchable(dead), str(dead))
        check("作废后回复核队列（search_ver 清 0）",
              int(dead.get("search_ver") or 0) == 0, str(dead.get("search_ver")))
        check("作废后回到「可以重学」状态（模板没了、失败账未满）",
              R.should_try_learn("dead.example.com"), "重学被挡住就不会再变好")
        check("作废记了一次学站失败（用来兜底，顶到上限自然放弃）",
              int(dead.get("search_fail") or 0) == 1, str(dead.get("search_fail")))

        # ③ 「搜出过东西」是硬证据 —— 之后偶发几次不是搜索页，不能判死
        _mk("flaky.example.com")
        R.note_search_result("flaky.example.com", hits=2, raw=9)
        for _ in range(R.SEARCH_SHAPE_MAX + 2):
            _obs("flaky.example.com")
        flaky = R.known_site("flaky.example.com")
        check("★ 搜出过一次 → 之后连续「不是搜索页」也不作废模板",
              bool((flaky.get("search_tpl") or "").strip()),
              "站点会临时拦爬虫，一次两次不该判死")
        check("这种站仍然算可搜源", R.is_searchable(flaky), str(flaky))
        check("但形态失败账照样记着（排查时看得见）",
              int(flaky.get("search_shape") or 0) == R.SEARCH_SHAPE_MAX + 2,
              str(flaky.get("search_shape")))

        # ④ 混合：搜出过一次之后，再攒满形态失败，账要归零（不能慢慢积成死刑）
        R.note_search_result("flaky.example.com", hits=1, raw=5)
        flaky = R.known_site("flaky.example.com")
        check("再次搜出结果 → 形态失败账清零",
              int(flaky.get("search_shape") or 0) == 0, str(flaky.get("search_shape")))

        # ⑤ 换模板之后搜索产出的账必须从头记
        #    不清的话两种错都会出现：旧模板的"搜出过"护着新坏模板（永久留着白打）、
        #    旧模板的形态失败账让新模板**只剩 1 次机会**就把自己弄死（实测过）。
        #    真实路径是「复核判假 → clear_search_tpl 撤掉 → 重学」——
        #    这条路径上一个模板是**搜出过东西、也攒过形态失败**的，
        #    所以必须走这一遍才测得出那两个计数有没有被清。
        _mk("reborn.example.com")
        R.note_search_result("reborn.example.com", hits=2, raw=9)
        for _ in range(R.SEARCH_SHAPE_MAX):
            _obs("reborn.example.com")
        old = R.known_site("reborn.example.com")
        check("前提：旧模板搜出过东西、也攒过形态失败",
              int(old.get("search_hit") or 0) == 1
              and int(old.get("search_shape") or 0) == R.SEARCH_SHAPE_MAX, str(old))
        R.clear_search_tpl("reborn.example.com", why="复核判假")
        check("前提：复核把旧模板撤掉了",
              R.known_site("reborn.example.com").get("search_tpl") == "",
              str(R.known_site("reborn.example.com").get("search_tpl")))
        R.note_search_tpl("reborn.example.com", "/?s={kw}", enc="utf-8")
        reborn = R.known_site("reborn.example.com")
        check("重学之后模板回来了", bool((reborn.get("search_tpl") or "").strip()),
              str(reborn))
        check("★ 重学之后形态失败账清零（新模板等于新假设，不能被旧账挡死）",
              int(reborn.get("search_shape") or 0) == 0,
              str(reborn.get("search_shape")))
        check("★ 重学之后「搜出过」也清零（旧模板的成绩不能护着新模板）",
              int(reborn.get("search_hit") or 0) == 0, str(reborn.get("search_hit")))
        # 上一条模板的**死因**同样属于「旧结论」，必须跟着清。
        # 线上实例（2026-10-22 复盘）：16 个可搜源里有 8 个同时出现
        # `searchable=True` 和 `why=复核：模板不认关键词（假搜索）`——
        # 那 8 个站的模板其实都真的带 `{kw}`（5 个走 POST body），
        # 只是 why 停在上一轮被判假的那条模板上没清。复盘照着这句话
        # 去查「假站为什么还在扇出」，白花了半小时 —— 库是好的，是它在撒谎。
        check("★ 重学之后旧模板的死因清空（不许把上一轮的结论挂在新模板上）",
              not (reborn.get("search_fail_why") or "").strip(),
              repr(reborn.get("search_fail_why")))
        check("重学之后立刻算可搜源（给它一次机会）",
              R.is_searchable(reborn), str(reborn))
        # 反向验一遍：新模板有**完整的 3 次机会**，不是接着旧账只剩 1 次
        for i in range(R.SEARCH_SHAPE_MAX - 1):
            _obs("reborn.example.com")
            check(f"新模板第 {i + 1} 次搜不出东西还留着（旧账不许提前把它弄死）",
                  bool((R.known_site("reborn.example.com").get("search_tpl") or "").strip()),
                  str(R.known_site("reborn.example.com").get("search_tpl")))
        _obs("reborn.example.com")
        check("★ 攒满 3 次才作废（旧模板的成绩/旧账都不许护着它）",
              R.known_site("reborn.example.com").get("search_tpl") == "",
              str(R.known_site("reborn.example.com").get("search_tpl")))

        # ⑥ 空结果页：`raw == 0` 但**页面就是搜索页**（"没有找到《xx》"）
        #    这是「站里没这本书」的第二种形态，绝不能算模板坏了。
        #    2026-10-29 线上实测（本条是当天的主线）：
        #      夜间刚学到的 8 个源（hbsjob / m.kudushu / gashuw / itiandixs /
        #      jcxs / mingchaonaxieshier / xizids / xuanhuanbiquge）在一次
        #      复盘探针里**全部** shape=3、模板被清空 —— 22 个可搜源掉到 14 个。
        #      它们唯一的"错"是被拿去搜了几本冷门书：空结果页里一条书链接
        #      都没有 → raw=0 → 被算成"打开的不是搜索页" → 连记 3 次作废。
        #      用户搜三本冷门书就会触发同一件事：源池少三分之一，而且不报错。
        _mk("empty.example.com")
        for _ in range(R.SEARCH_SHAPE_MAX + 3):
            R.note_search_result("empty.example.com", hits=0, raw=0,
                                 empty_page=True)
        emp = R.known_site("empty.example.com")
        check("★ 空结果页记 search_miss，不记 search_shape",
              int(emp.get("search_miss") or 0) == R.SEARCH_SHAPE_MAX + 3
              and int(emp.get("search_shape") or 0) == 0, str(emp))
        check("★ 连搜 6 次空结果页，模板照样活着（这不是模板的错）",
              bool((emp.get("search_tpl") or "").strip()),
              repr(emp.get("search_tpl")))
        check("空结果页的站仍然算可搜源", R.is_searchable(emp), str(emp))

        # 但 `empty_page` 不是"永远不作废"的挡箭牌：真正的"不是搜索页"
        # （没有空态文案、也不回显关键词）照样要能攒到作废。
        _mk("mixed.example.com")
        for _ in range(4):
            R.note_search_result("mixed.example.com", hits=0, raw=0,
                                 empty_page=True)
        mid = R.known_site("mixed.example.com")
        check("前提：4 次空结果页之后形态失败账还是 0",
              int(mid.get("search_shape") or 0) == 0, str(mid))
        for _ in range(R.SEARCH_SHAPE_MAX):
            _obs("mixed.example.com")
        check("★ 真的「不是搜索页」照样攒满作废（empty_page 不许当免死金牌）",
              R.known_site("mixed.example.com").get("search_tpl") == "",
              repr(R.known_site("mixed.example.com").get("search_tpl")))

        print("—— 上面这些必须真落了盘（不只是内存） ——")
        R.flush()
        dsk = disk()["sites"]
        check("search_shape 落盘", int(dsk["flaky.example.com"].get("search_hit") or 0) >= 2,
              str(dsk["flaky.example.com"]))
        check("作废的模板在盘上也是空串", dsk["dead.example.com"].get("search_tpl") == "",
              repr(dsk["dead.example.com"].get("search_tpl")))

        # -----------------------------------------------------------------
        print("\n—— 读库自愈：模板还在，就不许挂旧模板的死因 ——")
        # 线上实测（2026-10-22 复盘）：16 个可搜源里 8 个同时是
        # `searchable=True` 和 `why=复核：模板不认关键词（假搜索）`。
        # 那 8 个站的模板其实都真的带 {kw}（5 个走 POST body），
        # 旧结论是上一轮被判假的那条模板留下的。而且这类站**永远不会**
        # 再走一遍重学（有模板的站两个入口都跳过），不靠读库自愈就永久留着。
        R.flush()
        raw = disk()
        raw["sites"]["stale.example.com"] = {
            "host": "stale.example.com", "ok": 5,
            "search_tpl": "/?s={kw}", "search_enc": "utf-8",
            "search_fail_why": "复核：模板不认关键词（假搜索）",
            "updated": int(time.time()),
        }
        raw["sites"]["legacy.example.com"] = {
            "host": "legacy.example.com", "ok": 5,
            "search_tpl": "", "search_fail_why": "没找到可用的搜索接口",
            "updated": int(time.time()),
        }
        R._DB.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        R._cache = None          # 强制走一次 _load()，自愈就发生在那里
        stale = R.known_site("stale.example.com")
        check("★ 模板还在 → 旧模板的死因被清空（否则同一行既说能搜又说假搜索）",
              not (stale.get("search_fail_why") or "").strip(),
              repr(stale.get("search_fail_why")))
        check("模板还留着（自愈只清死因，不许顺手把站弄没）",
              (stale.get("search_tpl") or "") == "/?s={kw}", repr(stale.get("search_tpl")))
        # 反向：没模板的站，死因是**有效结论**，一个都不许清
        legacy = R.known_site("legacy.example.com")
        check("★ 没模板的站，死因照留（自愈不许把有效结论一起抹掉）",
              (legacy.get("search_fail_why") or "") == "没找到可用的搜索接口",
              repr(legacy.get("search_fail_why")))

        # -----------------------------------------------------------------
        print("\n—— ⑧ 并发风暴不许把模板数死 ——")
        # 线上实证（2026-10-31 23:14）：用户连点搜索，8 秒里 16 个一模一样的
        # 请求同时扇出 → 来源站被同一关键词打限速 → 每个请求各记一票 →
        # **一次观察凑满 3 票** → 当场作废。那晚
        # www.itiandixs.com / m.kudushu.org / www.xuanhuanbiquge.com /
        # www.xizids.com 四个站就是这么死的，可搜源 23→19，
        # 而这笔账算在**别的用户**头上。
        _mk("storm.example.com")
        for _ in range(8):                       # 8 个并发请求，同一瞬间
            R.note_search_result("storm.example.com", hits=0, raw=0)
        storm = R.known_site("storm.example.com")
        check("★ 同一瞬间的 8 次形态失败只算 1 次观察",
              int(storm.get("search_shape") or 0) == 1,
              f"shape={storm.get('search_shape')}")
        check("★ 风暴过后模板还在（不是一次连点就判死）",
              bool((storm.get("search_tpl") or "").strip()),
              repr(storm.get("search_tpl")))
        check("风暴里误杀的站仍然算可搜源", R.is_searchable(storm), str(storm))
        # 反向：真坏的模板在**下一次**（隔开窗口的）搜索里照样能凑满票。
        # 少了这条，把窗口设成无穷大也能"通过"—— 那就等于永不作废了。
        for _ in range(R.SEARCH_SHAPE_MAX - 1):
            _obs("storm.example.com")
        check("★ 隔开窗口的观察仍然照常累积（真坏的模板还是要判死）",
              R.known_site("storm.example.com").get("search_tpl") == "",
              f"shape={R.known_site('storm.example.com').get('search_shape')}")

        # -----------------------------------------------------------------
        print("\n—— ⑧b 观测窗口的锚点不许往后滑 ——")
        # 现场（2026-11-28 09:23:55~09:24:01，本机三次搜索）：www.axxsw.net /
        # www.nana00.com **每一次**都「打开的不是搜索页」，日志连打三行
        # 「距上次仅 13s / 22s / 6s —— 按同一次观察合并」，而库里
        # search_shape 一直是 0、search_shape_at 永远只比现在早 160 余秒。
        # 根因：`search_shape_at` 写在 if 外面，被合并的观察也把它刷成"刚刚"
        # → 180 秒窗口是**滑动**的 → 只要失败间隔 < 180s（用户重试、探针、
        # 高频流量），同一个站就**永远凑不满 3 票**，模板永不作废。
        # 语病在于"同一场风暴只算一次"的锚点必须是**风暴的第一枪**。
        _mk("slide.example.com")
        R.note_search_result("slide.example.com", hits=0, raw=0)   # 第一枪：记一票
        _t0 = int(R.known_site("slide.example.com").get("search_shape_at") or 0)
        check("前提：第一次失败就记一票", 
              int(R.known_site("slide.example.com").get("search_shape") or 0) == 1,
              str(R.known_site("slide.example.com").get("search_shape")))
        # 把"上一次观察"摆到 100 秒前（仍在窗口内）→ 这一次属于同一场风暴
        _cur = R._load()["sites"]["slide.example.com"]
        _cur["search_shape_at"] = _t0 - 100
        R.note_search_result("slide.example.com", hits=0, raw=0)
        _after = R.known_site("slide.example.com")
        check("窗口内的重复失败仍然只算一次观察（风暴保护不能坏）",
              int(_after.get("search_shape") or 0) == 1,
              f"shape={_after.get('search_shape')}")
        check("★ 被合并的观察**不许**刷新窗口起点（原样保留第一次观察的时刻）",
              int(_after.get("search_shape_at") or 0) == _t0 - 100,
              f"锚点 {_t0 - 100} → {_after.get('search_shape_at')}"
              "（被刷新＝窗口永远滑不到头）")

        # 反向：10 秒 / 170 秒的重复失败都还在同一场风暴里（1 票），
        # 过了窗口就真的是一枪新的（第 2 票）。少了后半条，"窗口设成无穷大"
        # 也能通过 —— 那等于永不作废，就是今天这个 bug 的另一个写法。
        def _fail_at(host: str, gap: int) -> int:
            """把"上一次观察"摆到 gap 秒前，再记一次失败（模拟真实的搜索间隔）。"""
            c = R._load()["sites"].get(host)
            if isinstance(c, dict):
                c["search_shape_at"] = int(time.time()) - gap
            R.note_search_result(host, hits=0, raw=0)
            return int(R.known_site(host).get("search_shape") or 0)

        _mk("pace.example.com")
        check("前提：没有任何历史时，第一次失败就记一票",
              _fail_at("pace.example.com", 999) == 1, "首次记账失败")
        check("10 秒后又失败 → 同一场风暴，仍是 1 票",
              _fail_at("pace.example.com", 10) == 1)
        check("170 秒后又失败 → 仍在窗口内，仍是 1 票",
              _fail_at("pace.example.com", R.SHAPE_BURST_WINDOW - 10) == 1)
        check("★ 过了窗口就记第 2 票（窗口必须能走到头）",
              _fail_at("pace.example.com", R.SHAPE_BURST_WINDOW + 1) == 2)
        check("★ 再隔一个窗口 → 第 3 票 → 模板作废",
              (_fail_at("pace.example.com", R.SHAPE_BURST_WINDOW + 1)
               >= R.SEARCH_SHAPE_MAX
               and (R.known_site("pace.example.com").get("search_tpl") or "") == ""),
              f"shape={R.known_site('pace.example.com').get('search_shape')} "
              f"tpl={R.known_site('pace.example.com').get('search_tpl')!r}")
        check("死因说的是它自己那句话（不是「不按关键词过滤」）",
              (R.known_site("pace.example.com").get("search_fail_why") or "")
              == "模板打开的不是搜索页",
              repr(R.known_site("pace.example.com").get("search_fail_why")))

        # -----------------------------------------------------------------
        print("\n—— ⑨ 「学会 → 被判死」的循环必须有终点 ——")
        # 线上实证（2026-11-06 复盘）：这 5 个站从 10-31 起**每天**走一遍同一个圈：
        #   m.kudushu.org / www.jcxs.cc / www.xizids.com /
        #   www.xuanhuanbiquge.com / www.itiandixs.com
        #     03:19 学会模板 → 22:37~22:51 被 3 次「不是搜索页」作废 → 次日 03:19 再学会
        # 而上面那段注释写着「重学仍不行就由 SEARCH_LEARN_MAX_TRIES 自然放弃
        # —— 有终点，不会每晚白查」。终点到不了，因为 `save_search_tpl()`
        # 会把 `search_fail` 清零（"学会了，失败账清零"），而放弃门槛读的
        # **正是**它 —— 计数永远停在 0/1，门槛是 3。
        # 日志也因此一直撒谎：每次作废都写「已失败 1 次」，看着像头一回。

        def _learn(host: str) -> bool:
            """模拟学站器又给它学出一份模板（模板内容是否相同无关紧要）。"""
            R.note_site(host, name=host)
            return R.note_search_tpl(host, "/?s={kw}")

        def _kill(host: str) -> None:
            """把它搜到被判死：3 次独立观察都抽不出书链接。"""
            for _ in range(R.SEARCH_SHAPE_MAX):
                _obs(host)

        loop = "loop.example.com"
        R.note_site(loop, name=loop)          # 见过这个站，但还没有模板
        check("前提：还没模板、也没失败过 → 允许学", R.should_try_learn(loop))
        check("前提：第一次学得进去", _learn(loop))
        _kill(loop)
        s = R.known_site(loop)
        check("判死一次：search_fail=1 且 tpl_dead=1",
              int(s.get("search_fail") or 0) == 1 and R.tpl_dead_count(s) == 1,
              f"fail={s.get('search_fail')} tpl_dead={s.get('tpl_dead')}")
        check("★ 只判死一次不算惯犯：还允许它再学一次（不许一次失误就停）",
              R.should_try_learn(loop))

        check("前提：第二次也学得进去", _learn(loop))
        s = R.known_site(loop)
        check("★ 重学**不许**清「被作废过几次」（清了闸门就永远不触发）",
              R.tpl_dead_count(s) == 1, f"tpl_dead={s.get('tpl_dead')}")
        check("前提：重学之后 search_fail 确实归零（这就是放弃门槛失效的原因）",
              int(s.get("search_fail") or 0) == 0, f"fail={s.get('search_fail')}")

        _kill(loop)
        s = R.known_site(loop)
        check("判死两次：tpl_dead=2", R.tpl_dead_count(s) == 2,
              f"tpl_dead={s.get('tpl_dead')}")
        check("★ 判死两次之后不许再学（冷却期内不再为它花学站预算）",
              not R.should_try_learn(loop), f"tpl_dead={s.get('tpl_dead')}")
        check("★ 它也不在学站候选清单里", loop not in R.learn_candidates())
        check("冷却期内它不是可搜源（模板已被撤）",
              not R.is_searchable(R.known_site(loop)))
        check("死因照留（复盘要能看见「为什么没学它」）",
              (R.known_site(loop).get("search_fail_why") or "") == "模板打开的不是搜索页",
              repr(R.known_site(loop).get("search_fail_why")))

        # 反向：冷却**到期**要重新给机会 —— 否则这条闸门就变成"永久拉黑"，
        # 站点真改回静态搜索页也永远回不来。
        # ⚠ 2026-11-12：判死时间现在**两份**（站条目 + 不随删站消失的台账），
        #   `tpl_dead_at()` 取两者较新的那个 —— 所以模拟"七天过去了"必须
        #   把两份都推远。只推站上那份，台账里"刚刚判死"会把冷却重新拉满。
        _old = int(time.time()) - (R.TPL_DEAD_COOLDOWN + 60)
        R._load()["sites"][loop]["tpl_dead_at"] = _old
        R._load()["dead"][loop]["at"] = _old
        check("★ 冷却 7 天到期后重新允许学", R.should_try_learn(loop))

        # 反向之二：**搜出过东西**的站一根毫毛都不许动。
        # 判死的前提是 `search_hit == 0`（从没交过一条真结果），所以这条
        # 闸门天然只打在"从来没产出"的站上；这条断言把该前提钉住。
        alive2 = "hasresult.example.com"
        R.note_site(alive2, name=alive2)
        check("前提：给它学一份模板", R.note_search_tpl(alive2, "/?s={kw}"))
        for _ in range(5):
            _obs(alive2, hits=2, raw=10)
        check("★ 搜出过东西的站 tpl_dead 永远是 0（闸门不许打在活站上）",
              R.tpl_dead_count(R.known_site(alive2)) == 0,
              f"tpl_dead={R.known_site(alive2).get('tpl_dead')}")
        check("它照样是可搜源", R.is_searchable(R.known_site(alive2)))

        # —— ⑨b 同一个终点的**第二条入口**：复核判假 ——
        # 11-06 那道闸门只堵了「连续 3 次不是搜索页」这一条路，漏了夜间复核：
        #   学会 → 复核判假 → `clear_search_tpl()` 撤模板 → 次日再学。
        # `clear_search_tpl()` 只把 `search_fail` +1，而它下一轮又被
        # `save_search_tpl()` 清零 → 门槛（3）永远够不到，`tpl_dead` 那个键
        # 甚至从头到尾没被创建过。线上实证（2026-11-11）：`www.hgcha.com`
        # 11-09 / 11-10 / 11-11 三晚，每晚 03:18 学会 → 03:18:41 判假撤掉 →
        # 03:39 再学会 → 03:39:31 再撤，一晚上三轮，`/api/registry` 里
        # 该站的 `tpl_dead` 一直是 `None`，`search_fail` 永远是 1。
        judge = "fakejudge.example.com"
        R.note_site(judge, name=judge)
        check("前提：复核对象有一份模板", R.note_search_tpl(judge, "/?s={kw}"))
        check("前提：复核判假撤模板成功",
              R.clear_search_tpl(judge, why="复核：模板不认关键词（假搜索）") is True)
        _s = R.known_site(judge)
        check("★ 复核判假也要记进站级账（否则闸门看不见这条路）",
              R.tpl_dead_count(_s) == 1,
              f"tpl_dead={_s.get('tpl_dead')} fail={_s.get('search_fail')}")
        check("只被判假一次不算惯犯：还允许它再学一次",
              R.should_try_learn(judge))
        check("前提：第二次照样学得进去", R.note_search_tpl(judge, "/?s={kw}"))
        check("★ 重学之后「被判死几次」不许清零（清了闸门就永远不触发）",
              R.tpl_dead_count(R.known_site(judge)) == 1,
              f"tpl_dead={R.known_site(judge).get('tpl_dead')}")
        R.clear_search_tpl(judge, why="复核：模板不认关键词（假搜索）")
        _s = R.known_site(judge)
        check("★ 判假两次 → 闸门合上（冷却期内不再为它花学站预算）",
              R.tpl_dead_count(_s) == 2 and not R.should_try_learn(judge),
              f"tpl_dead={_s.get('tpl_dead')}")
        check("它也不在学站候选清单里", judge not in R.learn_candidates())
        check("死因照留（复盘要能看见是哪条路判的）",
              (R.known_site(judge).get("search_fail_why") or "").startswith("复核"),
              repr(R.known_site(judge).get("search_fail_why")))
        # 反向：**没有模板可撤**的时候不许记账 —— 否则一个从来没学过、
        # 或者刚被别处撤过的站，会被重复扣成"惯犯"而提前进 7 天冷却。
        notpl = "notpl.example.com"
        R.note_site(notpl, name=notpl)
        check("反向：没有模板可撤时返回 False",
              R.clear_search_tpl(notpl, why="复核：模板不认关键词（假搜索）") is False)
        check("★ 反向：那一次不许记成判死",
              R.tpl_dead_count(R.known_site(notpl)) == 0,
              f"tpl_dead={R.known_site(notpl).get('tpl_dead')}")

        # 这本账必须真的落盘：重启后 `_ensure_loaded` 读回来还是 2，
        # 否则每天重启一次（ship/部署）就等于把闸门清零，循环照旧。
        R.flush()
        _dsk = disk()["sites"]
        check("★ tpl_dead 落盘了（重启后闸门还在）",
              int((_dsk.get(loop) or {}).get("tpl_dead") or 0) == 2,
              str(_dsk.get(loop)))

        # -----------------------------------------------------------------
        print("\n—— ⑨d 判死账不许随「删站」一起消失（ddbiqvge 每夜重学） ——")
        # 2026-11-12 线上实证：`www.ddbiqvge.cc` 每晚 03:18 被学三份模板、
        # 三份全判假（真实探测 16 条，换成搜不到的书名结果集不变），
        # 04:00 被体检当"不健康"删掉 —— 而判死次数是记在**站条目**上的，
        # 删站把账一起删了 → 次日联网发现又把它捡回来、从 0 开始学一遍。
        # 病根：**判死记录的生命周期比被判死的对象短**。
        # 台账 `db["dead"]` 不随删站消失，所以门槛第一次真正够得到。
        gone = "ddbiq.example.com"
        R.note_site(gone, name=gone)
        check("前提：学会一份模板", R.note_search_tpl(gone, "/?s={kw}"))
        for _i in range(2):
            R.note_search_tpl(gone, "/?s={kw}")     # 判假后重学（保持真实节奏）
            R.clear_search_tpl(gone, why="复核：模板不认关键词（假搜索）")
        check("前提：它已经判死两次、闸门合上",
              R.tpl_dead_count(R.known_site(gone), gone) == 2
              and not R.should_try_learn(gone),
              f"tpl_dead={R.known_site(gone).get('tpl_dead')}")

        # 体检删站（真实路径就是 `prune(only_dead=True)` / `forget_site`）
        check("前提：站真的被删掉了", R.forget_site(gone) and gone not in R.sites())
        # 次日被联网发现捡回来 —— 新条目里没有任何判死痕迹
        R.note_site(gone, name=gone)
        _fresh = R.known_site(gone)
        check("前提：捡回来的新条目自己不带判死次数",
              not _fresh.get("tpl_dead"), str(_fresh))
        check("★ 台账还在：删站 + 重建之后仍然算「判死过两次」",
              R.tpl_dead_count(_fresh, gone) == 2,
              f"site={_fresh.get('tpl_dead')} total={R.tpl_dead_count(_fresh, gone)}")
        check("★ 所以闸门照样合上（不再每晚为它白学三遍）",
              not R.should_try_learn(gone))
        check("它也不在学站候选里", gone not in R.learn_candidates())
        R.flush()          # 落盘有 1 秒节流，断言前必须先冲一次
        check("★ 台账落盘了（重启/部署也带不走它）",
              int((disk().get("dead") or {}).get(gone, {}).get("n") or 0) == 2,
              str((disk().get("dead") or {}).get(gone)))
        # 反向：**没判死过**的站不许被台账连坐。
        clean = "neverseen.example.com"
        R.note_site(clean, name=clean)
        check("反向：没判死过的站照样能学（台账不许扩大打击面）",
              R.tpl_dead_count(R.known_site(clean), clean) == 0
              and R.should_try_learn(clean))

        # -----------------------------------------------------------------
        print("\n—— ⑨c 体检清理必须点名（删站是全局状态变更） ——")
        # 2026-11-11 复盘：`health_check()` 删了站/书，只在推给客户端的
        # 进度里说一句 `清理 3 本 / 1 站`，**落盘日志零字段**。
        # 结果复盘时看到「某个站每晚都被学一遍、却始终不在库里」，
        # 分不清是"从没写进去"还是"被体检删掉了" —— 只能靠猜。
        # 这和 10-30「源池 22→15 无字段」是同一类病：
        # **凡一次操作会改全体状态，就要在日志里留下改了什么（含名字）**。
        from app import discovery as D
        import logging as _logging

        keeper = "keepme.example.com"
        doomed = "doomed.example.com"
        for _h in (keeper, doomed):
            R.note_site(_h, name=_h)
        R.note_book("https://keepme.example.com/book/1/", host=keeper,
                    title="活着的书", chapters=10)
        R.note_book("https://doomed.example.com/book/1/", host=doomed,
                    title="要死的书", chapters=10)
        # 把 doomed 弄成不健康（ok=0 且 fail 攒够）—— 这是 prune 的判据
        for _ in range(R.UNHEALTHY_FAILS + 1):
            R.note_site(doomed, ok=False, why=R.FAIL_DOWN)
        check("前提：doomed 已经不健康（否则 prune 不会动它）",
              not R.is_healthy(R.known_site(doomed)), str(R.known_site(doomed)))

        class _CapLog(_logging.Handler):
            def __init__(self) -> None:
                super().__init__()
                self.lines: list[str] = []

            def emit(self, rec) -> None:      # noqa: ANN001
                try:
                    self.lines.append(rec.getMessage())
                except Exception:  # noqa: BLE001
                    pass

        _cap = _CapLog()
        _lg = _logging.getLogger("novel.discovery")
        _old_lvl = _lg.level
        _real_check = D._check_book
        _lg.addHandler(_cap)
        _lg.setLevel(_logging.INFO)
        try:
            # 只让「要死的书」体检失败 → dead>0 → 真的会走 prune
            D._check_book = lambda url, meta: "doomed" not in url
            D.health_check()
        finally:
            D._check_book = _real_check
            _lg.removeHandler(_cap)
            _lg.setLevel(_old_lvl)

        _sum = [x for x in _cap.lines if "来源库体检" in x]
        check("体检写了汇总行（跑没跑、清了多少，日志里看得见）",
              bool(_sum), str(_cap.lines[-3:]))
        _last = _sum[-1] if _sum else ""
        check("★ 被清掉的站**点名**了（不是只报数字）",
              doomed in _last, _last)
        check("★ 没被清掉的站不许出现在点名里（日志不能说谎）",
              keeper not in _last, _last)
        check("前提/结果一致：doomed 真的从库里没了",
              doomed not in R.sites(), str(list(R.sites())[:5]))
        check("keeper 还在（活站不许被顺手清掉）", keeper in R.sites())


        # -----------------------------------------------------------------
        print("\n—— ⑨e 「不认关键词」必须有出口（偶然命中过一次也一样） ——")
        # 2026-11-27 复盘（本地实例 sites_searchable=10）：
        #   `sk.3qdu.org` / `.com` / `.net` 是同一个站的三个 host，被控制实验
        #   判中「不认关键词」31 / 47 / 58 次，**却一直占着 3 个可搜源名额**。
        #   实测它对「三体」「斗破苍穹」「zzqqxxbukCunZaiDeShu」给的是同一页
        #   （42 条书链接、标题都是"推荐小说/玄幻小说/…"）—— 完全不认词。
        # 为什么死不掉：作废条件要求 `search_hit == 0`，而"不认词"的站回的是
        # 整站推荐位，用户搜的那本碰巧在里面就记一次命中 → 模板终身免疫；
        # 同时 `needs_keyword_control()` 也要求 `search_hit == 0` →
        # 判中过一次之后连再问一句控制词都不做，票数永远涨不上去。
        # **一次偶然命中把两条出口同时关上了。**
        import logging as _lg2

        class _Cap2(_lg2.Handler):
            def __init__(self) -> None:
                super().__init__()
                self.lines: list[str] = []

            def emit(self, rec) -> None:      # noqa: ANN001
                try:
                    self.lines.append(rec.getMessage())
                except Exception:  # noqa: BLE001
                    pass

        _cap2 = _Cap2()
        _lgr = _lg2.getLogger("novel.registry")
        _lvl = _lgr.level
        _lgr.addHandler(_cap2)
        _lgr.setLevel(_lg2.INFO)
        try:
            b_hit = "blindhit.example.com"
            R.note_search_tpl(b_hit, "/?s={kw}", enc="utf-8")
            R.note_search_result(b_hit, hits=1, raw=3)          # 偶然命中过一次
            R.note_search_result(b_hit, hits=0, raw=0, kwblind=True)
            _one = R.known_site(b_hit)
            check("判中一次还留着模板（不一票毙命）",
                  bool((_one.get("search_tpl") or "").strip())
                  and R.has_search_tpl(_one), str(_one)[:120])
            R.note_search_result(b_hit, hits=0, raw=0, kwblind=True)
            _two = R.known_site(b_hit)
            check("★ 命中过 1 次 + 判中 2 次 → 模板必须作废（旧版永久免疫）",
                  not (_two.get("search_tpl") or "").strip()
                  and not R.has_search_tpl(_two), str(_two)[:160])
            check("★ 死因写的是「不按关键词过滤」，不许写成「不是搜索页」",
                  _two.get("search_fail_why") == "模板不按关键词过滤",
                  repr(_two.get("search_fail_why")))
            _dead_lines = [x for x in _cap2.lines if b_hit in x]
            check("★ 作废日志点名了这个站，且说的是「不认关键词」",
                  bool(_dead_lines) and "不认关键词" in _dead_lines[-1],
                  str(_dead_lines[-1:]))
            check("站级判死账记了一次（跨模板累计，供 7 天冷却用）",
                  R.tpl_dead_count(_two, b_hit) >= 1,
                  str(R.tpl_dead_count(_two, b_hit)))

            # 反向：判中 1 次但从未命中过、形态票也不满 → 不许死
            b_ok = "blindone.example.com"
            R.note_search_tpl(b_ok, "/?s={kw}", enc="utf-8")
            R.note_search_result(b_ok, hits=0, raw=0, kwblind=True)
            check("只判中 1 次、形态票不满 → 模板必须还在（不许错杀）",
                  R.has_search_tpl(R.known_site(b_ok)),
                  str(R.known_site(b_ok))[:140])

            # 出口②：重学之后新模板不许背旧模板的债
            R.note_search_tpl(b_hit, "/?s={kw}", enc="utf-8")
            _re = R.known_site(b_hit)
            check("★ 重学成功后 kwblind 计数清零（新模板＝新假设）",
                  int(_re.get("search_kwblind") or 0) == 0, str(_re)[:140])
            check("重学后还要继续做控制实验（否则又是一次免疫）",
                  R.needs_keyword_control(b_hit), str(_re)[:140])

            # 入口条件本身：不许放宽成"所有零命中的站"
            b_live = "healthyhit.example.com"
            R.note_search_tpl(b_live, "/?s={kw}", enc="utf-8")
            R.note_search_result(b_live, hits=1, raw=5)
            check("正常搜出过书的站**不**做控制实验（别给每轮搜索加请求）",
                  not R.needs_keyword_control(b_live),
                  str(R.known_site(b_live))[:140])
            R.note_search_result(b_live, hits=0, raw=0, kwblind=True)
            check("★ 被控制实验抓过一次的站，命中过也要接着问",
                  R.needs_keyword_control(b_live),
                  str(R.known_site(b_live))[:140])
        finally:
            _lgr.removeHandler(_cap2)
            _lgr.setLevel(_lvl)

        # -----------------------------------------------------------------
        print("\n—— ⑨f 来源库不许把「搜索/聚合页」当书收（死链占走唯一名额） ——")
        # 2026-12-13 现场（本地 8123，三次连搜《遥远的救世主》）：
        #   09:21:54 search.done 候选=1 成书=1 确切=0 可读=0 联网发现=1
        #   09:21:58 verify.fail 源=web 书名="遥远的救世主原著免费 相关帖子"
        #            原因="页面不存在 (404)"
        # 这条"书"是 `fanqienovel.com/keyword/7340416196564551731`（番茄的
        # **关键词聚合页**），早就躺在库里：`ok=9`、33 章 —— 因为
        # `DiscoveredSource.search()` 第一步是 `discovery.from_registry()`，
        # **库里命中就直接返回、根本不去问搜索引擎**，于是唯一的候选是它，
        # 它 404，整轮交白卷。12-07 的同一条判据只装在 `websearch._add()` 上，
        # 联网那条路剔干净了、库这条路原样交回来（判据装在一个入口＝没装）。
        #
        # 三条断言打三个面：收录侧拒、读侧挡（老数据）、连续失败能出局。
        _lgr2 = _lg2.getLogger("novel.registry")
        _cap3 = _Cap2()
        _lvl2 = _lgr2.level
        _lgr2.addHandler(_cap3)
        _lgr2.setLevel(_lg2.INFO)
        try:
            kw_url = "https://fanqienovel.com/keyword/7340416196564551731"
            R.note_book(kw_url, title="遥远的救世主原著免费 相关帖子",
                        host="fanqienovel.com", chapters=33)
            check("★ 收录侧：聚合页不许进库", not R.known_book(kw_url),
                  str(R.known_book(kw_url))[:120])
            _rej = [x for x in _cap3.lines if "book.reject" in x or kw_url in x]
            check("★ 婉拒要留痕（点名地址，否则'候选怎么少了一条'只能靠猜）",
                  bool([x for x in _cap3.lines if "keyword/7340416196564551731" in x]),
                  str(_cap3.lines[-3:]))

            # 读侧：老库里已经躺着的那条必须也挡（写入侧只能管新数据）
            R._load()["books"][kw_url] = {
                "title": "遥远的救世主原著免费 相关帖子", "host": "fanqienovel.com",
                "chapters": 33, "ok": 9, "fail": 0,
            }
            _hits = R.find_books("遥远的救世主")
            check("★ 读侧：库里的老聚合页不许被交回候选池",
                  all("keyword/" not in (h.get("url") or "") for h in _hits),
                  str([h.get("url") for h in _hits])[:160])
            check("读侧跳过要说话（复盘时才知道库里有脏数据）",
                  any("搜索/聚合页" in x for x in _cap3.lines), str(_cap3.lines[-3:]))

            # 反向：真书页照常返回（别把判据做成一刀切）
            ok_url = "https://www.51shucheng.net/xiandai/yaoyuandejiushizhu"
            R.note_book(ok_url, title="遥远的救世主", host="www.51shucheng.net",
                        chapters=47)
            _hits2 = R.find_books("遥远的救世主")
            check("真书页不受影响（仍在候选池里）",
                  any((h.get("url") or "") == ok_url for h in _hits2),
                  str([h.get("url") for h in _hits2])[:160])

            # 连续失败要能把一条死链摘出去：历史 ok 再多也不该终身免疫。
            dead = "https://dead.example.com/book/1"
            for _ in range(3):
                R.note_book(dead, title="死链书", host="dead.example.com",
                            chapters=10)
            check("成功过的书默认健康", R.is_book_healthy(R.known_book(dead)),
                  str(R.known_book(dead))[:120])
            R.note_book(dead, ok=False)
            R.note_book(dead, ok=False)
            check("★ 连续失败 2 次还不够（偶发 404 不许误杀）",
                  R.is_book_healthy(R.known_book(dead)),
                  str(R.known_book(dead))[:120])
            R.note_book(dead, ok=False)
            _d = R.known_book(dead)
            check("★ 连续失败 3 次 → 摘出（旧口径要 fail>ok*2，等于 19 次）",
                  not R.is_book_healthy(_d), str(_d)[:140])
            R.note_book(dead, title="死链书", host="dead.example.com", chapters=10)
            check("★ 活着一次就复活（连续失败不是终身判决）",
                  R.is_book_healthy(R.known_book(dead)),
                  str(R.known_book(dead))[:140])
        finally:
            _lgr2.removeHandler(_cap3)
            _lgr2.setLevel(_lvl2)

        # -----------------------------------------------------------------
        print("\n—— ⑨g 探测失败要回流到书的账上（否则死链永远健康） ——")
        # 12-13 的另一半：光在收录/读取两处挡住「搜索页」只治了这一条，
        # 治不了"站把 /book/123 删了"这种死链 —— 它不在搜索页名单里。
        # 而 `verify.fail` 原来**只写日志**：来源库里一条 404 的地址
        # 永远 `ok=9 fail=0`、永远健康、每轮都被交回候选池，而它往往
        # 是冷门书唯一的候选（`rank()` 认为"已经找到高分结果"不再凑数）。
        # 本次实测：全库 170 本书里 fail>0 的只有 2 本（两个月），
        # 而"距上次成功 62 天"的一批一条失败账都没有。
        from app.models import BookResult as _BR
        from app.sources.base import Source as _Src
        import app.engine as _E

        class _DeadProbe(_Src):
            name = "deadprobe_src"
            display = "死链源"
            kind = "test"
            priority = 1
            enabled = True

            def search(self, keyword):
                return []

            def probe(self, r):
                raise RuntimeError("页面不存在 (404)")

            def get_chapters(self, url): return []
            def fetch(self, *a, **k): raise AssertionError("不该走到这")

        class _CoolProbe(_DeadProbe):
            name = "coolprobe_src"
            display = "自限流源"

            def probe(self, r):
                from app.errors import LocalCooldown as _LC
                raise _LC(90.0, "cool.example.com")

        live_url = "https://live.example.com/book/777"
        R.note_book(live_url, title="会死的书", host="live.example.com", chapters=30)
        _before = R.known_book(live_url)
        check("先确认这本书是健康的（不然下面恒真）",
              R.is_book_healthy(_before), str(_before)[:100])

        _eng = _E.Engine(sources=[_DeadProbe()])
        _eng.probe_all([_BR(title="会死的书", url=live_url, source="deadprobe_src")])
        _after = R.known_book(live_url)
        check("★ 404 要回流：库里的书失败账 +1",
              int(_after.get("fail", 0)) > int(_before.get("fail", 0)),
              f"{_before.get('fail')} → {_after.get('fail')}")
        check("★ 记的是「连续失败」而不是只加总数（否则摘不掉）",
              int(_after.get("fail_streak", 0)) >= 1, str(_after)[:120])

        # 反向①：我们自己限流的候选**不许**记书的失败 —— 一个请求都没发，
        #        把"我们打太快"记成"这本书没了"，一天就能把好书摘光。
        R.note_book(live_url, title="会死的书", host="live.example.com",
                    chapters=30)      # 复活一次，清掉上面的 streak
        _b2 = R.known_book(live_url)
        _eng2 = _E.Engine(sources=[_CoolProbe()])
        _eng2.probe_all([_BR(title="会死的书", url=live_url, source="coolprobe_src")])
        _a2 = R.known_book(live_url)
        check("★ 本地限流冷却不许记书的账（一个请求都没发）",
              int(_a2.get("fail", 0)) == int(_b2.get("fail", 0)),
              f"{_b2.get('fail')} → {_a2.get('fail')}")

        # 反向②：库里没有的地址不许凭空造一条 fail=1 的幽灵记录
        _ghost = "https://never-seen.example.com/book/1"
        _eng3 = _E.Engine(sources=[_DeadProbe()])
        _eng3.probe_all([_BR(title="幽灵", url=_ghost, source="deadprobe_src")])
        check("没收录过的地址不建账（别让 books 被临时死链灌满）",
              not R.known_book(_ghost), str(R.known_book(_ghost))[:100])

        # 判据本身三态：真 404 才算，"超时/连接失败"不算（那可能只是慢）
        check("判据：404/页面不存在 → 算",
              _E.book_address_gone(_BR(title="x", url="u", source="s",
                                       note="页面不存在 (404)")))
        check("判据：超时不算（站可能只是这一秒慢）",
              not _E.book_address_gone(_BR(title="x", url="u", source="s",
                                           note="ConnectTimeout")))
        check("判据：自限流冷却不算（我们自己的保护）",
              not _E.book_address_gone(_BR(title="x", url="u", source="s",
                                           note="页面不存在 (404)", probe_cooled=True)))


        # -----------------------------------------------------------------
        print("\n—— ⑨h 库命中一条「失败过的地址」→ 不许把整轮联网关掉 ——")
        from app import discovery as _D
        from app.engine import web_ledger as _wl
        from app.sources.web import DiscoveredSource as _DW

        _fast = "https://fast.example.com/book/1"
        _calls: list[str] = []
        _old_discover = _D.discover
        _D.discover = lambda kw, log=None: (_calls.append(kw) or [])
        try:
            # ① 基线：健康的库命中仍走快路
            R.note_book(_fast, title="夜航西飞", host="fast.example.com",
                        chapters=9)
            _w1 = _DW()
            _o1 = _w1.search("夜航西飞")
            check("健康的库命中不联网（快路保住）", not _calls, str(_calls))
            check("快路仍交回库里的那本书",
                  any((getattr(r, "url", "") or "") == _fast for r in _o1),
                  str([getattr(r, "url", "") for r in _o1]))
            check("★ 快路也要留账 库命中=1（原来清成 {} 打 -）",
                  (_w1.last_tally or {}).get("registry_hit") == 1,
                  str(_w1.last_tally))
            check("★ 联网核写成 库命中=1，不再是 -",
                  _wl(_w1.last_tally).get("联网核", "").startswith("库命中=1"),
                  str(_wl(_w1.last_tally)))

            # ② 这条地址失败过一次 → 必须去问引擎
            R.note_book(_fast, ok=False)
            check("失败 1 次仍算健康（不是被判死的书）",
                  R.is_book_healthy(R.known_book(_fast)),
                  str(R.known_book(_fast))[:120])
            _calls.clear()
            _w2 = _DW()
            _o2 = _w2.search("夜航西飞")
            check("★ 库命中但失败过 → 必须问引擎一次", _calls == ["夜航西飞"],
                  str(_calls))
            check("★ 库命中仍带回去（引擎 0 条时不许更差）",
                  any((getattr(r, "url", "") or "") == _fast for r in _o2),
                  str([getattr(r, "url", "") for r in _o2]))
            check("账上写清 曾失败=1",
                  (_w2.last_tally or {}).get("registry_stale") == 1,
                  str(_w2.last_tally))
            check("★ 联网核 点出「曾失败→仍出去找」",
                  "仍出去找" in _wl(_w2.last_tally).get("联网核", ""),
                  str(_wl(_w2.last_tally)))

            # ③ 库和引擎给同一条地址 → 去重（别让一个地址占两个探测名额）
            _calls.clear()
            _same = _BR(title="夜航西飞", url=_fast, source="web")
            _D.discover = lambda kw, log=None: (_calls.append(kw) or [_same])
            _w3 = _DW()
            _o3 = _w3.search("夜航西飞")
            check("同一地址库与引擎各一份 → 合并成 1 条",
                  len([r for r in _o3 if getattr(r, "url", "") == _fast]) == 1,
                  str([getattr(r, "url", "") for r in _o3]))

            # ④ 反向：库里没这本书 → 原路（库里命中数为 0，别把账做假）
            _D.discover = lambda kw, log=None: (_calls.append(kw) or [])
            _calls.clear()
            _w4 = _DW()
            _w4.search("库里没有的书")
            check("库里没有 → 出去找，且账上 库命中=0",
                  _calls == ["库里没有的书"]
                  and not (_w4.last_tally or {}).get("registry_hit"),
                  f"{_calls} / {_w4.last_tally}")
        finally:
            _D.discover = _old_discover

        # -----------------------------------------------------------------
        print("\n—— ⑨i 库命中域名正在本地冷却 → 不许把整轮联网关掉（2026-12-26）——")
        # 现场：《人类简史》@xyyuedu.com 一次瞬态 ConnectError → 域名被锁 90s；
        # 库命中仍短路引擎 → 该域名下所有库中书在窗口内都 `候选=1 可读=0`。
        from app import utils as _U
        _cool_book = "https://cool-lib.example.com/book/1"
        R.note_book(_cool_book, title="冷却中的书", host="cool-lib.example.com",
                    chapters=8)
        _old_discover2 = _D.discover
        try:
            _U.cooldown_clear()
            _calls2: list[str] = []
            _D.discover = lambda kw, log=None: (_calls2.append(kw) or [])
            _wc = _DW()
            _oc = _wc.search("冷却中的书")
            check("反向：域名不在冷却时，库命中仍走快路（不联网）",
                  not _calls2, str(_calls2))
            check("反向：健康快路照常交回库里的书",
                  any((getattr(r, "url", "") or "") == _cool_book for r in _oc))

            _U.mark_blocked(_cool_book, 90.0, why="测试：连接被拒绝")
            _calls2.clear()
            _wc2 = _DW()
            _oc2 = _wc2.search("冷却中的书")
            check("★ 域名在本地冷却 → 必须去问引擎一次（不再命中即 return）",
                  _calls2 == ["冷却中的书"], str(_calls2))
            check("★ 库命中的书仍带回去（引擎 0 条时不许更差）",
                  any((getattr(r, "url", "") or "") == _cool_book for r in _oc2))
            check("账上单开 冷却=1（不混进 曾失败）",
                  (_wc2.last_tally or {}).get("registry_cooled") == 1
                  and not (_wc2.last_tally or {}).get("registry_stale"),
                  str(_wc2.last_tally))
            check("★ 联网核 写明「冷却→仍出去找」",
                  "冷却1→仍出去找" in _wl(_wc2.last_tally).get("联网核", ""),
                  str(_wl(_wc2.last_tally)))
            check("★ 冷却不写书的失败账（fail_streak 仍 0）",
                  int((R.known_book(_cool_book) or {}).get("fail_streak", 0) or 0) == 0,
                  str(R.known_book(_cool_book))[:120])
            _led2 = _wl({"cands": 3, "hit": [], "registry_hit": 1,
                         "registry_cooled": 1})
            check("有 cands 的账本也带 冷却=1",
                  "(冷却1)" in _led2.get("联网核", ""), str(_led2))

            _U.cooldown_clear()
            _calls2.clear()
            _wc3 = _DW()
            _wc3.search("冷却中的书")
            check("反向：冷却解除后恢复快路", not _calls2, str(_calls2))
        finally:
            _U.cooldown_clear()
            _D.discover = _old_discover2

        # -----------------------------------------------------------------
        print("\n—— 护栏：全清要显式确认 ——")
        # 先落一次盘：缩水护栏是拿「盘上那份」当基准的，
        # 上面这些 note_* 都还压在内存里（落盘有 1 秒节流）
        R.flush()
        check("库里有足够条目，护栏才有意义", R._count(R._read_disk()) >= 5,
              str(R._count(R._read_disk())))
        try:
            R.prune(only_dead=False)
            check("不传 confirm 会被拒绝", False, "居然没报错")
        except ValueError as e:
            check("不传 confirm 会被拒绝", "confirm" in str(e), str(e))
        check("被拒之后数据还在", len(R.sites()) > 0 and len(R.books()) > 0,
              f"sites={len(R.sites())} books={len(R.books())}")
        n = R.prune(only_dead=False, confirm=True)
        check("传了 confirm 才真的清空", not R.sites() and not R.books(), str(n))
        bak = R._DB.with_name(R._DB.stem + ".bak.json")
        check("缩水护栏留了备份", bak.exists(), str(bak))

        print("\n—— 生产库没被碰过 ——")
        now = PROD_DB.read_bytes() if PROD_DB.exists() else None
        check("生产库内容一字未改", now == _prod_before,
              f"size {len(_prod_before or b'')} -> {len(now or b'')}")

        print(f"\n{'✅ 全部通过' if not fail_n else '❌ 有失败'}（{ok_n} 通过 / {fail_n} 失败）")
        return 1 if fail_n else 0
    finally:
        shutil.rmtree(_TMPDIR, ignore_errors=True)


if __name__ == "__main__":
    _prod_before = PROD_DB.read_bytes() if PROD_DB.exists() else None
    sys.exit(main())
