# AI LOL 教练

打《英雄联盟》时，按住热键就能用中文问教练：“对面这套阵容，我第一件装备怎么选？”教练会结合本机客户端能读取的选人、对局或战绩数据，用语音回答。可选 OpenAI、千问或豆包，需要自备对应服务的凭据。

**[下载 Windows 64 位版（ZIP）](https://github.com/bkingfilm/ai-lol-coach/releases/latest/download/AI-LOL-Coach-Windows-x64.zip)** · [查看版本说明](https://github.com/bkingfilm/ai-lol-coach/releases/latest)

## 第一次使用

1. 完整解压 ZIP 到自己有写入权限的文件夹，双击 **LOL语音教练.exe**。Windows 下载版自带运行环境。
2. 在面板选择语音服务，填写并保存自己的凭据。确认该账号已开通实时语音模型，调用费用由所选服务计收。
3. 打开英雄联盟客户端，在教练面板选好麦克风、扬声器和热键，点击启动教练。
4. 按住面板显示的热键说话，松开后等待语音回复。可以先问：“你能看到我现在处于哪个阶段吗？”

## 可以问什么

| 场景 | 试着这样问 |
| --- | --- |
| 选人 | “我们这套阵容缺什么？我这一路怎么配合打野？” |
| 对局 | “我下次回城该买什么？先做护甲还是魔抗？” |
| 赛后 | “结合上一局的出装和数据，下一把我最该改什么？” |

不同客户端和阶段开放的数据会有差异。如果接口只返回双方阵容，可以口述当前经济、兵线或刚发生的团战，给教练补足上下文。教练提供建议，游戏操作由玩家完成。

## 从源码运行

安装带 Tk 的 Python 3.11，在项目目录打开 PowerShell，执行以下命令。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe coach_app.py
```

在窗口中选择 OpenAI、千问或豆包，填写自己的服务凭据，选好麦克风和扬声器后启动教练。使用界面中显示的按键对话。模型可用性、权限和费用以所选服务的账号为准。

## 数据与凭据

开启云端语音时，麦克风音频、提问和用于回答的对局摘要会发送到所选服务。程序通过本机接口读取对局信息，英雄和装备资料从 Riot Data Dragon 获取并缓存。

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

