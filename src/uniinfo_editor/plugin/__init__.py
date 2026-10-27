"""插件系统：注册表 + entry point 加载"""

from importlib import metadata

import click

from ..logging_setup import logger

# 全局插件注册路由表
PLUGIN_COMMANDS: dict[str, click.Command] = {}


def register_plugin(cmd: click.Command) -> click.Command:
    """第三方插件用于注册自己的装饰器"""
    if not isinstance(cmd, click.Command):
        raise TypeError('插件必须提供合法的 click.Command 或 click.Group 实例！')

    callback_name = getattr(cmd.callback, '__name__', None) if cmd.callback else None
    cmd_name = cmd.name or callback_name

    if not cmd_name:
        raise ValueError(
            f'无法为插件 {cmd} 确定有效的命令名称！'
            f'请确保在创建命令时显式指定了 name（例如 @click.command("name")）。'
        )

    PLUGIN_COMMANDS[cmd_name.lower()] = cmd
    return cmd


def load_installed_plugins(cli_group: click.Group) -> None:
    """扫描 Python 环境中安装的插件库并注册"""
    discovered_plugins = metadata.entry_points(group='uniinfo.plugins')

    for ep in discovered_plugins:
        try:
            ep.load()
            cmd_name = ep.name.lower()

            if cmd_name not in PLUGIN_COMMANDS:
                logger.error(
                    f'❌ 加载插件失败: 插件 {ep.name} 内部未调用 @register_plugin 绑定 Command！'
                )
                continue

            cli_group.add_command(PLUGIN_COMMANDS[cmd_name])
            logger.info(f'✨ 成功激活插件库指令: [bold green]{cmd_name}[/bold green]')
        except Exception as e:  # noqa: BLE001
            logger.error(f'加载插件库 {ep.name} 失败: {e!r}')
