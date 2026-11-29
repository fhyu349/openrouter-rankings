#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校验 data/daily/ 下的每日快照，给 Actions 当门禁。

设计原则（重要）：
  * 模型名单是浮动的，每天都会有新模型上榜、老模型掉榜，所以
    **不做"必须 676 行"这类机械判断**；
  * 完整性看的是"这一天有没有被完整发布"：行数不能比相邻日塌一大截、
    字段/主键/合计必须自洽；
  * 名单增减只统计、只报告，不判失败。

退出码：0 = 全部通过（可能有告警）；1 = 存在硬错误。

用法：
    python 02_校验_数据完整性.py --repo-dir .
    python 02_校验_数据完整性.py --repo-dir . --date 2026-11-28
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

PAYLOAD_KEYS = {"date", "captured_at", "source", "window_days", "summary", "models"}
NUM_FIELDS = (
    "total_prompt_tokens", "total_completion_tokens", "count",
    "total_native_tokens_reasoning", "total_native_tokens_cached",
)
MIN_DAY_ROWS = 50
# 相邻日中位数的一成以下 → 视为残缺（名单再怎么变也不会掉到这个量级）
COLLAPSE_RATIO = 0.5
# 一天内名单变动超过这个比例就告警（正常波动远低于此）
CHURN_WARN = 0.40


def check_one(path: Path) -> tuple[list[str], list[str], dict]:
    """校验单个文件。返回 (硬错误, 告警, 统计信息)。"""
    errors: list[str] = []
    warns: list[str] = []
    stat: dict = {"file": path.name}

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return [f"JSON 解析失败：{exc}"], warns, stat

    if set(payload) != PAYLOAD_KEYS:
        errors.append(f"字段集合不符：多出 {sorted(set(payload) - PAYLOAD_KEYS)}，"
                      f"缺少 {sorted(PAYLOAD_KEYS - set(payload))}")
        return errors, warns, stat

    day = payload.get("date")
    stat["date"] = day
    if day != path.stem:
        errors.append(f"date={day} 与文件名 {path.stem} 不一致")

    rows = payload.get("models")
    if not isinstance(rows, list) or not rows:
        return errors + ["models 为空"], warns, stat
    stat["rows"] = len(rows)

    if len(rows) < MIN_DAY_ROWS:
        errors.append(f"只有 {len(rows)} 行，低于完整日下限 {MIN_DAY_ROWS}")

    seen: set[tuple] = set()
    bad_rows = 0
    for r in rows:
        slug, variant = r.get("model_permaslug"), r.get("variant")
        if not slug or not variant:
            bad_rows += 1
            continue
        if str(r.get("date", ""))[:10] != day:
            bad_rows += 1
            continue
        key = (slug, variant)
        if key in seen:
            bad_rows += 1
            continue
        seen.add(key)
        for f in NUM_FIELDS:
            v = r.get(f)
            if not isinstance(v, int) or v < 0:
                bad_rows += 1
                break
    if bad_rows:
        errors.append(f"{bad_rows} 行字段非法/主键重复/日期串日")
    stat["unique_keys"] = len(seen)

    tot = sum(int(r.get("total_prompt_tokens") or 0) +
              int(r.get("total_completion_tokens") or 0) for r in rows)
    stat["total_tokens"] = tot
    s = payload.get("summary") or {}
    if not tot:
        errors.append("合计 tokens 为 0")
    if s.get("total_tokens") != tot:
        errors.append(f"summary.total_tokens={s.get('total_tokens')} ≠ 明细合计 {tot}")
    if s.get("models") != len(rows):
        errors.append(f"summary.models={s.get('models')} ≠ 行数 {len(rows)}")

    stat["roster"] = {(r.get("model_permaslug"), r.get("variant")) for r in rows
                      if r.get("model_permaslug") and r.get("variant")}
    return errors, warns, stat


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo-dir", default=".", help="仓库根目录")
    ap.add_argument("--date", help="只校验指定的某一天（YYYY-MM-DD）")
    args = ap.parse_args()

    daily_dir = Path(args.repo_dir).resolve() / "data" / "daily"
    files = sorted(daily_dir.glob("*.json"))
    if args.date:
        files = [p for p in files if p.stem == args.date]
    if not files:
        print("没有可校验的文件", file=sys.stderr)
        return 1

    stats: list[dict] = []
    hard = 0
    print(f"校验 {len(files)} 个日快照\n")
    print(f"{'日期':<12}{'行数':>7}{'tokens':>20}  状态")
    print("-" * 72)

    for p in files:
        errors, warns, stat = check_one(p)
        stats.append(stat | {"errors": errors, "warns": warns})
        status = "OK" if not errors and not warns else (
            "错误" if errors else "告警")
        if errors:
            hard += 1
        print(f"{p.stem:<12}{stat.get('rows', 0):>7}{stat.get('total_tokens', 0):>20,}  {status}")
        for e in errors:
            print(f"    ✗ {e}")
        for w in warns:
            print(f"    ! {w}")

    # ---- 跨日检查 ----
    good = [s for s in stats if not s["errors"] and s.get("date")]
    dates = sorted(s["date"] for s in good)

    print("\n跨日连续性")
    if len(dates) >= 2:
        from datetime import date as _date, timedelta
        ds = [_date.fromisoformat(d) for d in dates]
        gaps = []
        for a, b in zip(ds, ds[1:]):
            if (b - a).days > 1:
                cursor = a + timedelta(days=1)
                while cursor < b:
                    gaps.append(cursor.isoformat())
                    cursor += timedelta(days=1)
        if gaps:
            print(f"    ! 缺 {len(gaps)} 天：{', '.join(gaps)}"
                  "（接口只留最近一个完整日，漏跑即永久缺失，无法补抓）")
        else:
            print(f"    OK  {dates[0]} → {dates[-1]} 连续 {len(dates)} 天")
    else:
        print("    只有 1 天，暂无可比区间")

    # ---- 完整性：不要机械比对 676，只看有没有"塌方" ----
    print("\n完整性（相对相邻日）")
    collapsed = 0
    for i, s in enumerate(good):
        if "rows" not in s:
            continue
        neighbours = [g["rows"] for j, g in enumerate(good)
                      if j != i and "rows" in g]
        if len(neighbours) < 2:
            continue
        med = statistics.median(neighbours)
        if s["rows"] < med * COLLAPSE_RATIO:
            print(f"    ✗ {s['date']}：{s['rows']} 行，相邻日中位数 {med:.0f}"
                  f"（低于 {COLLAPSE_RATIO:.0%}），疑似残缺")
            collapsed += 1
    if not collapsed:
        print("    OK  各日行数没有异常塌方")

    # ---- 名单变动：只报告 ----
    print("\n名单变动（正常现象，仅记录）")
    if len(good) >= 2:
        for prev, cur in zip(good, good[1:]):
            if "roster" not in prev or "roster" not in cur:
                continue
            added = cur["roster"] - prev["roster"]
            dropped = prev["roster"] - cur["roster"]
            n_prev = len(prev["roster"]) or 1
            ratio = (len(added) + len(dropped)) / n_prev
            flag = "  ! 变动异常大" if ratio > CHURN_WARN else ""
            print(f"    {prev['date']} → {cur['date']}："
                  f"新增 {len(added)}，掉榜 {len(dropped)}，"
                  f"名单 {len(prev['roster'])}→{len(cur['roster'])}"
                  f"（变动 {ratio:.1%}）{flag}")
    else:
        print("    至少需要 2 天数据")

    print()
    if hard:
        print(f"结论：{hard} 个文件存在硬错误", file=sys.stderr)
        return 1
    print("结论：全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
