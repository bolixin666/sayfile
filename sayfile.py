# -*- coding: utf-8 -*-
"""
SayFile · 说一句，就找到
本地 AI 文件搜索：把电脑里一堆文档读一遍，让本地模型给每个文件写一句人话说明，再建索引；
之后用大白话搜（"上个月那个讲辣椒的脚本"），它把文件翻出来，全程不联网、不上传。

用法：
  python sayfile.py build <文件夹> [--out out] [--limit 80] [--model xxx.gguf]
  python sayfile.py ui    [--out out] [--port 8765] [--model xxx.gguf]
"""
import argparse, csv, json, os, re, sys, time, zipfile, html, threading, webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web", "index.html")

TEXT_EXTS = {".txt", ".md", ".py", ".json", ".csv", ".log", ".html", ".htm", ".css", ".js",
             ".bat", ".sh", ".yaml", ".yml", ".ini", ".cfg", ".xml", ".sql", ".java", ".c", ".cpp"}
OFFICE_EXTS = {".docx", ".pptx", ".xlsx"}
ALL_EXTS = TEXT_EXTS | OFFICE_EXTS | {".pdf"}
SKIP_DIRS = {"node_modules", ".git", "__pycache__", "venv", ".venv", "out", "dist", ".idea", ".vscode", "sayfile_1230"}
MAX_BYTES = 400_000


# ---------------- 文本抽取 ----------------
def _xml_text(data: bytes) -> str:
    s = data.decode("utf-8", "ignore")
    s = re.sub(r"</w:p>|</a:p>|<w:br/>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\n{2,}", "\n", s)


def extract_text(path):
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in TEXT_EXTS:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                return f.read(6000)
        if ext in OFFICE_EXTS:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                if ext == ".docx":
                    return _xml_text(z.read("word/document.xml"))[:6000]
                if ext == ".pptx":
                    parts = sorted([n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)],
                                   key=lambda x: int(re.search(r"(\d+)", x).group(1)))
                    return "\n".join(_xml_text(z.read(p)) for p in parts)[:6000]
                if ext == ".xlsx":
                    return _xml_text(z.read("xl/sharedStrings.xml"))[:6000] if "xl/sharedStrings.xml" in names else ""
        if ext == ".pdf":
            try:
                from pypdf import PdfReader
                r = PdfReader(path)
                return "\n".join((p.extract_text() or "") for p in r.pages[:5])[:6000]
            except Exception:
                return ""
    except Exception:
        return ""
    return ""


# ---------------- 本地模型 ----------------
class LLM:
    def __init__(self, model_path=None):
        self.model_path = model_path
        self.llm = None
        if model_path and os.path.exists(model_path):
            from llama_cpp import Llama
            self.llm = Llama(model_path=model_path, n_ctx=4096, n_threads=8, verbose=False)

    @property
    def ok(self):
        return self.llm is not None

    def chat(self, system, user, max_tokens=120, temperature=0.2):
        if not self.llm:
            return ""
        out = self.llm.create_chat_completion(
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=max_tokens, temperature=temperature)
        return out["choices"][0]["message"]["content"].strip()


DEFAULT_MODEL_CANDIDATES = [
    os.environ.get("SAYFILE_MODEL", ""),
    r"D:\AI\models\qwen2.5-3b-instruct-q4_k_m.gguf",
]


def find_model(p):
    if p and os.path.exists(p):
        return p
    for c in DEFAULT_MODEL_CANDIDATES:
        if c and os.path.exists(c):
            return c
    return None


# ---------------- 建索引 ----------------
def scan(root, limit=80, exclude_self=True):
    found = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in fns:
            ext = os.path.splitext(fn)[1].lower()
            if ext not in ALL_EXTS:
                continue
            p = os.path.join(dp, fn)
            try:
                sz = os.path.getsize(p)
            except OSError:
                continue
            if sz > MAX_BYTES or sz == 0:
                continue
            found.append(p)
            if len(found) >= limit:
                return found
    return found


def summarize(llm, rel, text):
    clean = re.sub(r"\s+", " ", text)[:500]
    if not clean.strip():
        return "（空文档）", []
    if not llm.ok:
        return clean[:30], []
    sys_p = "你给电脑里的文件写人话索引。读文件开头，用一句不超过20字的大白话说明这是什么东西、干嘛用的，再给3个检索关键词。"
    usr = f"文件名：{os.path.basename(rel)}\n内容开头：{clean}\n\n只输出一行，格式：说明|词1 词2 词3"
    ans = llm.chat(sys_p, usr, max_tokens=70, temperature=0.15)
    ans = ans.strip().split("\n")[0].strip()
    if "|" in ans:
        s, t = ans.split("|", 1)
        tags = [x for x in re.split(r"[\s,，、]+", t.strip()) if x][:4]
        return s.strip()[:36], tags
    return ans[:36] or clean[:24], []


def cmd_build(args):
    root = os.path.abspath(args.folder)
    out = os.path.abspath(args.out)
    os.makedirs(out, exist_ok=True)
    model = find_model(args.model)
    print(f"[sayfile] 扫描 {root}", flush=True)
    print(f"[sayfile] 模型 {model or '未找到，退化为纯文本摘要'}", flush=True)
    files = scan(root, limit=args.limit)
    llm = LLM(model)
    old = {}
    old_p = os.path.join(out, "index.json")
    if os.path.exists(old_p):
        try:
            old = {d["rel"]: d for d in json.load(open(old_p, encoding="utf-8"))["files"]}
        except Exception:
            old = {}
    docs = []
    t0 = time.time()
    reused = 0
    for i, p in enumerate(files):
        rel = os.path.relpath(p, root).replace("\\", "/")
        o = old.get(rel)
        if o and o.get("size") == os.path.getsize(p) and o.get("mtime") == int(os.path.getmtime(p)) and o.get("summary"):
            docs.append({**o, "i": i})
            reused += 1
            print(f"[{i + 1}/{len(files)}] {rel}  ->  (缓存) {o['summary']}", flush=True)
            continue
        text = extract_text(p)
        s, tags = summarize(llm, rel, text)
        docs.append({
            "i": i, "rel": rel, "name": os.path.basename(p), "ext": os.path.splitext(p)[1].lower(),
            "size": os.path.getsize(p), "mtime": int(os.path.getmtime(p)),
            "summary": s, "tags": tags,
            "body": re.sub(r"\s+", " ", text)[:1200],
        })
        print(f"[{i + 1}/{len(files)}] {rel}  ->  {s}  {'/'.join(tags)}", flush=True)
    idx = {"root": root, "built": time.strftime("%Y-%m-%d %H:%M"), "count": len(docs),
           "took": round(time.time() - t0, 1), "model": os.path.basename(model or ""), "files": docs}
    with open(os.path.join(out, "index.json"), "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=1)
    # 静态兜底页面（不启动服务直接双击也能看）
    with open(WEB, encoding="utf-8") as f:
        page = f.read()
    page = page.replace("/*__INDEX__*/null", json.dumps(idx, ensure_ascii=False))
    with open(os.path.join(out, "index.html"), "w", encoding="utf-8") as f:
        f.write(page)
    print(f"[sayfile] 完成：{len(docs)} 个文件，用时 {idx['took']} 秒 -> {out}", flush=True)


# ---------------- 搜索 ----------------
STOP = set("的 了 是 我 你 他 它 在 有 那 这 个 一 下 吧 呢 啊 帮我 找 找一下 一下 那个 那份 一个 里面 写着 关于 吗 请 文件".split())


def llm_keywords(llm, q):
    if not llm.ok:
        return [q]
    ans = llm.chat("你是搜索助手。把用户的口语问题变成检索关键词：保留原词，补同义词，最多8个词。",
                   f"问题：{q}\n只输出空格分隔的关键词，不要解释。", max_tokens=50, temperature=0.1)
    kws = [k for k in re.split(r"[\s,，、]+", ans) if k and k not in STOP]
    if q not in kws:
        kws.append(q)
    return list(dict.fromkeys(kws))[:12]


def score_docs(docs, kws, q):
    scored = []
    for d in docs:
        s = 0.0
        hay_sum = d["summary"]
        hay_tag = " ".join(d.get("tags", []))
        hay_rel = d["rel"]
        hay_body = d.get("body", "")
        for k in kws:
            if k in hay_sum: s += 6
            if k in hay_tag: s += 5
            if k in hay_rel: s += 3
            if k in hay_body: s += 1
        # 整句命中
        if q and q in hay_sum: s += 8
        if q and q in hay_body: s += 3
        if s > 0:
            scored.append((s, d))
    scored.sort(key=lambda x: -x[0])
    return scored[:12]


def llm_rerank(llm, q, cands):
    if not llm.ok or not cands:
        return []
    lines = "\n".join(f"{i}|{c['name']}|{c['summary']}" for i, (_, c) in enumerate(cands))
    usr = (f"用户在电脑里找文件：{q}\n候选：\n{lines}\n\n选出最相关的 3 个，按相关度排序。"
           f"只输出 JSON 数组，每项形如 {{\"i\":序号,\"why\":\"不超过14字的理由\"}}")
    ans = llm.chat("你是文件搜索助手，严格按格式输出。", usr, max_tokens=160, temperature=0.1)
    m = re.search(r"\[.*\]", ans, re.S)
    if not m:
        return []
    try:
        arr = json.loads(m.group(0))
        res = []
        for it in arr:
            i = int(it.get("i", -1))
            if 0 <= i < len(cands):
                res.append((i, str(it.get("why", ""))[:30]))
        return res
    except Exception:
        return []


def do_search(state, q):
    idx, llm = state["idx"], state["llm"]
    kws = llm_keywords(llm, q)
    cands = score_docs(idx["files"], kws, q)
    rer = llm_rerank(llm, q, cands)
    out, seen = [], set()
    for i, why in rer:
        _, d = cands[i]
        seen.add(d["i"])
        out.append({**{k: d[k] for k in ("i", "rel", "name", "ext", "size", "summary", "tags")}, "why": why or "模型挑的"})
    for _, d in cands:
        if d["i"] in seen:
            continue
        out.append({**{k: d[k] for k in ("i", "rel", "name", "ext", "size", "summary", "tags")}, "why": ""})
    return {"q": q, "keywords": kws, "total": len(out), "results": out[:6]}


# ---------------- 本地服务 ----------------
def cmd_ui(args):
    out = os.path.abspath(args.out)
    ip = os.path.join(out, "index.json")
    if not os.path.exists(ip):
        print("先跑 build"); sys.exit(1)
    idx = json.load(open(ip, encoding="utf-8"))
    llm = LLM(find_model(args.model))
    state = {"idx": idx, "llm": llm}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            b = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path in ("/", "/index.html"):
                # 走模板（不内嵌索引），这样页面会调本地 /api/search，用上模型改写+挑结果
                self._send(200, open(WEB, "rb").read(), "text/html; charset=utf-8")
            elif u.path == "/api/index":
                meta = {k: idx[k] for k in ("count", "built", "took", "root")}
                meta["files"] = [{k: d[k] for k in ("i", "rel", "name", "summary", "tags", "size", "body")} for d in idx["files"]]
                self._send(200, json.dumps(meta, ensure_ascii=False))
            elif u.path == "/api/search":
                q = (parse_qs(u.query).get("q") or [""])[0].strip()
                self._send(200, json.dumps(do_search(state, q), ensure_ascii=False))
            else:
                self._send(404, "{}")

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), H)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"[sayfile] 打开 {url}  （索引 {idx['count']} 个文件，Ctrl+C 退出）", flush=True)
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    ap = argparse.ArgumentParser(prog="sayfile")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("folder")
    b.add_argument("--out", default=os.path.join(HERE, "out"))
    b.add_argument("--limit", type=int, default=80)
    b.add_argument("--model", default=None)
    u = sub.add_parser("ui")
    u.add_argument("--out", default=os.path.join(HERE, "out"))
    u.add_argument("--port", type=int, default=8765)
    u.add_argument("--model", default=None)
    u.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    if args.cmd == "build":
        cmd_build(args)
    else:
        cmd_ui(args)


if __name__ == "__main__":
    main()
