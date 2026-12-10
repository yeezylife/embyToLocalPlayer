import os
import sys
import tempfile
import unittest
from configparser import ConfigParser

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.configs import MyLogger, RotatingLogFile, configs  # noqa: E402
from utils.tools import compare_version, match_version_range  # noqa: E402


class LogRotationTest(unittest.TestCase):
    def test_rotates_and_caps_files(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'etlp.log')
            log = RotatingLogFile(path, max_bytes=1000, max_files=3)
            try:
                for tag in 'ABCDE':
                    log.write(tag + 'x' * 600)
            finally:
                log.close()
            self.assertTrue(os.path.exists(path))
            self.assertTrue(os.path.exists(path + '.1'))
            self.assertTrue(os.path.exists(path + '.2'))
            self.assertFalse(os.path.exists(path + '.3'))
            with open(path, encoding='utf-8') as file:
                self.assertTrue(file.read().startswith('E'))


class MaskTest(unittest.TestCase):
    def test_account_names_are_masked(self):
        old_mix, old_raw = MyLogger.need_mix, configs.raw
        raw = ConfigParser()
        raw.read_dict({'bangumi': {'username': 'alice'},
                       'trakt': {'user_name': 'bob'}})
        MyLogger.need_mix = True
        try:
            configs.raw = raw
            masked = ' '.join(MyLogger.mix_args_str('alice', 'bob'))
            self.assertNotIn('alice', masked)
            self.assertNotIn('bob', masked)
        finally:
            configs.raw = old_raw
            MyLogger.need_mix = old_mix


class VersionRangeTest(unittest.TestCase):
    def test_inclusive_bounds(self):
        self.assertTrue(match_version_range('4.7.0.0', '4.6.7.0-4.7.14.0'))
        self.assertTrue(match_version_range('4.7.14.0', '4.6.7.0-4.7.14.0'))
        self.assertFalse(match_version_range('4.8.0.0', '4.6.7.0-4.7.14.0'))

    def test_suffix_and_malformed_ranges_do_not_raise(self):
        self.assertTrue(match_version_range('4.7.0.0-beta', '4.6.7.0-4.7.14.0'))
        self.assertFalse(match_version_range('4.7', 'not-a-range'))
        self.assertEqual(compare_version('4.8', '4.8.0.0'), '=')


if __name__ == '__main__':
    unittest.main()
