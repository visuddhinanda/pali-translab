#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""注释书对应（commentary-align）的执行层：**一次调用只做一对**。

    一个 cs_para × 一对（父层作品 ← 子层作品） → claude -p → 对应 JSONL → wikipali note-push

一个 cs_para 下有几对就调几次，不论体量：

    根本 ← 义注                    每部义注一对
    义注 ← 复注                    复注有几部就几对（dn 的 ṭīkā 与 abhinavaṭīkā、律藏三部复注…）
    mūlaṭīkā ← anuṭīkā             随复注挂在根本复注上；没有根本复注时挂义注
    （没有义注的书：根本 ← 复注）
    根本 ← 复注（补挂）            复注越过义注直接注根本的句子（常带 Pāḷiyaṃ）：做「义注 ← 复注」时
                                   模型标成 noparent 的那几句，再单独对根本调一次

相邻几个 cs_para 在注释书里共用同一批段落时（律藏常见：义注一段标 59-60），并成一个单元
只做一次，父层取这几个 cs 的并集，标签写成 `59+60`；各做各的会把同一句注挂两遍。并组按全书
算（结果缓存在 `align/<book_name>/works.json`，删掉即重取），`--cs` 只是挑单元。

子层超过 `--chunk-chars` 时按段切成几次调用，父层每次整层给；后一块带上前一块最后一条
对应，块首承接上一意群的句子才有处可挂。

规则取自 wikipali-workspace 插件的 commentary-align skill（第 2 节原文注入提示词）；
位置由 `note-push` 按摘录数，模型只给 `quote_exact`。

产物都在 `workspace/projects/<项目>/align/<book_name>/`：

    cs<N>.<父book>-<子book>.jsonl      定稿的对应（note-push 的输入）
    llm-cache/…r<k>.json               每次调用的原始输出，重跑直接复用
    ../../audit.log                    台账（JSONL）；断点续跑看台账里 (cs, pair) 是否 ok

用法：
    note_align.py list --book-name mn1 [--cs 17]                 # 只列各 cs 有哪几对
    note_align.py run  --project P --channel C --book-name mn1 --cs 17            # 只算不写
    note_align.py run  --project P --channel C --book-name mn1 --cs 1-50 --push
    note_align.py run  … --only att-tika        # 只做某一类：mula-att / att-tika / tika-tika
    note_align.py run  … --push --replace       # 同一句同一 note 已有对应时删旧重写
"""
import argparse
import datetime
import glob
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import _wp  # noqa: E402

SYSTEM = "你是巴利语注释书（义注、复注）的研究者，精通巴利语与现代汉语。只输出要求的 JSONL。"
MAX_WORKERS = 8          # 本机无 swap，并发不超过 8
_LOCK = threading.Lock()
SID_RE = re.compile(r"\{\{(\d+-\d+-\d+-\d+)\}\}")
KIND = {("mula", "att"): "mula-att", ("att", "tika"): "att-tika", ("mula", "tika"): "mula-tika",
        ("tika", "tika"): "tika-tika"}
CN = {"mula": "根本", "att": "义注", "tika": "复注"}


# ── 层次与配对 ──────────────────────────────────────────────────────────
def layer_of(tags):
    """书目 tags → (大层, 细类)。细类区分 mūlaṭīkā / anuṭīkā，配对要用。"""
    t = set(tags or [])
    if "anuṭīkā" in t:
        return "tika", "anutika"
    if "mūlaṭīkā" in t:
        return "tika", "mulatika"
    if "ṭīkā" in t:
        return "tika", "tika"
    if "aṭṭhakathā" in t:
        return "att", "att"
    if t & {"mūla", "pāḷi"}:
        return "mula", "mula"
    return None, None


def works_of(book_name, cs):
    """这个 cs_para 下各层的作品：[{layer, sub, book, title, paras}]。"""
    out = []
    for r in _wp.jget("related-cs", book_name, str(cs), "--json"):
        layer, sub = layer_of(r.get("tags"))
        paras = sorted(int(p) for p in (r.get("para") or []))
        if layer and paras:
            out.append({"layer": layer, "sub": sub, "book": int(r["book"]),
                        "title": r.get("title") or "", "paras": paras})
    return out


def pairs_of(works):
    """[(父作品, 子作品)]。一对一次调用；同层有几部作品就各成一对。"""
    by = lambda sub: [w for w in works if w["sub"] == sub]  # noqa: E731
    mula, att, mt = by("mula"), by("att"), by("mulatika")
    out = [(m, a) for m in mula for a in att]
    for t in works:
        if t["layer"] != "tika":
            continue
        if t["sub"] == "anutika" and mt:
            parents = mt
        else:
            parents = att or mula
        out += [(p, t) for p in parents]
    return out


def pair_id(p, c):
    return f'{p["book"]}-{c["book"]}'


def pair_kind(p, c):
    return KIND.get((p["layer"], c["layer"]), f'{p["layer"]}-{c["layer"]}')


def units_of(a, base=None):
    """[(标签, [cs…], 合并后的作品)]：注释层（非根本）段落有交集的 cs 并成一个单元。"""
    allcs = [str(x) for x in _wp.jget("related-paras", a.book_name, "--json")]
    cache = os.path.join(base, "works.json") if base else None
    works = json.load(open(cache, encoding="utf-8")) if cache and os.path.exists(cache) else {}
    miss = [c for c in allcs if c not in works]
    if miss:
        def get(c):
            try:
                return c, works_of(a.book_name, c)
            except (Exception, SystemExit):
                return c, None
        with ThreadPoolExecutor(max_workers=min(getattr(a, "workers", 4), MAX_WORKERS)) as ex:
            got = dict(ex.map(get, miss))
        bad = [c for c in miss if got[c] is None]
        if bad:
            sys.exit(f"related-cs 取不到：cs {','.join(bad[:20])}；并组要全书齐全，重跑即可")
        works.update(got)
        if cache:
            os.makedirs(base, exist_ok=True)
            with open(cache, "w", encoding="utf-8") as fh:
                json.dump(works, fh, ensure_ascii=False)
    root = {c: c for c in allcs}

    def find(c):
        while root[c] != c:
            root[c] = root[root[c]]
            c = root[c]
        return c
    owner = {}
    for c in allcs:
        for w in works[c]:
            if w["sub"] == "mula":
                continue
            for p in w["paras"]:
                o = owner.setdefault((w["book"], p), c)
                if find(o) != find(c):
                    root[find(c)] = find(o)
    groups = {}
    for c in allcs:
        groups.setdefault(find(c), []).append(c)
    out = []
    for g in groups.values():
        merged = {}
        for c in g:
            for w in works[c]:
                m = merged.setdefault(w["book"], {**w, "paras": []})
                m["paras"] = sorted(set(m["paras"]) | set(w["paras"]))
        out.append(("+".join(g), g, list(merged.values())))
    return out


def merged_ctx(a, group):
    """一个单元的素材：各 cs 的 note-context 按书合并，句子按 sid 去重、按坐标排序。"""
    by = {}
    for c in group:
        ctx = _wp.jget("note-context", a.book_name, str(c), "--channel", a.channel, "--json")
        for layer in ctx.get("layers") or []:
            m = by.setdefault(int(layer["book"]), {**layer, "sentences": {}})
            for st in layer["sentences"]:
                m["sentences"].setdefault(st["sid"], st)
    for m in by.values():
        m["sentences"] = sorted(m["sentences"].values(), key=lambda st: sid_key(st["sid"]))
    return {"layers": list(by.values())}


# ── 取素材 ──────────────────────────────────────────────────────────────
def sentences(ctx, book):
    for layer in ctx.get("layers") or []:
        if int(layer["book"]) == int(book):
            return layer["sentences"]
    return []


def sid_key(sid):
    return tuple(int(x) for x in sid.split("-"))


def title_sentence(book, first_para, channel):
    """规则 3：父层第一段若是本章第一个正文段，返回本章标题句 {sid, translation}，否则 None。"""
    rows = {r["paragraph"]: r for r in _wp.paras(book)}
    prev = rows.get(first_para - 1)
    if not prev or prev.get("level", 100) >= 100:
        return None
    got = _wp.jget("get", f"{book}:{first_para - 1}", "--channel", channel, "--json")
    for r in got if isinstance(got, list) else got.get("rows") or []:
        ch = r.get("channel") or {}
        if (ch.get("id") or ch.get("uid") or r.get("channel_uid")) == channel and r.get("content"):
            return {"sid": f'{r["book"]}-{r["paragraph"]}-{r["word_start"]}-{r["word_end"]}',
                    "translation": r["content"]}
    return None


def chunks(sents, budget):
    """子层按段累加到上限就切；一段不拆。"""
    out, cur, n, last = [], [], 0, None
    for s in sents:
        para = sid_key(s["sid"])[1]
        size = len(s.get("pali") or "")
        if cur and para != last and n + size > budget:
            out.append(cur)
            cur, n = [], 0
        cur.append(s)
        n += size
        last = para
    if cur:
        out.append(cur)
    return out


# ── 提示词 ──────────────────────────────────────────────────────────────
def skill_rules():
    """commentary-align skill 第 2 节（做对应的规则），原文注入。"""
    hits = sorted(glob.glob(os.path.expanduser(
        "~/.claude/plugins/cache/wikipali/wikipali-workspace/*/skills/commentary-align/SKILL.md")))
    if not hits:
        sys.exit("找不到 wikipali-workspace 插件的 commentary-align skill；先安装 / 升级 wikipali 插件")
    text = open(hits[-1], encoding="utf-8").read()
    m = re.search(r"^### 2\..*?(?=^### 3\.)", text, re.S | re.M)
    if not m:
        sys.exit(f"{hits[-1]} 里没有「### 2.」一节，skill 结构变了，先核对")
    return m.group(0).strip()


def material(parent, child, psents, csents, title, carry):
    lines = [f'## 上一层（{CN[parent["layer"]]}）{parent["title"]}  book {parent["book"]}',
             "target 只能取这里的句子；quote_exact 逐字摘自「译」。", ""]
    for s in psents:
        lines.append(f'{{{{{s["sid"]}}}}}')
        lines.append(f'  巴利：{s.get("pali") or "（无）"}')
        lines.append(f'  译：{s["translation"] if s.get("translation") is not None else "（无译文，不能作 target）"}')
    lines += ["", f'## 下一层（{CN[child["layer"]]}）{child["title"]}  book {child["book"]}',
              "note 只能取这里的句子，每一句都要进某一条对应。", ""]
    for s in csents:
        lines.append(f'{{{{{s["sid"]}}}}}')
        lines.append(f'  巴利：{s.get("pali") or "（无）"}')
    lines.append("")
    if carry:
        lines += ["## 承接", "这是本段下一层的后续部分。第一个黑体之前的句子承接上一意群，上一意群的对应是：",
                  json.dumps(carry, ensure_ascii=False),
                  "把这些句子另写一条，target / quote_exact（及 quote_prefix / quote_suffix）与它相同。", ""]
    elif title:
        lines += ["## 规则 3", f'本段是本章第一个正文段，章节标题句是 {{{{{title["sid"]}}}}}（译：{title["translation"]}）。',
                  "第一个黑体之前的句子挂在它上面：target 取这一句，不给 quote_exact。", ""]
    else:
        lines += ["## 规则 3", "本段不是本章第一个正文段。第一个黑体之前的句子哪里都不挂，",
                  '单独写一行 {"unattached": ["句子坐标", …]} 列出来。', ""]
    lines += ["## 挂不上的句子",
              "两种情形不要硬挂，也不要用 ti 找词顶替，连同意群里的后续句子单独列出，可以写多行：",
              "- 整段没有任何黑体：",
              '  {"unattached": ["句子坐标", …], "kind": "nobold", "why": "一句话原因"}',
              "- 黑体所引的词不在上面给出的上一层句子里（上一层根本没有这个词，例如复注越过义注"
              "直接解释根本，常带 Pāḷiyaṃ；或这次给的上一层范围不含那一句）：",
              '  {"unattached": ["句子坐标", …], "kind": "noparent", "why": "一句话原因"}',
              "黑体词在上一层找得到的，一律照常挂，不要归到这里。", ""]
    lines += ["## 输出", "只输出 JSONL，一行一条对应，不要解释、不要代码块围栏：",
              '{"target": "上一层句子坐标", "note": ["下一层句子坐标", …], "quote_exact": "…"}']
    return "\n".join(lines)


def parse(text):
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


def call(prompt, cache, model):
    if os.path.exists(cache):
        try:
            d = json.load(open(cache, encoding="utf-8"))
            if d.get("text"):
                return d
        except Exception:
            pass
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    err = ""
    for t in range(3):
        t0 = time.time()
        with tempfile.TemporaryDirectory() as cwd:     # 空目录里跑：不带项目的 CLAUDE.md
            r = subprocess.run(["claude", "-p", "--model", model, "--tools", "",
                                "--output-format", "json", "--system-prompt", SYSTEM],
                               input=prompt, capture_output=True, text=True, cwd=cwd)
        try:
            j = json.loads(r.stdout)
            text = j.get("result") or ""
            if j.get("is_error") or not text.strip():
                raise ValueError(text[:300])
        except Exception as e:
            err = f"rc={r.returncode} {e} {r.stderr[:300]}"
            time.sleep(20 * (t + 1))
            continue
        d = {"text": text, "usage": j.get("usage", {}), "cost": j.get("total_cost_usd"),
             "secs": round(time.time() - t0, 1)}
        json.dump(d, open(cache, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        return d
    with open(cache + ".err", "w", encoding="utf-8") as f:
        f.write(err + "\n--- prompt ---\n" + prompt)
    return {"text": "", "error": err}


# ── 校验 ────────────────────────────────────────────────────────────────
def check(rows, psents, csents, title):
    """本地先验一遍（note-push 预检之前），返回 (合格的对应, 不挂的句子, 问题清单, 其中上一层没有被解释词的句子)。"""
    ptr = {s["sid"]: s.get("translation") for s in psents}
    if title:
        ptr[title["sid"]] = title["translation"]
    cset = {s["sid"] for s in csents}
    good, loose, bad, used, nopar = [], [], [], set(), []
    for r in rows:
        if "unattached" in r:
            xs = r["unattached"] if isinstance(r["unattached"], list) else [r["unattached"]]
            xs = [str(x).strip("{}") for x in xs]
            miss = [x for x in xs if x not in cset]
            if miss:
                bad.append(f"unattached 里 {miss} 不是下一层的句子")
            loose += [x for x in xs if x in cset]
            if r.get("kind") == "noparent":
                nopar += [x for x in xs if x in cset]
            continue
        tgt = str(r.get("target") or "").strip("{}")
        notes = r.get("note")
        notes = [str(x).strip("{}") for x in (notes if isinstance(notes, list) else [notes]) if x]
        q = r.get("quote_exact") or ""
        tag = f"{tgt} ← {notes[:2]}"
        if tgt not in ptr:
            bad.append(f"{tag}：target 不是上一层的句子")
            continue
        if ptr[tgt] is None:
            bad.append(f"{tag}：target 没有译文，挂不了")
            continue
        miss = [x for x in notes if x not in cset]
        if not notes or miss:
            bad.append(f"{tag}：note {miss or '为空'} 不是下一层的真实单句（不能写区间）")
            continue
        if not q:
            if not (title and tgt == title["sid"]):
                bad.append(f"{tag}：缺 quote_exact（只有挂章节标题句可以不给）")
                continue
        else:
            n = ptr[tgt].count(q)
            if n == 0:
                bad.append(f"{tag}：quote_exact「{q}」不在该句译文里，要逐字摘录：{ptr[tgt]}")
                continue
            if n > 1:
                pre, suf = r.get("quote_prefix") or "", r.get("quote_suffix") or ""
                hits = [m.start() for m in re.finditer(re.escape(q), ptr[tgt])
                        if ptr[tgt][:m.start()].endswith(pre)
                        and ptr[tgt][m.start() + len(q):].startswith(suf)]
                if len(hits) != 1:
                    bad.append(f"{tag}：quote_exact「{q}」在句中出现 {n} 次，给 quote_prefix / quote_suffix 消歧")
                    continue
        item = {"target": tgt, "note": notes}
        for k in ("quote_exact", "quote_prefix", "quote_suffix"):
            if r.get(k):
                item[k] = r[k]
        good.append(item)
        used.update(notes)
    lost = sorted(cset - used - set(loose), key=sid_key)
    if lost:
        bad.append(f"下一层有 {len(lost)} 句没进任何一条对应：{' '.join(lost)}")
    return good, loose, bad, nopar


# ── 一对 ────────────────────────────────────────────────────────────────
def audit(a, **rec):
    rec = {"step": "align", "book": a.book_name, "channel": a.channel, "project": a.project,
           "model": a.model, "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **rec}
    with _LOCK:
        with open(os.path.join(a.dir, "audit.log"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def done_keys(a):
    """台账里已 ok 且写入过、或确认无可挂（none）的 (cs, pair)。只算不写的 ok 不算完成。"""
    out, f = {}, os.path.join(a.dir, "audit.log")
    if os.path.exists(f):
        for line in open(f, encoding="utf-8"):
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("book") == a.book_name and r.get("pair"):
                key = (str(r.get("paragraph")), r["pair"])
                fin = (r.get("status") == "ok" and r.get("pushed")) or r.get("status") == "none"
                if fin:
                    out[key] = r
                else:
                    out.pop(key, None)
    return out


def readback(a, parent, child, title=None):
    """独立读回：父层这些段（连同规则 3 的标题段）上、content 引了子层这本书的 commentary 条数。"""
    n, runs = 0, []
    extra = [sid_key(title["sid"])[1]] if title else []
    for p in sorted(set(parent["paras"]) | set(extra)):
        if runs and p == runs[-1][1] + 1:
            runs[-1][1] = p
        else:
            runs.append([p, p])
    for lo, hi in runs:
        for d in _wp.jget("discuss-range", f'{parent["book"]}:{lo}', "--to", str(hi), "--channel",
                          a.channel, "--type", "commentary", "--all", "--json"):
            if any(s.startswith(f'{child["book"]}-') for s in SID_RE.findall(d.get("content") or "")):
                n += 1
    return n


def do_pair(a, rules, cs, parent, child, ctx, only=None):
    """做一对，返回 (结果, 上一层没有被解释词的句子)。`only` 给定时子层只取这几句（补挂）。"""
    pid, kind = pair_id(parent, child), pair_kind(parent, child)
    base = os.path.join(a.dir, "align", a.book_name)
    g = str(cs).split("+")                     # 并组太多时标签进文件名会超长：缩成 首-末xN
    tag = cs if len(str(cs)) <= 60 else f"{g[0]}-{g[-1]}x{len(g)}"
    psents, csents = sentences(ctx, parent["book"]), sentences(ctx, child["book"])
    if only is not None:
        csents = [s for s in csents if s["sid"] in set(only)]
    rec = {"paragraph": int(cs) if str(cs).isdigit() else cs, "pair": pid, "kind": kind}
    if not psents or not csents:
        audit(a, **rec, status="skip", message="有一层取不到句子")
        return "skip", []
    if not any(s.get("translation") for s in psents):
        audit(a, **rec, status="skip", message=f'上一层 {parent["book"]} 在该 channel 没有译文')
        return "skip", []
    title = None if only is not None else title_sentence(parent["book"], parent["paras"][0], a.channel)
    items, loose, problems, cost, carry, nopar = [], [], [], 0.0, None, []
    parts = chunks(csents, a.chunk_chars)
    for k, part in enumerate(parts, 1):
        prompt = rules + "\n\n" + material(parent, child, psents, part,
                                           title if k == 1 else None, carry)
        cache = os.path.join(base, "llm-cache", f"cs{tag}.{pid}.c{k}")
        good, lo, bad, npr = [], [], ["没有调用"], []
        for r in (1, 2):                       # 有问题就带着问题清单重做一次
            d = call(prompt, f"{cache}.r{r}.json", a.model)
            cost += d.get("cost") or 0
            if not d.get("text"):
                bad = [f'模型调用失败：{d.get("error", "")[:200]}']
                break
            good, lo, bad, npr = check(parse(d["text"]), psents, part, title if k == 1 else None)
            if not bad:
                break
            prompt += ("\n\n## 上一次输出的问题\n" + "\n".join(f"- {x}" for x in bad)
                       + "\n\n上一次的输出：\n" + d["text"] + "\n\n修正后重新输出完整的 JSONL。")
        if len(bad) == 1 and "没进任何一条对应" in bad[0] and good:
            # 重做一次模型仍漏掉的句子：按挂不上留白，不因此整对不写
            lo = lo + bad[0].split("：", 1)[1].split()
            bad = []
        items += good
        loose += lo
        nopar += npr
        problems += [f"块 {k}/{len(parts)}：{x}" for x in bad]
        if good:
            carry = {x: good[-1][x] for x in good[-1] if x != "note"}
    out = os.path.join(base, f"cs{tag}.{pid}.jsonl")
    os.makedirs(base, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        for it in items:
            f.write(json.dumps(it, ensure_ascii=False) + "\n")
    rec.update(items=len(items), unattached=loose, noparent=nopar, problems=problems, cost=round(cost, 4))
    if not items:                              # 全部挂不上（无黑体 / 父层不含被解释词）不算失败
        none = bool(loose) and not problems
        audit(a, **rec, status="none" if none else "fail", pushed=False)
        return ("none" if none else "fail"), nopar
    cmd = ["note-push", out, "--channel", a.channel] + (["--replace"] if a.replace else [])
    pre = _wp.run(cmd + ["--dry-run"], check=False, retries=2)
    m = re.search(r"可写 (\d+) 条，已存在跳过 (\d+) 条，有问题 (\d+) 条", pre.stdout)
    if not m:
        audit(a, **rec, status="fail", pushed=False, message=f"note-push 预检失败：{pre.stderr[:300]}")
        return "fail", nopar
    todo, exist, nbad = (int(x) for x in m.groups())
    rec.update(todo=todo, existing=exist)
    if nbad:
        rec["problems"] = problems + [x.strip() for x in pre.stdout.splitlines() if "✗" in x]
    if not a.push:
        audit(a, **rec, status="fail" if rec["problems"] else "ok", pushed=False)
        return "dry", nopar
    if rec["problems"]:                        # 有问题不写：写一半再补会留下重复
        audit(a, **rec, status="fail", pushed=False, message="有未解决的问题，未写入")
        return "fail", nopar
    w = _wp.run(cmd + ["-y"], check=False)     # 写入不自动重试
    written = w.stdout.count("已写入")
    back = readback(a, parent, child, title)
    ok = w.returncode == 0 and written == todo and back >= len(items)
    audit(a, **rec, status="ok" if ok else "fail", pushed=True, written=written, readback=back,
          message="" if ok else f"写入 {written}/{todo}，读回 {back} 条（应 ≥ {len(items)}）：{w.stderr[:200]}")
    return ("ok" if ok else "fail"), nopar


# ── 命令 ────────────────────────────────────────────────────────────────
def unit_list(a, base=None):
    """要做的单元；`--cs` 碰到单元里任何一个 cs 就整个单元都做。"""
    us = units_of(a, base)
    if not a.cs:
        return us
    want = set()
    for part in a.cs.split(","):
        lo, _, hi = part.partition("-")
        want.update(str(i) for i in range(int(lo), int(hi or lo) + 1))
    return [u for u in us if want & set(u[1])]


def wanted(a, p, c):
    return not a.only or pair_kind(p, c) in a.only.split(",")


def cmd_list(a):
    for cs, _, works in unit_list(a):
        ps = [(p, c) for p, c in pairs_of(works) if wanted(a, p, c)]
        print(f"cs {cs}: " + ("；".join(
            f'{pair_kind(p, c)} {p["book"]}←{c["book"]}（{c["title"]} {len(c["paras"])} 段）'
            for p, c in ps) or "无可对照"))


def cmd_run(a):
    a.dir = os.path.join(ROOT, "workspace", "projects", a.project)
    if not os.path.isdir(a.dir):
        sys.exit(f"项目目录不存在：{a.dir}")
    rules = skill_rules()
    done = set() if a.force else done_keys(a)
    stat = {}

    def say(cs, p, c, res, extra=""):
        with _LOCK:
            stat[res] = stat.get(res, 0) + 1
            print(f"  cs {cs} {pair_kind(p, c)} {pair_id(p, c)}{extra}: {res}", flush=True)

    def guarded(cs, p, c, ctx, only=None):
        try:
            return do_pair(a, rules, cs, p, c, ctx, only)
        except (Exception, SystemExit) as e:   # 一对出错不拖垮整批
            audit(a, paragraph=cs, pair=pair_id(p, c), status="fail", pushed=False,
                  message=f"{type(e).__name__}: {e}"[:300])
            return "fail", []

    def one(unit):
        cs, group, works = unit
        try:                                   # 取数失败（jget 重试用尽会 sys.exit）只废这一个单元
            mula = [w for w in works if w["sub"] == "mula"]
            fb_ok = bool(mula) and (not a.only or "mula-tika" in a.only.split(","))
            jobs = []                          # (父, 子, 主对要不要做, 已知的补挂句子)
            for p, c in pairs_of(works):
                if not wanted(a, p, c):
                    continue
                old = done.get((str(cs), pair_id(p, c)))
                fb = (fb_ok and c["layer"] == "tika" and p["layer"] != "mula"
                      and (str(cs), pair_id(mula[0], c)) not in done)
                if old is None:
                    jobs.append((p, c, True, None))
                elif fb and old.get("noparent"):
                    jobs.append((p, c, False, old["noparent"]))
            if not jobs:
                return
            ctx = merged_ctx(a, group)
        except (Exception, SystemExit) as e:
            audit(a, paragraph=cs, pair="?", status="fail", pushed=False,
                  message=f"取素材失败：{e}"[:300])
            with _LOCK:
                stat["fail"] = stat.get("fail", 0) + 1
                print(f"  cs {cs}: 取素材失败", flush=True)
            return
        for p, c, main, nopar in jobs:         # 一对一次调用，逐对做
            if main:
                res, nopar = guarded(cs, p, c, ctx)
                say(cs, p, c, res)
                if res not in ("ok", "none", "dry"):
                    continue                   # 主对没成，补挂等下次重跑
            # 补挂：上一层没有被解释词的复注句子，再单独对根本做一次
            if (nopar and fb_ok and c["layer"] == "tika" and p["layer"] != "mula"
                    and (str(cs), pair_id(mula[0], c)) not in done):
                res, _ = guarded(cs, mula[0], c, ctx, only=nopar)
                say(cs, mula[0], c, res, f"（补挂 {len(nopar)} 句）")

    with ThreadPoolExecutor(max_workers=min(a.workers, MAX_WORKERS)) as ex:
        list(ex.map(one, unit_list(a, os.path.join(a.dir, "align", a.book_name))))
    print("合计：" + "，".join(f"{k} {v}" for k, v in sorted(stat.items())) or "没有要做的")
    if not a.push:
        print("（没有 --push：只算了对应、跑了预检，未写入 WikiPali）")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("list", cmd_list), ("run", cmd_run)):
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)
        p.add_argument("--book-name", required=True, dest="book_name", help="CST 书名，如 mn1")
        p.add_argument("--cs", default="", help="cs_para 范围，如 17 或 1-50,80；不给是全书")
        p.add_argument("--only", default="", help="只做某类：mula-att,att-tika,tika-tika,mula-tika")
        if name == "run":
            p.add_argument("--project", required=True)
            p.add_argument("--channel", required=True)
            p.add_argument("--model", default="opus")
            p.add_argument("--chunk-chars", type=int, default=12000, dest="chunk_chars",
                           help="子层一次调用的巴利字符上限（按段切）")
            p.add_argument("--workers", type=int, default=4)
            p.add_argument("--push", action="store_true", help="预检无问题就写入 WikiPali")
            p.add_argument("--replace", action="store_true")
            p.add_argument("--force", action="store_true", help="台账里已完成的也重做")
    a = ap.parse_args()
    os.chdir(ROOT)
    a.fn(a)


if __name__ == "__main__":
    main()
