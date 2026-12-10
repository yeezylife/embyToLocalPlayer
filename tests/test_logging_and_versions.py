import os
import sys
import tempfile
import unittest
from configparser import ConfigParser
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import tools  # noqa: E402
from utils.configs import (MyLogger, RotatingLogFile, configs,  # noqa: E402
                           mask_sensitive_text)
from utils.tools import compare_version, match_version_range  # noqa: E402


def _make_stdout(folder):
    """走真实 Stdout.__init__（mock mini_conf/raw_stdout），返回
    (stdout, raw_capture, log_path, cleanup)。"""
    import io
    from utils import configs as configs_module
    log_path = os.path.join(folder, 'stdout.log')

    class _FakeConf:
        def get(self, *args, **kwargs):
            return log_path

    old_mini, old_raw = configs_module.mini_conf, configs_module.raw_stdout
    old_mix = MyLogger.need_mix
    raw = io.StringIO()
    configs_module.mini_conf = lambda: _FakeConf()
    configs_module.raw_stdout = raw
    MyLogger.need_mix = False
    try:
        stdout = configs_module.Stdout()
    finally:
        configs_module.mini_conf = old_mini

    def cleanup():
        getattr(stdout, 'close', stdout.flush)()
        if stdout.log_file:
            stdout.log_file.close()
        configs_module.raw_stdout = old_raw
        MyLogger.need_mix = old_mix

    return stdout, raw, log_path, cleanup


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


    def test_rotation_failure_keeps_history_and_never_raises(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'etlp.log')
            log = RotatingLogFile(path, max_bytes=10, max_files=3)
            try:
                log.write('history-data')
                with mock.patch('utils.configs.os.replace',
                                side_effect=OSError('locked')):
                    log.write('more')  # 触发轮转但失败：append 续写，不截断
                log.write('even-more')
            finally:
                log.close()
            with open(path, encoding='utf-8') as file:
                content = file.read()
            self.assertIn('history-data', content)
            self.assertIn('even-more', content)

    def test_write_failure_never_raises(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'etlp.log')
            log = RotatingLogFile(path, max_bytes=1000, max_files=3)
            try:
                log.file.close()  # 模拟文件被外部关闭
                log.write('after-close')
            finally:
                log.close()
            with open(path, encoding='utf-8') as file:
                self.assertIn('after-close', file.read())

    def test_flush_failure_does_not_duplicate_line(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'etlp.log')
            log = RotatingLogFile(path, max_bytes=1000, max_files=3)
            try:
                real_file = log.file

                class FlushFails:
                    """write 真落盘、flush 抛错。"""

                    def __init__(self, real):
                        self.real = real
                        self.closed = False

                    def write(self, text):
                        self.real.write(text)
                        self.real.flush()

                    def flush(self):
                        raise OSError('disk full')

                    def close(self):
                        self.closed = True

                log.file = FlushFails(real_file)
                log.write('only-once\n')
                real_file.close()
                log.write('next-line\n')  # 失败后重开 append
            finally:
                log.close()
            with open(path, encoding='utf-8') as file:
                content = file.read()
            self.assertEqual(content.count('only-once'), 1)
            self.assertEqual(content.count('next-line'), 1)

    def test_partial_write_failure_does_not_duplicate(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'etlp.log')
            log = RotatingLogFile(path, max_bytes=1000, max_files=3)
            try:
                real_file = log.file

                class PartialWriteFails:
                    """先落盘一部分再抛错。"""

                    def __init__(self, real):
                        self.real = real
                        self.closed = False

                    def write(self, text):
                        self.real.write(text[:5])
                        self.real.flush()
                        raise OSError('disk full')

                    def flush(self):
                        pass

                    def close(self):
                        self.closed = True

                log.file = PartialWriteFails(real_file)
                log.write('hello-world-line\n')
                real_file.close()
                log.write('next-line\n')
            finally:
                log.close()
            with open(path, encoding='utf-8') as file:
                content = file.read()
            self.assertEqual(content, 'hellonext-line\n')

    def test_write_after_close_does_not_revive(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'etlp.log')
            log = RotatingLogFile(path, max_bytes=1000, max_files=3)
            log.write('before-close\n')
            log.close()
            log.write('after-close\n')
            log.flush()
            with open(path, encoding='utf-8') as file:
                self.assertEqual(file.read(), 'before-close\n')

    def test_null_byte_path_never_raises(self):
        log = RotatingLogFile('bad\x00path/etlp.log')
        log.write('dropped\n')
        log.flush()
        log.close()
        log.write('still-dropped\n')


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


    def test_empty_and_short_secrets_are_skipped(self):
        old = (MyLogger.api_key, MyLogger.netloc, configs.raw)
        raw = ConfigParser()
        raw.read_dict({'bangumi': {'username': 'an'}, 'trakt': {'user_name': ''}})
        try:
            MyLogger.api_key = ''
            MyLogger.netloc = ''
            configs.raw = raw
            self.assertEqual(MyLogger.mix_args_str('banana'), ['banana'])
        finally:
            MyLogger.api_key, MyLogger.netloc, configs.raw = old

    def test_short_api_key_is_masked_at_boundaries_only(self):
        old = (MyLogger.api_key, MyLogger.netloc, MyLogger.netloc_replace,
               configs.raw)
        raw = ConfigParser()
        raw.read_dict({'bangumi': {'username': ''}, 'trakt': {'user_name': ''}})
        try:
            MyLogger.api_key = 'ab'
            MyLogger.netloc = ''
            configs.raw = raw
            self.assertEqual(
                MyLogger.mix_args_str('api_key=ab&x=1 about ab'),
                ['api_key=_hide_api_key_&x=1 about _hide_api_key_'])
        finally:
            (MyLogger.api_key, MyLogger.netloc,
             MyLogger.netloc_replace, configs.raw) = old

    def test_username_and_netloc_masked_case_insensitively(self):
        old = (MyLogger.api_key, MyLogger.netloc, MyLogger.netloc_replace,
               configs.raw)
        raw = ConfigParser()
        raw.read_dict({'bangumi': {'username': 'Alice'},
                       'trakt': {'user_name': ''}})
        try:
            MyLogger.api_key = ''
            MyLogger.netloc = 'Example.COM:8096'
            MyLogger.netloc_replace = '_mix_netloc_'
            configs.raw = raw
            masked = MyLogger.mix_args_str(
                '/home/alice/x ALICE http://example.com:8096/y')[0]
            self.assertNotIn('alice', masked.lower())
            self.assertNotIn('example.com', masked.lower())
            self.assertIn('_hide_user_', masked)
            self.assertIn('_mix_netloc_', masked)
        finally:
            (MyLogger.api_key, MyLogger.netloc,
             MyLogger.netloc_replace, configs.raw) = old

    def test_username_masking_respects_boundaries(self):
        old = (MyLogger.api_key, MyLogger.netloc, configs.raw)
        raw = ConfigParser()
        raw.read_dict({'bangumi': {'username': 'alice'},
                       'trakt': {'user_name': ''}})
        try:
            MyLogger.api_key = ''
            MyLogger.netloc = ''
            configs.raw = raw
            masked = MyLogger.mix_args_str(
                'malice alice2 /home/alice/x alice@example.com')[0]
            self.assertIn('malice', masked)
            self.assertIn('alice2', masked)
            self.assertNotIn('/home/alice/', masked)
            self.assertNotIn('alice@example.com', masked)
        finally:
            MyLogger.api_key, MyLogger.netloc, configs.raw = old

    def test_url_userinfo_is_masked(self):
        masked = MyLogger.mix_args_str(
            'GET http://alice:secretpw@example.com:8096/x failed')[0]
        self.assertNotIn('secretpw', masked)
        self.assertNotIn('alice:', masked)
        self.assertIn('_hide_userinfo_@example.com', masked)


class TranslatePathTest(unittest.TestCase):
    def setUp(self):
        self._old_raw = configs.raw

    def tearDown(self):
        configs.raw = self._old_raw

    def _set_rules(self, src, dst):
        raw = ConfigParser()
        raw.read_dict({'dev': {'path_check': 'no'}, 'src': src, 'dst': dst})
        configs.raw = raw

    def test_prefix_must_be_at_path_boundary(self):
        self._set_rules({'a': '/media'}, {'a': '/mnt'})
        self.assertEqual(tools.translate_path_by_ini('/media2/movie.mkv'),
                         '/media2/movie.mkv')
        self.assertEqual(tools.translate_path_by_ini('/media/movie.mkv'),
                         '/mnt/movie.mkv')

    def test_missing_dst_skips_rule(self):
        self._set_rules({'a': '/media'}, {'b': '/mnt'})
        self.assertEqual(tools.translate_path_by_ini('/media/movie.mkv'),
                         '/media/movie.mkv')

    def test_trailing_slash_combinations(self):
        for src, dst in (('/media', '/mnt'), ('/media/', '/mnt'),
                         ('/media', '/mnt/'), ('/media/', '/mnt/')):
            with self.subTest(src=src, dst=dst):
                self._set_rules({'a': src}, {'a': dst})
                self.assertEqual(
                    tools.translate_path_by_ini('/media/movie.mkv'),
                    '/mnt/movie.mkv')
                self.assertEqual(
                    tools.translate_path_by_ini('/media/sub/movie.mkv'),
                    '/mnt/sub/movie.mkv')

    def test_exact_prefix_and_root_dst(self):
        self._set_rules({'a': '/media/'}, {'a': '/mnt'})
        self.assertEqual(tools.translate_path_by_ini('/media'), '/media')
        self._set_rules({'a': '/media'}, {'a': '/'})
        self.assertEqual(tools.translate_path_by_ini('/media/movie.mkv'),
                         '/movie.mkv')


class VersionRangeTest(unittest.TestCase):
    def test_inclusive_bounds(self):
        self.assertTrue(match_version_range('4.7.0.0', '4.6.7.0-4.7.14.0'))
        self.assertTrue(match_version_range('4.7.14.0', '4.6.7.0-4.7.14.0'))
        self.assertFalse(match_version_range('4.8.0.0', '4.6.7.0-4.7.14.0'))

    def test_suffix_and_malformed_ranges_do_not_raise(self):
        self.assertTrue(match_version_range('4.7.0.0-beta', '4.6.7.0-4.7.14.0'))
        self.assertFalse(match_version_range('4.7', 'not-a-range'))
        self.assertEqual(compare_version('4.8', '4.8.0.0'), '=')

    def test_leading_digits_of_each_part_are_used(self):
        self.assertEqual(compare_version('4.8rc1', '4.8'), '=')
        self.assertEqual(compare_version('4.7.14.1-beta', '4.7.14.1'), '=')
        self.assertFalse(match_version_range('4.7.14.1-beta', '4.6.7.0-4.7.14.0'))


class FourthReviewLoggingTest(unittest.TestCase):
    """第四轮审查修复的回归测试（旧代码上应失败）。"""

    def test_masking_bot_plex_userinfo_variants(self):
        cases = [
            ('GET https://api.telegram.org/bot123456:AAsecret/sendMessage',
             'AAsecret'),
            ('http://plex:32400/:/timeline?X-Plex-Token=plextoken&x=1',
             'plextoken'),
            ('http://user:pass@word@example.com/x', 'pass@word'),
            ('http://user:pa ss@example.com/x', 'pa ss'),
            ('//user:secretpw@example.com/x', 'secretpw'),
            ('dl_proxy: user:secretpw@proxy.example:8080', 'secretpw'),
            ('Authorization: Bearer bearertoken', 'bearertoken'),
            ('api_key=embykey&x=1', 'embykey'),
        ]
        for text, secret in cases:
            with self.subTest(text=text):
                masked = MyLogger.mix_args_str(text)[0]
                self.assertNotIn(secret, masked)

    def test_stdout_line_buffering_prevents_interleave(self):
        import threading
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = _make_stdout(folder)
            stdout._PARTIAL_FLUSH_SEC = None  # 隔离定时器，只测行缓冲
            try:
                done = threading.Event()

                def writer_a():
                    stdout.write('AAA')
                    done.wait(2)
                    stdout.write('\n')

                thread = threading.Thread(target=writer_a)
                thread.start()
                for _ in range(100):
                    if stdout._buffers:
                        break
                    threading.Event().wait(0.01)
                stdout.write('BBB\n')
                done.set()
                thread.join(2)
                stdout.flush()
            finally:
                cleanup()
            with open(log_path, encoding='utf-8') as file:
                self.assertEqual(file.read(), 'BBB\nAAA\n')
            self.assertEqual(raw.getvalue(), 'BBB\nAAA\n')

    def test_rotating_log_newline_bytes_exact(self):
        # Linux 上旧代码也产出 LF，只看文件内容区分不了；断言
        # open 以 newline='' 打开（关平台换行翻译）才跨平台有效。
        from utils import configs as configs_module
        real_open = open
        calls = []

        def recording_open(*args, **kwargs):
            calls.append(kwargs)
            return real_open(*args, **kwargs)

        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'etlp.log')
            with mock.patch.object(configs_module, 'open', recording_open):
                log = RotatingLogFile(path, max_bytes=1000, max_files=3)
                try:
                    log.write('a\nb\n')
                    self.assertEqual(log.written, 4)
                finally:
                    log.close()
            self.assertTrue(calls)
            self.assertTrue(all(kw.get('newline') == '' for kw in calls))
            with open(path, 'rb') as file:
                self.assertEqual(file.read(), b'a\nb\n')

    def test_real_file_close_flushes_without_duplicate(self):
        # wrapper 的 close 真关真实文件（flush 残余缓冲），验证
        # flush 失败后不整条重写、真实 close 语义下也不重复。
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'etlp.log')
            log = RotatingLogFile(path, max_bytes=1000, max_files=3)
            try:
                real_file = log.file

                class FlushFailsRealClose:
                    def __init__(self, real):
                        self.real = real
                        self.closed = False

                    def write(self, text):
                        return self.real.write(text)  # 只进缓冲

                    def flush(self):
                        raise OSError('disk full')

                    def close(self):
                        self.closed = True
                        self.real.close()  # 真实 close 会 flush 残余

                log.file = FlushFailsRealClose(real_file)
                log.write('only-once\n')
                log.write('next-line\n')
            finally:
                log.close()
            with open(path, encoding='utf-8') as file:
                content = file.read()
            self.assertEqual(content.count('only-once'), 1)
            self.assertEqual(content.count('next-line'), 1)

    def test_logger_level_follows_configs_update(self):
        from utils.configs import LOG_LEVELS
        logger = MyLogger()
        old_level = configs.log_level
        try:
            configs.log_level = LOG_LEVELS['ERROR']
            self.assertEqual(logger.level, LOG_LEVELS['ERROR'])
            configs.log_level = LOG_LEVELS['DEBUG']
            self.assertEqual(logger.level, LOG_LEVELS['DEBUG'])
        finally:
            configs.log_level = old_level

    def test_configs_update_refreshes_log_level(self):
        from utils.configs import LOG_LEVELS
        old = (configs.path, configs.raw, configs.log_level,
               configs.sys_proxy, configs.dl_proxy, configs.script_proxy,
               configs.player_proxy)
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'test.ini')
            with open(path, 'w', encoding='utf-8') as file:
                file.write('[dev]\nlog_level = DEBUG\n'
                           'use_system_proxy = no\n')
            try:
                configs.path = path
                configs.update()
                self.assertEqual(configs.log_level, LOG_LEVELS['DEBUG'])
            finally:
                (configs.path, configs.raw, configs.log_level,
                 configs.sys_proxy, configs.dl_proxy,
                 configs.script_proxy, configs.player_proxy) = old

    def test_system_proxy_print_is_masked(self):
        import io
        from contextlib import redirect_stdout
        from utils.configs import Configs
        fake = object.__new__(Configs)
        raw = ConfigParser()
        raw.read_dict({'dev': {'use_system_proxy': 'yes'}})
        fake.raw = raw
        output = io.StringIO()
        with mock.patch('urllib.request.getproxies', return_value={
                'http': 'http://user:secretpw@proxy.example:8080'}), \
                redirect_stdout(output):
            proxy = fake._get_sys_proxy()
        self.assertEqual(proxy, 'user:secretpw@proxy.example:8080')
        self.assertNotIn('secretpw', output.getvalue())

    def test_fork_restart_parent_is_noop_and_child_restarts(self):
        # 父进程直调不能多起打印线程/换队列（旧测试正是这么污染
        # 后续测试的）；真 fork 后子进程才换队列、重置日志文件。
        import threading
        old_queue = MyLogger._log_queue
        before = threading.active_count()
        MyLogger._restart_after_fork()
        self.assertIs(MyLogger._log_queue, old_queue)
        self.assertEqual(threading.active_count(), before)
        if not hasattr(os, 'fork'):
            self.skipTest('no os.fork')
        with tempfile.TemporaryDirectory() as folder:
            rotating_path = os.path.join(folder, 'rotating.log')
            rotating = RotatingLogFile(rotating_path, max_bytes=1000)
            rotating.write('parent-line\n')
            rotating.flush()
            stdout, raw, log_path, cleanup = _make_stdout(folder)
            old_stdout = sys.stdout
            sys.stdout = stdout
            read_fd, write_fd = os.pipe()
            try:
                pid = os.fork()
                if pid == 0:  # 子进程：at_fork 已自动重启
                    try:
                        os.close(read_fd)
                        ok = MyLogger._log_queue is not old_queue \
                            and MyLogger._printer_started
                        MyLogger.log('child-log-line')
                        threading.Event().wait(0.3)
                        sys.stdout.write('child-partial')
                        sys.stdout.flush()
                        rotating._reset_after_fork()
                        rotating.write('child-line\n')
                        rotating.close()
                        os.write(write_fd, b'ok' if ok else b'bad')
                    finally:
                        os._exit(0)
                os.close(write_fd)
                _, status = os.waitpid(pid, 0)
                result = os.read(read_fd, 10)
                os.close(read_fd)
            finally:
                sys.stdout = old_stdout
                cleanup()
                rotating.close()
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
            self.assertEqual(result, b'ok')
            with open(log_path, encoding='utf-8') as file:
                content = file.read()
            self.assertIn('child-log-line', content)
            self.assertIn('child-partial', content)
            with open(rotating_path, encoding='utf-8') as file:
                self.assertEqual(file.read(),
                                 'parent-line\nchild-line\n')
            # 父进程队列/打印线程不受子进程影响。
            self.assertIs(MyLogger._log_queue, old_queue)


class FifthReviewLoggingTest(unittest.TestCase):
    """第五轮审查修复的回归测试（旧代码上应失败）。"""

    def test_masking_adjacent_forms(self):
        secret = 'SECRETVAL'
        cases = [
            'user:p@ss@proxy:8080',
            f'user:my pass@proxy:8080',
            f"api_key='{secret}'",
            f'api_key="{secret}"',
            f'X-Plex-Token: {secret}',
            f'password: {secret}',
            f'password: my {secret} phrase',
            f'{{"api_key": "{secret}"}}',
            f"{{'Authorization': 'Bearer {secret}', "
            f"'X-Plex-Token': '{secret}'}}",
            f'token = {secret}',
            f'key={secret} pwd={secret} pass={secret} jwt={secret} '
            f'sig={secret} bearer={secret} accessKey={secret} '
            f'private={secret}',
            f'Authorization: Digest username="u", response="{secret}"',
            f'Authorization: ApiKey {secret}',
            f'authorization=Bearer {secret}&x=1',
            f'X-Emby-Authorization: MediaBrowser Token="{secret}"',
            f'Cookie: foo={secret}; bar=w',
            f'Set-Cookie: id={secret}; Path=/',
            f'https://api.telegram.org/bot123456:AA{secret}',
            f'http://user:pa?ss#{secret}@example.com/x',
            'http://user:' + 'p' * 3000 + '@example.com/x',
            f'dl_proxy: user:p@ss@proxy:8080',
            f'Authorization Bearer {secret}token',
        ]
        for text in cases:
            with self.subTest(text=text[:60]):
                masked = mask_sensitive_text(text)
                self.assertNotIn(secret, masked)
                self.assertNotIn('p@ss', masked)
                self.assertNotIn('my pass', masked)

    def test_masking_does_not_overmask_normal_text(self):
        for text in ('monkey=banana author=someone keyboard=qwerty '
                     'turkey=dinner hockey=game page=2 sort=asc',
                     'Content-Type: application/json',
                     'error: connection refused',
                     'note: alice@example.com',
                     'GET http://example.com/x?page=2&sort=asc',
                     'X-Custom: keep-me'):
            with self.subTest(text=text):
                self.assertEqual(mask_sensitive_text(text), text)

    def test_masking_long_strings_are_not_quadratic(self):
        import time
        for text in ('a.' * 5000, 'x-token-' * 1000, 'a' * 20000,
                     '//' + 'a@' * 5000, 'user:' + 'a@' * 5000):
            start = time.monotonic()
            mask_sensitive_text(text)
            # 旧实现前两串分别约 5.6s/3.7s；阈值宽松防 flaky。
            self.assertLess(time.monotonic() - start, 2.0)

    def test_stdout_progress_and_residual_flush_paths(self):
        import threading
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = _make_stdout(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = None
                # \r 进度立即刷出，不等换行。
                stdout.write('10%\r20%\r')
                self.assertEqual(raw.getvalue(), '10%\r20%\r')
                # 进度点残余：flush() 刷全部（含其他线程半行）。
                done = threading.Event()

                def writer():
                    stdout.write('half-from-thread')
                    done.wait(2)

                thread = threading.Thread(target=writer)
                thread.start()
                for _ in range(100):
                    if len(stdout._buffers) >= 1:
                        break
                    threading.Event().wait(0.01)
                stdout.write('...')
                stdout.flush()
                self.assertIn('half-from-thread', raw.getvalue())
                self.assertIn('...', raw.getvalue())
                done.set()
                thread.join(2)
                # 缓冲上限封顶无界积压。
                stdout._BUFFER_MAX = 16
                stdout.write('x' * 20)
                self.assertIn('x' * 20, raw.getvalue())
                # 死线程残余在下一次 write 时清扫，不泄漏/不拼接。
                dead = threading.Thread(
                    target=lambda: stdout.write('dead-partial'))
                dead.start()
                dead.join(2)
                stdout.write('main-line\n')
                self.assertIn('dead-partial\nmain-line\n', raw.getvalue())
                self.assertEqual(stdout._buffers, {})
            finally:
                cleanup()

    def test_stdout_partial_flush_timer(self):
        import threading
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = _make_stdout(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = 0.05
                stdout.write('.')
                for _ in range(200):
                    if raw.getvalue() == '.':
                        break
                    threading.Event().wait(0.01)
                self.assertEqual(raw.getvalue(), '.')
            finally:
                cleanup()


class SixthReviewLoggingTest(unittest.TestCase):
    """第六轮审查修复的回归测试：按相邻变体族覆盖，旧代码应失败。"""

    SECRET = 'SECRETVAL'

    def assert_masked(self, cases):
        for text in cases:
            with self.subTest(text=text[:70]):
                self.assertNotIn(self.SECRET, mask_sensitive_text(text))

    def test_weak_stem_and_session_name_family(self):
        names = ('pwd2', 'pass2', 'key2', 'sig2', 'pin2', 'sign2',
                 'keys', 'userpwd', 'dbpass', 'xpass', 'masterpwd',
                 'xsign', 'private2', 'xprivate', 'sessid', 'sess_id',
                 'sid', 'phpsessid', 'connect.sid', 'pwdhash',
                 'api%5Fkey')
        self.assert_masked([f'{n}={self.SECRET}' for n in names])
        self.assert_masked([f'X-{n}: {self.SECRET}' for n in
                            ('Pwd2', 'Key2', 'Pass2', 'Sig2')])
        self.assert_masked([f'xpass: {self.SECRET}',
                            f'x|pass={self.SECRET}'])

    def test_sensitive_name_judgment_family(self):
        from utils.configs import is_sensitive_header_name
        for name in ('x|pass', 'X-Pwd2', 'connect.sid', 'Authorisation',
                     'X-Authorization2', 'secretary-token',
                     'tokenizer-secret', 'monkey-key', 'authentication',
                     'oauth', 'authid', 'xauth'):
            with self.subTest(name=name):
                self.assertTrue(is_sensitive_header_name(name), name)
        for name in ('WWW-Authenticate', 'Authenticate', 'X-Token-Count',
                     'Signature-Algorithm', 'Public-Key', 'X-Public-Key',
                     'secretary', 'tokenizer', 'monkey', 'author',
                     'keyboard', 'compass', 'design', 'shipping',
                     'footprint', 'session-count', 'key-length'):
            with self.subTest(name=name):
                self.assertFalse(is_sensitive_header_name(name), name)

    def test_userinfo_host_family(self):
        hosts = ('münchen.de', '例子.测试', '%65xample.com',
                 '[fe80::1%25eth0]', 'host:12345678901234567',
                 'host:8080_abc', 'example.com')
        self.assert_masked([f'http://user:{self.SECRET}@{h}/x'
                            for h in hosts])
        self.assert_masked([
            f'http://user:{self.SECRET}@host\\path',
            f'http://user:{self.SECRET}@host|path',
            f'http://user:{self.SECRET}@host&x=1',
            f'user: {self.SECRET}@host',
            f'/user:{self.SECRET}@host/x',
            f':user:{self.SECRET}@host',
            f'user:my pass@proxy:8080',
            f'error: something user:{self.SECRET}@host.example',
            f'dl_proxy: user:{self.SECRET}@proxy.example:8080',
        ])

    def test_delimiter_and_repr_family(self):
        s = self.SECRET
        self.assert_masked([
            f"{{b'X-Api-Key': b'{s}'}}", f"token=b'{s}'",
            f'token=rb"{s}"', f'api_key         = {s}',
            f'token=          {s}', f'"api_key":\n  "{s}"',
            f'api_key[]={s}', f'token[0]={s}', f'auth[token]={s}',
            f'foo[token]={s}', f'<api_key>{s}</api_key>',
            f'<token type="x">{s}</token>', f'token => {s}',
            f'token -> {s}', f'X-Api-Key {s}', f'api_key：{s}',
            f'token%3D{s}', f'token%3d{s}', f'ａｐｉ＿ｋｅｙ={s}',
        ])

    def test_value_truncation_family(self):
        s = self.SECRET
        self.assert_masked([
            f'token=abc;{s}', f'password=abc,{s}',
            f'password=abc {s}', f'cookie=abc}}{s}',
            f'password: "abc" {s}', f'token="abc"{s}',
            f'token=<{s}>', f'token=_hide{s}', f'token=[{s}]',
            f'secret=abc {s}', f'X-Plex-Token: abc {s}',
        ])
        # 占位符本身不重复遮、正常参数不被吞（& 分隔）。
        self.assertEqual(mask_sensitive_text('token=_hide_&x=1'),
                         'token=_hide_&x=1')
        self.assertIn('x=1', mask_sensitive_text(
            f'password={s}&x=1'))

    def test_bot_bearer_jwt_path_family(self):
        s = self.SECRET
        self.assert_masked([
            f'/BOT123456789:AA{s}/send', f'/Bot123456789:AA{s}',
            f'/bot123456789%3AAA{s}', f'Bearer abc123',
            f'Bearer abc$def{s}', f'Bearer\n{s}VAL',
            f'Basic dXNlcjpwYXNz{s}',
            'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.'
            'SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c',
            f'/token/{s}/', f'/api-key/{s}', f'/auth/{s}/x',
        ])

    def test_overmask_family(self):
        for text in ('secretary=alice tokenizer=bert',
                     'meeting 12:30@cafe', 'ratio a:b@c',
                     'path /botany/page', 'version 12345:abcdef',
                     'note: alice@example.com',
                     'password required', 'Bearer of bad news',
                     'GET /auth/login HTTP/1.1',
                     'Content-Type: application/json'):
            with self.subTest(text=text):
                self.assertEqual(mask_sensitive_text(text), text)

    def test_masking_multi_colon_no_at_not_quadratic(self):
        import json
        import time
        texts = (
            json.dumps({f'k{i}': f'v{i}' for i in range(3000)},
                       separators=(',', ':')),
            'x:y ' * 8000,
            '12:30:45 ' * 4000,
            ''.join(f'X-H{i}:v{i}\n' for i in range(4000)),
            'a@b.co ' * 5000,
            'user:pass@host.example ' * 2000,
        )
        for text in texts:
            start = time.monotonic()
            mask_sensitive_text(text)
            # 旧实现紧凑 JSON 约 2.9s、x:y 约 1.3s；新实现毫秒级，
            # 阈值宽松防 CI 抖动但能抓住二次方。
            self.assertLess(time.monotonic() - start, 1.0)

    def _stdout_with_mix(self, folder):
        stdout, raw, log_path, cleanup = _make_stdout(folder)
        MyLogger.need_mix = True  # _make_stdout 关了打码，这里打开
        return stdout, raw, log_path, cleanup

    def test_stdout_split_credential_never_leaks(self):
        import threading
        s = self.SECRET
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = self._stdout_with_mix(folder)
            try:
                # 定时器分片：tok 先写、静置超时、再写后半段。
                stdout._PARTIAL_FLUSH_SEC = 0.05
                stdout.write('tok')
                threading.Event().wait(0.25)
                self.assertNotIn('tok', raw.getvalue())
                stdout.write(f'en={s}\n')
                # \r 分片。
                stdout._PARTIAL_FLUSH_SEC = None
                stdout.write('tok\r')
                stdout.write(f'en={s}\n')
                # flush() 分片。
                stdout.write(f'token={s[:4]}')
                stdout.flush()
                self.assertNotIn(s[:4], raw.getvalue())
                stdout.write(f'{s[4:]}\n')
                # 跨行值分片。
                stdout.write('"api_key":\n')
                stdout.write(f'"{s}"\n')
                stdout.write('Bearer\n')
                stdout.write(f'{s}\n')
                stdout.flush()
            finally:
                cleanup()
            self.assertNotIn(s, raw.getvalue())
            with open(log_path, encoding='utf-8') as file:
                self.assertNotIn(s, file.read())
            self.assertIn('_hide_', raw.getvalue())

    def test_stdout_buffer_max_split_suppresses_continuation(self):
        s = self.SECRET
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = self._stdout_with_mix(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = None
                stdout._BUFFER_MAX = 16
                stdout.write('token=' + 'A' * 20)
                stdout.write(f'{s}\n')  # 值续段应被抑制丢弃
                stdout.write('after-line\n')
            finally:
                cleanup()
            self.assertNotIn(s, raw.getvalue())
            self.assertIn('after-line', raw.getvalue())

    def test_stdout_timer_is_idle_based(self):
        import threading
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = _make_stdout(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = 0.3
                stdout.write('.')
                threading.Event().wait(0.15)
                stdout.write('.')  # 重置静置计时
                threading.Event().wait(0.15)
                self.assertEqual(raw.getvalue(), '')
                for _ in range(200):
                    if raw.getvalue() == '..':
                        break
                    threading.Event().wait(0.01)
                self.assertEqual(raw.getvalue(), '..')
            finally:
                cleanup()

    def test_stdout_file_interface(self):
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = _make_stdout(folder)
            try:
                self.assertIsInstance(stdout.isatty(), bool)
                self.assertIsInstance(stdout.encoding, str)
                self.assertTrue(stdout.writable())
                self.assertFalse(stdout.readable())
                stdout.writelines(['line1\n', 'line2\n'])
                stdout.flush()
                self.assertIn('line1\nline2\n', raw.getvalue())
                try:
                    self.assertIsInstance(stdout.fileno(), int)
                except OSError:
                    pass  # 无 fd 时抛 OSError 而非 AttributeError
            finally:
                cleanup()

    def test_rotating_log_fork_closed_not_revived(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'etlp.log')
            log = RotatingLogFile(path, max_bytes=1000, max_files=3)
            log.write('before-close\n')
            log.close()
            log._reset_after_fork()  # 模拟 fork 子进程重置
            log.write('after-fork\n')
            with open(path, encoding='utf-8') as file:
                self.assertEqual(file.read(), 'before-close\n')
            # 没关的日志 fork 后照常写。
            log2 = RotatingLogFile(path, max_bytes=1000, max_files=3)
            try:
                log2._reset_after_fork()
                log2.write('child-line\n')
            finally:
                log2.close()
                for orphan in log2._fork_orphans:
                    orphan.close()
            with open(path, encoding='utf-8') as file:
                self.assertIn('child-line', file.read())



if __name__ == '__main__':
    unittest.main()
