#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sync_state.py — 公有脚本仓库 <-> 私有状态仓库 的 token / 日志同步助手

设计要点：
  * 公有仓库只放脚本，不放任何 token；本文档在公有仓库里是安全的。
  * 私有仓库（默认 workbuddy-token-state）存放轮换后的 token 状态与每次运行日志。
  * 只用 GitHub Contents API + Python 标准库，无需 git clone 私有仓库，
    因此公有仓库的 checkout 不需要配置任何写权限。

用法：
  python sync_state.py pull                  # 拉取状态文件到当前目录
  python sync_state.py push daily            # 推送状态文件 + run.log 到私有仓库
  python sync_state.py push trae             # 推送状态文件 + trae.log 到私有仓库

环境变量：
  WB_STATE_PAT     【必填】能读写私有仓库的 PAT（repo 权限）
  STATE_REPO       私有仓库名，默认 workbuddy-token-state
  STATE_BRANCH     私有仓库分支，默认 main
  GITHUB_REPOSITORY 由 Actions 自动注入，用于推导 owner

状态文件清单（在私有仓库根目录，与脚本同目录）：
  wb_refresh_tokens.json    WorkBuddy 轮换后的 token（含 AT/RT）
  .trae_token_cache.json    Trae 轮换后的 token 缓存
  .trae_checkin_state.json  Trae 9074 冷却 / 当日已签状态（多轮补签的关键）
  trae-*.json               Trae 账号凭据文件（如有）
日志：logs/YYYYMMDD-HHMMSS-<tag>.log
"""

import base64
import datetime
import json
import os
import sys
import urllib.error
import urllib.request

API = "https://api.github.com"

STATE_FILES = [
    "wb_refresh_tokens.json",
    ".trae_token_cache.json",
    ".trae_checkin_state.json",
]

LOG_FILES = {
    "daily": "run.log",
    "trae": "trae.log",
}


def die(msg):
    print("[sync_state] ERROR: %s" % msg, file=sys.stderr)
    sys.exit(1)


def config():
    pat = os.environ.get("WB_STATE_PAT", "").strip()
    if not pat:
        die("缺少 WB_STATE_PAT 环境变量")
    repo_full = os.environ.get("STATE_REPO", "workbuddy-token-state").strip()
    if "/" in repo_full:
        owner, repo = repo_full.split("/", 1)
    else:
        gh_repo = os.environ.get("GITHUB_REPOSITORY", "")
        owner = gh_repo.split("/")[0] if "/" in gh_repo else os.environ.get("GITHUB_ACTOR", "")
        repo = repo_full
    if not owner or not repo:
        die("无法确定私有仓库 owner/repo，请检查 STATE_REPO 与 GITHUB_REPOSITORY")
    branch = os.environ.get("STATE_BRANCH", "main").strip() or "main"
    return owner, repo, branch, pat


def api(method, path, token, body=None):
    url = API + path
    data = None
    headers = {
        "Authorization": "Bearer %s" % token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "sync-state",
    }
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return 404, {}
        raw = e.read().decode("utf-8", "replace")
        die("GitHub API %s %s 失败: HTTP %d %s" % (method, path, e.code, raw[:200]))
    except Exception as e:
        die("GitHub API %s %s 异常: %s" % (method, path, e))


def remote_path(owner, repo, path):
    return "/repos/%s/%s/contents/%s" % (owner, repo, path)


def pull():
    owner, repo, branch, pat = config()
    print("[sync_state] 从 %s/%s 拉取状态文件 (branch=%s)" % (owner, repo, branch))
    for name in STATE_FILES:
        status, obj = api(
            "GET",
            remote_path(owner, repo, name) + "?ref=" + branch,
            pat,
        )
        if status == 200 and obj.get("content"):
            content = obj["content"].replace("\n", "")
            with open(name, "wb") as f:
                f.write(base64.b64decode(content))
            print("[sync_state]   + %s (%d bytes)" % (name, os.path.getsize(name)))
        else:
            print("[sync_state]   - %s (首次运行，将由脚本从 Secrets 自举生成)" % name)

    # Trae 账号凭据文件：目录中所有 trae-*.json
    status, listing = api(
        "GET",
        remote_path(owner, repo, "") + "?ref=" + branch,
        pat,
    )
    if status == 200 and isinstance(listing, list):
        for item in listing:
            name = item.get("name", "")
            if name.startswith("trae-") and name.endswith(".json"):
                st, obj = api(
                    "GET",
                    remote_path(owner, repo, name) + "?ref=" + branch,
                    pat,
                )
                if st == 200 and obj.get("content"):
                    with open(name, "wb") as f:
                        f.write(base64.b64decode(obj["content"].replace("\n", "")))
                    print("[sync_state]   + %s" % name)


def upload(owner, repo, branch, pat, name, local_file, message):
    if not os.path.isfile(local_file):
        print("[sync_state]   跳过 %s（本地不存在）" % name)
        return False
    with open(local_file, "rb") as f:
        content_b64 = base64.b64encode(f.read()).decode("ascii")

    status, obj = api(
        "GET",
        remote_path(owner, repo, name) + "?ref=" + branch,
        pat,
    )
    sha = obj.get("sha") if status == 200 else None
    body = {
        "message": message,
        "content": content_b64,
        "branch": branch,
    }
    if sha:
        body["sha"] = sha
    api("PUT", remote_path(owner, repo, name), pat, body)
    print("[sync_state]   ^ %s" % name)
    return True


def push(tag):
    if tag not in LOG_FILES:
        die("未知 tag: %s（可选: %s）" % (tag, ", ".join(LOG_FILES)))
    owner, repo, branch, pat = config()
    print("[sync_state] 推送状态文件到 %s/%s (branch=%s)" % (owner, repo, branch))

    for name in STATE_FILES:
        if os.path.isfile(name):
            upload(owner, repo, branch, pat, name, name, "chore: update token state [%s]" % tag)
        else:
            print("[sync_state]   跳过 %s（本地不存在）" % name)

    # 账号凭据文件 trae-*.json
    for name in sorted(os.listdir(".")):
        if name.startswith("trae-") and name.endswith(".json"):
            upload(owner, repo, branch, pat, name, name, "chore: update trae account [%s]" % tag)

    # 日志：追加时间戳文件名，保留历史
    local_log = LOG_FILES[tag]
    if os.path.isfile(local_log):
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
        remote_log = "logs/%s-%s.log" % (ts, tag)
        upload(owner, repo, branch, pat, remote_log, local_log, "chore: upload %s log" % tag)
    else:
        print("[sync_state]   跳过日志（本地不存在 %s）" % local_log)


def main():
    if len(sys.argv) < 2:
        die("用法: sync_state.py pull | push <daily|trae>")
    cmd = sys.argv[1].lower()
    if cmd == "pull":
        pull()
    elif cmd == "push":
        push(sys.argv[2].lower() if len(sys.argv) > 2 else "daily")
    else:
        die("未知命令: %s" % cmd)


if __name__ == "__main__":
    main()
