"""
gsspecial - GaussDB backslash commands for gscli.

GaussDB uses pg_catalog system tables (maintained for PG-compatible access),
plus GaussDB-specific schemas (dbe_perf, sys, etc.).
"""

import logging
import re
from collections import OrderedDict


def _sanitize_pattern(pattern):
    """Sanitize user input for SQL LIKE patterns.

    Escapes SQL wildcards and special characters to prevent injection.
    Only allows alphanumeric, underscore, dot, and wildcard (% and _).
    """
    if not pattern:
        return pattern
    # Remove any characters that aren't alphanumeric, underscore, dot, space, or wildcards
    sanitized = re.sub(r"[^a-zA-Z0-9_.% *?]", "", pattern)
    # Convert shell-style wildcards to SQL LIKE
    sanitized = sanitized.replace("*", "%").replace("?", "_")
    return sanitized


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
            'Show basic performance statistics from dbe_perf.',
            arg_type=NO_QUERY,
        )
        # GaussDB-specific: workload info
        self.register(
            self._cmd_workload, '\\workload', '\\workload',
            'Show workload group and resource pool information.',
            arg_type=NO_QUERY,
        )
        # GaussDB-specific: distribution info
        self.register(
            self._cmd_distribution, '\\dist', '\\dist [table]',
            'Show table distribution/sharding information.',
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

    def _cmd_list_tables(self, pattern="", verbose=False, **_):
        """List tables matching pattern."""
        schema_filter = ""
        name_filter = ""
        if '.' in pattern:
            schema_filter, name_filter = pattern.split('.', 1)
        elif pattern:
            name_filter = pattern

        if verbose:
            cols = """
                c.relname AS "Name",
                pg_catalog.pg_get_userbyid(c.relowner) AS "Owner",
                CASE c.relkind
                    WHEN 'r' THEN 'table'
                    WHEN 'p' THEN 'partitioned table'
                    WHEN 'f' THEN 'foreign table'
                END AS "Type",
                pg_catalog.pg_size_pretty(pg_catalog.pg_table_size(c.oid)) AS "Size",
                pg_catalog.obj_description(c.oid, 'pg_class') AS "Description"
            """
        else:
            cols = """
                n.nspname AS "Schema",
                c.relname AS "Name",
                CASE c.relkind
                    WHEN 'r' THEN 'table'
                    WHEN 'p' THEN 'partitioned table'
                    WHEN 'f' THEN 'foreign table'
                END AS "Type"
            """

        query = f"""
            SELECT {cols}
            FROM pg_catalog.pg_class c
            LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p', 'f')
              AND n.nspname <> 'pg_catalog'
              AND n.nspname <> 'information_schema'
              AND pg_catalog.pg_table_is_visible(c.oid)
        """
        safe_name = _sanitize_pattern(name_filter) if name_filter else None
        safe_schema = _sanitize_identifier(schema_filter) if schema_filter else None
        if safe_name:
            query += f" AND c.relname ILIKE '{safe_name}'"
        if safe_schema:
            query += f" AND n.nspname = '{safe_schema}'"
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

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
            WHERE n.nspname <> 'pg_catalog'
              AND pg_catalog.pg_table_is_visible(c.oid)
        """
        safe_pattern = _sanitize_pattern(pattern) if pattern else None
        # Note: pattern will be applied by the executor using mogrify
        if safe_pattern:
            query += f" AND c.relname ILIKE '{safe_pattern}'"
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

    def _cmd_list_views(self, pattern="", verbose=False, **_):
        """List views."""
        if verbose:
            cols = """
                n.nspname AS "Schema",
                c.relname AS "Name",
                pg_catalog.pg_get_userbyid(c.relowner) AS "Owner",
                pg_catalog.obj_description(c.oid, 'pg_class') AS "Description"
            """
        else:
            cols = """
                n.nspname AS "Schema",
                c.relname AS "Name"
            """
        query = f"""
            SELECT {cols}
            FROM pg_catalog.pg_class c
            LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('v', 'm')
              AND n.nspname <> 'pg_catalog'
              AND n.nspname <> 'information_schema'
              AND pg_catalog.pg_table_is_visible(c.oid)
        """
        safe_pattern = _sanitize_pattern(pattern) if pattern else None
        if safe_pattern:
            query += f" AND c.relname ILIKE '{safe_pattern}'"
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

    def _cmd_list_sequences(self, pattern="", verbose=False, **_):
        """List sequences."""
        if verbose:
            cols = """
                n.nspname AS "Schema",
                c.relname AS "Name",
                pg_catalog.pg_get_userbyid(c.relowner) AS "Owner"
            """
        else:
            cols = """
                n.nspname AS "Schema",
                c.relname AS "Name"
            """
        query = f"""
            SELECT {cols}
            FROM pg_catalog.pg_class c
            LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind = 'S'
              AND n.nspname <> 'pg_catalog'
              AND n.nspname <> 'information_schema'
              AND pg_catalog.pg_table_is_visible(c.oid)
        """
        safe_pattern = _sanitize_pattern(pattern) if pattern else None
        if safe_pattern:
            query += f" AND c.relname ILIKE '{safe_pattern}'"
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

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
            WHERE n.nspname <> 'pg_catalog'
              AND n.nspname <> 'information_schema'
              AND pg_catalog.pg_function_is_visible(p.oid)
        """
        safe_pattern = _sanitize_pattern(pattern) if pattern else None
        if safe_pattern:
            query += f" AND p.proname ILIKE '{safe_pattern}'"
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

    def _cmd_list_schemas(self, pattern="", **_):
        """List schemas."""
        query = """
            SELECT n.nspname AS "Name",
                   pg_catalog.pg_get_userbyid(n.nspowner) AS "Owner"
            FROM pg_catalog.pg_namespace n
            WHERE n.nspname !~ '^pg_'
              AND n.nspname <> 'information_schema'
            ORDER BY 1"""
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
            WHERE r.rolname !~ '^pg_'
            ORDER BY 1"""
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
            WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
              AND n.nspname <> 'pg_catalog'
              AND n.nspname <> 'information_schema'
              AND pg_catalog.pg_table_is_visible(c.oid)""" % cols
        safe = _sanitize_pattern(pattern) if pattern else None
        if safe:
            query += " AND c.relname ILIKE '%s'" % safe
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

    def _cmd_default_privileges(self, pattern="", verbose=False, **_):
        r"""\ddp：默认权限（ALTER DEFAULT PRIVILEGES）。"""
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
            LEFT JOIN pg_catalog.pg_namespace n ON n.oid = d.defaclnamespace
            ORDER BY 1, 2, 3"""
        yield (None, None, None, None, query, True, True)

    # ---- 其他对象清单 ----

    def _cmd_list_matviews(self, pattern="", verbose=False, **_):
        r"""\dm：物化视图。"""
        if verbose:
            cols = """
                n.nspname AS "Schema",
                c.relname AS "Name",
                pg_catalog.pg_get_userbyid(c.relowner) AS "Owner",
                pg_catalog.pg_size_pretty(pg_catalog.pg_table_size(c.oid)) AS "Size",
                pg_catalog.obj_description(c.oid, 'pg_class') AS "Description\""""
        else:
            cols = """
                n.nspname AS "Schema",
                c.relname AS "Name",
                pg_catalog.pg_get_userbyid(c.relowner) AS "Owner\""""
        query = """
            SELECT %s
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind = 'm'
              AND n.nspname <> 'pg_catalog'
              AND n.nspname <> 'information_schema'""" % cols
        safe = _sanitize_pattern(pattern) if pattern else None
        if safe:
            query += " AND c.relname ILIKE '%s'" % safe
        query += " ORDER BY 1, 2"
        yield (None, None, None, None, query, True, True)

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
                               WHERE el.oid = t.typelem AND el.typarray = t.oid)
              AND n.nspname <> 'pg_catalog'
              AND n.nspname <> 'information_schema'"""
        safe = _sanitize_pattern(pattern) if pattern else None
        if safe:
            query += " AND t.typname ILIKE '%s'" % safe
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
        safe = _sanitize_pattern(pattern) if pattern else None
        if safe:
            query += " AND t.typname ILIKE '%s'" % safe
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
            WHERE c.relkind = 'f'
              AND n.nspname <> 'pg_catalog'
              AND n.nspname <> 'information_schema'"""
        safe = _sanitize_pattern(pattern) if pattern else None
        if safe:
            query += " AND c.relname ILIKE '%s'" % safe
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
            WHERE n.nspname <> 'pg_catalog'
              AND n.nspname <> 'information_schema'"""
        safe = _sanitize_pattern(pattern) if pattern else None
        if safe:
            query += " AND c.cfgname ILIKE '%s'" % safe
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
            WHERE n.nspname <> 'pg_catalog'
              AND n.nspname <> 'information_schema'"""
        safe = _sanitize_pattern(pattern) if pattern else None
        if safe:
            query += " AND o.oprname ILIKE '%s'" % safe
        query += " ORDER BY 1, 2, 3, 4"
        yield (None, None, None, None, query, True, True)

    def _cmd_list_tablespaces(self, pattern="", verbose=False, **_):
        r"""\db：表空间。"""
        query = """
            SELECT s.spcname AS "Name",
                   pg_catalog.pg_get_userbyid(s.spcowner) AS "Owner",
                   pg_catalog.pg_tablespace_location(s.oid) AS "Location"
            FROM pg_catalog.pg_tablespace s"""
        safe = _sanitize_pattern(pattern) if pattern else None
        if safe:
            query += " WHERE s.spcname ILIKE '%s'" % safe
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
        safe = _sanitize_pattern(pattern) if pattern else None
        if safe:
            query += " WHERE e.extname ILIKE '%s'" % safe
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

        # 分区表：Partition key（psql 还会跟一行分区个数，\d+ 时才列出具体分区名）
        if relkind == "p":
            try:
                rows = run("SELECT pg_catalog.pg_get_partkeydef(%s)", (oid,))
                if rows and rows[0][0]:
                    out.append("Partition key: %s" % rows[0][0])
            except Exception as exc:
                _logger.debug("取分区键失败: %r", exc)
            if not verbose:
                try:
                    rows = run(
                        "SELECT count(*) FROM pg_catalog.pg_inherits WHERE inhparent = %s",
                        (oid,),
                    )
                    cnt = rows[0][0] if rows else 0
                    if cnt:
                        out.append(
                            "Number of partitions: %d (Use \\d+ to list them.)" % cnt
                        )
                except Exception as exc:
                    _logger.debug("取分区个数失败: %r", exc)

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
                            line += " " + (indexdef[pos + 7:] if pos >= 0 else (indexdef or ""))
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
            try:
                rows = run(
                    """SELECT pg_catalog.quote_ident(n.nspname) || '.' ||
                              pg_catalog.quote_ident(c.relname)
                         FROM pg_catalog.pg_inherits i
                         JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
                         JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        WHERE i.inhparent = %s
                        ORDER BY c.relname""",
                    (oid,),
                )
                if rows:
                    names = [r[0] for r in rows]
                    pad = " " * len("Partitions: ")
                    out.append("Partitions: " + (",\n" + pad).join(names))
            except Exception as exc:
                _logger.debug("取分区列表失败: %r", exc)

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
            # 不带参数：列出所有表（与 psql 的 \d 一致）
            yield from self._cmd_list_tables(verbose=verbose)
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

    def _cmd_distribution(self, pattern="", **_):
        """Show table distribution info."""
        if not pattern:
            # 这类"提示文本"必须放 status 位（第 4 个），放第 5 个会被当 SQL 发给数据库
            yield (None, None, None,
                   "请指定表名：\\dist <表名>", "", False, True)
            return
        safe_pattern = _sanitize_identifier(pattern)
        if not safe_pattern:
            yield (None, None, None,
                   "表名不合法：%s（只允许字母、数字、下划线）" % pattern, "", False, True)
            return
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
            WHERE c.relname = '{safe_pattern}'
        """
        yield (None, None, None, None, query, True, True)

    def _cmd_encoding(self, **_):
        """Show client encoding."""
        query = "SELECT pg_client_encoding() AS \"Client Encoding\""
        yield (None, None, None, None, query, True, True)

    def pset_pager(self, value):
        """Set pager configuration."""
        self.pager_config = value
