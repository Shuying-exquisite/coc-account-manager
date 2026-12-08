# -*- coding: utf-8 -*-
"""COC 玩家监控台 v3
- 锁定查询玩家标签，启动即查一次，之后每小时自动更新
- 手动刷新：每小时限 2 次
- 展示结构与上游一致：我的升级 / 我的进度 / 村庄详情，支持主世界与夜世界切换
- 建筑/兵种/英雄按 id+等级显示游戏原图（缓存在本地）
"""
import base64
import calendar
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone

from flask import Flask, jsonify, render_template, request, send_file

import progress_engine as PE

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(ROOT, "state.json")
CATALOG_FILE = os.path.join(ROOT, "icon_catalog.json")
ICON_DIR = os.path.join(ROOT, "icons_cache")
# 临时工人月卡标记：{ "<起号 id>": 1 }，由主站「编辑起号」里的勾选框写入
EXTRA_BUILDER_FILE = os.path.join(ROOT, "extra_builder.json")
# 手动登记的陷阱升级：{ "<起号 id>": [{"id": "12000001", "level": 13}, ...] }
MANUAL_TRAP_FILE = os.path.join(ROOT, "manual_traps.json")
# 活动完成记录：{"items":[{"id","name","created"}], "done":{"<活动 id>":{"<起号 id>": 时间戳}}}
ACTIVITY_FILE = os.path.join(ROOT, "activities.json")
BASE = "https://cocglxt.top"
TZ = timezone(timedelta(hours=8))

CONF = {
    "username": "shijialong",
    "password": "Qweasdzxc123",
    "tag": "#QRCYVJGL0",
    "port": 5084,
    "auto_interval": 3600,
    "manual_per_hour": 2,
}

app = Flask(__name__, template_folder=os.path.join(ROOT, "templates"))
# 挂到公网主站下面时（COC_PANEL_SERVER=1）不许用默认账号兜底
SERVER_MODE = os.environ.get("COC_PANEL_SERVER") == "1"
lock = threading.Lock()
# 多账号 / 多标签会话：key = 账号|标签
SESS = {}
SESS_LOCK = threading.Lock()
_icon_lock = threading.Lock()


class _Resp(object):
    """urllib 的返回包装，接口对齐 requests（status_code / json() / text / content）。"""
    def __init__(self, code, body):
        self.status_code = code
        self.content = body or b""

    @property
    def text(self):
        return self.content.decode("utf-8", "replace")

    def json(self):
        try:
            return json.loads(self.content.decode("utf-8"))
        except Exception:
            return {}


class _Client(object):
    """只用标准库的极简 HTTP 客户端，服务器容器里不用装 requests。"""

    def __init__(self):
        self.headers = {}

    def _req(self, method, url, timeout=30, json_body=None, headers=None):
        h = dict(self.headers)
        h.update(headers or {})
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return _Resp(getattr(r, "status", 200), r.read())
        except urllib.error.HTTPError as e:
            return _Resp(e.code, e.read())
        except Exception as e:
            raise RuntimeError("网络请求失败：%s" % e)

    def get(self, url, timeout=30, headers=None):
        return self._req("GET", url, timeout, None, headers)

    def post(self, url, timeout=30, json=None, headers=None):
        return self._req("POST", url, timeout, json, headers)


_client = _Client()
_client.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126 Safari/537.36",
    "Origin": BASE,
    "Referer": BASE + "/coc/tools/cn-query",
    "Content-Type": "application/json",
})

os.makedirs(ICON_DIR, exist_ok=True)


def load_catalog():
    try:
        with open(CATALOG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


CATALOG = load_catalog()
MAXLVL = {}
for _k, _v in CATALOG.items():
    try:
        MAXLVL[_k] = max(int(x) for x in _v.keys())
    except Exception:
        pass


# ---------------- 图标 ----------------
def catalog_id(i):
    """游戏 id -> 图标库 id。装备/新版实体会先走 canonical 别名表。"""
    s = PE.canonical_id(i)
    if s in CATALOG:
        return s
    s2 = str(i)
    if s2 in CATALOG:
        return s2
    if 106000000 <= i < 107000000:
        alt = str(i - 16000000)
        if alt in CATALOG:
            return alt
    return None


def _int(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def max_level(i):
    cid = catalog_id(i)
    return MAXLVL.get(cid) if cid else None


ICON_MAIN = {}
try:
    _ci = json.load(open(os.path.join(ROOT, "upstream", "catalog_index.json"), encoding="utf-8"))
    for _id, _v in ((_ci.get("iconAssets") or {}).get("entities") or {}).items():
        ICON_MAIN[_id] = _v.get("main") or ""
except Exception:
    pass


def icon_file(i, lv, main=False):
    cid = catalog_id(i)
    if not cid:
        return None

    if main:
        # 上游 catalogMainIcon：兵种/法术/英雄/装备用这张，比等级图裁得更满
        fn = os.path.join(ICON_DIR, "%s_main.webp" % cid)
        if os.path.exists(fn) and os.path.getsize(fn) > 300:
            return fn
        url = ICON_MAIN.get(cid) or ""
        if not url:
            return icon_file(i, lv, False)
        full = url if url.startswith("http") else BASE + url
        with _icon_lock:
            if os.path.exists(fn) and os.path.getsize(fn) > 300:
                return fn
            try:
                r = _client.get(full, timeout=20)
                if r.status_code == 200 and len(r.content) > 300:
                    with open(fn, "wb") as f:
                        f.write(r.content)
                    return fn
            except Exception:
                pass
        return icon_file(i, lv, False)

    ent = CATALOG[cid]
    levels = sorted(int(k) for k in ent.keys())
    if not levels:
        return None
    try:
        want = int(lv)
    except Exception:
        want = levels[-1]
    target = None
    for n in levels:
        if n <= want:
            target = n
    if target is None:
        target = levels[0]
    fn = os.path.join(ICON_DIR, "%s_%s.webp" % (cid, target))
    if os.path.exists(fn) and os.path.getsize(fn) > 300:
        return fn
    url = ent.get(str(target)) or ""
    if not url:
        return None
    full = url if url.startswith("http") else BASE + url
    with _icon_lock:
        if os.path.exists(fn) and os.path.getsize(fn) > 300:
            return fn
        try:
            r = _client.get(full, timeout=20)
            if r.status_code == 200 and len(r.content) > 300:
                with open(fn, "wb") as f:
                    f.write(r.content)
                return fn
        except Exception:
            pass
    return None


# ---------------- 状态 ----------------
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"token": "", "report": None, "captured_at": None, "last_ts": 0,
                "hour": "", "manual": 0, "log": [], "last_error": ""}


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def now_str():
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


def hour_key():
    return datetime.now(TZ).strftime("%Y-%m-%d %H")


def cache_ttl():
    """报告缓存多久算过期。默认 900 秒（和上游 TTL 对齐）。
    想少查几次：在程序目录放一个 ttl.txt 写秒数（例如 3600），重启不用动。"""
    try:
        p = os.path.join(ROOT, "ttl.txt")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                return max(300, int(f.read().strip()))
    except Exception:
        pass
    try:
        return max(300, int(os.environ.get("COC_PANEL_TTL", "900")))
    except Exception:
        return 900


# ---------------- 会话（每个"查询账号+标签"一份） ----------------
def norm_tag(t):
    s = str(t or "").strip().replace(" ", "").replace("%23", "#")
    if s and not s.startswith("#"):
        s = "#" + s
    return s.upper()


def req_ctx():
    """从请求里取 (查询账号, 密码, 玩家标签)；没给就用本地默认配置。"""
    acc = (request.headers.get("X-Coc-Account") or request.args.get("acc") or "").strip()
    pwd = request.headers.get("X-Coc-Pass") or request.args.get("pwd") or ""
    tag = norm_tag(request.headers.get("X-Coc-Tag") or request.args.get("tag") or "")
    if not acc:
        if SERVER_MODE:
            # 公网部署：绝不回退到写死的账号，必须由宿主页按行传进来
            return "", "", tag or CONF["tag"]
        return CONF["username"], CONF["password"], tag or CONF["tag"]
    return acc, pwd, tag or CONF["tag"]


def _blank(acc, pwd, tag):
    return {"tag": tag, "account": acc, "password": pwd, "token": "",
            "report": None, "captured_at": None, "last_ts": 0,
            "hour": "", "manual": 0, "log": [], "last_error": ""}


# ---------------- 每个标签的结果快照（重启不丢，详情页直接命中） ----------------
STATE_DIR = os.path.join(ROOT, "states")
os.makedirs(STATE_DIR, exist_ok=True)


def _snap_path(acc, tag):
    a = re.sub(r"[^0-9A-Za-z_.-]", "", str(acc or "")) or "anon"
    t = str(tag or "").lstrip("#").upper() or "notag"
    return os.path.join(STATE_DIR, "%s_%s.json" % (a, t))


def snap_save(st):
    try:
        p = _snap_path(st.get("account"), st.get("tag"))
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({k: st.get(k) for k in (
                "account", "tag", "report", "captured_at", "last_ts",
                "log", "last_error", "retry_at")}, f, ensure_ascii=False)
        os.replace(tmp, p)
    except Exception:
        pass


def snap_load(acc, tag):
    try:
        with open(_snap_path(acc, tag), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def sess(acc=None, pwd=None, tag=None):
    """取/建本次请求对应的会话。默认账号+默认标签会从 state.json 恢复，保持单标签老行为。"""
    if acc is None:
        acc, pwd, tag = req_ctx()
    tag = norm_tag(tag) or CONF["tag"]
    key = "%s|%s" % (acc, tag)
    with SESS_LOCK:
        st = SESS.get(key)
        if st is None:
            st = _blank(acc, pwd, tag)
            if acc == CONF["username"] and tag == CONF["tag"]:
                old = load_state()
                for k in ("token", "report", "captured_at", "last_ts",
                          "hour", "manual", "log", "last_error"):
                    if k in old:
                        st[k] = old[k]
            snap = snap_load(acc, tag)
            if snap:
                # 容器重启后直接恢复到上次查到的结果，不用等查询
                for k in ("report", "captured_at", "last_ts", "log",
                          "last_error", "retry_at"):
                    if k in snap:
                        st[k] = snap[k]
            SESS[key] = st
        st["account"], st["password"] = acc, pwd
        return st


def persist(st):
    """默认会话写 state.json（兼容老行为），同时每个 账号|标签 各存一份快照。"""
    if st.get("account") == CONF["username"] and st.get("tag") == CONF["tag"]:
        save_state({k: st.get(k) for k in (
            "token", "report", "captured_at", "last_ts",
            "hour", "manual", "log", "last_error")})
    snap_save(st)


def humanize_error(msg):
    """把上游/网络异常翻译成一句人话，原始信息保留在末尾括号里。"""
    m = str(msg or "").strip()
    low = m.lower()
    raw = True
    if "查询过于频繁" in m or ("重试" in m and "T" in m and "Z" in m):
        ra = parse_retry_at(m)
        if ra:
            left = max(0, int(ra - time.time()))
            if left <= 0:
                head = "上游限流刚解除，可以重试了"
            elif left < 60:
                head = "上游限流了，约 %d 秒后可再查" % left
            else:
                head = "上游限流了，约 %d 分 %d 秒后可再查" % (left // 60, left % 60)
        else:
            head = "上游限流了，过 15 分钟左右再查"
        raw = False
    elif "全部" in m and "设备均失败" in m:
        head = "所有云机都没查到（目标玩家可能改名/删号，或 5 台云机同时忙）"
        raw = False
    elif "上游登录失败" in m:
        head = "查询账号或密码不对，或该账号被上游限制，检查这个起号绑定的查询账号"
    elif "429" in m or "限流" in m or "额度" in m:
        head = "触及上游查询额度或间隔限制，等 15 分钟或整点后再试"
    elif "采集超时" in m:
        head = "云机响应超时（>120 秒），已按顺序换过设备"
    elif "建任务失败" in m:
        head = "上游拒绝建任务"
    elif "401" in m or "登录" in m or "token" in low:
        head = "登录态失效，已尝试自动续期"
    elif "timed out" in low or "timeout" in low or "connection" in low:
        head = "连接上游超时，检查本机网络"
    else:
        head = "查询失败"
    if not raw:
        return head
    tail = m if len(m) <= 80 else m[:80] + "…"
    return "%s（%s）" % (head, tail)


_RE_RETRY = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?Z")


def parse_retry_at(msg):
    """上游限流一般会带一句「请于 2026-12-07T15:13:52.336Z 后重试」，转成时间戳。"""
    try:
        m = _RE_RETRY.search(str(msg or ""))
        if not m:
            return 0
        dt = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
        ts = int(calendar.timegm(dt.timetuple()))
        # 上限 1 小时，防止上游给了个离谱的时间把查询永久锁死
        return min(ts, int(time.time()) + 3600)
    except Exception:
        return 0


FAIL_BACKOFF = 120  # 查询失败后至少隔 2 分钟再自动重试，别把上游额度打爆

# 上游限流是按「查询账号 × 云机」算的，所以冷却也必须按账号收敛：
# 同一个账号名下的所有起号共用一份冷却，避免换一行看又去撞一次。
COOL_LOCK = threading.Lock()
COOL = {}  # account -> {"last_try": ts, "retry_at": ts, "last_error": str}


def cool_get(acc):
    with COOL_LOCK:
        d = COOL.get(acc or "")
        return dict(d) if d else {}


def cool_set(acc, **kw):
    with COOL_LOCK:
        COOL.setdefault(acc or "", {}).update(kw)


def cool_clear(acc):
    with COOL_LOCK:
        COOL.pop(acc or "", None)


def retry_wait(st):
    """这个查询账号还要等多少秒才能再去上游查（0 表示可以查）。"""
    now = time.time()
    c = cool_get(st.get("account"))
    if not c:
        return 0
    ra = _int(c.get("retry_at"), 0)
    if ra and now < ra:
        return int(ra - now)
    lt = _int(c.get("last_try"), 0)
    if c.get("last_error") and lt and now - lt < FAIL_BACKOFF:
        return int(FAIL_BACKOFF - (now - lt))
    return 0


def push_log(st, source, ok, msg):
    st.setdefault("log", []).insert(0, {"ts": now_str(), "source": source, "ok": ok, "msg": msg})
    del st["log"][30:]


# ---------------- 上游 ----------------
def token_valid(tok):
    try:
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return data.get("exp", 0) > time.time() + 60
    except Exception:
        return False


def get_token(st, force=False):
    tok = st.get("token") or ""
    if tok and not force and token_valid(tok):
        return tok
    acc = st.get("account") or ("" if SERVER_MODE else CONF["username"])
    pwd = st.get("password") or ("" if SERVER_MODE else CONF["password"])
    if not acc or not pwd:
        raise RuntimeError("这个起号还没锁定查询账号")
    r = _client.post(BASE + "/api/auth/login", timeout=30,
                     json={"username": acc, "password": pwd})
    data = r.json() if r.content else {}
    tok = data.get("token")
    if r.status_code != 200 or not tok:
        raise RuntimeError("上游登录失败（账号 %s）：HTTP %s %s"
                           % (acc, r.status_code, str(data)[:160]))
    st["token"] = tok
    return tok


def H(tok):
    return {"Authorization": "Bearer " + tok}


def pick_device(tok):
    r = _client.get(BASE + "/api/cn-query/devices", headers=H(tok), timeout=30)
    devs = (r.json() or {}).get("devices") or []
    for d in devs:
        if d.get("task_selectable") and d.get("enabled", 1):
            return d
    for d in devs:
        if d.get("enabled", 1):
            return d
    raise RuntimeError("上游没有可用执行设备")


def fetch_player_on(st, dev, tag):
    tok = get_token(st)
    body = {"tag": tag, "query_type": "player", "device_id": dev["id"], "ttl_seconds": 900}
    r = _client.post(BASE + "/api/cn-query/tasks", headers=H(tok), timeout=40, json=body)

    if r.status_code == 429:
        try:
            detail = r.json()
        except Exception:
            detail = {"raw": r.text[:200]}
        raise RuntimeError("上游限流：%s" % json.dumps(detail, ensure_ascii=False)[:300])
    if r.status_code in (401, 403):
        st["token"] = ""
        tok = get_token(st, force=True)
        r = _client.post(BASE + "/api/cn-query/tasks", headers=H(tok), timeout=40, json=body)

    if r.status_code not in (200, 201):
        raise RuntimeError("建任务失败：HTTP %s %s" % (r.status_code, r.text[:200]))
    task = r.json()

    report_id = task.get("report_id")
    source = task.get("source") or "device"
    if report_id and source == "cache":
        d = _client.get(BASE + "/api/cn-query/results/" + report_id, headers=H(tok), timeout=30).json()
        return d, {"source": "cache", "device": dev.get("name"), "captured_at": task.get("captured_at")}

    tid = task.get("task_id")
    if not tid:
        raise RuntimeError("上游未返回 task_id / report_id：%s" % str(task)[:200])
    info = None
    t0 = time.time()
    while time.time() - t0 < 120:
        t = _client.get(BASE + "/api/cn-query/tasks/" + tid, headers=H(tok), timeout=30).json()
        t = (t or {}).get("task") or {}
        if t.get("status") in ("success", "failed", "error"):
            info = t
            break
        time.sleep(3)
    if not info:
        raise RuntimeError("采集超时（>120s）")
    if info.get("status") != "success" or not info.get("result_id"):
        raise RuntimeError("采集失败：%s" % (info.get("detail") or info.get("status")))
    d = _client.get(BASE + "/api/cn-query/results/" + info["result_id"], headers=H(tok), timeout=30).json()
    return d, {"source": "device", "device": dev.get("name"),
               "captured_at": (d.get("capture") or {}).get("captured_at")}


def list_devices(tok):
    """按上游返回顺序列出可选设备（第一台优先）。"""
    r = _client.get(BASE + "/api/cn-query/devices", headers=H(tok), timeout=30)
    devs = (r.json() or {}).get("devices") or []
    out = [d for d in devs if d.get("task_selectable") and d.get("enabled", 1)]
    if not out:
        out = [d for d in devs if d.get("enabled", 1)]
    if not out:
        raise RuntimeError("上游没有可用执行设备")
    return out


def fetch_player(st, tag):
    """首选设备失败就顺延下一台，直到有一台出结果。"""
    tok = get_token(st)
    devs = list_devices(tok)
    errs = []
    for i, dev in enumerate(devs):
        name = dev.get("name") or dev.get("id")
        try:
            d, meta = fetch_player_on(st, dev, tag)
            if i:
                meta["failover_from"] = [e.split(":")[0] for e in errs]
                meta["failover_note"] = "前 %d 台失败后切到 %s" % (i, name)
            return d, meta
        except Exception as e:
            errs.append("%s: %s" % (name, str(e)[:160]))
            continue
    raise RuntimeError("全部 %d 台设备均失败 → %s" % (len(devs), " | ".join(errs)))


def do_query(st, source="auto"):
    acc = st.get("account") or ""
    wait = retry_wait(st)
    if wait > 0 and source != "manual_force":
        return {"ok": False,
                "error": "查询账号 %s 刚被上游限流，还要等 %d 分 %d 秒（同一账号下其它起号也一样）"
                         % (acc, wait // 60, wait % 60),
                "cooldown": wait}
    with lock:
        st["last_try"] = int(time.time())
        try:
            data, meta = fetch_player(st, st["tag"])
        except Exception as e:
            raw = str(e)
            ra = parse_retry_at(raw)
            st["retry_at"] = ra
            st["last_error"] = humanize_error(raw)
            st["fail_streak"] = _int(st.get("fail_streak"), 0) + 1
            cool_set(acc, last_try=st["last_try"], retry_at=ra, last_error=st["last_error"])
            push_log(st, source, False, st["last_error"])
            persist(st)
            return {"ok": False, "error": raw}

        st["report"] = data
        st["captured_at"] = meta.get("captured_at") or (data.get("capture") or {}).get("captured_at")
        st["last_ts"] = int(time.time())
        st["last_error"] = ""
        st["retry_at"] = 0
        st["fail_streak"] = 0
        cool_clear(acc)
        if source == "manual":
            st["manual"] = st.get("manual", 0) + 1
        prof = data.get("profile") or {}
        msg = "%s · TH%s · 升级中 %s 项" % (prof.get("gameName") or st["tag"],
                                       prof.get("townHall"), len(prof.get("upgrades") or []))
        push_log(st, source, True, msg + ("（缓存）" if meta.get("source") == "cache" else "（实时）")
                 + ("｜" + meta["failover_note"] if meta.get("failover_note") else ""))
        persist(st)
        # 查询成功就顺手把大本营等级写回主站账号库，不再需要手动点保存
        th_rows = writeback_th(st["tag"], prof.get("townHall"), source)
        return {"ok": True, "meta": meta, "th_rows": th_rows}


def auto_loop():
    time.sleep(1.5)
    while True:
        try:
            do_query(sess(CONF["username"], CONF["password"], CONF["tag"]), "auto")
        except Exception:
            pass
        time.sleep(CONF["auto_interval"])


# ---------------- 常驻查询：每小时自动把 15 个起号刷一遍 ----------------
# 数据库是主站的，只读打开；查询账号/密码直接复用绑定关系，密码用主站模块解密。
DB_FILE = os.environ.get("COC_DB") or "/app/appmods/coc_database.db"
RES_INTERVAL = int(os.environ.get("COC_RESIDENT_INTERVAL", "3600"))   # 每轮间隔
RES_STAGGER = int(os.environ.get("COC_RESIDENT_STAGGER", "45"))       # 每行之间的间隔，别把上游打死
RES_TTL = int(os.environ.get("COC_RESIDENT_TTL", "1800"))             # 30 分钟内查过的本轮跳过
RES_STAGGER_FIRST = int(os.environ.get("COC_RESIDENT_STAGGER_FIRST", "8"))  # 全没缓存时的首轮间隔

RES = {"round_start": 0, "round_end": 0, "ok": 0, "fail": 0, "skip": 0,
       "jobs": 0, "busy": False, "next": 0, "items": [], "last_error": "",
       "th_written": 0}
RES_LOCK = threading.Lock()


def decrypt_pwd(enc):
    try:
        if "/app/appmods" not in sys.path:
            sys.path.insert(0, "/app/appmods")
        import cred_crypto
        return cred_crypto.decrypt(enc) or ""
    except Exception:
        return ""


def load_jobs():
    """从主站 accounts 表取「起号 + 有标签 + 有查询账号」的行。"""
    import sqlite3
    if not os.path.exists(DB_FILE):
        return []
    con = sqlite3.connect("file:%s?mode=ro" % DB_FILE, uri=True, timeout=8)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "select id, account_name, player_tag, query_account, query_password "
            "from accounts where device_number is not null and trim(device_number)<>'' "
            "and trim(coalesce(player_tag,''))<>'' and trim(coalesce(query_account,''))<>'' "
            "order by raising_seq is null, raising_seq, id").fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        pwd = decrypt_pwd(r["query_password"])
        if not pwd:
            continue
        out.append({"id": r["id"], "name": r["account_name"],
                    "acc": str(r["query_account"]).strip(),
                    "pwd": pwd, "tag": norm_tag(r["player_tag"])})
    return out


def writeback_th(tag, th, src=""):
    """把查询到的大本营等级直接写回主站账号库（按玩家标签匹配）。

    返回受影响行数：0 表示标签没匹配到账号，或库里等级本来就一致。
    只在等级 >0 且确实变化时更新，避免每轮都写库。
    """
    th = _int(th, 0)
    t = norm_tag(tag)
    if th <= 0 or not t:
        return 0
    if not os.path.exists(DB_FILE):
        return 0
    import sqlite3
    con = None
    try:
        con = sqlite3.connect(DB_FILE, timeout=15)
        con.execute("pragma busy_timeout=15000")
        cur = con.execute(
            "update accounts set town_hall_level=? "
            "where replace(upper(replace(trim(coalesce(player_tag,'')),' ','')),'#','')=? "
            "and cast(coalesce(town_hall_level,0) as integer)<>?",
            (th, t.replace("#", ""), th))
        n = cur.rowcount or 0
        con.commit()
        if n > 0:
            print("[thwrite] %s TH%d ← 查询结果（%s）" % (t, th, src or "query"), flush=True)
        return n
    except Exception as e:
        print("[thwrite] 写回失败 %s：%s" % (t, e), flush=True)
        return 0
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def resident_round():
    jobs = load_jobs()
    t0 = int(time.time())
    with RES_LOCK:
        RES.update(jobs=len(jobs), round_start=t0, round_end=0, ok=0, fail=0,
                   skip=0, busy=True, items=[], last_error="", th_written=0)
    # 大部分号还没缓存时（刚部署 / 刚导入数据）这一轮快一点，
    # 别让人干等 45 秒 × 15 个号；平时仍按 45 秒错开，不把上游打爆。
    gap = RES_STAGGER
    if jobs:
        filled = sum(1 for j in jobs if has_snapshot(j))
        if filled < max(1, len(jobs) // 2):
            gap = RES_STAGGER_FIRST
    for j in jobs:
        row = {"id": j["id"], "name": j["name"], "tag": j["tag"], "acc": j["acc"]}
        try:
            st = sess(j["acc"], j["pwd"], j["tag"])
            fresh = st.get("last_ts") and (time.time() - _int(st.get("last_ts"))) < RES_TTL
            if fresh:
                row.update(state="fresh", ts=st.get("last_ts"))
                with RES_LOCK:
                    RES["skip"] += 1
                    RES["items"].append(row)
                continue
            wait = retry_wait(st)
            if wait > 0:
                row.update(state="cooling", wait=wait)
                with RES_LOCK:
                    RES["fail"] += 1
                    RES["items"].append(row)
                continue
            res = do_query(st, "resident")
            if res.get("ok"):
                tw = _int(res.get("th_rows"), 0)
                row.update(state="ok", ts=st.get("last_ts"), th=tw)
                with RES_LOCK:
                    RES["ok"] += 1
                    RES["th_written"] += tw
                    RES["items"].append(row)
            else:
                row.update(state="fail", msg=(st.get("last_error") or "")[:100])
                with RES_LOCK:
                    RES["fail"] += 1
                    RES["items"].append(row)
        except Exception as e:
            row.update(state="error", msg=str(e)[:100])
            with RES_LOCK:
                RES["fail"] += 1
                RES["items"].append(row)
        time.sleep(gap)
    with RES_LOCK:
        items = list(RES["items"])
    now = int(time.time())
    if RES["ok"]:
        nxt = now + RES_INTERVAL            # 正常刷完：等一个小时再来
    elif items:
        ages = [now - _int(it.get("ts")) for it in items if it.get("ts")]
        if ages and max(ages) < RES_TTL:
            # 这轮全是"刚查过"，等最老的一条快过期时再开工，避免整点漂移
            nxt = now + max(90, min(RES_INTERVAL, RES_TTL - max(ages) + 45))
        else:
            nxt = now + 900
    else:
        nxt = now + 900                     # 没取到起号/全失败：15 分钟后再试
    with RES_LOCK:
        RES.update(round_end=int(time.time()), busy=False, next=nxt)


# ---- 没有缓存时补抓一轮：起号列表打开时如果某个号还没快照，主动去上游查 ----
ENSURE = {"busy": False, "started": 0, "done": 0, "total": 0, "last": 0, "last_error": ""}
ENSURE_LOCK = threading.Lock()
ENSURE_BATCH = int(os.environ.get("COC_ENSURE_BATCH", "6"))   # 一轮最多补抓几个号，别把上游打爆
ENSURE_GAP = float(os.environ.get("COC_ENSURE_GAP", "1.0"))   # 两个号之间的间隔


def has_snapshot(job):
    snap = snap_load(job["acc"], job["tag"]) or {}
    return bool((snap.get("report") or {}).get("profile"))


def ensure_round(jobs):
    """按顺序补抓一批没有快照的号，成功与否都写日志，不抛异常。"""
    batch = jobs[:max(1, ENSURE_BATCH)]
    with ENSURE_LOCK:
        ENSURE.update(busy=True, started=int(time.time()), done=0,
                      total=len(batch), last_error="")
    try:
        for j in batch:
            try:
                st = sess(j["acc"], j["pwd"], j["tag"])
                fresh = st.get("report") and st.get("last_ts") and \
                    (time.time() - _int(st.get("last_ts")) < RES_TTL)
                if not fresh and retry_wait(st) <= 0:
                    do_query(st, "ensure")
            except Exception as e:
                print("[ensure] %s 补抓失败：%s" % (j.get("acc"), e), flush=True)
                with ENSURE_LOCK:
                    ENSURE["last_error"] = str(e)[:200]
            with ENSURE_LOCK:
                ENSURE["done"] += 1
            time.sleep(ENSURE_GAP)
    finally:
        with ENSURE_LOCK:
            ENSURE.update(busy=False, last=int(time.time()))


def ensure_start(jobs):
    """起一个后台补抓线程；已经在跑就不重复起。返回是否真的启动了。"""
    if not jobs:
        return False
    with ENSURE_LOCK:
        if ENSURE.get("busy"):
            return False
        if RES.get("busy"):     # 常驻那一轮正在跑，等它跑完再说，避免同时打上游
            return False
        ENSURE["busy"] = True   # 先占位，防并发
    def _run():
        try:
            ensure_round(jobs)
        except Exception as e:
            print("[ensure] 补抓线程异常：%s" % e, flush=True)
            with ENSURE_LOCK:
                ENSURE.update(busy=False, last_error=str(e)[:200])
    threading.Thread(target=_run, daemon=True).start()
    return True


def ensure_status():
    """补抓状态；如果补抓没在跑但常驻那轮正在跑，就把常驻进度当进度报给前端。"""
    with ENSURE_LOCK:
        d = dict(ENSURE)
    d.setdefault("source", "ensure")
    if not d.get("busy") and RES.get("busy"):
        with RES_LOCK:
            bus = _int(RES.get("ok"), 0) + _int(RES.get("fail"), 0) + _int(RES.get("skip"), 0)
            d.update(busy=True, source="resident",
                     started=_int(RES.get("round_start"), 0),
                     total=_int(RES.get("jobs"), 0), done=bus)
    d["waiting"] = max(0, _int(d.get("total"), 0) - _int(d.get("done"), 0)) if d.get("busy") else 0
    return d


def resident_loop():
    """常驻线程：一轮刷完所有起号，下一轮按间隔再来；全失败则 15 分钟后重试。"""
    time.sleep(12)
    while True:
        try:
            resident_round()
        except Exception as e:
            print("[resident] 本轮异常：%s" % e, flush=True)
            with RES_LOCK:
                RES.update(busy=False, last_error=str(e)[:200])
        gap = max(60, _int(RES.get("next"), 0) - int(time.time()))
        time.sleep(gap or RES_INTERVAL)




# ---------------- 路由 ----------------
@app.after_request
def _cors(resp):
    """仅方便本机调试 App 内置页（file:// 打开时跨域取数）。"""
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
    return resp


@app.get("/api/ping")
def api_ping():
    return jsonify({"ok": True, "service": "coc-panel", "version": 3})


@app.get("/")
def index():
    return render_template("index.html", tag=req_ctx()[2])


@app.get("/embed")
def embed():
    """被账号管理系统嵌进「起号详情」的紧凑版。"""
    return render_template("index.html", tag=req_ctx()[2])


@app.get("/icon/<int:eid>/<int:lv>")
def icon(eid, lv):
    is_main = request.args.get("m") == "1"
    fn = icon_file(eid, lv, main=is_main)
    if not fn:
        return ("", 404)
    if not is_main:
        try:
            from trim_icons import trim_one

            t = trim_one(fn)
            if t:
                fn = t
        except Exception:
            pass
    return send_file(fn, mimetype="image/webp", max_age=86400 * 7)


@app.get("/api/progress")
def api_progress():
    """与上游同源的进度计算：图鉴等级上限 + 并行时间 + 分组汇总。"""
    st = sess()
    prof = (st.get("report") or {}).get("profile") or {}
    world = request.args.get("world", "home")
    arg = lambda k, d=0: _int(request.args.get(k), d)

    hall = _int(prof.get("townHall"), 0)
    if world == "builder":
        hall = 0
        for c in (prof.get("categories") or []):
            for it in (c.get("items") or []):
                if PE.canonical_id(it.get("id")) == "1000034":
                    hall = max(hall, _int(it.get("level"), 0))
    hall = hall or 1

    target = arg("target", 0) or hall
    workers = arg("workers", 0) or (6 if hall >= 18 else 5 if hall >= 14 else 4 if hall >= 9 else 3 if hall >= 5 else 2)
    discount = arg("discount", 0)
    mode = request.args.get("mode", "level")

    cards = PE.build_cards(prof.get("categories"), world, target, hall, workers, discount)

    count = sum(c["count"] for c in cards)
    level_sum = sum(c.get("levelRatioSum", 0) for c in cards)
    total_pct = round(100 * level_sum / count) if count else 0
    if mode == "time":
        done = sum(c["doneSecSum"] for c in cards if c["count"] > 0)
        full = sum(c["totalSecSum"] for c in cards if c["count"] > 0)
        total_pct = max(0, min(100, round(100 * done / full))) if full else (100 if done > 0 else 0)

    rows = [{"key": c["key"], "label": c["label"], "icon": c["icon"],
             "pct": (round(100 * c["doneSecSum"] / c["totalSecSum"]) if mode == "time" and c["totalSecSum"] else c["pct"])}
            for c in cards if c["count"] > 0]

    return jsonify({
        "ok": True, "world": world, "hall": hall, "target": target,
        "workers": workers, "discount": discount, "mode": mode,
        "totalPct": total_pct, "rows": rows,
        "totalSec": sum(c["sec"] for c in cards), "cards": cards,
    })


# ---------------- 村庄详情（排布照抄上游 VillageDetailsView + MyPanel Cat + PanelGrid） ----------------
MODULE_ORDER = {
    "home": ["hero", "pet", "technology", "defense", "crafted-defense", "wall",
             "resource", "trap", "other"],
    "night": ["nb_hall", "nb_defense", "nb_wall", "nb_resource", "nb_army",
              "nb_trap", "nb_other", "nb_troop", "nb_hero"],
}
TECH_ORDER = ["troop:elixir", "troop:dark", "troop:squad",
              "spell:elixir", "spell:dark", "siege:all"]
TECH_LABEL = {
    "troop:elixir": "圣水兵种", "troop:dark": "暗黑重油兵种", "troop:squad": "小队",
    "spell:elixir": "圣水法术", "spell:dark": "暗黑重油法术", "siege:all": "攻城机器",
}
SEC_LABEL = {
    "hero": "英雄", "pet": "战宠", "technology": "科技", "defense": "防御建筑",
    "crafted-defense": "精工防御", "wall": "城墙", "resource": "资源建筑",
    "trap": "陷阱", "other": "其他", "equipment": "英雄装备",
    "nb_hall": "建筑大师大本营", "nb_defense": "夜·防御", "nb_wall": "夜·城墙",
    "nb_resource": "夜·资源", "nb_army": "夜·军队建筑", "nb_trap": "夜·陷阱",
    "nb_other": "夜·其他", "nb_troop": "夜·兵种", "nb_hero": "夜·英雄",
}
# 报告里的原始分类 -> 图鉴缺失时的兜底
FROM_CAT = {
    "heroes": "hero", "pets": "pet", "units": "troop", "spells": "spell",
    "siege_machines": "siege", "guardians": "guardian", "buildings": "defense",
    "traps": "trap", "equipment": "equipment",
    "heroes2": "nb_hero", "units2": "nb_troop", "buildings2": "nb_defense", "traps2": "nb_trap",
}
# 上游 displayVillageCategories 里参与「未拥有也列出来」的分类
RESEARCH_CATS = {"hero", "pet", "troop", "spell", "siege", "equipment", "nb_troop", "nb_hero"}
# 上游 /api/catalog-index 的 panelLayout 实测值
PANEL_LAYOUT = {
    "home": {"columns": 16, "mobileColumns": 8, "iconSize": 48, "mobileIconSize": 44,
             "gap": 6, "mobileGap": 6, "highlightMax": True},
    "night": {"columns": 16, "mobileColumns": 8, "iconSize": 48, "mobileIconSize": 44,
              "gap": 6, "mobileGap": 6, "highlightMax": True},
}
# 上游 village-panel-grid.js 的 iconBackgroundDefaults，pet 被 iconBackgrounds 覆盖成 #f5ded8
BG_COLOR = {"building": "#64748b", "troop": "#3b82f6", "spell": "#a855f7",
            "siege": "#f97316", "pet": "#f5ded8", "hero": "#f59e0b",
            "equipmentCommon": "#3b82f6", "equipmentEpic": "#a855f7"}
BG_IMAGE = {"equipmentCommon": "/static/i/bg/common.webp",
            "equipmentEpic": "/static/i/bg/epic.webp"}


def _icon_kind(ent, cat):
    """对应上游 panelIconAppearance()。"""
    rarity = str(ent.get("rarity") or (ent.get("unlock") or {}).get("rarity") or "common").lower()
    if cat == "equipment":
        return "equipmentEpic" if rarity == "epic" else "equipmentCommon"
    if ent.get("isBuilding"):
        return "building"
    if cat == "nb_hero":
        return "hero"
    if cat == "nb_troop":
        return "troop"
    if cat in ("troop", "spell", "siege", "pet", "hero"):
        return cat
    return "building"


def _order_key(it):
    ent = it.get("_ent") or {}
    o = ent.get("panelOrder")
    if o is None:
        o = ent.get("order")
    try:
        o = float(o)
    except (TypeError, ValueError):
        o = 10000.0
    cid = PE.canonical_id(it.get("id"))
    # canonicalPanelId 的 localeCompare(numeric:true) 等价于按数值比较
    try:
        n = float(cid)
    except (TypeError, ValueError):
        n = 9e18
    return (o, n, str(it.get("name") or ""))


def _pack_row(it):
    ent = it.get("_ent") or {}
    cat = it.get("_cat") or "other"
    kind = _icon_kind(ent, cat)
    lv = _int(it.get("level"), 0)
    mx = _int(ent.get("max"), 0) or (_int(it.get("maxLv"), 0))
    return {
        "id": it.get("id"),
        "name": it.get("name"),
        "level": lv,
        "count": max(1, _int(it.get("count"), 1)),
        "max": mx,
        "maxed": bool(mx and lv >= mx),
        "building": bool(ent.get("isBuilding")),
        "kind": kind,
        "icon": ent.get("icon") or "",
        "owner": ent.get("hero") or "",
        "bg": BG_COLOR.get(kind, "#64748b"),
        "bgImage": BG_IMAGE.get(kind, "/static/i/bg/base.webp") if not kind.startswith("equipment") else "",
        "up": bool(it.get("_up")),
        "missing": bool(it.get("_missing")),
    }


@app.get("/api/village")
def api_village():
    """村庄详情：按图鉴 cat 重新归类，顺序/成组/列数与上游一致。"""
    st = sess()
    prof = (st.get("report") or {}).get("profile") or {}
    world = "night" if request.args.get("world") in ("builder", "night") else "home"

    ups = set()
    for u in (prof.get("upgrades") or []):
        ups.add(str(u.get("id")))

    hall = _int(prof.get("townHall"), 0)
    if world == "night":
        hall = 0
        for c in (prof.get("categories") or []):
            for it in (c.get("items") or []):
                if PE.canonical_id(it.get("id")) == "1000034":
                    hall = max(hall, _int(it.get("level"), 0))
        hall = hall or 1

    # 上游 catalogProgressCategories 第一层：按 countByHall 补「这档本该有几座」，
    # 同等级合并计数，缺的进 catalog-missing。陷阱/防御/资源都靠这一步出灰格子。
    cats = PE.building_capacity_categories(
        prof.get("categories") or [], hall, "builder" if world == "night" else "home")

    buckets = {}
    seen = set()
    for c in cats:
        ckey = c.get("key") or ""
        for it in (c.get("items") or []):
            eid = it.get("id")
            ent = PE.CATALOG.get(PE.canonical_id(eid)) or {}
            miss = bool(it.get("catalogMissing")) or not ent
            if not ent:
                cat = it.get("pediaCat") or FROM_CAT.get(ckey) or "other"
                if cat == "other" and ckey not in ("catalog-missing",):
                    continue
            else:
                cat = ent.get("cat") or FROM_CAT.get(ckey) or "other"
            pcat = PE.panel_category({"id": eid, "cat": cat})
            night = pcat.startswith("nb_")
            if night != (world == "night"):
                continue
            if not miss:
                seen.add(PE.canonical_id(eid))
            row = dict(it)
            row["_ent"] = ent
            row["_cat"] = cat
            row["_up"] = str(eid) in ups
            if miss:
                row["_missing"] = True
                row["level"] = 0
                row["count"] = max(1, _int(it.get("count"), 1))
            buckets.setdefault(pcat, []).append(row)

    # 上游 displayVillageCategories：科技类（英雄/战宠/兵种/法术/攻城/装备）按图鉴补齐，
    # 玩家没有的也列出来，只是灰掉。建筑不补，数量不固定。
    for ent in PE.CATALOG.values():
        cat = ent.get("cat") or ""
        if cat not in RESEARCH_CATS:
            continue
        if PE.panel_is_super(ent):
            continue
        cid = PE.canonical_id(ent.get("id"))
        if cid in seen:
            continue
        if str(cat).startswith("nb_") != (world == "night"):
            continue
        seen.add(cid)
        buckets.setdefault(PE.panel_category({"id": ent.get("id"), "cat": cat}), []).append({
            "id": ent.get("id"), "name": ent.get("name"),
            "level": 0, "count": 1,
            "_ent": ent, "_cat": cat, "_up": False, "_missing": True,
        })

    # 科技：把 troop / spell / siege 收进一个 section，内部按资源类型分组
    tech_items = []
    for k in ("troop", "spell", "siege"):
        tech_items.extend(buckets.pop(k, []))
    tech_children = []
    if tech_items:
        for gkey in TECH_ORDER:
            gcat, gtype = gkey.split(":")
            if gcat == "siege":
                found = [x for x in tech_items if x["_cat"] == "siege"]
            else:
                def _ent_of(x):
                    e = dict(x.get("_ent") or {})
                    e.setdefault("id", x.get("id"))
                    e.setdefault("cat", x.get("_cat"))
                    e.setdefault("name", x.get("name"))
                    return e
                found = [x for x in tech_items
                         if x["_cat"] == gcat and PE.technology_resource(_ent_of(x)) == gtype]
            if not found:
                continue
            found.sort(key=_order_key)
            tech_children.append({
                "key": gkey, "label": TECH_LABEL[gkey],
                "items": [_pack_row(x) for x in found],
                "upgrading": sum(1 for x in found if x["_up"]),
            })
        known = {str(i["id"]) for g in tech_children for i in g["items"]}
        rest = [x for x in tech_items if str(x["id"]) not in known]
        if rest:
            rest.sort(key=_order_key)
            tech_children.append({"key": "technology:other", "label": "其他科技",
                                  "items": [_pack_row(x) for x in rest],
                                  "upgrading": sum(1 for x in rest if x["_up"])})

    # 英雄卡里带上装备（上游 EquipmentProgress 就是这么合的）
    equip_items = buckets.pop("equipment", [])
    if equip_items:
        buckets.setdefault("hero", []).extend(equip_items)

    sections = []
    for key in MODULE_ORDER[world]:
        if key == "technology":
            if not tech_items:
                continue
            sections.append({
                "key": "technology", "label": "科技",
                "count": len(tech_items),
                "upgrading": sum(1 for x in tech_items if x["_up"]),
                "children": tech_children,
                "items": [],
            })
            continue
        rows = sorted(buckets.pop(key, []),
                      key=lambda x: (0 if x["_cat"] == "hero" else 1, _order_key(x)))
        if not rows:
            continue
        rows.sort(key=_order_key)
        pack = [_pack_row(x) for x in rows]
        sections.append({
            "key": key, "label": SEC_LABEL.get(key, key),
            "count": sum((r["count"] if r["building"] else 1) for r in pack),
            "upgrading": sum(1 for r in pack if r["up"]),
            "children": [],
            "items": pack,
        })

    # 没有归到任何已知 module 的，补到末尾
    left = [k for k in buckets if buckets[k]]
    for k in left:
        rows = sorted(buckets[k], key=_order_key)
        pack = [_pack_row(x) for x in rows]
        sections.append({
            "key": k, "label": SEC_LABEL.get(k, k),
            "count": sum((r["count"] if r["building"] else 1) for r in pack),
            "upgrading": sum(1 for r in pack if r["up"]),
            "children": [], "items": pack,
        })

    lay = PANEL_LAYOUT[world]
    return jsonify({
        "ok": True, "world": world, "layout": lay,
        "hall": _int(prof.get("townHall"), 0),
        "total": sum(s["count"] for s in sections),
        "sections": sections,
    })


@app.get("/api/state")
def api_state():
    st = sess()
    hk = hour_key()
    if st.get("hour") != hk:
        st["hour"] = hk
        st["manual"] = 0
        persist(st)
    # 嵌入式调用：没有报告或超过 15 分钟就顺手查一次，省得前端再发一次请求
    if request.args.get("ensure") == "1":
        stale = (not st.get("report")) or (time.time() - _int(st.get("last_ts"), 0) > cache_ttl())
        if stale:
            res = do_query(st, "auto")
            if not res.get("ok"):
                if res.get("cooldown"):
                    st["last_error"] = res.get("error") or st.get("last_error")
                else:
                    st["last_error"] = st.get("last_error") or humanize_error(res.get("error"))
    d = st.get("report") or {}
    prof = d.get("profile") or {}
    s = prof.get("summary") or {}

    cats = []
    for c in (prof.get("categories") or []):
        items = c.get("items") or []
        if not items:
            continue
        cats.append({
            "key": c.get("key"),
            "title": c.get("title") or c.get("label"),
            "items": [{
                "id": it.get("id"),
                "name": it.get("name") or ("ID %s" % it.get("id")),
                "level": it.get("level", it.get("lvl")),
                "count": it.get("count", it.get("cnt", 1)) or 1,
                "maxLv": max_level(it.get("id")),
            } for it in items],
        })

    return jsonify({
        "ok": True,
        "tag": st.get("tag") or CONF["tag"],
        "captured_at": st.get("captured_at"),
        "last_ts": st.get("last_ts"),
        "manual_left": max(0, CONF["manual_per_hour"] - st.get("manual", 0)),
        "manual_limit": CONF["manual_per_hour"],
        "last_error": st.get("last_error") or "",
        "retry_in": retry_wait(st),
        "player": {
            "name": prof.get("gameName") or "未获取",
            "tag": prof.get("tag") or st.get("tag") or CONF["tag"],
            "townHall": prof.get("townHall"),
            "clanName": prof.get("clanName") or "",
            "exp": s.get("experience_level"),
            "trophies": s.get("trophies"),
            "builderTrophies": s.get("builder_trophies"),
            "upgrading": s.get("upgrading"),
        } if prof else None,
        "upgrades": prof.get("upgrades") or [],
        "categories": cats,
        "log": st.get("log") or [],
    })


@app.post("/api/refresh")
def api_refresh():
    st = sess()
    hk = hour_key()
    if st.get("hour") != hk:
        st["hour"] = hk
        st["manual"] = 0
        persist(st)
    if st.get("manual", 0) >= CONF["manual_per_hour"]:
        return jsonify({"ok": False, "error": "本小时手动刷新已用完（%d/%d），整点重置"
                        % (st.get("manual", 0), CONF["manual_per_hour"])}), 429
    wait = retry_wait(st)
    if wait > 0:
        return jsonify({"ok": False, "cooldown": wait,
                        "error": "上游限流冷却中，还要等 %d 分 %d 秒；到点会自动恢复，不用一直点"
                                 % (wait // 60, wait % 60)}), 429
    res = do_query(st, "manual")
    if not res.get("ok"):
        res["error"] = st.get("last_error") or res.get("error")
        res["retry_in"] = retry_wait(st)
    return jsonify(res), (200 if res.get("ok") else 502)


CAT_CN = {}


def catalog_name(i):
    """游戏 id → 图鉴中文名（上游有时只给 ID，列表里要显示真名）。"""
    if not CAT_CN:
        try:
            with open(os.path.join(ROOT, "catalog_cn.json"), encoding="utf-8") as f:
                for k, v in (json.load(f) or {}).items():
                    if isinstance(v, dict) and v.get("name"):
                        CAT_CN[str(k)] = v["name"]
        except Exception:
            pass
    cid = catalog_id(_int(i)) or str(i)
    return CAT_CN.get(cid) or CAT_CN.get(str(i)) or ""


def staff_of(prof, extra_builder=0):
    """工人 / 研究员数量（容量），以及当前占用的数量。

    家乡工人 = 建筑工人小屋(1000015) + 小博木屋(1000064) + 临时工人月卡(手动标记 +1)。
    夜世界工人沿用施工占用数（建筑大师只有 1 个，开工即 1）。
    研究 = 正在做研究的项目数（兵种 / 法术 / 攻城机器）。
    """
    c = {}
    for it in (prof.get("upgrades") or []):
        k = it.get("category") or ""
        c[k] = c.get(k, 0) + 1

    def g(*keys):
        return sum(c.get(k, 0) for k in keys)

    def count_items(ids):
        total = 0
        for cat in (prof.get("categories") or []):
            for it in (cat.get("items") or []):
                try:
                    cid = str(PE.canonical_id(it.get("id")))
                except Exception:
                    cid = str(it.get("id"))
                if cid in ids:
                    total += max(1, _int(it.get("count", it.get("cnt")), 1))
        return total

    huts = count_items(("1000015",))
    bob = count_items(("1000064",))
    extra = max(0, _int(extra_builder, 0))
    home_builder = huts + bob + extra
    home_busy = g("buildings", "heroes")
    has_village = (huts + bob) > 0
    if not home_builder:
        # 快照里还没有村庄分类数据时，退回按占用数显示
        home_builder = home_busy
    # 家乡固定 1 个实验室（1 个研究位）；没有村庄数据时退回按做研究中的数量
    home_lab_busy = g("units", "spells", "siege_machines")
    home_lab = 1 if has_village else home_lab_busy

    return {
        "home": {"builder": home_builder,
                 "lab": home_lab,
                 "builder_busy": home_busy,
                 "lab_busy": home_lab_busy,
                 "huts": huts, "bob": bob, "extra": extra},
        "builder": {"builder": g("buildings2", "heroes2"),
                    "lab": g("units2")},
    }


def _is_trap_cat(cat):
    c = str(cat or "")
    return ("陷阱" in c) or (c.strip().lower() in ("traps", "traps2", "trap", "nb_trap"))


def helpers_of(prof):
    """助手（学徒 / 实验助手 / 炼金术士）：等级、是否在加速、累计节省时间。

    数据来自上游 profile.categories 里 key=helpers 的分类（有 lvl / helperTimer /
    helperCooldown），累计节省来自 profile.additions.helpers 的
    total_saved_seconds_raw。
    """
    saved = {}
    for h in ((prof.get("additions") or {}).get("helpers") or []):
        if isinstance(h, dict):
            saved[str(h.get("data") or h.get("id") or "")] = _int(
                h.get("total_saved_seconds_raw", h.get("saved")), 0)
    keymap = {"124000000": "apprentice", "124000001": "assistant", "124000002": "alchemist"}
    out = {}
    for cat in (prof.get("categories") or []):
        if str(cat.get("key") or "") != "helpers":
            continue
        for it in (cat.get("items") or []):
            cid = str(it.get("data") or it.get("id") or "")
            k = keymap.get(cid)
            if not k:
                continue
            out[k] = {
                "name": it.get("name") or {"apprentice": "建筑工人学徒",
                                           "assistant": "实验助手",
                                           "alchemist": "炼金术士"}.get(k, ""),
                "lvl": _int(it.get("level", it.get("lvl")), 0),
                "timer": _int(it.get("helperTimer", it.get("helper_timer")), 0),
                "cooldown": _int(it.get("helperCooldown", it.get("helper_cooldown")), 0),
                "saved": saved.get(cid, 0),
            }
    return out


def _helper_kind(it):
    """这条升级是否正由助手在加速；返回 apprentice / assistant / ""。"""
    if not (it.get("helperRecurrent") or it.get("helper_recurrent")):
        return ""
    c = str(it.get("category") or it.get("key") or "")
    if c.startswith("buildings"):
        return "apprentice"
    if c.startswith(("units", "spells", "siege")):
        return "assistant"
    return "apprentice"


def merge_ups(prof):
    """正在升级清单：取 upgrades + 分类里带计时器的条目。

    陷阱例外：上游识别不准（经常整类缺失或等级为 0），这里一律不再自动取，
    改由用户在起号界面手动添加（manual_traps.json）。
    """
    ups = []
    # 同一栋建筑同一等级同时升级是常见的（比如两个圣水瓶都从 16 升 17），
    # 所以不能按 (id, 等级) 去重，改用「id + 等级 + 完工时间」定位同一个施工位，
    # 从分类里补条目时按出现次数抵扣，避免重复也不丢重复项。
    pending = {}

    def add(eid, nm, lv, cat, finish, from_up=False, helper=""):
        if _is_trap_cat(cat):
            return
        key = (str(eid), lv, int(finish or 0))
        if from_up:
            pending[key] = pending.get(key, 0) + 1
        else:
            left = pending.get(key, 0)
            if left > 0:
                pending[key] = left - 1
                return
        ups.append({"id": eid, "name": nm, "level": lv, "cat": cat,
                    "finishAt": finish, "helper": helper or ""})

    for it in (prof.get("upgrades") or []):
        eid = it.get("id") or it.get("data")
        nm = it.get("name") or ""
        if (not nm) or nm.startswith("ID "):
            nm = catalog_name(eid) or nm
        add(eid, nm, it.get("level") or it.get("lvl"),
            it.get("categoryLabel") or it.get("category") or "",
            it.get("finishAt") or 0, from_up=True, helper=_helper_kind(it))

    for c in (prof.get("categories") or []):
        for it in (c.get("items") or []):
            if not (it.get("timer") or it.get("finishAt")):
                continue
            eid = it.get("id") or it.get("data")
            nm = it.get("name") or catalog_name(eid) or ("ID %s" % eid)
            add(eid, nm, it.get("level") or it.get("lvl"),
                c.get("title") or c.get("label") or "", it.get("finishAt") or 0,
                helper=_helper_kind(it))
    return ups


def extras_load():
    try:
        with open(EXTRA_BUILDER_FILE, encoding="utf-8") as f:
            d = json.load(f) or {}
    except Exception:
        return {}
    return {str(k): _int(v, 0) for k, v in d.items() if _int(v, 0)}


def extras_save(d):
    tmp = EXTRA_BUILDER_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, EXTRA_BUILDER_FILE)


def traps_load():
    """手动陷阱：{ "<起号 id>": [{"id","level","finishAt"(毫秒时间戳,0=不限)}] }"""
    try:
        with open(MANUAL_TRAP_FILE, encoding="utf-8") as f:
            d = json.load(f) or {}
    except Exception:
        return {}
    out = {}
    for k, v in d.items():
        if not isinstance(v, list):
            continue
        clean = [{"id": str(x.get("id")),
                  "level": max(0, _int(x.get("level"), 0)),
                  "finishAt": max(0, _int(x.get("finishAt"), 0))}
                 for x in v if isinstance(x, dict) and x.get("id")]
        if clean:
            out[str(k)] = clean
    return out


def traps_active(items):
    """只留没到完工时间的（finishAt=0 表示不限时，一直显示）。"""
    now_ms = int(time.time() * 1000)
    return [t for t in (items or [])
            if not _int(t.get("finishAt"), 0) or _int(t.get("finishAt"), 0) > now_ms]


def traps_save(d):
    tmp = MANUAL_TRAP_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, MANUAL_TRAP_FILE)


# ---------------- 活动完成记录（用户手动勾） ----------------
def acts_load():
    """{"items":[{"id","name","created"}], "done":{"<活动 id>":{"<起号 id>": ts}}}"""
    try:
        with open(ACTIVITY_FILE, encoding="utf-8") as f:
            d = json.load(f) or {}
    except Exception:
        return {"items": [], "done": {}}
    items = []
    for x in (d.get("items") or []):
        if not isinstance(x, dict):
            continue
        aid = str(x.get("id") or "").strip()
        name = str(x.get("name") or "").strip()
        if not aid or not name:
            continue
        items.append({"id": aid, "name": name[:40], "created": _int(x.get("created"), 0)})
    done = {}
    for aid, m in (d.get("done") or {}).items():
        if isinstance(m, dict):
            done[str(aid)] = {str(k): _int(v, 0) for k, v in m.items()}
    return {"items": items, "done": done}


def acts_save(d):
    tmp = ACTIVITY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ACTIVITY_FILE)


@app.get("/api/activities")
def api_activities_get():
    d = acts_load()
    return jsonify({"ok": True, "items": d["items"], "done": d["done"]})


@app.post("/api/activities")
def api_activities_set():
    """op=add 新增活动 / del 删除活动 / rename 改名 / toggle 勾选某个起号 / reset 清空该活动的勾选"""
    j = request.get_json(silent=True) or {}
    op = str(j.get("op") or "").strip()
    d = acts_load()
    items, done = d["items"], d["done"]
    if op == "add":
        name = str(j.get("name") or "").strip()[:40]
        if not name:
            return jsonify({"ok": False, "error": "活动名称不能为空"}), 400
        if any(x["name"] == name for x in items):
            return jsonify({"ok": False, "error": "已经有同名活动了"}), 400
        aid = "a%d" % int(time.time() * 1000)
        items.append({"id": aid, "name": name, "created": int(time.time())})
        done.setdefault(aid, {})
    elif op == "del":
        aid = str(j.get("id") or "").strip()
        items = [x for x in items if x["id"] != aid]
        done.pop(aid, None)
        d["items"], d["done"] = items, done
    elif op == "rename":
        aid = str(j.get("id") or "").strip()
        name = str(j.get("name") or "").strip()[:40]
        if not aid or not name:
            return jsonify({"ok": False, "error": "缺少活动或名称"}), 400
        for x in items:
            if x["id"] == aid:
                x["name"] = name
    elif op == "toggle":
        aid = str(j.get("id") or "").strip()
        rid = str(j.get("rid") or "").strip()
        if not aid or not rid:
            return jsonify({"ok": False, "error": "缺少活动或起号 id"}), 400
        m = done.setdefault(aid, {})
        if rid in m:
            m.pop(rid, None)
        else:
            m[rid] = int(time.time())
    elif op == "reset":
        aid = str(j.get("id") or "").strip()
        if not aid:
            return jsonify({"ok": False, "error": "缺少活动 id"}), 400
        done[aid] = {}
    elif op == "fill":
        aid = str(j.get("id") or "").strip()
        if not aid:
            return jsonify({"ok": False, "error": "缺少活动 id"}), 400
        now = int(time.time())
        m = done.setdefault(aid, {})
        for rid in (j.get("rids") or []):
            rid = str(rid or "").strip()
            if rid:
                m[rid] = now
    else:
        return jsonify({"ok": False, "error": "未知操作"}), 400
    try:
        acts_save({"items": d["items"], "done": d["done"]})
    except Exception as e:
        return jsonify({"ok": False, "error": "写入失败：%s" % e}), 500
    return jsonify({"ok": True, "items": d["items"], "done": d["done"]})


@app.get("/api/trap_catalog")
def api_trap_catalog():
    """可选陷阱清单（家乡 + 夜世界），供手动登记下拉用。"""
    items = []
    for cid, ent in (PE.CATALOG or {}).items():
        cat = str(ent.get("cat") or "")
        if cat not in ("trap", "nb_trap"):
            continue
        items.append({"id": str(ent.get("id") or cid),
                      "name": ent.get("name") or "",
                      "world": "night" if cat == "nb_trap" else "home",
                      "max": _int(ent.get("max"), 0)})
    items.sort(key=lambda x: (0 if x["world"] == "home" else 1, str(x["id"])))
    return jsonify({"ok": True, "items": items})


@app.get("/api/manual_traps")
def api_manual_traps_get():
    """只返回还没到完工时间的；顺手把过期项从文件里清掉。"""
    d = traps_load()
    out, changed = {}, False
    for k, v in d.items():
        act = traps_active(v)
        if len(act) != len(v):
            changed = True
        if act:
            out[k] = act
    if changed:
        try:
            traps_save(out)
        except Exception:
            pass
    return jsonify({"ok": True, "traps": out})


@app.post("/api/manual_traps")
def api_manual_traps_set():
    j = request.get_json(silent=True) or {}
    rid = str(j.get("id") or "").strip()
    if not rid:
        return jsonify({"ok": False, "error": "缺少起号 id"}), 400
    raw = j.get("traps")
    if raw is None:
        return jsonify({"ok": False, "error": "缺少 traps"}), 400
    clean = []
    for t in (raw or []):
        if not isinstance(t, dict) or not t.get("id"):
            continue
        clean.append({"id": str(t.get("id")),
                      "level": max(0, _int(t.get("level"), 0)),
                      "finishAt": max(0, _int(t.get("finishAt"), 0))})
    # 已经到完工时间的直接丢掉，不用留在文件里
    clean = traps_active(clean)
    d = traps_load()
    if clean:
        d[rid] = clean
    else:
        d.pop(rid, None)
    try:
        traps_save(d)
    except Exception as e:
        return jsonify({"ok": False, "error": "写入失败：%s" % e}), 500
    return jsonify({"ok": True, "traps": d})


@app.get("/api/extra_builder")
def api_extra_builder_get():
    return jsonify({"ok": True, "extra": extras_load()})


@app.post("/api/extra_builder")
def api_extra_builder_set():
    j = request.get_json(silent=True) or {}
    rid = str(j.get("id") or "").strip()
    if not rid:
        return jsonify({"ok": False, "error": "缺少起号 id"}), 400
    d = extras_load()
    if _int(j.get("extra"), 0):
        d[rid] = 1
    else:
        d.pop(rid, None)
    try:
        extras_save(d)
    except Exception as e:
        return jsonify({"ok": False, "error": "写入失败：%s" % e}), 500
    return jsonify({"ok": True, "extra": d})


@app.get("/api/upgrades")
def api_upgrades():
    """起号列表第二行用：每个起号当前正在升级的项目（只读快照，绝不打上游）。"""
    try:
        jobs = load_jobs()
    except Exception:
        jobs = []
    extras = extras_load()
    traps = traps_load()
    out = {}
    for j in jobs:
        snap = snap_load(j["acc"], j["tag"]) or {}
        prof = (snap.get("report") or {}).get("profile") or {}
        ups = merge_ups(prof)
        # 附加用户手动登记的陷阱升级（上游识别不到陷阱）；到完工时间的自动不再显示
        for t in traps_active(traps.get(str(j["id"]), [])):
            try:
                cid = PE.canonical_id(t.get("id"))
            except Exception:
                cid = str(t.get("id"))
            ent = (PE.CATALOG or {}).get(cid) or {}
            ups.append({"id": t.get("id"),
                        "name": ent.get("name") or "陷阱",
                        "level": _int(t.get("level"), 0),
                        "cat": "夜世界陷阱" if str(ent.get("cat")) == "nb_trap" else "家乡陷阱",
                        "finishAt": _int(t.get("finishAt"), 0), "manual": True})
        staff = staff_of(prof, extras.get(str(j["id"]), 0))
        # 占用数改成按「列表里实际显示的升级条目」来数：
        # 分类计数器会漏掉等级为 0 或只在 categories 里带 timer 的条目，
        # 导致工人容量 6 却只数到 4 个在施工、凭空多出 2 个空闲。
        hb = hl = nb = nl = 0
        for u in ups:
            cat = str(u.get("cat") or "")
            night = cat.startswith("夜世界")
            if "战宠" in cat:
                continue  # 战宠单独一格，不占建筑工人
            lab = any(k in cat for k in ("兵种", "法术", "攻城", "器械"))
            if lab:
                if night:
                    nl += 1
                else:
                    hl += 1
            else:
                if night:
                    nb += 1
                else:
                    hb += 1
        staff["home"]["builder_busy"] = hb
        staff["home"]["lab_busy"] = hl
        staff["builder"]["builder"] = nb
        staff["builder"]["lab"] = nl
        out[str(j["id"])] = {"name": j["name"], "tag": j["tag"],
                             "townHall": _int(prof.get("townHall"), 0),
                             "staff": staff,
                             "helpers": helpers_of(prof),
                             "updated": snap.get("captured_at") or "",
                             "ups": ups}
    # 没有缓存的号：顺手在上游补抓一轮（后台线程，不阻塞这次响应）
    # 前端看到 warming / missing 就显示"正在抓取"并隔几秒重新取一次。
    missing = [j for j in jobs if not out.get(str(j["id"]), {}).get("updated")]
    started = False
    if request.args.get("ensure") == "1":
        started = ensure_start(missing)
    ensure = ensure_status()
    return jsonify({"ok": True, "rows": out,
                    "missing": len(missing),
                    "warming": bool(ensure.get("busy")) or started,
                    "ensure": ensure})


@app.get("/api/resident")
def api_resident():
    """常驻查询状态：这轮查了几个、每个起号最后更新到什么时候、下一轮什么时候跑。"""
    with RES_LOCK:
        d = dict(RES)
        d["items"] = list(RES.get("items") or [])
    d["interval"] = RES_INTERVAL
    d["stagger"] = RES_STAGGER
    d["now"] = int(time.time())
    d["start_str"] = (datetime.fromtimestamp(d["round_start"], TZ).strftime("%Y-%m-%d %H:%M:%S")
                      if d.get("round_start") else "")
    d["next_in"] = max(0, _int(d.get("next")) - int(time.time()))
    for it in d["items"]:
        it["at"] = (datetime.fromtimestamp(_int(it.get("ts")), TZ).strftime("%H:%M:%S")
                    if it.get("ts") else "")
    return jsonify({"ok": True, "resident": d})


@app.get("/api/iconstat")
def api_iconstat():
    """图标本地缓存进度：命中率越高，村子详情打开越快。"""
    files = 0
    size = 0
    main_n = 0
    for f in os.listdir(ICON_DIR):
        if not f.endswith(".webp") or f.endswith("_t.webp"):
            continue
        p = os.path.join(ICON_DIR, f)
        try:
            s = os.path.getsize(p)
        except OSError:
            continue
        if s <= 300:
            continue
        files += 1
        size += s
        if f.endswith("_main.webp"):
            main_n += 1
    total = sum(len(v) for v in CATALOG.values()) + len(ICON_MAIN)
    return jsonify({"ok": True, "cached": files, "total": total,
                    "pct": round(100.0 * files / total) if total else 0,
                    "main": main_n, "mb": round(size / 1048576.0, 1)})


def warm_icons_async():
    """容器内没有 Pillow 也能跑：所有图鉴图标提前落盘，详情页不再边看边等上游。"""
    if os.environ.get("COC_ICON_PREFETCH", "1") == "0":
        return

    def _run():
        try:
            import prefetch_icons
            prefetch_icons.prefetch(workers=8, quiet=True)
        except Exception as e:
            print("图标预下载失败：%s" % e, flush=True)

    threading.Thread(target=_run, daemon=True).start()


warm_icons_async()


def start_resident():
    """常驻查询线程：容器一起来就按小时自动刷所有起号，打开详情只读缓存。"""
    if os.environ.get("COC_RESIDENT", "1") == "0":
        return
    threading.Thread(target=resident_loop, daemon=True).start()


start_resident()


if __name__ == "__main__":
    threading.Thread(target=auto_loop, daemon=True).start()
    url = "http://127.0.0.1:%d" % CONF["port"]
    threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    print("监控台已启动：%s" % url)
    app.run(host=CONF.get("host", "0.0.0.0"), port=CONF["port"], debug=False, threaded=True)
