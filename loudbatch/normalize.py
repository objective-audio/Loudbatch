"""Loudness normalization via ebur128 measure + linear volume gain."""

from __future__ import annotations

import math
import re
import shutil
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .io_utils import (
    NORMALIZE_CSV_FIELDNAMES,
    csv_filename,
    duration_from_stream,
    format_duration_seconds,
    format_gain_db,
    format_lufs,
    frame_count_from_stream,
    iter_audio_files,
    load_targets_csv,
    print_summary,
    probe_audio_stream,
    relative_under,
    run_ffmpeg,
    sample_rate_hz,
    stream_duration_seconds,
    validate_linear_pcm,
    write_csv,
)
from .measure import METER_FFMPEG, measure_file, resolve_meter

_PCM_BASE_FROM_SAMPLE_FMT = {
    "u8": "pcm_u8",
    "u8p": "pcm_u8",
    "s16": "pcm_s16",
    "s16p": "pcm_s16",
    "s24": "pcm_s24",
    "s32": "pcm_s32",
    "s32p": "pcm_s32",
    "flt": "pcm_f32",
    "fltp": "pcm_f32",
    "dbl": "pcm_f64",
    "dblp": "pcm_f64",
}

_RE_PEAK_LEVEL_DB = re.compile(
    r"Peak level dB:\s*([+-]?\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def _pcm_endian_for_ext(ext: str) -> str:
    if ext in {".aiff", ".aif"}:
        return "be"
    return "le"


def _with_pcm_endian(codec: str, endian: str) -> str:
    if codec == "pcm_u8":
        return codec
    if codec.endswith("le") or codec.endswith("be"):
        return codec[:-2] + endian
    return f"{codec}{endian}"


def pcm_codec_from_stream(ext: str, stream: Mapping[str, Any]) -> str:
    """Pick a PCM encoder that matches the source stream as closely as possible."""
    endian = _pcm_endian_for_ext(ext)
    codec_name = str(stream.get("codec_name") or "")
    if codec_name.startswith("pcm_"):
        return _with_pcm_endian(codec_name, endian)

    sample_fmt = str(stream.get("sample_fmt") or "")
    bits_raw = stream.get("bits_per_raw_sample")
    bits: Optional[int] = None
    if bits_raw not in (None, "", "0", 0):
        try:
            bits = int(bits_raw)
        except (TypeError, ValueError):
            bits = None

    if sample_fmt in {"s32", "s32p"} and bits == 24:
        return _with_pcm_endian("pcm_s24", endian)

    base = _PCM_BASE_FROM_SAMPLE_FMT.get(sample_fmt)
    if base:
        return _with_pcm_endian(base, endian)

    return _with_pcm_endian("pcm_s24", endian)


def output_codec_args(src: Path, stream: Optional[Mapping[str, Any]] = None) -> List[str]:
    """Choose PCM encoder args based on source extension and stream format."""
    ext = src.suffix.lower()
    probed = stream if stream is not None else probe_audio_stream(src)
    if probed:
        return ["-c:a", pcm_codec_from_stream(ext, probed)]
    return ["-c:a", _with_pcm_endian("pcm_s24", _pcm_endian_for_ext(ext))]


def output_encode_args(src: Path) -> List[str]:
    """Encoder args plus sample-rate/channel preservation."""
    stream = probe_audio_stream(src)
    args = output_codec_args(src, stream)
    if not stream:
        return args
    sample_rate = stream.get("sample_rate")
    if sample_rate not in (None, ""):
        args.extend(["-ar", str(sample_rate)])
    channels = stream.get("channels")
    if channels not in (None, ""):
        args.extend(["-ac", str(channels)])
    return args


def measure_sample_peak_db(path: Path) -> Optional[float]:
    """Return overall sample peak level in dBFS via ffmpeg astats."""
    result = run_ffmpeg(
        [
            "-hide_banner",
            "-nostats",
            "-i",
            str(path),
            "-af",
            "astats=measure_perchannel=0",
            "-f",
            "null",
            "-",
        ]
    )
    matches = _RE_PEAK_LEVEL_DB.findall(result.stderr or "")
    if not matches:
        return None
    return float(matches[-1])


def _peak_status(peak_db: Optional[float]) -> str:
    if peak_db is None or not math.isfinite(peak_db):
        return "unknown"
    return "over" if peak_db > 0.0 else ""


def _duration_for_compare(
    stream: Mapping[str, Any],
    frames: Optional[int],
    rate: int,
) -> Optional[Fraction]:
    if frames is not None:
        return Fraction(frames, rate)
    seconds = duration_from_stream(stream)
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return None
    return Fraction(seconds)


def duration_compare_status(
    src: Optional[Mapping[str, Any]],
    dst: Optional[Mapping[str, Any]],
) -> str:
    """Return ``diff`` when lengths differ, ``unknown`` when they cannot be compared."""
    if not src or not dst:
        return "unknown"
    src_rate = sample_rate_hz(src)
    dst_rate = sample_rate_hz(dst)
    if src_rate is None or dst_rate is None:
        return "unknown"
    src_frames = frame_count_from_stream(src)
    dst_frames = frame_count_from_stream(dst)
    if src_rate == dst_rate:
        if src_frames is None or dst_frames is None:
            return "unknown"
        return "diff" if src_frames != dst_frames else ""

    src_sec = _duration_for_compare(src, src_frames, src_rate)
    dst_sec = _duration_for_compare(dst, dst_frames, dst_rate)
    if src_sec is None or dst_sec is None:
        return "unknown"
    # One sample at the lower rate is still the same length.
    limit = Fraction(1, min(src_rate, dst_rate))
    return "diff" if abs(src_sec - dst_sec) > limit else ""


def reference_files_by_stem(directory: Path, *, recursive: bool = False) -> Dict[str, Path]:
    """Map filename stems to audio files in the level-reference folder."""
    found: Dict[str, Path] = {}
    for path in iter_audio_files(directory, recursive=recursive):
        key = csv_filename(path)
        if key in found:
            raise SystemExit(f"基準フォルダに同じファイル名が複数あります: {key}")
        found[key] = path
    return found


def _fill_reference_duration(row: Dict[str, object], src: Path) -> Optional[Mapping[str, Any]]:
    if shutil.which("ffprobe") is None:
        return None
    stream = probe_audio_stream(src)
    if not stream:
        return None
    seconds = stream_duration_seconds(stream)
    if seconds is not None:
        row["reference_duration"] = format_duration_seconds(seconds)
    return stream


def _empty_normalize_row(src: Path) -> Dict[str, object]:
    return {
        "filename": csv_filename(src),
        "status": "error",
        "error": "",
        "input_lufs": "",
        "target_lufs": "",
        "gain_db": "",
        "reference_duration": "",
        "output_duration": "",
        "duration_status": "",
        "sample_peak_status": "",
        "true_peak_status": "",
    }


def normalize_file(
    src: Path,
    dst: Path,
    *,
    target_i: float,
    reference: Optional[Path] = None,
    compare_duration: bool = False,
    meter: str = METER_FFMPEG,
) -> Dict[str, object]:
    row = _empty_normalize_row(src)
    row["target_lufs"] = format_lufs(target_i)
    ref_stream = _fill_reference_duration(row, reference) if reference is not None else None

    pcm_error = validate_linear_pcm(src)
    if pcm_error:
        row["error"] = pcm_error
        return row

    measured = measure_file(src, meter=meter)
    if measured["status"] != "ok":
        row["error"] = str(measured.get("error") or "measure failed")
        return row

    try:
        integrated = float(measured["integrated_lufs"])  # type: ignore[arg-type]
    except (TypeError, ValueError):
        row["error"] = "missing integrated"
        return row

    if not math.isfinite(integrated):
        row["error"] = "nonfinite integrated"
        return row

    # ebur128 absolute gate floor; pure silence typically reports -70.0 LUFS
    if integrated <= -70.0:
        row["error"] = "silent integrated"
        return row

    gain_db = target_i - integrated
    row["input_lufs"] = format_lufs(integrated)
    row["gain_db"] = format_gain_db(gain_db)

    sample_peak_in = measure_sample_peak_db(src)
    true_peak_in: Optional[float] = None
    raw_tp = measured.get("true_peak_db", "")
    if raw_tp not in ("", None):
        try:
            true_peak_in = float(raw_tp)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            true_peak_in = None

    sample_peak_after = (
        sample_peak_in + gain_db if sample_peak_in is not None else None
    )
    true_peak_after = true_peak_in + gain_db if true_peak_in is not None else None

    row["_sample_peak_db"] = "" if sample_peak_after is None else sample_peak_after
    row["_true_peak_db"] = "" if true_peak_after is None else true_peak_after
    row["sample_peak_status"] = _peak_status(sample_peak_after)
    row["true_peak_status"] = _peak_status(true_peak_after)

    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()

    result = run_ffmpeg(
        [
            "-hide_banner",
            "-nostats",
            "-y",
            "-i",
            str(src),
            "-af",
            f"volume={gain_db}dB",
            *output_encode_args(src),
            str(dst),
        ]
    )
    if result.returncode != 0 or not dst.is_file():
        row["error"] = "ffmpeg normalize failed"
        return row

    if compare_duration:
        dst_stream = probe_audio_stream(dst)
        if dst_stream:
            seconds = stream_duration_seconds(dst_stream)
            if seconds is not None:
                row["output_duration"] = format_duration_seconds(seconds)
        row["duration_status"] = duration_compare_status(ref_stream, dst_stream)
    row["status"] = "ok"
    return row


def kept_root_output_dir(
    output_dir: Path,
    input_dir: Path,
    *,
    keep_root: bool,
) -> Path:
    """Return the directory that receives normalize outputs."""
    if not keep_root:
        return output_dir
    name = input_dir.name
    if name in {"", ".", ".."}:
        name = input_dir.resolve().name
    if not name or name in {".", ".."}:
        raise SystemExit("入力フォルダ名を出力に含められません")
    return output_dir / name


def normalize_directory(
    input_dir: Path,
    output_dir: Path,
    *,
    csv_path: Path,
    reference_dir: Optional[Path] = None,
    recursive: bool = False,
    keep_root: bool = False,
    column_map: Optional[Mapping[str, str]] = None,
    meter: str = METER_FFMPEG,
) -> List[Dict[str, object]]:
    meter = resolve_meter(meter)
    dest_dir = kept_root_output_dir(output_dir, input_dir, keep_root=keep_root)
    if dest_dir.resolve() == input_dir.resolve():
        raise SystemExit(
            "出力フォルダは入力フォルダと別にしてください（元ファイルを保持します）"
        )
    targets = load_targets_csv(csv_path, column_map=column_map)
    references = (
        reference_files_by_stem(reference_dir, recursive=recursive)
        if reference_dir is not None
        else {}
    )
    compare_duration = reference_dir is not None
    output_csv = dest_dir / "loudbatch_normalize.csv"
    files = iter_audio_files(input_dir, recursive=recursive)
    if not files:
        print(f"音声ファイルが見つかりません: {input_dir}")
        write_csv(
            output_csv,
            [],
            fieldnames=NORMALIZE_CSV_FIELDNAMES,
            column_map=column_map,
        )
        print_summary("normalize", 0, 0)
        return []

    dest_dir.mkdir(parents=True, exist_ok=True)
    print(f"メーター: {meter}")
    rows: List[Dict[str, object]] = []
    ok = 0
    failed = 0

    for src in files:
        rel = relative_under(input_dir, src)
        dst = (dest_dir / rel).resolve()
        print(f"正規化中: {src.name} → {dst}")
        target_i = targets.get(csv_filename(src))
        reference = references.get(csv_filename(src))
        if target_i is None:
            row = _empty_normalize_row(src)
            row["error"] = "missing target"
            if reference is not None:
                _fill_reference_duration(row, reference)
            rows.append(row)
            failed += 1
            print(f"  失敗: {row['error']}")
            continue
        row = normalize_file(
            src,
            dst,
            target_i=target_i,
            reference=reference,
            compare_duration=compare_duration,
            meter=meter,
        )
        rows.append(row)
        if row["status"] == "ok":
            ok += 1
            print("  完了")
            if row.get("sample_peak_status") == "over":
                print(
                    f"  警告: サンプルピークが 0 dBFS を超えます"
                    f" ({row.get('_sample_peak_db')} dBFS)"
                )
            elif row.get("sample_peak_status") == "unknown":
                print("  警告: サンプルピークを測定できませんでした")
            if row.get("true_peak_status") == "over":
                print(
                    f"  警告: True Peak が 0 dBTP を超えます"
                    f" ({row.get('_true_peak_db')} dBTP)"
                )
            elif row.get("true_peak_status") == "unknown":
                print("  警告: True Peak を測定できませんでした")
            if row.get("duration_status") == "diff":
                print(
                    "  警告: 長さが一致しません"
                    f" (基準 {row.get('reference_duration')} 秒"
                    f" / 出力 {row.get('output_duration')} 秒)"
                )
            elif row.get("duration_status") == "unknown":
                print("  警告: 長さを比較できませんでした")
        else:
            failed += 1
            print(f"  失敗: {row['error']}")

    write_csv(
        output_csv,
        rows,
        fieldnames=NORMALIZE_CSV_FIELDNAMES,
        column_map=column_map,
    )
    print(f"CSV 書き出し: {output_csv}")
    print_summary("normalize", ok, failed)
    return rows
