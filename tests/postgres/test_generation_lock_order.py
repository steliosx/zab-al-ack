"""019: stage_generation() and project() take the alert row before the generation lock.

Single-session checks that run on PGlite as well as native PostgreSQL: the
installed bodies, their grants, the recorded routine digest and capture health
after a fresh install and after a populated upgrade from the 008 bodies. Two
sessions contending for the locks are covered by the native-only cases in
test_native_generation_fence.py.
"""

from pathlib import Path

import pytest
from psycopg import sql

from conftest import connect_role
from test_background_result_fencing import seed, snapshot

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = (ROOT / "sql/migrations/019_generation_lock_order.sql").read_text()
FENCE = (ROOT / "sql/migrations/008_generation_fence.sql").read_text()
RESEAL = (
    (ROOT / "sql/install/13_reseal.sql")
    .read_text()
    .replace("BEGIN;", "")
    .replace("COMMIT;", "")
)
SIGNATURES = ("zabalack.stage_generation(text,uuid,jsonb)", "zabalack.project(uuid)")
ROW_LOCKS = {
    "zabalack.stage_generation(text,uuid,jsonb)": "FROM public.alerts WHERE id=p_alert FOR UPDATE",
    "zabalack.project(uuid)": "FROM public.alerts WHERE id=a.alert_id FOR UPDATE",
}


def body_008(name):
    """008's definition of one function, made re-runnable on an installed database."""
    start = FENCE.index(f"FUNCTION zabalack.{name}(")
    start = FENCE.rindex("CREATE", 0, start)
    end = FENCE.index("END $$;", start) + len("END $$;")
    return FENCE[start:end].replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


def failure(conn, statement):
    conn.execute(
        sql.SQL("""DO $test$ DECLARE refusal text := ''; BEGIN
      BEGIN EXECUTE {}; EXCEPTION WHEN OTHERS THEN refusal := SQLERRM; END;
      PERFORM set_config('ack_test.lock_order_refusal',refusal,true);
    END $test$""").format(sql.Literal(statement))
    )
    return conn.execute("SELECT current_setting('ack_test.lock_order_refusal')").fetchone()[0]


def installed(conn):
    """For each function: (row lock position < generation lock position, ACL)."""
    result = {}
    for signature in SIGNATURES:
        source, acl = conn.execute(
            "SELECT prosrc, proacl::text FROM pg_proc WHERE oid=%s::regprocedure", (signature,)
        ).fetchone()
        row = source.index(ROW_LOCKS[signature])
        generation = source.index("pg_advisory_xact_lock(hashtextextended('zabalack.generation:'")
        result[signature] = (row < generation, acl)
    return result


def healthy(conn):
    return conn.execute("SELECT (zabalack.capture_health())->>'functions_ok'").fetchone()[0]


def digest_recorded(conn):
    return conn.execute(
        "SELECT routine_bodies_md5=(zabalack.catalog_fingerprints()->>'routines') "
        "FROM zabalack.installation WHERE singleton"
    ).fetchone()[0]


@pytest.fixture(params=["fresh", "populated-018-upgrade"])
def lab(pg_lab, request):
    with connect_role(pg_lab, "zabalack_owner") as conn:
        conn.prepare_threshold = None
        with conn.transaction(force_rollback=True):
            seed(conn), seed(conn)
            if request.param == "populated-018-upgrade":
                # The routines 018 left installed: 008's bodies, generation lock first.
                # A populated routine upgrade, not historical ledger execution.
                conn.execute(body_008("stage_generation"))
                conn.execute(body_008("project"))
                conn.execute(
                    "UPDATE zabalack.installation SET routine_bodies_md5="
                    "(zabalack.catalog_fingerprints()->>'routines') WHERE singleton"
                )
                conn.execute(RESEAL)
                assert healthy(conn) == "true"
                assert all(not first for first, _ in installed(conn).values()), \
                    "precondition: the 008 bodies take the generation lock first"
                acls = {name: acl for name, (_, acl) in installed(conn).items()}
                before = snapshot(conn)
                conn.execute("SET ROLE zabalack_owner")
                conn.execute(MIGRATION)
                assert snapshot(conn) == before, "019 changes no ledger row"
                conn.execute("SET ROLE zabalack_owner")
                assert {name: acl for name, (_, acl) in installed(conn).items()} == acls, \
                    "CREATE OR REPLACE keeps both functions' grants"
                assert digest_recorded(conn), "019 records the new routine digest"
                assert healthy(conn) == "false", "the seal must be renewed after 019"
                conn.execute(RESEAL)
            yield conn


def test_both_functions_take_the_alert_row_before_the_generation_lock(lab):
    assert all(first for first, _ in installed(lab).values())


def test_the_installation_is_healthy_and_its_routine_digest_current(lab):
    assert healthy(lab) == "true"
    assert digest_recorded(lab)


def test_neither_function_is_executable_by_public_and_the_worker_keeps_project(lab):
    stage_acl, project_acl = (installed(lab)[name][1] for name in SIGNATURES)
    for acl in (stage_acl, project_acl):
        items = acl.strip("{}").split(",")
        assert not any(item.startswith("=") for item in items), f"no grant to PUBLIC: {acl}"
    assert any(item.startswith("zabalack_worker=X/") for item in project_acl.strip("{}").split(","))


@pytest.mark.parametrize(
    "problem,expected",
    [("schema", "019 requires schema 5"), ("drift", "routine body drift before 019")],
)
def test_migration_refuses_unqualified_predecessor(pg_lab, problem, expected):
    with connect_role(pg_lab, "zabalack_owner") as conn:
        conn.prepare_threshold = None
        with conn.transaction(force_rollback=True):
            conn.execute(
                "UPDATE zabalack.installation SET "
                + ("schema_version=4" if problem == "schema" else "routine_bodies_md5='untrusted'")
            )
            assert expected in failure(conn, MIGRATION)
