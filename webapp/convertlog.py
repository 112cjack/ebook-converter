"""转换日志：每个任务完结追加一行到 logs/conversion.log，2MB 轮转。"""
from pathlib import Path

LOG_FILENAME = "conversion.log"
LOG_MAX_BYTES = 2 * 1024 * 1024


def append_log(base_dir: Path, line: str) -> None:
    """追加一行日志；目录不存在则建；超 2MB 轮转为 .1；任何 OSError 静默。"""
    try:
        log_dir = Path(base_dir) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / LOG_FILENAME
        if path.exists() and path.stat().st_size >= LOG_MAX_BYTES:
            rotated = log_dir / (LOG_FILENAME + ".1")
            try:
                rotated.unlink()
            except OSError:
                pass
            try:
                path.replace(rotated)
            except OSError:
                pass
        with path.open("a", encoding="utf-8") as f:
            f.write(line.rstrip("\n") + "\n")
    except OSError:
        pass
