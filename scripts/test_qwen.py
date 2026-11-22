"""千问实时接口自检：连接 → 配置会话 → 主动开口 → 工具调用 → 记录音频字节数。
用法: py -3.11 scripts\\test_qwen.py   （读 dist\\config.json 里的 qwen_api_key / qwen_workspace）
"""
import asyncio
import base64
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import websockets  # noqa: E402
import qwen_coach as qc  # noqa: E402
from src.lol_coach_mcp.server import call_tool  # noqa: E402

cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
coach = qc.QwenCoach(cfg["qwen_api_key"], workspace=cfg.get("qwen_workspace", ""),
                     voice=cfg.get("qwen_voice", "Tina"), log=print)


async def main() -> None:
    url, headers = coach._ws_url(), coach._ws_headers()
    print("URL", url.split("?")[0], "model", coach.model)
    async with websockets.connect(url, additional_headers=headers, proxy=None, max_size=1 << 24) as ws:
        coach.ws = ws
        await coach._configure_session()
        audio_bytes, tool_calls, transcripts, rounds = 0, [], [], 0

        async def recv_until_done(limit=40):
            nonlocal audio_bytes
            while True:
                ev = json.loads(await asyncio.wait_for(ws.recv(), limit))
                t = ev.get("type")
                if t == "error":
                    print("ERROR", ev.get("error"))
                elif t in ("session.created", "session.updated"):
                    s = ev.get("session", {})
                    print(t, "voice=", s.get("voice"), "tools=", len(s.get("tools") or []))
                elif t == "response.audio.delta":
                    audio_bytes += len(base64.b64decode(ev["delta"]))
                elif t == "response.audio_transcript.done":
                    transcripts.append(ev.get("transcript"))
                elif t == "response.function_call_arguments.done":
                    tool_calls.append(ev.get("name"))
                    out = json.dumps(call_tool(ev["name"], json.loads(ev.get("arguments") or "{}")),
                                     ensure_ascii=False)
                    await ws.send(json.dumps({"type": "conversation.item.create", "item": {
                        "type": "function_call_output", "call_id": ev["call_id"], "output": out}}))
                    await ws.send(json.dumps({"type": "response.create"}))
                elif t == "response.done":
                    st = ev.get("response", {}).get("status")
                    outs = [o.get("type") for o in ev.get("response", {}).get("output", [])]
                    print("response.done", st, outs)
                    if "function_call" not in outs:
                        return

        # 1) 主动开口（走 instructions 注入 + response.create，无用户音频）
        await coach._speak_proactively("用一句话跟玩家打招呼，并报出注入数据里的游戏阶段。")
        await recv_until_done()
        # 2) 工具调用：诺手技能冷却
        await coach._speak_proactively("先调用 get_champion_info 查德莱厄斯，然后用一句话说出他R技能每级冷却。")
        await recv_until_done()
        print("工具调用:", tool_calls)
        print("语音字节:", audio_bytes, f"≈{audio_bytes / 48000:.1f}秒")
        for t in transcripts:
            print("教练:", t)


asyncio.run(main())

