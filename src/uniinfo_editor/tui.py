from __future__ import annotations

import re
import shlex
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import click
import polars as pl
from click_repl import ClickCompleter
from prompt_toolkit import PromptSession
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.key_binding import KeyBindings
from wenjuanxing_parser import (
    load_questions_from_yaml,
)
from wenjuanxing_parser.models import (
    QuestionnaireData,
)
from yaml12 import parse_yaml

from .commands import cli_group
from .config import ID, SCHOOL_QNUMS, IssueId
from .data_utils import META_EXTRACTORS, _q_num_extractor
from .logging_setup import logger
from .plugin.issues import _load_issues_once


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
        for c in self.inner.get_completions(
            Document(line + document.text_after_cursor, len(line)), complete_event
        ):
            # 路径候选只显示最后一段，避免菜单里重复整条已输入的路径前缀
            if '/' in c.text:
                c = Completion(
                    c.text,
                    start_position=c.start_position,
                    display=c.text.rstrip('/').rsplit('/', 1)[-1],
                    display_meta=c.display_meta,
                )
            yield c


def make_repl_bindings() -> KeyBindings:
    """Enter 提交执行，Ctrl-J / Alt-Enter 只换行。

    终端里 Ctrl-Enter 与 Enter 同为 CR(0x0D)、Shift-Enter 也大多发 CR，
    无法区分；LF(0x0A) 的 Ctrl-J 与 ESC+CR 才是可靠可用的「第二回车」。
    """
    kb = KeyBindings()

    @kb.add('enter')
    def _submit(event) -> None:  # type: ignore[no-untyped-def]
        # 补全菜单打开时 Enter 选中补全项，菜单关闭才执行
        buffer = event.current_buffer
        if buffer.complete_state:
            buffer.apply_completion(buffer.complete_state.current_completion)
        else:
            buffer.validate_and_handle()

    @kb.add('c-j')
    @kb.add('escape', 'enter')
    def _newline(event) -> None:  # type: ignore[no-untyped-def]
        event.current_buffer.newline(copy_margin=False)

    @kb.add('c-d')
    def _exit(event) -> None:  # type: ignore[no-untyped-def]
        # 默认行为是 buffer 非空时删除光标处字符，只有空行才 EOF；
        # 统一成始终退出
        event.app.exit(exception=EOFError, style='class:aborting')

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
                except Exception as e:  # noqa: BLE001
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
        match_count = int(condition.sum())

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
