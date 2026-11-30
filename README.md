# VPS Stock Monitor

在 VPS 上订阅 StockPing 的补货事件，用 Telegram 接收套餐、原币种标价、补货时间和商家购买链接。输入 `stock` 可打开中文管理菜单。

## 一键安装

以 root 登录 Debian 12/13、Ubuntu 22.04/24.04（systemd）或 Alpine（OpenRC，需系统 Python 3.9+）。执行：

```sh
(f=$(mktemp) && trap 'rm -f "$f"' 0 && curl -fsSL --retry 3 --proto '=https' --proto-redir '=https' https://raw.githubusercontent.com/zbklk/vps-stock-monitor/main/install.sh -o "$f" && sh "$f")
```

Alpine 只有 BusyBox wget 时，执行：

```sh
(f=$(mktemp) && trap 'rm -f "$f"' 0 && wget -O "$f" https://raw.githubusercontent.com/zbklk/vps-stock-monitor/main/install.sh && sh "$f")
```

也可把同一个 `install.sh` 上传到 VPS，执行 `sh ./install.sh`。脚本自带程序文件。缺少 Python 或系统 CA 时才调用 apt 或 apk。后台通过 HTTPS 访问 StockPing 和 Telegram，无需 Docker、域名或新增防火墙入站规则。

## 首次设置

1. 在 Telegram 的 [@BotFather](https://t.me/BotFather) 用 `/newbot` 创建一个专用机器人，复制 Bot Token。
2. 在 VPS 输入 `stock`，选 **2 设置 Telegram Bot**，粘贴 Token。输入时终端会隐藏字符。
3. 到 Chat ID 一栏直接回车，打开终端给出的专属 Telegram 链接，点「开始 / START」，再回终端按回车。也可直接填写已知的数字 Chat ID。
4. 选 **8 发送测试通知**。收到测试消息后，选 **12 查看运行状态**，可以看到连接方式和已处理的事件序号。

首次连接从当前事件开始。配置 Telegram 之前发生的匹配事件会记入本地历史。请给本服务使用专用机器人；同时启用 webhook 或多个程序使用同一 Token 接收指令时，Telegram 的 getUpdates 可能返回 409。群组填写负数 Chat ID 可接收消息，查询指令仅在已绑定的私聊中生效。

## 筛选补货

| 菜单 | 默认 | 使用方法 |
| --- | --- | --- |
| 3 商家 | 所有商家 | 从实时列表选 ID，例如 `dmit,greencloud,vmiss` |
| 4 地区 | 日本、香港、新加坡、韩国、澳门 | 识别地区中英文及机房代码，例如 TYO、HKG、SIN、ICN、MFM，也能输入自定义地名 |
| 5 线路及关键词 | 不限线路 | 输入 `推荐` 启用线路词组，或输入 `CN2 GIA,CMIN2,9929,双ISP,家宽,IPv6` 等 |

不同类别要同时满足，同一类别满足任意一项即可。输入 `*` 清除该项限制。线路按套餐名、产品线和配置文字匹配。部分商家（如 DMIT）只提供产品线编号，开关键词筛选可能漏掉没有线路文字的商品。地区也取决于源数据的地名与代码。

仅 `restock` 且产品状态为 `in_stock` 的事件进入推送队列，预订和售罄不会触发现货通知。标价缺失时显示「待官网核实」。购买链接取自 StockPing，有时指向套餐分类页。成交价、续费价和可买数量以商家结账页为准。

## 菜单与命令

| 入口 | 功能 |
| --- | --- |
| `stock` | 16 项菜单，含安装修复、配置、查询、启停、日志、更新、备份恢复、卸载 |
| `stock status` / `stock doctor` | 查看服务与最后通讯时间 / 从本机测试 StockPing HTTPS、SSE 和已配置机器人的连通性 |
| `stock list` / `stock history` | 当前筛选的现货 / 最近 40 条本地补货及其投递结果 |
| `stock logs` / `stock test` | 实时日志（Ctrl+C 返回）/ 测试推送 |
| `stock backup` / `stock restore 文件路径` | 备份、恢复配置；备份含 Bot Token，仅 root 可读 |
| `stock update` | 从本仓库 main 分支更新，保留筛选、凭据、历史和服务启停状态 |
| Telegram `/stock` / `/dmit` / `/status` | 匹配的现货 / DMIT 现货（沿用地区和关键词）/ 连接状态 |

断线后改用长轮询，定期重新连接 SSE。SQLite 在同一个事务中保存事件序号和待发消息。超过两分钟的补货或失败后重试的通知，会先查询单品现状。如果已经售罄、下架或被新的补货事件替代，旧提醒会取消。若 Telegram 已接收消息但确认响应丢失，再次投递可能产生重复提醒。已处理的历史保留 90 天。

凭据单独保存于 `/etc/vps-stock-monitor/telegram.json`，筛选在同目录的 `filters.json`。数据库在 `/var/lib/vps-stock-monitor/stock.sqlite3`。服务以 `vpsstock` 专用账号运行。Debian/Ubuntu 使用 journald，Alpine 使用 `/var/log/vps-stock-monitor/` 的轮转日志。

## 开发

修改 `src/` 后运行 `python3 build.py` 生成根目录的单文件安装器。运行 `python3 build.py --check` 检查源码与安装器一致。使用 `python3 -m unittest discover -s tests -v` 运行回归测试。

数据来源和接口文档：[StockPing](https://stockping.meowvps.com/) · [MeowVPS](https://meowvps.com/tools/stock/) · [Telegram Bot API](https://core.telegram.org/bots/api)
