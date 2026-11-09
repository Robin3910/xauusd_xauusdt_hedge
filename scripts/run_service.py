"""Windows 服务入口（NSSM 用）。

NSSM 需要一个独立的可执行脚本作为服务程序。这里直接调用 hedge.main，
并保证工作目录与 PYTHONPATH 正确。

用法： python scripts/run_service.py --mode live
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT / "src"))
os.environ["PYTHONIOENCODING"] = "utf-8"

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from hedge.main import main  # noqa: E402

if __name__ == "__main__":
    argv = sys.argv[1:]
    if not argv:
        argv = ["--mode", "live"]
    sys.argv = [sys.argv[0]] + argv
    raise SystemExit(main())