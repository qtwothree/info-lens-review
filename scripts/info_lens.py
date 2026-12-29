"""信息观审查 CLI 启动器（供 AI 审查者采证）：

    python3 "<skill>/scripts/info_lens.py" --repo <仓库> --requirements-file <需求文件> [选项]

Windows 用 `py -3.12` 代替 `python3`。也可在 scripts 目录下用 `python3 -m info_lens.cli [选项]`。
默认只跑规则层（离线、确定性）。退出码：0 成功；2 输入 / git 错误；1 未预期错误。
"""
from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    _HERE = Path(__file__).resolve().parent
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    del _HERE

from info_lens.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
