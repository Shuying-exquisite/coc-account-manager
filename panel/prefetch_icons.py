# -*- coding: utf-8 -*-
"""把上游图鉴里所有建筑/兵种/英雄/装备图标（含 main 大图）提前下载到本地 icons_cache。

只用标准库，容器里不需要 Pillow / requests。可重复执行，已存在的文件会跳过。
用法：
    python3 prefetch_icons.py            # 拉全量（约 1900 个文件）
    python3 prefetch_icons.py --limit 50 # 只补前 50 个
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
CATALOG_FILE = os.path.join(ROOT, "icon_catalog.json")
INDEX_FILE = os.path.join(ROOT, "upstream", "catalog_index.json")
ICON_DIR = os.path.join(ROOT, "icons_cache")
BASE = "https://cocglxt.top"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126 Safari/537.36")

_lock = threading.Lock()
_stat = {"ok": 0, "skip": 0, "fail": 0, "done": 0, "total": 0}
_fail_urls = []


def _fetch(url, path, tries=2):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Referer": BASE + "/coc/tools/cn-query",
                "Accept": "image/webp,image/*,*/*;q=0.8",
            })
            with urllib.request.urlopen(req, timeout=25) as r:
                body = r.read()
            if len(body) > 300:
                tmp = path + ".part"
                with open(tmp, "wb") as f:
                    f.write(body)
                os.replace(tmp, path)
                return True
        except (urllib.error.URLError, urllib.error.HTTPError, OSError):
            if i + 1 < tries:
                time.sleep(0.6 + i)
    return False


def build_jobs():
    jobs = []
    try:
        cat = json.load(open(CATALOG_FILE, encoding="utf-8"))
    except Exception as e:
        print("读 icon_catalog.json 失败：%s" % e)
        cat = {}
    for cid, ent in cat.items():
        for lv, url in ent.items():
            if not url:
                continue
            full = url if str(url).startswith("http") else BASE + str(url)
            jobs.append((full, os.path.join(ICON_DIR, "%s_%s.webp" % (cid, lv))))
    try:
        idx = json.load(open(INDEX_FILE, encoding="utf-8"))
        ents = (idx.get("iconAssets") or {}).get("entities") or {}
        for cid, v in ents.items():
            url = v.get("main") or ""
            if not url:
                continue
            full = url if url.startswith("http") else BASE + url
            jobs.append((full, os.path.join(ICON_DIR, "%s_main.webp" % cid)))
    except Exception:
        pass
    return jobs


def _trim_all(quiet=False):
    """容器里有 Pillow 就顺手把透明边裁掉，详情页首帧不用再算一遍。"""
    try:
        from trim_icons import trim_one
    except Exception:
        return 0
    n = 0
    for f in os.listdir(ICON_DIR):
        if not f.endswith(".webp") or f.endswith("_t.webp"):
            continue
        try:
            if trim_one(os.path.join(ICON_DIR, f)):
                n += 1
        except Exception:
            pass
    if not quiet:
        print("裁边完成 %d 个" % n, flush=True)
    return n


def prefetch(workers=12, limit=0, quiet=False):
    os.makedirs(ICON_DIR, exist_ok=True)
    jobs = build_jobs()
    if limit:
        jobs = jobs[:limit]
    _stat["total"] = len(jobs)

    def work(job):
        url, path = job
        if os.path.exists(path) and os.path.getsize(path) > 300:
            with _lock:
                _stat["skip"] += 1
                _stat["done"] += 1
            return
        ok = _fetch(url, path)
        with _lock:
            _stat["done"] += 1
            if ok:
                _stat["ok"] += 1
            else:
                _stat["fail"] += 1
                _fail_urls.append(url)
            if not quiet and _stat["done"] % 100 == 0:
                print("进度 %d/%d 新下载 %d 跳过 %d 失败 %d" % (
                    _stat["done"], _stat["total"], _stat["ok"],
                    _stat["skip"], _stat["fail"]), flush=True)

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(work, jobs))

    _trim_all(quiet=quiet)

    size = 0
    for f in os.listdir(ICON_DIR):
        try:
            size += os.path.getsize(os.path.join(ICON_DIR, f))
        except OSError:
            pass
    print("完成：共 %d，新下载 %d，已存在 %d，失败 %d，用时 %.1fs，目录 %d 个文件 %.1fMB" % (
        _stat["total"], _stat["ok"], _stat["skip"], _stat["fail"],
        time.time() - t0, len(os.listdir(ICON_DIR)), size / 1048576.0), flush=True)
    if _fail_urls:
        print("失败样例：", flush=True)
        for u in _fail_urls[:5]:
            print("  " + u, flush=True)
    return _stat


if __name__ == "__main__":
    lim = 0
    if "--limit" in sys.argv:
        try:
            lim = int(sys.argv[sys.argv.index("--limit") + 1])
        except Exception:
            lim = 0
    prefetch(limit=lim)
