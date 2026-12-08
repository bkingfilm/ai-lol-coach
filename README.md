# AI LOL 教练

打《英雄联盟》时，按住热键就能用中文问教练：“对面这套阵容，我第一件装备怎么选？”教练会实时读取本机客户端开放的选人、对局实时状态（`127.0.0.1:2999` Live Client Data API）与战绩数据，用语音直接替你拍板。可选 OpenAI、千问或豆包，需要自备对应服务的凭据。

**[下载 Windows 64 位版（ZIP）](https://github.com/bkingfilm/ai-lol-coach/releases/latest/download/AI-LOL-Coach-Windows-x64.zip)** · [查看版本说明](https://github.com/bkingfilm/ai-lol-coach/releases/latest)

## 第一次使用

1. 完整解压 ZIP 到自己有写入权限的文件夹，双击 **LOL语音教练.exe**（会自动申请管理员权限，确保在游戏窗口内能正常响应全局说话热键）。Windows 下载版自带运行环境。
2. 在面板选择语音服务，填写并保存自己的凭据。确认该账号已开通实时语音模型，调用费用由所选服务计收。
3. 打开英雄联盟客户端，在教练面板选好麦克风、扬声器和热键，点击启动教练。
4. 按住面板显示的热键（会有极轻的提示音反馈）说话，松开后等待语音回复。可以先问：“你能看到我现在处于哪个阶段吗？”

## 可以问什么

| 场景 | 试着这样问 |
| --- | --- |
| 选人 | “我们这套阵容缺什么？我带这套符文和召唤师技能合适吗？” |
| 对局 | “下条龙能接吗？我兜里这点钱该先回城买什么？团战先盯谁？” |
| 赛后 | “结合上一局的出装和时间线，下一把我最该改什么？” |

对局内默认通过 `127.0.0.1:2999` 实时读取游戏时间、双方存活与复活倒计时、10 人出装与装备经济差、玩家未花金币与血量、大小龙/远古巨龙/虚空巢虫/峡谷先锋/男爵倒计时及击杀事件；若处于加载界面端口尚未就绪，会自动降级读取双方十人阵容兜底。教练只提供语音建议，游戏操作由玩家完成。

## 从源码运行

安装带 Tk 的 Python 3.11+（支持 Python 3.11 ~ 3.14），建议以**管理员身份**打开 PowerShell（否则切入管理员权限运行的游戏窗口后系统可能拦截全局按键），在项目目录执行以下命令：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe coach_app.py
```

在窗口中选择 OpenAI、千问或豆包，填写自己的服务凭据，选好麦克风和扬声器后启动教练。使用界面中显示的按键对话。模型可用性、权限和费用以所选服务的账号为准。

## 数据与凭据

开启云端语音时，麦克风音频、提问和脱敏后的对局摘要会发送到所选服务（召唤师昵称、Riot ID、本地认证 Token 与磁盘路径均在本地过滤脱敏）。程序优先读取本机客户端静态资料，离线时从 Riot Data Dragon 获取并缓存。

面板保存的凭据为本地明文，位于程序目录的 `config.json` 或 `openai_key.txt`。OpenAI 也支持环境变量 `OPENAI_API_KEY`。分享代码时请排除上述文件，以及测试回执、缓存和打包目录。Git 忽略规则已覆盖这些位置。

## 本机 MCP 接口

用 stdio 启动服务：

```powershell
py -3.11 -m src.lol_coach_mcp.server
```

也可以通过 HTTP 访问本机的 `/mcp`。该服务没有账号认证，请保持回环监听。

```powershell
py -3.11 -m src.lol_coach_mcp.http_server --host 127.0.0.1 --port 8765
```

两个本地自测脚本会各自启动测试服务。运行 HTTP 自测前先退出占用 8765 端口的服务。

```powershell
py -3.11 scripts/test_mcp_server.py
py -3.11 scripts/test_http_mcp_server.py
```

数据字段见 [数据契约](docs/lol-coach-data-contract.md)，空闲阶段示意见 [示例 JSON](examples/lol-coach-state.none.example.json)。
