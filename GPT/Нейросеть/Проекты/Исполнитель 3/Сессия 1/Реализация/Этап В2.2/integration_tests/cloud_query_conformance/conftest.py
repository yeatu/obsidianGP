from __future__ import annotations

from pathlib import Path
import sys

# Reuse the already-accepted E3 synthetic lifecycle/binding fixtures rather than
# reimplementing the #124 materialization and #136 capability setup here.
REPOSITORY_ROOT = next(
    parent
    for parent in Path(__file__).resolve().parents
    if (parent / ".github" / "workflows").is_dir()
)
E3_ROOT = (
    REPOSITORY_ROOT
    / "GPT/Нейросеть/Проекты/Исполнитель 3/Сессия 1/Реализация/Этап В1"
)
if str(E3_ROOT) not in sys.path:
    sys.path.insert(0, str(E3_ROOT))
