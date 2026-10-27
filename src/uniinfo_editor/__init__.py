"""University Information Editor - 大学信息问卷数据交互式编辑器"""

from .commands import cli_group
from .data_utils import auto_scan
from .logging_setup import logger
from .plugin import load_installed_plugins, register_plugin
from .tui import UniInfoTUI

__all__ = [
    'UniInfoTUI',
    'auto_scan',
    'cli_group',
    'logger',
    'register_plugin',
    'run',
]


def run() -> None:
    cli = UniInfoTUI()
    cli.run()


load_installed_plugins(cli_group)

if __name__ == '__main__':
    run()
