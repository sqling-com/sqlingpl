"""Bind names may contain $ and #, as identifiers do.

Oracle Designer generates :CG$CTRL.CGU$SYSDATE; the tokenizer stopped at
the $ (PLS-00103) and so did SQL's bind pattern.
"""
from sqlingpl.lexer import tokenize


def test_lexer_reads_the_whole_bind_name():
    toks = [t for t in tokenize(":CG$CTRL.CGU$SYSDATE := 1;") if t.kind != "EOF"]
    assert toks[0].kind == "BIND" and toks[0].value == "CG$CTRL"
    assert toks[2].value.upper() == "CGU$SYSDATE"


def test_a_hash_too():
    toks = [t for t in tokenize(":BLK#1.X") if t.kind != "EOF"]
    assert toks[0].kind == "BIND" and toks[0].value == "BLK#1"
