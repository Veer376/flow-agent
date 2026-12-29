"""Track-based classification of ISO base media, independent of the filename."""

import io
import struct

import pytest

from flow_server.media_types import ensure_correct_extension, sniff_media_type


def box(kind, payload=b"", *, extended=False):
    if extended:
        return struct.pack(">I4sQ", 1, kind, len(payload) + 16) + payload
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


FTYP = box(b"ftyp", b"isom\x00\x00\x02\x00isomiso6iso2mp41")


def track(kind):
    handler = box(b"hdlr", bytes(8) + kind + bytes(12))
    return box(b"trak", box(b"mdia", box(b"mdhd", bytes(24)) + handler + box(b"minf")))


@pytest.mark.parametrize("tracks,expected", [
    ((b"soun",), "audio/mp4"),
    ((b"vide",), "video/mp4"),
    ((b"soun", b"vide"), "video/mp4"),
    ((b"vide", b"soun"), "video/mp4"),
])
def test_generic_mp4_brand_uses_track_handlers(tracks, expected):
    data = FTYP + box(b"moov", b"".join(map(track, tracks))) + box(b"mdat", b"sounvide")
    for source in (data, memoryview(data), bytearray(data), io.BytesIO(data)):
        assert sniff_media_type(source, declared_mime="text/plain", filename="wrong.png") == expected


def test_late_movie_header_skips_payload_and_keeps_stream_offset(tmp_path):
    class CountingStream(io.BytesIO):
        total_read = 0

        def read(self, length=-1):
            assert 0 <= length <= 65536
            self.total_read += length
            return super().read(length)

    data = FTYP + box(b"mdat", bytes(256_000)) + box(b"moov", track(b"soun"), extended=True)
    stream = CountingStream(b"prefix" + data)
    stream.seek(6)
    assert sniff_media_type(stream) == "audio/mp4"
    assert stream.tell() == 6
    assert stream.total_read < 66_000
    path = tmp_path / "track.mp4"
    path.write_bytes(data)
    assert ensure_correct_extension(path) == str(path.with_suffix(".m4a"))


def test_false_handlers_outside_track_and_malformed_sizes_are_ignored():
    sound = track(b"soun")
    for payload in (
        box(b"mdat", box(b"moov", sound)),
        box(b"moov", box(b"udta", sound)),
        box(b"moov", sound + b"bad"),
        box(b"moov", sound)[:-1],
        struct.pack(">I4s", 4, b"moov") + sound,
        struct.pack(">I4sQ", 1, b"moov", 2**64 - 1) + sound,
        box(b"free") * 2000 + box(b"moov", sound),
    ):
        assert sniff_media_type(FTYP + payload, filename="song.m4a") == "video/mp4"
