"""Tests for the picture pipeline's core rules, on synthetic data.

    .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import hashlib
import io
import random
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import polars as pl
from PIL import Image

from cts1_gallery import build, capture, picam, resync
from cts1_gallery import reassemble as R
from cts1_gallery.reassemble import Chunks, Evidence, _assemble, _assemble_picam, _picam_groups


def picam_file(jpeg: bytes, *, truncate_lines: int | None = None, skip: tuple[int, int] | None = None) -> bytes:
    """A PiCAM file holding `jpeg`, as the camera writes it. `skip` = (n, m):
    after line n-1 the file jumps to line m, as a capture cut short can."""
    lines = [jpeg[i : i + 28].ljust(28, b"\0") for i in range(0, len(jpeg), 28)]
    total = len(lines)
    out = [picam.HEADER]
    numbers = list(range(total))
    if skip:
        numbers = numbers[: skip[0]] + numbers[skip[1] :]
    if truncate_lines is not None:
        numbers = numbers[:truncate_lines]
    for n in numbers:
        out.append(f"@{n:04X}{total:04X}{lines[n].hex().upper()}\r\n".encode())
    if truncate_lines is None and skip is None:
        out.append(f"@FACE{total:04X}{'00' * 28}\r\n".encode())
    return b"".join(out)


def packets(data: bytes, size: int = 195) -> list[tuple[int, bytes]]:
    return [(o, data[o : o + size]) for o in range(0, len(data), size)]


def fake_jpeg(n_bytes: int, seed: int) -> bytes:
    rng = random.Random(seed)
    return b"\xff\xd8\xff\xdb" + bytes(rng.randrange(256) for _ in range(n_bytes - 4))


class DarkFrames(unittest.TestCase):
    @staticmethod
    def frame(spots=(), base=0, missing_rows=0):
        a = np.full((480, 640, 3), base, np.uint8)
        a[:missing_rows] = build._GRAY  # parts that never arrived
        for y, x in spots:
            a[y : y + 4, x : x + 4] = 230
        return Image.fromarray(a)

    def test_black_noise_and_a_lone_sun_are_dark(self):
        self.assertTrue(build._is_dark(self.frame()))
        self.assertTrue(build._is_dark(self.frame(base=14)))
        self.assertTrue(build._is_dark(self.frame([(400, 200)])))
        self.assertTrue(build._is_dark(self.frame([(400, 200)], missing_rows=300)))

    def test_city_lights_and_daylight_are_not(self):
        self.assertFalse(build._is_dark(self.frame([(100, 100), (300, 420)])))
        self.assertFalse(build._is_dark(self.frame(base=120)))
        self.assertFalse(build._is_dark(self.frame(missing_rows=470)))  # too little arrived to tell


class PicamFormat(unittest.TestCase):
    def test_sizes_round_trip(self):
        f = picam_file(fake_jpeg(28 * 50, 1))
        self.assertEqual(picam.line_total_for_size(len(f)), 50)
        self.assertEqual(picam.file_size_for(50), len(f))
        self.assertIsNone(picam.line_total_for_size(len(f) - 3))

    def test_chunk_fits_only_its_own_file(self):
        a = picam_file(fake_jpeg(28 * 50, 1))
        b = picam_file(fake_jpeg(28 * 60, 2))
        for offset, data in packets(a):
            self.assertTrue(picam.chunk_fits(offset, data, 50))
            self.assertFalse(picam.chunk_fits(offset, data, 60))
        self.assertFalse(picam.chunk_fits(67, a[0:195], 50))  # right bytes, wrong offset

    def test_decode_complete_and_partial(self):
        jpeg = fake_jpeg(28 * 40, 3)
        f = picam_file(jpeg)
        d = picam.decode(f, 40)
        self.assertTrue(d.complete)
        self.assertEqual(bytes(d.jpeg), jpeg)
        present = bytearray([1]) * len(f)
        start = len(picam.HEADER) + 10 * picam.LINE_LEN + 20  # inside line 10's hex
        present[start] = 0
        d = picam.decode(f, 40, present)
        self.assertNotIn(10, d.lines)
        self.assertEqual(d.first_missing(), 10)

    def test_truncated_on_board(self):
        f = picam_file(fake_jpeg(28 * 40, 4), truncate_lines=15)
        d = picam.decode(f, 40)
        self.assertTrue(d.truncated_on_board)
        self.assertEqual(d.stored_lines, 15)
        self.assertEqual(len(d.lines), 15)

    def test_header_repair_and_cut_at_gap(self):
        header = b"\xff\xd8" + bytes(range(60)) + b"\xff\xda\x00\x02"  # 66-byte "JPEG header"
        body = fake_jpeg(28 * 30, 5)[4:]
        jpeg = (header + body)[: 28 * 30]
        f = picam_file(jpeg)
        present = bytearray([1]) * len(f)
        line1 = len(picam.HEADER) + 1 * picam.LINE_LEN  # line 1 is inside the header
        line20 = len(picam.HEADER) + 20 * picam.LINE_LEN
        present[line1 + 30] = 0
        present[line20 + 30] = 0
        d = picam.decode(f, 30, present)
        shown, repaired = picam.displayable(d, header)
        self.assertTrue(repaired)
        self.assertEqual(shown, jpeg[: 20 * 28])  # header restored, cut at line 20
        wrong = bytes(len(header))  # a header that disagrees with what arrived
        self.assertEqual(picam.displayable(d, wrong), (None, False))


class Reassembly(unittest.TestCase):
    def test_picam_from_shuffled_packets_of_two_files(self):
        t0 = datetime(2026, 9, 1, tzinfo=UTC)
        a = picam_file(fake_jpeg(28 * 50, 6))
        b = picam_file(fake_jpeg(28 * 70, 7))
        pk = [(o, d, 0) for o, d in packets(a)] * 2 + [(o, d, 1) for o, d in packets(b)]
        random.Random(8).shuffle(pk)
        chunks = Chunks(
            [t0 + timedelta(seconds=i) for i in range(len(pk))],
            [o for o, _, _ in pk],
            [d for _, d, _ in pk],
        )
        groups = _picam_groups(chunks)
        self.assertEqual(sorted(groups), [50, 70])
        out = _assemble(Evidence("camera/a.img"), "picam", len(a), sorted(groups[50]), chunks)
        self.assertTrue(out.have.all())
        self.assertEqual(out.data, a)

    def test_majority_vote_beats_a_stray_copy(self):
        t0 = datetime(2026, 9, 1, tzinfo=UTC)
        good = bytes(range(100))
        bad = bytes(100)
        chunks = Chunks([t0, t0 + timedelta(seconds=1), t0 + timedelta(seconds=2)], [0, 0, 0], [good, bad, good])
        out = _assemble(Evidence("ADCS/x.bmp"), "adcs", 100, [0, 1, 2], chunks)
        self.assertEqual(out.data, good)
        self.assertEqual(out.conflicts, 99)  # byte 0 agrees by chance

    def test_a_short_last_packet_without_a_line_header_is_kept(self):
        # 40 lines: the file is 2758 bytes, so its last packet holds 28 bytes
        # from inside the trailer line, with no "@SSSSTTTT" header to place it.
        t0 = datetime(2026, 9, 1, tzinfo=UTC)
        a = picam_file(fake_jpeg(28 * 40, 9))
        self.assertLess(len(a) % 195, picam.LINE_LEN)
        pk = packets(a) * 2
        random.Random(10).shuffle(pk)
        chunks = Chunks([t0 + timedelta(seconds=i) for i in range(len(pk))], [o for o, _ in pk], [d for _, d in pk])
        e = Evidence("camera/a.img", size=len(a), starts=[t0])
        groups = _picam_groups(chunks)
        claimed = {i for g in groups.values() for i in g}
        out = _assemble_picam({e.path: e}, groups, chunks, [(t0, e.path)], claimed)
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].have.all())
        self.assertEqual(out[0].data, a)


T0 = datetime(2026, 11, 3, 18, tzinfo=UTC)


def write_tables(base: Path, *, packets=(), logs=(), replies=(), beacons=()) -> tuple[Path, Path]:
    """Tiny stand-ins for the two pipeline tables. packets: (time, offset,
    bytes); logs and replies: (time, text); beacons: (time, clock reading,
    uptime s, sync source)."""
    rows = [("BULK_FILE_DOWNLINK", t, True, o, d.hex(), None, None, None, None) for t, o, d in packets]
    rows += [("LOG_MESSAGE", t, True, None, None, text, None, None, None) for t, text in logs]
    rows += [("BEACON_BASIC", t, True, None, None, None, int(sat.timestamp() * 1000), up, src) for t, sat, up, src in beacons]
    names = ["packet_type", "received_at", "csp_crc_valid", "bulk_file_offset", "bulk_data_hex", "log_message"]
    names += ["unix_epoch_time_ms", "uptime_sec", "last_time_sync_source"]
    schema = {
        "packet_type": pl.String, "received_at": pl.Datetime("us", "UTC"), "csp_crc_valid": pl.Boolean,
        "bulk_file_offset": pl.Int64, "bulk_data_hex": pl.String, "log_message": pl.String,
        "unix_epoch_time_ms": pl.Int64, "uptime_sec": pl.Float64, "last_time_sync_source": pl.String,
    }
    decoded = base / "everything_decoded.parquet"
    pl.DataFrame(rows, schema=schema, orient="row").select(names).sort("received_at").write_parquet(decoded)
    responses = base / "reassembled_tcmd_responses.parquet"
    pl.DataFrame(
        sorted(replies, reverse=True),  # the pipeline writes this table newest first
        schema={"first_received_at": pl.Datetime("us", "UTC"), "tcmd_response_text": pl.String},
        orient="row",
    ).write_parquet(responses)
    return decoded, responses


def descriptor(path: str, data: bytes) -> str:
    return (
        f'{{"action":"bulk_downlink_start_blob","file":"{path}","file_size":{len(data)},'
        f'"sha256":"{hashlib.sha256(data).hexdigest().upper()}"}}'
    )


def download(data: bytes, start: datetime, *, bad: dict | None = None) -> list:
    """Every packet of `data`, one a second from `start`; `bad` maps a packet
    number to a few corrupted bytes."""
    out = []
    for k, (o, d) in enumerate(packets(data)):
        if bad and k in bad:
            d = bytes(b ^ 0xFF if j < bad[k] else b for j, b in enumerate(d))
        out.append((start + timedelta(seconds=k + 1), o, d))
    return out


class EndToEnd(unittest.TestCase):
    """reassemble() on small synthetic tables."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        header = fake_jpeg(1429, 20)  # the JPEG header every capture shares
        self.a = picam_file((header + fake_jpeg(28 * 342, 21))[: 28 * 342])
        self.b = picam_file((header + fake_jpeg(28 * 342, 22))[: 28 * 342])

    def run_tables(self, **tables) -> dict:
        r = R.reassemble(*write_tables(self.base, **tables))
        return {a.path: a for a in r.files}

    def test_two_named_captures_with_one_line_total_two_hours_apart(self):
        pa, pb = "camera/2026-11-03_180000Z.img", "camera/2026-11-03_181000Z.img"
        tb = T0 + timedelta(hours=2)
        files = self.run_tables(
            packets=download(self.a, T0) + download(self.b, tb),
            replies=[(T0, descriptor(pa, self.a)), (tb, descriptor(pb, self.b))],
        )
        self.assertTrue(files[pa].verified and files[pb].verified, files)
        self.assertEqual((files[pa].data, files[pb].data), (self.a, self.b))

    def test_a_capture_without_a_descriptor_does_not_join_a_named_one(self):
        pa = "camera/2026-11-03_180000Z.img"
        files = self.run_tables(
            packets=download(self.a, T0) + download(self.b, T0 + timedelta(days=10)),
            replies=[(T0, descriptor(pa, self.a))],
        )
        self.assertTrue(files[pa].verified)
        unnamed = [a for p, a in files.items() if p != pa]
        self.assertEqual(len(unnamed), 1)
        self.assertTrue(unnamed[0].unnamed)
        self.assertEqual(unnamed[0].data, self.b)

    def test_a_repeated_download_with_a_few_bad_bytes_stays_one_file(self):
        pa = "camera/2026-11-03_180000Z.img"
        t2 = T0 + timedelta(hours=3)
        files = self.run_tables(
            packets=download(self.a, T0) + download(self.a, t2, bad={30: 3}) + download(self.a, t2 + timedelta(hours=1)),
            replies=[(T0, descriptor(pa, self.a)), (t2, descriptor(pa, self.a))],
        )
        self.assertEqual(list(files), [pa])
        self.assertTrue(files[pa].verified)

    def test_a_recapture_under_the_same_name_is_two_pictures(self):
        path = "camera/2026-11-03.img"
        small = picam_file(fake_jpeg(28 * 93, 23))
        for later, gap in ((small, timedelta(days=5)), (self.b, timedelta(days=5))):  # other / same line total
            with self.subTest(lines=picam.line_total_for_size(len(later))):
                t2 = T0 + gap
                files = self.run_tables(
                    packets=download(self.a, T0) + download(later, t2),
                    replies=[(T0, descriptor(path, self.a)), (t2, descriptor(path, later))],
                )
                self.assertEqual(sorted(files), ["camera/2026-11-03.earlier-1.img", path])
                self.assertTrue(all(f.verified for f in files.values()))
                self.assertEqual(files[path].data, later)

    def test_a_slashed_path_is_the_same_file(self):
        bmp = bytes(range(256)) * 4
        t = T0
        logs = [(t, "Blob (bulk_downlink_start_blob) args_str: '/ADCS/img_x.bmp;0;0'")]
        logs.append((t + timedelta(seconds=30), f"Bulk downlink complete. {len(bmp)} bytes (6 packets) downlinked. File: /ADCS/img_x.bmp"))
        files = self.run_tables(packets=download(bmp, t), logs=logs)
        self.assertIn("ADCS/img_x.bmp", files)
        self.assertEqual(files["ADCS/img_x.bmp"].data, bmp)

    def test_a_refused_download_says_why(self):
        path = "camera/2026-07-15-T17-49-30Z.img"
        logs = [(T0, f"1789000000000+0000000001_E Blob (bulk_downlink_start_blob) args_str: '{path};0;0'")]
        replies = [(T0 + timedelta(seconds=2),
                    f"Running bulk_downlink_start_blob: '{path};0;0' failed in checking file size/hash. Error: -2.")]
        evidence = R.gather_evidence(*write_tables(self.base, logs=logs, replies=replies))
        e = evidence[path]
        self.assertEqual((len(e.starts), len(e.refused)), (1, 1))
        self.assertIn("no such file on board", build._never_received_reason(e))
        e.refused = [(T0, "bulk_downlink_start_fixed()", 3)]
        self.assertIn("empty on board", build._never_received_reason(e))
        self.assertIn("no packets", build._never_received_reason(Evidence(path, starts=[T0])))

    def test_the_attitude_camera_file_list_dates_a_frame(self):
        line = '1788936873000+0004136511_E [S:ADCS:INFO]: {"index":31,"type":"BMP_IMG","counter":1,"size":%d,"datetime":"%s","crc16":"0x5608"}'
        when = datetime(2026, 9, 9, 8, 7, 12, tzinfo=UTC)
        for size, stamp, expected in [
            (1000, "2026-09-09 07:05:24", datetime(2026, 9, 9, 7, 5, 24, tzinfo=UTC)),
            (1000, "2000-01-01 00:46:16", None),  # the ADCS clock was never set
            (1000, "2025-06-02 03:57:48", None),  # a stale clock
            (999, "2026-09-09 07:05:24", None),  # another file with that CRC
        ]:
            with self.subTest(size=size, stamp=stamp):
                logs = [(when, line % (size, stamp)),
                        (when, "Bulk downlink complete. 1000 bytes (6 packets) downlinked. File: ADCS/img_5608.bmp")]
                evidence = R.gather_evidence(*write_tables(self.base, logs=logs))
                self.assertEqual(evidence["ADCS/img_5608.bmp"].adcs_listed_at, expected)


class Truncated(unittest.TestCase):
    def test_a_forward_skip_on_board_still_fits(self):
        f = picam_file(fake_jpeg(28 * 30, 11), skip=(10, 20))
        for offset, data in packets(f):
            self.assertTrue(picam.chunk_fits(offset, data, 30), offset)
        a = picam_file(fake_jpeg(28 * 50, 1))
        self.assertFalse(picam.chunk_fits(67, a[0:195], 50))  # right bytes, wrong offset

    def test_a_bit_exact_truncated_capture_is_still_truncated(self):
        im = Image.effect_noise((96, 64), 60).convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
        jpeg = buf.getvalue()
        total = -(-len(jpeg) // 28)
        f = picam_file(jpeg, skip=(60, total - 5))  # lines 0-59, then the last five
        e = Evidence("camera/x.img", size=len(f), sha256={hashlib.sha256(f).hexdigest()})
        t = datetime(2026, 10, 22, tzinfo=UTC)
        a = R.Assembled(e.path, "picam", len(f), f, np.ones(len(f), dtype=bool), 1, 0, t, t, e, line_total=total)
        self.assertTrue(a.verified)
        r = build._render_picam(a, None)
        self.assertEqual(r.status, "truncated")
        self.assertIn("lines 0–59", r.note)
        self.assertIn(f"skips to line {total - 5}", r.note)
        self.assertIn("bit-exact", r.note)
        self.assertAlmostEqual(r.completeness, 16 / 64)  # rows drawn, not bytes


def scene(seed: int = 3) -> Image.Image:
    """Something like a picture of Earth, the camera's size: soft shapes, some finer ones, a little grain."""
    rng = np.random.default_rng(seed)
    layers = []
    for scale in (8, 20, 60):
        small = (rng.random((480 // scale + 2, 640 // scale + 2, 3)) * 255).astype(np.uint8)
        layers.append(np.asarray(Image.fromarray(small).resize((640, 480), Image.BICUBIC), dtype=np.float32))
    a = 0.2 * layers[0] + 0.3 * layers[1] + 0.5 * layers[2] + rng.normal(0, 3, (480, 640, 3))
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))


def camera_jpeg(im: Image.Image) -> bytes:
    """A JPEG as the main camera makes them: baseline, 4:2:0, no restart markers."""
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=75, subsampling=2)
    return buf.getvalue()


class PastGaps(unittest.TestCase):
    """resync.py: a main-camera picture read on past its gaps, and never on a guess."""

    @classmethod
    def setUpClass(cls):
        cls.jpeg = camera_jpeg(scene())
        cls.lines = -(-len(cls.jpeg) // 28)
        cls.whole = np.asarray(Image.open(io.BytesIO(cls.jpeg)).convert("RGB")).astype(int)

    def gapped(self, jpeg: bytes, missing) -> tuple[bytes, np.ndarray]:
        received = np.ones(len(jpeg), dtype=bool)
        for n in missing:
            received[n * 28 : (n + 1) * 28] = False
        cut = np.frombuffer(jpeg, dtype=np.uint8).copy()
        cut[~received] = 0
        return cut.tobytes(), received

    def drawn_and_worst(self, image: Image.Image) -> tuple[float, float]:
        """The share of 16x16 blocks drawn, and how far the worst of them is from the whole picture."""
        mine = np.asarray(image).astype(int)
        grey = (np.abs(mine - 128).max(axis=2) == 0).reshape(30, 16, 40, 16).all(axis=(1, 3))
        off = np.abs(mine - self.whole).mean(axis=2).reshape(30, 16, 40, 16).mean(axis=(1, 3))
        return float((~grey).mean()), float(off[~grey].max())

    def test_a_whole_picture_decodes_as_pillow_does(self):
        head = picam.header_length(self.jpeg)
        dec = resync._Decoder(self.jpeg[:head])
        self.assertEqual((dec.cols, dec.rows), (40, 30))
        data, ends_it = resync._unstuff(self.jpeg[head:])
        self.assertTrue(ends_it)
        bits = resync._Bits(data)
        path = resync._chain_from_start(dec, bits)
        self.assertEqual(len(path), 1200)
        canvas = resync._Canvas(dec)
        canvas.put(0, 0, resync._decode_piece(dec, bits, path), [0.0] * 3, np.diff(path + [bits.n]))
        self.assertLess(np.abs(np.asarray(canvas.image()).astype(int) - self.whole).mean(), 0.5)

    def test_a_piece_that_ends_the_picture_is_counted_back_into_place(self):
        cut, received = self.gapped(self.jpeg, range(200, 204))
        trace = []
        p = resync.piece_together(cut, received, None, trace)
        self.assertEqual((p.pieces, p.left_out), (1, 0))
        self.assertEqual(trace[0]["why"], "counted back from the end")
        drawn, worst = self.drawn_and_worst(p.image)
        self.assertGreater(drawn, 0.95)  # a plain decoder stops at line 200: a sixth of the picture
        self.assertAlmostEqual(p.shown, drawn)
        self.assertLess(worst, 6)  # every block where it belongs, at its own brightness

    def test_long_pieces_are_placed_by_their_row_breaks_and_the_bytes_of_their_gaps(self):
        missing = [*range(150, 154), *range(400, 404), *range(700, self.lines)]  # two gaps, and the end never came
        cut, received = self.gapped(self.jpeg, missing)
        trace = []
        p = resync.piece_together(cut, received, None, trace)
        self.assertEqual([t["why"] for t in trace], ["its row breaks and the bytes of its gap"] * 2)
        drawn, worst = self.drawn_and_worst(p.image)
        self.assertGreater(drawn, 0.5)
        self.assertLess(worst, 6)

    def test_a_short_piece_is_placed_by_its_seam(self):
        missing = [*range(150, 153), *range(160, 163), *range(175, 178), *range(700, self.lines)]
        cut, received = self.gapped(self.jpeg, missing)
        trace = []
        p = resync.piece_together(cut, received, None, trace)
        self.assertIn("its seam", [t["why"] for t in trace])
        self.assertLess(self.drawn_and_worst(p.image)[1], 6)

    def test_past_a_gap_longer_than_a_row_nothing_can_take_its_brightness(self):
        cut, received = self.gapped(self.jpeg, [*range(150, 200), *range(700, self.lines)])
        trace = []
        self.assertIsNone(resync.piece_together(cut, received, None, trace))
        self.assertIsNone(trace[0]["first"])

    def test_nothing_is_placed_without_the_start_of_the_picture(self):
        first = picam.header_length(self.jpeg) // 28
        cut, received = self.gapped(self.jpeg, range(first, first + 3))
        self.assertIsNone(resync.piece_together(cut, received, None))

    def test_nothing_is_placed_in_a_flat_picture(self):
        flat = camera_jpeg(Image.new("RGB", (640, 480), (90, 110, 140)))
        cut, received = self.gapped(flat, [30, 31, *range(60, -(-len(flat) // 28))])
        trace = []
        self.assertIsNone(resync.piece_together(cut, received, None, trace))
        self.assertEqual([t["first"] for t in trace], [None])  # every place fits, so none is taken

    def test_the_build_shows_a_picture_past_its_gap_and_says_so(self):
        f = picam_file(self.jpeg)
        have = np.ones(len(f), dtype=bool)
        start = len(picam.HEADER) + 200 * picam.LINE_LEN  # lines 200-203 never came down
        have[start : start + 4 * picam.LINE_LEN] = False
        t = datetime(2026, 11, 10, tzinfo=UTC)
        e = Evidence("camera/x.img", size=len(f))
        a = R.Assembled(e.path, "picam", len(f), f, have, 1, 0, t, t, e, line_total=self.lines)
        r = build._render_picam(a, None)
        self.assertEqual((r.status, r.pieces), ("partial", 1))
        self.assertIn("line 200 did not", r.note)
        self.assertIn("the piece that came down past it was decoded on its own", r.note)
        self.assertGreater(r.completeness, 0.95)
        with Image.open(io.BytesIO(r.image)) as im:
            self.assertEqual(im.size, (640, 480))


def exif_jpeg(im: Image.Image, stamp: str) -> bytes:
    """A camera JPEG with an Exif block holding `stamp`, as the .jpg files from Nov 2026 have."""
    exif = Image.Exif()
    exif[0x0132] = stamp  # DateTime
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=75, subsampling=2, exif=exif)
    return buf.getvalue()


def chroma(image: bytes) -> float:
    """How far from grey a picture is: 0 for black and white."""
    with Image.open(io.BytesIO(image)) as im:
        px = np.asarray(im.convert("RGB"), dtype=np.int16)
    return float((px.max(axis=2) - px.min(axis=2)).mean())


class CameraJpegFiles(unittest.TestCase):
    """The camera's .jpg files (camera/2026-11/ on): whole JPEGs with an Exif block, sent by offset.
    They were once drawn through the attitude camera's greyscale path."""

    T = datetime(2026, 11, 22, 7, 8, tzinfo=UTC)

    def assembled(self, data: bytes, have=None, sha=()):
        e = Evidence("camera/2026-11/2026-11-22_065831.jpg", size=len(data), sha256=set(sha))
        have = np.ones(len(data), dtype=bool) if have is None else have
        return R.Assembled(e.path, "jpeg", len(data), data, have, 1, 0, self.T, self.T, e)

    def test_kinds(self):
        self.assertEqual(Evidence("camera/2026-11/2026-11-22_065831.jpg").kind, "jpeg")
        self.assertEqual(Evidence("camera/2026-10-24_173732L.img").kind, "picam")
        self.assertEqual(Evidence("ADCS/img_1c89.bmp").kind, "adcs")
        self.assertEqual(Evidence("logs/a.run").kind, "other")

    def test_a_whole_file_is_kept_as_it_came_in_colour(self):
        j = exif_jpeg(scene(5), "2026:11:22 06:58:31")
        r = build._render_jpeg(self.assembled(j), None)
        self.assertEqual((r.status, r.image, r.completeness), ("complete", j, 1.0))
        self.assertGreater(chroma(r.image), 10)
        self.assertEqual(build._render_jpeg(self.assembled(j, sha=[hashlib.sha256(j).hexdigest()]), None).status, "verified")

    def test_the_header_core_leaves_the_exif_block_out(self):
        a = exif_jpeg(scene(5), "2026:11:22 06:58:31")
        b = exif_jpeg(scene(6), "2026:11:22 06:59:17 and a longer stamp")
        self.assertNotEqual(picam.header_length(a), picam.header_length(b))
        core = build._core_of(a, np.ones(len(a), dtype=bool))
        self.assertEqual(core, build._core_of(b, np.ones(len(b), dtype=bool)))
        self.assertTrue(core.startswith(b"\xff\xdb"))  # the quantisation tables, straight after the Exif

    def test_a_file_whose_start_never_came_gets_the_shared_header(self):
        a = exif_jpeg(scene(5), "2026:11:22 06:58:31")
        b = exif_jpeg(scene(6), "2026:11:22 06:57:45")
        core = build._core_of(a, np.ones(len(a), dtype=bool))
        data, have = bytearray(b), np.ones(len(b), dtype=bool)
        data[:200], have[:200] = bytes(200), False  # the Exif block and the first tables
        r = build._render_jpeg(self.assembled(bytes(data), have), core)
        self.assertEqual((r.status, r.repaired_header), ("complete", True))
        self.assertIn("standard JPEG header", r.note)
        with Image.open(io.BytesIO(r.image)) as got, Image.open(io.BytesIO(b)) as want:
            self.assertTrue(np.array_equal(np.asarray(got.convert("RGB")), np.asarray(want.convert("RGB"))))
        self.assertIsNone(build._render_jpeg(self.assembled(bytes(data), have), None))  # nothing to repair it from

    def test_a_gap_stops_the_picture_there_and_it_stays_in_colour(self):
        j = exif_jpeg(scene(7), "2026:11:22 07:00:03")
        core = build._core_of(j, np.ones(len(j), dtype=bool))
        gap = picam.header_length(j) + (len(j) - picam.header_length(j)) // 2
        data, have = bytearray(j), np.ones(len(j), dtype=bool)
        data[gap : gap + 300], have[gap : gap + 300] = bytes(300), False
        r = build._render_jpeg(self.assembled(bytes(data), have), core)
        self.assertEqual(r.status, "partial")
        self.assertIn(f"byte {gap:,} did not", r.note)
        self.assertTrue(0 < r.completeness < 1)
        self.assertGreater(chroma(r.image), 10)


class ApportionedJpegs(unittest.TestCase):
    """Two .jpg files whose download windows overlap each claim the other's packets."""

    def test_each_file_keeps_only_its_own_downloads(self):
        a, b = fake_jpeg(2500, 1), fake_jpeg(3100, 2)
        t0 = datetime(2026, 11, 22, 7, tzinfo=UTC)
        times, offsets, datas, mine = [], [], [], {"a": [], "b": []}
        # a, then b, then a again and b again: each file twice, with gaps in between
        for n, (name, data) in enumerate([("a", a), ("b", b), ("a", a), ("b", b)]):
            for k, (o, d) in enumerate(packets(data)):
                mine[name].append(len(times))
                times.append(t0 + timedelta(minutes=10 * n, seconds=k))
                offsets.append(o)
                datas.append(d)
        chunks = Chunks(times, offsets, datas)
        everything = sorted(mine["a"] + mine["b"])
        got = R._apportion_jpegs({"a.jpg": everything, "b.jpg": everything}, {"a.jpg": len(a), "b.jpg": len(b)}, chunks)
        self.assertEqual(got["a.jpg"], mine["a"])
        self.assertEqual(got["b.jpg"], mine["b"])


    def test_a_file_keeps_its_own_packets_in_a_chain_others_hold_more_of(self):
        # Three pictures share their first 1560 bytes. Two of them claim that
        # shared run over and over; the third's own packets inside it (its
        # bytes at 1170 and 1365) are claimed by it alone and must stay its.
        shared = fake_jpeg(1560, 9)
        mine = shared + fake_jpeg(2000, 3)
        x = shared[:1170] + fake_jpeg(1500, 4)
        y = shared[:1170] + fake_jpeg(1500, 5)
        t0 = datetime(2026, 11, 29, 9, tzinfo=UTC)
        times, offsets, datas = [], [], []
        claims: dict[str, list[int]] = {"mine.jpg": [], "x.jpg": [], "y.jpg": []}
        # x and y come down twice each, the shared run first; mine comes down once
        for n, (name, data) in enumerate([("x", x), ("y", y), ("mine", mine), ("x", x), ("y", y)]):
            for k, (o, d) in enumerate(packets(data)):
                if name != "mine" and o > 975:  # x and y have only their leading packets down so far
                    break
                claims[f"{name}.jpg"].append(len(times))
                # mine's run breaks after offset 1365: a pause, then the rest
                times.append(t0 + timedelta(minutes=10 * n, seconds=k + (20 if name == "mine" and o > 1365 else 0)))
                offsets.append(o)
                datas.append(d)
        for name in ("x", "y"):  # the windows overlap: each also claims the shared run of the others
            claims[f"{name}.jpg"] += [i for i in claims["mine.jpg"] if offsets[i] < 1170]
        chunks = Chunks(times, offsets, datas)
        sizes = {"mine.jpg": len(mine), "x.jpg": len(x), "y.jpg": len(y)}
        got = R._apportion_jpegs({k: sorted(v) for k, v in claims.items()}, sizes, chunks)
        self.assertEqual(got["mine.jpg"], claims["mine.jpg"])


class LongCaptureHeader(unittest.TestCase):
    """Newer captures carry their metadata on the START_CAM line."""

    def test_packets_and_size_are_read_as_the_plain_layout(self):
        plain = picam_file(fake_jpeg(28 * 30, 4))
        header = b'START_CAM:{"blob":"camera_capture_v2","adcs":{"ok":true}}\n'
        new = header + plain[len(picam.HEADER) :]
        pk = packets(new)
        t0 = datetime(2026, 12, 1, tzinfo=UTC)
        chunks = Chunks([t0 + timedelta(seconds=i) for i in range(len(pk))], [o for o, _ in pk], [d for _, d in pk])
        e = Evidence("camera/x.img", size=len(new), starts=[t0])
        R._flatten_capture_headers({e.path: e}, chunks)
        self.assertEqual(e.size, len(plain))
        for offset, data in zip(chunks.offsets, chunks.datas):
            self.assertEqual(data, plain[offset : offset + len(data)])
        self.assertEqual(len(_picam_groups(chunks)[30]), len(pk))


    def test_a_header_over_two_packets_and_the_satellites_hash(self):
        plain = picam_file(fake_jpeg(28 * 30, 5))
        meta = b'{"blob":"camera_capture_v2","epoch_ms":1796188206460,"target":{"x":"' + b"1" * 220 + b'"}}'
        new = b"START_CAM:" + meta + b"\n" + plain[len(picam.HEADER) :]
        pk = packets(new)
        t0 = datetime(2026, 12, 2, tzinfo=UTC)
        chunks = Chunks([t0 + timedelta(seconds=i) for i in range(len(pk))], [o for o, _ in pk], [d for _, d in pk])
        e = Evidence("camera/x.img", size=len(new), starts=[t0], sha256={hashlib.sha256(new).hexdigest()})
        R._flatten_capture_headers({e.path: e}, chunks)
        claimed: set[int] = set()
        (a,) = _assemble_picam({e.path: e}, _picam_groups(chunks), chunks, [(t0, e.path)], claimed)
        self.assertEqual(a.data, plain)
        self.assertTrue(a.verified)
        # images.json shows the hash and size of the file as it was on board
        self.assertEqual((a.sha256, a.size_on_board), (hashlib.sha256(new).hexdigest(), len(new)))
        self.assertEqual(a.captured_by_metadata, None)  # captured "after" its first packet here
        a.first_rx = t0 + timedelta(days=1)
        self.assertEqual(a.captured_by_metadata.strftime("%Y-%m-%d %H:%M:%S"), "2026-12-02 05:10:06")

    def test_only_a_whole_file_hash_counts(self):
        sha = "ab" * 32
        self.assertEqual(R._SHA_RE.search(f'"file_sha256":"{sha}"').group(1), sha)
        self.assertIsNone(R._SHA_RE.search(f'"chunk_sha256":"{sha}"'))


class StillOnBoard(unittest.TestCase):
    """The mission ops list on Pictures: what of a file hasn't come down yet."""

    def test_runs(self):
        self.assertEqual(build._runs([3, 4, 5, 9]), [[3, 5], [9, 9]])
        self.assertEqual(build._runs([]), [])

    def test_a_whole_file_has_nothing_left_on_board(self):
        f = picam_file(fake_jpeg(28 * 20, 2))
        e = Evidence("camera/x.img", size=len(f))
        t = datetime(2026, 11, 1, tzinfo=UTC)
        a = R.Assembled(e.path, "picam", len(f), f, np.ones(len(f), dtype=bool), 1, 0, t, t, e, line_total=20)
        self.assertIsNone(build._still_on_board(a))

    def test_missing_lines_and_bytes_are_listed(self):
        f = picam_file(fake_jpeg(28 * 20, 3))
        have = np.ones(len(f), dtype=bool)
        start = len(picam.HEADER) + 5 * picam.LINE_LEN  # lines 5 and 6 never came down
        have[start : start + 2 * picam.LINE_LEN] = False
        t = datetime(2026, 11, 1, tzinfo=UTC)
        e = Evidence("camera/x.img", size=len(f), starts=[t])
        a = R.Assembled(e.path, "picam", len(f), f, have, 1, 0, t, t, e, line_total=20)
        s = build._still_on_board(a)
        self.assertEqual(s["bytes"], [len(f) - 2 * picam.LINE_LEN, len(f)])
        self.assertEqual(s["byte_ranges"], [[start, start + 2 * picam.LINE_LEN]])
        self.assertEqual(s["lines"], [18, 20, 20])
        self.assertEqual(s["line_ranges"], [[5, 6]])
        self.assertEqual(s["last_try"], "2026-11-01T00:00:00Z")


class FullCopies(unittest.TestCase):
    """A whole copy the team has (data/full-copies/<id>.png) stands in for the packets."""

    def test_a_full_copy_is_found_by_id_and_shown_whole(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp) / "site"
            folder = Path(tmp) / build.FULL_COPIES
            folder.mkdir(parents=True)
            self.assertIsNone(build._full_copy(site, "2026-08-04"))
            Image.new("RGB", (64, 48), (10, 20, 30)).save(folder / "2026-08-04.png")
            path = build._full_copy(site, "2026-08-04")
            self.assertEqual(path.name, "2026-08-04.png")
            self.assertIsNone(build._full_copy(site, "2026-08-05"))

            f = picam_file(fake_jpeg(28 * 20, 2))
            have = np.ones(len(f), dtype=bool)
            start = len(picam.HEADER) + 5 * picam.LINE_LEN  # lines 5 and 6 never came down
            have[start : start + 2 * picam.LINE_LEN] = False
            t = datetime(2026, 8, 4, tzinfo=UTC)
            e = Evidence("camera/2026-08-04.img", size=len(f))
            a = R.Assembled(e.path, "picam", len(f), f, have, 1, 0, t, t, e, line_total=20)
            r = build._render_full_copy(a, path)
            self.assertEqual((r.status, r.completeness, r.ext), ("complete", 1.0, "jpg"))
            self.assertIn("short of 2 of its 20 lines", r.note)
            with Image.open(io.BytesIO(r.image)) as im:
                self.assertEqual(im.size, (64, 48))


class Ids(unittest.TestCase):
    def test_clashing_slugs_get_distinct_ids_and_the_first_keeps_its_own(self):
        t = datetime(2026, 10, 24, tzinfo=UTC)
        files = [SimpleNamespace(path="camera/2026-10-24-cam.img", first_rx=t + timedelta(hours=1)),
                 SimpleNamespace(path="camera/2026-10-24_cam.img", first_rx=t)]
        ids = build._unique_ids(files)
        self.assertEqual(ids["camera/2026-10-24_cam.img"], "2026-10-24-cam")
        self.assertNotEqual(ids["camera/2026-10-24-cam.img"], "2026-10-24-cam")
        self.assertTrue(ids["camera/2026-10-24-cam.img"].startswith("2026-10-24-cam-"))


def heard(stamp: datetime, rx: datetime, session: int = 1) -> R.LogStamp:
    return R.LogStamp(stamp, session, "E", rx)


class CaptureTimes(unittest.TestCase):
    def test_filename_styles(self):
        cases = {
            "camera/2026-09-17_071148Z.img": datetime(2026, 9, 17, 7, 11, 48, tzinfo=UTC),
            "camera/2026-10-25005433z.img": datetime(2026, 10, 25, 0, 54, 33, tzinfo=UTC),
            "camera/2026-07-15-T17-49-30Z.img": datetime(2026, 7, 15, 17, 49, 30, tzinfo=UTC),
            # 'L' names are UTC too: read as Calgary time this capture would
            # come an hour after its own download began.
            "camera/2026-10-24_173732L.img": datetime(2026, 10, 24, 17, 37, 32, tzinfo=UTC),
            # No letter at all, UTC as well: the team asked for it as "..._183100Z",
            # a minute after the night picture "2026-11-09_183000Z.img".
            "camera/2026-11-09_183100.img": datetime(2026, 11, 9, 18, 31, 0, tzinfo=UTC),
        }
        for name, expected in cases.items():
            self.assertEqual(capture.from_name(name)[0], expected, name)
        t, day = capture.from_name("camera/2026-08-08.img")
        self.assertIsNone(t)
        self.assertEqual(str(day), "2026-08-08")

    def test_a_misnamed_file_takes_its_real_time(self):
        path = "camera/2026-11-10_014243Z.img"
        first_rx = datetime(2026, 11, 11, 5, 14, 41, tzinfo=UTC)
        got = capture.assign([(path, None, first_rx)], [])[path]
        self.assertEqual(got.at, datetime(2026, 11, 11, 1, 42, 43, tzinfo=UTC))
        self.assertEqual(str(got.day), "2026-11-11")
        self.assertEqual(got.basis, "corrected filename")
        # its partner ten seconds earlier: the same slip, the name's own time of day
        path = "camera/2026-11-10_014233Z.img"
        first_rx = datetime(2026, 11, 18, 8, 39, 36, tzinfo=UTC)
        got = capture.assign([(path, None, first_rx)], [])[path]
        self.assertEqual(got.at, datetime(2026, 11, 11, 1, 42, 33, tzinfo=UTC))
        self.assertEqual(got.basis, "corrected filename")

    def test_a_time_after_the_first_packet_is_passed_over(self):
        first_rx = datetime(2026, 10, 24, 22, 37, 41, tzinfo=UTC)
        out = capture.assign([("camera/2026-10-24_233732Z.img", None, first_rx)], [])
        self.assertEqual(out["camera/2026-10-24_233732Z.img"].basis, "date only")

    def test_a_dated_capture_does_not_lend_its_reply(self):
        reply = datetime(2026, 8, 27, 18, 48, 27, tzinfo=UTC)
        files = [
            ("camera/2026-08-27.img", reply + timedelta(seconds=3), reply + timedelta(hours=2)),
            ("camera/2026-08-28.img", None, reply + timedelta(hours=21)),
        ]
        out = capture.assign(files, [reply])
        self.assertEqual(out["camera/2026-08-27.img"][2], "capture log")
        self.assertEqual(out["camera/2026-08-28.img"][2], "date only")

    def test_a_log_line_is_never_later_than_the_ground_heard_it(self):
        rx = datetime(2026, 7, 23, 21, 40, 15, tzinfo=UTC)
        fast = rx + timedelta(seconds=40)
        line = f"{int(fast.timestamp() * 1000)}+0000000000_E Opened image file: camera/x.img"
        self.assertEqual(R._log_time(line, rx), rx)
        earlier = rx - timedelta(hours=2)  # a stored line, written before it was sent
        line = f"{int(earlier.timestamp() * 1000)}+0000000000_E Opened image file: camera/x.img"
        self.assertEqual(R._log_time(line, rx), earlier)

    def test_the_satellite_clock_is_corrected_per_session(self):
        rx = datetime(2026, 7, 23, 21, 40, 15, tzinfo=UTC)
        session = int((rx - timedelta(hours=3)).timestamp() * 1000)
        clock = capture.SatelliteClock([capture._Session(session, rx.timestamp(), "E", 36.6, 200)], 3.4)
        first_rx = rx + timedelta(minutes=30)
        # Stamped 40 s fast, in a session that runs 36.6 s fast.
        c = capture.Clues("camera/2026-07-23.img", first_rx, [heard(rx + timedelta(seconds=40), rx, session)])
        got = capture.assign([c], [], clock)[c.path]
        self.assertEqual((got.basis, got.on_board_clock, got.correction_s), ("capture log", True, -36.6))
        self.assertEqual(got.at, rx + timedelta(seconds=3.4))
        # Without a measured session, the line still can't postdate its receipt.
        c = capture.Clues("camera/2026-07-23.img", first_rx, [heard(rx + timedelta(seconds=40), rx, session + 1)])
        got = capture.assign([c], [], clock)[c.path]
        self.assertEqual(got.at, rx + timedelta(seconds=3.4))
        self.assertEqual(got.correction_s, -36.6)
        # A filename time in that session is corrected too; one outside every session is left alone.
        named = capture.Clues("camera/2026-07-23_204000Z.img", first_rx)
        got = capture.assign([named], [], clock)[named.path]
        self.assertEqual((got.at.second, got.at.microsecond, got.correction_s), (23, 400000, -36.6))
        far = capture.Clues("camera/2026-07-25_204000Z.img", first_rx + timedelta(days=3))
        got = capture.assign([far], [], clock)[far.path]
        self.assertEqual((got.at, got.on_board_clock, got.correction_s), (datetime(2026, 7, 25, 20, 40, tzinfo=UTC), True, None))

    def test_beacons_measure_the_clock(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        t = datetime(2026, 9, 17, 6, tzinfo=UTC)
        beacons = []
        for k in range(30):  # a 42 s fast EPS-synced clock; receive stamps 3.4 s early
            rx = t + timedelta(minutes=k)
            beacons.append((rx, rx + timedelta(seconds=45.4), 1000.0 + 60 * k, "EPS_RTC"))
        for k in range(30):  # GNSS-synced a day later: the receive stamps' own bias
            rx = t + timedelta(days=1, minutes=k)
            beacons.append((rx, rx + timedelta(seconds=3.4), 90000.0 + 60 * k, "GNSS_UART"))
        for k in range(5):  # a resync a day before: a different clock
            rx = t - timedelta(days=1, minutes=k)
            beacons.append((rx, rx + timedelta(seconds=10), 50.0 + 60 * k, "EPS_RTC"))
        decoded, _ = write_tables(Path(tmp.name), beacons=beacons)
        clock = capture.SatelliteClock.load(decoded)
        self.assertAlmostEqual(clock.ahead(t + timedelta(minutes=15, seconds=42)), 42.0, places=1)
        self.assertEqual(clock.ahead(t + timedelta(days=1, minutes=10)), 0.0)  # synced
        self.assertIsNone(clock.ahead(t - timedelta(hours=12)))  # between two clocks, far from both

    def test_a_capture_record_dates_a_capture(self):
        payload = b'ne":1780295260546,"tcmd":"camera_capture","duration_ms":8262,"return":0,"args":"camera/2026-06-01_capture.img,d"}'
        m = R._RUN_CAPTURE_RE.search(payload)
        started = datetime.fromtimestamp((int(m.group(1)) - int(m.group(2))) / 1000, UTC)
        self.assertEqual(started, datetime(2026, 6, 1, 6, 27, 32, 284000, tzinfo=UTC))
        self.assertEqual(m.group(3), b"camera/2026-06-01_capture.img")
        reply = started + timedelta(minutes=5)
        c = capture.Clues("camera/2026-06-01_capture.img", started + timedelta(days=2), recorded_at=started)
        other = capture.Clues("camera/2026-06-01_other.img", started + timedelta(days=2, hours=1))
        out = capture.assign([c, other], [reply])
        self.assertEqual((out[c.path].basis, out[c.path].at), ("capture record", started))
        self.assertEqual(out[other.path].basis, "date only")  # the reply was this capture's


if __name__ == "__main__":
    unittest.main()
