#!/usr/bin/env python3
"""Install or upgrade the Factory and Hub nginx access-log formats."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

CONF = Path("/etc/nginx/nginx.conf")
BACKUP = Path("/etc/nginx/nginx.conf.bak-skopos-host")
ACCESS = re.compile(
    r"(?m)^(?P<indent>[ \t]*)access_log[ \t]+/var/log/nginx/access\.log"
    r"(?:[ \t]+(?P<format>skopos|combined_redacted))?"
    # Option values stop at whitespace: `[^;\n]+` also matched the spaces the next option
    # starts with, so a long run of them backtracked exponentially (CodeQL py/redos).
    r"(?P<options>(?:[ \t]+\w+=[^;\s]+)*)[ \t]*;"
)
INITIAL_FORMAT = (
    # The Host value is only written to the access log here; it selects no upstream and builds no URL.
    "log_format skopos '$host $remote_addr - $remote_user [$time_local] '\n"  # nosemgrep: generic.nginx.security.request-host-used.request-host-used
    '''                  '"$request" $status $body_bytes_sent "$http_referer" "$http_user_agent"';'''
)

# Match both the route and the Hub key prefix. Referer and $request are raw HTTP
# strings; nginx's normalized $uri alone can also change after an internal redirect.
SENSITIVE = (
    r"(?:/|%2f)+(?:m|%6d)(?:c|%63)(?:p|%70)(?:/|%2f)+(?:k|%6b)(?:/|%2f)"
    r"|(?:a|%61)(?:i|%69)(?:m|%6d)(?:k|%6b)(?:_|%5f)"
)


def privacy_maps(original_request: str) -> str:
    return (
        'map "$uri $request" $skopos_safe_request {\n'
        f'    default {original_request};\n'
        f'    "~*{SENSITIVE}" "$request_method /mcp/k/[redacted] $server_protocol";\n'
        '}\n'
        'map $http_referer $skopos_safe_referer {\n'
        '    default $http_referer;\n'
        f'    "~*{SENSITIVE}" "[redacted]";\n'
        '}'
    )


def patch_config(text: str) -> str:
    matches = list(ACCESS.finditer(text))
    main_logs = re.findall(r"(?m)^[ \t]*access_log[ \t]+/var/log/nginx/access\.log(?=[\s;])", text)
    if len(matches) != 1 or len(main_logs) != 1:
        raise ValueError("Expected one main /var/log/nginx/access.log using a supported format")
    access = matches[0]
    name = access["format"] or "skopos"
    formats = list(re.finditer(r"(?m)^[ \t]*log_format[ \t]+" + name + r"\b[^;]+;", text))
    if len(formats) > 1 or (access["format"] and not formats):
        raise ValueError(f"Expected a single {name} log format in nginx.conf")

    original = formats[0][0] if formats else INITIAL_FORMAT
    if "$skopos_safe_request" in original and "$skopos_safe_referer" in original:
        for variable in ("$request", "$request_redacted"):
            if privacy_maps(variable) in text and access["format"]:
                return text
        raise ValueError("Existing SKOPOS privacy maps differ; leaving nginx.conf untouched")
    if "$skopos_safe_" in text:
        raise ValueError("Conflicting SKOPOS map variables; leaving nginx.conf untouched")

    # Preserve combined_redacted's existing filter as the default. Keep other
    # format fields, its name and any access_log buffering or conditions intact.
    request_field = "$request_redacted" if "$request_redacted" in original else "$request"
    request_token = re.compile(re.escape(request_field) + r"(?!\w)")
    if (len(request_token.findall(original)) != 1 or original.count("$http_referer") != 1
            or re.search(r"\$(?:request|request_uri|request_redacted|uri|args|query_string)\b",
                         request_token.sub("", original))):
        raise ValueError(f"Unsupported fields in {name}; leaving nginx.conf untouched")
    safe_format = request_token.sub("$skopos_safe_request", original).replace(
        "$http_referer", "$skopos_safe_referer"
    )
    block = privacy_maps(request_field) + "\n\n" + safe_format
    if not access["format"]:
        updated_access = access["indent"] + "access_log /var/log/nginx/access.log skopos" + access["options"] + ";"
        text = text[:access.start()] + updated_access + text[access.end():]
    if formats:
        return text.replace(original, block, 1)
    return text[:access.start()] + block + "\n\n" + text[access.start():]


def main() -> int:
    conf = CONF.resolve(strict=True)
    original = conf.read_text()
    try:
        updated = patch_config(original)
    except ValueError as exc:
        print(exc)
        return 1
    if updated == original:
        print("ALREADY_SKOPOS_FORMAT")
        return 0
    with tempfile.NamedTemporaryFile(dir=conf.parent, prefix=".skopos-nginx-", delete=False) as handle:
        candidate = Path(handle.name)
    try:
        candidate.write_text(updated)
        subprocess.run(["nginx", "-t", "-c", str(candidate)], check=True)
        if conf.read_text() != original:
            raise RuntimeError("nginx.conf changed during validation")
        info = conf.stat()
        if (info.st_uid, info.st_gid) != (candidate.stat().st_uid, candidate.stat().st_gid):
            os.chown(candidate, info.st_uid, info.st_gid)
        shutil.copystat(conf, candidate)
        try:
            os.link(conf, BACKUP)
        except FileExistsError:
            pass
        os.replace(candidate, conf)
    finally:
        candidate.unlink(missing_ok=True)
    print("PATCHED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
