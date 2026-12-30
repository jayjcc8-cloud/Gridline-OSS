"""Fixed local identity mapping shared by Hainan model runs and historical reviews."""

import json
from pathlib import Path
import re

from ..runtime import ROOT

USERS = ROOT / "private-data/hainan/forward-users.json"
NAMES = (
    "样本户A", "样本户B", "样本户C", "样本户D", "样本户E",
    "样本户F", "样本户G", "样本户H", "样本户I",
)


def load_users(path=USERS):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError("请恢复海南研究名单 private-data/hainan/forward-users.json") from error
    if (not isinstance(data, dict) or data.keys() != set(NAMES)
            or any(not isinstance(code, str) or not re.fullmatch(r"[0-9]{14}|[0-9]{16}", code)
                   for code in data.values())
            or len(set(data.values())) != len(NAMES)):
        raise ValueError("海南研究名单须按约定的九个简称分别提供唯一的客户编号")
    return {name: data[name] for name in NAMES}
