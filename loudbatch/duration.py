"""Compare audio lengths against a reference folder and write a CSV."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .io_utils import (
    DURATION_CSV_FIELDNAMES,
    csv_filename,
    format_duration_seconds,
    iter_audio_files,
    print_summary,
    probe_audio_stream,
    stream_duration_seconds,
    validate_linear_pcm,
    write_csv,
)
from .normalize import duration_compare_status, reference_files_by_stem


def _empty_duration_row(src: Path) -> Dict[str, object]:
    return {
        "filename": csv_filename(src),
        "status": "error",
        "error": "",
        "reference_duration": "",
        "output_duration": "",
        "duration_status": "",
    }


def _probe_duration(
    path: Path,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Return the audio stream and a 3-decimal second string, if readable."""
    if shutil.which("ffprobe") is None:
        return None, None
    stream = probe_audio_stream(path)
    if not stream:
        return None, None
    seconds = stream_duration_seconds(stream)
    if seconds is None:
        return stream, None
    return stream, format_duration_seconds(seconds)


def compare_duration_file(
    src: Path,
    reference: Optional[Path] = None,
) -> Dict[str, object]:
    """Measure ``src`` and compare it with ``reference`` when one is given."""
    row = _empty_duration_row(src)
    ref_stream: Optional[Dict[str, Any]] = None
    if reference is not None:
        ref_stream, ref_seconds = _probe_duration(reference)
        if ref_seconds is not None:
            row["reference_duration"] = ref_seconds

    pcm_error = validate_linear_pcm(src)
    if pcm_error:
        row["error"] = pcm_error
        return row

    src_stream, src_seconds = _probe_duration(src)
    if src_stream is None or src_seconds is None:
        row["error"] = "duration unavailable"
        return row

    row["output_duration"] = src_seconds
    if reference is None or ref_stream is None:
        row["duration_status"] = "unknown"
    else:
        row["duration_status"] = duration_compare_status(ref_stream, src_stream)
    row["status"] = "ok"
    return row


def duration_directory(
    input_dir: Path,
    output_dir: Path,
    *,
    reference_dir: Path,
    recursive: bool = False,
    column_map: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, object]]:
    """Compare each input file with the same stem in ``reference_dir``."""
    references = reference_files_by_stem(reference_dir, recursive=recursive)
    output_csv = output_dir / "loudbatch_duration.csv"
    files = iter_audio_files(input_dir, recursive=recursive)
    if not files:
        print(f"音声ファイルが見つかりません: {input_dir}")
        write_csv(
            output_csv,
            [],
            fieldnames=DURATION_CSV_FIELDNAMES,
            column_map=column_map,
        )
        print_summary("duration", 0, 0)
        return []

    output_dir.mkdir(parents=True, exist_ok=True)
    rows: List[Dict[str, object]] = []
    ok = 0
    failed = 0

    for src in files:
        print(f"長さを比較中: {src.name}")
        row = compare_duration_file(src, references.get(csv_filename(src)))
        rows.append(row)
        if row["status"] == "ok":
            ok += 1
            print("  完了")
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
        fieldnames=DURATION_CSV_FIELDNAMES,
        column_map=column_map,
    )
    print(f"CSV 書き出し: {output_csv}")
    print_summary("duration", ok, failed)
    return rows
