"""ByteReader bounds checks and decode_text."""

from __future__ import annotations

import codecs

import pytest

from work_list.core.errors import ParseError
from work_list.core.reader import MAX_INPUT_BYTES, ByteReader, decode_text


class TestByteReader:
    def test_sequential_reads(self):
        reader = ByteReader(b"\x01\x02\x03\x04\x05\x06\x07\x08\x09")
        assert reader.size == 9 and reader.offset == 0 and reader.remaining == 9
        assert reader.read_u8() == 1
        assert reader.peek(2) == b"\x02\x03" and reader.offset == 1
        assert reader.read(2) == b"\x02\x03"
        assert reader.read_uint(2) == 0x0504
        assert reader.read_uint(2, "big") == 0x0607
        reader.skip(1)
        assert reader.read_rest() == b"\x09"
        assert reader.at_end() and reader.remaining == 0
        assert reader.read(0) == b""
        assert repr(reader) == "<ByteReader offset=9 size=9>"

    def test_accepts_bytearray_and_memoryview(self):
        assert ByteReader(bytearray(b"ab")).read(2) == b"ab"
        assert ByteReader(memoryview(b"cd")).read(2) == b"cd"

    @pytest.mark.parametrize("value", ["text", 5, None, [1, 2]])
    def test_rejects_non_bytes(self, value):
        with pytest.raises(TypeError):
            ByteReader(value)

    def test_reads_past_the_end_raise_parse_error(self):
        reader = ByteReader(b"abc")
        reader.skip(2)
        for operation in (lambda: reader.read(2), lambda: reader.peek(2), lambda: reader.skip(2), lambda: reader.read_uint(4)):
            with pytest.raises(ParseError, match="unexpected end of input at offset 2"):
                operation()
        assert reader.offset == 2  # a failed read consumes nothing
        assert reader.read_u8() == ord("c")
        with pytest.raises(ParseError):
            reader.read_u8()

    @pytest.mark.parametrize("count", [-1, 1.5, "2", None, True])
    def test_invalid_counts(self, count):
        with pytest.raises(ParseError, match="invalid byte count"):
            ByteReader(b"abc").read(count)

    @pytest.mark.parametrize("size", [0, 9, -1, True, "4"])
    def test_invalid_integer_sizes(self, size):
        with pytest.raises(ParseError, match="unsupported integer size"):
            ByteReader(b"\x00" * 16).read_uint(size)

    def test_invalid_byte_order(self):
        with pytest.raises(ParseError, match="byte order"):
            ByteReader(b"\x00\x00").read_uint(2, "middle")

    def test_seek(self):
        reader = ByteReader(b"abcdef")
        reader.seek(4)
        assert reader.read(2) == b"ef"
        reader.seek(6)
        assert reader.at_end()
        with pytest.raises(ParseError, match="beyond the end"):
            reader.seek(7)
        with pytest.raises(ParseError):
            reader.seek(-1)

    def test_prefixes(self):
        reader = ByteReader(b"PK\x03\x04rest")
        assert reader.startswith(b"PK") and not reader.startswith(b"ZIP")
        assert not reader.consume(b"")
        assert not reader.consume(b"XX") and reader.offset == 0
        assert reader.consume(b"PK\x03\x04") and reader.read_rest() == b"rest"
        assert not reader.startswith(b"r")

    def test_max_size(self):
        assert ByteReader(b"abc", max_size=3).size == 3
        with pytest.raises(ParseError, match="4 bytes long; the limit is 3 bytes"):
            ByteReader(b"abcd", max_size=3)
        with pytest.raises(ParseError):
            ByteReader(b"", max_size=-1)


class TestDecodeText:
    def test_plain_utf8(self):
        assert decode_text("h\xe9llo".encode("utf-8")) == "h\xe9llo"
        assert decode_text(bytearray(b"abc")) == "abc"
        assert decode_text(memoryview(b"abc")) == "abc"
        assert decode_text(b"") == ""

    @pytest.mark.parametrize(
        ("encoding", "bom"),
        [
            ("utf-8", codecs.BOM_UTF8),
            ("utf-16-le", codecs.BOM_UTF16_LE),
            ("utf-16-be", codecs.BOM_UTF16_BE),
            ("utf-32-le", codecs.BOM_UTF32_LE),
            ("utf-32-be", codecs.BOM_UTF32_BE),
        ],
    )
    def test_byte_order_marks(self, encoding, bom):
        text = 'id,title\r\nx,"\u4e2d \U0001f4dd"'
        assert decode_text(bom + text.encode(encoding)) == text

    def test_python_codecs_agree_on_bom_detection(self):
        # Authoritative cross-check: the utf-16/utf-32/utf-8-sig codecs strip the same marks.
        text = "\xe9\u20ac\U0001f600"
        for codec in ("utf-16", "utf-32", "utf-8-sig"):
            encoded = text.encode(codec)  # these codecs write a BOM
            assert decode_text(encoded) == encoded.decode(codec) == text

    def test_str_input(self):
        assert decode_text("\ufeffabc") == "abc"
        assert decode_text("abc") == "abc"

    @pytest.mark.parametrize(
        ("data", "message"),
        [
            (b"\xff\xfeA", r"not valid UTF-16 \(byte offset 2\)"),
            (b"\xc3\x28", r"not valid UTF-8 \(byte offset 0\)"),
            (b"ok\xed\xa0\x80", r"not valid UTF-8 \(byte offset 2\)"),  # encoded surrogate
            (codecs.BOM_UTF32_LE + b"\x00\xd8\x00\x00", "not valid UTF-32"),
            (codecs.BOM_UTF32_BE + b"\x00\x11\x00\x00", "not valid UTF-32"),  # > U+10FFFF
            (codecs.BOM_UTF16_LE + b"\x00\xd8", "not valid UTF-16"),  # lone surrogate
            (codecs.BOM_UTF8 + b"\x80", r"byte offset 3"),
        ],
    )
    def test_invalid_encodings(self, data, message):
        with pytest.raises(ParseError, match=message):
            decode_text(data)

    def test_size_limit(self):
        assert decode_text(b"abcd", max_bytes=4) == "abcd"
        with pytest.raises(ParseError, match="5 bytes long; the limit is 4"):
            decode_text(b"abcde", max_bytes=4)
        with pytest.raises(ParseError, match="5 characters long; the limit is 4"):
            decode_text("abcde", max_bytes=4)
        assert MAX_INPUT_BYTES == 64 * 1024 * 1024

    @pytest.mark.parametrize("value", [None, 5, 1.0, ["a"], {"a": 1}])
    def test_unsupported_types(self, value):
        with pytest.raises(ParseError, match="must be text or bytes"):
            decode_text(value, what="thing")

    def test_invalid_limit(self):
        with pytest.raises(ParseError):
            decode_text(b"", max_bytes=-1)
