from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def write_json_atomic(target: Path, payload: Any) -> None:
    """Publish fully serialized JSON without truncating the previous version on failure."""
    target.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    stage = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                         prefix=f".{target.name}.", suffix=".tmp", delete=False) as out:
            stage = Path(out.name)
            out.write(content)
        os.replace(stage, target)
    finally:
        if stage is not None:
            stage.unlink(missing_ok=True)
