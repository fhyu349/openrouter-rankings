#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取 OpenRouter 公开榜单接口，按天落盘，只保留最近 30 天。

数据源（网页 https://openrouter.ai/rankings 背后的接口）：
    https://openrouter.ai/api/frontend/v1/public/stats/rankings/models
    https://openrouter.ai/api/frontend/v1/public/stats/rankings/apps
    https://openrouter.ai/api/frontend/v1/public/stats/rankings/tools
    https://openrouter.ai/api/frontend/v1/public/stats/rankings/images

接口只暴露"最近一个完整日"的全量模型数据（其余日期只有零星行），
所以时间序列必须靠每天跑一次自己累积。

用法：
    python 01_抓取_每日榜单.py --repo-dir .
    python 01_抓取_每日榜单.py --repo-dir . --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# Windows 控制台默认 GBK，中文提示会乱码；统一按 UTF-8 输出。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

BASE = "https://openrouter.ai/api/frontend/v1/public/"
ENDPOINTS = {
    "models": "stats/rankings/models",
    "apps": "stats/rankings/apps",
    "tools": "stats/rankings/tools",
    "images": "stats/rankings/images",
}
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
WINDOW_DAYS = 30


def fetch(path: str, retries: int = 5, timeout: int = 60) -> dict:
    url = BASE + path
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            return json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - 网络异常种类多，统一重试
            last_err = exc
            wait = 2**attempt
            print(f"  ! {path} 第 {attempt + 1} 次失败：{exc}，{wait}s 后重试", file=sys.stderr)
            time.sleep(wait)
    raise SystemExit(f"抓取失败：{url}\n{last_err}")


def pick_snapshot_date(models_payload: dict) -> str:
    """取行数最多的那个日期 —— 即接口给出的最近一个完整日。"""
    counts: dict[str, int] = {}
    for row in models_payload.get("data") or []:
        day = str(row.get("date", ""))[:10]
        if day:
            counts[day] = counts.get(day, 0) + 1
    if not counts:
        raise SystemExit("models 接口没有返回任何日期，放弃本次快照")
    return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]


def summarise(models_rows: list[dict]) -> dict:
    tot_prompt = sum(int(r.get("total_prompt_tokens") or 0) for r in models_rows)
    tot_completion = sum(int(r.get("total_completion_tokens") or 0) for r in models_rows)
    tot_requests = sum(int(r.get("count") or 0) for r in models_rows)
    top = sorted(
        models_rows, key=lambda r: int(r.get("rankingMetricValue") or 0), reverse=True
    )[:10]
    return {
        "models": len(models_rows),
        "total_prompt_tokens": tot_prompt,
        "total_completion_tokens": tot_completion,
        "total_tokens": tot_prompt + tot_completion,
        "total_requests": tot_requests,
        "top10": [
            {
                "model": r.get("model_permaslug"),
                "variant": r.get("variant"),
                "tokens": int(r.get("rankingMetricValue") or 0),
            }
            for r in top
        ],
    }


def prune(daily_dir: Path, keep: int = WINDOW_DAYS) -> list[str]:
    files = sorted(daily_dir.glob("*.json"))
    removed = []
    for old in files[:-keep] if len(files) > keep else []:
        old.unlink()
        removed.append(old.stem)
    return removed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo-dir", default=".", help="仓库根目录")
    ap.add_argument("--window", type=int, default=WINDOW_DAYS, help="保留天数（默认 30）")
    ap.add_argument("--dry-run", action="store_true", help="只抓取并打印摘要，不写文件")
    args = ap.parse_args()

    repo = Path(args.repo_dir).resolve()
    daily_dir = repo / "data" / "daily"

    print(f"抓取 4 个接口 @ {datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}")
    raw = {name: fetch(path) for name, path in ENDPOINTS.items()}

    snapshot_date = pick_snapshot_date(raw["models"])
    # 接口会混进前几天掉榜的零星行，只保留快照日当天的数据
    models_rows = [
        r for r in (raw["models"].get("data") or [])
        if str(r.get("date", ""))[:10] == snapshot_date
    ]

    payload = {
        "date": snapshot_date,
        "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": {
            "page": "https://openrouter.ai/rankings",
            "api": BASE,
        },
        "window_days": args.window,
        "summary": summarise(models_rows),
        "models": models_rows,
        "apps": raw["apps"].get("data"),
        "tools": raw["tools"].get("data"),
        "images": raw["images"].get("data"),
    }

    s = payload["summary"]
    print(
        f"快照日期 {snapshot_date}：{s['models']} 个模型，"
        f"{s['total_tokens']:,} tokens，{s['total_requests']:,} 次请求"
    )
    print("Top5：" + "，".join(f"{t['model']}={t['tokens']:,}" for t in s["top10"][:5]))

    if args.dry_run:
        print("dry-run，不写文件")
        return 0

    daily_dir.mkdir(parents=True, exist_ok=True)
    target = daily_dir / f"{snapshot_date}.json"
    existed = target.exists()
    target.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8", newline="\n",
    )
    print(f"{'覆盖' if existed else '写入'} data/daily/{snapshot_date}.json "
          f"({target.stat().st_size:,} B)")

    removed = prune(daily_dir, args.window)
    if removed:
        print("滚出窗口，删除：" + ", ".join(removed))

    dates = sorted(p.stem for p in daily_dir.glob("*.json"))
    index = {
        "updated_at": payload["captured_at"],
        "window_days": args.window,
        "latest": dates[-1],
        "count": len(dates),
        "dates": dates,
    }
    (repo / "data" / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
    )
    (repo / "data" / "latest.json").write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8", newline="\n",
    )
    print(f"窗口内 {len(dates)} 天：{dates[0]} → {dates[-1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
