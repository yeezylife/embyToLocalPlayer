import os
import shutil
import stat
import sys
import zipfile

sys.path.append(os.path.dirname(os.path.dirname(__file__)))
from utils.configs import configs, mask_sensitive_text
from utils.net_tools import requests_urllib

# 本 fork 没有发 GitHub Release，releases/latest/download/... 必然 404，
# 改为直接拉 main 分支的源码包：push 到 main 后按 6 即可更新。
# 源码包里所有文件都套在 embyToLocalPlayer-main/ 顶层目录下，
# 解压时需要剥掉这一层（见 unpack_update）。
UPDATE_URL = 'https://github.com/yeezylife/embyToLocalPlayer/archive/refs/heads/main.zip'
CONFIG_NAME = 'embyToLocalPlayer_config.ini'

# 更新后安装目录只保留这些：utils/、主脚本、启动 bat 和本地配置。
# 源码包里其余文件（tests、README、embyBangumi 等）不解压，
# 以前更新残留的同名文件在更新成功后清理掉。
KEEP_ROOT_FILES = {'embyToLocalPlayer.py', 'embyToLocalPlayer_debug.bat'}
# Windows 启动器 exe：包里有就解压更新，包里没有也不报错、不清理
# 本地已有的（它不是未知文件清理名单里的一项）。
# 小写存放，比较时 rel.lower() 后查（见 unpack_update）。
OPTIONAL_ROOT_FILES = {'embytolocalplayer.exe'}
# 本地配置的全部合法命名（平台变体优先级高于 _config.ini，见 configs.py）：
# 任一存在都视为已有本地配置，永不覆盖、永不清理。
LOCAL_CONFIG_NAMES = {
    'embyToLocalPlayer-Windows.ini', 'embyToLocalPlayer-Linux.ini',
    'embyToLocalPlayer-Darwin.ini', 'embyToLocalPlayer-Android.ini',
    'embyToLocalPlayer.ini', CONFIG_NAME,
}
# 已知不需要的根目录条目：仓库文件、旧更新生成的 example/diff/zip、
# 旧 Release 包落在根目录的 mac 启动脚本。只清这份名单，不清未知文件——
# python_embed/、mpv_embed/、trakt_token.json、log.txt、个人配置变体等
# 本地独有文件不在名单里，更新不会动它们。
OBSOLETE_ROOT_NAMES = {
    '.gitignore', 'LICENSE', 'README.md', '__pycache__',
    'embyBangumi', 'embyDouban', 'embyEverywhere',
    'qbittorrent_webui_open_file', 'tests', 'user_script',
    'embyToLocalPlayer.zip', 'embyToLocalPlayer_example.ini',
    'embyToLocalPlayer_diff.ini',
    'etlp_run.command', 'etlp_run_via_screen.command',
}
# 包里必须齐全才动手，缺任一说明包结构不对，拒绝且不写不删。
REQUIRED_ENTRIES = KEEP_ROOT_FILES | {'utils/update.py', CONFIG_NAME}


def _archive_prefix(names):
    """由 config 文件在包内的位置反推顶层目录前缀。

    GitHub 源码包是 'embyToLocalPlayer-main/<文件>'，旧 Release 包是
    '<文件>' 直接在根目录，两种布局都认。找不到或出现多个候选说明
    包结构不对，抛 ValueError，调用方在写任何文件之前就会停下。
    """
    candidates = [name[:-len(CONFIG_NAME)] for name in names
                  if name == CONFIG_NAME or name.endswith('/' + CONFIG_NAME)]
    if len(candidates) != 1:
        raise ValueError(
            f'unexpected update archive layout: '
            f'{len(candidates)} {CONFIG_NAME} entries')
    return candidates[0]


def _relative_path(name, prefix):
    """校验包内路径并返回剥掉顶层目录后的相对路径，目录条目返回 None。"""
    if not name.startswith(prefix):
        raise ValueError(f'entry outside archive root: {name!r}')
    rel = name[len(prefix):]
    if not rel or rel.endswith('/'):
        return None
    # zip 规范用 '/'，但个别打包工具会写 '\'；统一成 '/' 再校验，
    # 避免 '..\evil' 在 Windows 上绕过 '..' 检查。
    parts = rel.replace('\\', '/').split('/')
    if any(part in ('', '.', '..') or ':' in part for part in parts):
        raise ValueError(f'unsafe path in update archive: {name!r}')
    return '/'.join(parts)


def _remove_path(path, errors):
    """删除文件/目录/符号链接，失败记入 errors 并继续清其余的。

    符号链接只删链接本身，绝不跟随到目标；只读文件/目录先放宽权限重试。
    """
    try:
        if os.path.islink(path) or not os.path.isdir(path):
            try:
                os.unlink(path)
            except PermissionError:
                os.chmod(path, stat.S_IRWXU)
                os.unlink(path)
            return
        os.chmod(path, stat.S_IRWXU)
        with os.scandir(path) as entries:
            for entry in entries:
                _remove_path(entry.path, errors)
        os.rmdir(path)
    except OSError as e:
        errors.append(f'{path}: {e}')


def _cleanup_install(cwd, manifest, zip_path, is_nt):
    """更新成功后清理：根目录已知旧条目 + utils 里不在新包清单内的文件。

    返回清理失败的说明列表（文件被占用等），失败不回滚已完成的更新。
    目录里有 .git 说明这是开发仓库而非安装目录，跳过清理防误删。
    """
    if os.path.exists(os.path.join(cwd, '.git')):
        print('cleaning skipped: .git found, looks like a dev checkout')
        return []
    errors = []
    removed = []
    obsolete = {name.lower() for name in OBSOLETE_ROOT_NAMES}
    zip_abs = os.path.normcase(os.path.abspath(zip_path))
    with os.scandir(cwd) as entries:
        for entry in entries:
            if entry.name.lower() in obsolete or \
                    os.path.normcase(os.path.abspath(entry.path)) == zip_abs:
                before = len(errors)
                _remove_path(entry.path, errors)
                if len(errors) == before:
                    removed.append(entry.name)

    # utils 按新包清单对齐：仓库里已删除的旧模块、__pycache__ 等一并清掉，
    # 免得过期代码还被 import 到。清单比较在 Windows 上不分大小写。
    keep = {rel.casefold() if is_nt else rel for rel in manifest}
    keep_dirs = set()
    for rel in keep:
        parts = rel.split('/')
        for i in range(1, len(parts)):
            keep_dirs.add('/'.join(parts[:i]))
    utils_dir = os.path.join(cwd, 'utils')
    for dirpath, dirnames, filenames in os.walk(utils_dir, topdown=False):
        for name in filenames:
            rel = os.path.relpath(os.path.join(dirpath, name), cwd)
            rel = rel.replace(os.sep, '/')
            if (rel.casefold() if is_nt else rel) not in keep:
                before = len(errors)
                _remove_path(os.path.join(dirpath, name), errors)
                if len(errors) == before:
                    removed.append(rel)
        for name in dirnames:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, cwd).replace(os.sep, '/')
            if os.path.islink(path):
                if (rel.casefold() if is_nt else rel) not in keep:
                    before = len(errors)
                    _remove_path(path, errors)
                    if len(errors) == before:
                        removed.append(rel)
            elif (rel.casefold() if is_nt else rel) not in keep_dirs:
                try:
                    os.rmdir(path)  # 只删已空的过期目录，非空说明有保留文件
                    removed.append(rel + '/')
                except OSError:
                    pass
    if removed:
        print('cleaned:', ', '.join(sorted(removed)))
    for error in errors:
        print(f'cleaning failed (update itself succeeded): {error}')
    return errors


def unpack_update(zip_path, cwd, is_nt=None):
    """把更新包的保留清单解压到 cwd，随后清理不需要的文件。

    只解压 utils/、embyToLocalPlayer.py、embyToLocalPlayer_debug.bat；
    不生成 example/diff。先全量校验（布局、必需文件、路径、重复条目、
    CRC）再写文件，包不对时现有安装一个字节都不动、也不清理。
    本地配置（任一合法命名）永不覆盖；一个都没有时才把包内 config
    写成 embyToLocalPlayer_config.ini，免得更新完无配置可用。
    返回清理失败的说明列表，空列表表示清理干净。
    """
    if is_nt is None:
        is_nt = os.name == 'nt'
    with zipfile.ZipFile(zip_path) as z:
        prefix = _archive_prefix(z.namelist())
        plan = []
        seen = set()
        for info in z.infolist():
            rel = _relative_path(info.filename, prefix)
            if rel is None:
                continue
            # Windows 文件系统不分大小写，'Utils/A.py' 与 'utils/a.py'
            # 是同一个文件，按重复条目拒绝而不是互相覆盖。
            key = rel.casefold() if is_nt else rel
            if key in seen:
                raise ValueError(f'duplicate entry in update archive: {rel!r}')
            seen.add(key)
            plan.append((info, rel))
        missing = REQUIRED_ENTRIES - {rel for _info, rel in plan}
        if missing:
            raise ValueError(
                f'update archive missing required entries: {sorted(missing)}')
        bad = z.testzip()
        if bad is not None:
            raise ValueError(f'corrupt entry in update archive: {bad!r}')

        manifest = set()
        for info, rel in plan:
            # Windows 文件名不分大小写：包里 exe 写成别的
            # 大小写也要认（落盘时用包里的名字）。
            if rel not in KEEP_ROOT_FILES \
                    and rel.lower() not in OPTIONAL_ROOT_FILES \
                    and not rel.startswith('utils/'):
                continue
            # 跳过判断一律小写比较：Windows 上大小写不同的同名文件
            # 照样会落到同一个位置。
            rel_lower = rel.lower()
            if is_nt and os.path.basename(rel_lower).startswith('etlp_run'):
                continue
            target = os.path.join(cwd, *rel.split('/'))
            if rel_lower.endswith('_config.ini') and os.path.exists(target):
                manifest.add(rel)
                continue
            folder = os.path.dirname(target)
            if folder:
                os.makedirs(folder, exist_ok=True)
            with z.open(info) as z_f, open(target, 'wb') as f:
                shutil.copyfileobj(z_f, f)
            manifest.add(rel)

        if not any(os.path.exists(os.path.join(cwd, name))
                   for name in LOCAL_CONFIG_NAMES):
            with open(os.path.join(cwd, CONFIG_NAME), 'wb') as f:
                f.write(z.read(prefix + CONFIG_NAME))
            print(f'no local config found, wrote default {CONFIG_NAME}')

    return _cleanup_install(cwd, manifest, zip_path, is_nt)


def main():
    cwd = configs.cwd
    print('#' * 50)

    # script_proxy 是剥 scheme 的 user:pass@host 形态，打印前打码。
    print('configs.script_proxy=', mask_sensitive_text(configs.script_proxy))
    print(f'downloading {UPDATE_URL} ...')
    zip_path = os.path.join(cwd, 'embyToLocalPlayer.zip')
    # 源码包约 1.2MB（旧 Release 包约 100KB），走代理时给足超时。
    requests_urllib(UPDATE_URL, save_path=zip_path, timeout=60)

    pycache = os.path.join(cwd, 'utils', '__pycache__')
    shutil.rmtree(pycache, ignore_errors=True)

    print('unpacking...')
    unpack_update(zip_path, cwd)
    print('update finished.')


if __name__ == '__main__':
    os.chdir(configs.cwd)
    main()
