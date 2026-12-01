#!/usr/bin/env python3
"""入口文档预检：不调用 LLM，判断 AGENTS.md 是否需要审计。

输出首行为结论：
  GENERATE  入口文档不存在，应走生成模式
  AUDIT     命中至少一条审计原因，随后逐行列出
  OK        预算内、引用有效、变更量低于阈值
其余行为信息，不改变结论。退出码恒为 0，参数错误为 2。
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time

REMIND_DAYS = 7

DEFAULT_CAPS = {"坑": 8, "禁令": 8, "决策": 10, "架构": 10}
PATH_EXT = (".md", ".gd", ".tscn", ".json", ".py", ".ts", ".tsx", ".js", ".cfg",
            ".toml", ".yaml", ".yml", ".rs", ".go", ".cs", ".cpp", ".h",
            ".gdshader", ".shader")
TOKEN = re.compile(r"`([^`\n]+)`|\]\(([^)\s]+)\)")
CMD_WORDS = {"python", "python3", "py", "git", "npm", "npx", "pnpm", "yarn", "cargo",
             "make", "godot", "bash", "sh", "node", "go", "dotnet", "cd"}
SKIP_DIRS = {".git", ".godot", "node_modules", "__pycache__"}


def git(root, *args):
    try:
        r = subprocess.run(["git", "-C", root, "-c", "core.quotepath=false", *args],
                           capture_output=True, text=True, encoding="utf-8")
    except FileNotFoundError:
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def project_paths(root):
    out = git(root, "ls-files")
    if out:
        files = out.splitlines()
    else:
        files = []
        for d, dirs, names in os.walk(root):
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
            for n in names:
                files.append(os.path.relpath(os.path.join(d, n), root))
    paths = set()
    for f in files:
        f = f.replace("\\", "/")
        paths.add(f)
        parts = f.split("/")
        for i in range(1, len(parts)):
            paths.add("/".join(parts[:i]))
    return paths


def looks_like_path(t):
    if any(c in t for c in "*<>{}$|") or "://" in t or t.startswith(("#", "mailto:", "/")):
        return False
    if re.match(r"^[A-Za-z]:[\\/]", t):
        return False
    t = t.split("#")[0].rstrip("/")
    if not t or " " in t and "/" not in t:
        return False
    if " " in t and t.split()[0] in CMD_WORDS:
        return False
    return "/" in t or t.endswith(PATH_EXT)


def path_exists(token, paths):
    rel = re.sub(r"^\./", "", token.split("#")[0]).rstrip("/").replace("\\", "/")
    if rel in paths:
        return True
    suffix = "/" + rel
    return any(p.endswith(suffix) for p in paths)


def extract_paths(text):
    found = []
    for m in TOKEN.finditer(text):
        t = (m.group(1) or m.group(2) or "").strip()
        if looks_like_path(t):
            found.append(t)
    return found


def parse_sections(lines):
    sections, name, start, bullets, fence = [], "(开头)", 0, 0, False
    for i, line in enumerate(lines):
        if line.strip().startswith("```"):
            fence = not fence
            continue
        if fence:
            continue
        m = re.match(r"^##\s+(.*)", line)
        if m:
            sections.append((name, i - start, bullets))
            name, start, bullets = m.group(1).strip(), i, 0
            continue
        if re.match(r"^\s*([-*]|\d+\.)\s", line):
            bullets += 1
        elif line.startswith("|"):
            # 表头行先按 1 条计入，遇到分隔行再扣除
            bullets += -1 if re.match(r"^\|[\s:|-]+\|?\s*$", line) else 1
    sections.append((name, len(lines) - start, bullets))
    return sections


def check_budget(lines, caps, soft, hard, reasons, info):
    total = len(lines)
    if total > hard:
        reasons.append(f"全文 {total} 行，超过硬上限 {hard}")
    elif total > soft:
        reasons.append(f"全文 {total} 行，超过软上限 {soft}")
    else:
        info.append(f"全文 {total} 行，在软上限 {soft} 内")
    for name, n_lines, n_items in parse_sections(lines):
        for key, cap in caps:  # 命令行指定的排在前，首个命中的关键词决定封顶
            if key in name:
                if n_items > cap:
                    reasons.append(f"分区「{name}」{n_items} 条，超过封顶 {cap}")
                break


def check_pointers(entry_text, paths, reasons, info):
    missing = [t for t in dict.fromkeys(extract_paths(entry_text)) if not path_exists(t, paths)]
    for t in missing:
        reasons.append(f"引用失效：`{t}` 在项目中不存在")
    if not missing:
        info.append("入口文档中的路径引用均有效")


def check_topics(root, paths, reasons, info):
    docs = os.path.join(root, "docs")
    if not os.path.isdir(docs):
        return
    undeclared = 0
    for d, _, names in os.walk(docs):
        for n in names:
            if not n.endswith(".md"):
                continue
            full = os.path.join(d, n)
            rel = os.path.relpath(full, root).replace("\\", "/")
            with open(full, encoding="utf-8", errors="replace") as f:
                head = [next(f, "") for _ in range(6)]
            decl = next((l for l in head if re.match(r"^>\s*覆盖[：:]", l)), None)
            if decl is None:
                undeclared += 1
                continue
            for t in extract_paths(decl):
                if not path_exists(t, paths):
                    reasons.append(f"专题 `{rel}` 声明覆盖的 `{t}` 不存在")
    if undeclared:
        info.append(f"{undeclared} 份专题文档缺少首行「覆盖」声明")


def check_git(root, entry, commits_limit, reasons, info):
    base = git(root, "log", "-1", "--format=%H", "--", entry)
    if not base:
        info.append(f"`{entry}` 无提交记录，跳过变更量检查")
        return
    n = git(root, "rev-list", "--count", f"{base}..HEAD")
    if n is not None:
        n = int(n)
        if n > commits_limit:
            reasons.append(f"自上次修改 `{entry}` 起已有 {n} 个提交，超过阈值 {commits_limit}")
        else:
            info.append(f"自上次修改 `{entry}` 起 {n} 个提交")
    def top_dirs(ref):
        out = git(root, "ls-tree", "--name-only", "-d", ref)
        return set(out.splitlines()) if out else set()
    old, new = top_dirs(base), top_dirs("HEAD")
    for d in sorted(new - old):
        reasons.append(f"新增顶级目录 `{d}/`，路由可能需要补一行")
    for d in sorted(old - new):
        reasons.append(f"顶级目录 `{d}/` 已被移除，路由可能失效")


def check_claude_md(root, info):
    p = os.path.join(root, "CLAUDE.md")
    if not os.path.exists(p):
        info.append("无 CLAUDE.md，Claude Code 将直接读取 AGENTS.md")
        return
    with open(p, encoding="utf-8", errors="replace") as f:
        if "@AGENTS.md" in f.read():
            info.append("CLAUDE.md 已引用 @AGENTS.md")
        else:
            info.append("存在 CLAUDE.md 但未引用 @AGENTS.md，Claude Code 只会读 CLAUDE.md")


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="入口文档预检，首行输出 OK / AUDIT / GENERATE。")
    ap.add_argument("root", nargs="?", default=".", help="项目根目录，默认当前目录")
    ap.add_argument("--entry", default="AGENTS.md", help="入口文件相对路径，默认 AGENTS.md")
    ap.add_argument("--soft", type=int, default=100, help="全文软上限行数")
    ap.add_argument("--hard", type=int, default=150, help="全文硬上限行数")
    ap.add_argument("--commits", type=int, default=50, help="自上次修改入口后的提交数阈值")
    ap.add_argument("--cap", action="append", default=[], metavar="关键词=N",
                    help="分区条数封顶，按标题关键词匹配，可重复")
    ap.add_argument("--hook", action="store_true",
                    help="SessionStart hook 模式：仅在预检未通过且未被节流时输出提示 JSON，其余情况静默")
    args = ap.parse_args()

    if args.hook:
        try:
            run_hook(args)
        except Exception:
            pass  # hook 永不阻塞会话
        return

    caps = parse_caps(args.cap)
    verdict, reasons, info = run_check(os.path.abspath(args.root), args, caps)
    print(verdict)
    for r in reasons:
        print(f"- {r}")
    if info:
        print("信息：")
        for i in info:
            print(f"- {i}")


def parse_caps(raw):
    caps = []
    for c in raw:
        k, _, v = c.partition("=")
        if not v.isdigit():
            print(f"参数错误：--cap {c}", file=sys.stderr)
            sys.exit(2)
        caps.append((k, int(v)))
    return caps + list(DEFAULT_CAPS.items())


def run_check(root, args, caps):
    entry_path = os.path.join(root, args.entry)
    if not os.path.isfile(entry_path):
        return "GENERATE", [f"未找到 `{args.entry}`"], []
    with open(entry_path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    lines = text.splitlines()
    paths = project_paths(root)
    reasons, info = [], []
    check_budget(lines, caps, args.soft, args.hard, reasons, info)
    pending = text.count("【待确认")
    if "## 文档维护" not in text:
        reasons.append("缺少「文档维护」一节，日常任务中的增量更新没有规则来源")
    if pending:
        info.append(f"待确认标记 {pending} 处，需交还用户裁定")
    check_pointers(text, paths, reasons, info)
    check_topics(root, paths, reasons, info)
    check_git(root, args.entry, args.commits, reasons, info)
    check_claude_md(root, info)
    return ("AUDIT" if reasons else "OK"), reasons, info


def state_file(root):
    gd = git(root, "rev-parse", "--git-dir")
    if not gd:
        return None
    if not os.path.isabs(gd):
        gd = os.path.join(root, gd)
    return os.path.join(gd, "documenting-projects.state")


def run_hook(args):
    root = os.environ.get("CLAUDE_PROJECT_DIR") or os.path.abspath(args.root)
    verdict, reasons, _ = run_check(root, args, parse_caps(args.cap))
    if verdict != "AUDIT":
        return  # OK 与 GENERATE 均静默，GENERATE 由用户主动发起
    fp = hashlib.sha1("\n".join(reasons).encode("utf-8")).hexdigest()[:12]
    now = time.time()
    state = state_file(root)
    if state:
        try:
            with open(state, encoding="utf-8") as f:
                last = json.load(f)
        except (OSError, ValueError):
            last = {}
        if last.get("fp") == fp and now - last.get("ts", 0) < REMIND_DAYS * 86400:
            return  # 原因集合未变且在节流期内
        try:
            with open(state, "w", encoding="utf-8") as f:
                json.dump({"fp": fp, "ts": now}, f)
        except OSError:
            pass
    shown = "；".join(reasons[:3]) + (f"；另有 {len(reasons) - 3} 项" if len(reasons) > 3 else "")
    msg = f"入口文档预检未通过：{shown}。可运行 /documenting-projects 进行审计。"
    ctx = (f"{args.entry} 预检未通过：{shown}。用户可运行 /documenting-projects 审计。"
           f"本 Session 的增量更新仍按 {args.entry} 的「文档维护」一节执行。")
    print(json.dumps({"systemMessage": msg,
                      "hookSpecificOutput": {"hookEventName": "SessionStart",
                                             "additionalContext": ctx}},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
