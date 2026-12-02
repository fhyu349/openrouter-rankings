# OpenRouter 模型日榜 · 采集

每天 **00:00-00:59 UTC 每 10 分钟**由 GitHub Actions 试采一次，
**数据直接写进 Supabase**（不落仓库）。仓库只存代码。

## 数据源与口径

```
GET https://openrouter.ai/api/frontend/v1/public/stats/rankings/models?view=day
```

**必须带 `view=day`**。不带 `view` 时接口默认 `week`，返回的是滚动 7 天总量，
不是单日用量——旧数据里 DeepSeek「111T/天」的误读就是这么来的
（官方 `rankings.md` 写的是 111T tokens/**week**）。

`view=day` 返回的是**最近 24 小时**，不是日历日桶；但 API 以**最后一个完整小时**
为 as-of：07:44 请求返回的最新桶是 06:00，说明 00:00-00:59 的请求，24h 窗口在
00:00 收口，**基本等于前一个 UTC 日**。01:xx 之后会带进当天 1-3 小时，所以脚本
只在 00 点这一小时采，窗口之外的定时轮次直接跳过，宁缺不假。

> 边界说明：如果 API 的 24h 窗口按“最后一个完整小时的起点”收口（23:00），
> 00:xx 采到的会是前一日 23 小时；按终点（00:00）则是完整前一日。
> 两种情况下偏差都 ≤1 小时，是这套接口能给到的最接近日历日的口径。

GitHub schedule 会延迟，窗口内每 10 分钟一轮，第一轮成功写入后，后续轮次按
sha256 判重/覆盖，取窗口内最后一次的值。

## 目录

```
scripts/01_抓取_每日榜单.py        抓取 + 写 Supabase + 清理 30 天前数据
.github/workflows/daily.yml       00-04 UTC 每 20 分钟的定时任务
```

## 数据存在哪

Supabase 表 `openrouter_models_daily`：

- 主键 `(date, model_permaslug, variant)`；`date` = 目标 UTC 日历日
- 字段与接口一一对应（token 用量、请求数、多模态、BYOK、排序值等）
- 只保留最近 **30 天**，脚本每次跑完自动删除更早的数据

> 注意：Postgres 把未加引号的标识符转成小写，所以接口里的 `rankingMetricValue`
> 在库里是 `rankingmetricvalue`。

## 完整性校验

每批写入后，抓取端把整日数据的规范化 sha256 写进 `ingest_checksums`
（`source=openrouter`、`batch=YYYY-MM-DD`），本机接续时逐日核对：

- **校验和按写入后回读的行计算**，不是按接口原始行。Supabase 的 numeric 只保留
  约 15 位有效数字（`47220585.06153846` 回读为 `47220585.0615385`），按接口行算
  会永远对不上；
- 本机接续时，**校验和不一致只记一条「校验差异」日志，继续入库，不再阻断**。
  硬校验是：行数 50~5000、行数与云端记录的 `rows` 一致、主键唯一、日期一致、
  数值非负且非全零、落库后行数复核；
- 校验和写入后会**回读核对**，写失败会让 Action 变红；
- 数据值没变、只是校验和落后时，只校正校验和，不重写数据。

> 校验和与数据在同一个 Supabase 项目里，持有 service_role 的人可以同时改两者，
> 所以它不是安全边界，主要用来发现截断/误写。anon 键实测无写权限（401）。

## 清空数据（不可恢复）

```bash
python scripts/01_抓取_每日榜单.py --purge --yes
```

或在 Actions 页面手动运行 workflow，把 `purge` 勾上。会删除
`openrouter_models_daily` 全部行和 `ingest_checksums` 里 `source=openrouter` 的记录。

## 运行时需要的密钥

仓库 Settings → Secrets：

- `SUPABASE_URL`
- `SUPABASE_SERVICE_KEY`

## 本地运行

```bash
SUPABASE_URL=... SUPABASE_SERVICE_KEY=... python scripts/01_抓取_每日榜单.py
python scripts/01_抓取_每日榜单.py --dry-run              # 只抓不写（任何时刻都可预览）
python scripts/01_抓取_每日榜单.py --repair-checksums    # 重算校验和
```

零依赖，只用标准库。

本机由 `61129 数据集中心` 从 Supabase 按需接续入库。
