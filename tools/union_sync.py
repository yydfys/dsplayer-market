#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
综合仓服务器侧合并（在 GitHub Actions 内运行，不占本地带宽）

用法：
  python3 tools/union_sync.py --union <综合仓工作副本> --src <源仓根目录> \
      [--config tools/sources.json] [--reason 触发原因]

合并规则（与容器侧旧实现一致）：
  ① 文件只增不删：综合仓内已入库的路径永不删除
  ② 同路径内容不同 → 覆盖；被覆盖的旧字节转存 rescue/<YYYYMMDD>/<线名>/<原路径>
  ③ 综合仓自家元数据（README.md / icons/market.png / check_market.py）
     固定取第一条线，后线同名文件转存（不覆盖招牌）
  ④ market.json 按 id 合并：同 id 取新 / 新 id 追加 / 线里删掉的 id 保留 / updatedAt 取最新
"""
import argparse
import filecmp
import json
import os
import shutil
import subprocess
import sys
import time

PROTECT = ("README.md", "icons/market.png", "check_market.py")


def log(msg):
    print(msg, flush=True)


def git(args, cwd=None):
    p = subprocess.run(["git"] + args, cwd=cwd,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if p.returncode != 0:
        raise RuntimeError("git %s 失败: %s" % (" ".join(args), (p.stdout or "").strip()[:600]))
    return p.stdout or ""


def same(a, b):
    try:
        return filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def archive(arch_path, src_file):
    """转存字节；已存在且一致则不重复写。返回 1=写了 0=跳过"""
    if os.path.exists(arch_path) and same(arch_path, src_file):
        return 0
    os.makedirs(os.path.dirname(arch_path), exist_ok=True)
    shutil.copy2(src_file, arch_path)
    return 1


# Directories never mirrored from a source repo:
#   .git    - VCS noise.
#   .github - would drag a source repo's own CI workflows into this repo. Adding
#             or editing a workflow file requires the `workflows` permission, which
#             the Actions token does not have, so one upstream .github/workflows/*.yml
#             made EVERY union push fail with
#             "refusing to allow a GitHub App to create or update workflow ... without
#             workflows permission" (field report: 10 consecutive failures from
#             2026-11-06 to 2026-11-09, market.json frozen the whole time).
SKIP_DIRS = (".git", ".github")


def walk_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            full = os.path.join(dirpath, name)
            yield os.path.relpath(full, root).replace(os.sep, "/"), full


def load_doc(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


# HGDG 是已发布的安装标识。只给 JMW 这一个插件设置别名。
_APP_IDS = frozenset(("dsplayer", "dsplayer-arm32", "dsplayer-win", "dsplayer-win-setup"))


def _hongguo(row, repo=None):
    if not isinstance(row, dict):
        return row
    if (row.get("id") == "hgdj" and row.get("name") == "红果短剧"
            and repo in (None, "yydfys/dsplayer-plugin-jmw")):
        return dict(row, id="HGDG")
    return row


def _prefer_hongguo(old, new):
    import re
    def version(row):
        s = str(row.get("version", "")).lstrip("vV")
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", s):
            raise ValueError("红果短剧版本无法比较，请核对索引")
        nums = [int(x) for x in s.split(".")]
        while nums and nums[-1] == 0:
            nums.pop()
        return tuple(nums)
    if any(x.get("name") != "红果短剧" for x in (old, new)):
        raise ValueError("HGDG 标识冲突")
    a, b = version(old), version(new)
    if a == b:
        if not old.get("md5") or old["md5"].lower() != str(new.get("md5", "")).lower():
            raise ValueError("红果短剧同版本校验值不同，请人工核对")
        return old
    return new if b > a else old


def _normalize_base(rows):
    out, pos, canonical = [], None, False
    for raw in rows:
        row = _hongguo(raw)
        if not isinstance(row, dict) or row.get("id") != "HGDG":
            out.append(row)
            continue
        native = raw["id"] == "HGDG"
        if pos is None:
            pos, canonical = len(out), native
            out.append(row)
        else:
            prior = out[pos]
            out[pos] = (_prefer_hongguo(row, prior) if native and not canonical
                        else _prefer_hongguo(prior, row))
            if out[pos] is row:
                canonical = native
    return out


def _check_hongguo(root, rows):
    import hashlib
    for row in rows:
        if not isinstance(row, dict) or row.get("id") != "HGDG":
            continue
        rel = row.get("url", "")
        if not rel.startswith("packages/") or ".." in rel.split("/"):
            raise ValueError("红果短剧下载路径异常")
        path = os.path.join(root, rel)
        digest = hashlib.md5()
        with open(path, "rb") as package:
            for chunk in iter(lambda: package.read(1048576), b""):
                digest.update(chunk)
        actual_md5 = digest.hexdigest()
        indexed_md5 = str(row.get("md5", "")).lower()
        if actual_md5 != indexed_md5:
            raise ValueError("红果短剧文件 MD5 与索引不一致，停止推送: %s 实际 %s(%s B) ≠ 索引 %s"
                             % (rel, actual_md5, os.path.getsize(path), indexed_md5 or "<空>"))
        import zipfile
        with zipfile.ZipFile(path) as package:
            if package.testzip():
                raise ValueError("红果短剧 ZIP 校验失败，停止推送")
            meta = json.loads(package.read("plugin.json"))
            if str(meta.get("version")) != str(row.get("version")):
                raise ValueError("红果短剧包内版本与索引不一致，停止推送")
        actual = os.path.getsize(path)
        if actual != int(row["size"]):
            log("红果短剧 MD5/ZIP/版本通过，修正索引大小 %s → %s" % (row["size"], actual))
            row["size"] = actual


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--union", required=True, help="综合仓工作副本目录")
    ap.add_argument("--src", required=True, help="各线源仓 clone 的根目录")
    ap.add_argument("--config", default="tools/sources.json", help="监控清单配置")
    ap.add_argument("--reason", default="同步后", help="触发原因（只进日志/提交信息）")
    a = ap.parse_args()

    union = os.path.abspath(a.union)
    src_root = os.path.abspath(a.src)
    with open(a.config, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    lines = cfg.get("lines") or []
    if not lines:
        log("❌ 配置里没有 lines，退出")
        return 1
    name = cfg.get("name") or "DsPlayer 综合插件市场"
    desc = cfg.get("desc") or "dsplayer 插件市场（上游两条线合并镜像 · 只增不删 · 上游删包也能装）"
    today = time.strftime("%Y%m%d")

    base_doc = load_doc(os.path.join(union, "market.json")) or {}
    base = _normalize_base(base_doc.get("plugins") or [])
    owned_apks = {e.get("url") for e in base if isinstance(e, dict) and e.get("id") in _APP_IDS}
    stamps = [base_doc.get("updatedAt") or ""]
    logo = base_doc.get("logo") or None

    added = over = kept = archn = 0
    report = []

    for idx, line in enumerate(lines):
        repo = line["repo"]
        branch = line.get("branch", "main")
        label = line.get("label", repo)
        src = os.path.join(src_root, "line%d" % idx)
        shutil.rmtree(src, ignore_errors=True)
        url = "https://github.com/%s.git" % repo
        log("  ↳ 拉取 %s (%s) …" % (repo, branch))
        try:
            git(["clone", "--depth", "1", "--single-branch", "--branch", branch, "-q", url, src])
        except RuntimeError as e:
            log("  ⚠️ %s 拉取失败，本轮跳过该线（已在库内容保持不动）: %s" % (label, e))
            continue

        nfile = 0
        safe = label.replace("/", "_")
        # 先把「源路径 → 落库路径」排好序再去重，避免同一目标路径被仓内两个文件
        # 以不确定的顺序互相覆盖（实例：JMW 仓同时有 packages/hgdj.zip 和旧名
        # packages/红果短剧-插件.zip，两者都映射到 packages/红果短剧-插件.zip，
        # 旧文件后写会把新包盖成旧字节，随后 _check_hongguo 报 MD5 不一致停推）。
        entries = []
        for src_rel, full in walk_files(src):
            if src_rel == "market.json" or src_rel in owned_apks:
                continue
            target = src_rel
            if repo == "yydfys/dsplayer-plugin-jmw" and src_rel == "packages/hgdj.zip":
                target = "packages/红果短剧-插件.zip"
            entries.append((target, src_rel, full))
        entries.sort(key=lambda e: (e[0], e[1]))
        seen_targets = {}
        for target, src_rel, full in entries:
            if target in seen_targets:
                log("  ⚠️ %s：跳过重复映射 %s → %s（已由 %s 占用）"
                    % (label, src_rel, target, seen_targets[target]))
                continue
            seen_targets[target] = src_rel
            rel = target
            dest = os.path.join(union, rel)
            if not os.path.exists(dest):
                os.makedirs(os.path.dirname(dest) or union, exist_ok=True)
                shutil.copy2(full, dest)
                added += 1
                nfile += 1
            elif not same(full, dest):
                arch = os.path.join(union, "rescue", today, safe, rel)
                if idx != 0 and rel in PROTECT:
                    archn += archive(arch, full)
                else:
                    archn += archive(arch, dest)
                    shutil.copy2(full, dest)
                    over += 1
                    nfile += 1
            else:
                kept += 1

        doc = load_doc(os.path.join(src, "market.json"))
        if doc:
            inc = doc.get("plugins") or []
            index = {}
            for i, e in enumerate(base):
                if isinstance(e, dict) and e.get("id"):
                    index[e["id"]] = i
            nnew = nupd = 0
            for e in inc:
                if not isinstance(e, dict) or not e.get("id"):
                    continue
                e = _hongguo(e, repo)
                if repo == "yydfys/dsplayer-plugin-jmw" and e.get("id") == "HGDG":
                    e = dict(e, url="packages/红果短剧-插件.zip")
                pid = e["id"]
                if pid in index:
                    if pid in _APP_IDS:  # 本体由独立发布器维护
                        continue
                    if pid == "HGDG":
                        e = _prefer_hongguo(base[index[pid]], e)
                    base[index[pid]] = e
                    nupd += 1
                else:
                    base.append(e)
                    index[pid] = len(base) - 1
                    nnew += 1
            stamps.append(doc.get("updatedAt") or "")
            if idx == 0 and doc.get("logo"):
                logo = doc["logo"]
            report.append("  · %s：新增文件 %d，索引 +%d / 覆盖 %d（现 %d 条）" % (label, nfile, nnew, nupd, len(base)))
        else:
            report.append("  · %s：未读到 market.json（跳过索引合并，文件 %d 个）" % (label, nfile))

        shutil.rmtree(src, ignore_errors=True)

    stamps = sorted([s for s in stamps if s])
    updated = stamps[-1] if stamps else time.strftime("%Y-%m-%d")

    out = {
        "name": name,
        "desc": desc,
        "logo": logo or "icons/market.png",
        "updatedAt": updated,
        "plugins": base,
    }
    _check_hongguo(union, base)
    tmp = os.path.join(union, ".market.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, os.path.join(union, "market.json"))

    log("📦 合并完成（%s）：文件 新增 %d · 覆盖 %d · 原样 %d · 归档 %d ｜ 索引 %d 条 ｜ updatedAt %s"
        % (a.reason, added, over, kept, archn, len(base), updated))
    for r in report:
        log(r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
