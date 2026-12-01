import os
from fontTools.ttLib.ttFont import TTFont
from fontTools.ttLib.sfnt import readTTCHeader, writeTTCHeader
from fontTools.ttLib import TTLibError
from io import BytesIO
import struct
import threading
import logging

log = logging.getLogger(__name__)


class _SharedTableDataCache(object):
    """Thread-safe cache of raw table data shared by all the fonts of a
    ``TTCollection`` opened with ``isolate_tables=True``.

    The same table data in the file is stored only once; two directory entries
    are considered the same table data when they have the same tag, file offset
    and length.  Data is read from disk lazily, on first access: after a read
    has succeeded, any further access within the same collection is served from
    memory, and concurrent first accesses from different threads result in a
    single disk read.  If a read fails, nothing is cached, so a half-read block
    can never be observed by another font.
    """

    def __init__(self):
        self._data = {}
        # One lock per table key; the locks are kept for the lifetime of the
        # cache (their number is bounded by the tables in the collection), so
        # a lock can never disappear while another thread is waiting on it.
        self._keyLocks = {}
        # Guards the two dictionaries above; only ever held briefly.
        self._dictLock = threading.RLock()
        # Serializes the physical seek/read calls on the single shared file
        # object, including reads of different tables.
        self._ioLock = threading.Lock()

    def load(self, entry, file):
        key = (entry.tag, entry.offset, entry.length)
        with self._dictLock:
            keyLock = self._keyLocks.get(key)
            if keyLock is None:
                keyLock = self._keyLocks[key] = threading.Lock()
        with keyLock:
            # A previous holder of this per-key lock may already have read
            # the data; only the lock holder can populate this key, so at most
            # one physical read per key ever happens.
            with self._dictLock:
                data = self._data.get(key)
            if data is None:
                with self._ioLock:
                    data = entry.loadData(file)
                with self._dictLock:
                    self._data[key] = data
            return data

    def close(self):
        with self._dictLock:
            self._data.clear()
            self._keyLocks.clear()


class TTCollection(object):
    """Object representing a TrueType Collection / OpenType Collection.
    The main API is self.fonts being a list of TTFont instances.

    If shareTables is True, then different fonts in the collection
    might point to the same table object if the data for the table was
    the same in the font file.  Note, however, that this might result
    in suprises and incorrect behavior if the different fonts involved
    have different GlyphOrder.  Use only if you know what you are doing.

    If isolate_tables is True, the collection is opened lazily from a
    pathname: the header and the table directories are read immediately,
    while raw table data is read from disk only on first access.  Identical
    table data (same tag, offset and length) is read only once and shared as
    bytes between the fonts, but every font keeps its own editable table
    objects and its own glyph order: tables are decompiled independently by
    each font using that font's own dependencies and glyph order, and editing
    one font never affects the other fonts.  The raw data cache is shared
    within this collection only; different collections read independently.
    Access from multiple threads (each thread working on a different font) is
    supported, and a failed read or decompilation never leaves a partially
    built object that another font could use.
    """

    def __init__(
        self, file=None, shareTables=False, *, isolate_tables=False, **kwargs
    ):
        fonts = self.fonts = []
        self._closed = False
        self._file = None
        self._tableDataCache = None
        if file is None:
            return

        assert "fontNumber" not in kwargs, kwargs

        if isolate_tables:
            if hasattr(file, "read"):
                raise ValueError(
                    "isolate_tables=True requires a file path, not a file object"
                )
            if not isinstance(file, (str, bytes, os.PathLike)):
                raise ValueError(
                    "isolate_tables=True requires a pathname of a regular file"
                )
            if kwargs.get("lazy") is not True:
                raise ValueError(
                    "isolate_tables=True requires lazy=True"
                )
            kwargs["lazy"] = True

        closeStream = False
        if not hasattr(file, "read"):
            file = open(file, "rb")
            closeStream = True

        if isolate_tables:
            self._file = file
            self._tableDataCache = _SharedTableDataCache()
            tableCache = None
        else:
            tableCache = {} if shareTables else None

        header = readTTCHeader(file)
        for i in range(header.numFonts):
            if isolate_tables:
                font = TTFont(
                    file,
                    fontNumber=i,
                    _tableCache=None,
                    _tableDataCache=self._tableDataCache,
                    _ownsFile=False,
                    **kwargs,
                )
            else:
                font = TTFont(file, fontNumber=i, _tableCache=tableCache, **kwargs)
            fonts.append(font)

        # don't close file if lazy=True, as the TTFont hold a reference to the original
        # file; the file will be closed once the TTFonts are closed in the
        # TTCollection.close(). We still want to close the file if lazy is None or
        # False, because in that case the TTFont no longer need the original file
        # and we want to avoid 'ResourceWarning: unclosed file'.
        if not isolate_tables and not kwargs.get("lazy") and closeStream:
            file.close()

    def __enter__(self):
        return self

    def __exit__(self, type, value, traceback):
        self.close()

    def close(self):
        """Close all the fonts of the collection, and the underlying file.

        For collections opened with isolate_tables=True, fonts closed
        individually through ``font.close()`` keep the collection's file open
        so the other fonts can keep reading; the file is only closed here.
        Both ``TTCollection.close()`` and ``TTFont.close()`` can be called
        repeatedly.
        """
        if self._closed:
            return
        for font in self.fonts:
            font.close()
        if self._tableDataCache is not None:
            self._tableDataCache.close()
        if self._file is not None:
            self._file.close()
            self._file = None
        self._closed = True

    def save(self, file, shareTables=True):
        """Save the font to disk. Similarly to the constructor,
        the 'file' argument can be either a pathname or a writable
        file object.

        When shareTables is True, tables are only stored once in the output
        if both their tag and their freshly compiled binary data are
        identical across the fonts involved.
        """
        for font in self.fonts:
            if getattr(font, "_closed", False):
                raise TTLibError(
                    "cannot save collection: one of its fonts has been closed"
                )

        if not hasattr(file, "write"):
            final = None
            file = open(file, "wb")
        else:
            # assume "file" is a writable file object
            # write to a temporary stream to allow saving to unseekable streams
            final = file
            file = BytesIO()

        tableCache = {} if shareTables else None

        offsets_offset = writeTTCHeader(file, len(self.fonts))
        offsets = []
        for font in self.fonts:
            offsets.append(file.tell())
            font._save(file, tableCache=tableCache)
            file.seek(0, 2)

        file.seek(offsets_offset)
        file.write(struct.pack(">%dL" % len(self.fonts), *offsets))

        if final:
            final.write(file.getvalue())
        file.close()

    def saveXML(self, fileOrPath, newlinestr="\n", writeVersion=True, **kwargs):
        from fontTools.misc import xmlWriter

        writer = xmlWriter.XMLWriter(fileOrPath, newlinestr=newlinestr)

        if writeVersion:
            from fontTools import version

            version = ".".join(version.split(".")[:2])
            writer.begintag("ttCollection", ttLibVersion=version)
        else:
            writer.begintag("ttCollection")
        writer.newline()
        writer.newline()

        for font in self.fonts:
            font._saveXML(writer, writeVersion=False, **kwargs)
            writer.newline()

        writer.endtag("ttCollection")
        writer.newline()

        writer.close()

    def __getitem__(self, item):
        return self.fonts[item]

    def __setitem__(self, item, value):
        self.fonts[item] = value

    def __delitem__(self, item):
        return self.fonts[item]

    def __len__(self):
        return len(self.fonts)

    def __iter__(self):
        return iter(self.fonts)
