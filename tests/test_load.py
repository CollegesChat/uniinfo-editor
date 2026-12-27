from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import polars as pl

from uniinfo_editor.commands import auto_scan, cli_group


class LoadTest(TestCase):
    @patch.dict(auto_scan, clear=True)
    def test_failed_load_keeps_dump_target(self):
        for exists in (True, False):
            with self.subTest(exists=exists), TemporaryDirectory() as tmp:
                source = Path(tmp) / 'source.csv'
                source.write_bytes(b'id,name\n1,Original\n')
                target = Path(tmp) / 'other.csv'
                if exists:
                    target.touch()

                tui = SimpleNamespace(csv=None, encoding=None, df=None)
                cli_group.main(['load', str(source)], obj=tui, standalone_mode=False)
                encoding = tui.encoding
                tui.df = pl.DataFrame({'id': [1], 'name': ['Edited']})
                cli_group.main(['load', str(target)], obj=tui, standalone_mode=False)
                cli_group.main(['dump'], obj=tui, standalone_mode=False)

                self.assertEqual(target.exists(), exists)
                if exists:
                    self.assertEqual(target.read_bytes(), b'')
                self.assertEqual(source.read_bytes(), b'id,name\n1,Edited\n')
                self.assertEqual(tui.csv, source)
                self.assertEqual(tui.encoding, encoding)
