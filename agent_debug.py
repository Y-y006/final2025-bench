"""Standalone headless tool-use Agent for Harness Bench (no DeepSeek Harness).

Uses only Python stdlib + requests, talks directly to the platform model gateway
through Runner's temporary proxy, executes local tools, and writes a strict
8-field JSONL trace plus a single <hb_result> line.
"""

import glob as globlib
import itertools
import json
import os
import re
import subprocess
import sys
import time

# The benchmark working directory may contain task-created scripts named after
# stdlib modules (e.g. inspect.py). Never import from CWD or the script dir.
_bad_dirs = {
    os.path.normcase(os.path.abspath(p))
    for p in ("", ".", os.getcwd(), os.path.dirname(os.path.abspath(__file__)))
}
sys.path = [
    p for p in sys.path
    if p and os.path.normcase(os.path.abspath(p)) not in _bad_dirs
]
sys.path.insert(0, r"C:\Users\HUAWEI\Downloads")
import agent as base  # noqa: E402

# Never impose an internal wall-clock deadline: cutting an LLM request mid-flight
# loses its trailing usage and causes platform-side 409 ("token 用量异常").
# Let the LLM decide when to finish; surface external failures as context instead.
MAX_TURNS = 30
MAX_RESULT_CHARS = 4000

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a text file from the local filesystem (relative paths are resolved from the working directory).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path to read"},
                    "max_chars": {"type": "integer", "description": "Optional max characters to return"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "glob",
            "description": "Find files matching a glob pattern (recursive, relative to the working directory).",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Glob pattern, e.g. **/hint_*"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "Search for a regex pattern in text files under a directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex pattern to search"},
                    "path": {"type": "string", "description": "Root directory or file, default is current directory"},
                    "max_results": {"type": "integer", "description": "Max matching lines, default 60"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pwsh",
            "description": "Execute a PowerShell command locally and return its stdout/stderr (use for decoding, computing, scripting).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "PowerShell command to execute"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write text to a local file (create parent directories if needed).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Target file path"},
                    "text": {"type": "string", "description": "Text content to write"},
                },
                "required": ["path", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web for current or verifiable information.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Concise search query"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": "Fetch a web page and return its readable text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "HTTP(S) URL to fetch"},
                },
                "required": ["url"],
            },
        },
    },
]

SYSTEM = r"""你是 Harness Bench 的无界面执行型 Agent。你必须通过真实工具完成任务，禁止猜测或编造工具结果。

可用工具：
- read：读取本地文本文件
- glob：按模式检索本地文件（支持 ** 递归，适合未知扩展名）
- grep：在文件中按正则搜索文本
- pwsh：执行 PowerShell 命令做计算、解码、脚本处理
- write_file：写入本地文件
- web_search / web_fetch：检索和打开网页

规则：
1. 根据题目实际要求选择工具，逐步执行；每一步依赖上一步的真实工具结果。
2. 需要命令执行（如 Base64 解码）时必须真正调用 pwsh，不能心算代替。
3. 要求只输出答案时，完成工具调用后直接给出最终答案本身，不解释、不套代码块、不输出推理过程。
4. 遇到文件不存在或命令报错，换一种路径或工具重试，不要直接放弃。
5. 在 PowerShell 中运行 Python 时，若当前目录有与标准库同名的脚本（如 inspect.py），请加 -P 参数或切换目录，避免导入被遮蔽。
6. 题目中的图片/附件已直接提供在模型上下文里，不要到磁盘上搜索图片文件；不要对用户主目录或 C:\Users 做递归扫描。
7. 尽量用最少步骤完成：优先直接读取当前目录下的明确文件，拿到所需信息后立刻给出最终答案。
8. 需要下载网页或附件时必须使用 curl（已配置 Runner 临时代理与 CA），禁止使用 Invoke-WebRequest / iwr / Invoke-RestMethod。
9. 遇到很长的 Base64/密文/大段文本时，先用 write_file 保存成文件，再用短命令引用该文件分析；不要把整段密文直接塞进 pwsh 命令参数，避免输出被截断导致工具调用失败。
10. 按题型选工具，不要只用 web_search：本地文件、编码/密文、计算与数据分析题优先用 read / glob / grep / pwsh / write_file；只有需要外部事实、文献、榜单等本地推不出的信息时才检索，且最多检索两轮。
11. 若搜索结果没有有效信息，改用 curl 直取官方页面，或直接基于已有线索作答。同一命令或同一检索思路不要重复超过两次，连续失败就换工具，不要循环搜索。
"""


def proxy_secrets():
    out = []
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        raw = os.environ.get(name, "")
        m = re.search(r"://[^/\s@]+@", raw)
        if m:
            cred = m.group(0).split("://", 1)[1].rstrip("@")
            out.append(cred)
            if ":" in cred:
                out.append(cred.split(":", 1)[1])
    return out


def redact_proxy(text):
    """Never echo Runner's temporary proxy credential in an answer."""
    value = base.safe_text(text)
    for cred in proxy_secrets():
        value = value.replace(cred, "[REDACTED]")
    return re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1[REDACTED]@", value)


def _truncate(text):
    text = base.safe_text(str(text))
    if len(text) > MAX_RESULT_CHARS:
        return text[:MAX_RESULT_CHARS] + "\n…[已截断]"
    return text or "完成"


def _recover_args(args):
    """Salvage tool arguments when a long tool call was truncated mid-JSON.
    Without this, base64/ciphertext tasks waste turns on 'ERROR: 缺少 command'.
    """
    if not isinstance(args, dict):
        return {}
    if "_raw_arguments" not in args:
        return args
    raw = str(args.get("_raw_arguments") or "")
    out = {}
    for key in ("command", "path", "text", "query", "url", "pattern"):
        m = re.search(r'"%s"\s*:\s*"((?:\\.|[^"\\])*)"' % key, raw, re.S)
        if not m:
            continue
        try:
            out[key] = json.loads('"' + m.group(1) + '"')
        except Exception:
            # Truncated inside the final escape sequence: drop the trailing bit.
            out[key] = re.sub(r'\\.$', '', m.group(1)).replace('\\n', '\n').replace('\\"', '"')
    return out


_NOISE_RE = re.compile(
    r'(?i)(renderFlags|cosmicPkgs|pageStyleUpgrade|sampleValues|hasBottom|'
    r'class"\s*:|"\$theme"|"\$platform"|"slc"|"clamp"|"eid"|"baike"|'
    r'百度一下|点击即刻体验AI搜索|资源筛选|排序方式|发布时间|24小时|1周内|1月内|1年内|重置)'
)


def _clean_search_text(text):
    """Strip Baidu mobile JSON/CSS boilerplate so web_search returns real evidence."""
    s = base.safe_text(str(text or ""))
    s = re.sub(r"(?is)<script[\s\S]*?</script>|<style[\s\S]*?</style>|<!--[\s\S]*?-->", " ", s)
    keep = []
    for line in s.splitlines():
        line = line.strip()
        if not line or line.startswith(("[搜索结果", "[网页正文", "来源:", "---")):
            keep.append(line)
            continue
        if _NOISE_RE.search(line) or line.count('"') >= 4 or line.count("{") >= 2:
            continue
        keep.append(line)
    out = "\n".join(keep)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out


def _has_useful_search(text):
    body = "\n".join(
        l for l in str(text or "").splitlines()
        if not l.startswith(("[搜索结果", "[网页正文", "来源:", "---"))
    ).strip()
    return len(body) >= 25 and "未检索到相关结果" not in str(text or "")


def _internal(path):
    rel = os.path.relpath(path, os.getcwd())
    parts = rel.split(os.sep)
    return any(
        p.startswith((".hb_", "dsh-", "hb_curl_", "hb_dsh_")) or p == "__pycache__"
        for p in parts
    )


SHIM_CMD = ""


def setup_http_shim():
    """Put a requests-based curl shim first in PATH for pwsh subprocesses.

    Windows' curl.exe (Schannel) and Invoke-WebRequest (WinHTTP) ignore Runner's
    temporary CA/proxy, which makes Runner abort with "无法验证 HTTPS 连接".
    """
    global SHIM_CMD
    shim_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "curl_shim.py")
    if not os.path.isfile(shim_script):
        return
    # Invoke python + curl_shim.py directly. A .cmd wrapper adds a second
    # cmd.exe parsing layer that breaks quoted URLs containing '&' (e.g.
    # Crossref API query strings), which previously caused Runner to abort
    # with "无法验证 HTTPS 连接".
    SHIM_CMD = '"%s" -P -X utf8 -W ignore "%s"' % (sys.executable, shim_script)
    try:
        ca = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE") or ""
        if ca:
            os.environ["CURL_CA_BUNDLE"] = ca
    except Exception:
        pass


_SEARCH_CACHE = {}


def execute_tool(name, args):
    args = _recover_args(args)
    cwd = os.getcwd()
    if name == "read":
        path = str(args.get("path") or "")
        if not path:
            return "ERROR: 缺少 path"
        target = path if os.path.isabs(path) else os.path.join(cwd, path)
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            limit = args.get("max_chars")
            data = f.read(int(limit)) if isinstance(limit, int) and limit > 0 else f.read()
        return _truncate(data)
    if name == "glob":
        pattern = str(args.get("pattern") or "*")
        hits = sorted(globlib.glob(pattern, recursive=True))
        hits = [os.path.relpath(p, cwd) if os.path.isabs(p) else p for p in hits]
        return _truncate("\n".join(hits[:150])) if hits else "未找到匹配文件"
    if name == "grep":
        pattern = str(args.get("pattern") or "")
        root = str(args.get("path") or ".")
        target = root if os.path.isabs(root) else os.path.join(cwd, root)
        limit = int(args.get("max_results") or 60)
        rex = re.compile(pattern, re.I | re.S)
        out = []
        files = [target] if os.path.isfile(target) else globlib.glob(os.path.join(target, "**", "*"), recursive=True)
        for fp in files:
            if not os.path.isfile(fp) or os.path.getsize(fp) > 2_000_000:
                continue
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    for i, line in enumerate(f, 1):
                        if rex.search(line):
                            out.append("%s:%d: %s" % (os.path.relpath(fp, cwd), i, line.rstrip()))
                            if len(out) >= limit:
                                return _truncate("\n".join(out))
            except Exception:
                continue
        return _truncate("\n".join(out)) if out else "未找到匹配内容"
    if name == "pwsh":
        command = str(args.get("command") or "")
        if not command.strip():
            return "ERROR: 缺少 command"
        # PowerShell's built-in aliases `curl` and `iwr` point to
        # Invoke-WebRequest (WinHTTP), which ignores Runner's temporary CA/proxy.
        # Those aliases are AllScope/ReadOnly and cannot be removed, so rewrite
        # the command tokens to invoke the requests-based curl shim directly.
        if SHIM_CMD:
            if re.search(r"(?i)\bInvoke-WebRequest\b", command):
                command = re.sub(r"(?i)-Uri\s+", "", command)
                command = re.sub(r"(?i)-OutFile\s+", "-o ", command)
                command = re.sub(r"(?i)-UseBasicParsing\b", "", command)
            command = re.sub(
                r"(?im)(^|[;|&(=]\s*)(?:curl(?:\.exe)?|iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b",
                lambda m: m.group(1) + "& " + SHIM_CMD,
                command,
            )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            cwd=cwd,
            capture_output=True,
            timeout=35,
        )
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
        combined = out + (("\n[stderr] " + err) if err.strip() else "")
        return _truncate("[exit %d]\n%s" % (proc.returncode, combined))
    if name == "write_file":
        path = str(args.get("path") or "")
        if not path:
            return "ERROR: 缺少 path"
        target = path if os.path.isabs(path) else os.path.join(cwd, path)
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(str(args.get("text") or ""))
        return "已写入 " + os.path.abspath(target)
    if name == "web_search":
        query = str(args.get("query") or "").strip()
        if not query:
            return "ERROR: 缺少 query"
        key = re.sub(r"\s+", " ", query.lower())[:200]
        if key in _SEARCH_CACHE:
            return "已检索过相同查询，结果见上文，请勿重复搜索；换关键词或改用 curl 直取目标站点。"
        raw = base.execute_web_search(query, query, time.time() + 35)
        cleaned = _clean_search_text(raw)
        _SEARCH_CACHE[key] = cleaned
        if not _has_useful_search(cleaned):
            return "检索结果无有效信息（搜索引擎返回噪声或为空）。请换关键词，或用 curl 直取官方页面。"
        return _truncate(cleaned)
    if name == "web_fetch":
        url = str(args.get("url") or "")
        if not url.startswith("http"):
            return "ERROR: 非法 URL"
        page = base.fetch_page(url, time.time() + 35)
        if not page or not str(page).strip():
            return "ERROR: 网页抓取为空，请换 curl 直取或换来源"
        return _truncate(page)
    return "ERROR: 未知工具 " + str(name)


def compact_messages(messages, keep_last=6):
    """Keep every tool_call_id paired while shrinking bulky tool outputs."""
    if len(messages) <= keep_last + 2:
        return messages
    head = messages[:1]
    tail = messages[-(keep_last + 1):]
    middle = messages[1:-(keep_last + 1)]
    kept = []
    for msg in middle:
        if msg.get("role") == "tool":
            content = str(msg.get("content") or "")
            if len(content) > 900:
                msg = dict(msg)
                msg["content"] = content[:600] + "\n…[已压缩]"
        kept.append(msg)
    return head + kept + tail


def run_agent(base_url, api_key, trace, prompt):
    _SEARCH_CACHE.clear()
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": prompt},
    ]
    final = ""
    fail_streak = 0
    bad_search_streak = 0
    recent_cmds = []
    injections = 0
    for turn in range(MAX_TURNS):
        try:
            resp = base.chat_completion(
                base_url,
                api_key,
                messages,
                tools=TOOLS,
                max_tokens=4096,
                temperature=0.1,
                timeout=(10, 300),
            )
        except Exception as exc:
            trace.add("model_error", {"turn": turn + 1}, repr(exc))
            messages.append({"role": "user", "content": "上一次模型请求失败：" + repr(exc) + "，请继续完成任务或给出最终答案。"})
            time.sleep(0.5)
            continue
        calls = base.parse_tool_calls(resp)
        content = base.normalize_content(resp.get("content"))
        assistant_msg = {"role": "assistant", "content": content}
        if calls:
            assistant_msg["tool_calls"] = [c["raw"] for c in calls]
        messages.append(assistant_msg)
        if not calls:
            if base.has_tool_markup(content):
                # Model leaked DSML markup that was not parsed; retry once with explicit reminder.
                messages.append({"role": "user", "content": "请直接给出最终答案，不要再输出任何工具调用标记。"})
                continue
            final = content
            break
        for call in calls:
            started = base.now_ms()
            name = call.get("name") or ""
            arguments = _recover_args(call.get("arguments") or {})
            try:
                result = execute_tool(name, arguments)
            except Exception as exc:
                result = "ERROR: " + repr(exc)
            trace.add(name, arguments, result, started, base.now_ms())
            messages.append({
                "role": "tool",
                "tool_call_id": call.get("id"),
                "name": name,
                "content": result,
            })
            is_err = (
                result.startswith("ERROR:")
                or "缺少 command" in result
                or "缺少 path" in result
                or "缺少 query" in result
            )
            fail_streak = fail_streak + 1 if is_err else 0
            if name == "web_search":
                bad_search_streak = (
                    bad_search_streak + 1
                    if (not _has_useful_search(result) or "已检索过" in result or "无有效信息" in result)
                    else 0
                )
            elif name == "pwsh":
                recent_cmds.append((str(arguments.get("command") or "") or "")[-150:])
        # Context-only no-progress guard: inject a hint into the same conversation
        # instead of imposing a local timer or killing the process (avoids 409).
        if injections < 3:
            hint = ""
            if fail_streak >= 3:
                hint = (
                    "连续 3 次工具调用失败。请不要重复相同写法，换一种工具或分步处理："
                    "长密文先用 write_file 落盘再用短脚本读文件，本地文件用 read / glob / grep。"
                )
                fail_streak = 0
            elif bad_search_streak >= 2:
                hint = (
                    "连续两轮检索都没有有效信息，不要继续 web_search。"
                    "请改用 curl 直取官方页面，或改用本地文件/命令工具分析已有线索；"
                    "若仍无法取得新信息，直接给出最合理答案并结束。"
                )
                bad_search_streak = 0
            elif len(recent_cmds) >= 3 and len(set(recent_cmds[-3:])) == 1:
                hint = "最近连续执行了相同命令，请换方法或直接基于已有结果给出最短答案。"
                recent_cmds = []
            if hint:
                messages.append({"role": "user", "content": hint})
                injections += 1
        messages = compact_messages(messages)
    if not final:
        # Final answer pass on the same conversation so all tool calls stay paired.
        try:
            messages.append({"role": "user", "content": "请只输出最终答案本身，不要解释或调用工具。"})
            resp = base.chat_completion(base_url, api_key, messages, max_tokens=800, temperature=0.0, timeout=(10, 300))
            final = base.normalize_content(resp.get("content"))
        except Exception as exc:
            trace.add("final_error", {}, repr(exc))
    return base.polish_answer(final) or "无法确定"


def run_preflight(base_url, api_key, trace, prompt):
    """Platform preflight swaps the first model request for a fixed calibration
    question. Do exactly one model turn with no tools and return its reply
    verbatim; otherwise the agent tries to solve the calibration image locally
    with pwsh/numpy and burns the whole 180s preflight budget.
    """
    started = base.now_ms()
    resp = base.chat_completion(
        base_url,
        api_key,
        [{"role": "user", "content": prompt}],
        max_tokens=1800,
        temperature=0.0,
        timeout=(10, 300),
    )
    content = base.normalize_content(resp.get("content"))
    trace.add("chat_completion", {"turn": 1, "preflight": True}, content, started, base.now_ms())
    return base.polish_answer(content) or "无法确定"


def main():
    started = time.time()
    setup_http_shim()
    base_url, api_key, prompt = base.parse_cli(sys.argv[1:])
    trace_path = os.path.join(
        os.getcwd(), ".hb_agent_trace_%d_%d.jsonl" % (os.getpid(), int(started * 1000))
    )
    trace = None
    answer = ""
    is_preflight = (api_key or "").startswith("pf_") or (api_key or "").startswith("cHJlZmxpZ2h0")
    try:
        trace = base.Trace(trace_path, prompt, [api_key] + proxy_secrets())
        if is_preflight:
            answer = run_preflight(base_url, api_key, trace, prompt)
        else:
            answer = run_agent(base_url, api_key, trace, prompt)
    except Exception as exc:
        try:
            if trace is not None:
                trace.add("agent_error", {"stage": "exception"}, repr(exc), base.now_ms(), base.now_ms())
        except Exception:
            pass
        try:
            sys.stderr.write("agent error: " + trace._clean_value(repr(exc))[:500] + "\n")
        except Exception:
            pass
        if not answer:
            answer = "无法确定"
    finally:
        if trace is not None:
            try:
                if trace.seq == 0:
                    trace.add("agent_error", {"stage": "no_trace"}, "未产生可用调用记录", base.now_ms(), base.now_ms())
            except Exception:
                pass
            trace.close()
    base.emit_result(redact_proxy(answer), trace_path)


if __name__ == "__main__":
    main()
