"""加载 V3 插件，并模拟 MoviePilot V3 SDK。"""

import sys
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "plugins.v3"))
sys.modules["app.sdk.plugin"] = Mock(_PluginBase=object)
sys.modules["app.sdk.logging"] = Mock()
MANIFEST = ROOT / "package.v3.json"
