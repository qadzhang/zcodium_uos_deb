#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""取得或更新 ZCodium 上游源码镜像，并用 GitHub 官方 API 核对镜像站送来的内容。

┌─ What : 源码目录不存在时完整克隆上游（优先镜像站，失败再走官方地址）；已存在时拉取最新的分支和标签。
│         两种情况都用 GitHub 官方 API（直连）核对 main 与各标签的提交号，最后切换到指定的标签或分支。
│ Why  : 本项目的一切都建立在上游源码之上，而且要随上游更新持续维护。GitHub 直连在国内经常不通，
│         所以要走镜像站；镜像站只是传输通道，必须用官方 API 证明它送来的提交号与官方一致
│         （提交号覆盖整段历史，提交号一致即内容一致）。
│ Who  : 第一次搭建时；上游发布新版本之后。
│ When : 手工运行。克隆必须完整（不带 --depth）：三方合并和重新生成补丁都要用到提交历史。
│ Where: 源码目录默认是 项目/ZCodium/；远程名 origin 指向镜像站，official 指向官方地址。
│ How  : 伪代码：
│         1. 源码目录不存在 → git clone --no-tags <镜像站>；失败 → <官方地址>
│            添加远程 official；git fetch origin --tags
│         2. 已存在 → 源码里有未提交改动（多半是补丁）时，要求先撤销：--reverse-patches 代劳，否则报错
│            git fetch origin --tags；失败 → git fetch official --tags
│         3. 调官方 API：/git/ref/heads/main 与 /tags；逐个比对本地提交号；不一致或 API 不通 → 报错
│            （--no-verify 跳过，仅限明确知道自己在做什么时）
│         4. --tag 切到标签；--branch 切到分支；都不给时切到 patches/BASELINE.json 记录的基线提交所在的标签
│         5. 提示下一步运行 apply_patches.py
"""

import argparse
import json
import shutil
import sys
import urllib.request
from pathlib import Path

from common import (
    PROJECT_DIR,
    SOURCE_DIR,
    UPSTREAM_MIRROR_REPO,
    UPSTREAM_REPO,
    die,
    git,
    log,
    run,
    warn,
)

GITHUB_API = "https://api.github.com/repos/ZCodium-project/ZCodium"
APPLY_PATCHES = Path(__file__).resolve().parent / "apply_patches.py"
BASELINE_FILE = PROJECT_DIR / "patches" / "BASELINE.json"
# 网络卡住时的保护：60 秒内速率低于 1 KB/s 就判失败，换下一个地址。
GIT_NETWORK_OPTIONS = ["-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=60"]


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="取得或更新 ZCodium 上游源码镜像（经镜像站，并与 GitHub 官方 API 核对）。")
    parser.add_argument("--tag", help="切换到这个标签（例如 v1.20.0）")
    parser.add_argument("--branch", help="切换到这个分支（例如 main）")
    parser.add_argument("--reverse-patches", action="store_true", help="源码里有补丁改动时，先自动撤销补丁再更新")
    parser.add_argument("--no-verify", action="store_true", help="不与 GitHub 官方 API 核对（不推荐）")
    return parser.parse_args(argv)


def api_json(path: str) -> object:
    """调用 GitHub 官方 API 并解析 JSON。"""
    request = urllib.request.Request(f"{GITHUB_API}{path}", headers={"User-Agent": "zcodium-uos-deb/1.0", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode("utf-8"))


def clone_source() -> None:
    """完整克隆上游到源码目录：先镜像站，后官方。"""
    if SOURCE_DIR.exists():
        die(f"{SOURCE_DIR} 已存在但不是 git 仓库，请先检查该目录")
    for url in (UPSTREAM_MIRROR_REPO, UPSTREAM_REPO):
        log(f"克隆 {url}")
        result = run(["git", *GIT_NETWORK_OPTIONS, "clone", "--no-tags", "--progress", url, str(SOURCE_DIR)], cwd=PROJECT_DIR, check=False)
        if result.returncode == 0:
            break
        warn(f"从 {url} 克隆失败，尝试下一个地址")
        shutil.rmtree(SOURCE_DIR, ignore_errors=True)
    else:
        die("无法从镜像站或官方地址克隆上游")
    git("remote", "add", "official", UPSTREAM_REPO)
    fetch_tags()


def fetch_tags() -> None:
    """拉取分支与全部标签：先镜像站（origin），失败再官方（official）。"""
    for remote in ("origin", "official"):
        log(f"拉取 {remote} 的分支与标签")
        if git(*GIT_NETWORK_OPTIONS, "fetch", remote, "--tags", check=False).returncode == 0:
            return
        warn(f"从 {remote} 拉取失败，尝试下一个远程")
    die("无法从镜像站或官方地址拉取上游更新，请检查网络后重试")


def verify_against_github() -> None:
    """用官方 API 核对本地 main 与各标签的提交号。

    ┌─ What : 读取官方的 refs/heads/main 与 tags 列表，与本地 git rev-parse 的结果逐个比对。
    │ Why  : 镜像站可能被篡改或缓存了旧内容。提交号是整段历史的内容摘要，官方与本地一致即可信。
    │ Who  : main。
    │ When : 每次克隆或拉取之后。
    │ Where: 只读。
    │ How  : 伪代码：
    │         1. 取官方 main 的提交号，与本地 origin/main 比对
    │         2. 取官方标签表（每页 100 个，翻页取完），逐个与本地标签指向的提交比对
    │         3. 有任何不一致 → die，并列出差异
    """
    try:
        official_main = api_json("/git/ref/heads/main")["object"]["sha"]
        tags: dict = {}
        page = 1
        while True:
            batch = api_json(f"/tags?per_page=100&page={page}")
            if not batch:
                break
            tags.update({item["name"]: item["commit"]["sha"] for item in batch})
            if len(batch) < 100:
                break
            page += 1
    except OSError as error:
        die(f"无法访问 GitHub 官方 API（{error}），不能确认镜像站内容是否可信；确有必要时用 --no-verify 跳过核对")

    local_main = git("rev-parse", "origin/main").stdout.strip()
    mismatches = [] if local_main == official_main else [f"main：本地 {local_main}，官方 {official_main}"]
    for name, sha in sorted(tags.items()):
        result = git("rev-parse", f"{name}^{{commit}}", check=False)
        local_sha = result.stdout.strip() if result.returncode == 0 else "（本地没有这个标签）"
        if local_sha != sha:
            mismatches.append(f"{name}：本地 {local_sha}，官方 {sha}")
    if mismatches:
        die("本地镜像与 GitHub 官方不一致，不要使用这份源码：\n  " + "\n  ".join(mismatches))
    log(f"与 GitHub 官方核对一致：main 与 {len(tags)} 个标签的提交号全部相同")


def baseline_tag() -> str:
    """补丁基线提交所在的标签（见 patches/BASELINE.json）；找不到时返回空串。"""
    if not BASELINE_FILE.is_file():
        return ""
    commit = json.loads(BASELINE_FILE.read_text(encoding="utf-8")).get("commit", "")
    result = git("tag", "--points-at", commit, check=False)
    tags = [tag for tag in result.stdout.split() if tag]
    # 同一提交可能有多个标签（例如 v3.14.7 与它的 audit 标签）；优先不带 audit 字样的正式版。
    return next((tag for tag in tags if "audit" not in tag), tags[0] if tags else "")


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.tag and args.branch:
        die("--tag 与 --branch 只能给一个")
    if not (SOURCE_DIR / ".git").exists():
        clone_source()
    else:
        status = git("status", "--porcelain").stdout.strip()
        if status:
            if not args.reverse_patches:
                die("源码里有未提交的改动（多半是已应用的补丁）。更新前先撤销：scripts/apply_patches.py --reverse，或加 --reverse-patches 让本脚本代劳")
            log("先撤销补丁")
            run([sys.executable, str(APPLY_PATCHES), "--reverse"])
            remaining = git("status", "--porcelain").stdout.strip()
            if remaining:
                die("撤销补丁后源码仍有改动，请手工处理：\n" + remaining)
        fetch_tags()
    if not args.no_verify:
        verify_against_github()
    else:
        warn("已跳过与 GitHub 官方 API 的核对")

    target = args.tag or args.branch or baseline_tag()
    if target:
        log(f"切换到 {target}")
        git("-c", "advice.detachedHead=false", "checkout", target)
    head = git("rev-parse", "HEAD").stdout.strip()
    log(f"源码就绪：{SOURCE_DIR}（HEAD {head[:12]}）")
    log("下一步：scripts/apply_patches.py 应用补丁（上游改了补丁涉及的位置时会三方合并，有冲突会停下）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
