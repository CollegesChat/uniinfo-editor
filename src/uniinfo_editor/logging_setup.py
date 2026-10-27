import logging
from datetime import datetime
from pathlib import Path

from rich.logging import RichHandler


class _FileOnly(logging.Filter):
    """带 `no_console` 标记的记录只进日志文件，控制台交给调用方自己原样输出"""

    def filter(self, record: logging.LogRecord) -> bool:
        return not getattr(record, 'no_console', False)


def setup_logger() -> logging.Logger:
    logger = logging.getLogger('uniinfo')
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    ch = RichHandler(
        rich_tracebacks=True, markup=True, show_time=False, show_path=False
    )
    ch.addFilter(_FileOnly())
    ch.setLevel(logging.DEBUG)
    ch.setFormatter(logging.Formatter('%(message)s'))

    now_str = datetime.now().strftime('%Y-%m-%d_%H-%M')
    Path('logs').mkdir(exist_ok=True)
    filename = f'./logs/uniinfo - {now_str}.log'
    fh = logging.FileHandler(filename, encoding='utf-8')
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter('%(levelname)s:  %(message)s'))

    logger.addHandler(ch)
    logger.addHandler(fh)
    return logger


logger = setup_logger()
