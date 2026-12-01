from pathlib import Path

import pytest

from fontTools.ttLib import TTCollection, TTFont, TTLibError
from fontTools.ttLib.ttCollection import _SharedTableDataCache
from fontTools.ttLib.ttFont import getTableClass
from fontTools.ttLib import ttFont as ttFontModule
from fontTools.ttLib.sfnt import SFNTDirectoryEntry

TTX_DATA_DIR = Path(__file__).parent.parent / "ttx" / "data"
TTC_PATH = TTX_DATA_DIR / "TestTTC.ttc"


@pytest.fixture(params=[None, True, False])
def lazy(request):
    return request.param


def test_lazy_open_path(lazy):
    with TTCollection(TTC_PATH, lazy=lazy) as collection:
        assert len(collection) == 2
        assert collection[0]["maxp"].numGlyphs == 6
        assert collection[1]["maxp"].numGlyphs == 6


def test_lazy_open_file(lazy):
    with TTC_PATH.open("rb") as file:
        collection = TTCollection(file, lazy=lazy)
        assert len(collection) == 2
        assert collection[0]["maxp"].numGlyphs == 6
        assert collection[1]["maxp"].numGlyphs == 6


class TestIsolateTables:
    def test_requires_path_not_file_object(self):
        with TTC_PATH.open("rb") as file:
            with pytest.raises(ValueError, match="file path"):
                TTCollection(file, isolate_tables=True, lazy=True)

    @pytest.mark.parametrize("lazy", [None, False])
    def test_requires_lazy_true(self, lazy):
        with pytest.raises(ValueError, match="lazy=True"):
            TTCollection(TTC_PATH, isolate_tables=True, lazy=lazy)

    def test_requires_lazy_keyword_explicitly(self):
        with pytest.raises(ValueError, match="lazy=True"):
            TTCollection(TTC_PATH, isolate_tables=True)

    @pytest.mark.parametrize("shareTables", [False, True])
    def test_share_tables_accepts_either_bool(self, shareTables):
        with TTCollection(
            TTC_PATH, shareTables=shareTables, isolate_tables=True, lazy=True
        ) as collection:
            # shareTables must not cause table objects to be shared in
            # isolate_tables mode: each font keeps its own editable objects.
            assert collection._tableDataCache is not None
            assert collection.fonts[0]._tableCache is None
            assert collection.fonts[1]._tableCache is None

    def test_default_behavior_unchanged(self):
        # Without the switch everything works exactly as before, for every
        # value of lazy.
        for lazy in (None, True, False):
            with TTCollection(TTC_PATH, lazy=lazy) as collection:
                assert collection._tableDataCache is None
                assert collection._file is None
                assert collection.fonts[0].reader._ownsFile is True

    def test_header_and_directories_are_read_eagerly_data_is_lazy(self):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            assert not collection._file.closed
            # the readers of the two fonts share the one underlying file
            assert collection.fonts[0].reader.file is collection._file
            assert collection.fonts[1].reader.file is collection._file
            # no table data has been read yet
            assert collection._tableDataCache._data == {}
            for font in collection.fonts:
                for tag in font.reader.tables:
                    assert not font.isLoaded(tag)
            # the directory is available without touching the table data
            assert "maxp" in collection.fonts[0].reader.tables
        finally:
            collection.close()

    def test_shared_raw_data_distinct_editable_objects(self):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            font0, font1 = collection.fonts
            entry0 = font0.reader.tables["maxp"]
            entry1 = font1.reader.tables["maxp"]
            # the two faces point at the same table data in the file
            assert (entry0.tag, entry0.offset, entry0.length) == (
                entry1.tag,
                entry1.offset,
                entry1.length,
            )

            reads = 0
            original_read = collection._file.read

            def counting_read(size=-1):
                nonlocal reads
                reads += 1
                return original_read(size)

            collection._file.read = counting_read
            try:
                table0 = font0["maxp"]
                reads_after_first = reads
                assert reads_after_first >= 1
                # first access of the second face is served from the cache
                table1 = font1["maxp"]
                assert reads == reads_after_first
                # raw bytes are shared, editable table objects are not
                assert font0.reader["maxp"] is font1.reader["maxp"]
                assert table0 is not table1
                # repeated access within a face returns the very same object
                assert font0["maxp"] is table0
                assert font1["maxp"] is table1
            finally:
                collection._file.read = original_read
        finally:
            collection.close()

    def test_cache_key_includes_tag_offset_and_length(self):
        cache = _SharedTableDataCache()

        class FakeEntry:
            def __init__(self, tag, offset, length):
                self.tag, self.offset, self.length = tag, offset, length

            def loadData(self, file):
                file.seek(self.offset)
                return file.read(self.length)

        entry = FakeEntry("maxp", 100, 32)

        class FakeFile:
            def __init__(self):
                self.reads = 0
                self.position = 0

            def seek(self, pos):
                self.position = pos

            def read(self, n=-1):
                self.reads += 1
                return b"x" * n

        file = FakeFile()
        assert cache.load(entry, file) == cache.load(entry, file)
        assert file.reads == 1
        # a different offset, length or tag is a different piece of data
        for other in (
            FakeEntry("maxp", 101, 32),
            FakeEntry("maxp", 100, 33),
            FakeEntry("head", 100, 32),
        ):
            cache.load(other, file)
        assert file.reads == 4

    def test_glyph_orders_are_independent(self):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            font0, font1 = collection.fonts
            order = font0.getGlyphOrder()
            assert order == font1.getGlyphOrder()
            font0.setGlyphOrder(list(reversed(order)))
            assert font0.getGlyphOrder() == list(reversed(order))
            assert font1.getGlyphOrder() == order
        finally:
            collection.close()

    def test_editing_one_face_does_not_affect_the_other(self):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            font0, font1 = collection.fonts
            font0["maxp"].numGlyphs = 99
            assert font0["maxp"].numGlyphs == 99
            assert font1["maxp"].numGlyphs == 6
            font0["OS/2"].usWeightClass = 123
            assert font1["OS/2"].usWeightClass != 123
        finally:
            collection.close()

    def test_each_face_uses_its_own_dependency_tables(self):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            font0, font1 = collection.fonts
            # glyf decoding depends on loca/maxp of the face itself; even with
            # shared raw bytes the decoded objects must remain independent.
            glyf0, glyf1 = font0["glyf"], font1["glyf"]
            assert glyf0 is not glyf1
            assert font0["loca"] is not font1["loca"]
            assert font0.getGlyphOrder() == font1.getGlyphOrder()
        finally:
            collection.close()

    def test_collections_read_independently(self):
        collection1 = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        collection2 = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            data1 = collection1.fonts[0].reader["maxp"]
            data2 = collection2.fonts[0].reader["maxp"]
            assert data1 == data2
            assert data1 is not data2
        finally:
            collection1.close()
            collection2.close()

    def test_concurrent_first_access_reads_only_once(self):
        import threading

        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            font0, font1 = collection.fonts
            assert not font0.isLoaded("hhea")
            assert not font1.isLoaded("hhea")

            reads = 0
            original_read = collection._file.read

            def counting_read(size=-1):
                nonlocal reads
                reads += 1
                return original_read(size)

            collection._file.read = counting_read
            results = {}
            barrier = threading.Barrier(2)

            def worker(font, key):
                barrier.wait()
                results[key] = font["hhea"]

            threads = [
                threading.Thread(target=worker, args=(font0, 0)),
                threading.Thread(target=worker, args=(font1, 1)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            collection._file.read = original_read

            assert reads == 1
            assert results[0] is not results[1]
            assert font0.reader["hhea"] is font1.reader["hhea"]
        finally:
            collection.close()

    def test_failed_read_leaves_no_half_product(self):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            font0, font1 = collection.fonts
            entry = font0.reader.tables["name"]
            original_load_data = SFNTDirectoryEntry.loadData
            failures = {"n": 0}

            def failing_load_data(self, file):
                if (self.tag, self.offset, self.length) == (
                    entry.tag,
                    entry.offset,
                    entry.length,
                ):
                    failures["n"] += 1
                    raise OSError("simulated read failure")
                return original_load_data(self, file)

            SFNTDirectoryEntry.loadData = failing_load_data
            try:
                with pytest.raises(OSError, match="simulated read failure"):
                    font0["name"]
                # nothing half-built is left behind or cached
                assert not font0.isLoaded("name")
                assert all(key[0] != "name" for key in collection._tableDataCache._data)
                # the other face is not poisoned: it retries and then succeeds
                with pytest.raises(OSError):
                    font1["name"]
            finally:
                SFNTDirectoryEntry.loadData = original_load_data
            assert failures["n"] == 2
            assert font0["name"] is not font1["name"]
        finally:
            collection.close()

    def test_failed_decompile_leaves_no_half_product(self):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            font0, font1 = collection.fonts
            original_get_table_class = ttFontModule.getTableClass

            class ExplodingTable(getTableClass("hhea")):
                def decompile(self, data, ttFont):
                    raise ValueError("simulated decompile failure")

            def exploding_get_table_class(tag):
                if tag == "hhea":
                    return ExplodingTable
                return original_get_table_class(tag)

            ttFontModule.getTableClass = exploding_get_table_class
            try:
                with pytest.raises(ValueError, match="simulated decompile failure"):
                    font0["hhea"]
                assert not font0.isLoaded("hhea")
                # the other face does not inherit the half-built object
                with pytest.raises(ValueError):
                    font1["hhea"]
            finally:
                ttFontModule.getTableClass = original_get_table_class
            assert font0["hhea"] is not font1["hhea"]
        finally:
            collection.close()

    def test_face_close_blocks_all_access_but_keeps_collection_readable(self):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            closed_font, other_font = collection.fonts
            loaded = closed_font["maxp"]
            assert loaded is not None
            underlying_file = collection._file

            closed_font.close()
            closed_font.close()  # repeatable

            # any access on the closed face fails, loaded tables included
            with pytest.raises(TTLibError):
                closed_font["maxp"]
            with pytest.raises(TTLibError):
                closed_font["head"]
            # the shared file stays open for the other faces
            assert not underlying_file.closed
            # reads in progress elsewhere finish, and first-time reads work
            assert not other_font.isLoaded("name")
            assert other_font["name"] is not None
            assert other_font["maxp"].numGlyphs == 6
        finally:
            collection.close()

    def test_collection_close_closes_file_and_is_repeatable(self):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        underlying_file = collection._file
        collection.fonts[0]["maxp"]
        collection.close()
        collection.close()
        assert underlying_file.closed
        for font in collection.fonts:
            with pytest.raises(TTLibError):
                font["maxp"]

    def test_save_after_face_close_fails_without_creating_output(self, tmp_path):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            collection.fonts[0].close()
            output = tmp_path / "should_not_exist.ttc"
            with pytest.raises(TTLibError):
                collection.save(output)
            assert not output.exists()
        finally:
            collection.close()

    def test_single_face_save_roundtrip(self, tmp_path):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            font = collection.fonts[0]
            order = font.getGlyphOrder()
            output = tmp_path / "face0.ttf"
            font.save(output)
            reopened = TTFont(output)
            assert reopened.getGlyphOrder() == order
            assert reopened["maxp"].numGlyphs == 6
            reopened.close()
        finally:
            collection.close()

    def test_collection_save_shares_only_identical_compiled_tables(self, tmp_path):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            font0, font1 = collection.fonts
            order0, order1 = font0.getGlyphOrder(), font1.getGlyphOrder()
            output = tmp_path / "out.ttc"
            collection.save(output, shareTables=True)

            reopened = TTCollection(output, lazy=True)
            assert len(reopened) == 2
            assert reopened.fonts[0].getGlyphOrder() == order0
            assert reopened.fonts[1].getGlyphOrder() == order1
            entries = [font.reader.tables for font in reopened.fonts]
            shared = [
                tag
                for tag in entries[0]
                if entries[0][tag].offset == entries[1][tag].offset
            ]
            # the two untouched faces share all of their table storage
            assert len(shared) == len(entries[0])
            assert reopened.fonts[0]["maxp"] is not reopened.fonts[1]["maxp"]
            reopened.close()

            # after an edit on one face, that table is stored twice.
            # we edit OS/2.usWeightClass, which (unlike maxp.numGlyphs, which
            # is always recalculated from the glyph order on compile) is
            # compiled back verbatim.
            font0["OS/2"].usWeightClass = 200
            font1["OS/2"].usWeightClass = 400
            edited_output = tmp_path / "out_edited.ttc"
            collection.save(edited_output, shareTables=True)
            edited = TTCollection(edited_output, lazy=True)
            e0 = edited.fonts[0].reader.tables["OS/2"]
            e1 = edited.fonts[1].reader.tables["OS/2"]
            assert e0.offset != e1.offset
            assert edited.fonts[0]["OS/2"].usWeightClass == 200
            assert edited.fonts[1]["OS/2"].usWeightClass == 400
            edited.close()
        finally:
            collection.close()

    def test_collection_save_without_sharing_duplicates_storage(self, tmp_path):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            output = tmp_path / "out.ttc"
            collection.save(output, shareTables=False)
            reopened = TTCollection(output, lazy=True)
            entries = [font.reader.tables for font in reopened.fonts]
            for tag in entries[0]:
                assert entries[0][tag].offset != entries[1][tag].offset
            reopened.close()
        finally:
            collection.close()

    def test_reopened_collection_preserves_each_face(self, tmp_path):
        collection = TTCollection(TTC_PATH, isolate_tables=True, lazy=True)
        try:
            font0, font1 = collection.fonts
            font0["OS/2"].usWeightClass = 200
            font1["OS/2"].usWeightClass = 400
            output = tmp_path / "edited.ttc"
            collection.save(output)
        finally:
            collection.close()

        reopened = TTCollection(output, isolate_tables=True, lazy=True)
        try:
            assert reopened.fonts[0]["OS/2"].usWeightClass == 200
            assert reopened.fonts[1]["OS/2"].usWeightClass == 400
            assert reopened.fonts[0].getGlyphOrder() == reopened.fonts[1].getGlyphOrder()
            assert reopened.fonts[0]["OS/2"] is not reopened.fonts[1]["OS/2"]
        finally:
            reopened.close()
