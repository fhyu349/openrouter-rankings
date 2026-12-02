# OpenRouter 模型日榜 · 采集

每小时 UTC :25 由 GitHub Actions 抓一次 OpenRouter 模型榜单，
**数据直接写进 Supabase**（不落仓库）。仓库只存代码。

## 数据源

```
GET https://openrouter.ai/api/frontend/v1/public/stats/rankings/models
```

接口只暴露"已经结束的 UTC 日"，每个 `(模型, 变体)` 只返回它最近有量的一天，
所以 payload 里最大的 `date` 就是最新完整日。当日数据在次日仍会被修订
（隐私请求剔除、用量结算有延迟），所以小时级重抓，值变了就覆盖；同一版本
（sha256 相同）不会重复写库。

## 目录

```
scripts/01_抓取_每日榜单.py        抓取 + 写 Supabase + 清理 30 天前数据
.github/workflows/daily.yml       每小时 :25 的定时任务
```

## 数据存在哪

Supabase 表 `openrouter_models_daily`：

- 主键 `(date, model_permaslug, variant)`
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
- 校验和写入后会**回读核对**，写失败会让 Action 变红，下一轮小时任务自动重试；
- 数据值没变、只是校验和落后时，只校正校验和，不重写数据。

> 校验和与数据在同一个 Supabase 项目里，持有 service_role 的人可以同时改两者，
> 所以它不是安全边界，主要用来发现截断/误写。anon 键实测无写权限（401），
> 日常风险很低；要防 service_role 泄露，需要另设一个只存在于 GitHub Secrets 的
> HMAC 密钥来签名。

历史账（旧版写入后校验和没落库）用一次性修复：

```bash
python scripts/01_抓取_每日榜单.py --repair-checksums
```

或在 Actions 页面手动运行 workflow，把 `repair` 勾上。
修复会信任库中现有数据，属于显式运维操作，不会在每次抓取时自动跑。

> 局限：校验和与数据在同一个 Supabase 项目里，能写数据的人（持有 service_role）
> 也能改校验和。它能挡住误写、截断和只有读权限的篡改，挡不住 service_role 泄露。
> 如果担心这一点，下一步应改成用只存在于 GitHub Secrets 的 HMAC 密钥签名。

## 运行时需要的密钥

仓库 Settings → Secrets：

- `SUPABASE_URL`
- `SUPABASE_SERVICE_KEY`

## 本地运行

```bash
SUPABASE_URL=... SUPABASE_SERVICE_KEY=... python scripts/01_抓取_每日榜单.py
python scripts/01_抓取_每日榜单.py --dry-run              # 只抓不写
python scripts/01_抓取_每日榜单.py --repair-checksums    # 重算校验和
```

零依赖，只用标准库。

本机由 `61129 数据集中心` 从 Supabase 按需接续入库。
