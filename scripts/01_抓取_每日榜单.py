#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取 OpenRouter 模型日榜，直接写入 Supabase（仓库只存代码，不存数据）。

为什么写数据库而不是提交文件：每 12 小时一个 500KB 的 JSON commit 进 git，
历史 blob 会无限膨胀；写进 Supabase 只保留最近 15 天，空间可控。

环境变量（GitHub Actions 里由 Secrets 注入）：
    SUPABASE_URL           https://<project>.supabase.co
    SUPABASE_SERVICE_KEY   service_role 密钥（写入用，绕过 RLS）

用法：
    python scripts/01_抓取_每日榜单.py                 # 抓取并写库
    python scripts/01_抓取_每日榜单.py --dry-run       # 只抓不写
"""

from __future__ import annotations

import argparse
import json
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

API = "https://openrouter.ai/api/frontend/v1/public/stats/rankings/models"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

TABLE = "openrouter_models_daily"
RETENTION_DAYS = 15
CHANGE_DP = 9   # change 浮点统一保留的小数位（见 _canon_change）
MIN_DAY_ROWS = 50
DOMINANCE_RATIO = 10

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


def fetch(retries: int = 5, timeout: int = 60) -> dict:
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(API, headers={"User-Agent": UA,
                                                       "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last = exc
            wait = 2 ** attempt
            print(f"  ! 第 {attempt + 1} 次失败：{exc}，{wait}s 后重试", file=sys.stderr)
            time.sleep(wait)
    raise SystemExit(f"抓取失败：{last}")


def pick_day(rows: list[dict]) -> tuple[str, int]:
    counts: dict[str, int] = {}
    for r in rows:
        d = str(r.get("date", ""))[:10]
        if d:
            counts[d] = counts.get(d, 0) + 1
    if not counts:
        raise SystemExit("接口没有返回任何日期")
    ranked = sorted(counts.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)
    day, n = ranked[0]
    runner = ranked[1][1] if len(ranked) > 1 else 0
    if n < MIN_DAY_ROWS or (runner and n < runner * DOMINANCE_RATIO):
        raise SystemExit(f"没有可确认的完整日（主 {day}={n}，次={runner}），本次不写")
    return day, n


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


def sb(path: str, method: str = "GET", payload=None, extra_headers: dict | None = None):
    url = f"{SB_URL}/rest/v1/{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {
        "apikey": SB_KEY,
        "Authorization": f"Bearer {SB_KEY}",
        "Content-Type": "application/json",
    }
    headers.update(extra_headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode()
            return resp.status, (json.loads(body) if body.strip() else None)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")
        raise RuntimeError(f"Supabase {exc.code}：{detail[:600]}") from exc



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


def save_checksum(source: str, batch: str, rows: list) -> None:
    """把这一批的校验和记到云端，供本机接续时核对是否被篡改。

    批次键统一截到秒（去掉 Z / +00:00），否则数据库返回的时区写法对不上，
    本机查不到校验和就会静默跳过比对。
    """
    batch = str(batch)[:19]
    try:
        sb("ingest_checksums?on_conflict=source,batch", "POST",
           [{"source": source, "batch": batch, "rows": len(rows),
             "sha256": canon_hash(rows)}],
           {"Prefer": "resolution=merge-duplicates,return=minimal"})
        print(f"  校验和已记：{source}/{batch}（{len(rows)} 行）")
    except Exception as exc:  # noqa: BLE001
        print(f"  ! 记校验和失败：{exc}", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    payload = fetch()
    rows = payload.get("data") or []
    day, n = pick_day(rows)
    day_rows = [to_row(r, day) for r in rows if str(r.get("date", ""))[:10] == day]

    total = sum(r["total_prompt_tokens"] + r["total_completion_tokens"] for r in day_rows)
    print(f"快照日 {day}：{len(day_rows)} 个模型，{total:,} tokens")
    print("Top5：" + "，".join(
        f"{r['model_permaslug']}={r['rankingmetricvalue']:,}"
        for r in sorted(day_rows, key=lambda x: -x["rankingmetricvalue"])[:5]))

    if args.dry_run:
        print("dry-run，不写库")
        return 0
    if not SB_URL or not SB_KEY:
        raise SystemExit("缺少 SUPABASE_URL / SUPABASE_SERVICE_KEY")

    st, _ = sb(f"{TABLE}?on_conflict=date,model_permaslug,variant", "POST", day_rows,
               {"Prefer": "resolution=merge-duplicates,return=minimal"})
    print(f"写入 Supabase：HTTP {st}（{len(day_rows)} 行 upsert）")
    save_checksum("openrouter", day, day_rows)

    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=RETENTION_DAYS)).isoformat()
    st2, _ = sb(f"{TABLE}?date=lt.{cutoff}", "DELETE", None, {"Prefer": "return=minimal"})
    print(f"清理 {cutoff} 之前的数据：HTTP {st2}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
