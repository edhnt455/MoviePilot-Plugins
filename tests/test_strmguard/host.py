"""每个测试进程只加载一代插件，模拟对应的 MoviePilot 接口。"""

import os
import sys
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]
GENERATION = os.environ.get("MP_GENERATION", "v3")
base, log = {
    "v2": ("app.plugins", "app.log"),
    "v3": ("app.sdk.plugin", "app.sdk.logging"),
}[GENERATION]
sys.path.insert(0, str(ROOT / f"plugins.{GENERATION}"))
sys.modules[base] = Mock(_PluginBase=object)
sys.modules[log] = Mock()
MANIFEST = ROOT / f"package.{GENERATION}.json"
