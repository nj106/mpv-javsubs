"""稀疏降顺位（2026-12-06）：汉字量 < 最高者 60% 的字幕降到非稀疏之后。"""
import importlib.util
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "cli"))
spec = importlib.util.spec_from_file_location(
    "javsubs_cli", os.path.join(os.path.dirname(__file__), "..", "cli", "javsubs_cli.py"))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def _v(name, han):
    return ({"name": name}, b"x" * (han + 100), "utf-8", han // 10, "汉" * han)


def test_sparse_av_demoted_below_dense_other():
    chosen = [_v("av-zh", 2581), _v("xunlei", 10521)]
    out = mod.demote_sparse(chosen)
    assert [v[0]["name"] for v in out] == ["xunlei", "av-zh"]


def test_comparable_density_keeps_order():
    chosen = [_v("av-zh", 4802), _v("xunlei", 5055)]
    out = mod.demote_sparse(chosen)
    assert [v[0]["name"] for v in out] == ["av-zh", "xunlei"]


def test_group_internal_order_preserved():
    chosen = [_v("av-zh", 2000), _v("av-tr", 9000), _v("other", 8000), _v("other2", 1000)]
    out = mod.demote_sparse(chosen)
    assert [v[0]["name"] for v in out] == ["av-tr", "other", "av-zh", "other2"]


def test_single_and_empty_unchanged():
    assert mod.demote_sparse([]) == []
    one = [_v("only", 100)]
    assert mod.demote_sparse(one) == one


def test_all_zero_han_unchanged():
    chosen = [_v("a", 0), _v("b", 0)]
    assert mod.demote_sparse(chosen) == chosen
