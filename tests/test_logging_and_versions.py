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


class LogFileConfigTest(unittest.TestCase):
    def test_default_config_disables_disk_log(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        config = ConfigParser()
        config.read(os.path.join(root, 'embyToLocalPlayer_config.ini'),
                    encoding='utf-8-sig')
        self.assertEqual(config.get('dev', 'log_file', fallback=None), '')

    def test_empty_log_file_creates_no_file(self):
        import io
        from utils import configs as configs_module
        for value in ('', '   ', '""', "''"):
            with self.subTest(value=value), \
                    tempfile.TemporaryDirectory() as folder:
                class _FakeConf:
                    def get(self, *args, **kwargs):
                        return value

                old_mini = configs_module.mini_conf
                old_raw = configs_module.raw_stdout
                configs_module.mini_conf = lambda: _FakeConf()
                configs_module.raw_stdout = io.StringIO()
                try:
                    self.assertEqual(
                        configs_module._configured_log_file(), '')
                    stdout = configs_module.Stdout()
                    try:
                        self.assertFalse(stdout.log_file)
                        stdout.write('hello\n')
                        stdout.flush()
                    finally:
                        stdout.close()
                finally:
                    configs_module.mini_conf = old_mini
                    configs_module.raw_stdout = old_raw
                self.assertEqual(os.listdir(folder), [])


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
            # 轮转失败后 written 与磁盘实况同步：下一次写重试
            # 轮转成功，history-data 进 .1 而不是丢弃。
            with open(path, encoding='utf-8') as file:
                content = file.read()
            with open(path + '.1', encoding='utf-8') as file:
                history = file.read()
            self.assertIn('history-data', history)
            self.assertIn('more', history)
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
        # 中性标记：不能含 secret/token 等提示词，否则预检被
        # 值本身触发、全角/点分名字假绿（第七轮审查）。
        secret = 'ZQXW9876'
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

    # 中性标记，理由同第五轮 secret：值不能自触发提示词预检。
    SECRET = 'ZQXW9876'

    def assert_masked(self, cases):
        for text in cases:
            with self.subTest(text=text[:70]):
                masked = mask_sensitive_text(text)
                self.assertNotIn(self.SECRET, masked)
                # 周边文本必须保留：整行删除式的假打码不能过。
                self.assertIn('_hide', masked)
                if self.SECRET in text:
                    fragments = [
                        run for part in text.split(self.SECRET)
                        for run in __import__('re').findall(
                            r'\w{3,}', part)]
                    self.assertTrue(
                        any(run[:3] in masked for run in fragments),
                        f'surrounding text lost: {text!r} -> {masked!r}')
                else:
                    self.assertNotEqual(masked, text)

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

class SeventhReviewLoggingTest(unittest.TestCase):
    """第七轮审查修复回归：按变体族覆盖，中性标记防假绿。"""

    SECRET = 'ZQXW9876'

    def assert_masked(self, cases):
        for text in cases:
            with self.subTest(text=text[:70]):
                masked = mask_sensitive_text(text)
                self.assertNotIn(self.SECRET, masked)
                self.assertIn('_hide', masked)

    def test_hint_normalization_family(self):
        s = self.SECRET
        self.assert_masked([
            f'ａｐｉ＿ｋｅｙ={s}', f'ｔｏｋｅｎ={s}',
            f'ｐａｓｓｗｏｒｄ：{s}', f't%6Fken={s}',
            f's%65cret={s}', f't.o.k.e.n={s}', f'a.p.i.k.e.y={s}',
            f't_o_k_e_n={s}', f'<t.o.k.e.n>{s}</t.o.k.e.n>',
            f'123456789:AA{s}xyz', f'access_code={s}',
            f'verification_code={s}', f'client_id={s}',
            f'refresh={s}', f'code={s}',
        ])

    def test_userinfo_terminator_and_bare_family(self):
        s = self.SECRET
        self.assert_masked([
            f'http://user:{s}@example.com**',
            f'http://user:{s}@host*', f'http://user:{s}@host+path',
            f'http://user:{s}@host=1', f'http://user:{s}@host$',
            f'http://user:{s}@host^', f'http://user:{s}@[::1]*',
            f'user:{s}@host*', f'user:{s}@host-/x',
            f'user:{s}@.example.com', f'alice: {s}@host.com',
            f'user_name: {s}@host.com', f'proxy_user: {s}@host.com',
            f'user :{s}@host.com', f'user:my {s};word@example.com',
            f'user:pa/ss@host.com', f'{"u" * 200}:{s}@host.com',
        ])
        for text in ('note: alice@example.com', 'meeting 12:30@cafe',
                     'ratio a:b@c'):
            self.assertEqual(mask_sensitive_text(text), text)

    def test_xml_php_space_sep_family(self):
        s = self.SECRET
        self.assert_masked([
            f'<ns:token>{s}</ns:token>', f'<token value="{s}"/>',
            f'<token value="{s}">x</token>',
            f'<input name="token" value="{s}">',
            f'data[user][auth][token]={s}', f'foo [token]={s}',
            f'--pwd {s}123', f'pwd {s}123', f'auth {s}123',
            f'credential {s}123', f'private {s}123', f'jwt {s}123',
            'otp 123456', f'X-Api-Key "{s}"', f"'X-Api-Key <{s}>'",
            f'Bearer "{s}"', f'X-Api-Key\n{s}', f'token\n{s}',
            'X-Api-Key abcdefghij',
            '<token ' + 'a="x" ' * 600 + f'>{s}</token>'
            f'<api_key>{s}</api_key>',
        ])

    def test_eol_and_continuation_family(self):
        s = self.SECRET
        self.assert_masked([
            f'pwd=my {s} phrase', f'pass=my {s}',
            f'api_key=abc {s}', f'session=abc {s}',
            f'signature=abc {s}', f'jwt=abc {s}',
            f'auth=Digest response={s}', f'pass%77ord=abc {s}',
            f'token=[abc]{s}', f'token=<abc>{s}',
            f'token={{abc}}{s}', f'token=(abc){s}',
            f'token=abc"{s}"', f"token=abc'{s}'",
            f'token=abc<{s}>', f'password=abc"{s}"',
            f"token=f'{s}'", f'token =: {s}', f'`token`=`{s}`',
            f'[token]={s}', f'{{token}}={s}', f'token;{s}', f'token ~ {s}', f'token#{s}',
            f'mfa={s}', f'seed={s}', f'mnemonic={s}',
            f'token|{s}', f'token,{s}', f'token%20{s}',
            'token\u00a0' + s, 'token\u3000' + s,
            '{"tok\\u0065n":"' + s + '"}',
            f"Token(value='{s}')", f"ApiKey('{s}')",
            'token=' + ' ' * 65 + s, 'x' * 65 + f'token={s}',
        ])

    def test_path_bot_jwt_family(self):
        s = self.SECRET
        self.assert_masked([
            f'/tokens/{s}abcd', f'/secret-key/{s}abcd',
            f'/private/{s}abcd', f'/credentials/{s}abcd',
            f'/pwd/{s}abcd', f'/cookie/{s}abcd', f'/jwt/{s}abcd',
            f'/bearer/{s}abcd', f'/signature/{s}abcd',
            f'/csrf/{s}abcd', f'/token/abc%2F{s}',
            f'/token/abc:{s}', f'token/{s}abcd1234',
            f'/bot123456\uff1aAA{s}', f'123456\uff1aAA{s}xyz',
            f'/bot123456:AA.{s}', f'/bot1234:AA{s}xyz',
            '123456:abcdefghijklmnop',
            'eyAhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.'
            'SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c',
            'aaa111bbb222.ccc333ddd444.eee555fff666',
        ])
        self.assertEqual(
            mask_sensitive_text(
                'WWW-Authenticate: Bearer realm="example"'),
            'WWW-Authenticate: Bearer realm="example"')
        self.assertEqual(mask_sensitive_text('archive.tar.gz'),
                         'archive.tar.gz')

    def test_weak_stem_and_overmask_names(self):
        from utils.configs import is_sensitive_header_name
        for name in ('sessdata', 'xsess', 'mysess', 'sessvalue',
                     'keyx', 'authx', 'passx', 'sigx', 'pinx', 'otpx',
                     'keystr', 'authstr', 'passport', 'keychain',
                     'authenticator', 'access_code',
                     'verification_code', 'recovery_code', 'mfa_code',
                     'client_id', 'refresh', 'access', 'code'):
            with self.subTest(name=name):
                self.assertTrue(is_sensitive_header_name(name), name)
        for name in ('X-Cache-Key', 'Idempotency-Key',
                     'Sec-WebSocket-Key', 'Public-Key-Id',
                     'Access-Control-Allow-Origin', 'monkey',
                     'keyboard', 'compass'):
            with self.subTest(name=name):
                self.assertFalse(is_sensitive_header_name(name), name)

    def test_masking_and_safe_cut_not_quadratic(self):
        import time
        from utils.configs import _safe_cut, is_sensitive_header_name
        cases = [
            ('safe-dash', lambda n: _safe_cut('a-' * n)),
            ('safe-dot', lambda n: _safe_cut('a.' * n)),
            ('safe-colon', lambda n: _safe_cut('a:' * n)),
            ('safe-token-run', lambda n: _safe_cut('x-token-' * n)),
            ('mask-colon-at',
             lambda n: mask_sensitive_text(
                 'u:' + 'p:' * n + ' q:@host.example')),
            ('mask-unclosed-xml',
             lambda n: mask_sensitive_text('<token>x\n' * n)),
            ('mask-value-repeat',
             lambda n: mask_sensitive_text('token="a" foo ' * n)),
            ('mask-bracket-repeat',
             lambda n: mask_sensitive_text('token=<x ' * n)),
            ('name-long-run',
             lambda n: is_sensitive_header_name('s' * n + 'a')),
        ]
        for label, func in cases:
            for size in (4000, 16000):
                start = time.monotonic()
                func(size)
                elapsed = time.monotonic() - start
                self.assertLess(elapsed, 1.0, f'{label} size={size}')

    def _stdout_with_mix(self, folder):
        stdout, raw, log_path, cleanup = _make_stdout(folder)
        MyLogger.need_mix = True
        return stdout, raw, log_path, cleanup

    def test_stdout_split_family_never_leaks(self):
        s = self.SECRET
        splits = [
            ('t', f'oken={s}'), ('B', f'earer {s}'),
            ('e', f'yJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.{s}'),
            ('X-Plex-To', f'ken: {s}'), ('connect.s', f'id={s}'),
            ('userp', f'wd={s}'), ('access_to', f'ken={s}'),
            ('x|p', f'ass={s}'), ('api%5Fk', f'ey={s}'),
            ('"api_key"', f': "{s}"'),
            ("{b'X-Api-Key'", f": b'{s}'}}"),
            ('api_key[]', f'={s}'), ('foo[token]', f'={s}'),
            ('foo[to', f'ken]={s}'), ('token%', f'3D{s}'),
            ('token >', f'= {s}'), ('ａｐｉ＿ｋ', f'ｅｙ={s}'),
            ('/to', f'ken/{s}abcd'), ('/bo', f't123456:AA{s}'),
            ('<', f'token>{s}</token>'), ('user', f':{s}@host.com'),
            (f'token=my{s}value123 ', 'suffix'),
            ('password=abc ', s), ('secret=abc ', s),
            ('cookie=abc; ', s), ('token=rb"', f'{s}"'),
            ('token=<', f'{s}>'), ('tok', f'en={s}'),
        ]
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = self._stdout_with_mix(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = None
                for first, rest in splits:
                    with self.subTest(first=first):
                        stdout.write(first)
                        stdout.flush()
                        stdout.write(rest + '\n')
                        stdout.flush()
                        self.assertNotIn(s, raw.getvalue())
            finally:
                cleanup()
            self.assertNotIn(s, raw.getvalue())
            with open(log_path, encoding='utf-8') as file:
                self.assertNotIn(s, file.read())

    def test_stdout_pending_crlf_family(self):
        s = self.SECRET
        first_lines = [
            'api_key:\r\n', 'token=\r\n', 'Bearer\r\n',
            '"api_key":\r\n', '<api_key>\r\n', 'foo[token]=\n',
            '<api_key\n', 'token=rb"\n', 'X-Api-Key\n', 'token\n',
        ]
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = self._stdout_with_mix(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = None
                for first in first_lines:
                    with self.subTest(first=first):
                        stdout.write(first)
                        stdout.write(s + '\n')
                        stdout.flush()
                        self.assertNotIn(s, raw.getvalue())
            finally:
                cleanup()

    def test_stdout_suppression_kinds_and_flush_boundary(self):
        s = self.SECRET
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = self._stdout_with_mix(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = None
                stdout._BUFFER_MAX = 16
                stdout.write('password=' + 'A' * 20)
                stdout.write(f' {s}\n')
                stdout.write('cookie=' + 'B' * 20)
                stdout.write(f'; {s}\n')
                stdout.write('Authorization: ' + 'C' * 20)
                stdout.write(f' {s}\n')
                stdout.write('token="' + 'D' * 20)
                stdout.write(f' {s}"\n')
                self.assertNotIn(s, raw.getvalue())
                stdout.write('token=' + 'E' * 20)
                stdout.flush()
                stdout.write('important normal line\n')
                self.assertIn('important normal line', raw.getvalue())
            finally:
                cleanup()
            self.assertNotIn(s, raw.getvalue())

    def test_stdout_close_does_not_revive_and_closes_log(self):
        s = self.SECRET
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = self._stdout_with_mix(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = None
                stdout.write('tok')
                stdout.close()
                self.assertTrue(stdout.log_file.closed)
                stdout.write(f'en={s}\n')
                stdout.flush()
                self.assertNotIn(s, raw.getvalue())
            finally:
                cleanup()
            with open(log_path, encoding='utf-8') as file:
                self.assertNotIn(s, file.read())

    def test_stdout_held_tail_timer_does_not_rescan_forever(self):
        import threading
        s = self.SECRET
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = self._stdout_with_mix(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = 0.05
                stdout.write('tok')
                threading.Event().wait(0.3)
                self.assertEqual(stdout._deadlines, {})
                self.assertNotIn('tok', raw.getvalue())
                stdout.write(f'en={s}\n')
                self.assertNotIn(s, raw.getvalue())
            finally:
                cleanup()

    def test_stdout_single_scheduler_and_no_double_mask(self):
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = self._stdout_with_mix(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = 0.05
                for i in range(50):
                    stdout.write(f'line-{i}')
                    stdout.write('\n')
                self.assertEqual(stdout._deadlines, {})
                self.assertIn('line-49\n', raw.getvalue())
                with mock.patch.object(
                        MyLogger, 'mix_args_str',
                        wraps=MyLogger.mix_args_str) as mix:
                    stdout.write('pre-masked-line\n', _pre_masked=True)
                    mix.assert_not_called()
            finally:
                cleanup()

    def test_rotating_logrotate_partial_failure_bytes_zero_cap(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'etlp.log')
            log = RotatingLogFile(path, max_bytes=1000, max_files=3)
            try:
                log.write('before-rotate\n')
                os.replace(path, path + '.moved')
                log.write('after-rotate\n')
                with open(path, encoding='utf-8') as file:
                    self.assertEqual(file.read(), 'after-rotate\n')
                with open(path + '.moved', encoding='utf-8') as file:
                    self.assertEqual(file.read(), 'before-rotate\n')
                log.write(b'bytes-line\n')
                with open(path, encoding='utf-8') as file:
                    self.assertIn('bytes-line', file.read())
            finally:
                log.close()
            zero = RotatingLogFile(path, max_bytes=0, max_files=3)
            try:
                zero.write('zero-cap\n')
                self.assertFalse(os.path.exists(path + '.1'))
            finally:
                zero.close()
            for suffix, content in (('', 'current\n'),
                                    ('.1', 'old1\n'), ('.2', 'old2\n')):
                with open(path + suffix, 'w', encoding='utf-8') as file:
                    file.write(content)
            log = RotatingLogFile(path, max_bytes=1, max_files=3)
            real_replace = os.replace

            failed = []

            def flaky_replace(src, dst):
                if dst == path + '.1' and not failed:
                    failed.append(True)
                    raise OSError('occupied')
                return real_replace(src, dst)

            try:
                with mock.patch('os.replace', side_effect=flaky_replace):
                    log.write('trigger\n')
            finally:
                log.close()
            contents = set()
            for suffix in ('', '.1', '.2'):
                with open(path + suffix, encoding='utf-8') as file:
                    contents.add(file.read())
            self.assertIn('old2\n', contents)
            self.assertIn('old1\n', contents)



class EighthReviewLoggingTest(unittest.TestCase):
    """第八轮审查修复回归：按变体族覆盖，中性标记防假绿。"""

    SECRET = 'ZQXW9876ABCD1234'

    def assert_masked(self, cases):
        for text in cases:
            with self.subTest(text=text[:70]):
                masked = mask_sensitive_text(text)
                self.assertNotIn(self.SECRET, masked)
                self.assertIn('_hide', masked)

    def _stdout_with_mix(self, folder):
        stdout, raw, log_path, cleanup = _make_stdout(folder)
        MyLogger.need_mix = True
        return stdout, raw, log_path, cleanup

    def test_first_char_encoded_and_concatenated_names(self):
        s = self.SECRET
        names = ('%74oken', '%70assword', '\\u0074oken',
                 '\\u0070assword', '&#116;oken', 'verificationcode',
                 'activationcode', 'pairingcode', 'devicecode',
                 'usercode', 'onetimecode', 'twofactorcode',
                 'recoverycode', 'backupcode', 'invitecode',
                 'logincode', 'securitycode', 'resetcode', 'smscode',
                 'emailcode', 'confirmationcode', 'totpcode',
                 'mfacode', 'seedphrase', 'mnemonicphrase', 'psk',
                 'remember_me', 'rememberme', 'magiclink',
                 'magic_link', 'authblob', 'keyblob', 'keyraw',
                 'keyhex', 'keypem', 'keydigest', 'authfingerprint',
                 'passdigest', 'authuser', 'keyuser', 'passblob',
                 'seed_phrase', 'reset_link')
        self.assert_masked([f'{n}={s}' for n in names])
        self.assert_masked([f'{n}: {s}' for n in
                            ('%74oken', 'verificationcode', 'psk')])
        for text in ('statuscode=200', 'zipcode=10001',
                     'unicode=utf8', 'barcode=123456',
                     'response_code=200', 'response_type=code',
                     'monkey=banana', 'seedling=green',
                     'author=someone', 'keyboard=qwerty'):
            with self.subTest(text=text):
                self.assertEqual(mask_sensitive_text(text), text)

    def test_userinfo_terminators_and_bare_forms(self):
        s = self.SECRET
        self.assert_masked([
            f'http://user:{s}@example.com{{x',
            f'http://user:{s}@example.com[x',
            f'http://user:{s}@[::1]:8080{{x',
            f'http://user:{s}@[::1]:8080[x',
            f'http://user:{s}@example.com\x0bnext',
            f'http://user:{s}@example.com\x0cnext',
            f'http://user:{s}@example.com\u00a0next',
            f'http://user:{s}@example.com\u3000next',
            f'http://user:{s}@example.com\u200bnext',
            f'http://user:{s}@example.com\ufeffnext',
            f'http://user:{s}@example.com\u2028next',
            f'http://user:{s}@example.com:8080.',
            f'http://user:{s}@example.com:8080%',
            f'http://user:{s}@example.com:8080%20x',
            f'http://user:{s}@example\uff0ecom/x',
            f'user:{s}@db/x', f'user:{s}@h/f',
            f'curl -u user:{s}', f'curl --user=user:{s} http://h/',
            f'bot123456789:{s}', f'123456789:{s}',
            f'http://user:{s}', f'user:{s}',
        ])
        for text in ('http://example.com:8080/x',
                     'note: alice@example.com',
                     'meeting 12:30@cafe', 'login: failed'):
            self.assertEqual(mask_sensitive_text(text), text)

    def test_space_scheme_path_bracket_empty_families(self):
        s = self.SECRET
        self.assert_masked([
            f'code {s}', f'access {s}', f'refresh {s}',
            f'client {s}', f'code\n{s}', f'access\n{s}',
            f'verificationcode {s}', f'magiclink {s}',
            f'Digest response="{s}"', f'response={s}',
            f'Digest {s}', f'Negotiate {s}', f'NTLM {s}',
            f'Digest\n{s}',
            f'/refresh_token/{s}/x', f'/client_secret/{s}/x',
            f'/key/{s}', f'/pin/{s}', f'/sig/{s}', f'/seed/{s}',
            f'/mnemonic/{s}', f'/totp/{s}', f'/psk/{s}',
            f'/user-token/{s}', f'/token-value/{s}',
            f'/token%2F{s}', f'/token%2f{s}',
            f'/refresh%5Ftoken/{s}',
            f'Bearer [{s}] end', f'token [{s}] end',
            f'password [{s}] end',
            f'https://h/verify/{s}', f'/reset/{s}', f'/invite/{s}',
            f'cvv={s}', f'ssn={s}', f'creditcard={s}',
            f'assertion={s}', f'code_verifier={s}',
            'ghp_' + s, 'sk-' + s, 'AKIA' + s, 'xoxb-' + s,
            f'sshpass -p {s}', f'mysql -p{s}',
            '-----BEGIN RSA PRIVATE KEY-----\n' + s
            + '\n-----END RSA PRIVATE KEY-----',
            f'token=""{s} end', f"token=''{s}", f'token=(){s}',
            f'token=<>{s}', f'token=<{s} end', f'token=[]'+s,
            f'token={{}}{s}', f'password=""{s} end',
        ])
        for text in ('NTLM authentication failed',
                     'access denied for user', 'code review done',
                     'client connected ok', 'refresh page now',
                     'token="" status ok'):
            with self.subTest(text=text):
                self.assertEqual(mask_sensitive_text(text), text)

    def test_unicode_entity_confusable_blankline_family(self):
        s = self.SECRET
        self.assert_masked([
            f'token\x0b{s}', 'Bearer\u2003' + s,
            f'&#116;oken={s}', f'token&#61;{s}',
            f'token&#58;{s}', 'tok\u200ben=' + s,
            't\ufeffoken=' + s, 't\u043eken=' + s,
            '\u24e3oken=' + s, f'token:\n\n{s}', f'token=\n\n{s}',
            f'password:\n\n{s}',
        ])

    def test_split_chunk_family_never_leaks(self):
        s = self.SECRET
        jwt = ('eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.'
               'SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV')
        constructs = [
            (f'/token/{s}/x', s), (f'token/{s}', s),
            (f'/api_key/{s}/x', s),
            (f'/bot123456789:{s}/sendMessage', s),
            (f'/bot123456:{s}/send', s), (jwt, jwt),
            (f't%6fken={s}', s), ('tok\\u0065n=' + s, s),
            (f'123456:{s}', s), (f'ftp://user:{s}@h/f', s),
            (f'token={s}', s), (f'Bearer {s}', s),
            (f'code {s}', s), (f'Digest {s}', s),
            (f'/refresh_token/{s}/x', s), (f'%74oken={s}', s),
            (f'verificationcode={s}', s),
        ]
        for text, secret in constructs:
            with self.subTest(text=text[:40]):
                with tempfile.TemporaryDirectory() as folder:
                    stdout, raw, log_path, cleanup = \
                        self._stdout_with_mix(folder)
                    try:
                        stdout._PARTIAL_FLUSH_SEC = None
                        for i in range(1, len(text)):
                            stdout.write(text[:i])
                            stdout.flush()
                            stdout.write(text[i:] + '\n')
                            stdout.flush()
                            self.assertNotIn(secret, raw.getvalue())
                            # 复位缓冲/上下文，下一切分点独立测
                            stdout._buffers.clear()
                            stdout._buffer_lens.clear()
                            stdout._buffer_masked.clear()
                            stdout._contexts.clear()
                            stdout._suppressed.clear()
                    finally:
                        cleanup()
                    with open(log_path, encoding='utf-8') as file:
                        self.assertNotIn(secret, file.read())
        # 逐字 write+flush 与 \r 分片
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = self._stdout_with_mix(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = None
                for char in f'/token/{s}/x':
                    stdout.write(char)
                    stdout.flush()
                stdout.write('\n')
                for i in range(1, len(f'token={s}')):
                    stdout.write(f'token={s}'[:i] + '\r')
                    stdout.write(f'token={s}'[i:] + '\n')
                    stdout._buffers.clear()
                    stdout._buffer_lens.clear()
                    stdout._contexts.clear()
                self.assertNotIn(s, raw.getvalue())
            finally:
                cleanup()

    def test_over_cap_chunked_values_real_buffer_max(self):
        s = self.SECRET
        cases = [
            'token=' + 'A' * 9000 + s + ' end\n',
            'Bearer ' + 'A' * 9000 + s + ' end\n',
            'http://user:' + 'A' * 9000 + s + '@host/x\n',
            '/token/' + 'A' * 9000 + s + '/x\n',
            'password=' + 'A' * 9000 + ' ' + s + '\n',
            'Digest ' + 'A' * 9000 + s + ' end\n',
            'token="' + 'A' * 9000 + s + '"\n',
            '<api_key>' + 'A' * 9000 + s + '</api_key>\n',
            'eyJ' + 'A' * 9000 + '.' + s + '.' + 'B' * 100 + '\n',
        ]
        for text in cases:
            with self.subTest(text=text[:30]):
                with tempfile.TemporaryDirectory() as folder:
                    stdout, raw, log_path, cleanup = \
                        self._stdout_with_mix(folder)
                    try:
                        stdout._PARTIAL_FLUSH_SEC = None
                        # 真实 _BUFFER_MAX=8192，不缩小
                        for i in range(0, len(text), 1000):
                            stdout.write(text[i:i + 1000])
                        stdout.write('after-line\n')
                    finally:
                        cleanup()
                    self.assertNotIn(s, raw.getvalue())
                    self.assertNotIn('A' * 100, raw.getvalue())
                    self.assertIn('after-line', raw.getvalue())
        # 单写超长路径 token 值
        self.assertNotIn(s, mask_sensitive_text(
            '/token/' + 'A' * 9000 + s))

    def test_pre_masked_per_chunk_dead_thread_sweep(self):
        import threading
        s = self.SECRET
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = self._stdout_with_mix(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = None
                dead = threading.Thread(
                    target=lambda: stdout.write(f'token={s}'))
                dead.start()
                dead.join(2)
                # 打印线程的已打码行触发死线程清扫：残余未打码，
                # 不能被已打码标记连带放行。
                stdout.write('[12-10 00:00:00.0] hello\n',
                             _pre_masked=True)
                self.assertIn('hello', raw.getvalue())
                self.assertNotIn(s, raw.getvalue())
            finally:
                cleanup()
            with open(log_path, encoding='utf-8') as file:
                self.assertNotIn(s, file.read())

    def test_flush_only_clears_own_suppression(self):
        import threading
        s = self.SECRET
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = self._stdout_with_mix(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = None
                stdout._BUFFER_MAX = 16
                gate = threading.Event()

                def writer():
                    stdout.write('token=' + 'A' * 20)
                    gate.wait(2)
                    stdout.write(s + '\n')

                thread = threading.Thread(target=writer)
                thread.start()
                for _ in range(200):
                    if stdout._suppressed:
                        break
                    threading.Event().wait(0.01)
                self.assertTrue(stdout._suppressed)
                stdout.flush()  # 无关线程 flush 不能放行续段
                gate.set()
                thread.join(2)
                self.assertNotIn(s, raw.getvalue())
            finally:
                cleanup()

    def test_close_races_inflight_and_second_close(self):
        import io
        import threading
        from utils import configs as configs_module
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = _make_stdout(folder)
            entered = threading.Event()
            release = threading.Event()

            class BlockingRaw(io.StringIO):
                def write(self, text):
                    entered.set()
                    release.wait(5)
                    return super().write(text)

            blocking = BlockingRaw()
            configs_module.raw_stdout = blocking
            try:
                stdout._PARTIAL_FLUSH_SEC = None
                writer = threading.Thread(
                    target=lambda: stdout.write('inflight-line\n'))
                writer.start()
                self.assertTrue(entered.wait(2))
                close_done = []
                closer = threading.Thread(
                    target=lambda: (stdout.close(),
                                    close_done.append(1)))
                second = threading.Thread(
                    target=lambda: (stdout.close(),
                                    close_done.append(2)))
                closer.start()
                second.start()
                threading.Event().wait(0.3)
                # writer 还在 _emit、日志未关：两个 close 都不能返回
                self.assertEqual(close_done, [])
                self.assertFalse(stdout.log_file.closed)
                release.set()
                writer.join(2)
                closer.join(2)
                second.join(2)
                self.assertEqual(sorted(close_done), [1, 2])
                self.assertTrue(stdout.log_file.closed)
                # close 后 write 丢弃且不搁浅缓冲
                stdout.write('after-close\n')
                self.assertEqual(stdout._buffers, {})
            finally:
                release.set()
                cleanup()
            with open(log_path, encoding='utf-8') as file:
                self.assertIn('inflight-line', file.read())

    def test_safe_cut_and_flush_not_quadratic(self):
        import time
        from utils.configs import _safe_cut
        start = time.monotonic()
        _safe_cut('token=' * 1365)
        self.assertLess(time.monotonic() - start, 0.3)
        start = time.monotonic()
        mask_sensitive_text('ｔｏｋｅｎ＝ｘ' * 5714)
        _safe_cut('ａ' * 8192)
        self.assertLess(time.monotonic() - start, 0.5)
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = self._stdout_with_mix(folder)
            try:
                stdout._PARTIAL_FLUSH_SEC = None
                stdout.write('token=' * 1000)
                start = time.monotonic()
                for _ in range(5):
                    stdout.flush()
                self.assertLess(time.monotonic() - start, 0.5)
            finally:
                cleanup()

    def test_rotating_copytruncate_append_symlink_two_instances(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'etlp.log')
            log = RotatingLogFile(path, max_bytes=10, max_files=3)
            log.write('0123456789')
            with open(path, 'w', encoding='utf-8'):
                pass  # 外部 copytruncate
            log.write('new\n')
            log.close()
            with open(path, encoding='utf-8') as file:
                self.assertEqual(file.read(), 'new\n')
            self.assertFalse(os.path.exists(path + '.1'))
            # 外部追加计入 written，下一次写触发轮转
            log = RotatingLogFile(path, max_bytes=10, max_files=3)
            with open(path, 'a', encoding='utf-8') as file:
                file.write('external-append-data')
            log.write('next\n')
            log.close()
            with open(path, encoding='utf-8') as file:
                self.assertEqual(file.read(), 'next\n')
            with open(path + '.1', encoding='utf-8') as file:
                self.assertIn('external-append-data', file.read())
            # 符号链接：轮转目标文件，链接保持
            target = os.path.join(folder, 'real.log')
            link = os.path.join(folder, 'link.log')
            with open(target, 'w', encoding='utf-8'):
                pass
            os.symlink(target, link)
            log = RotatingLogFile(link, max_bytes=10, max_files=3)
            log.write('0123456789')
            log.write('next\n')
            log.close()
            self.assertTrue(os.path.islink(link))
            with open(target, encoding='utf-8') as file:
                self.assertEqual(file.read(), 'next\n')
            with open(target + '.1', encoding='utf-8') as file:
                self.assertEqual(file.read(), '0123456789')
            # 同路径双实例共用锁/计数同步，暂存名不碰撞
            path2 = os.path.join(folder, 'two.log')
            first = RotatingLogFile(path2, max_bytes=10, max_files=3)
            second = RotatingLogFile(path2, max_bytes=10, max_files=3)
            first.write('aaaaaaaaaa')
            second.write('bbbb\n')
            first.write('cccc\n')
            first.close()
            second.close()
            with open(path2, encoding='utf-8') as file:
                self.assertEqual(file.read(), 'bbbb\ncccc\n')
            with open(path2 + '.1', encoding='utf-8') as file:
                self.assertEqual(file.read(), 'aaaaaaaaaa')
            self.assertFalse(any('.rot' in name
                                 for name in os.listdir(folder)))

    def test_rotating_commit_failure_rolls_back(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'etlp.log')
            for suffix, content in (('', 'current\n'),
                                    ('.1', 'old1\n'), ('.2', 'old2\n')):
                with open(path + suffix, 'w', encoding='utf-8') as file:
                    file.write(content)
            log = RotatingLogFile(path, max_bytes=1, max_files=3)
            real_replace = os.replace
            failed = []

            def flaky_replace(src, dst):
                if dst == path + '.2' and not failed:
                    failed.append(True)
                    raise OSError('locked')
                return real_replace(src, dst)

            try:
                with mock.patch('os.replace', side_effect=flaky_replace):
                    log.write('trigger\n')
                # 提交阶段失败完整回滚：布局不变、trigger 续写
                contents = {}
                for suffix in ('', '.1', '.2'):
                    with open(path + suffix, encoding='utf-8') as file:
                        contents[suffix] = file.read()
                self.assertEqual(contents['.1'], 'old1\n')
                self.assertEqual(contents['.2'], 'old2\n')
                self.assertIn('current\n', contents[''])
                self.assertIn('trigger\n', contents[''])
                log.write('after\n')
            finally:
                log.close()
            all_contents = ''
            for suffix in ('', '.1', '.2'):
                if os.path.exists(path + suffix):
                    with open(path + suffix, encoding='utf-8') as file:
                        all_contents += file.read()
            self.assertIn('old1\n', all_contents)
            self.assertIn('current\n', all_contents)
            self.assertFalse(any('.rot' in name
                                 for name in os.listdir(folder)))

    def test_stdout_write_type_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = _make_stdout(folder)
            try:
                with self.assertRaises(TypeError):
                    stdout.write(b'bytes-line\n')
                with self.assertRaises(TypeError):
                    stdout.write(None)
                self.assertEqual(stdout.write('ok\n'), 3)
            finally:
                cleanup()

    def test_single_scheduler_thread_count(self):
        import threading
        with tempfile.TemporaryDirectory() as folder:
            stdout, raw, log_path, cleanup = _make_stdout(folder)
            before = {t.ident for t in threading.enumerate()}
            try:
                stdout._PARTIAL_FLUSH_SEC = 0.05
                for i in range(50):
                    stdout.write(f'partial-{i}')
                    stdout.write('\n')
                stdout.write('.')
                new_threads = [t for t in threading.enumerate()
                               if t.ident not in before and t.is_alive()]
                self.assertEqual(len(new_threads), 1)
                self.assertIs(new_threads[0], stdout._timer_thread)
            finally:
                cleanup()

    def test_fork_reset_discards_residual_locks_and_stderr(self):
        import threading
        if not hasattr(os, 'fork'):
            self.skipTest('no os.fork')
        s = self.SECRET
        with tempfile.TemporaryDirectory() as folder:
            rotating_path = os.path.join(folder, 'rotating.log')
            rotating = RotatingLogFile(rotating_path, max_bytes=1000)
            rotating.write('parent-line\n')
            rotating.file.write('parent-buffered\n')  # 未落盘缓冲
            stdout, raw, log_path, cleanup = self._stdout_with_mix(folder)
            stdout._PARTIAL_FLUSH_SEC = None
            stdout.write(f'token={s}')  # 父进程残余半行
            old_stdout, old_stderr = sys.stdout, sys.stderr
            sys.stdout = stdout
            sys.stderr = stdout
            read_fd, write_fd = os.pipe()
            stdout._buffer_lock.acquire()  # fork 时锁被持有
            try:
                import warnings
                with warnings.catch_warnings():
                    # fork 警告会写 sys.stderr（即被锁的 Stdout），
                    # 不抑制会自死锁，与被测的锁重置无关。
                    warnings.simplefilter('ignore')
                    pid = os.fork()
                if pid == 0:
                    try:
                        os.close(read_fd)
                        ok = sys.stderr is stdout \
                            and stdout._buffers == {} \
                            and stdout._deadlines == {} \
                            and stdout._timer_thread is None
                        # 锁已换新：父进程持有的锁不阻塞子进程
                        acquired = stdout._buffer_lock.acquire(
                            blocking=False)
                        if acquired:
                            stdout._buffer_lock.release()
                        ok = ok and acquired
                        if not acquired:
                            os.write(write_fd, b'bad')
                            os._exit(0)
                        sys.stdout.write('child-line\n')
                        sys.stdout.flush()
                        rotating._reset_after_fork()
                        rotating.write('child-rotating\n')
                        rotating.close()
                        os.write(write_fd, b'ok' if ok else b'bad')
                    finally:
                        os._exit(0)
                stdout._buffer_lock.release()
                os.close(write_fd)
                deadline = 100
                while True:
                    done_pid, status = os.waitpid(pid, os.WNOHANG)
                    if done_pid:
                        break
                    deadline -= 1
                    if deadline <= 0:
                        os.kill(pid, 9)
                        os.waitpid(pid, 0)
                        self.fail('fork child hung (lock not reset)')
                    threading.Event().wait(0.05)
                result = os.read(read_fd, 10)
                os.close(read_fd)
            finally:
                sys.stdout, sys.stderr = old_stdout, old_stderr
                cleanup()
                rotating.close()
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
            self.assertEqual(result, b'ok')
            with open(log_path, encoding='utf-8') as file:
                content = file.read()
            self.assertIn('child-line', content)
            self.assertNotIn(s, content)
            with open(rotating_path, encoding='utf-8') as file:
                rotating_content = file.read()
            self.assertIn('parent-line\n', rotating_content)
            self.assertIn('child-rotating\n', rotating_content)
            # 父进程未落盘缓冲不能在子进程被 flush 出来；
            # 它只可能在父进程自己 close 时出现（cleanup 已关，
            # 且在 child-rotating 之后），不能出现在其之前。
            self.assertLess(
                rotating_content.index('child-rotating'),
                rotating_content.index('parent-buffered')
                if 'parent-buffered' in rotating_content
                else len(rotating_content))


if __name__ == '__main__':
    unittest.main()
