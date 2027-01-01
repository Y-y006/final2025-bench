"""同名入口转发器：让历史遗留 run 绑定的 run_dsh.bat 无损使用唯一 Agent。

Windows 批处理会把命令行里题面的换行截断；本模块通过 WMI 读取父 cmd.exe
创建时的完整命令行，还原完整题面后交给与 probe_agent.exe 完全相同的
hb_dsh_native.py -> agent_debug.main() 链路。
"""
import ctypes
import os
import re
import struct
import subprocess
import sys
import time

HOME = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HOME, ".hb_bat_forward.log")


def _log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as _f:
            _f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass
PY = r"D:\dev\python\python3.13.13\python.exe"
if not os.path.exists(PY):
    PY = r"C:\Users\HUAWEI\miniconda3\python.exe"
if not os.path.exists(PY):
    PY = "python"
TARGET = os.path.join(HOME, "dsh-src", "harness-bench", "hb_dsh_native.py")


class _PBI(ctypes.Structure):
    _fields_ = [
        ("r1", ctypes.c_void_p), ("peb", ctypes.c_void_p),
        ("r2", ctypes.c_void_p * 2), ("pid", ctypes.c_void_p),
        ("r3", ctypes.c_void_p),
    ]


def _peb_cmdline(pid):
    """纯 Python 读取目标进程 PEB 中的完整 CommandLine，无需子进程。"""
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return ""
    k, n = ctypes.windll.kernel32, ctypes.windll.ntdll
    h = k.OpenProcess(0x0410, False, pid)
    if not h:
        return ""
    try:
        pbi = _PBI()
        if n.NtQueryInformationProcess(h, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), None) != 0:
            return ""

        def rd(addr, size):
            buf = ctypes.create_string_buffer(size)
            nr = ctypes.c_size_t()
            return buf.raw if k.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, size, ctypes.byref(nr)) else None

        b = rd(pbi.peb + 0x20, 8)
        if not b:
            return ""
        pp = struct.unpack_from("P", b)[0]
        b = rd(pp + 0x70, 16)
        if not b:
            return ""
        ln, ptr = struct.unpack_from("H", b)[0], struct.unpack_from("P", b, 8)[0]
        raw = rd(ptr, ln) if ptr and 0 < ln < 1048576 else None
        return raw.decode("utf-16-le", errors="replace") if raw else ""
    finally:
        k.CloseHandle(h)


def _wmi_cmdline(pid):
    ps = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "$p=Get-CimInstance Win32_Process -Filter \"ProcessId=%d\"; "
        "if($p){[Console]::Out.Write($p.CommandLine)}" % pid
    )
    try:
        p = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=15,
        )
        out = p.stdout.decode("utf-8", errors="replace")
        _log("WMI pid=%d rc=%d len=%d err=%s" % (pid, p.returncode, len(out), p.stderr.decode("utf-8", errors="replace")[:120]))
        return out
    except Exception as e:
        _log("WMI FAIL pid=%d %r" % (pid, e))
        return ""


def _parse_win_args(s):
    args = []
    i, n = 0, len(s)
    while i < n:
        while i < n and s[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        buf, inq = [], False
        while i < n:
            if s[i:i + 2] == '\\"':
                buf.append('"')
                i += 2
                continue
            c = s[i]
            if c == '"':
                inq = not inq
                i += 1
                continue
            if c in " \t\r\n" and not inq:
                break
            buf.append(c)
            i += 1
        args.append("".join(buf))
    return args


def _unwrap_single(s):
    """还原 Runner 传入的单个带引号参数（含换行、引号）。"""
    s = s.strip()
    for prefix, suffix in (('"', '"'), ('\\"', '\\"')):
        if s.startswith(prefix) and s.endswith(suffix) and len(s) >= len(prefix) + len(suffix):
            return s[len(prefix):-len(suffix)].replace('\\"', '"').replace('""', '"')
    return None


def _restore_rest(rest):
    """还原 run_dsh.bat 之后的原始参数；保留题面中的空行与换行。"""
    s = rest.strip()
    # 兼容旧式 "--baseurl X --key Y prompt <题面>" 前缀
    prefix = []
    m = re.match(r"^((?:--baseurl\s+\S+\s+)?(?:--key\s+\S+\s+)?(?:--prompt|prompt)\s+)", s)
    if m:
        prefix = _parse_win_args(m.group(1))
        s = s[m.end():].strip()
    single = _unwrap_single(s)
    if single is not None:
        return prefix + [single]
    # 无引号包裹的长题面被 cmd 按换行拆开，直接保留原文本以还原空行
    if "\n" in s:
        for q in ('"', '\\"'):
            if s.startswith(q) and s.endswith(q):
                s = s[len(q):-len(q)]
                break
        return prefix + [s.replace('\\"', '"')]
    return prefix + _parse_win_args(s)


def restore_argv(fallback):
    pid = os.getppid()
    for _ in range(4):
        for source, getter in (("PEB", _peb_cmdline), ("WMI", _wmi_cmdline)):
            cmd = getter(pid)
            if cmd and re.search(r"run_dsh\.bat", cmd, re.I):
                m = re.search(r'run_dsh\.bat"?', cmd, re.I)
                args = _restore_rest(cmd[m.end():])
                if args:
                    _log("SOURCE %s pid=%d" % (source, pid))
                    return args
        # 继续向上一级找
        ps = (
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            "$p=Get-CimInstance Win32_Process -Filter \"ProcessId=%d\"; "
            "if($p){[Console]::Out.Write($p.ParentProcessId)}" % pid
        )
        try:
            p = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, timeout=15,
            )
            nxt = int(p.stdout.decode("utf-8", errors="replace").strip())
            if nxt <= 0 or nxt == pid:
                break
            pid = nxt
        except Exception:
            break
    return list(fallback)


def main():
    _log("ENTER pid=%d ppid=%d cwd=%s argv=%r" % (os.getpid(), os.getppid(), os.getcwd(), sys.argv[1:]))
    argv = restore_argv(sys.argv[1:])
    _log("RESTORED argv=%r" % (argv,))
    if os.environ.get("HB_BAT_FORWARD_DRYRUN") == "1":
        for i, a in enumerate(argv):
            print("DRYRUN_ARGV", i, repr(a))
        return 0
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    _log("LAUNCH target=%s exists=%s" % (TARGET, os.path.exists(TARGET)))
    p = subprocess.run([PY, "-P", "-u", "-X", "utf8", "-W", "ignore", TARGET] + argv, env=env, cwd=HOME)
    _log("EXIT rc=%s" % p.returncode)
    return p.returncode


if __name__ == "__main__":
    sys.exit(main())
