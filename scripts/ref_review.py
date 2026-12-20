#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用一个参考译本批量审译文（pali-ref-review skill 的执行层）。

    巴利 + 被审译文（逐句带坐标）+ 参考译文（整段） → claude -p → 逐句 JSONL

结果先落本地；`run --push` 每块审完就把结果写成 WikiPali 批注（issue + assessment），
`push` 不带 `--apply` 只打印将要写的内容。写入记台账 `<ref>/pushed/<book>.jsonl`，重跑不重复写。

项目配置 `workspace/projects/<项目>/project.refreview.json`：

    {"channel": "<被审 channel uid>",
     "refs": {"my": {"uid": "…", "lang": "缅文"}, …},          # 参考可带 "assess": false（只写 issue 不写评分）或 "fill"（别的参考已评分的句子不再评，只补没评过的）
     "model": "claude-opus-5-5", "chunk_chars": 6000, "runs": 2}

产物（都在项目目录下，按参考分开）：

    <ref>/results/<book>/<起>-<止>.jsonl    每句一行：结论、分数、issues（多次运行已合并）
    <ref>/llm-cache/<book>/<起>-<止>.r<k>.json   每次调用的原始输出与用量，重跑时直接复用
    <ref>/audit.log                          台账（JSONL），断点续跑靠结果文件是否存在

用法：
    ref_review.py scan   --project P --ref my                 # 各书的参考覆盖（按段抽样）
    ref_review.py run    --project P --ref my --book 93 [--paras 6-300] [--workers 6]
    ref_review.py report --project P --ref my [--book 93]
    ref_review.py run    … --push                             # 每块审完即写入 WikiPali
    ref_review.py push   --project P --ref my --book 93 [--apply]   # 补写 / 预览
"""
import argparse
import collections
import datetime
import glob
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import _wp  # noqa: E402

SKILL = os.path.join(ROOT, ".claude", "skills", "pali-ref-review")
SYSTEM = "你是巴利语佛典译文的审稿人，精通巴利语、缅文、泰文与现代汉语。只输出要求的内容。"
VERDICTS = {"same", "ref", "alt", "err", "noref"}
SEVS = ("suggestion", "warning", "error")
SEVERE = ("严重失真", "教理违背")
MAX_WORKERS = 8          # 本机无 swap，并发不超过 8
_LOCK = threading.Lock()


# ── 配置与路径 ──────────────────────────────────────────────────────────
def load_cfg(project, ref):
    d = os.path.join(ROOT, "workspace", "projects", project)
    f = os.path.join(d, "project.refreview.json")
    if not os.path.exists(f):
        sys.exit(f"缺少项目配置 {f}")
    cfg = json.load(open(f, encoding="utf-8"))
    if ref not in cfg["refs"]:
        sys.exit(f"参考 {ref!r} 不在配置里；可用：{', '.join(cfg['refs'])}")
    cfg["dir"] = os.path.join(d, ref)
    cfg["ref_uid"] = cfg["refs"][ref]["uid"]
    cfg["ref_lang"] = cfg["refs"][ref]["lang"]
    cfg["ref_name"] = ref
    cfg["ref_assess"] = cfg["refs"][ref].get("assess", True)   # false 不写评分；"fill" 只补别的参考没评过的句子（一句只留一条评分，免得盖掉）
    return cfg


def audit(cfg, **rec):
    rec = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **rec}
    with _LOCK:
        os.makedirs(cfg["dir"], exist_ok=True)
        with open(os.path.join(cfg["dir"], "audit.log"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ── 取数与切 chunk ──────────────────────────────────────────────────────
def fetch(cfg, book, paras):
    """按段取三样东西，**各带各的坐标，不做对应**：

        [{"para": n, "pali": [{ws, we, text}], "zh": [{id, uid, ws, we, text}], "ref": [{ws, we, text}]}]

    参考译文是别处导入的旧译本，句界与巴利不一致：几句并成一句（坐标跨句）、语序调换、
    省略重复段。程序按坐标替它配对一定会配错或丢内容（律藏 213 实测因此丢掉约四分之一句子的
    参考），所以这里只管原样取齐，谁对应谁交给 worker 判断。
    """
    rows = _wp.get_rows(book, paras, channels=[_wp.PALI_UID, cfg["channel"], cfg["ref_uid"]])
    names = {_wp.PALI_UID: "pali", cfg["channel"]: "zh", cfg["ref_uid"]: "ref"}
    by = {}
    for r in rows:
        name = names.get(r["channel"]["id"])
        text = _wp.plain(r)
        if not name or not text.strip():
            continue
        d = {"ws": r["word_start"], "we": r["word_end"], "text": text}
        if name == "zh":
            d["id"] = f"{book}-{r['paragraph']}-{r['word_start']}-{r['word_end']}"
            d["uid"] = r["id"]
        by.setdefault(r["paragraph"], {"pali": [], "zh": [], "ref": []})[name].append(d)
    out = []
    for p in sorted(by):
        d = by[p]
        for k in d:
            d[k].sort(key=lambda x: (x["ws"], x["we"]))
        if d["pali"]:
            out.append({"para": p, "book": book, **d})
    return out


def plan(book, paras, budget):
    """按巴利字符数把段落切成 chunk（纯本地计算）。单段超限独立成块，执行时再拆。"""
    return _wp.chunk_paras(book, paras, budget=budget, max_paras=0)


def _size(para):
    return sum(len(x["text"]) for x in para["pali"])


def split_para(para, budget):
    """单段超限时按巴利句界切成几部分。汉译按起始词归入各部分；参考只要与该部分的词范围
    有重叠就带上（跨切点的参考两边都给，宁可重复不可缺）。"""
    if _size(para) <= budget * 1.3:
        return [para]
    cuts, cur, size = [], [], 0
    for x in para["pali"]:
        if cur and size + len(x["text"]) > budget:
            cuts.append(cur); cur, size = [], 0
        cur.append(x); size += len(x["text"])
    if cur:
        cuts.append(cur)
    out = []
    for n, c in enumerate(cuts):
        lo = c[0]["ws"] if n else 0
        hi = c[-1]["we"] if n < len(cuts) - 1 else 10 ** 9
        out.append({"para": para["para"], "book": para["book"], "part": (n + 1, len(cuts)), "pali": c,
                    "zh": [x for x in para["zh"] if lo <= x["ws"] <= hi],
                    "ref": [x for x in para["ref"] if x["ws"] <= hi and lo <= x["we"]]})
    return out


def parts(paras, budget):
    """一个 chunk 的段落装成若干次调用：通常就是一次；有超限的单段才会多次。"""
    out, cur, size = [], [], 0
    for u in (u for p in paras for u in split_para(p, budget)):
        if cur and size + _size(u) > budget * 1.3:
            out.append(cur); cur, size = [], 0
        cur.append(u); size += _size(u)
    if cur:
        out.append(cur)
    return out


# ── 提示词 ──────────────────────────────────────────────────────────────
def _body(path):
    t = open(path, encoding="utf-8").read()
    if t.startswith("---"):
        t = t.split("---", 2)[2]
    return t.lstrip("\n")


def load_method(project, method="default"):
    p = os.path.join(ROOT, "workspace", "projects", project, "methods", method, "ref-review.md")
    if not os.path.exists(p):
        p = os.path.join(SKILL, "methods", "default", "ref-review.md")
    return _body(p), _body(os.path.join(SKILL, "references", "grading.md"))


def material(paras, lang):
    """按段给全三样：巴利、被审译文、参考译文，各带各的坐标，不替 worker 配对。"""
    L = []
    for p in paras:
        part = f"（本段过长，这是第 {p['part'][0]}/{p['part'][1]} 部分）" if p.get("part") else ""
        L.append(f"## 段 {p['book']}:{p['para']}{part}")
        L.append("【巴利原文】")
        L += [f"[{x['ws']}-{x['we']}] {x['text']}" for x in p["pali"]]
        L.append("【汉译（被审）】")
        L += [f"[{x['id']}] {x['text']}" for x in p["zh"]] or ["（本段无汉译）"]
        L.append(f"【参考译文（{lang}）】")
        L += [f"[{x['ws']}-{x['we']}] {x['text']}" for x in p["ref"]] or ["（本段无参考译文）"]
        L.append("")
    return "\n".join(L)


def build(tpl, std, paras, lang):
    return tpl.replace("{{LANG}}", lang).replace("{{STD}}", std).replace("{{MATERIAL}}", material(paras, lang))


# ── 调 worker ───────────────────────────────────────────────────────────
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


def call(prompt, cache, model, want_ids, tries=3):
    """一次调用，带缓存与校验。坐标不齐就重试；最后一次仍不齐也收下（缺的句子记为 missing）。"""
    if os.path.exists(cache):
        try:
            d = json.load(open(cache, encoding="utf-8"))
            if d.get("text"):
                return d
        except Exception:
            pass
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    best, err = None, ""
    for t in range(tries):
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
        got = {x.get("id") for x in parse(text)}
        d = {"text": text, "usage": j.get("usage", {}), "cost": j.get("total_cost_usd"),
             "secs": round(time.time() - t0, 1), "missing": len(set(want_ids) - got)}
        if best is None or d["missing"] < best["missing"]:
            best = d
        if d["missing"] == 0:
            break
    if best is None:
        with open(cache + ".err", "w", encoding="utf-8") as f:
            f.write(err + "\n--- prompt ---\n" + prompt)
        return {"text": "", "error": err}
    json.dump(best, open(cache, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return best


# ── 校验、合并、打分 ────────────────────────────────────────────────────
def clean(row, zh):
    """校验一行：结论合法、issue 字段齐、quote 能在译文里逐字找到。"""
    v = row.get("v") if row.get("v") in VERDICTS else "noref"
    issues = []
    for i in row.get("issues") or []:
        if not isinstance(i, dict) or i.get("sev") not in SEVS or not i.get("title"):
            continue
        q = i.get("quote") or ""
        p = zh.find(q) if q else -1
        issues.append({**{k: i.get(k, "") for k in ("sev", "cat", "title", "quote", "pali", "reason", "fix")},
                       "at": [p, p + len(q)] if p >= 0 else None})
    if issues:
        v = "err"
    elif v == "err":
        v = "alt"                       # 说有问题却没给出 issue：不采信
    return {"id": row["id"], "v": v, "diff": row.get("diff", ""), "issues": issues}


def merge(runs):
    """多次运行合并。

    issue 取并集。不同遍在**同一处**（译文上的位置有重叠）报出的算同一个问题：最早一遍的那条
    作主条原样保留，后面各遍的挂在它的 `more` 里（写入时作为跟帖），`top` 是其中最重的级别。
    结论从严：有 issue 就是 err；否则取各遍里最低的一档（alt < ref < same），每遍都判 same
    才是 same；noref 不参与，只在每遍都是 noref 时成立。
    """
    order = {"alt": 1, "ref": 2, "same": 3}
    out = {"id": runs[0]["id"], "diff": "", "issues": [], "votes": [r["v"] for r in runs]}
    for r in runs:
        for i in r["issues"]:
            for k in out["issues"]:
                a, b = i["at"], k["at"]
                seen = {k.get("run")} | {m.get("run") for m in k["more"]}
                if i.get("run") not in seen and (
                        (a and b and a[0] < b[1] and b[0] < a[1]) or (not a and not b and i["title"] == k["title"])):
                    k["more"].append(i)
                    k["n"] += 1
                    if SEVS.index(i["sev"]) > SEVS.index(k["top"]):
                        k["top"] = i["sev"]
                    break
            else:
                out["issues"].append({**i, "n": 1, "top": i["sev"], "more": []})
    if out["issues"]:
        out["v"] = "err"
        out["diff"] = next((r["diff"] for r in reversed(runs) if r["v"] == "err" and r["diff"]), "")
    else:
        seen = [r for r in runs if r["v"] in order]
        low = min(seen, key=lambda r: order[r["v"]]) if seen else runs[0]
        out["v"], out["diff"] = low["v"], low["diff"]
    out["score"] = score(out)
    return out


def top(i):
    """一条（合并后的）issue 的最终级别。"""
    return i.get("top") or i["sev"]


def severe(i):
    return any(x["sev"] == "error" and x["cat"] in SEVERE for x in [i, *i.get("more", [])])


def score(row):
    """分数按结论与 issue 算，不让模型自己给。noref 不打分。

    档位对着阅读器的对勾颜色：95 确认无误 / 90 有差异但译文对 / 75 两解皆通 /
    60–70 有 suggestion 或 warning / 50 以下有 error。每多一条 issue 减 5，但不跨档：
    只有 suggestion、warning 的句子最低 60，有 error 的最低 10。
    """
    v = row["v"]
    if v == "noref":
        return None
    if v != "err":
        return {"same": 95, "ref": 90, "alt": 75}[v]
    base = 70
    for i in row["issues"]:
        s = 30 if severe(i) else {"error": 50, "warning": 65, "suggestion": 70}[top(i)]
        base = min(base, s)
    return max(60 if base >= 60 else 10, base - 5 * (len(row["issues"]) - 1))


# ── run ─────────────────────────────────────────────────────────────────
def do_chunk(cfg, tpl, std, book, paras, runs, force):
    tag = f"{paras[0]}-{paras[-1]}"
    res = os.path.join(cfg["dir"], "results", str(book), tag + ".jsonl")
    if os.path.exists(res) and not force:
        return "cached", tag, {}
    data = fetch(cfg, book, paras)
    sents = [x for p in data for x in p["zh"]]
    has_ref = sum(1 for p in data if p["ref"] and p["zh"])
    if not sents or not has_ref:
        audit(cfg, book=book, chunk=tag, state="skip", why="无译文" if not sents else "无参考", sents=len(sents))
        os.makedirs(os.path.dirname(res), exist_ok=True)
        open(res, "w").close()
        return "skip", tag, {}
    zh = {s["id"]: s["text"] for s in sents}
    per = collections.defaultdict(list)
    st = collections.Counter()
    for part_no, part in enumerate(parts([p for p in data if p["zh"]], cfg["chunk_chars"])):
        prompt = build(tpl, std, part, cfg["ref_lang"])
        ids = [x["id"] for p in part for x in p["zh"]]
        for k in range(runs):
            cache = os.path.join(cfg["dir"], "llm-cache", str(book), f"{tag}.p{part_no}.r{k}.json")
            d = call(prompt, cache, cfg["model"], ids)
            if not d.get("text"):
                audit(cfg, book=book, chunk=tag, state="fail", why=d.get("error", "")[:300])
                return "fail", tag, {}
            st["cost"] += d.get("cost") or 0
            st["secs"] += d.get("secs") or 0
            st["missing"] += d.get("missing", 0)
            for row in parse(d["text"]):
                if row.get("id") in zh:
                    c = clean(row, zh[row["id"]])
                    for i in c["issues"]:
                        i["run"] = k
                    per[row["id"]].append(c)
    rows = [{**(merge(per[s["id"]]) if per.get(s["id"]) else
               {"id": s["id"], "v": "missing", "diff": "", "issues": [], "votes": [], "score": None}),
             "uid": s["uid"]}
            for s in sents]
    os.makedirs(os.path.dirname(res), exist_ok=True)
    tmp = res + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, res)
    c = collections.Counter(r["v"] for r in rows)
    sev = collections.Counter(top(i) for r in rows for i in r["issues"])
    noq = sum(1 for r in rows for i in r["issues"] if not i["at"])
    audit(cfg, book=book, chunk=tag, state="done", sents=len(rows), verdicts=dict(c), issues=dict(sev),
          quote_miss=noq, missing=c["missing"], cost=round(st["cost"], 3), secs=round(st["secs"]))
    return "done", tag, {"c": c, "sev": sev}


def cmd_run(a):
    cfg = load_cfg(a.project, a.ref)
    if a.model:
        cfg["model"] = a.model
    if not cfg.get("model"):
        sys.exit("缺少模型：配置里写 model 或传 --model")
    if a.chunk_chars:
        cfg["chunk_chars"] = a.chunk_chars
    runs = a.runs or cfg.get("runs", 2)
    workers = min(a.workers, MAX_WORKERS)
    os.chdir(ROOT)
    tpl, std = load_method(a.project, a.method)
    chars = _wp.para_chars(a.book)
    paras = _wp.parse_paras(a.paras) if a.paras else sorted(chars)
    chunks = plan(a.book, paras, cfg["chunk_chars"])
    if a.limit:
        chunks = chunks[:a.limit]
    print(f"book {a.book}：{len(chunks)} 个 chunk，每块 ≈{cfg['chunk_chars']} 巴利字符，每块跑 {runs} 次，"
          f"并发 {workers}，模型 {cfg['model']}，参考 {a.ref}（{cfg['ref_lang']}）")
    if a.dry_run:
        for c in chunks:
            print(f"  {c[0]}-{c[-1]}  {sum(chars.get(p, 0) for p in c)} 字符")
        return
    tot = collections.Counter()

    if a.push:
        ensure_identity(cfg)

    def one(c):
        try:
            state, tag, info = do_chunk(cfg, tpl, std, a.book, c, runs, a.force)
        except SystemExit as e:                     # _wp 读失败会 sys.exit；别让一个块拖垮整批
            audit(cfg, book=a.book, chunk=f"{c[0]}-{c[-1]}", state="fail", why=str(e)[:300])
            return "fail", f"{c[0]}-{c[-1]}", {}
        if a.push and state in ("done", "cached"):
            f = os.path.join(cfg["dir"], "results", str(a.book), tag + ".jsonl")
            rows = [json.loads(x) for x in open(f, encoding="utf-8") if x.strip()]
            info = {**info, "push": dict(push_rows(cfg, a.book, rows, apply=True))}
            if state == "cached" and any(v for k, v in info["push"].items() if k != "skip"):
                state = "pushed"
        return state, tag, info

    with ThreadPoolExecutor(workers) as ex:
        for state, tag, info in ex.map(one, chunks):
            tot[state] += 1
            if state != "cached":
                print(f"  [{state}] {a.book}:{tag}", dict(info.get("c", {})), dict(info.get("sev", {})),
                      info.get("push", ""), flush=True)
    print("完成：", dict(tot))
    if tot["fail"]:
        sys.exit(1)


# ── report / push / scan ────────────────────────────────────────────────
def results(cfg, book=None):
    for f in sorted(glob.glob(os.path.join(cfg["dir"], "results", str(book or "*"), "*.jsonl"))):
        for line in open(f, encoding="utf-8"):
            if line.strip():
                yield json.loads(line)


def cmd_report(a):
    cfg = load_cfg(a.project, a.ref)
    c = collections.Counter(); sev = collections.Counter(); cat = collections.Counter(); noq = 0
    for r in results(cfg, a.book):
        c[r["v"]] += 1
        for i in r["issues"]:
            sev[top(i)] += 1; cat[f"{top(i)}/{i['cat']}"] += 1; noq += not i["at"]
    n = sum(c.values())
    if not n:
        print("没有结果"); return
    print(f"参考 {a.ref}  句子 {n}")
    for k in ("same", "ref", "alt", "err", "noref", "missing"):
        print(f"  {k:<8} {c[k]:>7}  {c[k] / n:.1%}")
    print(f"issue：error {sev['error']}  warning {sev['warning']}  suggestion {sev['suggestion']}"
          f"（quote 对不上 {noq}）")
    for k, v in cat.most_common(20):
        print(f"  {k:<24} {v}")


VERDICT_TEXT = {
    "same": "与{lang}参考译文意思相同。",
    "ref": "与{lang}参考译文有出入，对照巴利原文汉译无误。",
    "alt": "与{lang}参考译文有出入，巴利两解皆通，待人工确认。",
}
_PUSH_LOCK = threading.Lock()
_WARM = {"done": False, "lock": threading.Lock()}


class _NoLock:
    def __enter__(self): return self
    def __exit__(self, *a): return False


_NOLOCK = _NoLock()


def method_name(cfg):
    return f"ref-{cfg['ref_name']}"                 # assessment 的方法名（≤16 位）


def ensure_identity(cfg):
    """写入前把署名身份对准 worker 模型：editor = 授权人，co_editor = 这个模型。"""
    name = cfg["model"].split("[")[0]
    r = subprocess.run([_wp._exe(), "ensure-model", "--name", name, "--model", cfg["model"]],
                       capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"ensure-model 失败：{r.stderr.strip()[:300]}")
    print(f"署名身份：{name}")


def _md(t):
    return (t or "").replace("`", "")              # 批注正文里不用反引号


def issue_body(cfg, i):
    q = f"「{_md(i['quote'])}」" if i.get("quote") else "（整句）"
    return "\n".join([
        f"1. **原文**：*{_md(i.get('pali'))}*",
        f"2. **译文**：{q}",
        f"3. **理由**：{_md(i.get('reason'))}",
        f"4. **建议修改为**：「{_md(i.get('fix'))}」",
        "",
        f"（参考译文审稿 {method_name(cfg)}：对照{cfg['ref_lang']}参考译文，参考 channel：{cfg['ref_uid']}）",
    ])


def assessment_body(cfg, r):
    if r["v"] == "err":
        c = collections.Counter(top(i) for i in r["issues"])
        head = (f"有 {len(r['issues'])} 处问题（" +
                "、".join(f"{k} {c[k]}" for k in ("error", "warning", "suggestion") if c[k]) + "），见本句 issue。")
    else:
        head = VERDICT_TEXT[r["v"]].format(lang=cfg["ref_lang"])
    diff = _md(r.get("diff"))
    return (head + (f"\n\n差异：{diff}" if diff and r["v"] != "same" else "") +
            f"\n\n（参考 channel：{cfg['ref_uid']}）")


def reply_body(cfg, i, base):
    lines = [f"再审一遍，同一处仍报出问题：**[{_md(i['cat'])}] {_md(i['title'])}**（{i['sev']}）", "",
             issue_body(cfg, i)]
    if SEVS.index(i["sev"]) > SEVS.index(base["sev"]):
        lines.insert(1, f"级别由 {base['sev']} 调为 {i['sev']}。")
    return "\n".join(lines)


def issue_key(sid, i):
    return f"{sid}|issue|{i['sev']}|{i['title']}|{i.get('quote', '')}"


def items(cfg, r):
    """一句要写的批注，按顺序：[(动作, 台账键, 内容)]。

    add    新建 issue / assessment，内容是 discuss-add 的参数（几种锚定方式，依次试）
    reply  同一处后一遍报出的问题，跟在主条下面；内容是 (主条的键, 正文)
    sev    后一遍定级更重时把主条的级别调上去（正文不动）；内容是 (主条的键, 级别)
    """
    out = []
    target = ["--sent", r["uid"]] if r.get("uid") else None
    if not target:
        book, para, ws, we = r["id"].split("-")
        target = [f"{book}:{para}", "--channel", cfg["channel"], "--words", f"{ws}-{we}"]
    for i in r["issues"]:
        base = [*target, "--type", "issue", "--severity", i["sev"],
                "--title", f"[{i['cat']}] {i['title']}"[:200], "--content", issue_body(cfg, i)]
        tries = [base]                               # 锚定不上就退一步：位置 → 只给摘录 → 挂整句
        if i.get("at"):
            q = ["--quote-exact", i["quote"]]
            tries = [base + q + ["--pos-start", str(i["at"][0]), "--pos-end", str(i["at"][1])], base + q, base]
        bk = issue_key(r["id"], i)
        out.append(("add", bk, tries))
        for m in i.get("more", []):
            out.append(("reply", f"{r['id']}|reply|{m.get('run')}|{m['title']}|{m.get('quote', '')}",
                        (bk, reply_body(cfg, m, i))))
        if top(i) != i["sev"]:
            out.append(("sev", f"{bk}|sev|{top(i)}", (bk, top(i))))
    if r.get("score") is not None and cfg.get("ref_assess", True):
        body = assessment_body(cfg, r)
        out.append(("add", f"{r['id']}|assessment",
                    [[*target, "--type", "assessment", "--score", str(r["score"]),
                      "--method", method_name(cfg), "--content", body]]))
    return out


def ledger_path(cfg, book):
    return os.path.join(cfg["dir"], "pushed", f"{book}.jsonl")


def ledger(cfg, book):
    f = ledger_path(cfg, book)
    done = {}
    if os.path.exists(f):
        for x in open(f, encoding="utf-8"):
            if x.strip():
                d = json.loads(x)
                done[d["key"]] = d
    return done


def _sum(args):
    """assessment 的内容指纹：分数或理由变了才重写（同一句再写是覆盖）。"""
    return hashlib.md5("\x00".join(args[2:]).encode()).hexdigest()[:12]


def wp_write(cfg, book, key, cmds, extra=None):
    """执行一条写入（cmds 里几种写法依次试，成了就停），记台账。返回台账条目或 None。"""
    out = ""
    for n, cmd in enumerate(cmds):
        r = subprocess.run([_wp._exe(), *cmd, "-y"], capture_output=True, text=True)
        out = r.stdout + r.stderr
        rid = next((x.split("：", 1)[1].strip() for x in out.splitlines() if x.startswith("已提交：")), "")
        if not r.returncode and rid:
            sig = next((x.split("：", 1)[1].strip() for x in out.splitlines() if x.startswith("署名核对：")), "")
            rec = {"key": key, "id": rid, "sig": sig, **(extra or {}), **({"fallback": n} if n else {}),
                   "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
            with _PUSH_LOCK:
                os.makedirs(os.path.dirname(ledger_path(cfg, book)), exist_ok=True)
                with open(ledger_path(cfg, book), "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            return rec
    audit(cfg, book=book, state="push-fail", key=key, why=out.strip()[-300:])
    return None


def push_rows(cfg, book, rows, apply):
    """把一块的结果写成批注。台账里已有的跳过（assessment 看内容指纹，变了就覆盖）；
    写入不自动重试，失败记台账，下次补写。"""
    done = ledger(cfg, book)
    scored = set()                                   # assess="fill"：别的参考已评过分的句子，不再评
    if cfg.get("ref_assess") == "fill":
        for f in glob.glob(os.path.join(os.path.dirname(cfg["dir"]), "*", "pushed", f"{book}.jsonl")):
            if os.path.dirname(os.path.dirname(f)) != cfg["dir"]:
                for x in open(f, encoding="utf-8"):
                    if x.strip():
                        k = json.loads(x)["key"]
                        if k.endswith("|assessment"):
                            scored.add(k)
    c = collections.Counter()
    for r in rows:
        if r["v"] == "missing":
            continue
        for act, key, body in items(cfg, r):
            if key in scored:
                continue
            extra = None
            if act == "add":
                cmds = [["discuss-add", *t] for t in body]
                if key.endswith("|assessment"):
                    extra = {"sum": _sum(body[0]), "score": r["score"]}
                    if done.get(key, {}).get("sum") == extra["sum"]:
                        c["skip"] += 1
                        continue
                elif key in done:
                    c["skip"] += 1
                    continue
            else:
                if key in done:
                    c["skip"] += 1
                    continue
                base = done.get(body[0])
                if not base:                         # 主条没写成，跟帖无处可挂
                    c["fail"] += 1 if apply else 0
                    continue
                cmds = [["discuss-reply", base["id"], "--content", body[1]]] if act == "reply" else \
                       [["discuss-edit", base["id"], "--severity", body[1]]]
            kind = "assess" if extra else {"add": "issue", "reply": "reply", "sev": "sev"}[act]
            if not apply:
                print("wikipali " + " ".join(repr(x) if " " in x or "\n" in x else x for x in cmds[0]))
                c[kind] += 1
                done[key] = {"id": "<dry>"}
                continue
            with (_WARM["lock"] if not _WARM["done"] else _NOLOCK):   # 第一次写入单独做：签授权会写凭据文件
                rec = wp_write(cfg, book, key, cmds, extra)
                _WARM["done"] = _WARM["done"] or bool(rec)
            if rec:
                done[key] = rec
                c[kind] += 1
            else:
                c["fail"] += 1
    return c


def cmd_push(a):
    cfg = load_cfg(a.project, a.ref)
    if a.model:
        cfg["model"] = a.model
    if a.apply:
        ensure_identity(cfg)
    c = push_rows(cfg, a.book, list(results(cfg, a.book)), apply=a.apply)
    print(f"# {dict(c)}" + ("" if a.apply else "（未写入；加 --apply 写入）"), file=sys.stderr)
    if c["fail"]:
        sys.exit(1)


def cmd_scan(a):
    """各书的参考覆盖：每本书等距抽 20 段，看被审译文与参考各有几段有内容。"""
    cfg = load_cfg(a.project, a.ref)
    os.chdir(ROOT)
    books = sorted({b["book"] for b in _wp.all_books()})
    out = []
    for b in books:
        chars = _wp.para_chars(b)
        ps = [p for p in sorted(chars) if chars[p] > 40]
        if not ps:
            continue
        samp = ps[::max(1, len(ps) // 20)][:20]
        data = fetch(cfg, b, samp)
        zp = {p["para"] for p in data if p["zh"]}; rp = {p["para"] for p in data if p["ref"]}
        tot = sum(chars.values())
        out.append({"book": b, "chars": tot, "sample": len(samp), "zh": len(zp), "ref": len(rp)})
        if rp:
            print(f"book {b:>3}  {tot:>8} 字符  抽 {len(samp)} 段：译文 {len(zp)}  参考 {len(rp)}", flush=True)
    os.makedirs(cfg["dir"], exist_ok=True)
    json.dump(out, open(os.path.join(cfg["dir"], "coverage.json"), "w"), ensure_ascii=False, indent=1)
    cov = [x for x in out if x["ref"] and x["zh"]]
    est = sum(x["chars"] * x["ref"] / x["sample"] for x in cov)
    print(f"有参考的书 {len(cov)} 本，估计可审约 {est / 1e6:.1f} 百万巴利字符 ≈ {est / cfg['chunk_chars']:.0f} 个 chunk")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("scan", "run", "report", "push"):
        p = sub.add_parser(name)
        p.add_argument("--project", required=True)
        p.add_argument("--ref", required=True)
        if name != "scan":
            p.add_argument("--book", type=int, required=name != "report")
        if name == "run":
            p.add_argument("--paras"); p.add_argument("--model"); p.add_argument("--method", default="default")
            p.add_argument("--chunk-chars", type=int); p.add_argument("--runs", type=int)
            p.add_argument("--workers", type=int, default=6); p.add_argument("--limit", type=int)
            p.add_argument("--force", action="store_true"); p.add_argument("--dry-run", action="store_true")
            p.add_argument("--push", action="store_true", help="每块审完即写入 WikiPali")
        if name == "push":
            p.add_argument("--apply", action="store_true"); p.add_argument("--model")
    a = ap.parse_args()
    {"scan": cmd_scan, "run": cmd_run, "report": cmd_report, "push": cmd_push}[a.cmd](a)


if __name__ == "__main__":
    main()
