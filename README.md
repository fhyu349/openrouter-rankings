# OpenRouter 榜单每日快照

每天 UTC 00:20 由 GitHub Actions 抓一次 [OpenRouter Rankings](https://openrouter.ai/rankings)
的公开数据，按天落盘成 JSON，滚动保留最近 **30 天**。

## 为什么要自己抓

网页背后是这几个接口：

```
https://openrouter.ai/api/frontend/v1/public/stats/rankings/models
https://openrouter.ai/api/frontend/v1/public/stats/rankings/apps
https://openrouter.ai/api/frontend/v1/public/stats/rankings/tools
https://openrouter.ai/api/frontend/v1/public/stats/rankings/images
```

`models` 接口一次只给**最近一个完整日**的全量模型行（676 个模型），
更早的日期只剩零星几行。想拿时间序列，只能每天自己抓一次。

## 目录

```
data/index.json            窗口内有哪些日期，latest 指向最新一天
data/latest.json           最新一天的完整快照（省一次请求）
data/daily/YYYY-MM-DD.json 按天归档，超过 30 天自动删除
scripts/01_抓取_每日榜单.py  抓取脚本，本地也能跑
.github/workflows/daily.yml 定时任务定义
```

## 单日文件结构

```jsonc
{
  "date": "2026-11-28",              // 数据所属日（UTC 切分）
  "captured_at": "2026-11-29T00:21:03Z",
  "window_days": 30,
  "summary": {
    "models": 676,
    "total_prompt_tokens": 0,
    "total_completion_tokens": 0,
    "total_tokens": 0,
    "total_requests": 0,
    "top10": [{ "model": "...", "variant": "standard", "tokens": 0 }]
  },
  "models": [ /* 原始行，字段见下 */ ],
  "apps":  { "day": [...], "week": [...], "month": [...] },  // 应用榜：tokens + 请求数 + 排名
  "tools": [ /* 分类维度的周序列，x = 周起始日 */ ],
  "images": [ /* 图像模型榜 */ ]
}
```

`models[]` 每行的关键字段：

| 字段 | 含义 |
| --- | --- |
| `model_permaslug` / `variant` | 模型标识 / 计费档（standard、free、batch…） |
| `total_prompt_tokens` | 输入 token |
| `total_completion_tokens` | 输出 token |
| `total_native_tokens_reasoning` | 推理 token |
| `total_native_tokens_cached` | 命中缓存的 token |
| `count` | 当日请求数 |
| `total_tool_calls` / `requests_with_tool_call_errors` | 工具调用 |
| `num_media_*` / `image_output_requests` / `num_video_prompt` / `video_output_seconds` | 多模态用量 |
| `total_byok_*_tokens` | 自带 Key（BYOK）用量 |
| `rankingMetricValue` | 榜单排序值（≈ 输入+输出 token） |

## 本地运行

```bash
python scripts/01_抓取_每日榜单.py --repo-dir .
python scripts/01_抓取_每日榜单.py --repo-dir . --dry-run   # 只看摘要不写盘
```

零依赖，只用标准库。Windows 下中文输出已强制 UTF-8。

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
