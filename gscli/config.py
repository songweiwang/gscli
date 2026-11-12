import shutil
import os
import platform
import sys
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


def _load_user_config(path):
    """解析用户配置；语法错误只告警，不中断启动。

    ConfigObj 对语法很挑（例如不带引号的续行会直接 ParseError），一旦用户手改出
    这样的行，整个 CLI 就起不来了。这里退化成"忽略用户配置、用默认值"，至少
    还能连库干活，并把原因打到 stderr。
    """
    try:
        return ConfigObj(expanduser(path), interpolation=False, encoding="utf-8")
    except Exception as exc:  # ParseError / IOError / UnicodeDecodeError ...
        sys.stderr.write(
            "gscli: 配置文件 %s 解析失败，本次忽略该文件、改用默认配置。\n"
            "       原因: %s\n" % (expanduser(path), exc)
        )
        return ConfigObj()


def load_config(usr_cfg, def_cfg=None):
    # avoid config merges when possible. For writing, we need an umerged config instance.
    # see https://github.com/dbcli/gscli/issues/1240 and https://github.com/DiffSK/configobj/issues/171
    if def_cfg:
        cfg = ConfigObj()
        cfg.merge(ConfigObj(def_cfg, interpolation=False))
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
