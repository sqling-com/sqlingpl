"""Records, associative arrays, nested tables, and VARRAYs."""

import pytest

from sqlingpl.errors import PlsqlError

REC = "TYPE t_rec IS RECORD (id NUMBER, nm VARCHAR2(20), sal NUMBER := 0);"


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

def test_record_fields(session):
    out = session.block("""
        r.id := 1; r.nm := 'x';
        DBMS_OUTPUT.PUT_LINE(r.id || '/' || r.nm || '/' || r.sal);
    """, REC + "\n  r t_rec;")
    assert out == ["1/x/0"]


def test_record_field_default(session):
    assert session.value("r.sal", REC + "\n  r t_rec;") == "0"


def test_unknown_field_is_an_error(session):
    with pytest.raises(PlsqlError) as info:
        session.block("r.nope := 1;", REC + "\n  r t_rec;")
    assert "must be declared" in str(info.value)


def test_record_assignment_copies(session):
    # PL/SQL composites assign by value: changing "b" must not touch "a".
    out = session.block("""
        a.id := 1;
        b := a;
        b.id := 2;
        DBMS_OUTPUT.PUT_LINE(a.id || ' ' || b.id);
    """, REC + "\n  a t_rec;\n  b t_rec;")
    assert out == ["1 2"]


def test_record_constructor(session):
    out = session.block("""
        r := t_rec(9, 'nine', 100);
        DBMS_OUTPUT.PUT_LINE(r.id || '/' || r.nm || '/' || r.sal);
    """, REC + "\n  r t_rec;")
    assert out == ["9/nine/100"]


def test_field_type_is_enforced(session):
    with pytest.raises(PlsqlError):
        session.block("r.nm := 'way too long for twenty chars';",
                      REC + "\n  r t_rec;")


# ---------------------------------------------------------------------------
# Associative arrays
# ---------------------------------------------------------------------------

ASSOC = "TYPE t_tab IS TABLE OF VARCHAR2(20) INDEX BY PLS_INTEGER;\n  t t_tab;"


def test_assoc_is_usable_immediately(session):
    out = session.block("t(1) := 'a'; DBMS_OUTPUT.PUT_LINE(t(1));", ASSOC)
    assert out == ["a"]


def test_assoc_is_sparse_and_allows_negative_keys(session):
    out = session.block("""
        t(10) := 'ten'; t(-5) := 'neg'; t(0) := 'zero';
        DBMS_OUTPUT.PUT_LINE(t.COUNT || ' ' || t.FIRST || ' ' || t.LAST);
    """, ASSOC)
    assert out == ["3 -5 10"]


def test_assoc_traversal_with_next(session):
    out = session.block("""
        t(1) := 'a'; t(5) := 'b'; t(9) := 'c';
        i := t.FIRST;
        WHILE i IS NOT NULL LOOP
          DBMS_OUTPUT.PUT_LINE(i || '=' || t(i));
          i := t.NEXT(i);
        END LOOP;
    """, ASSOC + "\n  i PLS_INTEGER;")
    assert out == ["1=a", "5=b", "9=c"]


def test_prior(session):
    out = session.block("""
        t(1) := 'a'; t(5) := 'b';
        DBMS_OUTPUT.PUT_LINE(t.PRIOR(5));
    """, ASSOC)
    assert out == ["1"]


def test_next_past_the_end_is_null(session):
    out = session.block("""
        t(1) := 'a';
        IF t.NEXT(1) IS NULL THEN DBMS_OUTPUT.PUT_LINE('null'); END IF;
    """, ASSOC)
    assert out == ["null"]


def test_exists_and_delete(session):
    out = session.block("""
        t(1) := 'a'; t(2) := 'b';
        DBMS_OUTPUT.PUT_LINE(CASE WHEN t.EXISTS(1) THEN 'y' ELSE 'n' END);
        t.DELETE(1);
        DBMS_OUTPUT.PUT_LINE(CASE WHEN t.EXISTS(1) THEN 'y' ELSE 'n' END);
        DBMS_OUTPUT.PUT_LINE(t.COUNT);
        t.DELETE;
        DBMS_OUTPUT.PUT_LINE(t.COUNT);
    """, ASSOC)
    assert out == ["y", "n", "1", "0"]


def test_missing_subscript_raises_no_data_found(session):
    with pytest.raises(PlsqlError) as info:
        session.block("DBMS_OUTPUT.PUT_LINE(t(99));", ASSOC)
    assert info.value.code == 100


def test_string_indexed_assoc(session):
    out = session.block("""
        t('bob') := 10; t('amy') := 20;
        DBMS_OUTPUT.PUT_LINE(t('bob') || ' ' || t.FIRST || ' ' || t.COUNT);
    """, "TYPE t_tab IS TABLE OF NUMBER INDEX BY VARCHAR2(20);\n  t t_tab;")
    assert out == ["10 amy 2"]


def test_collection_of_records(session):
    out = session.block("""
        t(1) := t_rec(5, 'five', 0);
        t(1).nm := 'FIVE';
        DBMS_OUTPUT.PUT_LINE(t(1).id || '/' || t(1).nm);
    """, REC + "\n  TYPE t_tab IS TABLE OF t_rec INDEX BY PLS_INTEGER;\n  t t_tab;")
    assert out == ["5/FIVE"]


def test_writing_a_field_creates_a_missing_assoc_element(session):
    # An associative array subscript is created on demand by "t(1) := rec", so
    # "t(1).id := 5" creates it too rather than raising.
    out = session.block("""
        t(1).id := 5;
        t(1).nm := 'five';
        DBMS_OUTPUT.PUT_LINE(t.COUNT || ' ' || t(1).id || '/' || t(1).nm);
    """, REC + "\n  TYPE t_tab IS TABLE OF t_rec INDEX BY PLS_INTEGER;\n  t t_tab;")
    assert out == ["1 5/five"]


def test_reading_a_missing_element_field_still_raises(session):
    with pytest.raises(PlsqlError) as info:
        session.block("DBMS_OUTPUT.PUT_LINE(t(1).id);",
                      REC + "\n  TYPE t_tab IS TABLE OF t_rec INDEX BY PLS_INTEGER;"
                            "\n  t t_tab;")
    assert info.value.code == 100


def test_writing_a_field_of_a_missing_nested_table_element_raises(session):
    # A nested table element must be EXTENDed into existence first.
    with pytest.raises(PlsqlError) as info:
        session.block("t := t_tab(); t(1).id := 5;",
                      REC + "\n  TYPE t_tab IS TABLE OF t_rec;\n  t t_tab;")
    assert info.value.code == -6533


def test_an_extended_record_element_takes_field_assignments(session):
    # EXTEND makes a record with null fields, as Oracle does -- not a null
    # that the first field assignment hits as ORA-06530.
    out = session.block("""
        t := t_tab();
        t.EXTEND(2);
        t(1).id := 1;
        t(1).nm := 'x';
        DBMS_OUTPUT.PUT_LINE(t(1).id || t(1).nm || ' ' || NVL(t(2).nm, 'null'));
    """, REC + "\n  TYPE t_tab IS TABLE OF t_rec;\n  t t_tab;")
    assert out == ["1x null"]


def test_extend_copying_an_element_copies_it(session):
    out = session.block("""
        t := t_tab();
        t.EXTEND;
        t(1).nm := 'first';
        t.EXTEND(1, 1);
        t(2).nm := 'second';
        DBMS_OUTPUT.PUT_LINE(t(1).nm || ' ' || t(2).nm);
    """, REC + "\n  TYPE t_tab IS TABLE OF t_rec;\n  t t_tab;")
    assert out == ["first second"]


def test_collection_assignment_copies(session):
    out = session.block("""
        a(1) := 'x';
        b := a;
        b(1) := 'y';
        DBMS_OUTPUT.PUT_LINE(a(1) || ' ' || b(1));
    """, "TYPE t_tab IS TABLE OF VARCHAR2(20) INDEX BY PLS_INTEGER;\n"
         "  a t_tab;\n  b t_tab;")
    assert out == ["x y"]


# ---------------------------------------------------------------------------
# Nested tables
# ---------------------------------------------------------------------------

NESTED = "TYPE t_nt IS TABLE OF NUMBER;\n  t t_nt;"


def test_nested_table_is_null_until_constructed(session):
    with pytest.raises(PlsqlError) as info:
        session.block("t(1) := 1;", NESTED)
    assert info.value.code == -6531           # COLLECTION_IS_NULL


def test_nested_table_constructor_with_values(session):
    out = session.block("""
        t := t_nt(10, 20, 30);
        DBMS_OUTPUT.PUT_LINE(t.COUNT || ' ' || t(2));
    """, NESTED)
    assert out == ["3 20"]


def test_extend_then_assign(session):
    out = session.block("""
        t := t_nt();
        t.EXTEND(2);
        t(1) := 5; t(2) := 6;
        DBMS_OUTPUT.PUT_LINE(t.COUNT || ' ' || (t(1) + t(2)));
    """, NESTED)
    assert out == ["2 11"]


def test_subscript_beyond_count(session):
    with pytest.raises(PlsqlError) as info:
        session.block("t := t_nt(1); DBMS_OUTPUT.PUT_LINE(t(5));", NESTED)
    assert info.value.code == -6533


def test_subscript_below_one(session):
    with pytest.raises(PlsqlError) as info:
        session.block("t := t_nt(1); DBMS_OUTPUT.PUT_LINE(t(0));", NESTED)
    assert info.value.code == -6532


def test_trim(session):
    out = session.block("""
        t := t_nt(1, 2, 3);
        t.TRIM;
        DBMS_OUTPUT.PUT_LINE(t.COUNT);
    """, NESTED)
    assert out == ["2"]


# ---------------------------------------------------------------------------
# VARRAYs
# ---------------------------------------------------------------------------

VARR = "TYPE t_va IS VARRAY(3) OF NUMBER;\n  v t_va;"


def test_varray_limit(session):
    out = session.block("""
        v := t_va(1, 2);
        DBMS_OUTPUT.PUT_LINE(v.COUNT || '/' || v.LIMIT);
    """, VARR)
    assert out == ["2/3"]


def test_varray_extend_past_limit(session):
    with pytest.raises(PlsqlError) as info:
        session.block("v := t_va(1,2,3); v.EXTEND;", VARR)
    assert info.value.code == -6532


def test_varray_element_delete_is_rejected(session):
    with pytest.raises(PlsqlError):
        session.block("v := t_va(1,2,3); v.DELETE(2);", VARR)
