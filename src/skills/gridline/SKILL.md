---
name: gridline
description: 用本机 gridline CLI 核查电力交易的资料到件、逐时实绩、负荷预测和冻结版本，处理名单预览、日清、采用与复盘。适用于需要按市场、业务盘和资料截止核实结果的任务。
---

# gridline CLI

## 先确定本机实例

用 `gridline --version` 检查入口。源码部署可直接调用目标目录的 `.venv/bin/gridline` 或 `.venv\Scripts\gridline.exe`。多份检出各有自己的数据，固定同一个可执行文件。沿用本机配置，勿读取或转发凭据。

```sh
gridline --json --help
gridline --read-only doctor
```

从 `data.read_only` 和 `data.writes` 找命令，参数用 `gridline --json 命令 --help` 查。按 doctor 的 `data.markets` 选择已启用市场。`ready` 仅说明库结构就绪。未就绪时说明缺项，勿自行初始化、改市场、同步或改计划。

## 先查摘要，再锁定版本

以下示例适用于已启用海南的实例。其他市场替换市场代码，`daily` 和 `adoption` 仅用于海南。

```sh
gridline --read-only context --market hainan --revisions monitor
gridline --read-only monitor --market hainan
gridline --read-only daily plan --market hainan
gridline --read-only daily status --market hainan
```

- 从 `context` 取业务盘和修订号。查询实绩锁定 `--date` 与 `--revision`，查复盘改用 `--revisions reports`。多盘或版本不明确时先澄清。只在任务需要时查逐户，先用 `--view hour --hour 11 --limit 10` 缩小范围。回复优先给汇总，省略客户标识、私人路径和原始回执。
- `forecast-list` 按市场、业务盘、交割日查候选。用 `forecast-inputs` 追溯指定版本，`report` 按版本查预测，`review` 按候选或采用 ID 和结算修订复盘。核对原批次、资料截止、生成时间和版本号。不得把最新候选、试算、采用或重算当成已申报版本。
- `forecast day-ahead`、`forecast multi-day`、`forecast compare` 可只读试算。显式截止用带时区的时间。日清 `plan` 检查准备情况，`status` 复验归档。说明覆盖范围、缺户与缺段，区分 `null`、零和部分到件。核验通过不表示已送达。
- 读取单个 JSON 的 `status`、`errors` 和 `data`。退出码 0 时仍核对业务状态和覆盖率。2 表示受阻或待处理，检查 `data.days[].issues` 等明细。64 时查参数，1 时核查失败原因。缺资料时保留缺口。

## 海南日报只补文字

单日原表用以下只读命令。按用户指定的业务日替换日期。公开版没有历史登记项，未登记的回放返回受阻。

```sh
gridline --read-only report status --market hainan --portfolio 海南零售 --date 2035-07-01 --kind review
gridline --read-only report replay --market hainan --portfolio 海南零售 --date 2035-07-01 --kind review
```

- 核对 `data.basis` 和 `data.sheet`。原表用 `board`，全盘预测减已到实绩，差额含缺报影响。回放用 `historical_replay`，检查 `inputs`、`forecast_evidence`、`coverage`，不得推断已申报。两份数据有差异时先报告，勿替换原表。
- 由 CLI 计算、排版和出图。Agent 每天只写一段简洁的业务分析，说明预测依据、实际变化和有证据的偏差原因。缺乏证据时说清待核事项，数字留在图表中。不得改数、补缺、另画曲线或自行重算指标。
- 有写入授权时，用同一日期和范围执行 `--json report draft`，标准输入只传当前 `expected` 与 `text`。展示保存后的完整原文。预览用 `report preview --expected <本次返回的版本>`，带齐原表参数。只读请求不出图。
- 用户逐日明确确认后才可用 `report confirm`，提交展示时的 `expected` 和原文。用确认后返回的新版本执行 `report render --expected <确认后的版本>`。收到 `refresh_board_sheet` 时重新核对，禁止自动确认。
- 日清归档用 `report status <归档目录名>` 核对 `archive` 来源和同户范围。归档的预测、复盘两篇需分别确认，沿用归档流程，与单日原表分开。

## 写入前核对授权

查询一直用 `--read-only`。仅在明确获准执行对应变更时用 `--json` 调用写命令。不要借用调度命令补算、替换已申报预测或修改定时任务。

名单和采用先做 `roster-preview` 或 `adoption preview`，核对日期、范围、预期版本和差异。保留受保护的原始 JSON 回执，确认时原样交给 `--preview-file`。版本变化须重新预览。采用保留本机人工确认。`report preview` 会写图片。确认日报、采用、申报和外发各自需要授权。

写入超时、`write_outcome_unknown` 或 `incomplete` 时先查原记录及版本，避免重复写入。不要自动更换请求标识或重跑整条流程。
