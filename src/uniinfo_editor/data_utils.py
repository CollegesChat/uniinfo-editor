import itertools
import os
import re
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from glob import iglob
from pathlib import Path
from typing import Any

import click
from click.shell_completion import CompletionItem
from wenjuanxing_parser.models import (
    IP,
    BasicData,
)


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


def scan_folders(*folders: str) -> dict[str, Path]:
    """扫描指定目录中的CSV文件，返回文件名到路径的映射"""
    if not folders:
        # 基于 shell 的 $PWD（逻辑路径，保留符号链接）的上一级拼接。
        # 不能用 '..' 字符串：内核会先解引用符号链接再处理 '..'，
        # 导致找到物理路径的兄弟目录。Path.parent 是纯字符串操作，无此问题。
        # Windows 无 $PWD，兜底 cwd。
        base = Path(os.environ.get('PWD') or os.getcwd())
        folders = (str(base.parent / 'university-information/data'),)
    gens: list[Iterator[Path]] = [
        Path(folder).rglob('*') for folder in folders if Path(folder).is_dir()
    ]

    return {file.name: file for file in itertools.chain(*gens) if file.suffix == '.csv'}


def smart_path(p: Path) -> str:
    path = p.resolve()
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def csv_path_completion(
    ctx: click.Context, param: click.Parameter, incomplete: str
) -> list[CompletionItem]:
    """路径导航（iglob）+ 已扫描数据文件名，两路合并补全"""
    # iglob 结果只保留目录和 CSV 文件，避免噪杂
    items = [
        CompletionItem(p)
        for p in iglob(incomplete + '*')
        if Path(p).is_dir() or p.endswith('.csv')
    ]
    items += [
        CompletionItem(name)
        for name in auto_scan
        if name.lower().startswith(incomplete.lower())
        and name not in {i.value for i in items}
    ]
    return items


auto_scan = scan_folders()
