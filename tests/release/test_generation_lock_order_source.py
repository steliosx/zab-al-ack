"""Migration 019 moves the generation lock after the alert row and changes nothing else.

A file-level check of the shipped SQL (no database): for stage_generation() and
project(), 019's body has the same statements as 008's, only reordered, and in
019 the alert-row lock comes before the generation lock. The database checks are
tests/postgres/test_generation_lock_order.py and the native two-session cases in
tests/postgres/test_native_generation_fence.py.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
OLD = (ROOT / 'sql/migrations/008_generation_fence.sql').read_text()
NEW = (ROOT / 'sql/migrations/019_generation_lock_order.sql').read_text()
GENERATION_LOCK = "PERFORM pg_advisory_xact_lock(hashtextextended('zabalack.generation:'"
ROW_LOCK = {'stage_generation': 'FROM public.alerts WHERE id=p_alert FOR UPDATE;',
            'project': 'FROM public.alerts WHERE id=a.alert_id FOR UPDATE;'}


def statements(text: str, name: str) -> list[str]:
    """The function's non-comment lines, stripped, from its CREATE line to END $$."""
    start = text.rindex('CREATE', 0, text.index(f'FUNCTION zabalack.{name}('))
    end = text.index('END $$;', start) + len('END $$;')
    lines = [line.strip() for line in text[start:end].splitlines()]
    lines = [line for line in lines if line and not line.startswith('--')]
    lines[0] = lines[0].replace('CREATE OR REPLACE FUNCTION', 'CREATE FUNCTION')
    return lines


def position(lines: list[str], fragment: str) -> int:
    found = [index for index, line in enumerate(lines) if fragment in line]
    assert len(found) == 1, (fragment, found)
    return found[0]


@pytest.mark.parametrize('name', ['stage_generation', 'project'])
def test_019_has_the_same_statements_as_008_only_reordered(name):
    old, new = statements(OLD, name), statements(NEW, name)
    assert old != new
    assert Counter(old) == Counter(new)
    moved = [line for line in old if line.startswith(GENERATION_LOCK)]
    assert len(moved) == 1
    assert [line for line in old if line not in moved] == [line for line in new if line not in moved], \
        'every statement except the generation lock keeps its place'


@pytest.mark.parametrize('name', ['stage_generation', 'project'])
def test_019_takes_the_alert_row_before_the_generation_lock(name):
    old, new = statements(OLD, name), statements(NEW, name)
    assert position(old, GENERATION_LOCK) < position(old, ROW_LOCK[name]), '008 took the generation lock first'
    assert position(new, ROW_LOCK[name]) < position(new, GENERATION_LOCK), '019 takes the alert row first'


def test_019_replaces_only_these_two_functions_and_keeps_their_grants():
    assert NEW.count('CREATE OR REPLACE FUNCTION') == 2
    assert 'REVOKE ALL ON FUNCTION zabalack.stage_generation(text,uuid,jsonb) FROM PUBLIC;' in NEW
    assert 'REVOKE ALL ON FUNCTION zabalack.project(uuid) FROM PUBLIC;' in NEW
    assert 'GRANT EXECUTE ON FUNCTION zabalack.project(uuid) TO zabalack_worker;' in NEW
    assert 'GRANT EXECUTE ON FUNCTION zabalack.stage_generation' not in NEW, \
        'the application role is named only by sql/install/12_application_grant.sql'
