#!/usr/bin/env python3
"""Generate Edge TTS WAV segments while preserving fixed-timeline semantics."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import tempfile
import threading
import wave
from array import array
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from path_layout import build_job_paths
from providers.tts.edge import DEFAULT_VOICE, EdgeTTSError, EdgeTTSProvider, MAX_RATE_PERCENT


SILENCE_POLICY_VERSION = 1
SILENCE_THRESHOLD_DBFS = -50.0
SILENCE_MIN_SECONDS = 0.08
SILENCE_GUARD_SECONDS = 0.04


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate per-segment WAV files with Edge TTS.")
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--output-dir", default="output")
    parser.add_argument("--voice", default=DEFAULT_VOICE)
    parser.add_argument("--ffmpeg-bin", default="ffmpeg")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--workers", type=int, default=4)
    return parser


def _measure_wav(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as reader:
            sample_rate = reader.getframerate()
            channels, width, frames = (
                reader.getnchannels(), reader.getsampwidth(), reader.getnframes())
            if sample_rate <= 0 or channels <= 0 or width <= 0 or frames <= 0:
                raise EdgeTTSError("Edge audio measurement failed.")
            frame_size = channels * width
            read_frames = 0
            while read_frames < frames:
                data = reader.readframes(min(8192, frames - read_frames))
                if not data or len(data) % frame_size:
                    raise EdgeTTSError("Edge audio measurement failed.")
                read_frames += len(data) // frame_size
            if read_frames != frames:
                raise EdgeTTSError("Edge audio measurement failed.")
            return frames / float(sample_rate)
    except (wave.Error, EOFError, OSError) as exc:
        raise EdgeTTSError("Edge audio measurement failed.") from exc


def _convert_to_wav(source: Path, target: Path, ffmpeg_bin: str) -> None:
    try:
        subprocess.run([ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(source),
                        "-ac", "1", "-ar", "24000", str(target)], check=True)
    except FileNotFoundError as exc:
        raise EdgeTTSError("ffmpeg was not found while normalizing Edge audio.") from exc
    except subprocess.CalledProcessError as exc:
        raise EdgeTTSError("Edge audio could not be normalized to WAV.") from exc


def _trim_edge_silence(path: Path) -> dict[str, float]:
    """Conservatively remove only sustained, very quiet PCM at WAV boundaries."""
    try:
        with wave.open(str(path), "rb") as reader:
            params = reader.getparams()
            frames = reader.readframes(params.nframes)
        if params.sampwidth != 2 or params.nchannels != 1 or params.framerate <= 0:
            raise EdgeTTSError("Edge WAV silence cleanup requires mono 16-bit PCM.")
        samples = array("h")
        samples.frombytes(frames)
        original_frames = len(samples)
        threshold = round(32767 * 10 ** (SILENCE_THRESHOLD_DBFS / 20))
        quiet = lambda value: abs(value) <= threshold
        leading = 0
        while leading < original_frames and quiet(samples[leading]):
            leading += 1
        trailing = original_frames
        while trailing > leading and quiet(samples[trailing - 1]):
            trailing -= 1
        minimum = round(params.framerate * SILENCE_MIN_SECONDS)
        guard = round(params.framerate * SILENCE_GUARD_SECONDS)
        remove_leading = max(0, leading - guard) if leading >= minimum else 0
        trailing_quiet = original_frames - trailing
        remove_trailing = max(0, trailing_quiet - guard) if trailing_quiet >= minimum else 0
        kept = samples[remove_leading : original_frames - remove_trailing]
        if remove_leading or remove_trailing:
            temporary = path.with_suffix(".trim.tmp.wav")
            with wave.open(str(temporary), "wb") as writer:
                writer.setparams(params)
                writer.writeframes(kept.tobytes())
            temporary.replace(path)
        return {
            "original_converted_duration": original_frames / params.framerate,
            "removed_leading_silence": remove_leading / params.framerate,
            "removed_trailing_silence": remove_trailing / params.framerate,
            "final_speech_duration": len(kept) / params.framerate,
        }
    except EdgeTTSError:
        raise
    except (wave.Error, EOFError, OSError) as exc:
        raise EdgeTTSError("Edge WAV silence cleanup failed.") from exc


def _segment_fingerprint(segment: dict, voice: str) -> str:
    payload = {
        "segment": {key: segment.get(key) for key in ("segment_id", "start", "end", "text")},
        "voice": voice,
        "settings": {"max_rate_percent": MAX_RATE_PERCENT,
                     "silence_policy_version": SILENCE_POLICY_VERSION,
                     "silence_threshold_dbfs": SILENCE_THRESHOLD_DBFS,
                     "silence_min_seconds": SILENCE_MIN_SECONDS,
                     "silence_guard_seconds": SILENCE_GUARD_SECONDS},
    }
    return hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
    ) as temporary:
        temporary.write(content)
        temporary.flush()
        os.fsync(temporary.fileno())
        temporary_path = Path(temporary.name)
    try:
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as artifact:
        for block in iter(lambda: artifact.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _cache_matches(manifest: dict, item: dict, segment: dict, voice: str, wav: Path,
                   fingerprint: str | None = None) -> bool:
    if not isinstance(manifest, dict) or not isinstance(item, dict) or not wav.is_file():
        return False
    settings = manifest.get("provider_settings")
    if not (
        manifest.get("tts_provider") == "edge" and manifest.get("voice") == voice
        and isinstance(settings, dict)
        and settings.get("max_rate_percent") == MAX_RATE_PERCENT
        and settings.get("silence_policy_version") == SILENCE_POLICY_VERSION
        and item.get("status") in {"generated", "reused"}
        and item.get("fingerprint") == fingerprint
        and all(item.get(key) == segment.get(key) for key in ("segment_id", "start", "end", "text"))
    ):
        return False
    try:
        if item.get("wav_sha256") != _file_sha256(wav):
            return False
        actual_duration = _measure_wav(wav)
        reported_duration = item.get("final_tts_duration")
        if not isinstance(reported_duration, (int, float)) or reported_duration <= 0:
            return False
        with wave.open(str(wav), "rb") as reader:
            return abs(actual_duration - reported_duration) <= 1 / reader.getframerate() + 1e-6
    except (EdgeTTSError, OSError, wave.Error, EOFError):
        return False


def _target_chars(text: str, available: float, raw_duration: float) -> int:
    if not text or available <= 0 or raw_duration <= 0:
        return 0
    estimate = len(text) * available / raw_duration * 0.9
    return max(1, min(len(text) - 1, math.floor(estimate)))


def _write_retry_artifact(path: Path, items: list[dict]) -> None:
    rows = []
    for item in items:
        if item.get("fit_status") != "ng" or not item.get("translation_retry_required"):
            continue
        available = float(item["available_duration"])
        raw_duration = float(item["raw_tts_duration"])
        text = str(item.get("text", ""))
        rows.append({
            "segment_id": item["segment_id"], "start": item["start"], "end": item["end"],
            "duration": available, "current_text": text,
            "raw_tts_duration": raw_duration,
            "required_speed": round(raw_duration / available, 6) if available > 0 else None,
            "target_chars": _target_chars(text, available, raw_duration),
            "coalesced": bool(item.get("coalesced")),
        })
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                    encoding="utf-8")


def _edge_manifest(job_id: str, voice: str, total: int, items: list[dict]) -> dict:
    generated = sum(item.get("status") == "generated" for item in items)
    reused = sum(item.get("status") == "reused" for item in items)
    skipped_empty = sum(item.get("status") == "skipped_empty" for item in items)
    failed = sum(item.get("status") == "failed" for item in items)
    fitted_items = [item for item in items if item.get("status") in {"generated", "reused"}]
    fit_counts = {
        "fit_ok_count": sum(item.get("fit_status") == "ok" for item in fitted_items),
        "fit_fitted_count": sum(item.get("fit_status") == "fitted" for item in fitted_items),
        "fit_ng_count": sum(item.get("fit_status") == "ng" for item in fitted_items),
    }
    return {
        "schema_version": 1, "job_id": job_id, "tts_provider": "edge", "voice": voice,
        "provider_settings": {"max_rate_percent": MAX_RATE_PERCENT,
                              "silence_policy_version": SILENCE_POLICY_VERSION,
                              "silence_threshold_dbfs": SILENCE_THRESHOLD_DBFS,
                              "silence_min_seconds": SILENCE_MIN_SECONDS,
                              "silence_guard_seconds": SILENCE_GUARD_SECONDS},
        "total_segments": total,
        "run_metrics": {"selected_units": len(items), "generated_units": generated,
                        "reused_units": reused, "skipped_empty_units": skipped_empty,
                        "failed_units": failed, **fit_counts},
        "items": items,
    }


def generate_job(*, job_id: str, output_dir: str | Path, voice: str = DEFAULT_VOICE,
                 ffmpeg_bin: str = "ffmpeg", resume: bool = False, force: bool = False,
                 workers: int = 4,
                 provider: EdgeTTSProvider | None = None,
                 converter=_convert_to_wav, measure=_measure_wav,
                 silence_handler=_trim_edge_silence) -> dict:
    if workers < 1:
        raise ValueError("workers must be at least 1")
    paths = build_job_paths(output_dir, job_id)
    payload = json.loads(paths.resolve_translated_segments_json_path().read_text(encoding="utf-8"))
    segments = payload["segments"]
    unit_meta = {}
    normalized_path = paths.resolve_transcript_normalized_json_path()
    if normalized_path.exists():
        normalized = json.loads(normalized_path.read_text(encoding="utf-8"))
        unit_meta = {unit.get("unit_id"): unit for unit in normalized.get("units", [])}
    paths.ensure_tts_dirs()
    checkpoint_path = paths.tts_dir / "tts_checkpoint.json"
    old_entries = {}
    if paths.tts_manifest_path.exists():
        old = json.loads(paths.tts_manifest_path.read_text(encoding="utf-8"))
        old_entries.update({
            item.get("index"): (old, item) for item in old.get("items", [])
            if isinstance(item, dict) and isinstance(item.get("index"), int)
        })
    if checkpoint_path.exists():
        try:
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            old_entries.update({
                item.get("index"): (checkpoint, item) for item in checkpoint.get("items", [])
                if isinstance(item, dict) and isinstance(item.get("index"), int)
            })
        except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
            pass
    provider = provider or EdgeTTSProvider(voice)
    items = []
    checkpoint_items = {}
    checkpoint_lock = threading.Lock()

    def save_checkpoint(item):
        with checkpoint_lock:
            checkpoint_items[item["index"]] = item
            partial = _edge_manifest(
                job_id, voice, len(segments),
                [checkpoint_items[index] for index in sorted(checkpoint_items)],
            )
            _atomic_write(checkpoint_path, json.dumps(
                partial, ensure_ascii=False, indent=2
            ) + "\n")

    with tempfile.TemporaryDirectory(prefix="yt_video_dub_edge_") as temporary:
        temp = Path(temporary)
        def generate_segment(index_and_segment):
            index, segment = index_and_segment
            wav = paths.tts_dir / f"segment_{index:06d}.wav"
            fingerprint = _segment_fingerprint(segment, voice)
            old_manifest, old_item = old_entries.get(index, ({}, {}))
            if (resume and not force and _cache_matches(
                    old_manifest, old_item, segment, voice, wav, fingerprint)):
                item = dict(old_item)
                item["status"] = "reused"
                save_checkpoint(item)
                return item
            available = float(segment["end"]) - float(segment["start"])
            coalesced = bool(unit_meta.get(segment["segment_id"], {}).get("coalesced"))
            if not segment["text"].strip():
                item = {"index": index, **segment, "wav_path": None, "status": "skipped_empty",
                        "fit_status": "ok", "translation_retry_required": False,
                        "coalesced": coalesced, "fingerprint": fingerprint}
                save_checkpoint(item)
                return item
            native = temp / f"{index:06d}.mp3"
            descriptor, staged_name = tempfile.mkstemp(
                prefix=f".{wav.stem}.", suffix=".tmp.wav", dir=paths.tts_dir
            )
            os.close(descriptor)
            staged_wav = Path(staged_name)
            try:
                provider.synthesize(segment["text"], native, rate_percent=0)
                converter(native, staged_wav, ffmpeg_bin)
                silence = silence_handler(staged_wav)
                raw_duration = float(silence["final_speech_duration"])
                # Measure the actual cleaned artifact, not a parallel estimate.
                final_duration = measure(staged_wav)
                actual_duration = _measure_wav(staged_wav)
                if (abs(final_duration - raw_duration) > 1e-4
                        or abs(actual_duration - final_duration) > 1e-4):
                    raise EdgeTTSError("Edge WAV cleanup duration is inconsistent.")
                rate_percent = 0
                retry_count = 0
                if available > 0 and 1.0 < raw_duration / available <= 1.15:
                    rate_percent = min(MAX_RATE_PERCENT,
                                       max(1, math.ceil((raw_duration / available - 1.0) * 100)))
                    provider.synthesize(segment["text"], native, rate_percent=rate_percent)
                    converter(native, staged_wav, ffmpeg_bin)
                    silence = silence_handler(staged_wav)
                    final_duration = measure(staged_wav)
                    actual_duration = _measure_wav(staged_wav)
                    if (abs(final_duration - float(silence["final_speech_duration"])) > 1e-4
                            or abs(actual_duration - final_duration) > 1e-4):
                        raise EdgeTTSError("Edge WAV cleanup duration is inconsistent.")
                    retry_count = 1
                fit_status = ("ok" if final_duration <= available and retry_count == 0 else
                              "fitted" if final_duration <= available else "ng")
                with staged_wav.open("rb") as artifact:
                    os.fsync(artifact.fileno())
                os.replace(staged_wav, wav)
                wav_sha256 = _file_sha256(wav)
                item = {
                    "index": index, **segment, "wav_path": paths.rel_to_job(wav),
                    "status": "generated", "tts_provider": "edge", "voice": voice,
                    "rate": f"+{rate_percent}%", "coalesced": coalesced,
                    "fingerprint": fingerprint, "wav_sha256": wav_sha256,
                    "available_duration": round(available, 6),
                    "raw_tts_duration": round(raw_duration, 6),
                    "final_tts_duration": round(final_duration, 6), "retry_count": retry_count,
                    **{key: round(float(silence[key]), 6) for key in (
                        "original_converted_duration", "removed_leading_silence",
                        "removed_trailing_silence", "final_speech_duration")},
                    "duration_ratio": round(final_duration / available, 6) if available > 0 else None,
                    "speed_scale": round(1.0 + rate_percent / 100.0, 6),
                    "fit_status": fit_status, "translation_retry_required": fit_status == "ng",
                }
                save_checkpoint(item)
                return item
            except (EdgeTTSError, OSError, EOFError, wave.Error,
                    subprocess.CalledProcessError) as exc:
                message = str(exc) if isinstance(exc, EdgeTTSError) else "Edge audio processing failed."
                item = {
                    "index": index, **segment, "wav_path": None, "status": "failed",
                    "tts_provider": "edge", "voice": voice, "fit_status": None,
                    "translation_retry_required": False, "error_type": type(exc).__name__,
                    "error_message": message, "coalesced": coalesced,
                    "fingerprint": fingerprint,
                }
                save_checkpoint(item)
                return item
            finally:
                staged_wav.unlink(missing_ok=True)
        with ThreadPoolExecutor(max_workers=workers) as executor:
            items = list(executor.map(generate_segment, enumerate(segments, start=1)))
    manifest = _edge_manifest(job_id, voice, len(segments), items)
    _atomic_write(paths.tts_manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    checkpoint_path.unlink(missing_ok=True)
    _write_retry_artifact(paths.duration_retry_required_path, items)
    return manifest


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    manifest = generate_job(job_id=args.job_id, output_dir=args.output_dir, voice=args.voice,
                            ffmpeg_bin=args.ffmpeg_bin, resume=args.resume, force=args.force,
                            workers=args.workers)
    print(f"Generated Edge TTS segments for job: {args.job_id}")
    return 1 if manifest["run_metrics"]["failed_units"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
