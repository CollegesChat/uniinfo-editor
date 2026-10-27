import itertools
import logging
import re
import shlex
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from importlib import metadata
from pathlib import Path
from string import Template
from typing import Any, Literal

import chardet
import click
import polars as pl
from click import Group
from click_repl import ClickCompleter
from prompt_toolkit import PromptSession
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.key_binding import KeyBindings
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table
from wenjuanxing_parser import (
    load_questions_from_yaml,
)

# 从同级目录的 models.py 中导入解析器实体
from wenjuanxing_parser.models import (
    IP,
    BasicData,
    QuestionnaireData,
    SelectedOption,
    UserAnswer,
)
from yaml12 import parse_yaml

# 类型别名定义
type ID = str
type IssueId = list[str] | None


# =====================================================================
# ⚙️ 全局业务配置项
# =====================================================================
SCHOOL_QNUMS = {
    'v1': 4,  # 「您的学校全称是？」→ v1 CSV 列名 `Q4`
    'v2': 2,  # 「你的学校是全称是？」→ v2 CSV 列名 `2、你的学校是全称是？`
}

# `load` 无参数时，按模式依次尝试的默认文件名
DEFAULT_CSVS: dict[str, tuple[str, ...]] = {
    'v1': ('v1.csv', 'v1.additions.csv'),
    'v2': ('v2.csv',),
}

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


class _LegacyBasicData(BasicData):
    def __repr__(self) -> str:
        return (
            f'{self.__class__.__name__}('
            f'answer_date={self.answer_date!r}, '
            f'num={self.num!r})'
        )


def _parse_answer_date(raw: Any) -> datetime:
    """v1 导出是 ISO，v2 导出是 2026/9/18 19:20:55"""
    text = str(raw)
    for fmt in ('%Y/%m/%d %H:%M:%S', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return datetime.fromisoformat(text)


def _make_meta_extractor(
    date_col: str, num_col: str
) -> Callable[[Any, Any], BasicData | None]:
    """两版问卷的 meta 只有列名不同；耗时 / 来源 / IP 导出里都没有，统一填占位值"""

    def _extractor(df: Any, idx: Any) -> BasicData | None:
        row = df.row(idx, named=True)
        return _LegacyBasicData(
            answer_date=_parse_answer_date(row[date_col]),
            num=int(row[num_col]),
            time_used=timedelta(0),
            source='null',
            source_detail='null',
            ip=IP(address='127.0.0.1', location='null'),
        )

    return _extractor


META_EXTRACTORS: dict[str, Callable[[Any, Any], BasicData | None]] = {
    'v1': _make_meta_extractor('开始时间', '答题序号'),
    'v2': _make_meta_extractor('提交答卷时间', '序号'),
}

# v1 列名 `Q4`，v2 列名 `2、…`；parser 默认只认后者
_Q_NUM_PATTERN = re.compile(r'^Q?(\d+)(?:[、.(]|$)')


def _q_num_extractor(col: Any) -> int | None:
    match = _Q_NUM_PATTERN.match(str(col))
    return int(match.group(1)) if match else None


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


def scan_folders(*folders: str) -> dict[str, Path]:
    if not folders:
        folders = ('university-information', 'datas')

    gens: list[Iterator[Path]] = [
        Path(folder).rglob('*') for folder in folders if Path(folder).is_dir()
    ]

    return {file.name: file for file in itertools.chain(*gens) if file.suffix == '.csv'}


class PerLineCompleter(Completer):
    '''补全只看当前行。

    ClickCompleter 会把整个 buffer 当一条命令解析，多行时前面几行的词会污染参数，
    刚换行的空行更是直接输出全部命令。
    '''

    def __init__(self, inner: Completer) -> None:
        self.inner = inner

    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterator[Completion]:
        line = document.current_line_before_cursor
        if not line.strip():
            return
        # start_position 是相对光标的偏移量，跟着行一起平移，无需换算
        yield from self.inner.get_completions(
            Document(line + document.text_after_cursor, len(line)), complete_event
        )


def make_repl_bindings() -> KeyBindings:
    """Enter 提交执行，Ctrl-J / Alt-Enter 只换行。

    终端里 Ctrl-Enter 与 Enter 同为 CR(0x0D)、Shift-Enter 也大多发 CR，
    无法区分；LF(0x0A) 的 Ctrl-J 与 ESC+CR 才是可靠可用的「第二回车」。
    """
    kb = KeyBindings()

    @kb.add('enter')
    def _submit(event) -> None:  # type: ignore[no-untyped-def]
        event.current_buffer.validate_and_handle()

    @kb.add('c-j')
    @kb.add('escape', 'enter')
    def _newline(event) -> None:  # type: ignore[no-untyped-def]
        event.current_buffer.newline(copy_margin=False)

    return kb


class UniInfoTUI:
    completer: ClickCompleter
    session: PromptSession
    csv: Path | None
    df: pl.DataFrame | None  # 统一的 SSOT 数据底座
    mode: Literal['v1', 'v2']  # 当前问卷版本激活模式
    schemas: dict[str, dict[int, Any]]  # 集中管理各版本的 questions_map
    modified_log: dict[
        ID, IssueId
    ]  # 🚀 扁平化：直接映射到 IssueId，不再使用 Stuffs 包装
    normalize_log: list[tuple[tuple[str, str], IssueId]]
    rename_log: list[tuple[tuple[str, str], IssueId]]
    encoding: str | None

    def __init__(self) -> None:
        ctx = click.Context(cli_group)
        self.completer = ClickCompleter(cli_group, ctx)
        self.session = PromptSession(
            completer=PerLineCompleter(self.completer),
            multiline=True,
            key_bindings=make_repl_bindings(),
        )

        # 内部状态初始化
        self.csv = None
        self.df = None
        self.mode = 'v1'
        self.modified_log = {}
        self.normalize_log = []
        self.rename_log = []
        self.encoding = None

        self.schemas = {
            'v1': load_questions_from_yaml(
                parse_yaml(Path('/mnt/data/Project/questionnaire/v1.yaml').read_text())  # type: ignore
            ),
            'v2': load_questions_from_yaml(
                parse_yaml(Path('/mnt/data/Project/questionnaire/v2.yaml').read_text())  # type: ignore
            ),
        }

        # 启动时一次性拉取 GitHub issue 列表（可选，失败仅告警不阻塞）
        _load_issues_once()

    def run(self) -> None:
        print("""欢迎使用 University Information Editor CLI。
输入 help 或 ? 查看命令。
输入 exit / Ctrl-D 退出程序，Ctrl-C 开始新的循环。
换行但不执行：Ctrl-J 或 Alt-Enter（Enter 提交执行）。""")
        while True:
            try:
                line = self.session.prompt(f'(editor)[{self.mode}] ')
            except KeyboardInterrupt:
                print('^C')
                continue
            except EOFError:
                print('\n退出程序。')
                break

            if not line.strip():
                continue

            # 粘贴多行时 prompt_toolkit 会把整段当一次输入返回，逐行执行
            for single in line.splitlines():
                if not single.strip():
                    continue
                try:
                    args = shlex.split(single, comments=True)
                    if not args:  # 纯注释行
                        continue
                    cli_group.main(args=args, standalone_mode=False, obj=self)
                except SystemExit:
                    return
                except click.ClickException as e:
                    logger.error(f'输入有误: {e.format_message()}')
                except click.Abort:
                    continue
                except ValueError:
                    logger.error('语法错误: 请检查闭合引号')
                except Exception as e:
                    logger.exception(f'系统内部错误: {e}')

    def _get_parsed_data(self) -> QuestionnaireData | None:
        """按需构建并缓存 QuestionnaireData 实例（df 或 mode 变更时自动重建）"""
        if self.df is None:
            return None

        cached = getattr(self, '_parsed_data', None)
        cache_df = getattr(self, '_parsed_df_id', None)
        cache_mode = getattr(self, '_parsed_mode', None)

        if cached is not None and cache_df is id(self.df) and cache_mode == self.mode:
            return cached

        questions_map = self.schemas.get(self.mode, {})
        self._parsed_data = QuestionnaireData.from_dataframe(
            self.df,
            questions_map,
            meta_extractor=META_EXTRACTORS.get(self.mode),
            q_num_extractor=_q_num_extractor,
        )
        self._parsed_df_id = id(self.df)
        self._parsed_mode = self.mode
        self._response_cache = {}
        return self._parsed_data

    def get_parsed_response(self, idx: Any) -> Any | None:
        """View 层辅助函数：根据 Polars DataFrame 行索引按需（懒加载）解析单条答卷数据"""
        if idx in getattr(self, '_response_cache', {}):
            return self._response_cache[idx]

        parsed = self._get_parsed_data()
        if parsed is None:
            return None

        try:
            res_obj = parsed[idx]
        except (IndexError, KeyError) as e:
            logger.error(f'View 层解析单行语义数据失败 (行索引: {idx}): {e!r}')
            return None

        self._response_cache[idx] = res_obj
        return res_obj

    def get_school_column(self) -> str | None:
        """定位学校名称列；v1 列名形如 `Q4`，v2 列名形如 `2、你的学校是全称是？`"""
        if self.df is None:
            return None

        target_qnum = SCHOOL_QNUMS.get(self.mode)
        if target_qnum is None:
            return None

        pattern = re.compile(rf'^Q?{target_qnum}(?:[、(.,，\s]|$)')

        return next(
            (str(col) for col in self.df.columns if pattern.match(str(col))), None
        )

    def id_to_row_index(self) -> dict[str, int] | None:
        """按模式对应的 ID 列（v1 答题序号 / v2 序号）建立 ID -> 物理行号映射"""
        if self.df is None:
            return None
        id_col = '答题序号' if self.mode == 'v1' else '序号'
        if id_col not in self.df.columns:
            return None
        return {str(val): idx for idx, val in enumerate(self.df[id_col].to_list())}

    def replace_school_name(self, oldname: str, newname: str) -> int | None:
        """把学校名列里的 oldname 全量替换为 newname；返回命中条数，数据未就绪返回 None"""
        if self.df is None:
            logger.error('基础数据未加载，请执行 load 指令')
            return None

        school_col = self.get_school_column()
        if not school_col:
            logger.error(
                f'在当前 {self.mode} 模式下未匹配到合法的学校题号（已配置硬编码题号: {SCHOOL_QNUMS.get(self.mode)}）'
            )
            return None

        condition = (
            self.df[school_col].cast(pl.String).str.strip_chars() == oldname.strip()
        )
        match_count = condition.sum()

        if match_count == 0:
            logger.warning(
                f'未在列 [{school_col}] 中抓取到学校名为 "{oldname}" 的作答记录。'
            )
        else:
            # Polars 不支持原位 .loc 赋值，通过 with_columns 配合 pl.when 进行替换
            self.df = self.df.with_columns(
                pl.when(condition)
                .then(pl.lit(newname))
                .otherwise(pl.col(school_col))
                .alias(school_col)
            )
            logger.info(
                f'🎉 成功将列 [{school_col}] 中所有 ({match_count} 处) "{oldname}" 批量变更为 "{newname}"'
            )
        return match_count

    def set_school_name_by_id(
        self, ids: tuple[str, ...], newname: str
    ) -> list[str] | None:
        """按答卷 ID 定向设置学校名，返回被改行的旧值；数据未就绪返回 None"""
        if self.df is None:
            logger.error('基础数据未加载，请执行 load 指令')
            return None

        school_col = self.get_school_column()
        if not school_col:
            logger.error(
                f'在当前 {self.mode} 模式下未匹配到合法的学校题号（已配置硬编码题号: {SCHOOL_QNUMS.get(self.mode)}）'
            )
            return None

        qid_to_idx = self.id_to_row_index()
        if qid_to_idx is None:
            logger.error('未加载任何 CSV 数据，请先执行 load 加载数据！')
            return None

        missing = [i for i in ids if i not in qid_to_idx]
        if missing:
            logger.warning(f'以下 ID 不在当前数据中，已跳过: {", ".join(missing)}')

        idxs = [qid_to_idx[i] for i in ids if i in qid_to_idx]
        if not idxs:
            return None

        values = self.df[school_col].cast(pl.String).to_list()
        old_values = [str(values[i]) for i in idxs]

        self.df = (
            self.df.with_row_index()
            .with_columns(
                pl.when(pl.col('index').is_in(idxs))
                .then(pl.lit(newname))
                .otherwise(pl.col(school_col))
                .alias(school_col)
            )
            .drop('index')
        )
        logger.info(
            f'🎉 已将 {len(idxs)} 条答卷 (ID: {", ".join(i for i in ids if i in qid_to_idx)}) 的学校名设为 "{newname}"'
        )
        for old in dict.fromkeys(old_values):
            left = int(
                (
                    self.df[school_col].cast(pl.String).str.strip_chars() == old.strip()
                ).sum()
            )
            if left:
                logger.info(f'另有 {left} 条记录仍写作 "{old}"，本次未改动')
        return old_values

    def _make_fixes_line(self) -> str:
        logs = (
            *self.modified_log.values(),
            *(ids for _, ids in self.normalize_log + self.rename_log),
        )
        issue_ids = {i for ids in logs if ids for i in ids}
        if not issue_ids:
            return ''
        # GitHub 只对「关键词 + 单个 issue」的组合生效，`Fixes #1, #2` 关不掉 #2；
        # capitalize 顺手把首个关键词的首字母顶上去
        return ', '.join(f'fix #{i}' for i in sorted(issue_ids, key=int)).capitalize()


def sorted_files_completion(
    ctx: click.Context, param: click.Parameter, incomplete: str
) -> list:
    from click.shell_completion import CompletionItem

    return [
        CompletionItem(name)
        for name in auto_scan
        if name.lower().startswith(incomplete.lower())
    ]


def smart_path(p: Path) -> str:
    path = p.resolve()
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


# =====================================================================
# 🐙 GitHub issue 号 Tab 补全（可选依赖 pygithub，未装时静默降级）
# 启动时一次性拉取全部 open issue 缓存到内存；补全只读缓存，不触发任何 IO。
# =====================================================================
_ISSUES_REPO = 'CollegesChat/university-information'
_ISSUE_COMPLETION_LIMIT = 20
_ISSUE_TITLE_MAX = 40

_issue_items: list[tuple[str, str]] = []  # [(number, title)]
_issues_load_failed = False


def _truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + '…'


def _load_issues_once() -> None:
    """启动时调用一次：装了 pygithub 就拉取全部 open issue，失败报错并不再重试。"""
    global _issue_items, _issues_load_failed
    if _issues_load_failed:
        return
    try:
        from github import Github, GithubRetry
    except ImportError:
        return  # 未装 issues 插件，静默跳过

    import logging
    import os

    # 屏蔽 PyGithub 的 "Request ... failed with" 重复日志（INFO 级），我们自己有 WARNING
    logging.getLogger('github.GithubRetry').setLevel(logging.WARNING)

    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    try:
        # retry=0 禁用自动重试：403 限流/404/超时都立即抛，避免启动卡住
        no_retry = GithubRetry(total=0)
        gh = Github(token, retry=no_retry) if token else Github(retry=no_retry)
        issues = gh.get_repo(_ISSUES_REPO).get_issues(state='open')
        _issue_items = [
            (str(i.number), i.title or '') for i in issues if i.pull_request is None
        ]
    except Exception as e:  # noqa: BLE001
        logger.warning(f'获取 GitHub issue 列表失败，issue 补全不可用: {e!r}')
        _issues_load_failed = True


def issue_ids_completion(
    ctx: click.Context, param: click.Parameter, incomplete: str
) -> list:
    """issue 号 Tab 补全回调（纯内存，不触发网络）。

    - del：id 已填后才补 issue。
    - normalize / rename：前 1（--id）/ 2（普通）个是校名，之后才补 issue。
    - 返回 (value, meta) tuple：click_repl 只对 tuple 取第二项作 display_meta，
      CompletionItem.help 会被忽略。
    """
    cmd = ctx.command.name

    if cmd == 'del':
        if not ctx.params.get('id'):
            return []
        used = set(ctx.params.get('issue_ids') or ())
    elif cmd in ('normalize', 'rename'):
        has_id = bool(ctx.params.get('answer_ids'))
        min_args = 1 if has_id else 2
        # click 把位置参数解析到 ctx.params['args']，ctx.args 始终为空
        all_args = ctx.params.get('args') or ()
        if len(all_args) < min_args:
            return []
        used = set(all_args[min_args:])
    else:
        used = set()

    if incomplete and not incomplete[0].isdigit():
        return []

    matched = [
        (num, title)
        for num, title in _issue_items
        if num.startswith(incomplete) and num not in used
    ][:_ISSUE_COMPLETION_LIMIT]

    return [(num, _truncate(title, _ISSUE_TITLE_MAX)) for num, title in matched]


# =====================================================================
# ⚙️ Click 统一根命令组
# =====================================================================
@click.group()
def cli_group() -> None:
    """University Information Editor 命令控制台"""


@cli_group.command()
@click.argument(
    'file',
    type=Path,
    required=False,
    shell_complete=sorted_files_completion,
    metavar='[data.csv]',
)
@click.pass_obj
def load(tui: UniInfoTUI, file: Path | None) -> None:
    """加载原始问卷数据文件（仅支持 CSV）"""
    if file is None:
        candidates = DEFAULT_CSVS.get(tui.mode, ())
        for name in candidates:
            if name in auto_scan:
                tui.csv = auto_scan[name]
                break
        else:
            logger.error(f'自动加载出错，请确保当前目录下存在 {"/".join(candidates)}')
            return
    elif file.suffix == '.csv':
        # 补全给的是文件名，真实路径在 auto_scan 里
        tui.csv = file if file.exists() else auto_scan.get(file.name, file)
    else:
        logger.error('参数错误: 只能加载扩展名为 .csv 的问卷数据文件')
        return

    if not tui.csv.exists():
        logger.error(f'文件不存在: {smart_path(tui.csv)}')
        return

    logger.info(f'加载文件: CSV = {smart_path(tui.csv)}')

    with open(tui.csv, 'rb') as f:
        chunk = f.read(1000)
        encoding = chardet.detect(chunk)['encoding'] or 'utf-8'
    tui.encoding = encoding
    logger.warning(f'CSV 文件加载中，编码: {encoding}')

    try:
        tui.df = pl.read_csv(tui.csv, encoding=encoding)
        logger.info(f'CSV 文件加载完成，基础数据条目数: {len(tui.df)}')
    except Exception as e:
        logger.error(f'CSV 加载失败: {e!r}')


@cli_group.command()
@click.argument(
    'file',
    type=Path,
    required=False,
    shell_complete=sorted_files_completion,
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
    except Exception as e:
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


# =====================================================================
# 🧭 为 REPL 定制帮助
# =====================================================================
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


def run() -> None:
    cli = UniInfoTUI()
    cli.run()


logger = setup_logger()
auto_scan = scan_folders()


def load_installed_plugins() -> None:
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
        except Exception as e:
            logger.error(f'加载插件库 {ep.name} 失败: {e!r}')


load_installed_plugins()

if __name__ == '__main__':
    run()
