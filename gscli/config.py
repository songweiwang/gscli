import shutil
import os
import platform
import sys
import time
from os.path import expanduser, exists, dirname
import re
from typing import TextIO
from configobj import ConfigObj


def config_location():
    if "XDG_CONFIG_HOME" in os.environ:
        return "%s/gscli/" % expanduser(os.environ["XDG_CONFIG_HOME"])
    elif platform.system() == "Windows":
        return os.getenv("USERPROFILE") + "\\AppData\\Local\\dbcli\\gscli\\"
    else:
        return expanduser("~/.config/gscli/")


_warned_paths = set()


def _warn_once(path, exc):
    """同一个文件只提示一次（配置在一次启动里会被读两遍）。"""
    path = expanduser(path)
    if path in _warned_paths:
        return
    _warned_paths.add(path)
    sys.stderr.write(
        "gscli: 配置文件 %s 解析失败，本次改用默认配置。\n"
        "       原因: %s\n" % (path, exc)
    )


def _strip_value_quotes(cfg):
    """去掉配置值外层成对的引号，对齐旧版 list_values=True 的解析结果。

    list_values=False 时 ConfigObj 不再剥引号：默认 gslirc 的 [colors] 写的是
    'bg:#008888 #ffffff'，读出来就带上了单引号，传给 pygments/prompt_toolkit
    会报 wrong color format（启动即崩）。这里递归把成对的 '...' / "..." 剥掉。
    """
    for key, value in list(cfg.items()):
        if isinstance(value, dict):
            _strip_value_quotes(value)
        elif (isinstance(value, str) and len(value) >= 2
              and value[0] == value[-1] and value[0] in ("'", '"')):
            cfg[key] = value[1:-1]
    return cfg


def _parse_config(path, encoding="utf-8"):
    """解析配置文件：以 list_values=False 为准，失败时回退旧版列表格式。

    2026-12 之前 ConfigObj 默认 list_values=True，[named queries] 里含逗号的
    SQL 被当列表处理；再经一次写盘后，含引号的元素会被加上引号转义
    （如 ``slow_sql = "SELECT a, 'x'", b FROM t``），这种行在
    list_values=False 下解析不了。这里回退旧解析方式，并把命名查询里的
    列表值拼回一行字符串，避免 _check_and_repair 把用户整份配置当坏文件重置。
    （旧数据已被拆过，个别引号/空格可能有残留，重新 \\ns 一次即可）。
    """
    try:
        cfg = ConfigObj(
            expanduser(path), interpolation=False, encoding=encoding,
            list_values=False,
        )
    except Exception:
        cfg = ConfigObj(
            expanduser(path), interpolation=False, encoding=encoding,
            list_values=True,
        )
        nq = cfg.get("named queries")
        if nq:
            for k, v in list(nq.items()):
                if isinstance(v, list):
                    nq[k] = ", ".join(str(x).strip('"') for x in v)
        return cfg
    return _strip_value_quotes(cfg)


def _load_user_config(path):
    """解析用户配置；语法错误只告警，不中断启动。

    ConfigObj 对语法很挑（例如不带引号的续行会直接 ParseError），一旦手改出这样的
    行，整个 CLI 就起不来了。这里退化成"忽略这一份、用默认值"，至少还能连库干活。

    list_values=False：ConfigObj 默认把值里的逗号当列表分隔符，于是
    ``[named queries]`` 里 ``slow = SELECT a, b FROM t`` 这种单行 SQL 读回来会变成
    ``['SELECT a', 'b FROM t']``，执行时当不成 SQL。命名查询存的都是整条 SQL，
    逗号是语法的一部分，必须原样保留。确实需要列表的项（如 gated_schemas）
    由使用方按逗号自行拆分，main._as_list 已兼容字符串。
    """
    try:
        return _parse_config(path)
    except Exception as exc:  # ParseError / IOError / UnicodeDecodeError ...
        _warn_once(path, exc)
        return ConfigObj(list_values=False)


def _quarantine_broken(path):
    """把解析不了的配置改名留档，返回留档路径；改名失败返回 None。

    这么做有两个原因：一是 ConfigObj 的报错对普通用户很难读懂，留着坏文件只会
    每次启动都崩；二是后面还会用同一个文件做 config_writer，坏文件留着的话，
    用户存一条命名查询就会把整个配置覆盖成只剩命名查询那一节。
    """
    backup = "%s.broken-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
    try:
        os.replace(path, backup)
        return backup
    except OSError:
        return None


def _check_and_repair(path):
    """启动前检查用户配置能否解析；坏了就留档并用默认配置重建。"""
    path = expanduser(path)
    if not exists(path):
        return
    try:
        _parse_config(path)
    except Exception as exc:
        backup = _quarantine_broken(path)
        if backup:
            sys.stderr.write(
                "gscli: 配置文件 %s 语法有误，已改名为 %s 并用默认配置重建。\n"
                "       原因: %s\n"
                "       如需保留原有设置，可对照留档文件手工修改。\n"
                % (path, backup, exc)
            )
        else:
            _warn_once(path, exc)


def load_config(usr_cfg, def_cfg=None):
    # avoid config merges when possible. For writing, we need an umerged config instance.
    # see https://github.com/dbcli/gscli/issues/1240 and https://github.com/DiffSK/configobj/issues/171
    if def_cfg:
        cfg = ConfigObj(list_values=False)
        cfg.merge(_strip_value_quotes(
            ConfigObj(def_cfg, interpolation=False, list_values=False)
        ))
        cfg.merge(_load_user_config(usr_cfg))
    else:
        cfg = _load_user_config(usr_cfg)
    cfg.filename = expanduser(usr_cfg)
    return cfg


def ensure_dir_exists(path):
    parent_dir = expanduser(dirname(path))
    os.makedirs(parent_dir, exist_ok=True)


def write_default_config(source, destination, overwrite=False):
    destination = expanduser(destination)
    if not overwrite and exists(destination):
        return

    ensure_dir_exists(destination)

    shutil.copyfile(source, destination)


def upgrade_config(config, def_config):
    cfg = load_config(config, def_config)
    cfg.write()


def get_config_filename(gslirc_file=None):
    return gslirc_file or "%sconfig" % config_location()


def get_config(gslirc_file=None):
    import gscli as _pkg
    package_root = os.path.dirname(_pkg.__file__ or __file__)

    gslirc_file = get_config_filename(gslirc_file)

    default_config = os.path.join(package_root, "gslirc")
    # 用户配置语法坏掉时先留档再重建，否则整个 CLI 起不来
    _check_and_repair(gslirc_file)
    write_default_config(default_config, gslirc_file)

    return load_config(gslirc_file, default_config)


def get_casing_file(config):
    casing_file = config["main"]["casing_file"]
    if casing_file == "default":
        casing_file = config_location() + "casing"
    return casing_file


def skip_initial_comment(f_stream: TextIO) -> int:
    """
    Initial comment in ~/.gs_service.conf is not always marked with '#'
    which crashes the parser. This function takes a file object and
    "rewinds" it to the beginning of the first section,
    from where on it can be parsed safely

    :return: number of skipped lines
    """
    section_regex = r"\s*\["
    pos = f_stream.tell()
    lines_skipped = 0
    while True:
        line = f_stream.readline()
        if line == "":
            break
        if re.match(section_regex, line) is not None:
            f_stream.seek(pos)
            break
        else:
            pos += len(line)
            lines_skipped += 1
    return lines_skipped
