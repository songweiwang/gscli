import io

p = 'gscli/gsspecial.py'
s = io.open(p, encoding='utf-8').read()

# ---------- A) 注册 ----------
anchor = "        # GaussDB-specific: version info"
reg = r"""        # 权限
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

        # GaussDB-specific: version info"""
assert anchor in s
s = s.replace(anchor, reg, 1)

# ---------- B) 实现 ----------
impl = r'''    # ---- 权限 ----

    def _cmd_privileges(self, pattern="", verbose=False, **_):
        """\dp / \z：看表/视图/序列的 ACL。"""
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
        """\ddp：默认权限（ALTER DEFAULT PRIVILEGES）。"""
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
        """\dm：物化视图。"""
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
        """\dT：数据类型（不含数组类型）。"""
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
        """\dD：domain。"""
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
        """\dE：外部表。"""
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
        """\dF：文本检索配置（GaussDB 没有这套系统表时会直接报错，属正常）。"""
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
        """\do：操作符。"""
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
        """\db：表空间。"""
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
        """\dx：已安装扩展。"""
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
        """\sf：打印函数/存储过程定义。"""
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

'''

idx = s.index("    _RELKIND_TITLE = {")
head = s.rindex("    # ---- ", 0, idx)
s = s[:head] + impl + s[head:]
io.open(p, 'w', encoding='utf-8', newline='\n').write(s)
print("written")
