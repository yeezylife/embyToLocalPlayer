import os
import stat
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import update  # noqa: E402

ROOT = 'embyToLocalPlayer-main/'


def _source_entries(**overrides):
    entries = {
        ROOT: b'',
        ROOT + 'embyToLocalPlayer.py': b'new main\n',
        ROOT + 'embyToLocalPlayer_config.ini': b'[new]\nk = v\n',
        ROOT + 'embyToLocalPlayer_debug.bat': b'@echo new\n',
        ROOT + 'utils/update.py': b'new updater\n',
        ROOT + 'utils/others/etlp_run.command': b'mac launcher\n',
        ROOT + 'utils/others/etlp_sync_bgm_trakt.lua': b'lua\n',
        ROOT + 'embyBangumi/embyBangumi_config.ini': b'[bangumi]\nnew = 1\n',
        ROOT + 'tests/test_update.py': b'tests\n',
        ROOT + 'README.md': b'readme\n',
    }
    entries.update(overrides)
    return entries


class UnpackUpdateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cwd = os.path.join(self._tmp.name, 'install')
        os.makedirs(self.cwd)
        self.zip_path = os.path.join(self.cwd, 'embyToLocalPlayer.zip')

    def _write_zip(self, entries):
        items = entries.items() if isinstance(entries, dict) else entries
        with zipfile.ZipFile(self.zip_path, 'w') as z:
            for name, data in items:
                z.writestr(name, data)

    def _install(self, rel, data):
        path = os.path.join(self.cwd, *rel.split('/'))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(data)
        return path

    def _read(self, rel):
        with open(os.path.join(self.cwd, *rel.split('/')), 'rb') as f:
            return f.read()

    def _exists(self, rel):
        return os.path.lexists(os.path.join(self.cwd, *rel.split('/')))

    def _tree(self):
        found = {}
        for dirpath, _dirs, files in os.walk(self.cwd):
            for name in files:
                path = os.path.join(dirpath, name)
                if os.path.islink(path):
                    found[os.path.relpath(path, self.cwd)] = b'<symlink>'
                    continue
                with open(path, 'rb') as f:
                    found[os.path.relpath(path, self.cwd)] = f.read()
        return found

    def test_update_url_is_main_source_archive_not_release(self):
        # fork 没有 Release，releases/latest/download 必然 404。
        self.assertEqual(
            update.UPDATE_URL,
            'https://github.com/yeezylife/embyToLocalPlayer'
            '/archive/refs/heads/main.zip')

    def test_final_directory_keeps_only_whitelist_and_local_config(self):
        # 模拟上次全量解压 + 旧版生成的 example/diff + 过期 utils 模块。
        self._install('embyToLocalPlayer_config.ini', b'[mine]\nk = mine\n')
        self._install('embyToLocalPlayer.py', b'old main\n')
        self._install('embyToLocalPlayer_example.ini', b'[example]\n')
        self._install('embyToLocalPlayer_diff.ini', b'[diff]\n')
        self._install('README.md', b'old readme\n')
        self._install('LICENSE', b'license\n')
        self._install('.gitignore', b'ignore\n')
        self._install('tests/test_old.py', b'old tests\n')
        self._install('embyBangumi/embyBangumi_config.ini', b'[bangumi]\nmine = 1\n')
        self._install('embyDouban/embyDouban.user.js', b'js\n')
        self._install('user_script/embyToLocalPlayer.user.js', b'js\n')
        self._install('utils/stale_module.py', b'stale\n')
        self._install('utils/__pycache__/stale.cpython-315.pyc', b'pyc\n')
        self._install('utils/others/etlp_run.command', b'old mac launcher\n')
        self._write_zip(_source_entries())

        errors = update.unpack_update(self.zip_path, self.cwd, is_nt=True)

        self.assertEqual(errors, [])
        self.assertEqual(sorted(os.listdir(self.cwd)), [
            'embyToLocalPlayer.py', 'embyToLocalPlayer_config.ini',
            'embyToLocalPlayer_debug.bat', 'utils'])
        self.assertEqual(self._read('embyToLocalPlayer.py'), b'new main\n')
        self.assertEqual(self._read('utils/update.py'), b'new updater\n')
        self.assertEqual(self._read('embyToLocalPlayer_debug.bat'), b'@echo new\n')
        # 本地配置不被覆盖，也不生成 example/diff，下载的 zip 一并清掉。
        self.assertEqual(self._read('embyToLocalPlayer_config.ini'),
                         b'[mine]\nk = mine\n')
        self.assertFalse(self._exists('embyToLocalPlayer_example.ini'))
        self.assertFalse(self._exists('embyToLocalPlayer_diff.ini'))
        self.assertFalse(self._exists('embyToLocalPlayer.zip'))
        # utils 与新包对齐：过期模块/pycache/mac 启动脚本（Windows）清掉。
        self.assertFalse(self._exists('utils/stale_module.py'))
        self.assertFalse(self._exists('utils/__pycache__'))
        self.assertFalse(self._exists('utils/others/etlp_run.command'))
        self.assertEqual(self._read('utils/others/etlp_sync_bgm_trakt.lua'),
                         b'lua\n')

    def test_local_only_files_are_preserved(self):
        # 名单外的本地独有文件不清理：嵌入式运行时、token、日志、平台配置。
        self._install('embyToLocalPlayer-Windows.ini', b'[mine]\n')
        self._install('python_embed/python.exe', b'python\n')
        self._install('mpv_embed/mpv.exe', b'mpv\n')
        self._install('trakt_token.json', b'{}')
        self._install('log.txt', b'log\n')
        self._write_zip(_source_entries())

        errors = update.unpack_update(self.zip_path, self.cwd, is_nt=True)

        self.assertEqual(errors, [])
        for rel in ('embyToLocalPlayer-Windows.ini', 'python_embed/python.exe',
                    'mpv_embed/mpv.exe', 'trakt_token.json', 'log.txt'):
            self.assertTrue(self._exists(rel), rel)
        # 已有平台配置变体时不另写默认 _config.ini。
        self.assertFalse(self._exists('embyToLocalPlayer_config.ini'))

    def test_default_config_written_only_when_no_local_config(self):
        self._write_zip(_source_entries())
        update.unpack_update(self.zip_path, self.cwd, is_nt=False)
        self.assertEqual(self._read('embyToLocalPlayer_config.ini'),
                         b'[new]\nk = v\n')
        # 非 Windows 保留 mac 启动脚本；非保留清单文件不解压。
        self.assertEqual(self._read('utils/others/etlp_run.command'),
                         b'mac launcher\n')
        self.assertFalse(self._exists('embyBangumi'))
        self.assertFalse(self._exists('tests'))
        self.assertFalse(self._exists('README.md'))

    def test_root_layout_zip_still_unpacks_and_cleans(self):
        self._install('embyToLocalPlayer_config.ini', b'[mine]\n')
        self._install('etlp_run.command', b'old mac launcher\n')
        self._write_zip({
            'embyToLocalPlayer.py': b'new main\n',
            'embyToLocalPlayer_config.ini': b'[new]\nk = v\n',
            'embyToLocalPlayer_debug.bat': b'@echo new\n',
            'utils/update.py': b'new updater\n',
            'etlp_run.command': b'mac launcher\n',
        })
        errors = update.unpack_update(self.zip_path, self.cwd, is_nt=True)
        self.assertEqual(errors, [])
        self.assertEqual(self._read('embyToLocalPlayer.py'), b'new main\n')
        self.assertEqual(self._read('embyToLocalPlayer_config.ini'), b'[mine]\n')
        self.assertFalse(self._exists('etlp_run.command'))

    def test_case_variant_config_entry_does_not_overwrite_user_config(self):
        self._install('embyToLocalPlayer_config.ini', b'[mine]\n')
        entries = _source_entries()
        entries[ROOT + 'EmbyToLocalPlayer_CONFIG.ini'] = b'[evil]\n'
        # 非 Windows：大小写变体不在保留清单，不落盘。
        self._write_zip(entries)
        update.unpack_update(self.zip_path, self.cwd, is_nt=False)
        self.assertEqual(self._read('embyToLocalPlayer_config.ini'), b'[mine]\n')
        self.assertFalse(self._exists('EmbyToLocalPlayer_CONFIG.ini'))
        # Windows：与正牌 config 大小写重复，整包在写任何文件前被拒绝。
        self._assert_rejected_untouched(entries, is_nt=True)

    def test_dev_checkout_skips_cleanup(self):
        self._install('embyToLocalPlayer_config.ini', b'[mine]\n')
        self._install('.git/HEAD', b'ref: refs/heads/main\n')
        self._install('tests/test_keep.py', b'keep\n')
        self._write_zip(_source_entries())
        errors = update.unpack_update(self.zip_path, self.cwd, is_nt=False)
        self.assertEqual(errors, [])
        self.assertTrue(self._exists('tests/test_keep.py'))
        self.assertTrue(self._exists('embyToLocalPlayer.zip'))
        self.assertEqual(self._read('embyToLocalPlayer.py'), b'new main\n')

    def test_symlinked_obsolete_dir_removes_link_not_target(self):
        outside = os.path.join(self._tmp.name, 'outside')
        os.makedirs(outside)
        with open(os.path.join(outside, 'precious.txt'), 'wb') as f:
            f.write(b'precious\n')
        self._install('embyToLocalPlayer_config.ini', b'[mine]\n')
        try:
            os.symlink(outside, os.path.join(self.cwd, 'tests'))
            os.symlink(outside, os.path.join(self.cwd, 'utils_link'))
            os.makedirs(os.path.join(self.cwd, 'utils'))
            os.symlink(outside, os.path.join(self.cwd, 'utils', 'stale_link'))
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        self._write_zip(_source_entries())
        errors = update.unpack_update(self.zip_path, self.cwd, is_nt=False)
        self.assertEqual(errors, [])
        self.assertFalse(self._exists('tests'))
        self.assertFalse(self._exists('utils/stale_link'))
        # 名单外的链接与链接目标都不动。
        self.assertTrue(self._exists('utils_link'))
        with open(os.path.join(outside, 'precious.txt'), 'rb') as f:
            self.assertEqual(f.read(), b'precious\n')

    def test_readonly_obsolete_tree_is_cleaned(self):
        self._install('embyToLocalPlayer_config.ini', b'[mine]\n')
        locked = self._install('tests/sub/test_locked.py', b'locked\n')
        os.chmod(locked, stat.S_IRUSR)
        os.chmod(os.path.dirname(locked), stat.S_IRUSR | stat.S_IXUSR)
        os.chmod(os.path.join(self.cwd, 'tests'), stat.S_IRUSR | stat.S_IXUSR)
        def _restore():
            for dirpath, _dirs, _files in os.walk(self.cwd):
                try:
                    os.chmod(dirpath, stat.S_IRWXU)
                except OSError:
                    pass
        self.addCleanup(_restore)
        self._write_zip(_source_entries())
        errors = update.unpack_update(self.zip_path, self.cwd, is_nt=False)
        self.assertEqual(errors, [])
        self.assertFalse(self._exists('tests'))

    def test_cleanup_failure_is_reported_not_raised(self):
        self._install('embyToLocalPlayer_config.ini', b'[mine]\n')
        self._install('README.md', b'readme\n')
        self._install('LICENSE', b'license\n')
        self._write_zip(_source_entries())
        real_unlink = os.unlink

        def flaky_unlink(path, *args, **kwargs):
            if os.path.basename(path) == 'README.md':
                raise PermissionError('file in use')
            return real_unlink(path, *args, **kwargs)

        with mock.patch('os.unlink', flaky_unlink), \
                mock.patch('os.chmod', side_effect=PermissionError('no')):
            errors = update.unpack_update(self.zip_path, self.cwd, is_nt=False)
        # 更新本身完成，其余清理照常，只有失败项被报告。
        self.assertEqual(len(errors), 1)
        self.assertIn('README.md', errors[0])
        self.assertEqual(self._read('embyToLocalPlayer.py'), b'new main\n')
        self.assertFalse(self._exists('LICENSE'))
        self.assertTrue(self._exists('README.md'))

    def _assert_rejected_untouched(self, entries, is_nt=False):
        self._install('embyToLocalPlayer.py', b'old main\n')
        self._install('tests/test_old.py', b'old tests\n')
        self._write_zip(entries)
        before = self._tree()
        with self.assertRaises(ValueError):
            update.unpack_update(self.zip_path, self.cwd, is_nt=is_nt)
        # 包被拒时不写不删，旧文件与 zip 都原样保留。
        self.assertEqual(self._tree(), before)

    def test_missing_config_rejected_before_writing(self):
        entries = _source_entries()
        del entries[ROOT + 'embyToLocalPlayer_config.ini']
        self._assert_rejected_untouched(entries)

    def test_missing_required_entries_rejected_before_writing(self):
        for rel in ('embyToLocalPlayer.py', 'embyToLocalPlayer_debug.bat',
                    'utils/update.py'):
            with self.subTest(rel=rel):
                entries = _source_entries()
                del entries[ROOT + rel]
                self._assert_rejected_untouched(entries)

    def test_ambiguous_config_layout_rejected_before_writing(self):
        entries = _source_entries()
        entries['embyToLocalPlayer_config.ini'] = b'[other]\n'
        self._assert_rejected_untouched(entries)

    def test_entry_outside_archive_root_rejected_before_writing(self):
        entries = _source_entries()
        entries['elsewhere/evil.py'] = b'evil\n'
        self._assert_rejected_untouched(entries)

    def test_unsafe_paths_rejected_before_writing(self):
        for bad in ('../evil.py', 'utils/../../evil.py', '..\\evil.py',
                    'C:/evil.py', 'utils//evil.py', './evil.py'):
            with self.subTest(bad=bad):
                entries = _source_entries()
                entries[ROOT + bad] = b'evil\n'
                self._assert_rejected_untouched(entries)
                self.assertFalse(os.path.exists(
                    os.path.join(self._tmp.name, 'evil.py')))

    def test_duplicate_entries_rejected_before_writing(self):
        entries = list(_source_entries().items())
        entries.append((ROOT + 'embyToLocalPlayer.py', b'again\n'))
        self._assert_rejected_untouched(entries)

    def test_case_duplicate_entries_rejected_on_windows(self):
        entries = _source_entries()
        entries[ROOT + 'Utils/Update.py'] = b'case twin\n'
        self._assert_rejected_untouched(entries, is_nt=True)

    def test_corrupt_entry_rejected_before_writing(self):
        self._install('embyToLocalPlayer.py', b'old main\n')
        entries = _source_entries()
        entries[ROOT + 'utils/payload.txt'] = b'unique-payload-marker'
        with zipfile.ZipFile(self.zip_path, 'w', zipfile.ZIP_STORED) as z:
            for name, data in entries.items():
                z.writestr(name, data)
        with open(self.zip_path, 'r+b') as f:
            blob = f.read()
            at = blob.index(b'unique-payload-marker')
            f.seek(at)
            f.write(b'X')
        before = self._tree()
        with self.assertRaises(ValueError):
            update.unpack_update(self.zip_path, self.cwd, is_nt=False)
        self.assertEqual(self._tree(), before)


class LauncherExeTest(UnpackUpdateTest):
    def test_exe_in_archive_extracted_any_case(self):
        self._install('embyToLocalPlayer_config.ini', b'[old]\n')
        entries = _source_entries(**{
            ROOT + 'EmbyToLocalPlayer.EXE': b'new exe'})
        self._write_zip(entries)
        update.unpack_update(self.zip_path, self.cwd, is_nt=True)
        self.assertEqual(self._read('EmbyToLocalPlayer.EXE'), b'new exe')

    def test_local_exe_kept_when_archive_has_none(self):
        self._install('embyToLocalPlayer_config.ini', b'[old]\n')
        self._install('embyToLocalPlayer.exe', b'my exe')
        self._write_zip(_source_entries())
        update.unpack_update(self.zip_path, self.cwd, is_nt=True)
        self.assertEqual(self._read('embyToLocalPlayer.exe'), b'my exe')


class MainTest(unittest.TestCase):
    def test_main_downloads_unpacks_and_cleans_without_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            ini_old = os.path.join(tmp, 'embyToLocalPlayer_config.ini')
            with open(ini_old, 'wb') as f:
                f.write(b'[sect]\nold_key = 1\n')
            with open(os.path.join(tmp, 'README.md'), 'wb') as f:
                f.write(b'old readme\n')
            calls = []

            def fake_download(url, save_path, timeout):
                calls.append((url, save_path, timeout))
                with zipfile.ZipFile(save_path, 'w') as z:
                    for name, data in _source_entries().items():
                        z.writestr(name, data)

            with mock.patch.object(update, 'requests_urllib', fake_download), \
                    mock.patch.object(update.configs, 'cwd', tmp):
                update.main()

            self.assertEqual(calls, [(update.UPDATE_URL,
                                      os.path.join(tmp, 'embyToLocalPlayer.zip'),
                                      60)])
            self.assertEqual(sorted(os.listdir(tmp)), [
                'embyToLocalPlayer.py', 'embyToLocalPlayer_config.ini',
                'embyToLocalPlayer_debug.bat', 'utils'])
            with open(ini_old, 'rb') as f:
                self.assertEqual(f.read(), b'[sect]\nold_key = 1\n')


if __name__ == '__main__':
    unittest.main()
