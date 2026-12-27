from unittest import TestCase

import polars as pl

from uniinfo_editor.tui import UniInfoTUI


class ViewCacheTests(TestCase):
    def setUp(self) -> None:
        # 只解析答卷元数据，不启动交互终端或读取本地问卷文件。
        self.tui = UniInfoTUI.__new__(UniInfoTUI)
        self.tui.mode = 'v1'
        self.tui.schemas = {}
        self.tui.df = pl.DataFrame(
            {
                '答题序号': [1, 2],
                '开始时间': ['2026-01-01 12:00:00'] * 2,
                '序号': [3, 4],
                '提交答卷时间': ['2026/2/1 12:00:00'] * 2,
            }
        )

    def test_same_row_after_deletion(self) -> None:
        self.assertEqual(self.tui.get_parsed_response(0).metadata.num, 1)
        self.tui.df = self.tui.df.slice(1)
        self.assertEqual(self.tui.get_parsed_response(0).metadata.num, 2)

    def test_same_row_after_mode_change(self) -> None:
        self.assertEqual(self.tui.get_parsed_response(0).metadata.num, 1)
        self.tui.mode = 'v2'
        self.assertEqual(self.tui.get_parsed_response(0).metadata.num, 3)

    def test_repeated_view_reuses_response(self) -> None:
        first = self.tui.get_parsed_response(0)
        self.assertIsNotNone(first)
        self.assertIs(self.tui.get_parsed_response(0), first)
