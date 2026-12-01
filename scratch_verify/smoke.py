import os
import sys
import threading
import tempfile

sys.path.insert(0, "/workspace/Lib")

from fontTools.ttLib import TTCollection, TTFont, TTLibError

TTC = "/workspace/Tests/ttx/data/TestTTC.ttc"
WORK = tempfile.mkdtemp(prefix="ttc_smoke_")
print("workdir:", WORK)


def must_raise(exc, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc:
        return
    except Exception as e:  # pragma: no cover
        raise AssertionError(
            "expected %s, got %s: %s" % (exc.__name__, type(e).__name__, e)
        )
    raise AssertionError("expected %s, nothing raised" % exc.__name__)


# 1. argument validation
must_raise(ValueError, TTCollection, TTC, isolate_tables=True, lazy=False)
must_raise(ValueError, TTCollection, TTC, isolate_tables=True, lazy=None)
must_raise(ValueError, TTCollection, TTC, isolate_tables=True)
with open(TTC, "rb") as f:
    must_raise(ValueError, TTCollection, f, isolate_tables=True, lazy=True)
# shareTables accepts either boolean with the switch
for st in (False, True):
    c = TTCollection(TTC, shareTables=st, isolate_tables=True, lazy=True)
    c.close()
print("1. argument validation OK")

# 2. default behavior unchanged (all lazy modes)
for lazy in (None, True, False):
    c = TTCollection(TTC, lazy=lazy)
    assert len(c) == 2
    assert c[0]["maxp"].numGlyphs == 6
    assert c[1]["maxp"].numGlyphs == 6
    c.close()
    c.close()  # repeatable
print("2. default path OK")

# 3. lazy header-only open + shared bytes, distinct objects
c = TTCollection(TTC, isolate_tables=True, lazy=True)
f0, f1 = c.fonts
r0, r1 = f0.reader, f1.reader
assert r0 is not r1
assert r0.file is r1.file is c._file
cache = c._tableDataCache

# count physical reads by wrapping the file's read
reads = {"n": 0}
orig_read = c._file.read
def counting_read(n=-1):
    reads["n"] += 1
    return orig_read(n)
c._file.read = counting_read

tag = "maxp"
e0, e1 = r0.tables[tag], r1.tables[tag]
assert (e0.tag, e0.offset, e0.length) == (e1.tag, e1.offset, e1.length)
t0 = f0[tag]
n_after_first = reads["n"]
assert n_after_first >= 1
t1 = f1[tag]
# second font's first access served from cache: no further physical reads
assert reads["n"] == n_after_first, (reads["n"], n_after_first)
# raw bytes identical (shared)
d0 = r0[tag]
assert reads["n"] == n_after_first
assert d0 is r1[tag]
# editable objects distinct
assert t0 is not t1
assert f0[tag] is t0 and f1[tag] is t1
print("3. shared raw data, distinct table objects OK; physical reads:", reads["n"])

# 4. each face decodes with own glyph order
go0 = f0.getGlyphOrder()
go1 = f1.getGlyphOrder()
assert go0 == go1  # same source data here
new_order = list(reversed(go0))
f0.setGlyphOrder(new_order)
assert f0.getGlyphOrder() == new_order
assert f1.getGlyphOrder() == go1
# glyph-name based decoding stays per face: glyf glyph objects differ
g0 = f0["glyf"]
g1 = f1["glyf"]
assert g0 is not g1
print("4. independent glyph orders OK")

# 5. editing one face's table doesn't touch the other
assert t0.numGlyphs == t1.numGlyphs == 6
t0.numGlyphs = 99
assert f0[tag].numGlyphs == 99
assert f1[tag].numGlyphs == 6
f0.setGlyphOrder(go0)
print("5. edits isolated OK")

# 6. different collections read independently; distinct bytes objects
c2 = TTCollection(TTC, isolate_tables=True, lazy=True)
d_other = c2.fonts[0].reader[tag]
assert d_other == d0 and d_other is not d0
print("6. collections independent OK")

# 7. concurrent first access from two threads -> single physical read
reads["n"] = 0
# evict cache entries to force re-read; pick a table not touched so far
con_tag = "hhea"
assert not f0.isLoaded(con_tag) and not f1.isLoaded(con_tag)
cache._data.clear()
results = {}
barrier = threading.Barrier(2)
def worker(font, tag, key):
    barrier.wait()
    results[key] = font[tag]
th = [
    threading.Thread(target=worker, args=(f0, con_tag, "a")),
    threading.Thread(target=worker, args=(f1, con_tag, "b")),
]
for t in th:
    t.start()
for t in th:
    t.join()
assert results["a"] is not results["b"]
assert reads["n"] == 1, reads
assert r0[con_tag] is r1[con_tag]
print("7. concurrent first read does one physical read OK")

# 8. failed read leaves no half product usable by another face
class FailError(Exception):
    pass

fail_tag = "name"
cache._data.clear()
orig_load = type(r0.tables[fail_tag]).loadData
def fail_load(self, file):
    if (self.tag, self.offset, self.length) == (
        r0.tables[fail_tag].tag,
        r0.tables[fail_tag].offset,
        r0.tables[fail_tag].length,
    ):
        raise FailError("boom")
    return orig_load(self, file)
type(r0.tables[fail_tag]).loadData = fail_load
try:
    must_raise(FailError, f0.__getitem__, fail_tag)
    assert fail_tag not in f0.tables  # half-built table removed
    must_raise(FailError, f1.__getitem__, fail_tag)  # retried, not poisoned
finally:
    type(r0.tables[fail_tag]).loadData = orig_load
# now it works
assert f0[fail_tag] is not f1[fail_tag]
print("8. failed read/decompile isolation OK")

# 9. per-face close semantics
c2_file = c2._file
c2.fonts[0].close()
c2.fonts[0].close()  # repeatable
must_raise(TTLibError, c2.fonts[0].__getitem__, "maxp")
must_raise(TTLibError, c2.fonts[0].__getitem__, "head")  # loaded one too
# other face keeps reading, including first-time tables
assert "name" not in c2.fonts[1].tables
_ = c2.fonts[1]["name"]
assert c2.fonts[1].reader.file is c2_file
assert not c2_file.closed
# saving with a closed face fails and does not create the output
out = os.path.join(WORK, "should_not_exist.ttc")
must_raise(TTLibError, c2.save, out)
assert not os.path.exists(out)
c2.close()
c2.close()  # repeatable
assert c2_file.closed
must_raise(TTLibError, c2.fonts[1].__getitem__, "maxp")
print("9. close semantics OK")

# 10. single-face save and collection save roundtrip
single_out = os.path.join(WORK, "face0.ttf")
f0.save(single_out)
rt = TTFont(single_out)
assert rt["maxp"].numGlyphs == 6
assert rt.getGlyphOrder() == go0
rt.close()

ttc_out = os.path.join(WORK, "out.ttc")
c.save(ttc_out, shareTables=True)
rc = TTCollection(ttc_out, lazy=True)
assert len(rc) == 2
for i, face in enumerate(rc.fonts):
    assert face.getGlyphOrder() == c.fonts[i].getGlyphOrder()
    assert face["maxp"].numGlyphs == 6
    assert face["name"] is not None
# in output, tables with identical compiled bytes share storage; the tables
# touched by the earlier edits (maxp, and glyf/loca/head via the glyph order
# reversal and later loads) are duplicated, untouched tables are shared
entries = [face.reader.tables for face in rc.fonts]
shared = [t for t in entries[0] if entries[0][t].offset == entries[1][t].offset]
assert "maxp" not in shared
assert "post" in shared and "name" in shared and len(shared) >= 5
# and distinct edits produce distinct storage
rc.close()
f0["OS/2"].usWeightClass = 123
ttc_out2 = os.path.join(WORK, "out2.ttc")
c.save(ttc_out2, shareTables=True)
rc2 = TTCollection(ttc_out2, lazy=True)
e = [f.reader.tables["OS/2"] for f in rc2.fonts]
assert e[0].offset != e[1].offset
rc2.close()
print("10. save roundtrip + output sharing OK")

c.close()
print("ALL SMOKE TESTS PASSED")
