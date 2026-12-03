import logging
from datetime import datetime
from rich.logging import RichHandler


def get_logger(logs_dir) -> logging.Logger:
    log = logging.getLogger("rpa")
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    console = RichHandler(rich_tracebacks=True, show_path=False, markup=True)
    console.setFormatter(logging.Formatter("%(message)s"))
    file = logging.FileHandler(logs_dir / f"run_{datetime.now():%Y%m%d_%H%M%S}.log", encoding="utf-8")
    file.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
    log.addHandler(console)
    log.addHandler(file)
    return log
