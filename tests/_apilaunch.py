"""隔离模式（python -I）下启动 uvicorn 的包装器：-I 会忽略 PYTHONPATH，
因此在这里显式插入项目与私有依赖目录。本文件是项目自带代码，非下载数据。"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYLIBS = Path(os.getenv("PYLIBS", str(ROOT / ".local" / "pylibs")))
PORT = int(os.getenv("PORT", "8000"))

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(PYLIBS))

import uvicorn  # noqa: E402

if __name__ == "__main__":
    uvicorn.run("app.main:app", host="127.0.0.1", port=PORT, log_level="info")
