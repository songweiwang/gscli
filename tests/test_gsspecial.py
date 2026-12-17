import pytest
from gscli.gsspecial import GSSpecial
from gscli.packages.sqlcompletion import (
    suggest_type,
    Special,
    Database,
    Schema,
    Table,
    View,
    Function,
    Datatype,
)
from utils import dbtest


def _sql_for(command):
    """跑一条 \\d 系列命令，取出它要执行的 SQL 文本。

    这些 handler 只 yield 一段 SQL，executor 那边 cur.execute(out_sql) 直接跑，
    所以断言生成的 SQL 就等于断言行为。
    """
    special = GSSpecial()
    out = list(special.execute(None, command))
    assert len(out) == 1, command
    assert out[0][4], command
    return out[0][4]


def test_slash_suggests_special():
    suggestions = suggest_type("\\", "\\")
    assert set(suggestions) == {Special()}


def test_slash_d_suggests_special():
    suggestions = suggest_type("\\d", "\\d")
    assert set(suggestions) == {Special()}


def test_dn_suggests_schemata():
    suggestions = suggest_type("\\dn ", "\\dn ")
    assert suggestions == (Schema(),)

    suggestions = suggest_type("\\dn xxx", "\\dn xxx")
    assert suggestions == (Schema(),)


def test_d_suggests_tables_views_and_schemas():
    suggestions = suggest_type(r"\d ", r"\d ")
    assert set(suggestions) == {Schema(), Table(schema=None), View(schema=None)}

    suggestions = suggest_type(r"\d xxx", r"\d xxx")
    assert set(suggestions) == {Schema(), Table(schema=None), View(schema=None)}


def test_d_dot_suggests_schema_qualified_tables_or_views():
    suggestions = suggest_type(r"\d myschema.", r"\d myschema.")
    assert set(suggestions) == {Table(schema="myschema"), View(schema="myschema")}

    suggestions = suggest_type(r"\d myschema.xxx", r"\d myschema.xxx")
    assert set(suggestions) == {Table(schema="myschema"), View(schema="myschema")}


def test_df_suggests_schema_or_function():
    suggestions = suggest_type("\\df xxx", "\\df xxx")
    assert set(suggestions) == {Function(schema=None, usage="special"), Schema()}

    suggestions = suggest_type("\\df myschema.xxx", "\\df myschema.xxx")
    assert suggestions == (Function(schema="myschema", usage="special"),)


def test_leading_whitespace_ok():
    cmd = "\\dn "
    whitespace = "   "
    suggestions = suggest_type(whitespace + cmd, whitespace + cmd)
    assert suggestions == suggest_type(cmd, cmd)


def test_dT_suggests_schema_or_datatypes():
    text = "\\dT "
    suggestions = suggest_type(text, text)
    assert set(suggestions) == {Schema(), Datatype(schema=None)}


def test_schema_qualified_dT_suggests_datatypes():
    text = "\\dT foo."
    suggestions = suggest_type(text, text)
    assert suggestions == (Datatype(schema="foo"),)


@pytest.mark.parametrize("command", ["\\c ", "\\connect "])
def test_c_suggests_databases(command):
    suggestions = suggest_type(command, command)
    assert suggestions == (Database(),)


# ── \d 系列的 pattern 解析：带 schema 前缀要能跨 search_path ──────────────
# 背景：\di / \df / \dp 之前把 pattern 直接丢给 ILIKE（`sch.*` 变成
# "名字以 sch. 开头"，永远查不到），并且死死带上 pg_table_is_visible，
# 于是 `\di sch.*` 看不到其他 schema 下的索引。

_SCHEMA_QUALIFIED = "n.nspname OPERATOR(pg_catalog.~) '^(sch)$'"


@pytest.mark.parametrize(
    "command",
    ["\\di sch.*", "\\df sch.*", "\\dp sch.*", "\\dT sch.*",
     "\\dD sch.*", "\\dE sch.*", "\\do sch.*", "\\dt sch.*", "\\dv sch.*"],
)
def test_schema_qualified_pattern_skips_visibility(command):
    sql = _sql_for(command)
    assert _SCHEMA_QUALIFIED in sql
    # 带了 schema 前缀就不该再被 search_path 可见性挡住
    assert "pg_table_is_visible" not in sql
    assert "pg_function_is_visible" not in sql
    # 也不该再排除 pg_catalog / information_schema
    assert "nspname <> 'pg_catalog'" not in sql
    assert "nspname <> 'information_schema'" not in sql


@pytest.mark.parametrize("command", ["\\di", "\\df", "\\dp", "\\dt", "\\dv"])
def test_plain_pattern_keeps_search_path_filter(command):
    sql = _sql_for(command)
    assert "OPERATOR(pg_catalog.~) '^(sch)$'" not in sql
    assert ("pg_table_is_visible" in sql) or ("pg_function_is_visible" in sql)
    assert "nspname <> 'pg_catalog'" in sql


def test_schema_qualified_pattern_includes_system_schema():
    sql = _sql_for("\\di pg_catalog.*")
    assert "n.nspname OPERATOR(pg_catalog.~) '^(pg_catalog)$'" in sql
    assert "nspname <> 'pg_catalog'" not in sql


@pytest.mark.parametrize(
    "command,expected",
    [
        ("\\dn sch*", "n.nspname OPERATOR(pg_catalog.~) '^(sch.*)$'"),
        ("\\du adm*", "r.rolname OPERATOR(pg_catalog.~) '^(adm.*)$'"),
        ("\\db ts*", "s.spcname OPERATOR(pg_catalog.~) '^(ts.*)$'"),
        ("\\dx pl*", "e.extname OPERATOR(pg_catalog.~) '^(pl.*)$'"),
    ],
)
def test_name_only_commands_accept_pattern(command, expected):
    # \dn \du \db \dx 没有 schema 维度，pattern 只按名字匹配
    assert expected in _sql_for(command)


def test_pattern_keeps_non_ascii_and_escapes_quote():
    # _sanitize_pattern 会把非 ASCII 和引号全剥掉，导致中文对象名搜不到
    assert "'^(索引.*)$'" in _sql_for("\\di 索引*")
    # 单引号必须转义，不能把 pattern 拼成注入
    assert "'^(x''; drop table t; --)$'" in _sql_for("\\di x'; DROP TABLE t; --")


def _flat(sql):
    """把 SQL 压成一行，方便断言跨行的条件片段。"""
    return " ".join(sql.split())


def test_ddp_pattern_matches_schema_or_owner():
    # psql 的 \ddp pattern 同时匹配 schema 名和属主名（OR）
    sql = _flat(_sql_for("\\ddp ddps"))
    assert "n.nspname OPERATOR(pg_catalog.~) '^(ddps)$'" in sql
    assert ("pg_catalog.pg_get_userbyid(d.defaclrole) "
            "OPERATOR(pg_catalog.~) '^(ddps)$'") in sql


def test_ddp_without_pattern_lists_all():
    assert "OPERATOR(pg_catalog.~)" not in _sql_for("\\ddp")


@pytest.mark.parametrize("command,expected", [
    ("\\dist t1", "relname OPERATOR(pg_catalog.~) '^(t1)$'"),
    ("\\tablestat t1", "relname OPERATOR(pg_catalog.~) '^(t1)$'"),
])
def test_dist_and_tablestat_accept_pattern(command, expected):
    # 这两个命令原来走 _parse_qualified_name，只认裸标识符，* 和中文名都不行
    assert expected in _flat(_sql_for(command))


@pytest.mark.parametrize("command,expected", [
    ("\\dist sch.*", "n.nspname OPERATOR(pg_catalog.~) '^(sch)$'"),
    ("\\tablestat sch.*", "schemaname OPERATOR(pg_catalog.~) '^(sch)$'"),
])
def test_dist_and_tablestat_schema_prefix(command, expected):
    assert expected in _flat(_sql_for(command))


def test_dist_keeps_chinese_name():
    assert "'^(中文表)$'" in _sql_for("\\dist 中文表")



def _fetch(connection, command):
    """按 executor 的方式执行 \\d 系列生成的 SQL（cur.execute(out_sql) 无参数）。"""
    with connection.cursor() as cur:
        cur.execute(_sql_for(command))
        return cur.fetchall()


@dbtest
def test_di_and_df_reach_other_schema(connection):
    """真库回归：\\di / \\df 带 schema 前缀要能穿过 search_path。"""
    with connection.cursor() as cur:
        for schema in ("_gscli_p1", "_gscli_p2"):
            cur.execute("DROP SCHEMA IF EXISTS %s CASCADE" % schema)
            cur.execute("CREATE SCHEMA %s" % schema)
            cur.execute("CREATE TABLE %s.t_dup (id int)" % schema)
            cur.execute("CREATE INDEX idx_dup ON %s.t_dup (id)" % schema)
            cur.execute("CREATE FUNCTION %s.f_dup() RETURNS int AS "
                        "'SELECT 1' LANGUAGE sql" % schema)
    try:
        # 带 schema 前缀：只出目标 schema 的对象
        rows = _fetch(connection, "\\di _gscli_p2.*")
        assert rows, "\\di _gscli_p2.* 什么都没查出来"
        assert {r[0] for r in rows} == {"_gscli_p2"}

        rows = _fetch(connection, "\\df _gscli_p2.*")
        assert rows, "\\df _gscli_p2.* 什么都没查出来"
        assert {r[0] for r in rows} == {"_gscli_p2"}

        # 不带前缀：这两个 schema 都在 search_path 之外，不许出现
        assert "_gscli_p2" not in {r[0] for r in _fetch(connection, "\\di")}
        assert "_gscli_p2" not in {r[0] for r in _fetch(connection, "\\df")}

        # \di 的名字部分仍然要能用通配
        rows = _fetch(connection, "\\di _gscli_p2.idx_*")
        assert [r[1] for r in rows] == ["idx_dup"]
    finally:
        with connection.cursor() as cur:
            for schema in ("_gscli_p1", "_gscli_p2"):
                cur.execute("DROP SCHEMA IF EXISTS %s CASCADE" % schema)


