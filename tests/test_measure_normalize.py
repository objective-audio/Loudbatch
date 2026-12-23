"""Integration tests for measure CSV and normalize using sine-wave fixtures."""

from __future__ import annotations

import contextlib
import csv
import io
import math
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from loudbatch.duration import duration_directory
from loudbatch.io_utils import (
    CSV_FIELDNAMES,
    DURATION_CSV_FIELDNAMES,
    NORMALIZE_COLUMN_KEYS,
    NORMALIZE_CSV_FIELDNAMES,
    csv_filename,
    csv_filename_key,
    duration_from_stream,
    format_duration_seconds,
    format_gain_db,
    frame_count_from_stream,
    load_targets_csv,
    mapped_fieldnames,
    parse_column_map,
    probe_audio_stream,
    require_ffmpeg,
    stream_duration_seconds,
    validate_linear_pcm,
    write_csv,
)
from loudbatch.cli import build_parser
from loudbatch.measure import (
    METER_APPLE,
    METER_FFMPEG,
    METER_PYLOUDNORM,
    ebur128_filter,
    macos_major,
    measure_directory,
    measure_file,
    pyloudnorm_channel_error,
    require_apple_meter,
)
from loudbatch.normalize import (
    _peak_status,
    duration_compare_status,
    kept_root_output_dir,
    normalize_directory,
    pcm_codec_from_stream,
    reference_files_by_stem,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
WORK_ROOT = REPO_ROOT / "workspace" / "test"
TARGET_I = -23.0
TOLERANCE_LU = 1.5


def _apple_meter_available() -> bool:
    if sys.platform != "darwin" or macos_major() < 27:
        return False
    try:
        require_apple_meter()
    except SystemExit:
        return False
    return True


def _pyloudnorm_available() -> bool:
    try:
        import pyloudnorm  # noqa: F401
    except ImportError:
        return False
    return True


def _ffmpeg_available() -> bool:
    try:
        require_ffmpeg()
    except SystemExit:
        return False
    return True


def _clean_work_root() -> None:
    if WORK_ROOT.exists():
        shutil.rmtree(WORK_ROOT)


def _generate_sine(
    dst: Path,
    *,
    volume_db: float,
    duration: float = 3.0,
    codec: str = "pcm_s16le",
) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = require_ffmpeg()
    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostats",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=1000:duration={duration}",
            "-af",
            f"volume={volume_db}dB",
            "-c:a",
            codec,
            str(dst),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not dst.is_file():
        detail = (result.stderr or result.stdout or f"exit {result.returncode}").strip()[-500:]
        raise RuntimeError(f"sine WAV の生成に失敗しました: {detail}")


class MeterOptionTests(unittest.TestCase):
    def test_default_meter_is_ffmpeg(self) -> None:
        measure_args = build_parser().parse_args(["measure", "in", "-o", "out"])
        self.assertEqual(measure_args.meter, METER_FFMPEG)
        normalize_args = build_parser().parse_args(
            ["normalize", "in", "-o", "out", "--csv", "targets.csv"]
        )
        self.assertEqual(normalize_args.meter, METER_FFMPEG)

    def test_accepts_pyloudnorm_on_both_commands(self) -> None:
        measure_args = build_parser().parse_args(
            ["measure", "in", "-o", "out", "--meter", "pyloudnorm"]
        )
        self.assertEqual(measure_args.meter, METER_PYLOUDNORM)
        normalize_args = build_parser().parse_args(
            [
                "normalize",
                "in",
                "-o",
                "out",
                "--csv",
                "targets.csv",
                "--meter",
                "pyloudnorm",
            ]
        )
        self.assertEqual(normalize_args.meter, METER_PYLOUDNORM)

    def test_accepts_apple_on_both_commands(self) -> None:
        measure_args = build_parser().parse_args(
            ["measure", "in", "-o", "out", "--meter", "apple"]
        )
        self.assertEqual(measure_args.meter, METER_APPLE)
        normalize_args = build_parser().parse_args(
            [
                "normalize",
                "in",
                "-o",
                "out",
                "--csv",
                "targets.csv",
                "--meter",
                "apple",
            ]
        )
        self.assertEqual(normalize_args.meter, METER_APPLE)

    def test_normalize_keep_root_flag(self) -> None:
        args = build_parser().parse_args(
            ["normalize", "in", "-o", "out", "--csv", "targets.csv", "--keep-root"]
        )
        self.assertTrue(args.keep_root)
        default_args = build_parser().parse_args(
            ["normalize", "in", "-o", "out", "--csv", "targets.csv"]
        )
        self.assertFalse(default_args.keep_root)

    def test_duration_requires_reference(self) -> None:
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                build_parser().parse_args(["duration", "in", "-o", "out"])

    def test_duration_accepts_normalize_style_args(self) -> None:
        args = build_parser().parse_args(
            [
                "duration",
                "in",
                "-o",
                "out",
                "--reference",
                "ref",
                "-r",
                "--column",
                "filename=ファイル名",
                "--column",
                "duration_status=長さ",
            ]
        )
        self.assertEqual(args.command, "duration")
        self.assertEqual(args.input_dir, Path("in"))
        self.assertEqual(args.output, Path("out"))
        self.assertEqual(args.reference, Path("ref"))
        self.assertTrue(args.recursive)
        self.assertEqual(
            args.columns,
            ["filename=ファイル名", "duration_status=長さ"],
        )

    def test_rejects_unknown_meter(self) -> None:
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                build_parser().parse_args(
                    ["measure", "in", "-o", "out", "--meter", "essentia"]
                )

    def test_pyloudnorm_channel_policy(self) -> None:
        self.assertIsNone(pyloudnorm_channel_error(1, "mono"))
        self.assertIsNone(pyloudnorm_channel_error(2, "stereo"))
        self.assertIsNone(pyloudnorm_channel_error(3, "3.0"))
        self.assertIsNone(pyloudnorm_channel_error(5, "5.0(side)"))
        surround = pyloudnorm_channel_error(6, "5.1")
        self.assertIsNotNone(surround)
        assert surround is not None
        self.assertEqual(surround, "unsupported layout")
        quad = pyloudnorm_channel_error(4, "quad")
        self.assertIsNotNone(quad)


class PcmCodecFromStreamTests(unittest.TestCase):
    def test_prefers_codec_name_with_container_endian(self) -> None:
        self.assertEqual(
            pcm_codec_from_stream(".wav", {"codec_name": "pcm_s16le"}),
            "pcm_s16le",
        )
        self.assertEqual(
            pcm_codec_from_stream(".aiff", {"codec_name": "pcm_s16le"}),
            "pcm_s16be",
        )
        self.assertEqual(
            pcm_codec_from_stream(".wav", {"codec_name": "pcm_s24be"}),
            "pcm_s24le",
        )

    def test_maps_sample_fmt_and_24bit_s32(self) -> None:
        self.assertEqual(
            pcm_codec_from_stream(".wav", {"sample_fmt": "s16"}),
            "pcm_s16le",
        )
        self.assertEqual(
            pcm_codec_from_stream(
                ".wav",
                {"sample_fmt": "s32", "bits_per_raw_sample": "24"},
            ),
            "pcm_s24le",
        )
        self.assertEqual(
            pcm_codec_from_stream(".aif", {"sample_fmt": "flt"}),
            "pcm_f32be",
        )
        self.assertEqual(
            pcm_codec_from_stream(".wav", {}),
            "pcm_s24le",
        )


class ValidateLinearPcmTests(unittest.TestCase):
    def test_rejected_extension_message(self) -> None:
        err = validate_linear_pcm(Path("sample.mp3"))
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn(".mp3", err)
        self.assertIn("unsupported format", err)


def _generate_silence(dst: Path, *, duration: float = 3.0) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = require_ffmpeg()
    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostats",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=mono",
            "-t",
            str(duration),
            "-c:a",
            "pcm_s16le",
            str(dst),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not dst.is_file():
        detail = (result.stderr or result.stdout or f"exit {result.returncode}").strip()[-500:]
        raise RuntimeError(f"無音 WAV の生成に失敗しました: {detail}")


def _write_targets_csv(path: Path, targets: dict[str, float]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_csv(
        path,
        [
            {
                "filename": name,
                "integrated_lufs": value,
                "status": "ok",
                "error": "",
            }
            for name, value in targets.items()
        ],
    )
    return path


def _rows_by_filename(
    csv_path: Path,
    fieldnames: list[str] | None = None,
    *,
    filename_key: str = "filename",
) -> dict[str, dict[str, str]]:
    expected = list(fieldnames) if fieldnames is not None else list(CSV_FIELDNAMES)
    with csv_path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == expected
        return {row[filename_key]: row for row in reader}


class CsvFilenameHelperTests(unittest.TestCase):
    def test_csv_filename_uses_stem(self) -> None:
        self.assertEqual(csv_filename(Path("loud.wav")), "loud")
        self.assertEqual(csv_filename(Path("tone.mp3")), "tone")
        self.assertEqual(csv_filename(Path("foo.bar.aiff")), "foo.bar")

    def test_csv_filename_key_strips_known_audio_extensions(self) -> None:
        self.assertEqual(csv_filename_key("loud.wav"), "loud")
        self.assertEqual(csv_filename_key("loud"), "loud")
        self.assertEqual(csv_filename_key("tone.mp3"), "tone")
        self.assertEqual(csv_filename_key("notes.txt"), "notes.txt")


class LoadTargetsCsvTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.csv_path = WORK_ROOT / "targets.csv"

    def tearDown(self) -> None:
        _clean_work_root()

    def test_loads_ok_rows_and_skips_errors(self) -> None:
        write_csv(
            self.csv_path,
            [
                {
                    "filename": "keep.wav",
                    "integrated_lufs": -18.5,
                    "status": "ok",
                    "error": "",
                },
                {
                    "filename": "bad.wav",
                    "integrated_lufs": "",
                    "status": "error",
                    "error": "measure failed",
                },
            ],
        )
        targets = load_targets_csv(self.csv_path)
        self.assertEqual(targets, {"keep": -18.5})

    def test_rejects_duplicate_filenames(self) -> None:
        write_csv(
            self.csv_path,
            [
                {
                    "filename": "dup.wav",
                    "integrated_lufs": -23.0,
                    "status": "ok",
                    "error": "",
                },
                {
                    "filename": "dup.wav",
                    "integrated_lufs": -18.0,
                    "status": "ok",
                    "error": "",
                },
            ],
        )
        with self.assertRaises(SystemExit) as ctx:
            load_targets_csv(self.csv_path)
        self.assertIn("同じファイル名", str(ctx.exception))

    def test_loads_stem_without_extension(self) -> None:
        write_csv(
            self.csv_path,
            [
                {
                    "filename": "keep",
                    "integrated_lufs": -18.5,
                    "status": "ok",
                    "error": "",
                }
            ],
        )
        targets = load_targets_csv(self.csv_path)
        self.assertEqual(targets, {"keep": -18.5})

    def test_rejects_duplicate_stems_with_different_extensions(self) -> None:
        write_csv(
            self.csv_path,
            [
                {
                    "filename": "dup.wav",
                    "integrated_lufs": -23.0,
                    "status": "ok",
                    "error": "",
                },
                {
                    "filename": "dup.aiff",
                    "integrated_lufs": -18.0,
                    "status": "ok",
                    "error": "",
                },
            ],
        )
        with self.assertRaises(SystemExit) as ctx:
            load_targets_csv(self.csv_path)
        self.assertIn("同じファイル名", str(ctx.exception))

    def test_missing_file(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            load_targets_csv(self.csv_path)
        self.assertIn("見つかりません", str(ctx.exception))

    def test_reads_remapped_column_names(self) -> None:
        write_csv(
            self.csv_path,
            [
                {
                    "filename": "keep.wav",
                    "integrated_lufs": -18.5,
                    "status": "ok",
                    "error": "",
                }
            ],
            column_map={"filename": "ファイル名", "integrated_lufs": "目標LUFS"},
        )
        targets = load_targets_csv(
            self.csv_path,
            column_map={"filename": "ファイル名", "integrated_lufs": "目標LUFS"},
        )
        self.assertEqual(targets, {"keep": -18.5})

    def test_accepts_rows_when_status_column_is_absent(self) -> None:
        self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        with self.csv_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=["filename", "integrated_lufs"])
            writer.writeheader()
            writer.writerow({"filename": "keep.wav", "integrated_lufs": "-23.0"})
        targets = load_targets_csv(self.csv_path)
        self.assertEqual(targets, {"keep": -23.0})

    def test_skips_non_ok_when_status_column_is_remapped(self) -> None:
        write_csv(
            self.csv_path,
            [
                {
                    "filename": "keep.wav",
                    "integrated_lufs": -18.5,
                    "status": "ok",
                    "error": "",
                },
                {
                    "filename": "bad.wav",
                    "integrated_lufs": -12.0,
                    "status": "error",
                    "error": "measure failed",
                },
            ],
            column_map={"status": "状態"},
        )
        targets = load_targets_csv(self.csv_path, column_map={"status": "状態"})
        self.assertEqual(targets, {"keep": -18.5})


class FormatGainDbTests(unittest.TestCase):
    def test_truncates_toward_zero_to_one_decimal(self) -> None:
        self.assertEqual(format_gain_db(1.29), "1.2")
        self.assertEqual(format_gain_db(-4.69), "-4.6")
        self.assertEqual(format_gain_db(1.99), "1.9")
        self.assertEqual(format_gain_db(-1.99), "-1.9")

    def test_keeps_values_already_at_one_decimal(self) -> None:
        self.assertEqual(format_gain_db(1.5), "1.5")
        self.assertEqual(format_gain_db(-2.0), "-2.0")
        self.assertEqual(format_gain_db(0.0), "0.0")


class ParseColumnMapTests(unittest.TestCase):
    def test_parses_pairs_and_strips_whitespace(self) -> None:
        mapping = parse_column_map(
            ["filename=ファイル名", " integrated_lufs = LUFS "],
            CSV_FIELDNAMES,
        )
        self.assertEqual(
            mapping,
            {"filename": "ファイル名", "integrated_lufs": "LUFS"},
        )

    def test_empty_pairs_returns_empty_map(self) -> None:
        self.assertEqual(parse_column_map([], CSV_FIELDNAMES), {})

    def test_rejects_missing_equals(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            parse_column_map(["filename"], CSV_FIELDNAMES)
        self.assertIn("内部名=CSV列名", str(ctx.exception))

    def test_rejects_unknown_internal_name(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            parse_column_map(["target_lufs=目標"], CSV_FIELDNAMES)
        self.assertIn("不明な列名", str(ctx.exception))

    def test_rejects_duplicate_internal_name(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            parse_column_map(
                ["filename=A", "filename=B"],
                CSV_FIELDNAMES,
            )
        self.assertIn("同じ列が複数", str(ctx.exception))

    def test_rejects_duplicate_csv_names(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            parse_column_map(
                ["filename=同じ", "status=同じ"],
                CSV_FIELDNAMES,
            )
        self.assertIn("同じ CSV 列名", str(ctx.exception))

    def test_rejects_collision_with_unmapped_name(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            parse_column_map(["filename=status"], CSV_FIELDNAMES)
        self.assertIn("同じ CSV 列名", str(ctx.exception))

    def test_normalize_keys_accept_input_and_target_columns(self) -> None:
        mapping = parse_column_map(
            ["integrated_lufs=目標LUFS", "input_lufs=入力LUFS"],
            NORMALIZE_COLUMN_KEYS,
        )
        self.assertEqual(
            mapping,
            {"integrated_lufs": "目標LUFS", "input_lufs": "入力LUFS"},
        )


class WriteCsvColumnMapTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.csv_path = WORK_ROOT / "mapped.csv"

    def tearDown(self) -> None:
        _clean_work_root()

    def test_writes_mapped_headers_from_internal_keys(self) -> None:
        column_map = {"filename": "ファイル名", "integrated_lufs": "LUFS"}
        write_csv(
            self.csv_path,
            [
                {
                    "filename": "a",
                    "integrated_lufs": -23.0,
                    "status": "ok",
                    "error": "",
                }
            ],
            column_map=column_map,
        )
        expected = mapped_fieldnames(CSV_FIELDNAMES, column_map)
        with self.csv_path.open(newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            self.assertEqual(reader.fieldnames, expected)
            rows = list(reader)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ファイル名"], "a")
        self.assertEqual(rows[0]["LUFS"], "-23.0")
        self.assertEqual(rows[0]["status"], "ok")
        self.assertNotIn("filename", rows[0])



@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
class MeasureNormalizeIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.input_dir = WORK_ROOT / "input"
        self.measure_out = WORK_ROOT / "measure_out"
        self.normalize_out = WORK_ROOT / "normalize_out"
        self.remeasure_out = WORK_ROOT / "remeasure_out"
        self.loud_wav = self.input_dir / "loud.wav"
        self.quiet_wav = self.input_dir / "quiet.wav"

        _generate_sine(self.loud_wav, volume_db=6.0)
        _generate_sine(self.quiet_wav, volume_db=-36.0)

    def tearDown(self) -> None:
        _clean_work_root()

    def test_measure_csv_and_normalize_to_target(self) -> None:
        measure_csv = self.measure_out / "loudbatch.csv"
        rows = measure_directory(self.input_dir, measure_csv)
        self.assertTrue(measure_csv.is_file())
        self.assertEqual(len(rows), 2)

        by_name = _rows_by_filename(measure_csv)
        self.assertEqual(set(by_name), {"loud", "quiet"})

        loud = by_name["loud"]
        quiet = by_name["quiet"]
        self.assertEqual(loud["status"], "ok")
        self.assertEqual(quiet["status"], "ok")

        self.assertRegex(loud["integrated_lufs"], r"^-?\d+\.\d$")
        self.assertRegex(quiet["integrated_lufs"], r"^-?\d+\.\d$")
        loud_i = float(loud["integrated_lufs"])
        quiet_i = float(quiet["integrated_lufs"])
        self.assertGreater(loud_i, TARGET_I, msg=f"loud I={loud_i}")
        self.assertLess(quiet_i, TARGET_I, msg=f"quiet I={quiet_i}")

        normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=_write_targets_csv(
                WORK_ROOT / "targets.csv",
                {"loud": TARGET_I, "quiet": TARGET_I},
            ),
            reference_dir=self.input_dir,
        )
        self.assertTrue((self.normalize_out / "loud.wav").is_file())
        self.assertTrue((self.normalize_out / "quiet.wav").is_file())
        normalize_csv = self.normalize_out / "loudbatch_normalize.csv"
        self.assertTrue(normalize_csv.is_file())
        norm_by_name = _rows_by_filename(
            normalize_csv,
            fieldnames=list(NORMALIZE_CSV_FIELDNAMES),
        )
        self.assertEqual(norm_by_name["loud"]["sample_peak_status"], "")
        self.assertEqual(norm_by_name["loud"]["true_peak_status"], "")
        self.assertEqual(norm_by_name["loud"]["duration_status"], "")
        self.assertRegex(norm_by_name["loud"]["reference_duration"], r"^\d+\.\d{3}$")
        self.assertRegex(norm_by_name["loud"]["output_duration"], r"^\d+\.\d{3}$")
        self.assertEqual(norm_by_name["quiet"]["duration_status"], "")
        self.assertEqual(
            norm_by_name["quiet"]["reference_duration"],
            norm_by_name["quiet"]["output_duration"],
        )
        self.assertRegex(norm_by_name["loud"]["input_lufs"], r"^-?\d+\.\d$")
        self.assertRegex(norm_by_name["loud"]["gain_db"], r"^-?\d+\.\d$")
        self.assertNotEqual(float(norm_by_name["loud"]["input_lufs"]), TARGET_I)
        self.assertEqual(float(norm_by_name["loud"]["target_lufs"]), TARGET_I)

        remeasure_csv = self.remeasure_out / "loudbatch.csv"
        rem_rows = measure_directory(self.normalize_out, remeasure_csv)
        self.assertEqual(len(rem_rows), 2)
        rem_by_name = _rows_by_filename(remeasure_csv)

        for name in ("loud", "quiet"):
            row = rem_by_name[name]
            self.assertEqual(row["status"], "ok", msg=row.get("error", ""))
            integrated = float(row["integrated_lufs"])
            self.assertLessEqual(
                abs(integrated - TARGET_I),
                TOLERANCE_LU,
                msg=f"{name} I={integrated} (target {TARGET_I} ± {TOLERANCE_LU})",
            )


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
class ColumnMapDirectoryTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.input_dir = WORK_ROOT / "input"
        self.measure_out = WORK_ROOT / "measure_out"
        self.normalize_out = WORK_ROOT / "normalize_out"
        _generate_sine(self.input_dir / "tone.wav", volume_db=-6.0)

    def tearDown(self) -> None:
        _clean_work_root()

    def test_measure_and_normalize_use_column_map_headers(self) -> None:
        measure_map = {"filename": "ファイル名", "integrated_lufs": "LUFS"}
        measure_csv = self.measure_out / "loudbatch.csv"
        measure_directory(
            self.input_dir,
            measure_csv,
            column_map=measure_map,
        )
        measure_headers = mapped_fieldnames(CSV_FIELDNAMES, measure_map)
        by_name = _rows_by_filename(
            measure_csv,
            fieldnames=measure_headers,
            filename_key="ファイル名",
        )
        self.assertIn("tone", by_name)
        self.assertEqual(by_name["tone"]["status"], "ok")
        self.assertRegex(by_name["tone"]["LUFS"], r"^-?\d+\.\d$")

        normalize_map = {
            "filename": "ファイル名",
            "integrated_lufs": "LUFS",
            "input_lufs": "入力LUFS",
            "target_lufs": "目標LUFS",
        }
        targets_csv = WORK_ROOT / "targets.csv"
        write_csv(
            targets_csv,
            [
                {
                    "filename": "tone",
                    "integrated_lufs": TARGET_I,
                    "status": "ok",
                    "error": "",
                }
            ],
            column_map={"filename": "ファイル名", "integrated_lufs": "LUFS"},
        )
        normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=targets_csv,
            column_map=normalize_map,
        )
        self.assertTrue((self.normalize_out / "tone.wav").is_file())
        normalize_csv = self.normalize_out / "loudbatch_normalize.csv"
        norm_by_name = _rows_by_filename(
            normalize_csv,
            fieldnames=mapped_fieldnames(NORMALIZE_CSV_FIELDNAMES, normalize_map),
            filename_key="ファイル名",
        )
        row = norm_by_name["tone"]
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["reference_duration"], "")
        self.assertEqual(row["output_duration"], "")
        self.assertEqual(row["duration_status"], "")
        self.assertEqual(float(row["目標LUFS"]), TARGET_I)
        self.assertRegex(row["入力LUFS"], r"^-?\d+\.\d$")
        self.assertNotIn("LUFS", row)


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
class NormalizeToMeasureCsvTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.reference_dir = WORK_ROOT / "reference"
        self.input_dir = WORK_ROOT / "processed"
        self.measure_out = WORK_ROOT / "reference_measure_out"
        self.normalize_out = WORK_ROOT / "match_normalize_out"
        self.remeasure_out = WORK_ROOT / "match_remeasure_out"
        _generate_sine(self.reference_dir / "loud.wav", volume_db=6.0)
        _generate_sine(self.reference_dir / "quiet.wav", volume_db=-36.0)
        _generate_sine(self.input_dir / "loud.wav", volume_db=-12.0)
        _generate_sine(self.input_dir / "quiet.wav", volume_db=-6.0)

    def tearDown(self) -> None:
        _clean_work_root()

    def test_normalize_matches_measured_reference_values(self) -> None:
        measure_csv = self.measure_out / "loudbatch.csv"
        measure_directory(self.reference_dir, measure_csv)
        ref_by_name = _rows_by_filename(measure_csv)

        normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=measure_csv,
            reference_dir=self.reference_dir,
        )
        self.assertTrue((self.normalize_out / "loud.wav").is_file())
        self.assertTrue((self.normalize_out / "quiet.wav").is_file())

        normalize_csv = self.normalize_out / "loudbatch_normalize.csv"
        norm_by_name = _rows_by_filename(
            normalize_csv,
            fieldnames=list(NORMALIZE_CSV_FIELDNAMES),
        )
        self.assertEqual(
            float(norm_by_name["loud"]["target_lufs"]),
            float(ref_by_name["loud"]["integrated_lufs"]),
        )
        self.assertEqual(
            float(norm_by_name["quiet"]["target_lufs"]),
            float(ref_by_name["quiet"]["integrated_lufs"]),
        )

        rem_csv = self.remeasure_out / "loudbatch.csv"
        measure_directory(self.normalize_out, rem_csv)
        rem_by_name = _rows_by_filename(rem_csv)
        for name in ("loud", "quiet"):
            target = float(ref_by_name[name]["integrated_lufs"])
            integrated = float(rem_by_name[name]["integrated_lufs"])
            self.assertLessEqual(
                abs(integrated - target),
                TOLERANCE_LU,
                msg=f"{name} I={integrated} (target {target} ± {TOLERANCE_LU})",
            )


class MissingCsvTargetTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.input_dir = WORK_ROOT / "missing_target_input"
        self.normalize_out = WORK_ROOT / "missing_target_out"
        self.input_dir.mkdir(parents=True)
        (self.input_dir / "tone.wav").write_bytes(b"not a wav file")

    def tearDown(self) -> None:
        _clean_work_root()

    def test_normalize_errors_when_filename_missing_from_csv(self) -> None:
        csv_path = _write_targets_csv(
            WORK_ROOT / "other.csv",
            {"other": TARGET_I},
        )
        rows = normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=csv_path,
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["filename"], "tone")
        self.assertEqual(rows[0]["status"], "error")
        self.assertIn("missing target", str(rows[0]["error"]))
        self.assertEqual(rows[0]["reference_duration"], "")
        self.assertEqual(rows[0]["output_duration"], "")
        self.assertEqual(rows[0]["duration_status"], "")
        self.assertFalse((self.normalize_out / "tone.wav").exists())


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
class PreservePcmFormatTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.input_dir = WORK_ROOT / "pcm_input"
        self.normalize_out = WORK_ROOT / "pcm_normalize_out"

    def tearDown(self) -> None:
        _clean_work_root()

    def test_normalize_preserves_wav_pcm_codecs(self) -> None:
        cases = {
            "s16.wav": "pcm_s16le",
            "s24.wav": "pcm_s24le",
            "f32.wav": "pcm_f32le",
        }
        for name, codec in cases.items():
            _generate_sine(self.input_dir / name, volume_db=-6.0, codec=codec)

        normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=_write_targets_csv(
                WORK_ROOT / "pcm_targets.csv",
                {csv_filename(Path(name)): TARGET_I for name in cases},
            ),
        )

        for name, codec in cases.items():
            src = probe_audio_stream(self.input_dir / name)
            dst = probe_audio_stream(self.normalize_out / name)
            self.assertIsNotNone(src)
            self.assertIsNotNone(dst)
            assert src is not None and dst is not None
            self.assertEqual(src.get("codec_name"), codec)
            self.assertEqual(dst.get("codec_name"), codec)
            self.assertEqual(dst.get("sample_fmt"), src.get("sample_fmt"))
            self.assertEqual(dst.get("sample_rate"), src.get("sample_rate"))
            self.assertEqual(dst.get("channels"), src.get("channels"))


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
class CompressedFormatRejectionTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.input_dir = WORK_ROOT / "compressed_input"
        self.measure_out = WORK_ROOT / "compressed_measure_out"
        self.normalize_out = WORK_ROOT / "compressed_normalize_out"
        self.mp3_path = self.input_dir / "tone.mp3"
        _generate_sine(self.mp3_path, volume_db=-6.0, codec="libmp3lame")

    def tearDown(self) -> None:
        _clean_work_root()

    def test_measure_and_normalize_reject_mp3(self) -> None:
        measure_csv = self.measure_out / "loudbatch.csv"
        rows = measure_directory(self.input_dir, measure_csv)
        self.assertEqual(len(rows), 1)
        by_name = _rows_by_filename(measure_csv)
        row = by_name["tone"]
        self.assertEqual(row["status"], "error")
        self.assertIn(".mp3", row["error"])
        self.assertEqual(row["integrated_lufs"], "")

        norm_rows = normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=_write_targets_csv(
                WORK_ROOT / "mp3_targets.csv",
                {"tone": TARGET_I},
            ),
        )
        self.assertEqual(len(norm_rows), 1)
        norm = norm_rows[0]
        self.assertEqual(norm["filename"], "tone")
        self.assertEqual(norm["status"], "error")
        self.assertIn(".mp3", str(norm["error"]))
        self.assertFalse((self.normalize_out / "tone.mp3").exists())


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
class MeasureNormalizeFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.input_dir = WORK_ROOT / "fail_input"
        self.measure_out = WORK_ROOT / "fail_measure_out"
        self.normalize_out = WORK_ROOT / "fail_normalize_out"
        self.bad_wav = self.input_dir / "bad.wav"

        self.input_dir.mkdir(parents=True)
        self.bad_wav.write_bytes(b"not a wav file")

    def tearDown(self) -> None:
        _clean_work_root()

    def test_measure_and_normalize_fail_on_corrupt_wav(self) -> None:
        measure_csv = self.measure_out / "loudbatch.csv"
        rows = measure_directory(self.input_dir, measure_csv)
        self.assertTrue(measure_csv.is_file())
        self.assertEqual(len(rows), 1)

        by_name = _rows_by_filename(measure_csv)
        bad = by_name["bad"]
        self.assertEqual(bad["status"], "error")
        self.assertTrue(bad["error"])
        self.assertEqual(bad["integrated_lufs"], "")

        norm_rows = normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=_write_targets_csv(
                WORK_ROOT / "bad_targets.csv",
                {"bad": TARGET_I},
            ),
        )
        self.assertEqual(len(norm_rows), 1)
        norm = norm_rows[0]
        self.assertEqual(norm["filename"], "bad")
        self.assertEqual(norm["status"], "error")
        self.assertTrue(norm["error"])
        self.assertFalse((self.normalize_out / "bad.wav").exists())


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
class SilenceNormalizeFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.input_dir = WORK_ROOT / "silence_input"
        self.normalize_out = WORK_ROOT / "silence_normalize_out"
        self.silence_wav = self.input_dir / "silence.wav"
        _generate_silence(self.silence_wav)

    def tearDown(self) -> None:
        _clean_work_root()

    def test_normalize_fails_on_silence(self) -> None:
        norm_rows = normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=_write_targets_csv(
                WORK_ROOT / "silence_targets.csv",
                {"silence": TARGET_I},
            ),
            reference_dir=self.input_dir,
        )
        self.assertEqual(len(norm_rows), 1)
        norm = norm_rows[0]
        self.assertEqual(norm["filename"], "silence")
        self.assertEqual(norm["status"], "error")
        self.assertTrue(norm["error"])
        self.assertEqual(norm["output_duration"], "")
        self.assertEqual(norm["duration_status"], "")
        self.assertRegex(str(norm["reference_duration"]), r"^\d+\.\d{3}$")
        self.assertFalse((self.normalize_out / "silence.wav").exists())


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
class PeakOverCsvTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.input_dir = WORK_ROOT / "peak_input"
        self.normalize_out = WORK_ROOT / "peak_normalize_out"
        self.quiet_wav = self.input_dir / "quiet.wav"
        _generate_sine(self.quiet_wav, volume_db=-36.0)

    def tearDown(self) -> None:
        _clean_work_root()

    def test_boost_sets_peak_over_flags_but_still_writes(self) -> None:
        # Large boost so predicted peaks exceed 0 while still writing output.
        boost_target = 0.0
        rows = normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=_write_targets_csv(
                WORK_ROOT / "peak_targets.csv",
                {"quiet": boost_target},
            ),
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "ok")
        self.assertTrue((self.normalize_out / "quiet.wav").is_file())

        normalize_csv = self.normalize_out / "loudbatch_normalize.csv"
        self.assertTrue(normalize_csv.is_file())
        by_name = _rows_by_filename(
            normalize_csv,
            fieldnames=list(NORMALIZE_CSV_FIELDNAMES),
        )
        row = by_name["quiet"]
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["sample_peak_status"], "over")
        self.assertEqual(row["true_peak_status"], "over")


class DurationFromStreamTests(unittest.TestCase):
    def test_prefers_duration_field(self) -> None:
        self.assertEqual(duration_from_stream({"duration": "0.286417"}), 0.286417)

    def test_falls_back_to_samples_over_rate(self) -> None:
        self.assertAlmostEqual(
            duration_from_stream({"nb_samples": "13748", "sample_rate": "48000"}),
            13748 / 48000,
        )

    def test_returns_none_when_missing(self) -> None:
        self.assertIsNone(duration_from_stream({}))
        self.assertIsNone(duration_from_stream({"duration": "N/A"}))


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
class ShortFilePadMeasureTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.input_dir = WORK_ROOT / "short_input"
        self.measure_out = WORK_ROOT / "short_measure_out"
        self.normalize_out = WORK_ROOT / "short_normalize_out"
        self.short_wav = self.input_dir / "click.wav"
        _generate_sine(self.short_wav, volume_db=-6.0, duration=0.2)

    def tearDown(self) -> None:
        _clean_work_root()

    def test_measure_and_normalize_short_sine(self) -> None:
        self.assertIn("apad=whole_dur=0.5", ebur128_filter(self.short_wav))
        long_wav = WORK_ROOT / "long.wav"
        _generate_sine(long_wav, volume_db=-6.0, duration=3.0)
        self.assertEqual(ebur128_filter(long_wav), "ebur128=peak=true")

        measure_csv = self.measure_out / "loudbatch.csv"
        rows = measure_directory(self.input_dir, measure_csv)
        self.assertEqual(len(rows), 1)
        by_name = _rows_by_filename(measure_csv)
        row = by_name["click"]
        self.assertEqual(row["status"], "ok")
        self.assertRegex(row["integrated_lufs"], r"^-?\d+\.\d$")
        integrated = float(row["integrated_lufs"])
        self.assertGreater(integrated, -70.0)
        self.assertTrue(math.isfinite(integrated))

        measured = measure_file(self.short_wav)
        self.assertEqual(measured["status"], "ok")

        normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=_write_targets_csv(
                WORK_ROOT / "short_targets.csv",
                {"click": TARGET_I},
            ),
            reference_dir=self.input_dir,
        )
        dst = self.normalize_out / "click.wav"
        self.assertTrue(dst.is_file())
        normalize_csv = self.normalize_out / "loudbatch_normalize.csv"
        short_row = _rows_by_filename(
            normalize_csv,
            fieldnames=list(NORMALIZE_CSV_FIELDNAMES),
        )["click"]
        self.assertEqual(short_row["duration_status"], "")
        self.assertRegex(short_row["reference_duration"], r"^\d+\.\d{3}$")
        self.assertEqual(short_row["reference_duration"], short_row["output_duration"])
        src_stream = probe_audio_stream(self.short_wav)
        dst_stream = probe_audio_stream(dst)
        self.assertIsNotNone(src_stream)
        self.assertIsNotNone(dst_stream)
        assert src_stream is not None and dst_stream is not None
        self.assertAlmostEqual(
            float(src_stream["duration"]),
            0.2,
            places=2,
        )
        self.assertAlmostEqual(
            float(dst_stream["duration"]),
            float(src_stream["duration"]),
            places=2,
        )

        rem = measure_file(dst)
        self.assertEqual(rem["status"], "ok")
        self.assertLessEqual(
            abs(float(str(rem["integrated_lufs"])) - TARGET_I),
            TOLERANCE_LU,
            msg=f"short I={rem['integrated_lufs']} (target {TARGET_I} ± {TOLERANCE_LU})",
        )


class PeakStatusHelperTests(unittest.TestCase):
    def test_unmeasured_over_and_clear(self) -> None:
        self.assertEqual(_peak_status(None), "unknown")
        self.assertEqual(_peak_status(float("nan")), "unknown")
        self.assertEqual(_peak_status(0.1), "over")
        self.assertEqual(_peak_status(0.0), "")
        self.assertEqual(_peak_status(-1.0), "")


class DurationCompareTests(unittest.TestCase):
    def test_format_duration_uses_three_decimals(self) -> None:
        self.assertEqual(format_duration_seconds(1), "1.000")
        self.assertEqual(format_duration_seconds(0.2), "0.200")
        self.assertEqual(format_duration_seconds(1.2346), "1.235")

    def test_display_seconds_prefer_frames_over_rate(self) -> None:
        seconds = stream_duration_seconds(
            {"sample_rate": "48000", "nb_samples": "24000", "duration": "9"}
        )
        self.assertEqual(seconds, 0.5)
        fallback = stream_duration_seconds({"duration": "1.25"})
        self.assertEqual(fallback, 1.25)

    def test_same_rate_matching_frames(self) -> None:
        src = {"sample_rate": "48000", "nb_samples": "48000"}
        dst = {"sample_rate": "48000", "nb_samples": "48000"}
        self.assertEqual(duration_compare_status(src, dst), "")

    def test_same_rate_one_frame_is_diff_even_when_display_matches(self) -> None:
        src = {"sample_rate": "48000", "nb_samples": "48000"}
        dst = {"sample_rate": "48000", "nb_samples": "48001"}
        self.assertEqual(duration_compare_status(src, dst), "diff")
        src_seconds = stream_duration_seconds(src)
        dst_seconds = stream_duration_seconds(dst)
        self.assertIsNotNone(src_seconds)
        self.assertIsNotNone(dst_seconds)
        assert src_seconds is not None and dst_seconds is not None
        self.assertEqual(format_duration_seconds(src_seconds), "1.000")
        self.assertEqual(format_duration_seconds(dst_seconds), "1.000")

    def test_different_rate_within_one_lower_rate_sample(self) -> None:
        src = {"sample_rate": "48000", "nb_samples": "48000"}
        dst = {"sample_rate": "44100", "nb_samples": "44101"}
        self.assertEqual(duration_compare_status(src, dst), "")

    def test_different_rate_beyond_one_lower_rate_sample(self) -> None:
        src = {"sample_rate": "48000", "nb_samples": "48000"}
        dst = {"sample_rate": "44100", "nb_samples": "44102"}
        self.assertEqual(duration_compare_status(src, dst), "diff")

    def test_different_rate_falls_back_to_duration_when_frames_missing(self) -> None:
        src = {"sample_rate": "48000", "duration": "1.0"}
        same = {"sample_rate": "44100", "duration": "1.0"}
        longer = {"sample_rate": "44100", "duration": "1.001"}
        self.assertEqual(duration_compare_status(src, same), "")
        self.assertEqual(duration_compare_status(src, longer), "diff")

    def test_duration_ts_counts_as_frames_when_time_base_matches(self) -> None:
        src = {
            "sample_rate": "44100",
            "duration_ts": 8820,
            "time_base": "1/44100",
            "duration": "0.200000",
        }
        one_more = {**src, "duration_ts": 8821}
        self.assertEqual(frame_count_from_stream(src), 8820)
        self.assertEqual(
            frame_count_from_stream({"sample_rate": "44100", "nb_frames": "8820"}),
            8820,
        )
        self.assertEqual(duration_compare_status(src, src), "")
        self.assertEqual(duration_compare_status(src, one_more), "diff")
        src_seconds = stream_duration_seconds(src)
        dst_seconds = stream_duration_seconds(one_more)
        self.assertIsNotNone(src_seconds)
        self.assertIsNotNone(dst_seconds)
        assert src_seconds is not None and dst_seconds is not None
        self.assertEqual(format_duration_seconds(src_seconds), "0.200")
        self.assertEqual(format_duration_seconds(dst_seconds), "0.200")
        self.assertIsNone(
            frame_count_from_stream(
                {
                    "sample_rate": "48000",
                    "duration_ts": "1",
                    "time_base": "1/44100",
                }
            )
        )

    def test_same_rate_missing_frames_is_unknown(self) -> None:
        src = {"sample_rate": "48000", "duration": "1.0"}
        dst = {"sample_rate": "48000", "duration": "1.0"}
        self.assertEqual(duration_compare_status(src, dst), "unknown")
        self.assertEqual(
            duration_compare_status(None, {"sample_rate": "48000", "nb_samples": "1"}),
            "unknown",
        )


class KeptRootOutputDirTests(unittest.TestCase):
    def test_nests_input_basename_under_output(self) -> None:
        output_dir = Path("/tmp/out")
        input_dir = Path("/tmp/audio_dir")
        self.assertEqual(
            kept_root_output_dir(output_dir, input_dir, keep_root=False),
            output_dir,
        )
        self.assertEqual(
            kept_root_output_dir(output_dir, input_dir, keep_root=True),
            output_dir / "audio_dir",
        )

    def test_resolves_dot_input_name(self) -> None:
        dest = kept_root_output_dir(Path("/tmp/out"), Path("."), keep_root=True)
        self.assertEqual(dest, Path("/tmp/out") / Path(".").resolve().name)

    def test_rejects_when_keep_root_dest_is_input(self) -> None:
        _clean_work_root()
        input_dir = WORK_ROOT / "show"
        input_dir.mkdir(parents=True)
        try:
            with self.assertRaises(SystemExit) as ctx:
                normalize_directory(
                    input_dir,
                    WORK_ROOT,
                    csv_path=WORK_ROOT / "missing.csv",
                    keep_root=True,
                )
            self.assertIn("入力フォルダと別", str(ctx.exception))
        finally:
            _clean_work_root()


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
class KeepRootNormalizeTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.input_dir = WORK_ROOT / "show"
        self.normalize_out = WORK_ROOT / "normalize_out"
        _generate_sine(self.input_dir / "a.wav", volume_db=-12.0, duration=0.5)
        _generate_sine(
            self.input_dir / "session1" / "b.wav",
            volume_db=-18.0,
            duration=0.5,
        )

    def tearDown(self) -> None:
        _clean_work_root()

    def test_keep_root_nests_relative_paths_under_input_name(self) -> None:
        normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=_write_targets_csv(
                WORK_ROOT / "targets.csv",
                {"a": TARGET_I, "b": TARGET_I},
            ),
            recursive=True,
            keep_root=True,
        )
        nested = self.normalize_out / "show"
        self.assertTrue((nested / "a.wav").is_file())
        self.assertTrue((nested / "session1" / "b.wav").is_file())
        self.assertTrue((nested / "loudbatch_normalize.csv").is_file())
        self.assertFalse((self.normalize_out / "a.wav").exists())
        self.assertFalse((self.normalize_out / "loudbatch_normalize.csv").exists())

    def test_without_keep_root_uses_output_root(self) -> None:
        normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=_write_targets_csv(
                WORK_ROOT / "targets.csv",
                {"a": TARGET_I, "b": TARGET_I},
            ),
            recursive=True,
        )
        self.assertTrue((self.normalize_out / "a.wav").is_file())
        self.assertTrue((self.normalize_out / "session1" / "b.wav").is_file())
        self.assertTrue((self.normalize_out / "loudbatch_normalize.csv").is_file())
        self.assertFalse((self.normalize_out / "show").exists())


class ReferenceIndexTests(unittest.TestCase):
    def test_rejects_duplicate_stems(self) -> None:
        _clean_work_root()
        root = WORK_ROOT / "refdup"
        (root / "a").mkdir(parents=True)
        (root / "b").mkdir(parents=True)
        (root / "a" / "tone.wav").write_bytes(b"x")
        (root / "b" / "tone.wav").write_bytes(b"y")
        try:
            with self.assertRaises(SystemExit) as ctx:
                reference_files_by_stem(root, recursive=True)
            self.assertIn("同じファイル名", str(ctx.exception))
        finally:
            _clean_work_root()


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
class ReferenceDurationTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.reference_dir = WORK_ROOT / "level_reference"
        self.input_dir = WORK_ROOT / "level_input"
        self.normalize_out = WORK_ROOT / "level_output"
        _generate_sine(self.reference_dir / "tone.wav", volume_db=-6.0, duration=0.2)
        _generate_sine(self.input_dir / "tone.wav", volume_db=-12.0, duration=1.0)

    def tearDown(self) -> None:
        _clean_work_root()

    def test_compares_reference_length_against_normalized_output(self) -> None:
        rows = normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=_write_targets_csv(
                WORK_ROOT / "level_targets.csv",
                {"tone": TARGET_I},
            ),
            reference_dir=self.reference_dir,
        )
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["reference_duration"], "0.200")
        self.assertEqual(row["output_duration"], "1.000")
        self.assertEqual(row["duration_status"], "diff")

    def test_missing_reference_file_is_unknown(self) -> None:
        _generate_sine(self.input_dir / "other.wav", volume_db=-12.0, duration=1.0)
        rows = normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=_write_targets_csv(
                WORK_ROOT / "level_targets.csv",
                {"tone": TARGET_I, "other": TARGET_I},
            ),
            reference_dir=self.reference_dir,
        )
        by_name = {str(row["filename"]): row for row in rows}
        other = by_name["other"]
        self.assertEqual(other["status"], "ok")
        self.assertEqual(other["reference_duration"], "")
        self.assertEqual(other["duration_status"], "unknown")
        self.assertRegex(str(other["output_duration"]), r"^\d+\.\d{3}$")


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
class DurationDirectoryTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.reference_dir = WORK_ROOT / "duration_reference"
        self.input_dir = WORK_ROOT / "duration_input"
        self.output_dir = WORK_ROOT / "duration_out"
        _generate_sine(self.reference_dir / "tone.wav", volume_db=-6.0, duration=0.2)
        _generate_sine(self.input_dir / "tone.wav", volume_db=-12.0, duration=1.0)
        _generate_sine(self.reference_dir / "match.wav", volume_db=-6.0, duration=1.0)
        _generate_sine(self.input_dir / "match.wav", volume_db=-12.0, duration=1.0)
        _generate_sine(self.input_dir / "other.wav", volume_db=-12.0, duration=1.0)

    def tearDown(self) -> None:
        _clean_work_root()

    def test_compares_lengths_and_writes_csv_without_audio(self) -> None:
        rows = duration_directory(
            self.input_dir,
            self.output_dir,
            reference_dir=self.reference_dir,
        )
        self.assertEqual(len(rows), 3)
        by_name = {str(row["filename"]): row for row in rows}
        self.assertEqual(by_name["tone"]["status"], "ok")
        self.assertEqual(by_name["tone"]["reference_duration"], "0.200")
        self.assertEqual(by_name["tone"]["output_duration"], "1.000")
        self.assertEqual(by_name["tone"]["duration_status"], "diff")
        self.assertEqual(by_name["match"]["status"], "ok")
        self.assertEqual(by_name["match"]["reference_duration"], "1.000")
        self.assertEqual(by_name["match"]["output_duration"], "1.000")
        self.assertEqual(by_name["match"]["duration_status"], "")
        self.assertEqual(by_name["other"]["status"], "ok")
        self.assertEqual(by_name["other"]["reference_duration"], "")
        self.assertEqual(by_name["other"]["duration_status"], "unknown")
        self.assertRegex(str(by_name["other"]["output_duration"]), r"^\d+\.\d{3}$")

        duration_csv = self.output_dir / "loudbatch_duration.csv"
        self.assertTrue(duration_csv.is_file())
        csv_rows = _rows_by_filename(
            duration_csv,
            fieldnames=list(DURATION_CSV_FIELDNAMES),
        )
        self.assertEqual(csv_rows["tone"]["duration_status"], "diff")
        written = [path.name for path in self.output_dir.iterdir()]
        self.assertEqual(written, ["loudbatch_duration.csv"])

    def test_column_map_renames_duration_headers(self) -> None:
        column_map = {"filename": "ファイル名", "duration_status": "長さ"}
        duration_directory(
            self.input_dir,
            self.output_dir,
            reference_dir=self.reference_dir,
            column_map=column_map,
        )
        headers = mapped_fieldnames(DURATION_CSV_FIELDNAMES, column_map)
        by_name = _rows_by_filename(
            self.output_dir / "loudbatch_duration.csv",
            fieldnames=headers,
            filename_key="ファイル名",
        )
        self.assertEqual(by_name["tone"]["長さ"], "diff")
        self.assertEqual(by_name["match"]["長さ"], "")
        self.assertEqual(by_name["other"]["長さ"], "unknown")


def _generate_channels(dst: Path, channels: int) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = require_ffmpeg()
    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostats",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:duration=1",
            "-ac",
            str(channels),
            "-c:a",
            "pcm_s16le",
            str(dst),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not dst.is_file():
        detail = (result.stderr or result.stdout or f"exit {result.returncode}").strip()[-500:]
        raise RuntimeError(f"{channels} ch WAV の生成に失敗しました: {detail}")


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
@unittest.skipUnless(_pyloudnorm_available(), "pyloudnorm がインストールされていません")
class PyloudnormMeterTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.input_dir = WORK_ROOT / "pyln_input"
        self.measure_out = WORK_ROOT / "pyln_measure_out"
        self.normalize_out = WORK_ROOT / "pyln_normalize_out"
        self.remeasure_out = WORK_ROOT / "pyln_remeasure_out"
        self.tone = self.input_dir / "tone.wav"
        _generate_sine(self.tone, volume_db=-6.0)

    def tearDown(self) -> None:
        _clean_work_root()

    def test_integrated_is_close_to_ffmpeg_and_true_peak_still_comes_from_ebur128(self) -> None:
        ffmpeg_row = measure_file(self.tone, meter=METER_FFMPEG)
        pyln_row = measure_file(self.tone, meter=METER_PYLOUDNORM)
        self.assertEqual(ffmpeg_row["status"], "ok", msg=ffmpeg_row.get("error"))
        self.assertEqual(pyln_row["status"], "ok", msg=pyln_row.get("error"))
        ffmpeg_i = float(str(ffmpeg_row["integrated_lufs"]))
        pyln_i = float(str(pyln_row["integrated_lufs"]))
        self.assertLessEqual(
            abs(pyln_i - ffmpeg_i),
            1.0,
            msg=f"pyloudnorm I={pyln_i} ffmpeg I={ffmpeg_i}",
        )
        self.assertNotEqual(pyln_row["true_peak_db"], "")
        self.assertIsInstance(pyln_row["true_peak_db"], float)

    def test_normalize_with_pyloudnorm_hits_target_when_remeasured(self) -> None:
        measure_csv = self.measure_out / "loudbatch.csv"
        measure_directory(
            self.input_dir,
            measure_csv,
            meter=METER_PYLOUDNORM,
        )
        by_name = _rows_by_filename(measure_csv)
        self.assertEqual(by_name["tone"]["status"], "ok")
        self.assertRegex(by_name["tone"]["integrated_lufs"], r"^-?\d+\.\d$")

        normalize_directory(
            self.input_dir,
            self.normalize_out,
            csv_path=_write_targets_csv(WORK_ROOT / "pyln_targets.csv", {"tone": TARGET_I}),
            meter=METER_PYLOUDNORM,
        )
        self.assertTrue((self.normalize_out / "tone.wav").is_file())
        norm = _rows_by_filename(
            self.normalize_out / "loudbatch_normalize.csv",
            fieldnames=list(NORMALIZE_CSV_FIELDNAMES),
        )["tone"]
        self.assertEqual(norm["status"], "ok", msg=norm.get("error"))
        self.assertEqual(norm["true_peak_status"], "")

        rem = measure_file(self.normalize_out / "tone.wav", meter=METER_PYLOUDNORM)
        self.assertEqual(rem["status"], "ok", msg=rem.get("error"))
        self.assertLessEqual(
            abs(float(str(rem["integrated_lufs"])) - TARGET_I),
            TOLERANCE_LU,
            msg=f"I={rem['integrated_lufs']} (target {TARGET_I} ± {TOLERANCE_LU})",
        )

    def test_short_file_and_silence_and_surround(self) -> None:
        short = self.input_dir / "click.wav"
        _generate_sine(short, volume_db=-6.0, duration=0.2)
        short_row = measure_file(short, meter=METER_PYLOUDNORM)
        self.assertEqual(short_row["status"], "ok", msg=short_row.get("error"))
        self.assertGreater(float(str(short_row["integrated_lufs"])), -70.0)

        silence = self.input_dir / "silence.wav"
        _generate_silence(silence, duration=1.0)
        silence_row = measure_file(silence, meter=METER_PYLOUDNORM)
        self.assertEqual(silence_row["status"], "ok", msg=silence_row.get("error"))
        self.assertEqual(silence_row["integrated_lufs"], "-70.0")

        surround = WORK_ROOT / "surround.wav"
        _generate_channels(surround, 6)
        surround_row = measure_file(surround, meter=METER_PYLOUDNORM)
        self.assertEqual(surround_row["status"], "error")
        self.assertIn("unsupported layout", str(surround_row["error"]))
        self.assertEqual(surround_row["integrated_lufs"], "")
        ffmpeg_surround = measure_file(surround, meter=METER_FFMPEG)
        self.assertEqual(ffmpeg_surround["status"], "ok", msg=ffmpeg_surround.get("error"))


@unittest.skipUnless(_ffmpeg_available(), "ffmpeg が PATH 上にありません")
@unittest.skipUnless(_apple_meter_available(), "apple メーターをビルドできません")
class AppleMeterTests(unittest.TestCase):
    def setUp(self) -> None:
        _clean_work_root()
        self.input_dir = WORK_ROOT / "apple_input"
        self.tone = self.input_dir / "tone.wav"
        _generate_sine(self.tone, volume_db=-6.0)

    def tearDown(self) -> None:
        _clean_work_root()

    def test_integrated_is_finite_and_true_peak_comes_from_ebur128(self) -> None:
        ffmpeg_row = measure_file(self.tone, meter=METER_FFMPEG)
        apple_row = measure_file(self.tone, meter=METER_APPLE)
        self.assertEqual(ffmpeg_row["status"], "ok", msg=ffmpeg_row.get("error"))
        self.assertEqual(apple_row["status"], "ok", msg=apple_row.get("error"))
        self.assertRegex(str(apple_row["integrated_lufs"]), r"^-?\d+\.\d$")
        self.assertLessEqual(
            abs(
                float(str(apple_row["integrated_lufs"]))
                - float(str(ffmpeg_row["integrated_lufs"]))
            ),
            TOLERANCE_LU,
            msg=f"apple I={apple_row['integrated_lufs']} ffmpeg I={ffmpeg_row['integrated_lufs']}",
        )
        self.assertNotEqual(apple_row["true_peak_db"], "")
        self.assertIsInstance(apple_row["true_peak_db"], float)

    def test_short_file_is_measured_without_raising(self) -> None:
        short = self.input_dir / "click.wav"
        _generate_sine(short, volume_db=-6.0, duration=0.2)
        row = measure_file(short, meter=METER_APPLE)
        self.assertIn(row["status"], ("ok", "error"))
        if row["status"] == "ok":
            self.assertRegex(str(row["integrated_lufs"]), r"^-?\d+\.\d$")
        else:
            self.assertTrue(row["error"])


if __name__ == "__main__":
    unittest.main()
