<p align="center">
  <a href="https://github.com/jayjcc8-cloud/Gridline-OSS">
    <img src="docs/assets/banner.svg" alt="Gridline — 把预测、实绩与版本，放在同一条线上" width="100%">
  </a>
</p>

<p align="center">
  <a href="https://github.com/jayjcc8-cloud/Gridline-OSS/releases/latest"><img src="https://img.shields.io/github/v/release/jayjcc8-cloud/Gridline-OSS?style=flat-square&label=release&labelColor=071713&color=d8974b" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-78e6c0?style=flat-square&labelColor=071713" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/Python-3.12-5b8f80?style=flat-square&labelColor=071713&logo=python&logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/platform-Windows%20x64%20%7C%20source-5b8f80?style=flat-square&labelColor=071713" alt="Windows x64 and source">
  <a href="https://github.com/jayjcc8-cloud/Gridline-OSS/actions"><img src="https://img.shields.io/github/actions/workflow/status/jayjcc8-cloud/Gridline-OSS/workbench-ci.yml?branch=main&style=flat-square&label=CI&labelColor=071713" alt="CI status"></a>
</p>

<p align="center">
  本地优先的电力市场数据核查、负荷预测与复盘工作台。<br>
  <sub>Windows x64 安装包 · 可运行源码 · CLI + Desktop</sub>
</p>

<p align="center">
  <a href="https://github.com/jayjcc8-cloud/Gridline-OSS/releases/latest"><strong>下载最新版</strong></a>
  &nbsp;·&nbsp;
  <a href="https://github.com/jayjcc8-cloud/Gridline-OSS/tree/desktop"><strong>Desktop</strong></a>
  &nbsp;·&nbsp;
  <a href="https://github.com/jayjcc8-cloud/Gridline-OSS/tree/main"><strong>CLI</strong></a>
  &nbsp;·&nbsp;
  <a href="src/skills/gridline/SKILL.md"><strong>Agent 技能</strong></a>
</p>

## 界面

| 市场看板 | 用户监控 |
| :---: | :---: |
| [![市场看板：到件、异常、24 小时曲线与历史负荷](docs/assets/desktop-board.png)](docs/assets/desktop-board.png) | [![用户监控：单户曲线、同日型对比与偏离率](docs/assets/desktop-monitor.png)](docs/assets/desktop-monitor.png) |
| 到件、异常、24 小时曲线与历史负荷 | 单户曲线、同日型对比与偏离率 |

<p align="center"><sub>公开版界面截图 · 通用示例标签 · 合成样例数据</sub></p>

## 一条完整链路

<p align="center">
  <img src="docs/assets/workflow.svg" alt="Gridline 工作流：到件核对、负荷预测、版本留样、逐时复盘" width="100%">
</p>

| 本地优先 | 可追溯 | 可编排 |
| :---: | :---: | :---: |
| 数据与版本留在自己的机器 | 每个结论回到输入、版本与时间 | CLI、JSON 与 Agent 共用一套口径 |

## 两个入口

| **CLI** · `main` | **Desktop** · `desktop` |
| :--- | :--- |
| 终端、脚本与 Agent | 本机浏览器工作台 |
| [`gridline-windows-x64.exe`](https://github.com/jayjcc8-cloud/Gridline-OSS/releases/latest) | [`Gridline-Desktop-x64.exe`](https://github.com/jayjcc8-cloud/Gridline-OSS/releases/latest) |
| [源码](https://github.com/jayjcc8-cloud/Gridline-OSS/tree/main) | [源码](https://github.com/jayjcc8-cloud/Gridline-OSS/tree/desktop) · [使用说明](https://github.com/jayjcc8-cloud/Gridline-OSS/tree/desktop#desktop-快速开始) |

## 快速开始

- **Windows x64**：两个安装包均内置运行环境与本地数据库，无需 Docker 或虚拟机；首次启动为空库。从 [Releases](https://github.com/jayjcc8-cloud/Gridline-OSS/releases/latest) 下载并用 `SHA256SUMS.txt` 校验。
- **升级前**：CLI 运行 `gridline stop`；Desktop 在「本机」中退出，单独关闭标签页会保留本机服务。

### CLI

```sh
gridline --help
gridline init
gridline --read-only doctor
```

<details>
<summary>CLI · 从源码运行</summary>

需要 Git、uv 和 Python 3.12；初始化另需 Docker Compose v2 与 PostgreSQL 17 镜像。

```sh
git clone --branch main https://github.com/jayjcc8-cloud/Gridline-OSS.git gridline-cli
cd gridline-cli
uv sync --python 3.12 --locked
uv run --no-sync gridline --help
uv run --no-sync gridline init
```

</details>

### Agent

```sh
gridline skill
gridline --json --help
gridline --read-only doctor
gridline --read-only context --help
```

`gridline skill` 输出 [SKILL.md](src/skills/gridline/SKILL.md)。`--read-only` 返回 JSON，禁止业务写入和自动启动数据库；`--json` 单独使用仍允许写命令。

## 边界

| 数据自备 | 口径分明 | 人在回路 |
| :---: | :---: | :---: |
| 使用自备且获准使用的数据；不含真实客户资料、业务库、申报记录、凭据或权重 | 缺数、部分到件与零电量分开；试算、采用与申报版本不混用 | 数字与图表由程序生成，Agent 只补文字，定稿由使用者逐日确认 |

<p align="center"><sub>历史回放不证明已申报 · Windows 安装版与源码部署独立 · 不要提交 <code>private-data/</code>、<code>.local/</code> 或可识别客户的日志</sub></p>

## 验证与许可

```sh
uv run --no-sync python -B -m unittest tests.test_distribution_privacy
uv run --no-sync python -B -m unittest discover -s tests
```

[研究算法](research/README.md) · [CI](https://github.com/jayjcc8-cloud/Gridline-OSS/actions) · [MIT](LICENSE)
