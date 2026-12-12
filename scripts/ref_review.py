#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用一个参考译本批量审译文（pali-ref-review skill 的执行层）。

    巴利 + 被审译文（逐句带坐标）+ 参考译文（整段） → claude -p → 逐句 JSONL

**默认只落本地，不写 WikiPali。** `push` 子命令目前只打印将要执行的 `wikipali discuss-add`
命令（dry-run），真正写入要等用户确认方案后再放开。

项目配置 `workspace/projects/<项目>/project.refreview.json`：

    {"channel": "<被审 channel uid>",
     "refs": {"my": {"uid": "…", "lang": "缅文"}, …},
     "model": "claude-opus-5-5", "chunk_chars": 6000, "runs": 2}

产物（都在项目目录下，按参考分开）：

    <ref>/results/<book>/<起>-<止>.jsonl    每句一行：结论、分数、issues（多次运行已合并）
    <ref>/llm-cache/<book>/<起>-<止>.r<k>.json   每次调用的原始输出与用量，重跑时直接复用
    <ref>/audit.log                          台账（JSONL），断点续跑靠结果文件是否存在

用法：
    ref_review.py scan   --project P --ref my                 # 各书的参考覆盖（按段抽样）
    ref_review.py run    --project P --ref my --book 93 [--paras 6-300] [--workers 6]
    ref_review.py report --project P --ref my [--book 93]
    ref_review.py push   --project P --ref my --book 93       # 只打印命令，不写入
"""
import argparse
import collections
import datetime
import glob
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
    return cfg


def audit(cfg, **rec):
    rec = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **rec}
    with _LOCK:
        os.makedirs(cfg["dir"], exist_ok=True)
        with open(os.path.join(cfg["dir"], "audit.log"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ── 取数与切 chunk ──────────────────────────────────────────────────────
def fetch(cfg, book, paras):
    """逐句对齐：[{id, para, pali, zh, ref}]。只保留有巴利的句子。"""
    rows = _wp.get_rows(book, paras, channels=[_wp.PALI_UID, cfg["channel"], cfg["ref_uid"]])
    by = {}
    for r in rows:
        cid = r["channel"]["id"]
        name = {_wp.PALI_UID: "pali", cfg["channel"]: "zh", cfg["ref_uid"]: "ref"}.get(cid)
        if name:
            by.setdefault((r["paragraph"], r["word_start"], r["word_end"]), {})[name] = _wp.plain(r)
    out = []
    for k in sorted(by):
        d = by[k]
        if d.get("pali"):
            out.append({"id": f"{book}-{k[0]}-{k[1]}-{k[2]}", "para": k[0], "pali": d["pali"],
                        "zh": d.get("zh", ""), "ref": d.get("ref", "")})
    return out


def plan(book, paras, budget):
    """按巴利字符数把段落切成 chunk（纯本地计算）。单段超限独立成块，执行时再按句拆。"""
    return _wp.chunk_paras(book, paras, budget=budget, max_paras=0)


def split_sents(sents, budget):
    """一个 chunk 的句子再按预算切（只有单段超限时才会切出多块）。"""
    out, cur, size = [], [], 0
    for s in sents:
        if cur and size + len(s["pali"]) > budget * 1.3 and s["para"] == cur[-1]["para"]:
            out.append(cur); cur, size = [], 0
        cur.append(s); size += len(s["pali"])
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


def material(sents, lang):
    """巴利与被审译文逐句带坐标；参考译文**整段**给出（句界不可靠，不逐句对）。"""
    paras = []
    for s in sents:
        if paras and paras[-1][0]["para"] == s["para"]:
            paras[-1].append(s)
        else:
            paras.append([s])
    L = []
    for p in paras:
        book = p[0]["id"].split("-")[0]
        L.append(f"## 段 {book}:{p[0]['para']}")
        L.append("【巴利与汉译，逐句】")
        for s in p:
            L += [f"[{s['id']}]", f"巴利：{s['pali']}", f"汉译：{s['zh'] or '（无）'}"]
        r = " ".join(s["ref"].strip() for s in p if s["ref"].strip())
        L += [f"【参考译文（{lang}），整段】", r or "（本段无参考译文）", ""]
    return "\n".join(L)


def build(tpl, std, sents, lang):
    return tpl.replace("{{LANG}}", lang).replace("{{STD}}", std).replace("{{MATERIAL}}", material(sents, lang))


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
    """多次运行合并：issue 取并集（同一处只留一条，级别取重的）。
    结论从严：有 issue 就是 err；否则取各次里最低的一档（alt < ref < same），
    每次都判 same 才是 same；noref 只在每次都是 noref 时成立。"""
    order = {"alt": 1, "ref": 2, "same": 3}
    out = {"id": runs[0]["id"], "diff": "", "issues": [], "votes": [r["v"] for r in runs]}
    for r in runs:
        for i in r["issues"]:
            for k in out["issues"]:
                a, b = i["at"], k["at"]
                if (a and b and a[0] < b[1] and b[0] < a[1]) or (not a and not b and i["title"] == k["title"]):
                    k["n"] += 1
                    if SEVS.index(i["sev"]) > SEVS.index(k["sev"]):
                        k.update({**i, "n": k["n"]})
                    break
            else:
                out["issues"].append({**i, "n": 1})
    if out["issues"]:
        out["v"] = "err"
        out["diff"] = next((r["diff"] for r in runs if r["v"] == "err" and r["diff"]), "")
    else:
        seen = [r for r in runs if r["v"] in order]
        low = min(seen, key=lambda r: order[r["v"]]) if seen else runs[0]
        out["v"], out["diff"] = low["v"], low["diff"]
    out["score"] = score(out)
    return out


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
        s = 30 if (i["sev"] == "error" and i["cat"] in SEVERE) else {"error": 50, "warning": 65, "suggestion": 70}[i["sev"]]
        base = min(base, s)
    return max(60 if base >= 60 else 10, base - 5 * (len(row["issues"]) - 1))


# ── run ─────────────────────────────────────────────────────────────────
def do_chunk(cfg, tpl, std, book, paras, runs, force):
    tag = f"{paras[0]}-{paras[-1]}"
    res = os.path.join(cfg["dir"], "results", str(book), tag + ".jsonl")
    if os.path.exists(res) and not force:
        return "cached", tag, {}
    sents = [s for s in fetch(cfg, book, paras) if s["zh"]]
    has_ref = sum(1 for s in sents if s["ref"])
    if not sents or not has_ref:
        audit(cfg, book=book, chunk=tag, state="skip", why="无译文" if not sents else "无参考", sents=len(sents))
        os.makedirs(os.path.dirname(res), exist_ok=True)
        open(res, "w").close()
        return "skip", tag, {}
    zh = {s["id"]: s["zh"] for s in sents}
    per = collections.defaultdict(list)
    st = collections.Counter()
    for part_no, part in enumerate(split_sents(sents, cfg["chunk_chars"])):
        prompt = build(tpl, std, part, cfg["ref_lang"])
        ids = [s["id"] for s in part]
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
                    per[row["id"]].append(clean(row, zh[row["id"]]))
    rows = [merge(per[s["id"]]) if per.get(s["id"]) else
            {"id": s["id"], "v": "missing", "diff": "", "issues": [], "votes": [], "score": None}
            for s in sents]
    os.makedirs(os.path.dirname(res), exist_ok=True)
    tmp = res + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, res)
    c = collections.Counter(r["v"] for r in rows)
    sev = collections.Counter(i["sev"] for r in rows for i in r["issues"])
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

    def one(c):
        try:
            return do_chunk(cfg, tpl, std, a.book, c, runs, a.force)
        except SystemExit as e:                     # _wp 读失败会 sys.exit；别让一个块拖垮整批
            audit(cfg, book=a.book, chunk=f"{c[0]}-{c[-1]}", state="fail", why=str(e)[:300])
            return "fail", f"{c[0]}-{c[-1]}", {}

    with ThreadPoolExecutor(workers) as ex:
        for state, tag, info in ex.map(one, chunks):
            tot[state] += 1
            if state != "cached":
                print(f"  [{state}] {a.book}:{tag}", dict(info.get("c", {})), dict(info.get("sev", {})), flush=True)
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
            sev[i["sev"]] += 1; cat[f"{i['sev']}/{i['cat']}"] += 1; noq += not i["at"]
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


def cmd_push(a):
    """**只打印**将要执行的命令。真正写入等用户确认后再放开。"""
    cfg = load_cfg(a.project, a.ref)
    method = f"ref-{a.ref}"
    n = 0
    for r in results(cfg, a.book):
        book, para, ws, we = r["id"].split("-")
        base = f"wikipali discuss-add {book}:{para} --channel {cfg['channel']} --words {ws}-{we}"
        if r["score"] is not None:
            print(f"{base} --type assessment --score {r['score']} --method {method} --content {r['v']!r}")
            n += 1
        for i in r["issues"]:
            q = f" --quote-exact {i['quote']!r}" if i["at"] else ""
            print(f"{base} --type issue --severity {i['sev']} --title {'[' + i['cat'] + '] ' + i['title']!r}{q}"
                  f"  # 正文四项：原文 / 译文 / 理由 / 建议修改为")
            n += 1
    print(f"# 共 {n} 条（dry-run，未写入）", file=sys.stderr)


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
        sents = fetch(cfg, b, samp)
        zp = {s["para"] for s in sents if s["zh"]}; rp = {s["para"] for s in sents if s["ref"]}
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
    a = ap.parse_args()
    {"scan": cmd_scan, "run": cmd_run, "report": cmd_report, "push": cmd_push}[a.cmd](a)


if __name__ == "__main__":
    main()
