from __future__ import annotations

from pathlib import Path
from string import Template
from typing import TYPE_CHECKING, Literal

import chardet
import click
import polars as pl
from click import Group
from rich.console import Console
from rich.table import Table
from wenjuanxing_parser.models import (
    SelectedOption,
    UserAnswer,
)

from .config import DEFAULT_CSVS, IssueId
from .data_utils import auto_scan, csv_path_completion, smart_path
from .logging_setup import logger
from .plugin.issues import issue_ids_completion

if TYPE_CHECKING:
    from .tui import UniInfoTUI


@click.group()
def cli_group() -> None:
    """University Information Editor 命令控制台"""


@cli_group.command()
@click.argument(
    'file',
    type=Path,
    required=False,
    shell_complete=csv_path_completion,
    metavar='[data.csv]',
)
@click.pass_obj
def load(tui: UniInfoTUI, file: Path | None) -> None:
    """加载原始问卷数据文件（仅支持 CSV）"""
    if file is None:
        candidates = DEFAULT_CSVS.get(tui.mode, ())
        for name in candidates:
            if name in auto_scan:
                source_csv = auto_scan[name]
                break
        else:
            logger.error(f'自动加载出错，请确保当前目录下存在 {"/".join(candidates)}')
            return
    elif file.suffix == '.csv':
        # 补全给的是文件名，真实路径在 auto_scan 里
        source_csv = file if file.exists() else auto_scan.get(file.name, file)
    else:
        logger.error('参数错误: 只能加载扩展名为 .csv 的问卷数据文件')
        return

    if not source_csv.exists():
        logger.error(f'文件不存在: {smart_path(source_csv)}')
        return

    logger.info(f'加载文件: CSV = {smart_path(source_csv)}')
    try:
        with open(source_csv, 'rb') as f:
            chunk = f.read(1000)
            encoding = chardet.detect(chunk)['encoding'] or 'utf-8'
        logger.warning(f'CSV 文件加载中，编码: {encoding}')
        df = pl.read_csv(source_csv, encoding=encoding)
    except Exception as e:  # noqa: BLE001
        logger.error(f'CSV 加载失败: {e!r}')
        return

    tui.csv, tui.encoding, tui.df = source_csv, encoding, df
    logger.info(f'CSV 文件加载完成，基础数据条目数: {len(df)}')


@cli_group.command()
@click.argument(
    'file',
    type=Path,
    required=False,
    shell_complete=csv_path_completion,
    metavar='[newData.csv]',
)
@click.pass_obj
def dump(tui: UniInfoTUI, file: Path | None) -> None:
    """导出清理后的结果到 CSV 文件（默认覆写加载文件）"""
    target_csv = file or tui.csv
    if target_csv is None:
        logger.error('存储路径丢失：未加载任何有效文件且未显式指定目标位置。')
        return
    if target_csv.suffix != '.csv':
        logger.error('仅支持导出为 .csv 格式')
        return
    if tui.df is None:
        logger.error('内存中没有可写的数据底座')
        return

    try:
        tui.df.write_csv(target_csv)
        logger.info(
            f'CSV: 已成功写入 {len(tui.df)} 行完整数据至 -> {smart_path(target_csv)}'
        )
    except Exception as e:  # noqa: BLE001
        logger.error(f'导出 CSV 失败: {e!r}')


@cli_group.command()
@click.argument('version', type=click.Choice(['v1', 'v2']), required=True)
@click.pass_obj
def mode(tui: UniInfoTUI, version: Literal['v1', 'v2']) -> None:
    """切换问卷模式分支 (v1 / v2)"""
    tui.mode = version
    logger.info(
        f'已将当前 TUI 工作视图切换至：[bold cyan]{version}[/bold cyan] 版本问卷规则'
    )
    if tui.df is not None:
        logger.info('正在基于新版本的 Schema 题目映射规则刷新缓存数据解析层...')


# 这两个命令除 --id 外没有别的 option，放开「未知选项」即可让 - 开头的校名直接当参数
_SCHOOL_NAME_CMD = {'context_settings': {'ignore_unknown_options': True}}

_id_option = click.option(
    '--id',
    'answer_ids',
    multiple=True,
    metavar='ID',
    help='按答卷 ID 定向改学校名（可重复）；给出时首个参数即新校名，旧名从数据里读',
)


def _apply_school_change(
    tui: UniInfoTUI,
    log: list[tuple[tuple[str, str], IssueId]],
    answer_ids: tuple[str, ...],
    args: tuple[str, ...],
) -> None:
    """--id 走定向改，否则按校名批量；normalize / rename 共用"""
    if answer_ids:
        if not args:
            logger.error('参数不足：--id 模式下需要提供新校名')
            return
        newname, *issue_ids = args
        old_values = tui.set_school_name_by_id(answer_ids, newname)
        if old_values is None:
            return
        issue = list(issue_ids) if issue_ids else None
        for old in dict.fromkeys(old_values):
            log.append(((old, newname), issue))
        return

    if len(args) < 2:
        logger.error('参数不足：需要 oldName newName')
        return
    oldname, newname, *issue_ids = args
    if tui.replace_school_name(oldname, newname) is not None:
        log.append(((oldname, newname), list(issue_ids) if issue_ids else None))


@cli_group.command(**_SCHOOL_NAME_CMD)
@_id_option
@click.argument(
    'args',
    nargs=-1,
    required=True,
    metavar='oldName newName [issueId...]',
    shell_complete=issue_ids_completion,
)
@click.pass_obj
def normalize(
    tui: UniInfoTUI, answer_ids: tuple[str, ...], args: tuple[str, ...]
) -> None:
    """写法归一（简写 / 错别字统一为规范全称）"""
    _apply_school_change(tui, tui.normalize_log, answer_ids, args)


@cli_group.command(**_SCHOOL_NAME_CMD)
@_id_option
@click.argument(
    'args',
    nargs=-1,
    required=True,
    metavar='oldName newName [issueId...]',
    shell_complete=issue_ids_completion,
)
@click.pass_obj
def rename(tui: UniInfoTUI, answer_ids: tuple[str, ...], args: tuple[str, ...]) -> None:
    """学校正式更名（学校本身改了名，旧名失效）"""
    _apply_school_change(tui, tui.rename_log, answer_ids, args)


@cli_group.command(name='del')
@click.argument('id', metavar='ID')
@click.argument(
    'issue_ids', nargs=-1, metavar='[issueId...]', shell_complete=issue_ids_completion
)
@click.pass_obj
def delete_record(tui: UniInfoTUI, id: str, issue_ids: tuple[str, ...]) -> None:
    """删除指定 ID 的数据记录"""
    qid_to_idx = tui.id_to_row_index()
    if tui.df is None or qid_to_idx is None:
        logger.error('未加载任何 CSV 数据，请先执行 load 加载数据！')
        return

    idx = qid_to_idx.get(id)
    if idx is None:
        logger.error(f'记录 ID {id} 不存在')
        return

    # 按物理行号剔除，避免同 ID 重复行被一并删掉
    tui.df = tui.df.with_row_index().filter(pl.col('index') != idx).drop('index')
    tui.modified_log[id] = list(issue_ids) if issue_ids else None
    logger.info(f'物理删除回答记录 {id}，已记录修补依赖 issueIds={list(issue_ids)}')


@cli_group.command()
@click.argument('_id', nargs=-1, required=True, metavar='ID')
@click.pass_obj
def view(
    tui: UniInfoTUI, _id: tuple[str, ...]
) -> None:  # FIXME: 查看v2问卷会读取v1数据
    """查看一条或多条数据记录（集成动态弱校验规则状态）"""
    qid_to_idx = tui.id_to_row_index()
    if qid_to_idx is None:
        logger.error(
            f'未加载任何 CSV 数据，或当前 {tui.mode} 模式下缺少序号列，请先执行 load 加载数据！'
        )
        return

    for rid in _id:
        idx = qid_to_idx.get(rid)
        if idx is None:
            logger.error(f'记录 ID {rid} 在 CSV 数据中未找到（答题序号不存在）。')
            continue

        resp = tui.get_parsed_response(idx)
        if resp is None:
            logger.error(f'记录 ID {rid} 语义层懒加载解析失败。')
            continue

        table = Table(
            title=f'📋 答卷详情展示面板 (ID: {rid}) [模式: {tui.mode}]',
            show_header=True,
            box=None,
        )
        table.add_column('字段 / 题号', style='bold cyan', justify='right')
        table.add_column('结构化解析数据', style='green')
        table.add_column('弱校验状态', style='bold')
        table.add_column('异常校验日志反馈说明', style='red')

        if resp.metadata:
            meta = resp.metadata
            table.add_row(
                '提交时间', str(meta.answer_date), '[dim green]SYSTEM[/dim green]', ''
            )
            table.add_row(
                '答题耗时', str(meta.time_used), '[dim green]SYSTEM[/dim green]', ''
            )
            table.add_row(
                '网络 IP',
                f'{meta.ip.address} ({meta.ip.location})',
                '[dim green]SYSTEM[/dim green]',
                '',
            )
            table.add_row(
                '系统来源',
                f'{meta.source} ({meta.source_detail})',
                '[dim green]SYSTEM[/dim green]',
                '',
            )

        for q_num in sorted(resp.answers):
            ans: UserAnswer = resp.answers[q_num]

            val_str = ''
            if ans.value is None:
                val_str = '[italic gray](未填入/空白)[/italic gray]'
            elif isinstance(ans.value, list):
                parts = []
                for item in ans.value:
                    if isinstance(item, SelectedOption):
                        txt = item.text
                        if item.additional_text:
                            txt += f' ({item.additional_text})'
                        parts.append(txt)
                    else:
                        parts.append(str(item))
                val_str = ' ┋ '.join(parts)
            elif isinstance(ans.value, SelectedOption):
                val_str = ans.value.text
                if ans.value.additional_text:
                    val_str += f' ({ans.value.additional_text})'
            else:
                val_str = str(ans.value)

            if ans.valid is True:
                status_str = '[bold green]✔ 通过[/bold green]'
            elif ans.valid is False:
                status_str = '[bold red]❌ 异常[/bold red]'
            else:
                status_str = '[dim]未校验[/dim]'
            err_msg = ans.error_msg or ''

            table.add_row(f'Q{q_num}', val_str, status_str, err_msg)

        Console().print(table)
        print('=' * 60)


@cli_group.command()
@click.option('--git', is_flag=True, help='生成 Fixes 行', metavar='[--git]')
@click.pass_obj
def generate(tui: UniInfoTUI, git: bool) -> None:
    """生成修改日志（Markdown 格式）"""
    DELETED = Template('删除了A${id}${issue_part}')
    NORMALIZED = Template(
        '统一了简写 / 错别字写法，${old_name} -> ${new_name}${issue_part}'
    )
    RENAMED = Template('学校正式更名，${old_name} -> ${new_name}${issue_part}')
    ISSUE_PART = Template('，由于${issue_ids}的反馈')
    TEMPLATE = Template("""# 修改日志
以下是此PR的修改记录：
## 删除记录
${deleted}
## 写法归一
${normalized}
## 学校更名
${renamed}
${fixes}""")

    def _make_issue_part(issue_ids: list[str] | None) -> str:
        if not issue_ids:
            return ''
        issue_ids_str = ','.join(f' #{i} ' for i in issue_ids)
        return ISSUE_PART.substitute(issue_ids=issue_ids_str)

    deleted: list[str] = [
        DELETED.substitute(id=id, issue_part=_make_issue_part(issue_ids))
        for id, issue_ids in tui.modified_log.items()
    ]

    logger.debug(tui.normalize_log)
    normalized: list[str] = [
        NORMALIZED.substitute(
            old_name=old_name,
            new_name=new_name,
            issue_part=_make_issue_part(issue_ids),
        )
        for (old_name, new_name), issue_ids in tui.normalize_log
    ]

    logger.debug(tui.rename_log)
    renamed: list[str] = [
        RENAMED.substitute(
            old_name=old_name,
            new_name=new_name,
            issue_part=_make_issue_part(issue_ids),
        )
        for (old_name, new_name), issue_ids in tui.rename_log
    ]

    md = TEMPLATE.substitute(
        deleted='\n'.join(deleted) or '无',
        normalized='\n'.join(normalized) or '无',
        renamed='\n'.join(renamed) or '无',
        fixes=tui._make_fixes_line() if git else '',
    )
    logger.info(md, extra={'no_console': True})
    # 直接输出，别让 RichHandler 把长行折开（会把 `Fix` 和 `#363` 拆断）
    Console(soft_wrap=True, markup=False).print(md)


@cli_group.command()
def exit() -> None:
    """退出程序"""
    raise SystemExit


@cli_group.command(name='help')
@click.pass_context
def show_help(ctx: click.Context) -> None:
    """查看命令列表与详细帮助"""
    if ctx.parent and isinstance(ctx.parent.command, Group):
        parent_cmd = ctx.parent.command
        click.echo('命令列表:')

        commands_info: list[tuple[str, str]] = []

        for subcommand in sorted(parent_cmd.list_commands(ctx.parent)):
            if subcommand == '?':
                continue

            cmd_obj = parent_cmd.get_command(ctx.parent, subcommand)
            if cmd_obj:
                arg_pieces = []

                if isinstance(cmd_obj, Group):
                    sub_subs = cmd_obj.list_commands(ctx)
                    if sub_subs:
                        arg_pieces.append(f'< {" | ".join(sub_subs)} >')
                else:
                    for param in cmd_obj.params:
                        if isinstance(param, click.Argument):
                            label = param.metavar or param.name
                            if param.metavar and any(c in param.metavar for c in ' []'):
                                arg_pieces.append(param.metavar)
                            else:
                                if param.nargs == -1:
                                    arg_pieces.append(
                                        f'{label} [{label}...]'
                                        if param.required
                                        else f'[{label}...]'
                                    )
                                else:
                                    arg_pieces.append(
                                        label if param.required else f'[{label}]'
                                    )
                        elif isinstance(param, click.Option):
                            opt_name = param.opts[0] if param.opts else param.name
                            if param.is_flag:
                                arg_pieces.append(f'[{opt_name}]')
                            else:
                                metavar = param.metavar or 'VALUE'
                                arg_pieces.append(f'[{opt_name} {metavar}]')

                cmd_str = f'  {subcommand}'
                if arg_pieces:
                    cmd_str += f' {" ".join(arg_pieces)}'

                desc = cmd_obj.get_short_help_str() or ''
                commands_info.append((cmd_str, desc))

        padding = max(max((len(c) for c, _ in commands_info), default=0) + 2, 38)
        for cmd_str, desc in commands_info:
            click.echo(f'{cmd_str.ljust(padding)}-- {desc}')
