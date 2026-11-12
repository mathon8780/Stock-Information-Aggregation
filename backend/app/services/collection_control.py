from functools import wraps
import json
import os
from pathlib import Path
from threading import Lock


CONTROL_FILE = Path(__file__).resolve().parents[3] / "data/runtime/data_collection_control.json"
_write_lock = Lock()


TASKS = ("indices", "watchlist", "closing_snapshot", "news")


def collection_controls() -> dict[str, bool]:
    defaults = {"enabled": os.getenv("DATA_COLLECTION_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"},
                "indices": True, "watchlist": True, "closing_snapshot": True, "news": os.getenv("NEWS_AUTO_SYNC_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"},
                "sina": True, "tencent": True, "eastmoney": False}
    try:
        state = json.loads(CONTROL_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return defaults
    except (OSError, ValueError):
        return {key: False for key in defaults}
    if not isinstance(state, dict):
        return {key: False for key in defaults}
    return {key: state.get(key, value) is True for key, value in defaults.items()}


def data_collection_enabled() -> bool:
    return collection_controls()["enabled"]


def task_collection_enabled(task: str) -> bool:
    state = collection_controls()
    return state["enabled"] and state[task]


def set_data_collection_enabled(enabled: bool) -> None:
    set_collection_controls({"enabled": enabled})


def set_collection_controls(changes: dict[str, bool]) -> dict[str, bool]:
    with _write_lock:
        state = collection_controls()
        state.update(changes)
        CONTROL_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = CONTROL_FILE.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(CONTROL_FILE)
        return state


class DataCollectionDisabled(RuntimeError):
    pass


def require_data_collection() -> None:
    if not data_collection_enabled():
        raise DataCollectionDisabled("数据采集已关闭，当前仅使用已入库数据")


def require_task_collection(task: str) -> None:
    require_data_collection()
    if not task_collection_enabled(task):
        raise DataCollectionDisabled(f"{task} 采集任务已关闭")


def task_collection_required(task: str):
    def decorate(function):
        @wraps(function)
        def guarded(*args, **kwargs):
            require_task_collection(task)
            return function(*args, **kwargs)
        return guarded
    return decorate


def collection_required(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        require_data_collection()
        return function(*args, **kwargs)
    return guarded
