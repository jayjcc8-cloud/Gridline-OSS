# Gridline

Gridline 用于电力市场的到件核查、负荷预测和逐时复盘。选择一个入口，在本机启用广东、海南或两个市场。

| 入口 | 适用场景 | Windows x64 |
| --- | --- | --- |
| [CLI · main](https://github.com/jayjcc8-cloud/Gridline-OSS/tree/main) | 命令行、脚本、Codex 和 Claude 等 Agent | `gridline-windows-x64.exe` |
| [Desktop · desktop](https://github.com/jayjcc8-cloud/Gridline-OSS/tree/desktop) | 在本机浏览器核对实绩、调整预测、审阅日报 | `Gridline-Desktop-x64.exe` |

[下载与校验值](https://github.com/jayjcc8-cloud/Gridline-OSS/releases) · [双平台验证](https://github.com/jayjcc8-cloud/Gridline-OSS/actions) · [研究算法](research/README.md) · [MIT](LICENSE)

Windows 安装包自带运行环境与本地数据库，无需 Docker 或虚拟机。首次使用是空库。更新前先备份本机资料并退出应用，只使用对应版本的安装包。源码部署与 Windows 安装版各自独立。不要覆盖其他工作目录或共用数据库。

## Desktop 快速开始

Windows 安装后打开 **Gridline OSS**，在本机浏览器选择市场。更新前在「本机」中退出工作台，单独关闭标签页会保留本机服务。桌面安装包不写入 CLI 路径。

从源码启动需要 Git、uv、Python 3.12、Docker Compose v2、Node.js 22.18 或更高版本和 pnpm 10。先在独立目录构建页面并初始化本地库。

```sh
git clone --branch desktop https://github.com/jayjcc8-cloud/Gridline-OSS.git gridline-desktop
cd gridline-desktop
uv sync --python 3.12 --locked --extra web --extra training
pnpm --dir web install --frozen-lockfile
pnpm --dir web build
uv run --no-sync gridline init --market hainan
uv run --no-sync gridline web
```

市场可改为 `guangdong` 或 `all`。实绩表可复制 24 段和到件日总量。城市权重使用表格展示，公开发行版未附第三方地图边界。需要命令行和 Agent 技能时请使用 [main 分支](https://github.com/jayjcc8-cloud/Gridline-OSS/tree/main)。

## 数据与模型

- 使用自备且获准使用的名单、结算文件和模型。代码不含真实客户映射、业务库、交易申报记录、采集凭据或定版权重。研究模块使用示例键，部分训练、推理和同步功能需要另行配置。
- 在试算与复盘前核对名单、资料截止、预测版本及结算修订。缺数、部分到件和零电量分别处理。历史回放不能证明预测已经申报。
- 复盘按逐时口径生成数字和图表。海南每小时先保留三位小数，偏差按预测减实绩计算。五日示例是合成数据。Agent 只补分析文字，定稿前由使用者逐日核对确认。
- 不要提交 `private-data/`、`.local/`、数据库、凭据、训练输出或可识别客户的日志。反馈问题时请使用合成样例。

## 验证与许可

在独立源码检出目录中创建测试库后，可用以下命令核对发布边界与业务回归。部分测试依赖本机资料或可选组件。研究算法的合成自检见[研究说明](research/README.md)。

```sh
uv run --no-sync python -B -m unittest tests.test_distribution_privacy
uv run --no-sync python -B -m unittest discover -s tests
```

本项目源码使用 [MIT 许可证](LICENSE)。第三方组件和外部数据分别适用各自的许可及使用条件。
