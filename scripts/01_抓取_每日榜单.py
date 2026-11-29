#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取 OpenRouter 模型日榜，按天落盘，只保留最近 30 天。

数据源（网页 https://openrouter.ai/rankings 背后的接口）：
    https://openrouter.ai/api/frontend/v1/public/stats/rankings/models

接口的时间语义（2026-11-29 实测确认）：
  * 返回体里 95% 以上的行属于**同一个日期**，那个日期就是"最近一个已完成的自然日"；
  * 其余日期只有零星几行（补录/新模型的历史），不是日榜；
  * 接口不接受 date/start/end 之类的参数，历史日期的完整数据**只在当天可得**，
    所以漏跑一天就是永久缺口，必须靠定时任务稳定执行。

写盘规则（不会再覆盖已成型的历史数据）：
  1. 主日期行数太少（疑似接口没发布完整日）→ 整体放弃，不写；
  2. 主日期 ≥ 今天(UTC) → 这一天还没过完，放弃；
  3. 目标文件已存在且结构/合计校验通过 → 跳过，不覆盖；
  4. 目标文件存在但校验不通过（旧结构、残缺）→ 允许重写。

用法：
    python 01_抓取_每日榜单.py --repo-dir .
    python 01_抓取_每日榜单.py --repo-dir . --dry-run
    python 01_抓取_每日榜单.py --repo-dir . --force      # 无视写入门禁（人工修数用）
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
MODELS_PATH = "stats/rankings/models"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

WINDOW_DAYS = 30
# 一个"完整日"至少这么多行；再少就是接口没发布完整数据。
# 注意：模型数量本身是浮动的（每天都有新模型上/下榜），这里只是兜底下限，
# 不做"必须等于 N 行"这种机械判断。
MIN_DAY_ROWS = 50
# 主日期行数要比第二名多这么多倍，才算"当天是完整日"
DOMINANCE_RATIO = 10

PAYLOAD_KEYS = {"date", "captured_at", "source", "window_days", "summary", "models"}
NUM_FIELDS = (
    "total_prompt_tokens", "total_completion_tokens", "count",
    "total_native_tokens_reasoning", "total_native_tokens_cached",
)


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


def date_distribution(rows: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        day = str(row.get("date", ""))[:10]
        if day:
            counts[day] = counts.get(day, 0) + 1
    return counts


class NotReady(Exception):
    """接口还没发布完整日 —— 属于正常等待，不是故障。"""


def pick_snapshot_date(counts: dict[str, int]) -> tuple[str, int]:
    """挑出"完整日"：行数最多、且比第二名高一个量级。

    返回 (日期, 行数)。判定不通过时抛 NotReady —— 宁可这一天不写，
    也不要拿残缺数据污染历史。
    """
    if not counts:
        raise NotReady("models 接口没有返回任何日期")
    ranked = sorted(counts.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)
    day, n = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else 0
    if n < MIN_DAY_ROWS:
        raise NotReady(
            f"最大日 {day} 只有 {n} 行，低于下限 {MIN_DAY_ROWS}，"
            "接口很可能还没发布完整日"
        )
    if runner_up and n < runner_up * DOMINANCE_RATIO:
        raise NotReady(
            f"日期分布不满足'单日主导'（主 {day}={n}，次 {ranked[1][0]}={runner_up}），"
            "无法确认哪一天是完整日"
        )
    return day, n


def looks_valid(payload: dict) -> tuple[bool, str]:
    """检查一份已落盘的快照是否结构完整、数值自洽。"""
    if set(payload) != PAYLOAD_KEYS:
        return False, f"字段集合不符（实际 {sorted(payload)}）"
    day = payload.get("date")
    rows = payload.get("models")
    if not isinstance(rows, list) or not rows:
        return False, "models 为空"
    if len(rows) < MIN_DAY_ROWS:
        return False, f"models 只有 {len(rows)} 行"
    seen = set()
    for r in rows:
        slug, variant = r.get("model_permaslug"), r.get("variant")
        if not slug or not variant:
            return False, "存在缺少 model_permaslug/variant 的行"
        if str(r.get("date", ""))[:10] != day:
            return False, "混入了非快照日的行"
        key = (slug, variant)
        if key in seen:
            return False, f"主键重复：{key}"
        seen.add(key)
        for f in NUM_FIELDS:
            v = r.get(f)
            if not isinstance(v, int) or v < 0:
                return False, f"{slug} 的 {f} 非法：{v!r}"
    s = payload.get("summary") or {}
    tot = sum(int(r.get("total_prompt_tokens") or 0) +
              int(r.get("total_completion_tokens") or 0) for r in rows)
    if not tot:
        return False, "合计为 0"
    if s.get("total_tokens") != tot:
        return False, f"summary.total_tokens={s.get('total_tokens')} 与明细合计 {tot} 不符"
    if s.get("models") != len(rows):
        return False, "summary.models 与行数不符"
    return True, "ok"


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


def write_index(repo: Path, daily_dir: Path, window: int, updated_at: str) -> None:
    dates = sorted(p.stem for p in daily_dir.glob("*.json"))
    index = {
        "updated_at": updated_at,
        "window_days": window,
        "latest": dates[-1] if dates else None,
        "count": len(dates),
        "dates": dates,
    }
    (repo / "data" / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo-dir", default=".", help="仓库根目录")
    ap.add_argument("--window", type=int, default=WINDOW_DAYS, help="保留天数（默认 30）")
    ap.add_argument("--dry-run", action="store_true", help="只抓取并打印摘要，不写文件")
    ap.add_argument("--force", action="store_true", help="无视写入门禁，强制覆盖")
    ap.add_argument("--allow-empty", action="store_true",
                    help="接口还没发布完整日时正常退出（定时任务用，避免误报红）")
    args = ap.parse_args()

    repo = Path(args.repo_dir).resolve()
    daily_dir = repo / "data" / "daily"
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")

    print(f"抓取 models 日榜 @ {now:%Y-%m-%dT%H:%M:%SZ}")
    raw = fetch(MODELS_PATH)
    all_rows = raw.get("data") or []

    counts = date_distribution(all_rows)
    print("接口日期分布：" + "，".join(f"{d}={n}" for d, n in
                                     sorted(counts.items(), key=lambda kv: -kv[1])[:6]))
    try:
        snapshot_date, n = pick_snapshot_date(counts)
    except NotReady as exc:
        msg = f"跳过本次快照：{exc}"
        if args.allow_empty:
            print(msg + "（等下一次定时任务）")
            return 0
        raise SystemExit(msg) from exc

    if not args.force and snapshot_date >= today:
        raise SystemExit(
            f"快照日 {snapshot_date} 不早于今天 {today}(UTC)，这一天还没走完，"
            "写进去就是残缺数据，本次不写（要强写加 --force）"
        )

    models_rows = [r for r in all_rows if str(r.get("date", ""))[:10] == snapshot_date]
    payload = {
        "date": snapshot_date,
        "captured_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": {
            "page": "https://openrouter.ai/rankings",
            "api": BASE + MODELS_PATH,
        },
        "window_days": args.window,
        "summary": summarise(models_rows),
        "models": models_rows,
    }

    ok, why = looks_valid(payload)
    if not ok:
        raise SystemExit(f"抓到的数据没有通过自检（{why}），本次不写")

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

    if target.exists() and not args.force:
        try:
            old = json.loads(target.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"已有文件解析失败（{exc}），重写")
        else:
            ok_old, why_old = looks_valid(old)
            if ok_old:
                print(f"data/daily/{snapshot_date}.json 已存在且校验通过，保持原样（不覆盖）")
                write_index(repo, daily_dir, args.window,
                            old.get("captured_at") or payload["captured_at"])
                return 0
            print(f"已有文件校验不通过（{why_old}），用本次抓取重写")

    target.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8", newline="\n",
    )
    print(f"写入 data/daily/{snapshot_date}.json ({target.stat().st_size:,} B)")

    removed = prune(daily_dir, args.window)
    if removed:
        print("滚出窗口，删除：" + ", ".join(removed))

    write_index(repo, daily_dir, args.window, payload["captured_at"])
    (repo / "data" / "latest.json").write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8", newline="\n",
    )
    dates = sorted(p.stem for p in daily_dir.glob("*.json"))
    print(f"窗口内 {len(dates)} 天：{dates[0]} → {dates[-1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
