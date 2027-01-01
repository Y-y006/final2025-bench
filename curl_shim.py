# -*- coding: utf-8 -*-
"""Minimal curl-compatible shim for dsh subprocesses under Harness Bench.

Windows' built-in curl.exe uses Schannel and ignores CURL_CA_BUNDLE, so HTTPS
requests through the Runner's inspection proxy fail certificate verification.
This shim uses requests (which honors REQUESTS_CA_BUNDLE / SSL_CERT_FILE and
HTTP_PROXY / HTTPS_PROXY) instead.
"""

import os
import sys

try:
    import requests
except Exception as exc:
    sys.stderr.write("curl_shim: requests unavailable: %r\n" % (exc,))
    sys.exit(2)


def proxies():
    result = {}
    for key, names in (("http", ("HTTP_PROXY", "http_proxy")),
                       ("https", ("HTTPS_PROXY", "https_proxy"))):
        for name in names:
            value = os.environ.get(name)
            if value:
                result[key] = value
                break
    return result or None


def parse_args(argv):
    opts = {
        "method": None, "headers": {}, "data": None, "url": None,
        "output": None, "head": False, "location": False, "silent": False,
        "show_error": False, "write_out": None, "timeout": 60,
        "auth": None, "user_agent": None, "insecure": False,
    }
    i = 0
    takes_value = {
        "-X": "method", "--request": "method",
        "-H": "header", "--header": "header",
        "-d": "data", "--data": "data", "--data-raw": "data", "--data-binary": "data",
        "-o": "output", "--output": "output",
        "-w": "write_out", "--write-out": "write_out",
        "-m": "timeout", "--max-time": "timeout", "--connect-timeout": "timeout",
        "-A": "user_agent", "--user-agent": "user_agent",
        "-u": "auth", "--user": "auth",
    }
    while i < len(argv):
        arg = argv[i]
        if arg in ("-s", "--silent"):
            opts["silent"] = True
        elif arg in ("-S", "--show-error"):
            opts["show_error"] = True
        elif arg in ("-L", "--location"):
            opts["location"] = True
        elif arg in ("-I", "--head"):
            opts["head"] = True
        elif arg in ("-k", "--insecure"):
            opts["insecure"] = True
        elif arg in ("--compressed", "-f", "--fail", "-g", "--globoff", "-v", "--verbose"):
            pass
        elif arg in takes_value and i + 1 < len(argv):
            val = argv[i + 1]
            key = takes_value[arg]
            if key == "header":
                if ":" in val:
                    k, v = val.split(":", 1)
                    opts["headers"][k.strip()] = v.strip()
            elif key == "timeout":
                try:
                    opts["timeout"] = max(1, float(val))
                except ValueError:
                    pass
            elif key == "method":
                opts["method"] = val.upper()
            else:
                opts[key] = val
            i += 2
            continue
        elif arg.startswith("--") and "=" in arg:
            flag, val = arg.split("=", 1)
            key = takes_value.get(flag)
            if key == "header" and ":" in val:
                k, v = val.split(":", 1)
                opts["headers"][k.strip()] = v.strip()
            elif key:
                opts[key] = val
            i += 1
            continue
        elif arg.startswith("-") and len(arg) > 2 and not arg.startswith("--"):
            # combined short flags such as -sSL
            rest = arg[1:]
            consumed = False
            for idx, ch in enumerate(rest):
                if ch == "s":
                    opts["silent"] = True
                elif ch == "S":
                    opts["show_error"] = True
                elif ch == "L":
                    opts["location"] = True
                elif ch == "I":
                    opts["head"] = True
                elif ch == "k":
                    opts["insecure"] = True
                elif ch in ("X", "H", "d", "o", "w", "m", "A", "u") and i + 1 < len(argv):
                    val = argv[i + 1]
                    mapping = {"X": "method", "H": "header", "d": "data", "o": "output",
                               "w": "write_out", "m": "timeout", "A": "user_agent", "u": "auth"}
                    key = mapping[ch]
                    if key == "header" and ":" in val:
                        k, v = val.split(":", 1)
                        opts["headers"][k.strip()] = v.strip()
                    elif key == "timeout":
                        try:
                            opts["timeout"] = max(1, float(val))
                        except ValueError:
                            pass
                    else:
                        opts[key] = val
                    consumed = True
                    break
            i += 2 if consumed else 1
            continue
        elif not arg.startswith("-") and opts["url"] is None:
            opts["url"] = arg
        i += 1
    return opts


def main():
    opts = parse_args(sys.argv[1:])
    url = opts["url"]
    if not url:
        sys.stderr.write("curl_shim: missing URL\n")
        return 2
    method = opts["method"] or ("HEAD" if opts["head"] else ("POST" if opts["data"] is not None else "GET"))
    headers = dict(opts["headers"])
    if opts["user_agent"]:
        headers["User-Agent"] = opts["user_agent"]
    auth = None
    if opts["auth"]:
        if ":" in opts["auth"]:
            auth = tuple(opts["auth"].split(":", 1))
        else:
            auth = (opts["auth"], "")
    try:
        resp = requests.request(
            method, url,
            headers=headers or None,
            data=opts["data"].encode("utf-8") if isinstance(opts["data"], str) else opts["data"],
            allow_redirects=opts["location"],
            timeout=opts["timeout"],
            proxies=proxies(),
            verify=not opts["insecure"],
            auth=auth,
        )
    except Exception as exc:
        if opts["show_error"] or not opts["silent"]:
            sys.stderr.write("curl_shim: %r\n" % (exc,))
        return 7

    body = resp.content
    if opts["output"]:
        try:
            with open(opts["output"], "wb") as f:
                f.write(body)
        except Exception as exc:
            sys.stderr.write("curl_shim: write error %r\n" % (exc,))
            return 23
    elif opts["head"]:
        sys.stdout.write("%s %s\r\n" % (resp.raw.version and "HTTP/1.1" or "HTTP/1.1", resp.status_code))
        for k, v in resp.headers.items():
            sys.stdout.write("%s: %s\r\n" % (k, v))
        sys.stdout.write("\r\n")
    elif not opts["silent"]:
        sys.stdout.buffer.write(body)
        sys.stdout.buffer.flush()

    if opts["write_out"]:
        out = (opts["write_out"]
               .replace("%{http_code}", str(resp.status_code))
               .replace("%{size_download}", str(len(body)))
               .replace("%{url_effective}", resp.url)
               .replace("%{content_type}", resp.headers.get("Content-Type", "")))
        sys.stdout.write(out)
        sys.stdout.flush()
    return 0 if resp.status_code < 400 or not any(
        k in ("-f", "--fail") for k in sys.argv[1:]) else 22


if __name__ == "__main__":
    sys.exit(main())
