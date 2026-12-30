"""上传与发版前强制安全门禁：
1. 扫描 Git 所有已跟踪与未忽略文件（及暂存区 diff），严禁包含任何 API Key（sk-/ws-）、豆包 AppID/Token、本地绝对路径或 config.json / openai_key.txt。
2. 如需打包 GitHub Release 压缩包（--pack-zip），严格采用白名单（仅 dist/LOL语音教练.exe + README.md），
   自动隔离 dist/ 目录下本地测试残留的 config.json、openai_key.txt、ddragon_cache 与历史旧版 exe，并对生成的 ZIP 二次校验零敏感文件。
"""
from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_FILENAMES = {
    "config.json",
    "openai_key.txt",
    ".env",
}

# 允许出现在说明文案中的示例占位词，不误判为真实密钥
SAFE_PLACEHOLDERS = {
    "sk-",
    "PlgvMymc7f3tQnJ6",  # 火山引擎端到端实时语音官方公开固定 AppKey 常量（见火山公开协议文档，非个人密钥）
}

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("OpenAI / 百炼 sk- 密钥", re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b")),
    ("百炼业务空间私有 ID", re.compile(r"\bws-[A-Za-z0-9_\-]{10,}\b")),
    ("JSON/代码硬编码凭据赋值", re.compile(
        r"""(?:qwen_api_key|doubao_access_key|openai_api_key|access_token|api_key)\s*['"]?\s*[:=]\s*['"]([A-Za-z0-9_\-\+/=]{12,})['"]""",
        re.I,
    )),
    ("豆包个人数字 AppID 硬编码", re.compile(
        r"""doubao_app_id\s*['"]?\s*[:=]\s*['"](\d{6,})['"]""",
        re.I,
    )),
    ("本机个人磁盘路径泄露", re.compile(r"(?:[CGDF]:\\Users\\Administrator|G:\\Documents|G:\\claude code)", re.I)),
]


def _mask(s: str) -> str:
    s = s.strip()
    if len(s) <= 8:
        return "***REDACTED***"
    return f"{s[:4]}***REDACTED({len(s)}chars)***"


def scan_git_workspace() -> list[str]:
    errors: list[str] = []
    out = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        text=True,
        encoding="utf-8",
    )
    files = [line.strip() for line in out.splitlines() if line.strip()]
    for rel in files:
        p = ROOT / rel
        if p.name.lower() in FORBIDDEN_FILENAMES or "key" in p.name.lower() and p.suffix.lower() == ".txt":
            errors.append(f"[禁止入库文件] {rel}")
            continue
        if not p.is_file() or p.suffix.lower() in {".ico", ".png", ".exe", ".zip", ".pyc"}:
            continue
        content = p.read_text(encoding="utf-8", errors="ignore")
        for label, pat in SECRET_PATTERNS:
            for m in pat.finditer(content):
                raw_hit = m.group(0)
                if any(ph in raw_hit and raw_hit.strip("\"' ") == ph for ph in SAFE_PLACEHOLDERS):
                    continue
                errors.append(f"[敏感内容命中] {rel} -> {label}: {_mask(raw_hit)}")

    # 额外确认本机与 dist 目录下的敏感文件与本地对话日志目录均已被 git ignore 拦截
    must_ignore = [
        ROOT / "config.json",
        ROOT / "openai_key.txt",
        ROOT / "logs",
        ROOT / "dist" / "config.json",
        ROOT / "dist" / "openai_key.txt",
        ROOT / "dist" / "logs",
    ]
    for target in must_ignore:
        if target.exists():
            rc = subprocess.call(["git", "check-ignore", "-q", str(target.relative_to(ROOT))], cwd=ROOT)
            if rc != 0:
                errors.append(f"[GitIgnore 漏拦风险] {target.relative_to(ROOT)} 尚未被 .gitignore 忽略！")
    return errors


RELEASE_USAGE_TXT = """AI LOL 教练 · Windows 64 位使用说明（v1.2.0）

1. 将 ZIP 整个解压到你有写入权限的文件夹，例如“下载”中的独立目录。
2. 双击“LOL语音教练.exe”（程序会自动申请管理员权限，确保切入英雄联盟窗口后能正常响应全局说话热键）。程序自带 Python 运行环境，启动时会自动同步国服最新版本公告与当前赛季机制。
3. 在面板选择语音服务，填写你自己的 OpenAI、千问或豆包凭据，并保存设置。模型使用权限、配额和费用取决于你的账号。
4. 打开英雄联盟客户端，选好麦克风、扬声器与教练档位（被动·只答提问 / 均衡·关键节点 / 主动·全程带打），点击启动教练。按住面板显示的热键（会有轻柔提示音反馈）说话，松开后等待语音回复，也可随时按键打断教练语音。

开启语音后，麦克风音频、提问和脱敏压缩后的对局摘要会发送到所选云服务。对局中默认通过本机 127.0.0.1:2999 实时接口读取游戏时间、双方存活与复活秒数、上中下三路外塔与破损水晶、10 人出装与对位装备差、未花金币与实时血蓝、大小龙/远古巨龙/虚空巢虫/峡谷先锋/男爵倒计时及击杀推塔事件。

保存后，程序会在同一文件夹创建 config.json 或 openai_key.txt，其中包含本地凭据。转发程序时请分享下载的原始 ZIP。
"""


def pack_clean_release_zip(zip_path: Path) -> tuple[str, list[str]]:
    exe_path = ROOT / "dist" / "LOL语音教练.exe"
    if not exe_path.exists():
        raise FileNotFoundError(f"未找到最新打包的可执行文件: {exe_path}")

    zip_path.parent.mkdir(parents=True, exist_ok=True)
    if zip_path.exists():
        zip_path.unlink()

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.write(exe_path, arcname="LOL语音教练.exe")
        zf.writestr("使用说明.txt", RELEASE_USAGE_TXT.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"))

    # 二次开包核验：严格只允许白名单两项，绝不允许任何 config / key 混入压缩包
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        if set(names) != {"LOL语音教练.exe", "使用说明.txt"}:
            zip_path.unlink(missing_ok=True)
            raise RuntimeError(f"严重阻断：压缩包文件列表偏离白名单 {names}，已自动销毁！")
        for nm in names:
            low = nm.lower()
            if any(bad in low for bad in ("config.json", "key.txt", ".env", "ddragon_cache", "logs/", ".log")):
                zip_path.unlink(missing_ok=True)
                raise RuntimeError(f"严重阻断：压缩包内检测到敏感文件 {nm}，已自动销毁该压缩包！")

    sha256 = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    return sha256, names


def main() -> None:
    parser = argparse.ArgumentParser(description="上传前 API 密钥安全扫描与白名单打包工具")
    parser.add_argument("--pack-zip", action="store_true", help="按纯净白名单生成 Release ZIP 并校验")
    args = parser.parse_args()

    errs = scan_git_workspace()
    if errs:
        print("❌ 上传前安全检查未通过：")
        for e in errs:
            print("  -", e)
        sys.exit(1)

    print("✔ Git 工作区与暂存范围安全扫描通过：0 个 API 密钥泄露，本机与 dist 下的 config.json / openai_key.txt 均已被严格隔离。")
    if args.pack_zip:
        out_zip = ROOT / "build" / "AI-LOL-Coach-Windows-x64.zip"
        sha, entries = pack_clean_release_zip(out_zip)
        print(f"✔ 纯净版发布包已生成: {out_zip}")
        print(f"  包含文件(白名单): {entries}")
        print(f"  SHA-256: {sha}")


if __name__ == "__main__":
    main()
