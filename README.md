# OpenRouter 模型日榜每日快照

每天 UTC 00:20 和 12:20 由 GitHub Actions 抓两次
[OpenRouter Rankings](https://openrouter.ai/rankings) 的模型榜单，
按天落盘成 JSON，滚动保留最近 **30 天**。跟你的电脑开不开机无关。

## 为什么要自己抓

网页背后是这个接口：

```
https://openrouter.ai/api/frontend/v1/public/stats/rankings/models
```

它一次只给**最近一个已完成自然日**的全量模型行，更早的日期只剩零星几行；
而且不接受 `date`、`start`、`end` 之类参数，历史完整数据**过期就没了**。
想拿时间序列，只能每天自己抓一次。

同名的 `apps`（应用榜，内含 day/week/month 三档）、`tools`、`images`
（后两个是 13 周的周粒度序列）不是日数据，本仓库不采集。

## 目录

```
data/index.json              窗口内有哪些日期，latest 指向最新一天
data/latest.json             最新一天的完整快照（省一次请求）
data/daily/YYYY-MM-DD.json   按天归档，超过 30 天自动删除
scripts/01_抓取_每日榜单.py    抓取 + 写入门禁，本地也能跑
scripts/02_校验_数据完整性.py  完整性校验，CI 里当门禁
.github/workflows/daily.yml   定时任务定义
```

## 单日文件结构

```jsonc
{
  "date": "2026-11-28",              // 数据所属日（接口自己的日期桶）
  "captured_at": "2026-11-29T13:01:16Z",
  "source": { "page": "...", "api": "..." },
  "window_days": 30,
  "summary": {
    "models": 676,
    "total_prompt_tokens": 0,
    "total_completion_tokens": 0,
    "total_tokens": 0,
    "total_requests": 0,
    "top10": [{ "model": "...", "variant": "standard", "tokens": 0 }]
  },
  "models": [ /* 原始行，字段见下 */ ]
}
```

`models[]` 每行的关键字段：

| 字段 | 含义 |
| --- | --- |
| `model_permaslug` / `variant` | 模型标识 / 计费档（standard、free、batch…），**联合主键** |
| `total_prompt_tokens` | 输入 token |
| `total_completion_tokens` | 输出 token |
| `total_native_tokens_reasoning` | 推理 token |
| `total_native_tokens_cached` | 命中缓存的 token |
| `count` | 当日请求数 |
| `total_tool_calls` / `requests_with_tool_call_errors` | 工具调用 |
| `num_media_*` / `image_output_requests` / `num_video_prompt` / `video_output_seconds` | 多模态用量 |
| `total_byok_*_tokens` | 自带 Key（BYOK）用量 |
| `rankingMetricValue` | 榜单排序值（≈ 输入+输出 token） |

注意：模型名单是浮动的，每天都有新模型上榜、老模型掉榜，
**行数不是固定的 676**，不要按固定行数做校验。

## 本地运行

```bash
python scripts/01_抓取_每日榜单.py --repo-dir .
python scripts/01_抓取_每日榜单.py --repo-dir . --dry-run       # 只看摘要不写盘
python scripts/02_校验_数据完整性.py --repo-dir .               # 校验全部
python scripts/02_校验_数据完整性.py --repo-dir . --date 2026-11-28
```

零依赖，只用标准库。Windows 下中文输出已强制 UTF-8。

## 写入规则（历史数据不会被覆盖）

1. 接口没发布完整日（最大日期行数 < 50，或不是"单日主导"）→ 本次不写；
2. 快照日 ≥ 今天(UTC) → 这一天还没走完，本次不写；
3. **目标文件已存在且校验通过 → 跳过，保持原样**；
4. 目标文件存在但校验不通过（旧结构、残缺）→ 允许重写。

CI 里用 `--allow-empty`：第 1 条属于正常等待，不算故障，不会让任务变红。

## 校验都查什么

- 字段集合、`date` 与文件名一致、`models` 非空
- `model_permaslug`+`variant` 联合主键不重复、数值字段非负
- `summary` 与明细逐项对账（合计 tokens、模型数）
- 跨日连续性（缺天会告警；缺了就补不回来）
- 相对相邻日的行数塌方（低于中位数 50% 判残缺）
- 名单变动只统计不判错

## 窗口规则

第 31 天写入后，删除第 1 天的文件，窗口始终是最近 30 天。
被删掉的历史仍留在 git 提交记录里（`git log -- data/daily/2026-10-01.json` 可找回）。

## 读取方式

```
# 境外 / 有代理
https://raw.githubusercontent.com/fhyu349/openrouter-rankings/main/data/latest.json
https://raw.githubusercontent.com/fhyu349/openrouter-rankings/main/data/index.json

# 国内直连（实测 2026-11-29：raw 与 jsDelivr 都会被 reset，gh-proxy 可用）
https://gh-proxy.com/https://raw.githubusercontent.com/fhyu349/openrouter-rankings/main/data/latest.json
https://gh-proxy.com/https://raw.githubusercontent.com/fhyu349/openrouter-rankings/main/data/index.json
```

`data/daily/YYYY-MM-DD.json` 同理，把 `latest.json` 换成对应路径即可。
