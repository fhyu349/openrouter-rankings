#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取 OpenRouter 模型日榜，直接写入 Supabase（仓库只存代码，不存数据）。

为什么写数据库而不是提交文件：每小时一个 500KB 的 JSON commit 进 git，
历史 blob 会无限膨胀；写进 Supabase 只保留最近 30 天，空间可控。

接口行为（2026-12 实测）：
  * 只暴露"已经结束的 UTC 日"，每个 (模型, 变体) 只返回它最近有量的一天；
    所以 payload 里最大的 date 就是最新完整日，不需要再按行数做"多数日"判断。
  * 当日数据在次日仍会被修订（隐私请求剔除、用量结算有延迟），
    因此每小时重抓一遍、值变了就覆盖，直到该日滑出接口窗口。

环境变量（GitHub Actions 里由 Secrets 注入）：
    SUPABASE_URL           https://<project>.supabase.co
    SUPABASE_SERVICE_KEY   service_role 密钥（写入用，绕过 RLS）

用法：
    python scripts/01_抓取_每日榜单.py                    # 抓取并写库
    python scripts/01_抓取_每日榜单.py --dry-run          # 只抓不写
    python scripts/01_抓取_每日榜单.py --repair-checksums # 按库中现有数据重算校验和
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

# view=day 是关键：不带 view 时接口默认 week，返回的是滚动 7 天总量，
# 不是单日用量（旧数据 111T/天 的误读就是这么来的）。
API = ("https://openrouter.ai/api/frontend/v1/public/stats/rankings/models"
       "?view=day")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

TABLE = "openrouter_models_daily"
CHECKSUMS_TABLE = "ingest_checksums"
RETENTION_DAYS = 30
CHANGE_DP = 9   # change 浮点统一保留的小数位（见 _canon_change）
MIN_DAY_ROWS = 50

SB_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SB_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")

INT_FIELDS = [
    "total_prompt_tokens", "total_completion_tokens",
    "total_native_tokens_reasoning", "total_native_tokens_cached", "count",
    "num_media_prompt", "num_media_completion", "image_output_requests",
    "num_video_prompt", "video_output_seconds", "rerank_documents",
    "stt_transcript_characters", "num_audio_prompt", "total_tool_calls",
    "requests_with_tool_call_errors", "total_byok_prompt_tokens",
    "total_byok_completion_tokens",
]


def fetch(retries: int = 6, timeout: int = 90) -> dict:
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(API, headers={"User-Agent": UA,
                                                       "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last = exc
            wait = min(2 ** attempt, 30)
            print(f"  ! 第 {attempt + 1} 次失败：{exc}，{wait}s 后重试", file=sys.stderr)
            time.sleep(wait)
    raise SystemExit(f"抓取失败：{last}")


# API 的 view=day 以"最后一个完整小时"为 as-of；07:44 请求返回的最新桶是 06:00，
# 说明 00:xx 请求的 24h 窗口在 00:00 收口，基本等于前一 UTC 日。
# 01:xx 之后会带进当天 1-3 小时，所以窗口只留 00:00-00:59。
CAPTURE_HOURS = range(0, 1)   # 00:00-00:59 UTC 采前一 UTC 日
# 新口径（view=day）从这天开始；之前的行是 view=week 的旧数据，
# 发现它们还在就拒绝写入，避免新旧口径混在一张表里。
DAILY_EPOCH = "2026-12-02"


def capture_target(now: datetime | None = None) -> str:
    """这次采集要落成哪一天：前一个 UTC 日。

    view=day 返回的是"最近 24 小时"，不是日历日桶；但 API 以最后一个完整小时
    为 as-of（07:44 请求返回 06:00 桶），所以 00:00-00:59 UTC 的请求，窗口在
    00:00 收口，基本等于前一个 UTC 日。01:xx 之后会带进当天 1-3 小时，
    窗口之外的定时轮次直接跳过，宁缺不假。
    """
    now = now or datetime.now(timezone.utc)
    return (now.date() - timedelta(days=1)).isoformat()


def in_capture_window(now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    return now.hour in CAPTURE_HOURS


def _canon_change(v):
    """change 是唯一的浮点列；Supabase 的 numeric 只留 15 位小数，
    接口给的是 17 位有效数字，回读时会少几位，导致两端算出的校验和对不上。
    存储前统一四舍五入到 CHANGE_DP 位：库能原样存下、读回来也一字不差。"""
    if isinstance(v, float):
        return round(v, CHANGE_DP)
    return v


# 接续端会把库里的 rankingmetricvalue 改名成接口写法再入库；两端做哈希前
# 统一压回小写，否则同样的数据在两端的键名不同，哈希永远对不上。
_KEY_ALIAS = {"rankingMetricValue": "rankingmetricvalue"}


def to_row(r: dict, day: str) -> dict:
    row = {
        "date": day,
        "model_permaslug": r.get("model_permaslug"),
        "variant": r.get("variant") or "standard",
        "variant_permaslug": r.get("variant_permaslug"),
        "change": _canon_change(r.get("change")),
    }
    for f in INT_FIELDS:
        row[f] = int(r.get(f) or 0)
    # Postgres 把未加引号的标识符转成小写，所以库里这一列叫 rankingmetricvalue
    row["rankingmetricvalue"] = int(r.get("rankingMetricValue") or 0)
    return row


def sb(path: str, method: str = "GET", payload=None, extra_headers: dict | None = None,
       retries: int = 3):
    url = f"{SB_URL}/rest/v1/{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {
        "apikey": SB_KEY,
        "Authorization": f"Bearer {SB_KEY}",
        "Content-Type": "application/json",
    }
    headers.update(extra_headers or {})
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read().decode()
                return resp.status, (json.loads(body) if body.strip() else None)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")
            # 4xx 是请求本身的问题，重试没用；5xx/429/超时才退避重试
            if exc.code < 500 and exc.code != 429:
                raise RuntimeError(f"Supabase {exc.code}：{detail[:600]}") from exc
            last = f"HTTP {exc.code}：{detail[:300]}"
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        if attempt + 1 < retries:
            wait = 2 * (attempt + 1)
            print(f"  ! Supabase 请求失败：{last}，{wait}s 后重试", file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError(f"Supabase 请求失败（已重试 {retries} 次）：{last}")



def canon_hash(rows) -> str:
    """与接续端一致的规范化哈希：时间字段不参与（数据库会改写其文本形式）。"""
    import hashlib
    parts = []
    for r in rows:
        d = {_KEY_ALIAS.get(k, k): _canon_change(v) for k, v in dict(r).items()
             if k not in ("captured_at", "t")}
        parts.append(json.dumps(d, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":")))
    parts.sort()
    return hashlib.sha256(("[" + ",".join(parts) + "]").encode("utf-8")).hexdigest()


def get_checksum(source: str, batch: str) -> str:
    """读云端这一批的 sha256；没有就返回空串。"""
    batch = str(batch)[:19]
    _, data = sb(f"{CHECKSUMS_TABLE}?select=sha256"
                 f"&source=eq.{urllib.parse.quote(source)}"
                 f"&batch=eq.{urllib.parse.quote(batch)}")
    return (data[0].get("sha256") if data else "") or ""


def save_checksum(source: str, batch: str, rows: list, sha: str | None = None) -> None:
    """把这一批的校验和记到云端，供本机接续时核对是否被篡改。

    这里必须**写完回读**：旧版把异常吞掉只打一行警告，结果数据已覆盖、
    校验和还是上一版，本机接续就会把正常数据误判为"被篡改"（11-30 就是这么卡住的）。
    写失败直接抛错让 Action 变红，下一轮小时任务会自动重试。
    """
    batch = str(batch)[:19]
    sha = sha or canon_hash(rows)
    sb(f"{CHECKSUMS_TABLE}?on_conflict=source,batch", "POST",
       [{"source": source, "batch": batch, "rows": len(rows), "sha256": sha}],
       {"Prefer": "resolution=merge-duplicates,return=minimal"})
    got = get_checksum(source, batch)
    if got != sha:
        raise RuntimeError(f"校验和回读不一致：写 {sha[:12]}…，读 {got[:12] or '空'}")
    print(f"  校验和已记：{source}/{batch}（{len(rows)} 行，{sha[:12]}…）")


def same_day_rows(api_rows: list[dict], db_rows: list[dict]) -> bool:
    """比较接口行与库中回读行，判断"值"是否一致。

    change 是浮点，Supabase 的 numeric 只保留约 15 位有效数字，
    接口给 47220585.06153846、库里回 47220585.0615385，值不等但只差 1e-16；
    对 change 用相对误差比较，其余字段严格相等。
    """
    if len(api_rows) != len(db_rows):
        return False
    key = lambda r: (r.get("model_permaslug"), r.get("variant"))  # noqa: E731
    a = {key(r): r for r in api_rows}
    b = {key(r): r for r in db_rows}
    if set(a) != set(b):
        return False
    fields = [f for f in (api_rows[0] if api_rows else {}) if f != "change"]
    for k, ra in a.items():
        rb = b[k]
        for f in fields:
            if ra.get(f) != rb.get(f):
                return False
        x, y = ra.get("change"), rb.get("change")
        if x is None or y is None:
            if x is not y:
                return False
        elif not math.isclose(float(x), float(y), rel_tol=1e-12, abs_tol=1e-12):
            return False
    return True


def validate_day(day: str, day_rows: list[dict]) -> None:
    """写入前的基本合理性检查，挡住截断/重复/全零这类坏批次。"""
    seen: set[tuple] = set()
    for r in day_rows:
        if str(r.get("date"))[:10] != day:
            raise SystemExit(f"{day} 的批次里混入了 {r.get('date')!r}")
        key = (r.get("model_permaslug"), r.get("variant"))
        if not key[0] or not key[1]:
            raise SystemExit(f"{day} 有行缺少 model_permaslug / variant")
        if key in seen:
            raise SystemExit(f"{day} 主键重复：{key}")
        seen.add(key)
        if r.get("rankingmetricvalue", 0) < 0 or r.get("count", 0) < 0:
            raise SystemExit(f"{day} 出现负数：{key}")
    if sum(r.get("rankingmetricvalue", 0) for r in day_rows) <= 0:
        raise SystemExit(f"{day} 所有模型的 rankingMetricValue 都是 0，拒绝写入")


def fetch_all(path: str, page: int = 1000) -> list[dict]:
    """PostgREST 单次最多回 1000 行，必须 limit/offset 翻页。"""
    out: list[dict] = []
    off = 0
    while True:
        sep = "&" if "?" in path else "?"
        _, chunk = sb(f"{path}{sep}limit={page}&offset={off}")
        if not chunk:
            break
        out.extend(chunk)
        if len(chunk) < page:
            break
        off += page
    return out


def repair_checksums(source: str = "openrouter", *, dry_run: bool = False) -> int:
    """按数据库里现有的数据重算校验和。

    只用于修历史账（例如旧版写入后校验和没落库）。它会信任库里已有数据，
    所以是**显式运维操作**，不在每次抓取时自动跑；发现数据可疑应先查来源。
    """
    days = sorted({str(r.get("date"))[:10] for r in
                   fetch_all(f"{TABLE}?select=date&order=date.asc") if r.get("date")})
    if not days:
        print("库里没有数据，无需修复")
        return 0
    changed = 0
    for day in days:
        rows = fetch_all(f"{TABLE}?select=*&date=eq.{urllib.parse.quote(day)}"
                         f"&order=model_permaslug.asc,variant.asc")
        sha = canon_hash(rows)
        old = get_checksum(source, day)
        if old == sha:
            print(f"  {day} {len(rows):4d} 行  一致")
            continue
        state = "新建" if not old else "修复"
        print(f"  {day} {len(rows):4d} 行  {state}：{old[:12] or '空'}… → {sha[:12]}…")
        if not dry_run:
            save_checksum(source, day, rows, sha)
        changed += 1
    print(f"共 {len(days)} 天，{'待' if dry_run else '已'}处理 {changed} 天")
    return 0


def purge_all() -> int:
    """清空云端日榜数据和 openrouter 校验和；不可恢复，必须显式确认。"""
    st, _ = sb(f"{TABLE}?date=gte.1900-01-01", "DELETE", None,
               {"Prefer": "return=minimal"})
    print(f"删除 {TABLE} 全部行：HTTP {st}")
    st2, _ = sb(f"{CHECKSUMS_TABLE}?source=eq.openrouter", "DELETE", None,
                {"Prefer": "return=minimal"})
    print(f"删除 ingest_checksums 的 openrouter 记录：HTTP {st2}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--repair-checksums", action="store_true",
                    help="按库中现有数据重算并写回校验和（运维用）")
    ap.add_argument("--purge", action="store_true",
                    help="清空云端日榜全部数据和 openrouter 校验和（不可恢复）")
    ap.add_argument("--yes", action="store_true", help="与 --purge 连用，确认删除")
    args = ap.parse_args()

    if args.purge:
        if not args.yes:
            raise SystemExit("--purge 需要同时加 --yes 确认")
        if not SB_URL or not SB_KEY:
            raise SystemExit("缺少 SUPABASE_URL / SUPABASE_SERVICE_KEY")
        return purge_all()

    if args.repair_checksums:
        if not SB_URL or not SB_KEY:
            raise SystemExit("缺少 SUPABASE_URL / SUPABASE_SERVICE_KEY")
        return repair_checksums(dry_run=args.dry_run)

    now = datetime.now(timezone.utc)
    payload = fetch()
    rows = payload.get("data") or []
    day = capture_target(now)
    # view=day 是一整段滚动 24 小时，不按 payload 里的 date 切；整批落到目标日
    day_rows = [to_row(r, day) for r in rows]
    if len(day_rows) < MIN_DAY_ROWS:
        raise SystemExit(f"接口只回了 {len(day_rows)} 行，少于 {MIN_DAY_ROWS}，本次不写")
    validate_day(day, day_rows)

    total = sum(r["total_prompt_tokens"] + r["total_completion_tokens"] for r in day_rows)
    asof = max((str(r.get("date") or "") for r in rows), default="")
    print(f"目标日 {day}（view=day 24h，API as-of {asof or '?'}，"
          f"采集于 {now:%Y-%m-%d %H:%M} UTC）：{len(day_rows)} 个模型，{total:,} tokens")
    print("Top5：" + "，".join(
        f"{r['model_permaslug']}={r['rankingmetricvalue']:,}"
        for r in sorted(day_rows, key=lambda x: -x["rankingmetricvalue"])[:5]))

    if args.dry_run:
        print("dry-run，不写库")
        return 0
    if not in_capture_window(now):
        print(f"当前 {now:%H:%M} UTC 不在 00:00-00:59 采集窗口，跳过写入"
              f"（01:xx 之后 24h 窗口会带进当天用量）")
        return 0
    if not SB_URL or not SB_KEY:
        raise SystemExit("缺少 SUPABASE_URL / SUPABASE_SERVICE_KEY")

    _, old_rows = sb(f"{TABLE}?select=date&date=lt.{DAILY_EPOCH}&limit=1")
    if old_rows:
        raise SystemExit(
            f"库里还有 {DAILY_EPOCH} 之前的旧口径数据（view=week 的滚动周总量）；"
            f"请先运行 --purge --yes，否则新日数据会和旧的混在一起")

    # 校验和必须按**库里回读的行**算，不能按接口原始行算：
    # Supabase 的 numeric 会把 change 从 47220585.06153846 存成 47220585.0615385，
    # 按接口行算出来的 sha 与本机回读永远对不上（12-01 就是这么卡的）。
    q = (f"{TABLE}?select=*&date=eq.{urllib.parse.quote(day)}"
         f"&order=model_permaslug.asc,variant.asc")
    db_rows = fetch_all(q)
    old = get_checksum("openrouter", day)
    db_sha = canon_hash(db_rows)
    same = same_day_rows(day_rows, db_rows)

    if same and old and old == db_sha:
        # 同一版本不重复写库：小时任务里大多数轮次都会走到这里
        print(f"云端已是同一版本（{old[:12]}…），跳过写入")
    else:
        if same:
            print("数据未变，只校正校验和")
        else:
            st, _ = sb(f"{TABLE}?on_conflict=date,model_permaslug,variant", "POST", day_rows,
                       {"Prefer": "resolution=merge-duplicates,return=minimal"})
            print(f"写入 Supabase：HTTP {st}（{len(day_rows)} 行 upsert）")
            db_rows = fetch_all(q)          # 回读，按库里的最终表示算哈希
            db_sha = canon_hash(db_rows)
            if len(db_rows) != len(day_rows):
                raise SystemExit(f"回读 {len(db_rows)} 行 ≠ 写入 {len(day_rows)} 行")
        save_checksum("openrouter", day, db_rows, db_sha)

    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=RETENTION_DAYS)).isoformat()
    st2, _ = sb(f"{TABLE}?date=lt.{cutoff}", "DELETE", None, {"Prefer": "return=minimal"})
    print(f"清理 {cutoff} 之前的数据：HTTP {st2}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
