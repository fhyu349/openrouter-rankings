# OpenRouter 模型日榜 · 采集

每天 UTC 00:20 / 12:20 由 GitHub Actions 抓一次 OpenRouter 模型榜单，
**数据直接写进 Supabase**（不落仓库）。仓库只存代码。

## 数据源

```
GET https://openrouter.ai/api/frontend/v1/public/stats/rankings/models
```

接口只给"最近一个完整日"的全量模型行，更早的日期只剩零星几行，且不接受日期参数，
历史只能靠每天抓。

## 目录

```
scripts/01_抓取_每日榜单.py        抓取 + 写 Supabase + 清理 30 天前数据
.github/workflows/daily.yml       每天两次的定时任务
```

## 数据存在哪

Supabase 表 `openrouter_models_daily`：

- 主键 `(date, model_permaslug, variant)`
- 字段与接口一一对应（token 用量、请求数、多模态、BYOK、排序值等）
- 只保留最近 **30 天**，脚本每次跑完自动删除更早的数据

> 注意：Postgres 把未加引号的标识符转成小写，所以接口里的 `rankingMetricValue`
> 在库里是 `rankingmetricvalue`。

## 运行时需要的密钥

仓库 Settings → Secrets：

- `SUPABASE_URL`
- `SUPABASE_SERVICE_KEY`

## 本地运行

```bash
SUPABASE_URL=... SUPABASE_SERVICE_KEY=... python scripts/01_抓取_每日榜单.py
python scripts/01_抓取_每日榜单.py --dry-run     # 只抓不写
```

零依赖，只用标准库。

本机由 `61129 数据集中心` 从 Supabase 按需接续入库。
