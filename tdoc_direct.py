#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按号直下 —— 3GPP TDoc / TS / TR 按号直接下载（多来源定位 + 外推 + 有限探测）(v2.0.1)

自包含：本文件可独立运行，依赖同目录 tdoc_download.py 的下载与归一化原语
（fetch / is_valid_zip / norm_user_input / split_list / HDR / DEFAULT_ROOT）与
tdoc_cache.py（索引页缓存）。

核心设计:
  下载本身只依赖「目录 URL + 文件名」—— fetch() 拿到这两样就能下载；索引的唯一作用是把
  TDoc 号翻译成候选 Docs 目录。因此索引是可叠加、可绕过、可外推的「候选来源」：
  多来源汇总 → 去重 → 按接近度排序 → 有限 HEAD 探测 → fetch 下载。

候选来源（按可靠性与优先级）:
  S0 手工 URL  : --base 直给 Docs 目录，零索引、最高优先，命中即下。
  S1 会议表真区间 : DynaReport/Meetings-<code>.htm 里带 docs 链接 + 号段的行（最可靠）。
  S2 会议表空壳行 : 同表里有 label + 日期但无 docs 链接的行（如 RP-114）—— 从同组「最新
                  有链接行」的目录名派生（TSGR_113 -> TSGR_114），或按 FTP 真实目录名对齐。
  S3 FTP 目录列举 : 实时列 <组根> 下所有会议目录（如 TSGR_114..118），比会议表更新，
                   直接从服务器真实目录名取候选，不靠猜。
  S4 号码外推   : 尾号 > 最新真区间上界时，按会议序号 N+1..N+k 生成候选目录（k 受控）；
                   结合 TDoc 号的「年份前缀」（262922 -> 2026）与空壳行日期交叉验证，
                   优先落在同年的会议目录。
  所有来源合并去重 -> 按接近度排序 -> 有限 HEAD 探测（上限受控，命中即停）-> fetch 下载。

配置（可选，优先级 CLI > 环境变量 > 配置文件 > 默认值）:
  SCAN_LIMIT=10        总探测上限（所有来源合并后的 HEAD 次数上限）
  EXTRAPOLATE_K=3      外推最多往后试几个会议号（S4）
  NEIGHBOR_RADIUS=5    --meeting 指定会议时前后各扫几个目录
  FTP_LIST=1           是否启用 S3 FTP 目录列举（1/0，默认 1）
  WORKERS=8 / TIMEOUT=90 / OUT=Docs / SCAN=1
  CACHE=1 / CACHE_TTL=604800 / CACHE_DIR=
  模板见 tdoc_direct.env.example（缺项用默认值）。--show-config 查看生效配置。

用法:
  python tdoc_direct.py --get-tdoc RP-262922 --out Docs          # 多来源自动定位（含外推）
  python tdoc_direct.py --get-tdoc RP-262922 --refresh-cache      # 忽略索引缓存重抓
  python tdoc_direct.py --get-tdoc RP-262922 --base <Docs URL>    # S0 手工 URL，零索引
  python tdoc_direct.py --get-tdoc RP-262922 --dry-run            # 只定位不下载
  python tdoc_direct.py --get-tdoc RP-262922 --no-extrapolate     # 关掉 S4 外推
  python tdoc_direct.py --get-tdoc R1-2607107 --meeting R1-126-bis
  python tdoc_direct.py --get-spec "38.211, 38.821" --out Docs
  python tdoc_direct.py --direct "R1-2607107, TS 38.211" --out Docs

退出码: 0 正常 / 2 参数错 / 3 全部失败
"""

import argparse
import csv
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tdoc_download import (  # noqa: E402 —— 稳定原语：下载 / 归一化 / 校验
    DEFAULT_ROOT, HDR, _get_text as _raw_get_text, fetch, is_valid_zip,
    norm_user_input, split_list,
)
import tdoc_cache as _cache  # noqa: E402 —— 索引页磁盘缓存（只缓存索引，不缓存 zip/HEAD）

_get_text = _cache.wrap(_raw_get_text)

MEETINGS_URL = "https://www.3gpp.org/DynaReport/Meetings-%s.htm"
SPEC_URL = "https://www.3gpp.org/DynaReport/%s.htm"

# --- 会议表解析（实测：行内链接用反斜杠 \docs\，不能按 "/docs" 过滤）---
ROW_DOCS = re.compile(r"docs[\\/]", re.I)
ROW_FTP = re.compile(r"ftp[\\/]([^\"']+?)[\\/]+docs[\\/]", re.I)
ROW_RANGE = re.compile(r"([A-Z]{1,2}\d?)-(\d{5,7})\s*-\s*([A-Z]{1,2}\d?)-(\d{5,7})")
ROW_LABEL = re.compile(r"([A-Z]{1,2}\d?-\d{2,4}(?:-bis)?)")
ROW_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})\s+(\d{4}-\d{2}-\d{2})")

SPEC_LINK = re.compile(
    r"(?:https?://www\.3gpp\.org)?(/ftp/Specs/archive/\d+_series/([^/\"]+)/([^/\"]+\.zip))", re.I)
A_HREF = re.compile(r'<a\s+href="([^"]+)"[^>]*>([^<]*)</a>', re.I)

VER_LETTER = {c: 10 + i for i, c in enumerate("abcdefghijkl")}
VER_RE = re.compile(r"-([a-z])([0-9a-f])([0-9a-f])?$", re.I)
TDOC_IN_RE = re.compile(r"^[A-Za-z]{1,2}\d?-\d{4,7}(?:-\d{2,3})?$")
SPEC_IN_RE = re.compile(r"^\d{2}\.\d{3}$")

# TDoc 前缀 -> FTP 组根路径（用于 S3 FTP 目录列举）
CODE_GROUP = {
    "RP": "tsg_ran/TSG_RAN", "R1": "tsg_ran/WG1_RL1", "R2": "tsg_ran/WG2_RL2",
    "R3": "tsg_ran/WG3_Iu", "R4": "tsg_ran/WG4_Radio",
    "SP": "tsg_sa/TSG_SA", "CP": "tsg_ct/TSG_CT",
}

DEFAULTS = {
    "SCAN_LIMIT": 10, "EXTRAPOLATE_K": 3, "NEIGHBOR_RADIUS": 5,
    "WORKERS": 8, "TIMEOUT": 90, "OUT": "Docs", "SCAN": 1, "FTP_LIST": 1,
    "CACHE": 1, "CACHE_TTL": 604800,
}

_TABLE_CACHE = {}      # code -> {"ok","status","rows","n_rows","n_ranged","stub_n"}
_FTP_CACHE = {}        # code -> {"ok","dirs":[...]}  仅本次进程内
_ENV_CACHE = None


# ===========================================================================
# 配置
# ===========================================================================
def _read_env_file(path):
    data = {}
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip().upper(), v.strip().strip('"').strip("'")
                if k:
                    data[k] = v
    except Exception:
        pass
    return data


def load_env(path=None):
    global _ENV_CACHE
    if path:
        _ENV_CACHE = _read_env_file(path)
        _ENV_CACHE["__file__"] = path
        return _ENV_CACHE
    if _ENV_CACHE is not None:
        return _ENV_CACHE
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (here, os.getcwd()):
        for fn in ("tdoc_direct.env", ".env"):
            p = os.path.join(d, fn)
            if os.path.isfile(p):
                _ENV_CACHE = _read_env_file(p)
                _ENV_CACHE["__file__"] = p
                return _ENV_CACHE
    _ENV_CACHE = {}
    return _ENV_CACHE


def cfg_raw(key, cli_val=None):
    if cli_val is not None:
        return cli_val
    env = load_env()
    if key in env:
        return env[key]
    return DEFAULTS.get(key)


def cfg_int(key, cli_val=None, lo=None):
    v = cfg_raw(key, cli_val)
    try:
        iv = int(str(v).strip())
    except (TypeError, ValueError):
        iv = int(DEFAULTS.get(key, 0))
    if lo is not None and iv < lo:
        iv = lo
    return iv


def cfg_str(key, cli_val=None):
    v = cfg_raw(key, cli_val)
    return str(v) if v is not None else ""


# ===========================================================================
# 基础工具
# ===========================================================================
def tdoc_code(s):
    return str(s).split("-", 1)[0].strip().upper()


def tdoc_num(s):
    m = re.search(r"(\d{4,7})\s*$", str(s).strip())
    return int(m.group(1)) if m else None


def tdoc_zip(s):
    s = str(s).strip()
    return s if s.lower().endswith(".zip") else s + ".zip"


def norm_tdoc_input(s):
    t = norm_user_input(s).strip().strip('"').strip("'")
    if t.lower().endswith(".zip"):
        t = t[:-4]
    t = re.sub(r"\s+", "", t)
    return t.upper()


def norm_spec_input(s):
    t = norm_user_input(s).strip().upper()
    t = re.sub(r"^(?:TS|TR|SPEC)\s*", "", t)
    t = re.sub(r"\s+", "", t)
    m = re.match(r"^(\d{2})\.?(\d{3})$", t)
    return "%s.%s" % (m.group(1), m.group(2)) if m else None


def docs_url(fpath):
    return "%s%s/Docs/" % (DEFAULT_ROOT, fpath)


def _norm_fpath(p):
    return re.sub(r"/+", "/", p.replace("\\", "/")).strip("/")


def _head_ok(url, timeout):
    """HEAD 探测；3GPP(IIS) 不存在路径返回 403，存在返回 200。"""
    try:
        req = urllib.request.Request(url, headers=HDR, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return getattr(r, "status", 200) == 200
    except Exception:
        return False


def _tail_num(s):
    nums = re.findall(r"(\d{1,3})", str(s))
    return int(nums[-1]) if nums else None


def _meet_key(s):
    t = re.sub(r"[^A-Za-z0-9]", "", str(s)).upper()
    t = re.sub(r"BIS$", "B", t)
    return t


# ===========================================================================
# S1+S2 会议表：真区间行 + 空壳行（有 label/日期、无 docs 链接）
# ===========================================================================
def load_meeting_table(code):
    """抓 + 解析 Meetings-<code>.htm。

    要点：**不再用 ROW_DOCS 把整行滤掉**。空壳行（如 RP-114）虽无 docs 链接，
    但有 label + 日期，是「下一个会议」的权威线索，必须保留为 stub 行。
    lo/hi 为 None 的行即 stub；其 fpath 由 derive_stub_paths() 从同组目录名派生。
    """
    if code in _TABLE_CACHE:
        return _TABLE_CACHE[code]
    st, body = None, ""
    try:
        body = _get_text(MEETINGS_URL % code)
        st = 200
    except urllib.error.HTTPError as e:
        st = e.code
    except Exception as e:
        st = str(e)[:80]

    rows, seen = [], set()
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.S | re.I):
        text = re.sub(r"<[^>]+>", " ", tr).replace("\u2011", "-").replace("&#8209;", "-")
        text = re.sub(r"\s+", " ", text).strip()
        lab = ROW_LABEL.search(text)
        if not lab:
            continue
        m = ROW_FTP.search(tr)
        rng = ROW_RANGE.search(text)
        dt = ROW_DATE.search(text)
        fpath = _norm_fpath(m.group(1)) if m else None
        if fpath and fpath in seen:      # 只按 fpath 去重；stub 行（fpath=None）保留
            continue
        if fpath:
            seen.add(fpath)
        rows.append({
            "fpath": fpath,
            "label": lab.group(1),
            "date": dt.group(1) if dt else "?",
            "lo": int(rng.group(2)) if rng else None,
            "hi": int(rng.group(4)) if rng else None,
            "stub": fpath is None,
            "derived": False,
        })
    info = {"ok": st == 200 and len(rows) > 0, "status": st,
            "rows": rows, "n_rows": len(rows),
            "n_ranged": len([r for r in rows if r["lo"] is not None]),
            "stub_n": len([r for r in rows if r["stub"]])}
    _TABLE_CACHE[code] = info
    return info


def derive_stub_paths(code, rows, ftp_dirs=None):
    """给 stub 行（无 fpath）派生目录路径。

    规则：取该前缀在会议表里「最近的有链接行」的 fpath 作为目录模板，
    把模板尾部的会议号换成 stub 行的会议号。
      例：RP-113 -> tsg_ran/TSG_RAN/TSGR_113  =>  RP-114 -> tsg_ran/TSG_RAN/TSGR_114
    若给了 ftp_dirs（S3 真实目录），优先用真实目录名，保持 bis/b 后缀写法一致。
    """
    real = [r for r in rows if r["fpath"] and not r["stub"]]
    if not real:
        return 0
    # 真实目录按会议号索引（S3）
    ftp_by_num = {}
    raw = ftp_dirs or []
    if isinstance(raw, dict):               # 容忍传入 FTP 缓存结构
        raw = raw.get("dirs", [])
    for d in raw:
        n = _tail_num(d["dir"])
        if n is not None:
            ftp_by_num.setdefault(n, d["fpath"])
    n_derived = 0
    for r in rows:
        if not r["stub"]:
            continue
        n = _tail_num(r["label"])
        if n is None:
            continue
        if n in ftp_by_num:
            r["fpath"] = ftp_by_num[n]
            r["derived"] = True
            n_derived += 1
            continue
        # 找号码最接近的有链接行做模板
        base = min(real, key=lambda x: abs((_tail_num(x["label"]) or 0) - n))
        bn = _tail_num(base["label"])
        if bn is None:
            continue
        pat = re.compile(r"(%s)" % re.escape(str(bn)))
        newp, cnt = pat.subn(str(n), base["fpath"])
        if cnt:
            r["fpath"] = newp
            r["derived"] = True
            n_derived += 1
    return n_derived


# ===========================================================================
# S3 FTP 目录列举（比会议表更新，直接取服务器真实目录名）
# ===========================================================================
def list_ftp_dirs(code):
    """列 <组根> 下所有会议目录，返回 [{dir,fpath,num}]。进程内缓存。失败返回空列表。"""
    if code in _FTP_CACHE:
        cached = _FTP_CACHE[code]
        return cached["dirs"] if isinstance(cached, dict) else cached
    grp = CODE_GROUP.get(code)
    out = []
    if not grp:
        _FTP_CACHE[code] = {"ok": False, "dirs": out}
        return out
    root = DEFAULT_ROOT + grp + "/"
    try:
        html = _get_text(root)
    except Exception:
        html = ""
    seen = set()
    if html:
        for href, text in A_HREF.findall(html):
            t = (text or "").strip().rstrip("/")
            if not t or "/" in t or t.startswith("."):
                continue
            if not re.match(r"^(TSG|TSGR)", t, re.I):
                continue
            n = _tail_num(t)
            if n is None:
                continue
            key = (t, n)
            if key in seen:
                continue
            seen.add(key)
            out.append({"dir": t, "fpath": _norm_fpath(grp + "/" + t), "num": n})
    _FTP_CACHE[code] = {"ok": bool(out), "dirs": out}
    return out


# ===========================================================================
# 候选排序 / 窗口 / 匹配
# ===========================================================================
def _estimate_bounds(rows):
    """给「无区间」行估一个号码区间（供排序）。会议表按时间倒序：越往下越旧、号码越小。

    注意：stub 行若上方（更新）无有区间行，说明它比所有已知区间都新 ——
    下界 = 下方最近有区间行的 hi+1，上界 = +inf。
    """
    n = len(rows)
    est = [None] * n
    for i, r in enumerate(rows):
        if r["lo"] is not None:
            est[i] = (r["lo"], r["hi"])
            continue
        hi_e, lo_e = None, None
        for j in range(i - 1, -1, -1):
            if rows[j]["lo"] is not None:
                hi_e = rows[j]["lo"] - 1
                break
        for j in range(i + 1, n):
            if rows[j]["lo"] is not None:
                lo_e = rows[j]["hi"] + 1
                break
        if hi_e is None and lo_e is None:
            est[i] = None
        else:
            est[i] = (lo_e if lo_e is not None else 1,
                      hi_e if hi_e is not None else 10 ** 12)
        if est[i] and est[i][0] > est[i][1]:
            est[i] = (min(est[i]), max(est[i]))
    return est


def order_candidates(rows, digits):
    """候选会议目录排序：命中区间(或估算区间)最前，其次按号码距离升序，估不出最后。"""
    est = _estimate_bounds(rows)

    def key(item):
        i, r = item
        b = est[i]
        if not b:
            return (2, 0, i)
        lo, hi = b
        if lo <= digits <= hi:
            return (0, 0, i)
        return (1, min(abs(digits - lo), abs(digits - hi)), i)
    return [r for _, r in sorted(enumerate(rows), key=key)]


def match_meeting_rows(rows, query):
    q = norm_user_input(str(query)).strip()
    if not q:
        return []
    qu, qk = q.upper(), _meet_key(q.upper())
    hits = [r for r in rows
            if _meet_key(r["label"]) == qk or (r["fpath"] and _meet_key(r["fpath"].split("/")[-1]) == qk)]
    if hits:
        return hits
    hits = [r for r in rows if r["fpath"] and
            (r["fpath"].upper() == qu or r["fpath"].upper().endswith("/" + qu))]
    if hits:
        return hits
    if re.search(r"[A-Za-z]", qu):
        hits = [r for r in rows if r["fpath"] and qu in r["fpath"].upper()]
        if hits:
            return hits
    n = _tail_num(qu)
    if n is not None:
        want_bis = ("BIS" in qu) or bool(re.search(r"\d+B$", qk))
        hits = [r for r in rows if _tail_num(r["label"]) == n
                and ("BIS" in r["label"].upper()) == want_bis]
        if hits:
            return hits
    return []


def neighbour_window(rows, idx, radius):
    lo = max(0, idx - radius)
    hi = min(len(rows), idx + radius + 1)
    return rows[lo:hi]


def suggest_meetings(rows, digits, n=5, year_hint=None):
    """按接近度给出前 n 个候选会议。

    stub 行（空壳行）估算区间上界同为 +inf，纯按距离会并列（newest-first 会把 RP-122..115
    排在 RP-114 前）。这里用「年份交叉验证」打破平局：TDoc 号年份前缀
    （262922->2026）与 stub 日期年份一致者优先，再按会议号 asc。这样 RP-114 排最前。
    """
    est = _estimate_bounds(rows)

    def dist(i):
        b = est[i]
        if not b:
            return 10 ** 12
        lo, hi = b
        if lo <= digits <= hi:
            base = 0
        else:
            base = min(abs(digits - lo), abs(digits - hi))
        r = rows[i]
        # stub 行平局打破：年份一致者排最前，其次会议号小者（更接近当前）
        if r.get("stub") and year_hint:
            yr_match = str(r.get("date", "")).startswith(str(year_hint))
            num = _tail_num(r["label"]) or 999
            return (base, 0 if yr_match else 1, num)
        if r.get("stub"):
            num = _tail_num(r["label"]) or 999
            return (base, 1, num)
        return (base, 0, 0)
    idx = sorted(range(len(rows)), key=lambda i: (dist(i), i))[:n]
    return [rows[i] for i in idx]


def probe_dirs(dirs, tdoc_zipname, timeout, workers, limit):
    """逐目录 HEAD 探测，命中即停。返回 (命中目录, 探测次数)。"""
    if limit is not None and limit <= 0:
        return None, 0
    cand = dirs[:limit] if limit is not None else dirs
    tried, i = 0, 0
    w = max(1, workers)
    while i < len(cand):
        chunk = cand[i:i + w]
        i += w
        with ThreadPoolExecutor(max_workers=len(chunk)) as ex:
            futs = {ex.submit(_head_ok, docs_url(d) + tdoc_zipname, timeout): d for d in chunk}
            for fut in as_completed(futs):
                tried += 1
                if fut.result():
                    for f2 in futs:
                        f2.cancel()
                    return futs[fut], tried
    return None, tried


# ===========================================================================
# S4 号码外推：尾号 > 最新真区间上界时，按会议序号往后试
# ===========================================================================
def extrapolate_dirs(code, rows, ftp_dirs, digits, k, year_hint=None):
    """生成「未来会议」候选目录（S4）。返回 [{fpath, num, why}]。

    规则：
      1. 找最新有区间行（hi 最大）与其会议号 N0；仅当 digits > 该 hi 才外推。
      2. 候选会议号 = N0+1 .. N0+k。
      3. 目录名来源优先级：S3 真实 FTP 目录 > 从最新行 fpath 派生。
      4. 年份交叉验证：TDoc 号「26xxxx」-> 2026；若 stub/真实目录带日期且年份一致，
         该候选排前（year_hint 命中的放最前，其余仍保留以防日期未公开）。
    """
    ranged = [r for r in rows if r["lo"] is not None]
    if not ranged:
        return []
    latest = max(ranged, key=lambda r: r["hi"])
    if digits <= latest["hi"]:
        return []
    n0 = _tail_num(latest["label"])
    if n0 is None:
        return []
    ftp_by_num = {}
    for d in (ftp_dirs or []):
        ftp_by_num.setdefault(d["num"], d["fpath"])
    # stub 行按会议号索引（带日期，可做年份验证）
    stub_by_num = {}
    for r in rows:
        if r["stub"]:
            n = _tail_num(r["label"])
            if n is not None and r.get("fpath"):
                stub_by_num[n] = r
    base_fp = latest["fpath"]
    bn = _tail_num(latest["label"])
    pat = re.compile(r"(%s)" % re.escape(str(bn))) if bn is not None else None

    out = []
    preferred = []
    for step in range(1, max(0, k) + 1):
        n = n0 + step
        fp = ftp_by_num.get(n)
        why = "ftp真实目录"
        if not fp:
            sr = stub_by_num.get(n)
            if sr:
                fp = sr["fpath"]
                why = "会议表空壳行派生"
        if not fp and pat and base_fp:
            fp = pat.sub(str(n), base_fp)
            why = "会议号外推派生"
        if not fp:
            continue
        yr_ok = False
        if year_hint:
            sr = stub_by_num.get(n)
            if sr and sr.get("date", "").startswith(str(year_hint)):
                yr_ok = True
        out.append({"fpath": fp, "num": n, "why": why, "year_ok": yr_ok})
        if yr_ok:
            preferred.append(out[-1])
    # 年份一致的排最前，其余按会议号升序
    rest = [x for x in out if not x["year_ok"]]
    return preferred + rest


def tdoc_year(digits):
    """TDoc 尾号前两位 -> 年份：262922 -> 2026；若不像年份则返回 None。"""
    if digits is None:
        return None
    s = str(digits)
    if len(s) < 6:
        return None
    yy = int(s[:2])
    return 2000 + yy if 0 <= yy <= 99 else None


# ===========================================================================
# 定位主流程
# ===========================================================================
def resolve_tdoc(tdoc, timeout=25, workers=8, scan=True, scan_limit=10,
                 force_scan=False, base=None, meeting=None, radius=5,
                 extrapolate=True, extrapolate_k=3, ftp_list=True):
    """定位 TDoc。status ∈ {found, not_found, no_table, unsupported}。

    how 字段标明命中来源：manual / meeting / range / stub / ftp / extrapolate / scan。
    """
    code, digits, z = tdoc_code(tdoc), tdoc_num(tdoc), tdoc_zip(tdoc)
    out = {"tdoc": tdoc, "zip": z, "code": code, "digits": digits,
           "status": None, "dir": None, "docs_base": None, "how": None,
           "tried": 0, "scan_total": None, "source_log": []}

    if base:                                   # S0 手工 URL：零索引，最高优先
        out.update(status="found", dir="(手工 --base)", docs_base=base, how="manual")
        out["source_log"].append("S0 手工 URL（零索引）")
        return out
    if digits is None:
        out["status"] = "unsupported"
        return out

    info = load_meeting_table(code)
    if not info["ok"]:
        out["status"] = "no_table"
        out["note"] = ("Meetings-%s.htm 无可解析会议行(status=%s，空壳页)"
                       % (code, info["status"]))
        return out
    rows = info["rows"]
    out["rows_n"] = len(rows)
    out["n_ranged"] = info["n_ranged"]
    out["stub_n"] = info.get("stub_n", 0)

    # S3 FTP 目录列举（真实、更新）
    ftp_dirs = list_ftp_dirs(code) if ftp_list else []
    n_der = derive_stub_paths(code, rows, ftp_dirs)
    out["ftp_dirs_n"] = len(ftp_dirs)
    out["stub_derived"] = n_der
    if ftp_dirs:
        out["source_log"].append("S3 FTP 目录列举：%d 个真实会议目录" % len(ftp_dirs))
    if n_der:
        out["source_log"].append("S2 空壳行派生：%d 个（如 RP-114）" % n_der)

    ordered = order_candidates(rows, digits)
    ordered_dirs = []
    seen = set()
    for r in ordered:
        if r["fpath"] and r["fpath"] not in seen:
            seen.add(r["fpath"])
            ordered_dirs.append(r["fpath"])

    # ---- L0 指定会议 ±radius 窗口（用户已给出会议或经 --ask 输入）----
    if meeting:
        hits = match_meeting_rows(rows, meeting)
        if not hits:
            out["meeting_note"] = "未在 Meetings-%s 里找到会议 %s" % (code, meeting)
        else:
            idx = rows.index(hits[0])
            win = neighbour_window(rows, idx, radius)
            dirs = []
            ws = set()
            for r in order_candidates(win, digits):
                if r["fpath"] and r["fpath"] not in ws:
                    ws.add(r["fpath"])
                    dirs.append(r["fpath"])
            out["scan_total"] = len(dirs)
            out["scanned"] = len(dirs)
            out["meeting_win"] = ("定位到 %s，取前后各 %d 个 → %d 个目录"
                                  % (hits[0]["label"], radius, len(dirs)))
            d, tried = probe_dirs(dirs, z, timeout, workers, len(dirs))
            out["tried"] += tried
            if d:
                out.update(status="found", dir=d, docs_base=docs_url(d),
                           how="meeting" if not hits[0].get("derived") else "stub")
                return out

    # ---- S1 区间命中（只用「真区间」行，最可靠）----
    if not force_scan:
        hits = [r for r in ordered if r["lo"] is not None and r["lo"] <= digits <= r["hi"]]
        if hits:
            d, tried = probe_dirs([r["fpath"] for r in hits], z, timeout, workers, 8)
            out["tried"] += tried
            if d:
                out.update(status="found", dir=d, docs_base=docs_url(d), how="range")
                return out

    # ---- S4 号码外推（digits 超过最新区间上界时，往后试 N+1..N+k）----
    if extrapolate:
        yr = tdoc_year(digits)
        ex = extrapolate_dirs(code, rows, ftp_dirs, digits, extrapolate_k, year_hint=yr)
        if ex:
            ex_dirs, ex_seen = [], set()
            for e in ex:
                if e["fpath"] not in ex_seen:
                    ex_seen.add(e["fpath"])
                    ex_dirs.append(e["fpath"])
            out["source_log"].append("S4 外推：会议号 >%s，试 %d 个候选目录%s"
                                     % (_tail_num(max(rows, key=lambda r: r["hi"] or 0)["label"]),
                                        len(ex_dirs),
                                        ("（年份优先 %s）" % yr) if yr else ""))
            d, tried = probe_dirs(ex_dirs, z, timeout, workers, len(ex_dirs))
            out["tried"] += tried
            if d:
                hit = next((e for e in ex if e["fpath"] == d), {})
                how = "extrapolate"
                if hit.get("why") == "ftp真实目录":
                    how = "ftp"
                elif hit.get("why") == "会议表空壳行派生":
                    how = "stub"
                out.update(status="found", dir=d, docs_base=docs_url(d), how=how,
                           extrap_why=hit.get("why"))
                return out

    # ---- S2/S3 全表遍历兜底（含 stub 派生目录 + FTP 真实目录，受 scan_limit 限制）----
    if scan or force_scan:
        all_dirs = list(ordered_dirs)              # 会议表（含 stub 派生）
        for d in (list_ftp_dirs(code) if ftp_list else []):
            if d["fpath"] not in all_dirs:
                all_dirs.append(d["fpath"])        # FTP 真实目录（会议表可能没有）
        out["scan_total"] = len(all_dirs)
        d, tried = probe_dirs(all_dirs, z, timeout, workers, scan_limit)
        out["tried"] += tried
        out["scanned"] = min(len(all_dirs), scan_limit)
        if d:
            out.update(status="found", dir=d, docs_base=docs_url(d),
                       how="scan(forced)" if force_scan else "scan")
            return out

    out["status"] = "not_found"
    out["suggest"] = suggest_meetings(rows, digits, 5, year_hint=tdoc_year(digits))
    return out


# ===========================================================================
# 规范（TS / TR）—— 与原实现一致，保留能力
# ===========================================================================
def parse_ver(fn):
    stem = fn[:-4] if fn.lower().endswith(".zip") else fn
    m = VER_RE.search(stem)
    if not m:
        return None
    major = VER_LETTER.get(m.group(1).lower())
    if major is None:
        return None
    return (major, int(m.group(2), 16), int(m.group(3), 16) if m.group(3) else 0)


def ver_str(v):
    return "v%d.%d.%d" % v if v else "?"


def fetch_spec_versions(spec):
    digits = spec.replace(".", "")
    series = spec.split(".")[0]
    try:
        html = _get_text(SPEC_URL % digits)
    except Exception:
        html = ""
    seen, out = set(), []
    for path, sub, fn in SPEC_LINK.findall(html):
        if sub.lower() != spec.lower() or fn.lower() in seen:
            continue
        seen.add(fn.lower())
        out.append({"file": fn, "url": "https://www.3gpp.org" + path, "ver": parse_ver(fn)})
    if out:
        if all(v["ver"] for v in out):
            out.sort(key=lambda v: v["ver"], reverse=True)
        return out, "dynareport"
    url = "%sSpecs/archive/%s_series/%s/" % (DEFAULT_ROOT, series, spec)
    try:
        html = _get_text(url)
    except Exception:
        return [], "none"
    out2 = []
    for href, text in A_HREF.findall(html):
        t = (text or "").strip()
        if not t.lower().endswith(".zip") or t.lower() in seen:
            continue
        seen.add(t.lower())
        out2.append({"file": t, "url": url + t, "ver": parse_ver(t)})
    out2.sort(key=lambda v: (v["ver"] is None, [-x for x in v["ver"]] if v["ver"] else []))
    return out2, "ftp_listing"


def pick_version(versions, want):
    if not versions:
        return None, "该规范未解析到任何版本"
    if not want:
        return versions[0], None
    w = norm_user_input(want).strip()
    if re.fullmatch(r"[A-Za-z][0-9A-Fa-f]{1,2}", w):
        for v in versions:
            if re.search(r"-%s\.zip$" % re.escape(w), v["file"], re.I):
                return v, None
        return None, "未找到版本后缀 %s" % w
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", w, re.I)
    if m:
        tgt = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        for v in versions:
            if v["ver"] == tgt:
                return v, None
        avail = ", ".join(ver_str(v["ver"]) for v in versions[:6])
        return None, "未找到 %s（前几个可用：%s）" % (want, avail)
    return None, "无法识别的版本写法：%s" % want


# ===========================================================================
# 下载与主流程
# ===========================================================================
def download_one(name, base, out_dir, timeout):
    os.makedirs(out_dir, exist_ok=True)
    n, st, sz = fetch(name, base, out_dir, timeout)
    ok = st == "ok" and is_valid_zip(os.path.join(out_dir, n))
    return {"zip": n, "status": "ok" if ok else "FAIL",
            "size_or_err": sz, "file": os.path.join(out_dir, n) if ok else None}


def _print_suggest(sug):
    if not sug:
        return
    print("     可能的会议（按号码接近度，可直接用作 --meeting 的值）：", flush=True)
    for r in sug:
        print("       - %-14s %-10s %s"
              % (r["label"], r["date"], (r.get("fpath") or "?").split("/")[-1]), flush=True)


def _print_not_found(r, args):
    if r.get("meeting_note"):
        why = r["meeting_note"] + "（该模式未走全表遍历）"
    elif r.get("scanned"):
        why = "已遍历 %s / %s 个会议目录" % (r.get("scanned"), r.get("scan_total"))
    elif not args.scan and not args.force_scan:
        why = "已按区间探测 %s 个目录（L2 遍历未启用）" % r.get("tried", 0)
    else:
        why = "未命中"
    print("     未找到：%s" % why, flush=True)
    print("     提示：① 该号可能确实不存在；② 用 --base 直给 Docs 目录 URL（零索引）；"
          "③ 用 --meeting <会议> 在指定会议附近再扫；④ 加 --extrapolate-k N 扩大外推。"
          % (), flush=True)
    _print_suggest(r.get("suggest"))


def _ask_and_retry(tdoc, r, args):
    _print_not_found(r, args)
    while True:
        try:
            ans = input("     请输入会议号/目录名（或粘贴 Docs 目录 URL；回车跳过）：")
        except EOFError:
            print("     （无交互输入，跳过）", flush=True)
            return r
        ans = (ans or "").strip()
        if not ans:
            return r
        if ans.lower().startswith("http"):
            r2 = resolve_tdoc(tdoc, timeout=min(args.timeout, 25), base=ans)
        else:
            r2 = resolve_tdoc(tdoc, timeout=min(args.timeout, 25), workers=args.workers,
                              scan=False, scan_limit=args.scan_limit, base=args.base,
                              meeting=ans, radius=args.radius, extrapolate=args.extrapolate,
                              extrapolate_k=args.extrapolate_k, ftp_list=bool(args.ftp_list))
        if r2["status"] == "found":
            print("     指定命中：%s（%s）" % (r2["dir"], r2.get("meeting_win") or ""),
                  flush=True)
            return r2
        print("     仍未找到：%s" % (r2.get("meeting_note") or "该窗口内无此号"), flush=True)
        _print_suggest(r2.get("suggest"))
        r = r2


def run_tdocs(items, args, index):
    out_root = os.path.join(args.out, "by_tdoc")
    os.makedirs(out_root, exist_ok=True)
    for raw in items:
        tdoc = norm_tdoc_input(raw)
        if not tdoc:
            continue
        print("[TD] 定位 %s ..." % tdoc, flush=True)
        r = resolve_tdoc(tdoc, timeout=min(args.timeout, 25), workers=args.workers,
                         scan=args.scan, scan_limit=args.scan_limit,
                         force_scan=args.force_scan, base=args.base,
                         meeting=args.meeting, radius=args.radius,
                         extrapolate=args.extrapolate,
                         extrapolate_k=args.extrapolate_k,
                         ftp_list=bool(args.ftp_list))
        if r["source_log"]:
            for s in r["source_log"]:
                print("     · %s" % s, flush=True)

        if r["status"] == "not_found" and args.ask:
            r = _ask_and_retry(tdoc, r, args)

        rec = {"kind": "tdoc", "tdoc": tdoc, "locate": r["status"], "how": r.get("how"),
               "dir": r.get("dir"), "tried": r.get("tried"),
               "rows_n": r.get("rows_n"), "n_ranged": r.get("n_ranged"),
               "stub_n": r.get("stub_n"), "ftp_dirs_n": r.get("ftp_dirs_n"),
               "extrap_why": r.get("extrap_why"),
               "scan_total": r.get("scan_total"), "note": r.get("note"),
               "sources": " | ".join(r.get("source_log", []))}

        if r["status"] == "found":
            how = r.get("how") or ""
            if how == "meeting":
                print("     指定会议命中：%s（%s）" % (r["dir"], r.get("meeting_win") or ""),
                      flush=True)
            elif how == "stub":
                print("     空壳行派生命中：%s" % r["dir"], flush=True)
            elif how == "ftp":
                print("     FTP 真实目录命中：%s" % r["dir"], flush=True)
            elif how == "extrapolate":
                print("     号码外推命中：%s（%s）" % (r["dir"], r.get("extrap_why") or ""),
                      flush=True)
            elif how.startswith("scan"):
                print("     兜底命中：第 %s 次探测落在 %s（候选共 %s 个，上限 %s）"
                      % (r.get("tried"), r["dir"], r.get("scan_total"), args.scan_limit),
                      flush=True)
            elif how == "range":
                print("     区间命中：%s" % r["dir"], flush=True)
            else:
                print("     手工指定：%s" % r["docs_base"], flush=True)

            if args.dry_run:
                rec["status"] = "planned"
                rec["url"] = r["docs_base"] + tdoc_zip(tdoc)
                print("     [dry-run] %s" % rec["url"], flush=True)
            else:
                res = download_one(tdoc_zip(tdoc), r["docs_base"], out_root, args.timeout)
                rec.update(res)
                msg = ("%d B" % res["size_or_err"]) if res["status"] == "ok" \
                    else str(res.get("size_or_err"))
                print("     -> %s  %s" % (res["status"], msg), flush=True)
        elif r["status"] == "not_found":
            rec["status"] = "not_found"
            if not args.ask:
                _print_not_found(r, args)
        elif r["status"] == "no_table":
            rec["status"] = "no_table"
            print("     该前缀无会议表：%s" % r.get("note"), flush=True)
            print("     提示：用 --base 直给 Docs 目录 URL。", flush=True)
        else:
            rec["status"] = "unsupported"
            print("     无法识别为 TDoc 号。", flush=True)
        index.append(rec)


def run_specs(items, args, index):
    out_root = os.path.join(args.out, "specs")
    os.makedirs(out_root, exist_ok=True)
    for raw in items:
        spec = norm_spec_input(raw)
        if not spec:
            index.append({"kind": "spec", "input": raw, "status": "unsupported"})
            print("[TD] 无法识别为规范号：%s" % raw, flush=True)
            continue
        print("[TD] 规范 %s ..." % spec, flush=True)
        versions, src = fetch_spec_versions(spec)
        rec = {"kind": "spec", "spec": spec, "status": None, "source": src,
               "n_versions": len(versions)}
        if not versions:
            rec["status"] = "not_found"
            print("     未解析到任何版本。", flush=True)
            index.append(rec)
            continue
        rec["latest"] = "%s (%s)" % (ver_str(versions[0]["ver"]), versions[0]["file"])
        v, err = pick_version(versions, args.spec_ver)
        if not v:
            rec["status"] = "not_found"
            rec["note"] = err
            print("     %s" % err, flush=True)
            index.append(rec)
            continue
        rec["picked"], rec["picked_ver"] = v["file"], ver_str(v["ver"])
        print("     选中 %s  %s   (共 %d 个版本，来源 %s)"
              % (ver_str(v["ver"]), v["file"], len(versions), src), flush=True)
        if args.dry_run:
            rec["status"] = "planned"
            rec["url"] = v["url"]
            print("     [dry-run] %s" % v["url"], flush=True)
        else:
            res = download_one(v["file"], v["url"].rsplit("/", 1)[0] + "/", out_root, args.timeout)
            rec.update(res)
            msg = ("%d B" % res["size_or_err"]) if res["status"] == "ok" \
                else str(res.get("size_or_err"))
            print("     -> %s  %s" % (res["status"], msg), flush=True)
        index.append(rec)


def main():
    ap = argparse.ArgumentParser(
        description="3GPP 按号直下（多来源定位 + 外推 + 有限探测）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="例：python tdoc_direct.py --get-tdoc RP-262922 --out Docs")
    ap.add_argument("--get-tdoc", help="按 TDoc 号下载，支持多值(逗号/分号/顿号/空格)")
    ap.add_argument("--get-spec", help="按 TS/TR 号下载，支持多值")
    ap.add_argument("--direct", help="混合输入，自动识别 TDoc / 规范号")
    ap.add_argument("--spec-ver", help="规范版本：i40 / j50 / v18.4.0；默认取最新")
    ap.add_argument("--meeting", help="[L0] 指定会议，在其前后 ±radius 个目录内扫描")
    ap.add_argument("--radius", type=int, default=None, help="L0 前后各扫几个目录")
    ap.add_argument("--ask", action="store_true", help="未命中时交互式输入会议号或 URL，再走 L0")
    ap.add_argument("--base", help="[S0] 直给 Docs 目录 URL（零索引，最高优先）")
    ap.add_argument("--out", default=None, help="输出根目录，默认 Docs")
    ap.add_argument("--workers", type=int, default=None, help="HEAD/下载并发，默认 8")
    ap.add_argument("--timeout", type=int, default=None, help="下载超时秒，默认 90")
    ap.add_argument("--scan-limit", type=int, default=None, help="总探测上限，默认 10")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--scan", dest="scan", action="store_true", help="启用遍历兜底（默认启用）")
    g.add_argument("--no-scan", dest="scan", action="store_false", help="关闭遍历兜底")
    ap.set_defaults(scan=None)
    ap.add_argument("--force-scan", action="store_true", help="强制走遍历兜底（跳过 L1）")
    ge = ap.add_mutually_exclusive_group()
    ge.add_argument("--extrapolate", dest="extrapolate", action="store_true",
                    help="启用号码外推（默认启用）")
    ge.add_argument("--no-extrapolate", dest="extrapolate", action="store_false",
                    help="关闭号码外推")
    ap.set_defaults(extrapolate=None)
    gf = ap.add_mutually_exclusive_group()
    gf.add_argument("--ftp-list", dest="ftp_list", action="store_true",
                    help="启用 FTP 目录列举（默认启用）")
    gf.add_argument("--no-ftp-list", dest="ftp_list", action="store_false",
                    help="关闭 FTP 目录列举")
    ap.set_defaults(ftp_list=None)
    ap.add_argument("--extrapolate-k", type=int, default=None,
                    help="外推最多往后试几个会议号，默认 3")
    ap.add_argument("--env", help="指定配置文件路径")
    ap.add_argument("--show-config", action="store_true", help="打印生效配置后退出")
    ap.add_argument("--no-cache", action="store_true", help="本次不使用索引缓存")
    ap.add_argument("--refresh-cache", action="store_true", help="忽略已有索引缓存，重新抓取")
    ap.add_argument("--cache-ttl", type=int, default=None, help="索引缓存有效期秒数")
    ap.add_argument("--cache-dir", default=None, help="索引缓存目录")
    ap.add_argument("--clear-cache", action="store_true", help="清空索引缓存后退出")
    ap.add_argument("--dry-run", action="store_true", help="只定位、打印 URL，不下载")
    args = ap.parse_args()

    if args.env:
        load_env(args.env)
    args.workers = cfg_int("WORKERS", args.workers, 1)
    args.timeout = cfg_int("TIMEOUT", args.timeout, 1)
    args.scan_limit = cfg_int("SCAN_LIMIT", args.scan_limit, 0)
    args.radius = cfg_int("NEIGHBOR_RADIUS", args.radius, 0)
    args.extrapolate_k = cfg_int("EXTRAPOLATE_K", args.extrapolate_k, 0)
    args.out = cfg_str("OUT", args.out) or "Docs"
    if args.scan is None:
        args.scan = bool(cfg_int("SCAN", None, 0))
    if args.extrapolate is None:
        args.extrapolate = bool(cfg_int("EXTRAPOLATE", 1, 0))
    if args.ftp_list is None:
        args.ftp_list = bool(cfg_int("FTP_LIST", None, 0))
    _cache_default_dir = os.path.join(args.out, _cache.DEFAULT_SUBDIR)
    _cache.configure(
        enabled=bool(cfg_int("CACHE", None, 0)) and not args.no_cache,
        ttl=cfg_int("CACHE_TTL", args.cache_ttl, 0),
        directory=(cfg_str("CACHE_DIR", args.cache_dir) or _cache_default_dir),
        refresh=bool(args.refresh_cache))

    if args.clear_cache:
        _cache.clear()
        return

    if args.show_config:
        env = load_env()
        print("[TD] 配置文件 = %s" % (env.get("__file__") or "(无，使用默认值)"))
        for k in ("SCAN_LIMIT", "EXTRAPOLATE_K", "NEIGHBOR_RADIUS", "WORKERS", "TIMEOUT", "OUT"):
            print("     %-16s = %s" % (k, getattr(args, k.lower(), None)))
        print("     SCAN            = %s" % (1 if args.scan else 0))
        print("     EXTRAPOLATE     = %s" % (1 if args.extrapolate else 0))
        print("     FTP_LIST        = %s" % (1 if args.ftp_list else 0))
        ci = _cache.info()
        print("     CACHE           = %s" % (1 if ci["enabled"] else 0))
        print("     CACHE_TTL       = %s" % ci["ttl"])
        print("     CACHE_DIR       = %s" % ci["dir"])
        return

    groups = []
    if args.get_tdoc:
        groups.append(("tdoc", split_list(args.get_tdoc)))
    if args.get_spec:
        groups.append(("spec", split_list(args.get_spec)))
    if args.direct:
        raw = re.sub(r"\b(TS|TR)\s+(\d{2}\.\d{3})", r"\1\2", args.direct, flags=re.I)
        t, s = [], []
        for x in split_list(raw):
            y = norm_user_input(x).strip()
            if SPEC_IN_RE.match(y) or re.fullmatch(r"\d{5}", y) or re.match(r"^(TS|TR)\d", y.upper()):
                s.append(y)
            elif TDOC_IN_RE.match(y):
                t.append(y)
            else:
                print("[TD] 忽略无法识别项：%s" % x, file=sys.stderr)
        if t:
            groups.append(("tdoc", t))
        if s:
            groups.append(("spec", s))
    if not groups:
        ap.error("至少指定 --get-tdoc / --get-spec / --direct 之一")

    if args.base:
        args.base = args.base if args.base.endswith("/") else args.base + "/"

    index = []
    for kind, items in groups:
        if kind == "tdoc":
            run_tdocs(items, args, index)
        else:
            run_specs(items, args, index)

    os.makedirs(args.out, exist_ok=True)
    idx_path = os.path.join(args.out, "direct_index.json")
    with open(idx_path, "w", encoding="utf-8") as fh:
        json.dump({"tool": "tdoc_direct", "version": "2.0.1", "dry_run": bool(args.dry_run),
                   "count": len(index), "items": index}, fh, ensure_ascii=False, indent=2)
    log_path = os.path.join(args.out, "_direct_log.csv")
    with open(log_path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["kind", "input", "status", "locate", "how", "dir_or_file",
                    "size_or_err", "note", "sources"])
        for r in index:
            w.writerow([r.get("kind"), r.get("tdoc") or r.get("spec") or r.get("input"),
                        r.get("status"), r.get("locate", ""), r.get("how", ""),
                        r.get("dir") or r.get("file"), r.get("size_or_err", ""),
                        r.get("note", ""), r.get("sources", "")])

    ok = sum(1 for r in index if r.get("status") in ("ok", "planned"))
    fail = [r for r in index if r.get("status") not in ("ok", "planned")]
    print("[TD] DONE 总=%d 成功=%d 未取得=%d" % (len(index), ok, len(fail)))
    print("[TD] 索引=%s" % idx_path)
    print("[TD] 日志=%s" % log_path)
    if fail:
        for r in fail:
            print("     - %s  [%s]  %s"
                  % (r.get("tdoc") or r.get("spec") or r.get("input"),
                     r.get("status"), r.get("note", "")))
    if index and not ok:
        sys.exit(3)


if __name__ == "__main__":
    main()
