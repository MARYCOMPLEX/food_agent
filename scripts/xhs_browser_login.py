# -*- coding: utf-8 -*-
"""Interactive local Chrome/Edge login helper for Xiaohongshu (`xhs_pc`).

Run this directly in your desktop terminal when the backend API is running inside
Docker, a remote host, or an isolated background desktop session:

    .\.venv\Scripts\python.exe scripts\xhs_browser_login.py
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from api.platform import XHS_VISIBLE_BROWSER_SCRIPT  # noqa: E402


def main() -> int:
    xhs_base = os.getenv("XHS_MCP_BASE_URL", "http://127.0.0.1:8101").rstrip("/")
    account_ref = os.getenv("XHS_ACCOUNT_REF", "default")
    tenant_ref = os.getenv("XHS_TENANT_REF", "default")
    import_url = f"{xhs_base}/v1/accounts/xhs_pc/{account_ref}/session/import"

    print("正在拉起本机 Chrome / Edge 浏览器窗口，请在弹出的网页中完成小红书扫码登录（如有旋转验证码请一并完成）...")
    proc = subprocess.run(
        [sys.executable, "-c", XHS_VISIBLE_BROWSER_SCRIPT, import_url, tenant_ref, "240"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out = (proc.stdout or "").strip()
    if '"ok": true' in out.lower():
        print("✅ 小红书登录态已成功提取并自动同步至本地连接器！前端弹窗将自动完成授权。")
        return 0
    print("⚠️ 登录未完成：", out or proc.stderr or f"exit={proc.returncode}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
