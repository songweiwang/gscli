"""
gsspecial - GaussDB backslash commands for gscli.

GaussDB uses pg_catalog system tables (maintained for PG-compatible access),
plus GaussDB-specific schemas (dbe_perf, sys, etc.).
"""

import atexit
import contextlib
import logging
import re
import subprocess
import threading
import time
from collections import OrderedDict


def _sql_name_pattern(pattern):
    """把 psql 风格的写法转成锚定正则，返回 (schema_re, name_re)。

    规则与 psql 一致：
      - 不带引号的字母先转小写（PG 里未加引号的标识符就是小写）
      - ``*`` -> ``.*``，``?`` -> ``.``
      - 第一个不在引号里的 ``.`` 是 schema 和名字的分隔
      - 双引号内的内容原样保留（区分大小写），正则元字符转义
    """
    if not pattern:
        return None, None

    inquotes = False
    relname = ""
    schema = None
    i = 0
    n = len(pattern)
    while i < n:
        c = pattern[i]
        if c == '"':
            if inquotes and i + 1 < n and pattern[i + 1] == '"':
                relname += '"'
                i += 1
            else:
                inquotes = not inquotes
        elif not inquotes and c.isupper():
            relname += c.lower()
        elif not inquotes and c == "*":
            relname += ".*"
        elif not inquotes and c == "?":
            relname += "."
        elif not inquotes and c == ".":
            schema = relname
            relname = ""
        else:
            # $ 一律当普通字符；引号内的正则元字符要转义
            if c == "$" or (inquotes and c in "|*+?()[]{}.^\\"):
                relname += "\\"
            relname += c
        i += 1

    relname_re = "^(%s)$" % relname
    schema_re = "^(%s)$" % schema if schema is not None else None
    return schema_re, relname_re


def _sanitize_identifier(name):
    """Sanitize a SQL identifier (schema/table/column name).

    Only allows alphanumeric and underscore. Rejects anything with
    SQL metacharacters.
    """
    if not name:
        return name
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', name):
        return None  # Invalid identifier
    return name


_logger = logging.getLogger(__name__)

# 不带 schema 前缀时排除系统 schema 的条件（和 psql 一致）。
# 一旦用户写了 schema.（如 \di pg_catalog.*），这些排除要全部让位，
# 否则 psql 里能看的系统对象在 gscli 里永远看不到。
_SYSTEM_SCHEMA_EXCLUSIONS = (
    "n.nspname <> 'pg_catalog'",
    "n.nspname <> 'information_schema'",
    "n.nspname !~ '^pg_toast'",
)

class _DiagChannel:
    """诊断用的旁路连接：补主连接缺的那一侧（本地主 → 连备库，本地备 → 连主库）。

    懒建：第一次执行诊断命令时才连，连不上不影响主连接。
    回收：空闲 IDLE_TIMEOUT 秒关闭（滑动计时），或者建立后超过
    MAX_LIFETIME 秒强制重建（绝对上限），防止被低频使用刷成事实上的常驻连接。

    一次性：通道只服务一个目标角色。调用方请求的 target_session_attrs 与
    当前连接不一致时就丢弃重建（例如 -a 会话先查备库、之后某处要查主库）。

    并发：查询期间持 _lock，Timer 到点抢不到锁就置 _pending_close，本次
    查询照常返回、返回后再关。psycopg2 的连接不是线程安全的，后台线程直接
    close 一条正在用的连接会炸。

    失效：executor 每次重连都会推进 conn_generation，代次不一致说明发生过
    主备切换，旧连接可能还挂在已经降级的节点上，必须丢弃重建。
    """

    IDLE_TIMEOUT = 300      # 空闲 5 分钟就关
    MAX_LIFETIME = 600      # 建立后最长 10 分钟，强制重建
    CONNECT_TIMEOUT = 5     # 旁路节点不通时快速失败，别把终端卡死

    def __init__(self, executor_provider):
        self._executor = executor_provider
        self._lock = threading.RLock()
        self._conn = None
        self._info = {}
        self._target = None
        self._generation = -1
        self._created_at = 0.0
        self._last_used = 0.0
        self._timer = None
        self._pending_close = False
        self._last_error = None
        self.created_count = 0
        self.closed_count = 0

    # ── 对外接口 ──────────────────────────────────────────────────

    @contextlib.contextmanager
    def session(self, target_session_attrs="read-write"):
        """借一条旁路连接；退出时刷新空闲计时。建不出来会抛异常。

        target_session_attrs: 'read-write'（连主库）或 'read-only'（连备库）。
        与已建连接的 target 不一致就丢弃重建。

        进入时先停掉空闲计时器：正在查询不算空闲，免得查到一半被 Timer
        判成超时。退出时重新计 5 分钟（滑动），所以连续诊断永远复用同一条。
        """
        with self._lock:
            conn = self._ensure_locked(target_session_attrs)
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            try:
                yield conn
            finally:
                self._pending_close = False
                self._touch_locked()

    def info(self):
        with self._lock:
            return dict(self._info)

    def status(self):
        with self._lock:
            now = time.time()
            opened = self._conn is not None
            st = {
                "open": opened,
                "host": self._info.get("host"),
                "port": self._info.get("port"),
                "in_recovery": self._info.get("in_recovery"),
                "target": self._target,
                "created": self.created_count,
                "closed": self.closed_count,
                "last_error": self._last_error,
            }
            if opened:
                st["idle_left"] = max(0.0, self.IDLE_TIMEOUT - (now - self._last_used))
                st["life_left"] = max(0.0, self.MAX_LIFETIME - (now - self._created_at))
            return st

    def close(self, reason="manual"):
        with self._lock:
            self._close_locked(reason)

    # ── 内部实现 ──────────────────────────────────────────────────

    def _ensure_locked(self, target="read-write"):
        now = time.time()
        if self._conn is not None and self._target != target:
            # 请求的目标角色变了（-a 会话里查备库 / 查主库），旧连接不能复用
            self._close_locked("target changed")
        if self._conn is not None:
            ex = self._executor()
            stale = (
                getattr(self._conn, "closed", 0)
                or self._pending_close
                or (now - self._created_at) > self.MAX_LIFETIME
                or (ex is not None and ex.conn_generation != self._generation)
            )
            if stale:
                self._close_locked("stale")

        if self._conn is None:
            ex = self._executor()
            if ex is None:
                raise RuntimeError("诊断通道未就绪（executor 未注入）")
            try:
                conn, info = ex.new_diag_connection(
                    target_session_attrs=target,
                    connect_timeout=self.CONNECT_TIMEOUT,
                )
            except Exception as e:
                self._last_error = "%s: %s" % (e.__class__.__name__, str(e).strip())
                raise
            self._conn = conn
            self._info = info or {}
            self._target = target
            self._generation = ex.conn_generation
            self._created_at = now
            self._last_used = now
            self._last_error = None
            self.created_count += 1
        return self._conn

    def _touch_locked(self):
        self._last_used = time.time()
        if self._timer is not None:
            self._timer.cancel()
        timer = threading.Timer(self.IDLE_TIMEOUT, self._on_idle)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _on_idle(self):
        # 主线程可能正在这条连接上跑查询，抢不到锁就打标记，等这次用完再关
        if not self._lock.acquire(blocking=False):
            self._pending_close = True
            return
        try:
            self._close_locked("idle timeout")
        finally:
            self._lock.release()

    def _close_locked(self, reason=""):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        conn, self._conn = self._conn, None
        self._info = {}
        self._target = None
        self._generation = -1
        self._created_at = 0.0
        self._pending_close = False
        if conn is not None:
            try:
                conn.close()
            except Exception as e:
                _logger.debug("关闭诊断连接失败: %r", e)
            self.closed_count += 1
            _logger.debug("诊断连接已关闭（%s）", reason)


# Command argument types
NO_QUERY = 0
QUERY = 1


class CommandNotFound(Exception):
    pass


class GSSpecialCommand:
    """A single backslash command."""

    def __init__(self, handler, command, syntax, description,
                 arg_type=QUERY, case_sensitive=False, aliases=()):
        self.handler = handler
        self.command = command
        self.syntax = syntax
        self.description = description
        self.arg_type = arg_type
        self.case_sensitive = case_sensitive
        self.aliases = aliases


class GSSpecial:
    """GaussDB special (backslash) commands manager."""

    def __init__(self):
        self.commands = OrderedDict()
        self.timing_enabled = False
        self.expanded_output = False
        self.auto_expand = False
        self.pager_config = "on"
        # 当前正在执行的游标：\d 之类的命令要自己查库拼输出，从这儿取
        self.current_cursor = None
        # pg_partition 是不是 GaussDB 那套（有 parentid），首次 \d/\dt 时探测后缓存
        self._part_capable = None
        # 诊断旁路连接：复用主连接的参数与节点身份，由 main 建好 executor 后注入
        self._executor = None
        self._diag = None
        self._register_builtin_commands()

    def register(self, handler, command, syntax, description,
                 arg_type=QUERY, case_sensitive=False, aliases=()):
        """Register a backslash command."""
        cmd = GSSpecialCommand(
            handler, command, syntax, description,
            arg_type, case_sensitive, aliases
        )
        self.commands[command] = cmd
        for alias in aliases:
            self.commands[alias] = cmd

    def _register_builtin_commands(self):
        """Register built-in GaussDB backslash commands."""
        # 本机 shell 命令（psql 的 \!），直接继承终端，交互式命令也能用
        self.register(
            self._cmd_shell, '\\!', '\\! [command]',
            'Execute a shell command on the local machine.',
            arg_type=QUERY,
        )
        # Database info
        self.register(
            self._cmd_list_databases, '\\l', '\\l',
            'List all databases.',
            arg_type=NO_QUERY,
        )
        # Table commands
        self.register(
            self._cmd_list_tables, '\\dt', '\\dt[+] [pattern]',
            'List tables.',
            arg_type=QUERY,
            aliases=('\\dt+',),
        )
        # Index commands
        self.register(
            self._cmd_list_indexes, '\\di', '\\di[+] [pattern]',
            'List indexes.',
            arg_type=QUERY,
            aliases=('\\di+',),
        )
        # View commands
        self.register(
            self._cmd_list_views, '\\dv', '\\dv[+] [pattern]',
            'List views.',
            arg_type=QUERY,
            aliases=('\\dv+',),
        )
        # Sequence commands
        self.register(
            self._cmd_list_sequences, '\\ds', '\\ds[+] [pattern]',
            'List sequences.',
            arg_type=QUERY,
            aliases=('\\ds+',),
        )
        # Function commands
        self.register(
            self._cmd_list_functions, '\\df', '\\df[+] [pattern]',
            'List functions.',
            arg_type=QUERY,
            aliases=('\\df+',),
        )
        # Schema commands
        self.register(
            self._cmd_list_schemas, '\\dn', '\\dn[+] [pattern]',
            'List schemas.',
            arg_type=NO_QUERY,
            aliases=('\\dn+',),
        )
        # User/role commands
        self.register(
            self._cmd_list_users, '\\du', '\\du[+] [pattern]',
            'List roles/users.',
            arg_type=NO_QUERY,
            aliases=('\\du+',),
        )
        # Table description
        self.register(
            self._cmd_describe_table, '\\d', '\\d[+] [pattern]',
            'Describe table/view/index/sequence (columns, indexes, constraints).',
            arg_type=QUERY,
            aliases=('\\d+',),
        )
        # 权限
        self.register(
            self._cmd_privileges, '\\dp', '\\dp [pattern]',
            'List access privileges of tables/views/sequences.',
            aliases=('\\z', '\\dp+', '\\z+'),
        )
        self.register(
            self._cmd_default_privileges, '\\ddp', '\\ddp [pattern]',
            'List default access privileges.',
            aliases=('\\ddp+',),
        )
        # 其他对象清单
        self.register(
            self._cmd_list_matviews, '\\dm', '\\dm[+] [pattern]',
            'List materialized views.',
            aliases=('\\dm+',),
        )
        self.register(
            self._cmd_list_types, '\\dT', '\\dT[+] [pattern]',
            'List data types.',
            aliases=('\\dT+',),
        )
        self.register(
            self._cmd_list_domains, '\\dD', '\\dD[+] [pattern]',
            'List domains.',
            aliases=('\\dD+',),
        )
        self.register(
            self._cmd_list_foreign_tables, '\\dE', '\\dE[+] [pattern]',
            'List foreign tables.',
            aliases=('\\dE+',),
        )
        self.register(
            self._cmd_list_ts_configs, '\\dF', '\\dF[+] [pattern]',
            'List text search configurations.',
            aliases=('\\dF+',),
        )
        self.register(
            self._cmd_list_operators, '\\do', '\\do[+] [pattern]',
            'List operators.',
            aliases=('\\do+',),
        )
        self.register(
            self._cmd_list_tablespaces, '\\db', '\\db[+] [pattern]',
            'List tablespaces.',
            aliases=('\\db+',),
        )
        self.register(
            self._cmd_list_extensions, '\\dx', '\\dx[+] [pattern]',
            'List installed extensions.',
            aliases=('\\dx+',),
        )
        # 函数定义
        self.register(
            self._cmd_show_function, '\\sf', '\\sf[+] [funcname]',
            'Show a function definition.',
        )

        # GaussDB-specific: version info
        self.register(
            self._cmd_gaussdb_version, '\\version', '\\version',
            'Show GaussDB version information.',
            arg_type=NO_QUERY,
        )
        # GaussDB-specific: compatibility mode
        self.register(
            self._cmd_compat_mode, '\\compat', '\\compat',
            'Show database compatibility mode.',
            arg_type=NO_QUERY,
        )
        # GaussDB-specific: node info (distributed)
        self.register(
            self._cmd_node_info, '\\nodes', '\\nodes',
            'Show GaussDB node information.',
            arg_type=NO_QUERY,
        )
        # GaussDB-specific: performance stats
        self.register(
            self._cmd_perf_stats, '\\perf', '\\perf',
            'Show cumulative performance statistics for the current database (pg_stat_database).',
            arg_type=NO_QUERY,
        )
        # GaussDB-specific: workload info
        self.register(
            self._cmd_workload, '\\workload', '\\workload',
            'Show workload group and resource pool information.',
            arg_type=NO_QUERY,
        )
        # 性能诊断：全部走 pg_catalog 原生视图，不依赖 dbe_perf 权限
        # （生产账号通常没有 sysadmin/monadmin，statement_history 也查不了）
        self.register(
            self._cmd_slow, '\\slow', '\\slow [seconds] [--sql]',
            'Show running statements slower than N seconds (default 1).'
            ' --sql prints the SQL without running it.',
            arg_type=NO_QUERY,
        )
        self.register(
            self._cmd_xact, '\\xact', '\\xact [seconds] [--sql]',
            'Show transactions running longer than N seconds (default 60).'
            ' --sql prints the SQL without running it.',
            arg_type=NO_QUERY,
        )
        self.register(
            self._cmd_lock, '\\lock', '\\lock [--sql]',
            'Show lock waits with blocking session details.'
            ' --sql prints the SQL without running it.',
            arg_type=NO_QUERY,
        )
        self.register(
            self._cmd_diag, '\\diag', '\\diag',
            'Show diagnostic channel status (primary link, TTL, session visibility).',
            arg_type=NO_QUERY,
        )
        self.register(
            self._cmd_tablestat, '\\tablestat', '\\tablestat [pattern]',
            'Show table scan statistics; optional [schema.]table pattern.',
            arg_type=NO_QUERY,
        )
        self.register(
            self._cmd_idxstat, '\\idxstat', '\\idxstat',
            'Show unused non-unique indexes (idx_scan = 0).',
            arg_type=NO_QUERY,
        )
        # 表信息与占用大小（集中式部署没有分布/分片概念，只给元信息与体积）
        self.register(
            self._cmd_distribution, '\\dist', '\\dist [pattern]',
            'Show schema, type and size of tables matching pattern.',
            arg_type=QUERY,
        )
        # Encoding
        self.register(
            self._cmd_encoding, '\\encoding', '\\encoding',
            'Show client encoding.',
            arg_type=NO_QUERY,
        )

    def execute(self, cur, sql):
        """Try to execute sql as a special command.

        :param cur: cursor (can be None for NO_QUERY commands)
        :param sql: the SQL text to try
        :return: generator of (title, rows, headers, status, ..., is_special) tuples
        :raises CommandNotFound: if sql is not a special command
        """
        # Normalize: extract the command part
        stripped = sql.strip()

        # Split command and argument
        parts = stripped.split(None, 1)
        command = parts[0]
        arg = parts[1] if len(parts) > 1 else ""

        # Try exact match first, then case-insensitive
        cmd = self.commands.get(command)
        if cmd is None:
            # Try case-insensitive match
            for key, val in self.commands.items():
                if key.lower() == command.lower():
                    cmd = val
                    break

        if cmd is None:
            raise CommandNotFound(sql)

        # 把游标挂到 self 上供 handler 取用（\d 要自己查库拼索引/约束段落）。
        # \i 里可能递归调用 execute，所以保存/恢复而不是直接清空。
        previous = self.current_cursor
        self.current_cursor = cur
        try:
            yield from cmd.handler(pattern=arg, verbose='+' in command)
        finally:
            self.current_cursor = previous

    # ---- Built-in command handlers ----

    def _cmd_shell(self, pattern="", **_):
        """\\!：在本机执行 shell 命令（与 psql 一致）。

        用标准库 subprocess，不引入额外依赖；子进程直接继承 stdin/stdout/stderr，
        所以 less / vim 这类交互式命令也能正常用。
        """
        command = (pattern or "").strip()
        if not command:
            yield (None, None, None, "\\!: 缺少要执行的命令，用法：\\! <shell command>")
            return
        try:
            returncode = subprocess.call(command, shell=True)
        except OSError as exc:
            yield (None, None, None, "\\!: 执行失败：%s" % exc)
            return
        if returncode:
            yield (None, None, None, "\\!: 命令退出码 %d" % returncode)

    def _cmd_list_databases(self, pattern="", **_):
        """List all databases."""
        query = """
            SELECT d.datname AS "Name",
                   pg_catalog.pg_get_userbyid(d.datdba) AS "Owner",
                   pg_catalog.pg_encoding_to_char(d.encoding) AS "Encoding",
                   d.datcollate AS "Collation"
            FROM pg_catalog.pg_database d
            ORDER BY 1"""
        yield (None, None, None, None, query, True, True)

    # psql/pgcli 的 relkind -> Type 文案（\d 系列的 Type 列）
    _RELKIND_LABEL = {
        "r": "table",
        "p": "partitioned table",
        "v": "view",
        "m": "materialized view",
        "i": "index",
        "S": "sequence",
        "s": "special",
        "f": "foreign table",
    }

    @staticmethod
    def _sql_literal(text):
        return "'%s'" % str(text).replace("'", "''")

    def _gaussdb_partition_capable(self):
        """当前库的 pg_partition 是不是 GaussDB 那套（有 parentid 列）。

        纯 PG 10+ 的 pg_partition 是 pg_class 的继承表，只有 parttype，**没有 parentid**，
        分区关系走 pg_inherits，所以拿 parentid 当判据。探测结果缓存在实例上。
        没有可用连接（还没连上库）时不缓存，等下次再说。
        """
        cached = getattr(self, "_part_capable", None)
        if cached is not None:
            return cached
        cur = getattr(self, "current_cursor", None)
        if cur is None or getattr(cur, "connection", None) is None:
            return False
        probe = None
        ok = False
        try:
            probe = cur.connection.cursor()
            probe.execute("SELECT oid, parentid FROM pg_catalog.pg_partition LIMIT 0")
            ok = True
        except Exception as exc:
            _logger.debug("探测 pg_partition.parentid 失败: %r", exc)
        finally:
            if probe is not None:
                try:
                    probe.close()
                except Exception:
                    pass
        self._part_capable = ok
        return ok

    def _name_conditions(self, pattern, schema_col, name_col,
                         visible_sql=None, system_exclusions=()):
        r"""把 psql 风格的 ``[schema.]name`` 转成一组 ``AND`` 条件。

        规则与 ``\dt`` / psql 完全一致：

        - 带 schema 前缀（``sch.*``、``pg_catalog.*``）→ 只按 schema 正则过滤，
          **不加** visible 可见性条件、**不加**系统 schema 排除，这样
          ``\di sch.*`` 能列到 search_path 之外的对象
        - 不带前缀 → 先用 ``system_exclusions`` 排掉系统 schema，再按
          ``visible_sql`` 做 search_path 可见性过滤
        - ``schema_col`` 为 None 表示该命令没有 schema 维度（``\dn`` / ``\db`` /
          ``\dx``），只按 name 正则过滤

        正则统一走 ``pg_catalog.~`` + ``_sql_literal`` 转义（这些 handler 只能
        yield 一段 SQL 文本，executor 那边是 ``cur.execute(sql)`` 不带参数，
        所以不能像 ``_resolve_relations`` 那样用 %s 占位符）。
        """
        schema_re, name_re = _sql_name_pattern(pattern)
        conds = []
        if schema_col is not None:
            if schema_re:
                conds.append("%s OPERATOR(pg_catalog.~) %s"
                             % (schema_col, self._sql_literal(schema_re)))
            else:
                conds.extend(system_exclusions)
                if visible_sql:
                    conds.append(visible_sql)
        if name_re:
            conds.append("%s OPERATOR(pg_catalog.~) %s"
                         % (name_col, self._sql_literal(name_re)))
        return conds

    def _add_name_filter(self, query, pattern, schema_col, name_col,
                         visible_sql=None, system_exclusions=()):
        """把 ``_name_conditions`` 的条件追加到已有 WHERE 的 query 后面。"""
        for cond in self._name_conditions(
                pattern, schema_col, name_col, visible_sql, system_exclusions):
            query += "\n              AND " + cond
        return query

    def _list_objects(self, kinds, pattern="", verbose=False):
        """\\dt / \\dv / \\dm / \\ds / \\d 共用的列表查询（对齐 pgspecial.list_objects）。

        - 列固定为 Schema / Name / Type / Owner，`+` 追加 Size / Description
        - pattern 走 psql 规则（schema.表、`*` `?` 通配、双引号保留大小写），
          不再用 ILIKE，和 \\d 的解析保持一致
        """
        verbose_cols = ""
        if verbose:
            verbose_cols = (""",
                pg_catalog.pg_size_pretty(pg_catalog.pg_table_size(c.oid)) AS "Size",
                pg_catalog.obj_description(c.oid, 'pg_class') AS "Description" """)

        # GaussDB 的分区表 relkind 也是 'r'，单看 relkind 会一律标成 table，
        # 借 pg_partition 再分一次（纯 PG 没这列，探测不到就用原来的文案）
        split_r = "r" in kinds and self._gaussdb_partition_capable()
        cases = []
        for k in kinds:
            if k not in self._RELKIND_LABEL:
                continue
            if k == "r" and split_r:
                cases.append(
                    "WHEN 'r' THEN CASE WHEN EXISTS ("
                    "SELECT 1 FROM pg_catalog.pg_partition pt"
                    " WHERE pt.parentid = c.oid AND pt.parttype = 'r')"
                    " THEN 'partitioned table' ELSE 'table' END"
                )
            else:
                cases.append("WHEN '%s' THEN '%s'" % (k, self._RELKIND_LABEL[k]))
        cases = " ".join(cases)
        sql = """
            SELECT n.nspname AS "Schema",
                   c.relname AS "Name",
                   CASE c.relkind %s END AS "Type",
                   pg_catalog.pg_get_userbyid(c.relowner) AS "Owner"%s
            FROM pg_catalog.pg_class c
            LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN (%s)""" % (
            cases,
            verbose_cols,
            ", ".join("'%s'" % k for k in kinds),
        )

        # 和 pgspecial 一致：不带 schema 时只看 search_path 可见的，排除系统 schema；
        # 带 schema 前缀（\dt sch.*）时不加 visible、也不排除系统 schema
        sql = self._add_name_filter(
            sql, pattern, "n.nspname", "c.relname",
            "pg_catalog.pg_table_is_visible(c.oid)",
            _SYSTEM_SCHEMA_EXCLUSIONS,
        )
        sql += "\n            ORDER BY 1, 2"
        yield (None, None, None, None, sql, True, True)

    def _cmd_list_tables(self, pattern="", verbose=False, **_):
        """\\dt：普通表 + 分区表（外部表归 \\dE，与 psql/pgcli 一致）。"""
        yield from self._list_objects(("r", "p"), pattern, verbose)

    def _cmd_list_indexes(self, pattern="", verbose=False, **_):
        """List indexes."""
        if verbose:
            cols = """
                n.nspname AS "Schema",
                c.relname AS "Name",
                pg_catalog.pg_get_userbyid(c.relowner) AS "Owner",
                tc.relname AS "Table",
                am.amname AS "Type",
                pg_catalog.pg_size_pretty(pg_catalog.pg_relation_size(c.oid)) AS "Size"
            """
        else:
            cols = """
                n.nspname AS "Schema",
                c.relname AS "Name",
                tc.relname AS "Table",
                am.amname AS "Type"
            """
        query = f"""
            SELECT {cols}
            FROM pg_catalog.pg_index i
            JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
            JOIN pg_catalog.pg_class tc ON tc.oid = i.indrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_catalog.pg_am am ON am.oid = c.relam
            WHERE true"""
        # \di sch.* 要能列 search_path 之外的索引：带 schema 前缀时不加 visible 条件
        query = self._add_name_filter(
            query, pattern, "n.nspname", "c.relname",
            "pg_catalog.pg_table_is_visible(c.oid)",
            _SYSTEM_SCHEMA_EXCLUSIONS,
        )
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

    def _cmd_list_views(self, pattern="", verbose=False, **_):
        """\\dv：视图（物化视图由 \\dm 列，与 psql/pgcli 一致）。"""
        yield from self._list_objects(("v", "s"), pattern, verbose)

    def _cmd_list_sequences(self, pattern="", verbose=False, **_):
        """\\ds：序列。"""
        yield from self._list_objects(("S", "s"), pattern, verbose)

    def _cmd_list_functions(self, pattern="", verbose=False, **_):
        """List functions."""
        if verbose:
            cols = """
                n.nspname AS "Schema",
                p.proname AS "Name",
                pg_catalog.pg_get_function_result(p.oid) AS "Result data type",
                pg_catalog.pg_get_function_arguments(p.oid) AS "Argument data types",
                CASE p.prokind
                    WHEN 'a' THEN 'agg'
                    WHEN 'w' THEN 'window'
                    WHEN 'p' THEN 'proc'
                    ELSE 'func'
                END AS "Type"
            """
        else:
            cols = """
                n.nspname AS "Schema",
                p.proname AS "Name",
                pg_catalog.pg_get_function_result(p.oid) AS "Result data type",
                pg_catalog.pg_get_function_arguments(p.oid) AS "Argument data types"
            """
        query = f"""
            SELECT {cols}
            FROM pg_catalog.pg_proc p
            LEFT JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
            WHERE true"""
        # \df sch.* 同理：带 schema 前缀时不加 pg_function_is_visible
        query = self._add_name_filter(
            query, pattern, "n.nspname", "p.proname",
            "pg_catalog.pg_function_is_visible(p.oid)",
            _SYSTEM_SCHEMA_EXCLUSIONS,
        )
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

    def _cmd_list_schemas(self, pattern="", **_):
        r"""\dn[+] [pattern]：schema。psql 的排除规则照旧，pattern 按名匹配。"""
        query = """
            SELECT n.nspname AS "Name",
                   pg_catalog.pg_get_userbyid(n.nspowner) AS "Owner"
            FROM pg_catalog.pg_namespace n
            WHERE n.nspname !~ '^pg_'
              AND n.nspname <> 'information_schema'"""
        # schema 本身就是"名字"，没有 schema 维度，所以 schema_col 传 None
        for cond in self._name_conditions(pattern, None, "n.nspname"):
            query += "\n              AND " + cond
        query += "\n            ORDER BY 1"""
        yield (None, None, None, None, query, True, True)

    def _cmd_list_users(self, pattern="", **_):
        """List roles/users."""
        query = """
            SELECT r.rolname AS "Role name",
                   ARRAY(SELECT b.rolname
                         FROM pg_catalog.pg_auth_members m
                         JOIN pg_catalog.pg_roles b ON (m.roleid = b.oid)
                         WHERE m.member = r.oid) AS "Member of",
                   r.rolsuper AS "Super?",
                   r.rolinherit AS "Inherit?",
                   r.rolcreaterole AS "Create role?",
                   r.rolcreatedb AS "Create DB?",
                   r.rolcanlogin AS "Can login?"
            FROM pg_catalog.pg_roles r
            WHERE r.rolname !~ '^pg_'"""
        for cond in self._name_conditions(pattern, None, "r.rolname"):
            query += "\n              AND " + cond
        query += "\n            ORDER BY 1"""
        yield (None, None, None, None, query, True, True)

    # ---- 权限 ----

    def _cmd_privileges(self, pattern="", verbose=False, **_):
        r"""\dp / \z：看表/视图/序列的 ACL。"""
        cols = """
                n.nspname AS "Schema",
                c.relname AS "Name",
                CASE c.relkind
                    WHEN 'r' THEN 'table'
                    WHEN 'p' THEN 'partitioned table'
                    WHEN 'v' THEN 'view'
                    WHEN 'm' THEN 'materialized view'
                    WHEN 'S' THEN 'sequence'
                    WHEN 'f' THEN 'foreign table'
                END AS "Type",
                COALESCE(pg_catalog.array_to_string(c.relacl, chr(10)),
                         '(owner default)') AS "Access privileges\""""
        if verbose:
            cols += """,
                pg_catalog.pg_get_userbyid(c.relowner) AS "Owner\""""
        query = """
            SELECT %s
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')""" % cols
        query = self._add_name_filter(
            query, pattern, "n.nspname", "c.relname",
            "pg_catalog.pg_table_is_visible(c.oid)",
            _SYSTEM_SCHEMA_EXCLUSIONS,
        )
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

    def _cmd_default_privileges(self, pattern="", verbose=False, **_):
        r"""\ddp [pattern]：默认权限（ALTER DEFAULT PRIVILEGES）。

        和 psql 一致：pattern 同时匹配 schema 名和属主名（OR），任一侧命中就列；
        schema 为空的记录是全局默认权限（没有 IN SCHEMA），只能靠属主名命中。
        """
        query = """
            SELECT pg_catalog.pg_get_userbyid(d.defaclrole) AS "Owner",
                   COALESCE(n.nspname, '') AS "Schema",
                   CASE d.defaclobjtype
                       WHEN 'r' THEN 'table'
                       WHEN 'S' THEN 'sequence'
                       WHEN 'f' THEN 'function'
                       WHEN 'T' THEN 'type'
                       WHEN 'n' THEN 'schema'
                   END AS "Type",
                   COALESCE(pg_catalog.array_to_string(d.defaclacl, chr(10)), '')
                       AS "Access privileges"
            FROM pg_catalog.pg_default_acl d
            LEFT JOIN pg_catalog.pg_namespace n ON n.oid = d.defaclnamespace"""
        _, name_re = _sql_name_pattern(pattern)
        if name_re:
            rex = self._sql_literal(name_re)
            query += ("""
            WHERE n.nspname OPERATOR(pg_catalog.~) %s
               OR pg_catalog.pg_get_userbyid(d.defaclrole)
                  OPERATOR(pg_catalog.~) %s""" % (rex, rex))
        query += "\n            ORDER BY 1, 2, 3"
        yield (None, None, None, None, query, True, True)

    # ---- 其他对象清单 ----

    def _cmd_list_matviews(self, pattern="", verbose=False, **_):
        r"""\dm：物化视图。"""
        yield from self._list_objects(("m", "s"), pattern, verbose)

    def _cmd_list_types(self, pattern="", verbose=False, **_):
        r"""\dT：数据类型（不含数组类型）。"""
        query = """
            SELECT n.nspname AS "Schema",
                   t.typname AS "Name",
                   pg_catalog.obj_description(t.oid, 'pg_type') AS "Description"
            FROM pg_catalog.pg_type t
            LEFT JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace
            WHERE (t.typrelid = 0
                   OR (SELECT c.relkind = 'c'
                         FROM pg_catalog.pg_class c WHERE c.oid = t.typrelid))
              AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_type el
                               WHERE el.oid = t.typelem AND el.typarray = t.oid)"""
        query = self._add_name_filter(
            query, pattern, "n.nspname", "t.typname", None,
            ("n.nspname <> 'pg_catalog'",
             "n.nspname <> 'information_schema'"),
        )
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

    def _cmd_list_domains(self, pattern="", verbose=False, **_):
        r"""\dD：domain。"""
        query = """
            SELECT n.nspname AS "Schema",
                   t.typname AS "Name",
                   pg_catalog.format_type(t.typbasetype, t.typtypmod) AS "Type",
                   CASE WHEN t.typnotnull THEN 'not null' ELSE '' END AS "Nullable",
                   COALESCE(t.typdefault, '') AS "Default"
            FROM pg_catalog.pg_type t
            JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace
            WHERE t.typtype = 'd'"""
        # domain 本来就不限 schema，这里只补 schema. / 名字两段过滤
        query = self._add_name_filter(query, pattern, "n.nspname", "t.typname")
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

    def _cmd_list_foreign_tables(self, pattern="", verbose=False, **_):
        r"""\dE：外部表。"""
        query = """
            SELECT n.nspname AS "Schema",
                   c.relname AS "Name",
                   pg_catalog.pg_get_userbyid(c.relowner) AS "Owner",
                   s.srvname AS "Server"
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_catalog.pg_foreign_table ft ON ft.ftrelid = c.oid
            LEFT JOIN pg_catalog.pg_foreign_server s ON s.oid = ft.ftserver
            WHERE c.relkind = 'f'"""
        query = self._add_name_filter(
            query, pattern, "n.nspname", "c.relname", None,
            ("n.nspname <> 'pg_catalog'",
             "n.nspname <> 'information_schema'"),
        )
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

    def _cmd_list_ts_configs(self, pattern="", verbose=False, **_):
        r"""\dF：文本检索配置（GaussDB 没有这套系统表时会直接报错，属正常）。"""
        query = """
            SELECT n.nspname AS "Schema",
                   c.cfgname AS "Name",
                   p.prsname AS "Parser",
                   pg_catalog.obj_description(c.oid, 'pg_ts_config') AS "Description"
            FROM pg_catalog.pg_ts_config c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.cfgnamespace
            JOIN pg_catalog.pg_ts_parser p ON p.oid = c.cfgparser
            WHERE true"""
        query = self._add_name_filter(
            query, pattern, "n.nspname", "c.cfgname", None,
            ("n.nspname <> 'pg_catalog'",
             "n.nspname <> 'information_schema'"),
        )
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

    def _cmd_list_operators(self, pattern="", verbose=False, **_):
        r"""\do：操作符。"""
        query = """
            SELECT n.nspname AS "Schema",
                   o.oprname AS "Name",
                   CASE WHEN o.oprleft = 0 THEN ''
                        ELSE pg_catalog.format_type(o.oprleft, NULL) END AS "Left arg type",
                   CASE WHEN o.oprright = 0 THEN ''
                        ELSE pg_catalog.format_type(o.oprright, NULL) END AS "Right arg type",
                   pg_catalog.format_type(o.oprresult, NULL) AS "Result type",
                   pg_catalog.obj_description(o.oid, 'pg_operator') AS "Description"
            FROM pg_catalog.pg_operator o
            JOIN pg_catalog.pg_namespace n ON n.oid = o.oprnamespace
            WHERE true"""
        query = self._add_name_filter(
            query, pattern, "n.nspname", "o.oprname", None,
            ("n.nspname <> 'pg_catalog'",
             "n.nspname <> 'information_schema'"),
        )
        query += " ORDER BY 1, 2, 3, 4"
        yield (None, None, None, None, query, True, True)

    def _cmd_list_tablespaces(self, pattern="", verbose=False, **_):
        r"""\db：表空间。"""
        query = """
            SELECT s.spcname AS "Name",
                   pg_catalog.pg_get_userbyid(s.spcowner) AS "Owner",
                   pg_catalog.pg_tablespace_location(s.oid) AS "Location"
            FROM pg_catalog.pg_tablespace s"""
        # 表空间没有 schema 维度，只按名字匹配
        conds = self._name_conditions(pattern, None, "s.spcname")
        if conds:
            query += " WHERE " + " AND ".join(conds)
        query += " ORDER BY 1"
        yield (None, None, None, None, query, True, True)

    def _cmd_list_extensions(self, pattern="", verbose=False, **_):
        r"""\dx：已安装扩展。"""
        query = """
            SELECT e.extname AS "Name",
                   e.extversion AS "Version",
                   n.nspname AS "Schema",
                   pg_catalog.obj_description(e.oid, 'pg_extension') AS "Description"
            FROM pg_catalog.pg_extension e
            LEFT JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace"""
        conds = self._name_conditions(pattern, None, "e.extname")
        if conds:
            query += " WHERE " + " AND ".join(conds)
        query += " ORDER BY 1"
        yield (None, None, None, None, query, True, True)

    # ---- 函数定义 ----

    def _cmd_show_function(self, pattern="", verbose=False, **_):
        r"""\sf：打印函数/存储过程定义。"""
        name = (pattern or "").strip()
        if not name:
            yield (None, None, None,
                   "\\sf: 需要函数名，例如 \\sf my_func 或 \\sf my_func(integer)",
                   "", False, True)
            return
        cur = getattr(self, "current_cursor", None)
        if cur is None or cur.connection is None:
            yield (None, None, None, "\\sf 需要一个可用连接", "", False, True)
            return
        aux = cur.connection.cursor()
        try:
            try:
                cast = ("pg_catalog.regprocedure" if "(" in name
                        else "pg_catalog.regproc")
                aux.execute("SELECT %s::" + cast + "::pg_catalog.oid", (name,))
                row = aux.fetchone()
                oid = row[0] if row else None
                if not oid:
                    yield (None, None, None,
                           'Did not find any function named "%s".' % name,
                           "", False, True)
                    return
                aux.execute("SELECT pg_catalog.pg_get_functiondef(%s)", (oid,))
                row = aux.fetchone()
                source = (row[0] if row else "") or ""
            except Exception as exc:
                yield (None, None, None,
                       "取函数定义失败：%s" % exc, "", False, True)
                return
            if not source:
                yield (None, None, None,
                       'No definition available for "%s".' % name, "", False, True)
                return
            yield (None, None, None, source.rstrip(), "", True, True)
        finally:
            try:
                aux.close()
            except Exception:
                pass

    # ---- \d：表/视图/索引/序列的完整描述（对齐 psql 的输出形态） ----

    _RELKIND_TITLE = {
        "r": "Table",
        "p": "Partitioned table",
        "f": "Foreign table",
        "v": "View",
        "m": "Materialized view",
        "i": "Index",
        "I": "Index",
        "S": "Sequence",
        "c": "Composite type",
        "t": "Toast table",
    }

    def _resolve_relations(self, cur, pattern):
        """按 psql 的规则解析 \\d 的目标：支持 schema 前缀、* ? 通配、双引号。

        不带 schema 时按 search_path 可见性过滤（psql 也是这个行为）。
        """
        schema_re, name_re = _sql_name_pattern(pattern)
        where, params = [], []
        if schema_re:
            where.append("n.nspname OPERATOR(pg_catalog.~) %s")
            params.append(schema_re)
        else:
            where.append("pg_catalog.pg_table_is_visible(c.oid)")
        if name_re:
            where.append("c.relname OPERATOR(pg_catalog.~) %s")
            params.append(name_re)
        sql = (
            "SELECT c.oid, n.nspname, c.relname, c.relkind"
            "  FROM pg_catalog.pg_class c"
            "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
            " WHERE " + " AND ".join(where) +
            " ORDER BY 2, 3"
        )
        cur.execute(sql, params)
        return cur.fetchall()

    def _mark_partitioned(self, cur, relations):
        """GaussDB：把 pg_partition 里的分区表（parttype='r'）标回 relkind='p'。

        PG 10+ 用 pg_class.relkind='p' 表示分区表，但 GaussDB 的分区表在 pg_class 里
        仍是普通表 'r'（实测 GaussDB Kernel 507 就是 'r'），分区信息在 pg_partition：
        parttype='r' 那一行代表分区表本体，**parentid 才是表的 oid**。
        不补这一步，\\d 会把分区表当普通表，Partition key / Partitions 都出不来。
        查不了（纯 PG 或权限不足）就原样返回，不影响原有行为。
        """
        oids = [r[0] for r in relations if r[3] == "r"]
        if not oids:
            return relations
        try:
            cur.execute(
                "SELECT parentid FROM pg_catalog.pg_partition"
                " WHERE parttype = 'r' AND parentid IN (%s)"
                % ", ".join(["%s"] * len(oids)),
                oids,
            )
            marked = {row[0] for row in cur.fetchall()}
        except Exception as exc:
            _logger.debug("\\d 识别分区表失败: %r", exc)
            return relations
        if not marked:
            return relations
        return [
            (oid, ns, rn, "p" if oid in marked else rk)
            for oid, ns, rn, rk in relations
        ]

    def _relation_columns_sql(self, oid, verbose, server_version=0):
        r"""表的列清单。

        和 psql 一致：\d 就带 Default 列；\d+ 再加 Description。
        identity / generated 列在 Default 里标注，否则会被当成普通默认值误导用户；
        identity 列在 pg_attrdef 里也有 nextval(...)，所以必须先判 attidentity。
        """
        ver = server_version or 0
        ident = "a.attidentity" if ver >= 100000 else "''"
        gen = "a.attgenerated" if ver >= 120000 else "''"
        # pg_get_expr 的第三个参数是 pretty：和 psql 一样用 true，
        # 否则表达式会多一层括号（((qty)::numeric * price) vs (qty::numeric * price)）
        if ver >= 90000:
            expr = "pg_catalog.pg_get_expr(ad.adbin, ad.adrelid, true)"
        else:
            expr = "pg_catalog.pg_get_expr(ad.adbin, ad.adrelid)"

        cols = """
                a.attname AS "Column",
                pg_catalog.format_type(a.atttypid, a.atttypmod) AS "Type",
                CASE WHEN a.attnotnull THEN 'not null' ELSE '' END AS "Nullable",
                CASE
                    WHEN %s = 'a' THEN 'generated always as identity'
                    WHEN %s = 'd' THEN 'generated by default as identity'
                    WHEN %s = 's' THEN 'generated always as (' ||
                         COALESCE(%s, '') || ') stored'
                    ELSE COALESCE(%s, '')
                END AS "Default"
        """ % (ident, ident, gen, expr, expr)
        if verbose:
            cols += ''',
                pg_catalog.col_description(a.attrelid, a.attnum) AS "Description"'''
        return """
            SELECT %s
            FROM pg_catalog.pg_attribute a
            LEFT JOIN pg_catalog.pg_attrdef ad
                   ON (a.attrelid = ad.adrelid AND a.attnum = ad.adnum)
            WHERE a.attrelid = %s
              AND a.attnum > 0
              AND NOT a.attisdropped
            ORDER BY a.attnum""" % (cols, oid)

    @staticmethod
    def _quote_ident(name):
        return '"%s"' % str(name).replace('"', '""')

    def _sequence_columns_sql(self, oid, nspname, relname):
        """序列：与 psql 一致，打 Column / Type / Value（序列当前值）。"""
        return """
            SELECT a.attname AS "Column",
                   pg_catalog.format_type(a.atttypid, a.atttypmod) AS "Type",
                   CASE a.attname
                       WHEN 'last_value' THEN s.last_value::pg_catalog.text
                       WHEN 'log_cnt'    THEN s.log_cnt::pg_catalog.text
                       WHEN 'is_called'  THEN s.is_called::pg_catalog.text
                   END AS "Value"
              FROM pg_catalog.pg_attribute a, %s.%s s
             WHERE a.attrelid = %s
               AND a.attnum > 0
               AND NOT a.attisdropped
             ORDER BY a.attnum""" % (
            self._quote_ident(nspname), self._quote_ident(relname), oid
        )

    # GaussDB pg_partition.partstrategy -> psql 的分区类型文案
    _PARTSTRATEGY_LABEL = {
        "r": "RANGE",
        "i": "RANGE",     # interval 分区本质也是 range，后面跟 INTERVAL (...)
        "v": "VALUES",
        "l": "LIST",
        "a": "LIST",      # 自动扩展的 list 分区
        "h": "HASH",
    }

    @staticmethod
    def _ident(name):
        """按 psql 的规则给标识符加引号：只有大小写/特殊字符才需要引。"""
        text = str(name)
        if re.match(r"^[a-z_][a-z0-9_]*$", text):
            return text
        return '"%s"' % text.replace('"', '""')

    @staticmethod
    def _text_array(value):
        """解析 text[] 的文本形态：'{a,b}' -> ['a', 'b']，裸 NULL 元素 -> None。

        GaussDB 把 range 分区的上边界放在 boundaries 里，最后那档 MAXVALUE 是 NULL 元素。
        """
        text = str(value or "").strip()
        if text.startswith("{") and text.endswith("}"):
            text = text[1:-1]
        if not text:
            return []
        items, buf, quoted, in_quote = [], [], False, False
        i = 0
        while i < len(text):
            ch = text[i]
            if in_quote:
                if ch == '"':
                    if i + 1 < len(text) and text[i + 1] == '"':
                        buf.append('"')
                        i += 1
                    else:
                        in_quote = False
                else:
                    buf.append(ch)
            elif ch == '"':
                in_quote = True
                quoted = True
            elif ch == ",":
                items.append(("".join(buf), quoted))
                buf, quoted = [], False
            else:
                buf.append(ch)
            i += 1
        items.append(("".join(buf), quoted))
        return [None if (not was_quoted and v == "NULL") else v for v, was_quoted in items]

    @staticmethod
    def _bound_literal(value):
        """边界值 -> psql 风格字面量：数字裸写，其余加单引号，None 表示 MAXVALUE。"""
        if value is None:
            return "MAXVALUE"
        text = str(value)
        if re.match(r"^-?\d+(\.\d+)?$", text):
            return text
        return "'%s'" % text.replace("'", "''")

    def _gaussdb_partkey(self, cur, oid):
        """GaussDB 没有 pg_get_partkeydef，从 pg_partition 拼出 "RANGE (col)"。

        注意 GaussDB 的 pg_partition 是 pg_class 的继承表，但每行的 oid 是
        pg_partition 自己的流水号，**关系 oid 在 parentid 上**（分区表本体那行
        parentid 指向自己）。所以这里按 parentid 定位，查列名也按表的 oid。

        partkey 是分区键列号的 int2vector，取文本（形如 "2" 或 "1 2"）再回查
        pg_attribute，避开各版本支持不一致的 int2vector -> 数组转换。
        表达式分区键（partkey 为 0）拼不出可读的键名，返回 None。
        """
        try:
            cur.execute(
                "SELECT partstrategy, partkey::pg_catalog.text,"
                '       "interval"::pg_catalog.text'
                "  FROM pg_catalog.pg_partition"
                " WHERE parttype = 'r' AND parentid = %s",
                (oid,),
            )
            row = cur.fetchone()
        except Exception as exc:
            _logger.debug("取 GaussDB 分区键失败: %r", exc)
            return None
        if not row:
            return None

        strategy = str(row[0] or "").strip()
        cols = []
        for token in str(row[1] or "").split():
            try:
                attnum = int(token)
            except ValueError:
                continue
            if attnum <= 0:
                continue
            try:
                cur.execute(
                    "SELECT attname FROM pg_catalog.pg_attribute"
                    " WHERE attrelid = %s AND attnum = %s",
                    (oid, attnum),
                )
                found = cur.fetchone()
            except Exception:
                found = None
            if found and found[0]:
                cols.append(self._ident(found[0]))
        if not cols:
            return None

        # GaussDB 的 gsql 是 "Partition By RANGE(biz_date)"（类型和列名之间不留空格），
        # 这里照抄，别用 psql 的 "RANGE (col)"
        text = "%s(%s)" % (
            self._PARTSTRATEGY_LABEL.get(strategy, "RANGE"), ", ".join(cols)
        )
        if strategy == "i":
            step = (self._text_array(row[2]) or [None])[0]
            if step:
                text += " INTERVAL (%s)" % self._sql_literal(step)
        return text

    def _partition_count(self, cur, oid):
        """分区个数：PG 看 pg_inherits，GaussDB 看 pg_partition。"""
        try:
            cur.execute(
                "SELECT count(*) FROM pg_catalog.pg_inherits WHERE inhparent = %s",
                (oid,),
            )
            row = cur.fetchone()
            cnt = row[0] if row else 0
            if cnt:
                return cnt
        except Exception as exc:
            _logger.debug("取分区个数失败: %r", exc)
        try:
            cur.execute(
                "SELECT count(*) FROM pg_catalog.pg_partition"
                " WHERE parentid = %s AND parttype = 'p'",
                (oid,),
            )
            row = cur.fetchone()
            return (row[0] if row else 0) or 0
        except Exception as exc:
            _logger.debug("取 GaussDB 分区个数失败: %r", exc)
            return 0

    def _child_partitions(self, cur, oid, nspname):
        """\\d+ 的子分区清单，返回可直接拼接的每一条文本。

        - PG 10+：pg_inherits，带 "FOR VALUES ..." 边界（和 psql 一致）
        - 老 PG：没有 relpartbound 列，退化成只打分区名
        - GaussDB：分区不是独立 relation，走 pg_partition，边界从 boundaries 反推
        """
        head = ("SELECT pg_catalog.quote_ident(n.nspname) || '.' ||"
                "       pg_catalog.quote_ident(c.relname)")
        tail = ("  FROM pg_catalog.pg_inherits i"
                "  JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid"
                "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
                " WHERE i.inhparent = %s"
                " ORDER BY c.relname")
        # 先试带边界的写法，取不到 relpartbound 再退回只列名字
        for with_bound in (True, False):
            sql = head + (
                ", pg_catalog.pg_get_expr(c.relpartbound, c.oid)" if with_bound else ""
            ) + tail
            try:
                cur.execute(sql, (oid,))
                rows = cur.fetchall()
            except Exception as exc:
                _logger.debug("取分区列表失败（with_bound=%s）: %r", with_bound, exc)
                continue
            if rows:
                return [
                    ("%s %s" % (row[0], (row[1] if len(row) > 1 else None) or "")).strip()
                    for row in rows
                ]
            break

        # GaussDB：分区压根不是独立 relation（不在 pg_class、不在 pg_inherits），
        # 名字和范围全在 pg_partition 里：parttype='p'，parentid = 分区表的 oid，
        # partitionno 是范围顺序，boundaries 是上边界（MAXVALUE 那档为 NULL）
        try:
            cur.execute(
                "SELECT relname, partstrategy, boundaries::pg_catalog.text"
                "  FROM pg_catalog.pg_partition"
                " WHERE parentid = %s AND parttype = 'p'"
                " ORDER BY partitionno, relname",
                (oid,),
            )
            rows = cur.fetchall()
        except Exception as exc:
            _logger.debug("取 GaussDB 分区列表失败: %r", exc)
            return []
        if not rows:
            return []

        out = []
        for name, strategy, bounds in rows:
            full = "%s.%s" % (self._ident(nspname), self._ident(name))
            values = self._text_array(bounds)
            if str(strategy or "").strip() in ("r", "i") and values:
                # 用 GaussDB 自己的写法（和 CREATE TABLE 里的分区子句一致）：
                #   p202601 VALUES LESS THAN ('2026-02-01')
                #   p_max   VALUES LESS THAN (MAXVALUE)
                out.append("%s VALUES LESS THAN (%s)" % (
                    full, ", ".join(self._bound_literal(v) for v in values)
                ))
            else:
                out.append(full)
        return out

    def _describe_footer(self, cur, oid, nspname, relname, relkind, verbose):
        """拼 psql 那段表格后面的文本：索引/约束/外键/被引用/触发器/规则/视图定义。

        每一段单独 try：GaussDB 的系统表跟 PG 不完全一样，某一段查不了就跳过，
        不能让整个 \\d 挂掉。
        """
        out = []

        def run(sql, params=()):
            cur.execute(sql, params)
            return cur.fetchall()

        # 分区子表：Partition of / Partition constraint（PG10+；老库查不了整段跳过）
        if relkind not in ("i", "I", "S"):
            rows = []
            try:
                rows = run(
                    """SELECT pg_catalog.quote_ident(pn.nspname) || '.' ||
                              pg_catalog.quote_ident(p.relname),
                              pg_catalog.pg_get_expr(c.relpartbound, c.oid)
                         FROM pg_catalog.pg_class c
                         JOIN pg_catalog.pg_inherits i ON i.inhrelid = c.oid
                         JOIN pg_catalog.pg_class p ON p.oid = i.inhparent
                         JOIN pg_catalog.pg_namespace pn ON pn.oid = p.relnamespace
                        WHERE c.oid = %s
                          AND c.relispartition""",
                    (oid,),
                )
                if rows:
                    parent, bound = rows[0]
                    out.append("Partition of: %s %s" % (parent, bound or ""))
                    try:
                        r2 = run(
                            "SELECT pg_catalog.pg_get_partition_constraintdef(%s)",
                            (oid,),
                        )
                        if r2 and r2[0][0]:
                            out.append("Partition constraint: %s" % r2[0][0])
                    except Exception as exc:
                        _logger.debug("取分区约束失败: %r", exc)
            except Exception as exc:
                _logger.debug("取分区归属失败: %r", exc)
            # 注：GaussDB 的分区不是独立 relation（不在 pg_class 里），
            # 压根没有"\\d 分区子表"这种场景，所以这里不做兜底。

        # 分区表：Partition key（psql 还会跟一行分区个数，\d+ 时才列出具体分区名）
        if relkind == "p":
            partkey = None
            try:
                rows = run("SELECT pg_catalog.pg_get_partkeydef(%s)", (oid,))
                if rows and rows[0][0]:
                    partkey = rows[0][0]
            except Exception as exc:
                _logger.debug("取分区键失败: %r", exc)
            if not partkey:
                # GaussDB 没有 pg_get_partkeydef，从 pg_partition 自己拼
                partkey = self._gaussdb_partkey(cur, oid)
            if partkey:
                # 两套话术：psql 是 "Partition key: RANGE (col)"，
                # GaussDB 的 gsql 是 "Partition By RANGE(col)"
                if self._gaussdb_partition_capable():
                    out.append("Partition By %s" % partkey)
                else:
                    out.append("Partition key: %s" % partkey)

        # 索引
        if relkind not in ("i", "I", "S"):
            try:
                rows = run(
                    """SELECT c2.relname,
                              i.indisprimary, i.indisunique, i.indisclustered, i.indisvalid,
                              pg_catalog.pg_get_indexdef(i.indexrelid, 0, true),
                              pg_catalog.pg_get_constraintdef(con.oid, true),
                              con.contype, con.condeferrable, con.condeferred
                         FROM pg_catalog.pg_class c,
                              pg_catalog.pg_class c2,
                              pg_catalog.pg_index i
                         LEFT JOIN pg_catalog.pg_constraint con
                                ON con.conrelid = i.indrelid
                               AND con.conindid = i.indexrelid
                               AND con.contype IN ('p', 'u', 'x')
                        WHERE c.oid = %s
                          AND c.oid = i.indrelid
                          AND i.indexrelid = c2.oid
                        ORDER BY i.indisprimary DESC, i.indisunique DESC, c2.relname""",
                    (oid,),
                )
                if rows:
                    out.append("Indexes:")
                    for (iname, is_pk, is_uniq, is_cluster, is_valid,
                         indexdef, condef, contype, deferrable, deferred) in rows:
                        line = '    "%s"' % iname
                        if contype == "x":
                            line += " " + (condef or "")
                        else:
                            if is_pk:
                                line += " PRIMARY KEY,"
                            elif is_uniq:
                                line += " UNIQUE CONSTRAINT," if contype == "u" else " UNIQUE,"
                            pos = (indexdef or "").find(" USING ")
                            body = indexdef[pos + 7:] if pos >= 0 else (indexdef or "")
                            # GaussDB 的局部索引会带一长串 LOCAL(PARTITION p1, ...)，
                            # gsql 自己只打 LOCAL，这里跟着压缩，否则一行长到没法看
                            body = re.sub(r"LOCAL\(PARTITION[^)]*\)", "LOCAL", body)
                            line += " " + body
                            if deferrable:
                                line += " DEFERRABLE"
                            if deferred:
                                line += " INITIALLY DEFERRED"
                        if is_cluster:
                            line += " CLUSTER"
                        if not is_valid:
                            line += " INVALID"
                        out.append(line)
            except Exception as exc:
                _logger.debug("\\d 取索引失败: %r", exc)

        # CHECK 约束
        try:
            rows = run(
                """SELECT conname, pg_catalog.pg_get_constraintdef(oid, true)
                     FROM pg_catalog.pg_constraint
                    WHERE conrelid = %s AND contype = 'c'
                    ORDER BY conname""",
                (oid,),
            )
            if rows:
                out.append("Check constraints:")
                out.extend('    "%s" %s' % (n, d) for n, d in rows)
        except Exception as exc:
            _logger.debug("\\d 取 CHECK 约束失败: %r", exc)

        # 外键
        try:
            rows = run(
                """SELECT conname, pg_catalog.pg_get_constraintdef(oid, true)
                     FROM pg_catalog.pg_constraint
                    WHERE conrelid = %s AND contype = 'f'
                    ORDER BY conname""",
                (oid,),
            )
            if rows:
                out.append("Foreign-key constraints:")
                out.extend('    "%s" %s' % (n, d) for n, d in rows)
        except Exception as exc:
            _logger.debug("\\d 取外键失败: %r", exc)

        # 被谁引用
        try:
            rows = run(
                """SELECT conname,
                          conrelid::pg_catalog.regclass,
                          pg_catalog.pg_get_constraintdef(oid, true)
                     FROM pg_catalog.pg_constraint
                    WHERE confrelid = %s AND contype = 'f'
                    ORDER BY conname""",
                (oid,),
            )
            if rows:
                out.append("Referenced by:")
                out.extend(
                    '    TABLE "%s" CONSTRAINT "%s" %s' % (tbl, n, d)
                    for n, tbl, d in rows
                )
        except Exception as exc:
            _logger.debug("\\d 取引用关系失败: %r", exc)

        # 视图定义
        if relkind in ("v", "m"):
            try:
                rows = run(
                    "SELECT pg_catalog.pg_get_viewdef(%s, true)", (oid,)
                )
                if rows and rows[0][0]:
                    out.append("View definition:")
                    for ln in rows[0][0].rstrip().splitlines():
                        out.append(ln if ln.startswith(" ") else " " + ln)
            except Exception as exc:
                _logger.debug("\\d 取视图定义失败: %r", exc)

        # 触发器
        try:
            rows = run(
                """SELECT t.tgname, pg_catalog.pg_get_triggerdef(t.oid, true), t.tgenabled
                     FROM pg_catalog.pg_trigger t
                    WHERE t.tgrelid = %s AND NOT t.tgisinternal
                    ORDER BY 1""",
                (oid,),
            )
            if rows:
                out.append("Triggers:")
                for tname, tdef, enabled in rows:
                    out.append("    %s%s" % (tdef or tname,
                                             " (disabled)" if enabled == "D" else ""))
        except Exception as exc:
            _logger.debug("\\d 取触发器失败: %r", exc)

        # 规则
        try:
            rows = run(
                """SELECT r.rulename, pg_catalog.pg_get_ruledef(r.oid, true)
                     FROM pg_catalog.pg_rewrite r
                    WHERE r.ev_class = %s AND r.rulename <> '_RETURN'
                    ORDER BY 1""",
                (oid,),
            )
            if rows:
                out.append("Rules:")
                for rname, rdef in rows:
                    body = (rdef or "").strip()
                    prefix = "CREATE RULE %s AS" % rname
                    if body.startswith(prefix):
                        body = body[len(prefix):].strip()
                    out.append('    "%s" AS %s' % (rname, body))
        except Exception as exc:
            _logger.debug("\\d 取规则失败: %r", exc)

        # 分区表下的所有分区（仅 \d+，与 psql 一致）
        if relkind == "p" and verbose:
            parts = self._child_partitions(cur, oid, nspname)
            if parts:
                pad = " " * len("Partitions: ")
                out.append("Partitions: " + (",\n" + pad).join(parts))

        # 序列归属：serial / identity 拥有的序列，psql 打 "Owned by: s.t.c"
        if relkind == "S":
            try:
                rows = run(
                    """SELECT pg_catalog.quote_ident(ns.nspname) || '.' ||
                              pg_catalog.quote_ident(cl.relname) || '.' ||
                              pg_catalog.quote_ident(a.attname)
                         FROM pg_catalog.pg_class c
                         JOIN pg_catalog.pg_depend d ON c.oid = d.refobjid
                         JOIN pg_catalog.pg_class cl ON cl.oid = d.refobjid
                         JOIN pg_catalog.pg_namespace ns ON ns.oid = cl.relnamespace
                         JOIN pg_catalog.pg_attribute a
                              ON (a.attrelid = d.refobjid AND a.attnum = d.refobjsubid)
                        WHERE d.classid = 'pg_catalog.pg_class'::pg_catalog.regclass
                          AND d.refclassid = 'pg_catalog.pg_class'::pg_catalog.regclass
                          AND d.objid = %s
                          AND d.deptype = 'a'""",
                    (oid,),
                )
                if rows and rows[0][0]:
                    out.append("Owned by: %s" % rows[0][0])
            except Exception as exc:
                _logger.debug("取序列归属失败: %r", exc)

        # 分区个数：psql 把它打在最后一行的位置（\d+ 改成列 Partitions，不打这行）
        if relkind == "p" and not verbose:
            cnt = self._partition_count(cur, oid)
            if cnt:
                if self._gaussdb_partition_capable():
                    out.append(
                        "Number of partitions: %d "
                        "(View pg_partition to check each partition range.)" % cnt
                    )
                else:
                    out.append(
                        "Number of partitions: %d (Use \\d+ to list them.)" % cnt
                    )

        # \d+ 才打的属主/注释
        if verbose:
            try:
                rows = run(
                    """SELECT pg_catalog.pg_get_userbyid(c.relowner),
                              pg_catalog.obj_description(c.oid, 'pg_class')
                         FROM pg_catalog.pg_class c WHERE c.oid = %s""",
                    (oid,),
                )
                if rows:
                    owner, desc = rows[0]
                    out.append("Owner: %s" % (owner or ""))
                    if desc:
                        out.append("Description: %s" % desc)
            except Exception as exc:
                _logger.debug("\\d 取属主失败: %r", exc)

        return "\n".join(out)

    def _cmd_describe_table(self, pattern="", verbose=False, **_):
        """描述表/视图/索引/序列：列信息 + 索引/约束/外键/触发器/视图定义。

        输出形态对齐 psql：先一张列表格，再一段文本（psql 也是这么打的）。
        """
        if not pattern:
            # 不带参数：和 psql/pgcli 的 \d 一致，列出表/分区表/视图/物化视图/序列/外部表
            yield from self._list_objects(
                ("r", "p", "v", "m", "S", "f"), pattern="", verbose=verbose
            )
            return

        cur = getattr(self, "current_cursor", None)
        if cur is None or cur.connection is None:
            yield (None, None, None,
                   "\\d 需要一个可用连接（当前没有游标）", "", False, True)
            return

        try:
            relations = self._resolve_relations(cur, pattern)
        except Exception as exc:
            yield (None, None, None,
                   "解析对象名失败：%s" % exc, "", False, True)
            return

        # GaussDB 分区表的 relkind 仍是 'r'，靠 pg_partition 标回 'p'，
        # 否则 Partition key / Partitions 两段永远不会走到
        relations = self._mark_partitioned(cur, relations)

        if not relations:
            yield (None, None, None,
                   'Did not find any relation named "%s".' % pattern, "", False, True)
            return

        try:
            server_version = cur.connection.server_version or 0
        except Exception:
            server_version = 0

        # 单独开一个游标取附加信息，避免和 executor 复用的那个游标互相干扰
        aux = cur.connection.cursor()
        try:
            first = True
            for oid, nspname, relname, relkind in relations:
                title = '%s "%s.%s"' % (
                    self._RELKIND_TITLE.get(relkind, "Relation"), nspname, relname
                )
                if not first:
                    title = "\n" + title
                first = False

                if relkind in ("i", "I"):
                    # 索引：psql 只打定义，不列“列”
                    try:
                        aux.execute(
                            "SELECT pg_catalog.pg_get_indexdef(%s, 0, true)", (oid,)
                        )
                        indexdef = (aux.fetchone() or [""])[0]
                    except Exception:
                        indexdef = ""
                    yield (title, None, None, indexdef, "", True, True)
                    continue

                if relkind == "S":
                    # 序列：列头是 Column/Type/Value（值读序列关系本身），
                    # 不要走下面给表用的列查询
                    yield (title, None, None, None,
                           self._sequence_columns_sql(oid, nspname, relname),
                           True, True)
                else:
                    yield (title, None, None, None,
                           self._relation_columns_sql(oid, verbose, server_version),
                           True, True)

                footer = self._describe_footer(
                    aux, oid, nspname, relname, relkind, verbose
                )
                if footer:
                    yield (None, None, None, footer, "", True, True)
        finally:
            try:
                aux.close()
            except Exception:
                pass

    def _cmd_gaussdb_version(self, **_):
        """Show GaussDB version info."""
        query = """
            SELECT version() AS "Version"
        """
        yield (None, None, None, None, query, True, True)

    def _cmd_compat_mode(self, **_):
        """Show database compatibility mode."""
        query = """
            SELECT
                current_database() AS "Database",
                CASE
                    WHEN EXISTS (SELECT 1 FROM pg_settings WHERE name = 'sql_compatibility' AND setting = 'A')
                        THEN 'Oracle (A)'
                    WHEN EXISTS (SELECT 1 FROM pg_settings WHERE name = 'sql_compatibility' AND setting = 'B')
                        THEN 'MySQL (B)'
                    WHEN EXISTS (SELECT 1 FROM pg_settings WHERE name = 'sql_compatibility' AND setting IN ('C', 'PG'))
                        THEN 'PostgreSQL (pg)'
                    WHEN EXISTS (SELECT 1 FROM pg_settings WHERE name = 'sql_compatibility' AND setting = 'M')
                        THEN 'MySQL (M)'
                    ELSE 'Unknown'
                END AS "Compatibility Mode"
        """
        try:
            yield (None, None, None, None, query, True, True)
        except Exception:
            # Fallback if sql_compatibility setting doesn't exist
            yield (None, None, None, None, "SELECT current_database() AS \"Database\", 'Unknown' AS \"Compatibility Mode\"", True, True)

    def _cmd_node_info(self, **_):
        """Show GaussDB node information."""
        # Try GaussDB-specific node views first
        query = """
            SELECT
                node_name,
                node_host AS host,
                node_port AS port,
                node_type,
                nodeis_active AS status
            FROM pgxc_node
            WHERE node_type IN ('C', 'D')
            ORDER BY node_type, node_name
        """
        try:
            yield (None, None, None, None, query, True, True)
        except Exception:
            # Single-node GaussDB or non-distributed
            yield (None, None, None, None,
                   "SELECT 'standalone' AS \"Node\", inet_server_addr() AS \"Host\", "
                   "inet_server_port() AS \"Port\"", True, True)

    def _cmd_perf_stats(self, **_):
        """Show basic performance statistics."""
        query = """
            SELECT
                datname AS "Database",
                numbackends AS "Backends",
                xact_commit AS "Xact Commit",
                xact_rollback AS "Xact Rollback",
                blks_read AS "Blocks Read",
                blks_hit AS "Blocks Hit",
                tup_returned AS "Tuples Returned",
                tup_fetched AS "Tuples Fetched",
                tup_inserted AS "Tuples Inserted",
                tup_updated AS "Tuples Updated",
                tup_deleted AS "Tuples Deleted"
            FROM pg_stat_database
            WHERE datname = current_database()
        """
        yield (None, None, None, None, query, True, True)

    def _cmd_workload(self, **_):
        """Show workload group and resource pool info."""
        query = """
            SELECT
                respool_name AS "Resource Pool",
                active_statements AS "Active Statements",
                max_dop AS "Max DOP",
                memory_limit AS "Memory Limit"
            FROM pg_catalog.pg_resource_pool
            ORDER BY 1
        """
        try:
            yield (None, None, None, None, query, True, True)
        except Exception:
            yield (None, None, None, None,
                   "SELECT 'N/A' AS \"Info\", 'Workload management not available' AS \"Status\"",
                   True, True)

    # ── 主备双路诊断 ────────────────────────────────────────────────
    # 集中式一主两备：pg_stat_activity / pg_locks / pg_stat_* 都是**节点本地**
    # 视图，备库上只能看到备库自己的会话。要看全集群只能主备各查一次：
    # 备库侧走主连接（用户当前所在的只读连接），主库侧走 _DiagChannel 的
    # 旁路连接（懒建、只读、TTL 回收）。

    DIAG_LIMIT = 20

    def attach_executor(self, executor):
        """注入 executor —— 旁路连接要用它的连接参数和节点身份。

        GSCli 里 GSSpecial 先于 executor 创建，且每次重连都会重新赋值
        self.gsexecute，所以这里必须幂等：只换引用，不重建通道。已经在用
        的通道靠 conn_generation 换代识别主备切换。
        """
        self._executor = executor
        if self._diag is None:
            self._diag = _DiagChannel(lambda: self._executor)
            atexit.register(self._diag.close)

    def close(self):
        """退出时关掉旁路连接（atexit 里也会调一次）。"""
        if self._diag is not None:
            self._diag.close("shutdown")

    def _local_is_primary(self):
        """主连接是否就在主库。

        用运行时的 pg_is_in_recovery() 判断，不看 -a 参数：参数只代表
        target_session_attrs，实际落点可能因单节点部署、主备切换而变化。
        探测失败（None）按“备库”处理——宁可多查一次主库，也不漏数据。
        """
        info = getattr(self._executor, "node_info", None) or {}
        return info.get("in_recovery") is False

    def _multi_node(self):
        """是否多节点集群（有可旁路的“另一侧”）。

        nsr 只在 host 是多 IP 时传 target_session_attrs；直接跑 gscli
        `-h a,b,c` 时 _conn_params 的 host 带逗号。两者任一成立即多节点。
        单节点没有另一侧可查，不试旁路，免得每条命令多一条失败提示。
        """
        ex = self._executor
        return bool(ex is not None and getattr(ex, "is_multi_host", False))

    @staticmethod
    def _node_label(info):
        info = info or {}
        host = info.get("host") or "?"
        port = info.get("port")
        in_rec = info.get("in_recovery")
        role = "主" if in_rec is False else ("备" if in_rec else "未知")
        node = "%s:%s" % (host, port) if port else str(host)
        return node, role

    @staticmethod
    def _fetch_rows(conn, sql):
        with conn.cursor() as cur:
            cur.execute(sql)
            if not cur.description:
                return [], []
            headers = [d[0] for d in cur.description]
            return headers, cur.fetchall()

    @staticmethod
    def _visibility(conn):
        """可见会话数 / 该库连接总数，用来识别“权限只够看自己”。"""
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*), (SELECT numbackends FROM pg_stat_database"
                    " WHERE datname = current_database()) FROM pg_stat_activity"
                )
                row = cur.fetchone()
            if row:
                return int(row[0] or 0), int(row[1] or 0)
        except Exception as e:
            _logger.debug("可见性探测失败: %r", e)
        return None, None

    @staticmethod
    def _short_err(e):
        text = str(e).strip() or e.__class__.__name__
        return text.replace("\n", " ")[:160]

    def _run_merged_diag(self, sql, order_column):
        """本地连接 +（必要时）主库旁路各查一次，合成一张表。

        :return: (headers, rows, status_text, ok)，ok=False 表示两路都没拿到表头
        """
        headers = None
        order_idx = None
        tagged = []      # [(node, role, row)]
        stats = []       # [(where, node, role, n, visible, total)]
        errs = []
        seen_nodes = set()

        def collect(conn, info, where):
            nonlocal headers, order_idx
            h, rows = self._fetch_rows(conn, sql)
            if headers is None:
                headers = h
                if h and order_column in h:
                    order_idx = h.index(order_column)
            node, role = self._node_label(info)
            vis, total = self._visibility(conn)
            stats.append((where, node, role, len(rows), vis, total))
            if node in seen_nodes:
                # 主备切换窗口里两路可能落在同一节点，同一个视图没必要展示两遍
                errs.append("两路落在同一节点（%s），已按单路展示" % node)
                return
            seen_nodes.add(node)
            for row in rows:
                tagged.append((node, role, row))

        cur = self.current_cursor
        local_conn = getattr(cur, "connection", None) if cur is not None else None
        if local_conn is not None:
            try:
                collect(local_conn, getattr(self._executor, "node_info", None), "本地")
            except Exception as e:
                errs.append("本地连接查询失败：%s" % self._short_err(e))
        else:
            errs.append("本地连接不可用，未执行查询")

        local_primary = self._local_is_primary()
        if self._multi_node():
            # 补主连接缺的那一侧：本地主 → 连备库，本地备 → 连主库
            target = "read-only" if local_primary else "read-write"
            where = "备库" if local_primary else "主库"
            if self._diag is None:
                errs.append("%s通道不可用：诊断通道未初始化" % where)
            else:
                try:
                    with self._diag.session(target) as conn:
                        collect(conn, self._diag.info(), where)
                except Exception as e:
                    errs.append("%s通道不可用：%s" % (where, self._short_err(e)))
        elif not local_primary:
            errs.append("未配置多节点地址（host 为单 IP），无法旁路查主库")

        if headers is None:
            return [], [], self._status_text(errs, stats, tagged), False

        # 合并排序：耗时列可能是 timedelta（date_trunc 的结果）/ 数字 / None
        if order_idx is not None:
            def sort_key(item):
                val = item[2][order_idx]
                if val is None:
                    return (1, 0.0)
                if hasattr(val, "total_seconds"):
                    return (0, -val.total_seconds())
                try:
                    return (0, -float(val))
                except (TypeError, ValueError):
                    return (1, 0.0)

            tagged.sort(key=sort_key)

        if len(tagged) > self.DIAG_LIMIT:
            tagged = tagged[: self.DIAG_LIMIT]

        out_headers = ["Node", "Role"] + list(headers)
        out_rows = [(node, role) + tuple(row) for (node, role, row) in tagged]
        return out_headers, out_rows, self._status_text(errs, stats, tagged), True

    def _status_text(self, errs, stats, tagged):
        parts = []
        for where, node, role, n, vis, total in stats:
            seg = "%s %s %s：%d 行" % (where, role, node, n)
            if vis is not None and total is not None:
                seg += "（可见会话 %d/%d）" % (vis, total)
                if vis <= 1 and total and total > 1:
                    seg += " ⚠ 只能看到自己的会话，需 monadmin 才能看全部"
                elif where != "本地" and role == "备" and vis <= 1:
                    # 旁路 read-only 由 libpq 按 host 顺序选第一台备库，可能落在
                    # 不承载读业务的异步备上：那里查不到任何业务会话，空结果不是“没问题”
                    seg += ("（该备库当前无其他可查会话；若读业务不打这台，"
                            "数据无参考价值，用 \\diag 核对落点）")
            parts.append(seg)
        status = "；".join(parts)
        if errs:
            status = "\n".join(errs + ([status] if status else []))
        if not tagged and status:
            status += ("\n0 行 = 两路都没有符合条件的记录；"
                       "若上面有通道失败，则结果不完整，不能当作“没有问题”。")
        return status

    # ── 性能诊断（pg_catalog 原生视图，不依赖 dbe_perf 权限）──────────

    @staticmethod
    def _parse_seconds(pattern, default=1, upper=86400):
        """把 \\slow 的参数解析成秒数；非法值回退默认，避免把入参拼进 SQL。"""
        if not pattern:
            return default
        try:
            secs = int(str(pattern).strip())
        except (TypeError, ValueError):
            return default
        if secs <= 0:
            return default
        return min(secs, upper)

    @staticmethod
    def _split_sql_flag(pattern):
        """拆出 --sql 标记：只打印本次要执行的 SQL，不连库、不执行。

        位置随意：`\\slow --sql 5` 与 `\\slow 5 --sql` 等价。
        返回 (是否要求打印, 去掉标记后的参数)。
        """
        tokens = str(pattern or "").split()
        if "--sql" not in tokens:
            return False, pattern
        return True, " ".join(t for t in tokens if t != "--sql")

    def _cmd_slow(self, pattern="", **_):
        """\\slow [秒]：当前执行超过阈值的语句，主备两路合并。

        只反映“正在执行”，语句跑完即从视图消失，不是历史慢 SQL。历史慢 SQL
        要走 dbe_perf.statement_history，需要 sysadmin/monadmin 且只能在
        postgres 系统库查，普通业务账号查不了，所以这条命令不碰 dbe_perf。

        pg_stat_activity 是节点本地视图：备库上只有备库自己的会话。集中式
        一主两备下写业务在主库、读业务在备库，只看一边必然漏一半，所以两路
        各查一次，输出带 Node/Role 两列；主连接本身就在主库时只查一路。
        """
        show_sql, pattern = self._split_sql_flag(pattern)
        secs = self._parse_seconds(pattern)
        query = """
            SELECT
                pid,
                usename,
                datname,
                application_name,
                client_addr,
                state,
                date_trunc('second', now() - query_start) AS "Duration",
                substr(query, 1, 120) AS "Query"
            FROM pg_stat_activity
            WHERE state = 'active'
              AND query_start IS NOT NULL
              AND pid <> pg_backend_pid()
              AND now() - query_start > interval '{secs} seconds'
            ORDER BY query_start
            LIMIT 20
        """.format(secs=secs)
        if show_sql:
            yield (None, None, None, query.strip(), "", True, True)
            return
        headers, rows, status, ok = self._run_merged_diag(query, "Duration")
        if not ok:
            yield (None, None, None, status, "", False, True)
            return
        yield (None, rows, headers, status, "", True, True)

    def _cmd_xact(self, pattern="", **_):
        """\\xact [秒]：运行超过 N 秒的事务，默认 60 秒，主备两路合并。

        含长时间 active 的事务和 idle in transaction（持锁不提交，锁表与表
        膨胀的常见原因）。State Age 是当前状态已持续的时长。事务同样只属于
        单个节点，主库的写事务和备库的读事务必须两边都查才看得全。
        """
        show_sql, pattern = self._split_sql_flag(pattern)
        secs = self._parse_seconds(pattern, default=60)
        query = """
            SELECT
                pid,
                usename,
                datname,
                application_name,
                state,
                date_trunc('second', now() - xact_start) AS "Xact Age",
                date_trunc('second', now() - state_change) AS "State Age",
                substr(query, 1, 100) AS "Last Query"
            FROM pg_stat_activity
            WHERE xact_start IS NOT NULL
              AND now() - xact_start > interval '{secs} seconds'
            ORDER BY xact_start
            LIMIT 20
        """.format(secs=secs)
        if show_sql:
            yield (None, None, None, query.strip(), "", True, True)
            return
        headers, rows, status, ok = self._run_merged_diag(query, "Xact Age")
        if not ok:
            yield (None, None, None, status, "", False, True)
            return
        yield (None, rows, headers, status, "", True, True)

    def _cmd_lock(self, pattern="", **_):
        """\\lock：锁等待及阻塞者，主备两路合并。

        锁是节点本地的：主库上写业务的锁等待、备库上读业务的锁等待是两套，
        只看一边会漏。两路各查一次，输出带 Node/Role 区分，不要把两个节点的
        等待链当成一条。

        GaussDB 没有 pg_blocking_pids()，这里把 pg_locks 自关联求阻塞者：
        w 是未授予（等待中）的锁，b 是同一锁对象上已授予的锁，w.pid <> b.pid。
        表名走 pg_class/pg_namespace 拼接，不用 ::regclass（避免 oid 转换差异）。
        已在内网实测（GaussDB Kernel 507.0.0 / gsrpt001db）验证阻塞关系正确。
        """
        show_sql, _ = self._split_sql_flag(pattern)
        query = """
            SELECT
                w.pid AS "Blocked PID",
                wa.usename AS "Blocked User",
                w.mode AS "Blocked Mode",
                COALESCE(n.nspname || '.' || c.relname, '-') AS "Relation",
                b.pid AS "Blocking PID",
                ba.usename AS "Blocking User",
                b.mode AS "Blocking Mode",
                ba.state AS "Blocking State",
                date_trunc('second', now() - wa.query_start) AS "Wait Time",
                substr(wa.query, 1, 80) AS "Blocked Query",
                substr(ba.query, 1, 80) AS "Blocking Query"
            FROM pg_locks w
            JOIN pg_locks b
              ON  w.locktype      IS NOT DISTINCT FROM b.locktype
              AND w.database      IS NOT DISTINCT FROM b.database
              AND w.relation      IS NOT DISTINCT FROM b.relation
              AND w.page          IS NOT DISTINCT FROM b.page
              AND w.tuple         IS NOT DISTINCT FROM b.tuple
              AND w.virtualxid    IS NOT DISTINCT FROM b.virtualxid
              AND w.transactionid IS NOT DISTINCT FROM b.transactionid
              AND w.classid       IS NOT DISTINCT FROM b.classid
              AND w.objid         IS NOT DISTINCT FROM b.objid
              AND w.objsubid      IS NOT DISTINCT FROM b.objsubid
              AND w.pid <> b.pid
            LEFT JOIN pg_stat_activity wa ON wa.pid = w.pid
            LEFT JOIN pg_stat_activity ba ON ba.pid = b.pid
            LEFT JOIN pg_class     c ON c.oid = w.relation
            LEFT JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE NOT w.granted
              AND b.granted
            ORDER BY wa.query_start
            LIMIT 50
        """
        if show_sql:
            yield (None, None, None, query.strip(), "", True, True)
            return
        headers, rows, status, ok = self._run_merged_diag(query, "Wait Time")
        if not ok:
            yield (None, None, None, status, "", False, True)
            return
        yield (None, rows, headers, status, "", True, True)

    def _cmd_diag(self, **_):
        """\\diag：诊断旁路连接的状态。

        显示主连接所在节点、旁路目标（缺的那一侧）、旁路连接是否已建立、
        还剩多少空闲/存活时间、累计建连次数，以及当前账号在
        pg_stat_activity 里的可见性。排查“\\slow 为什么是空结果”时先看这里：
        节点对不对、权限够不够、旁路落在哪台。
        """
        lines = []
        local_info = getattr(self._executor, "node_info", None) or {}
        local_node, local_role = self._node_label(local_info)
        local_primary = self._local_is_primary()
        lines.append("主连接：%s（%s）" % (local_node, local_role))

        if not self._multi_node():
            lines.append("旁路：单节点配置（host 单 IP），不做旁路")
        else:
            target = "read-only" if local_primary else "read-write"
            target_name = "备库" if local_primary else "主库"
            lines.append("旁路目标：%s（target_session_attrs=%s）" % (target_name, target))

        if self._diag is None:
            lines.append("诊断通道：未初始化（executor 未注入）")
        else:
            st = self._diag.status()
            if st["open"]:
                node, role = self._node_label(st)
                lines.append(
                    "诊断通道：%s（%s）已建立，空闲剩余 %ds / 存活剩余 %ds"
                    % (node, role, int(st.get("idle_left", 0)),
                       int(st.get("life_left", 0)))
                )
            else:
                lines.append("诊断通道：未建立（懒建，执行 \\slow 时才连）")
            lines.append(
                "  累计建立 %d 次 / 关闭 %d 次" % (st["created"], st["closed"])
            )
            if st.get("last_error"):
                lines.append("  上次建连失败：%s" % st["last_error"])

        cur = self.current_cursor
        conn = getattr(cur, "connection", None) if cur is not None else None
        if conn is not None:
            vis, total = self._visibility(conn)
            if vis is not None:
                lines.append("本连接所在库：可见会话 %d / 连接总数 %d" % (vis, total))
                if vis <= 1 and total and total > 1:
                    lines.append("  ⚠ 只能看到自己的会话，需要 monadmin 才能看全部")
        yield (None, None, None, "\n".join(lines), "", True, True)

    def _cmd_tablestat(self, pattern="", **_):
        r"""\tablestat [pattern]：表扫描统计。

        不带参数时按 seq_scan 列 Top 20；带 ``表名`` 只显示该表（跨 schema 同名
        表都会列出），带 ``schema.表名`` 精确到某个 schema；`*` `?` 通配、中文
        表名均可（与 \d 系列同一套 pattern 规则）。

        seq_scan 远大于 idx_scan 且表不小的，是缺索引嫌疑；n_dead_tup 高说明
        该 vacuum。Live/Dead Rows 是统计估算值（n_live_tup/n_dead_tup），
        没 analyze 过会是 0，不能当真实行数。
        """
        where = ""
        if pattern:
            conds = self._name_conditions(pattern, "schemaname", "relname")
            where = "WHERE " + " AND ".join(conds) if conds else ""
        query = f"""
            SELECT
                schemaname AS "Schema",
                relname AS "Table",
                seq_scan AS "Seq Scan",
                idx_scan AS "Idx Scan",
                n_live_tup AS "Live(est)",
                n_dead_tup AS "Dead(est)",
                pg_size_pretty(pg_total_relation_size(relid)) AS "Total Size"
            FROM pg_stat_user_tables
            {where}
            ORDER BY seq_scan DESC
            LIMIT 20
        """
        yield (None, None, None, None, query, True, True)

    def _cmd_idxstat(self, **_):
        """\\idxstat：从未被扫描过的普通索引（非唯一、非主键、idx_scan = 0）。

        这些索引占空间还拖慢写入，但删之前要确认：分区表的本地索引在
        pg_stat_user_indexes 里统计可能恒为 0（假阳性），实例刚重启过也不算数。
        """
        query = """
            SELECT
                s.schemaname AS "Schema",
                s.relname AS "Table",
                s.indexrelname AS "Index",
                s.idx_scan AS "Idx Scan",
                pg_size_pretty(pg_relation_size(s.indexrelid)) AS "Index Size"
            FROM pg_stat_user_indexes s
            JOIN pg_index i ON i.indexrelid = s.indexrelid
            WHERE NOT i.indisunique
              AND NOT i.indisprimary
              AND s.idx_scan = 0
            ORDER BY pg_relation_size(s.indexrelid) DESC
            LIMIT 20
        """
        yield (None, None, None, None, query, True, True)

    def _cmd_distribution(self, pattern="", **_):
        r"""\dist [pattern]：显示表的 Schema / 名称 / 类型 / 占用大小。

        集中式部署没有分布/分片信息，这里只给表的基本信息与体积。
        pattern 与 \d 系列同一套规则：`*` `?` 通配、`schema.` 前缀、中文表名。
        """
        if not pattern:
            # 这类"提示文本"必须放 status 位（第 4 个），放第 5 个会被当 SQL 发给数据库
            yield (None, None, None,
                   "请指定表名：\\dist [schema.]表名[*]", "", False, True)
            return

        conds = self._name_conditions(pattern, "n.nspname", "c.relname")
        where = "WHERE " + " AND ".join(conds) if conds else ""
        query = f"""
            SELECT
                n.nspname AS "Schema",
                c.relname AS "Table",
                CASE c.relkind
                    WHEN 'r' THEN 'table'
                    WHEN 'p' THEN 'partitioned table'
                END AS "Type",
                pg_catalog.pg_size_pretty(pg_catalog.pg_table_size(c.oid)) AS "Size"
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON c.relnamespace = n.oid
            {where}
            ORDER BY 1, 2
        """
        yield (None, None, None, None, query, True, True)

    def _cmd_encoding(self, **_):
        """Show client encoding."""
        query = "SELECT pg_client_encoding() AS \"Client Encoding\""
        yield (None, None, None, None, query, True, True)

    def pset_pager(self, value):
        """Set pager configuration."""
        self.pager_config = value
