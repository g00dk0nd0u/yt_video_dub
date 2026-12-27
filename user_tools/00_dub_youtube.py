#!/usr/bin/env python3
"""One-command Codex CLI + Edge TTS YouTube dub route with hard quality gates."""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import wave
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urlparse

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

from finder import open_job_folder_in_finder
from codex_models import DEFAULT_CODEX_MODEL_ID, load_codex_models
from path_layout import validate_job_id

MALE_VOICE = "ja-JP-KeitaNeural"
FEMALE_VOICE = "ja-JP-NanamiNeural"
SPINNER_STAGES = {"Prepare", "Translation", "TTS", "Repair", "Mux"}
AIVIS_BASE_URL = "http://127.0.0.1:10101"
AIVIS_DISCOVERY_TIMEOUT = (0.35, 0.65)


class VoiceChoice:
    def __init__(self, voice: str, engine: str = "edge", speaker_id: int | None = None,
                 label: str | None = None):
        self.voice, self.engine = voice, engine
        self.speaker_id, self.label = speaker_id, label


def _tighten_repair_targets(path: Path, previous_targets: dict[str, int]) -> None:
    """Reduce each next-round target gradually, by roughly 10–20 percent."""
    if not path.exists():
        return
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    for row in rows:
        segment_id = row.get("segment_id")
        if segment_id not in previous_targets:
            continue
        target = max(1, int(previous_targets[segment_id]))
        decrement = max(1, math.floor(target * 0.15 + 0.5))
        row["target_chars"] = max(1, target - decrement)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


class _SpinnerOutput:
    """Forward stage output after stopping and clearing the active spinner."""

    def __init__(self, stream, stop: threading.Event, lock: threading.Lock, clear):
        self._stream = stream
        self._stop = stop
        self._lock = lock
        self._clear = clear

    def write(self, text):
        with self._lock:
            self._stop.set()
            self._clear()
            return self._stream.write(text)

    def flush(self):
        with self._lock:
            return self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


@contextmanager
def _spinner(label: str, *, interval: float = 1.2):
    """Show a spinner until the stage emits output, avoiding mixed terminal lines."""
    stream = sys.stdout
    enabled = bool(getattr(stream, "isatty", lambda: False)())
    stop = threading.Event()
    lock = threading.Lock()
    thread = None
    visible = False

    def clear() -> None:
        nonlocal visible
        if visible:
            stream.write("\r" + " " * 20 + "\r")
            stream.flush()
            visible = False

    def animate() -> None:
        nonlocal visible
        frames = ("◐", "◓", "◑", "◒")
        index = 0
        while not stop.is_set():
            try:
                with lock:
                    if stop.is_set():
                        return
                    stream.write(f"\r{label:.<16} {frames[index % len(frames)]}")
                    stream.flush()
                    visible = True
            except (OSError, ValueError):
                return
            index += 1
            stop.wait(interval)

    if enabled:
        thread = threading.Thread(target=animate, name="dub-stage-spinner", daemon=True)
        thread.start()
        sys.stdout = _SpinnerOutput(stream, stop, lock, clear)
    try:
        yield
    finally:
        if thread is not None:
            sys.stdout = stream
            stop.set()
            thread.join()
            try:
                with lock:
                    clear()
            except (OSError, ValueError):
                pass


def _call_stage(name: str, callback):
    with _spinner(name if not name.startswith("Repair #") else "Repair"):
        return callback()


def _available_aivis_voices() -> list[VoiceChoice]:
    """Discover usable installed voices without starting or waiting for AivisSpeech."""
    try:
        response = requests.get(f"{AIVIS_BASE_URL}/speakers", timeout=AIVIS_DISCOVERY_TIMEOUT)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError, TypeError):
        return []
    if not isinstance(payload, list):
        return []
    choices = []
    for speaker in payload:
        if not isinstance(speaker, dict) or not isinstance(speaker.get("name"), str):
            continue
        styles = speaker.get("styles")
        if not isinstance(styles, list):
            continue
        for style in styles:
            if (not isinstance(style, dict) or not isinstance(style.get("name"), str)
                    or not isinstance(style.get("id"), int) or isinstance(style.get("id"), bool)):
                continue
            label = f"AivisSpeech：{speaker['name']}（{style['name']}）"
            choices.append(VoiceChoice(str(style["id"]), "aivis", style["id"], label))
    return choices


def _select_voice() -> VoiceChoice:
    choices = [VoiceChoice(MALE_VOICE, label="男性"), VoiceChoice(FEMALE_VOICE, label="女性")]
    choices.extend(_available_aivis_voices())
    print("日本語音声を選んでください:\n")
    print("\n".join(f"{index}. {choice.label}" for index, choice in enumerate(choices, 1)))
    while True:
        selection = input("\n> ").strip()
        if selection == "":
            return choices[0]
        if selection.isdigit() and 1 <= int(selection) <= len(choices):
            return choices[int(selection) - 1]
        print(f"1 から {len(choices)} の番号を入力してください。")


def _select_translation_model() -> str:
    models = load_codex_models()
    print("翻訳モデルを選んでください:\n")
    print("\n".join(f"{index}. {model['label']}" for index, model in enumerate(models, 1)))
    while True:
        selection = input("\n> ").strip()
        if selection == "":
            return DEFAULT_CODEX_MODEL_ID
        if selection.isdigit() and 1 <= int(selection) <= len(models):
            return models[int(selection) - 1]["id"]
        print(f"1 から {len(models)} の番号を入力してください。")


def _load(filename: str):
    path = SCRIPT_DIR / filename
    spec = importlib.util.spec_from_file_location(f"default_workflow_{filename.replace('.', '_')}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load pipeline stage: {filename}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _canonical_youtube_input(value: str) -> tuple[str, str]:
    """Return a canonical watch URL and video ID for a URL or bare ID."""
    value = value.strip()
    if len(value) == 11 and all(char.isalnum() or char in "-_" for char in value):
        video_id = validate_job_id(value)
        return f"https://www.youtube.com/watch?v={video_id}", video_id
    video_id = _video_id_from_url(value)
    if not video_id:
        return value, ""
    video_id = validate_job_id(video_id)
    return f"https://www.youtube.com/watch?v={video_id}", video_id


def _video_id_from_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.hostname in {"youtu.be", "www.youtu.be"}:
        return parsed.path.strip("/").split("/")[0]
    if parsed.hostname not in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        return ""
    value = parse_qs(parsed.query).get("v", [""])[0]
    if value:
        return value
    for prefix in ("/shorts/", "/embed/"):
        if parsed.path.startswith(prefix):
            return parsed.path[len(prefix):].split("/")[0]
    return ""


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _quality_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _quality_count(value: object, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RuntimeError(f"Invalid quality manifest count: {field}")
    return value


def _job_artifact(job_dir: Path, relative_path: object, label: str) -> Path:
    if not isinstance(relative_path, str) or not relative_path.strip():
        raise RuntimeError(f"Missing {label} path in quality manifest.")
    root = job_dir.resolve()
    path = (job_dir / relative_path).resolve()
    if not path.is_relative_to(root):
        raise RuntimeError(f"Unsafe {label} path in quality manifest.")
    return path


def _wav_duration(path: Path, label: str) -> tuple[float, int]:
    if not path.is_file():
        raise RuntimeError(f"Missing {label} WAV file: {path}")
    try:
        with wave.open(str(path), "rb") as wav:
            frames, rate = wav.getnframes(), wav.getframerate()
            channels, width = wav.getnchannels(), wav.getsampwidth()
            if frames <= 0 or rate <= 0 or channels <= 0 or width <= 0:
                raise RuntimeError(f"Invalid {label} WAV duration: {path}")
            frame_size = channels * width
            read_frames = 0
            while read_frames < frames:
                data = wav.readframes(min(8192, frames - read_frames))
                if not data or len(data) % frame_size:
                    raise RuntimeError(f"Truncated {label} WAV data: {path}")
                read_frames += len(data) // frame_size
            if read_frames != frames:
                raise RuntimeError(f"Truncated {label} WAV data: {path}")
    except RuntimeError:
        raise
    except (OSError, EOFError, wave.Error) as exc:
        raise RuntimeError(f"Invalid {label} WAV file: {path}") from exc
    return frames / rate, rate


def _expected_segments(job_dir: Path) -> list[dict]:
    path = job_dir / ".cache/work/05_segments/translated_segments.json"
    try:
        payload = _json(path)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Missing or invalid translated segment manifest source.") from exc
    segments = payload.get("segments") if isinstance(payload, dict) else None
    if not isinstance(segments, list) or not segments:
        raise RuntimeError("Translated segments must be a non-empty list.")
    return segments


def _tts_quality(manifest: dict, job_dir: Path, job_id: str) -> tuple[dict, list[dict]]:
    if not isinstance(manifest, dict) or manifest.get("job_id") != job_id:
        raise RuntimeError("TTS manifest is missing or has a mismatched job_id.")
    if manifest.get("schema_version") != 1:
        raise RuntimeError("TTS manifest has an unsupported schema_version.")
    if not isinstance(manifest.get("tts_provider"), str) or manifest["tts_provider"] not in {"edge", "aivis"}:
        raise RuntimeError("TTS manifest has an invalid provider.")
    items = manifest.get("items")
    metrics = manifest.get("run_metrics")
    if not isinstance(items, list) or not isinstance(metrics, dict):
        raise RuntimeError("TTS manifest is missing items or run_metrics.")
    expected = _expected_segments(job_dir)
    total = _quality_count(manifest.get("total_segments"), "total_segments")
    if total != len(expected) or len(items) != total:
        raise RuntimeError("TTS manifest segment count does not match translated segments.")
    metric_fields = (
        "selected_units", "generated_units", "reused_units", "skipped_empty_units",
        "failed_units", "fit_ok_count", "fit_fitted_count", "fit_ng_count",
    )
    for field in metric_fields:
        _quality_count(metrics.get(field), field)
    if metrics["selected_units"] != total:
        raise RuntimeError("TTS selected_units does not match total_segments.")

    status_counts = {"generated": 0, "reused": 0, "skipped_empty": 0, "failed": 0}
    fit_counts = {"ok": 0, "fitted": 0, "ng": 0}
    seen: set[str] = set()
    problems = []
    for index, (item, segment) in enumerate(zip(items, expected), start=1):
        if not isinstance(item, dict):
            raise RuntimeError(f"TTS item {index} must be an object.")
        segment_id = item.get("segment_id")
        if (not isinstance(segment_id, str) or not segment_id or segment_id in seen
                or segment_id != segment.get("segment_id")):
            raise RuntimeError(f"TTS item {index} has a missing, duplicate, or mismatched segment_id.")
        seen.add(segment_id)
        if (_quality_count(item.get("index"), "item.index") != index
                or item.get("text") != segment.get("text")):
            raise RuntimeError(f"TTS item {segment_id} has mismatched order or text.")
        for field in ("start", "end"):
            value = item.get(field)
            if not _quality_number(value) or value != segment.get(field):
                raise RuntimeError(f"TTS item {segment_id} has invalid or mismatched {field}.")
        if item["start"] < 0 or item["end"] <= item["start"]:
            raise RuntimeError(f"TTS item {segment_id} has invalid timing.")
        status = item.get("status")
        if not isinstance(status, str) or status not in status_counts:
            raise RuntimeError(f"TTS item {segment_id} has an invalid status.")
        status_counts[status] += 1
        fit = item.get("fit_status")
        if status == "failed":
            if fit is not None:
                raise RuntimeError(f"Failed TTS item {segment_id} has invalid fit_status.")
            continue
        if not isinstance(fit, str) or fit not in fit_counts:
            raise RuntimeError(f"TTS item {segment_id} has an invalid fit_status.")
        if status == "skipped_empty":
            if isinstance(item.get("text"), str) and item["text"].strip():
                raise RuntimeError(f"Non-empty TTS item {segment_id} was skipped.")
            if item.get("wav_path") is not None:
                raise RuntimeError(f"Skipped TTS item {segment_id} must not have a WAV.")
            continue
        if not isinstance(item.get("text"), str) or not item["text"].strip():
            raise RuntimeError(f"TTS item {segment_id} has empty text.")
        wav_path = _job_artifact(job_dir, item.get("wav_path"), "TTS")
        actual_duration, sample_rate = _wav_duration(wav_path, "TTS")
        reported_duration = item.get("final_tts_duration")
        if (not _quality_number(reported_duration) or reported_duration <= 0
                or abs(actual_duration - reported_duration) > 1 / sample_rate + 1e-6):
            raise RuntimeError(f"TTS item {segment_id} has an invalid WAV duration.")
        exceeds_window = actual_duration > item["end"] - item["start"] + 1e-6
        if (fit == "ng") != exceeds_window:
            raise RuntimeError(f"TTS item {segment_id} has a fit_status inconsistent with its WAV.")
        fit_counts[fit] += 1
        if fit == "ng":
            problems.append(item)

    for field, expected_count in (
        ("generated_units", status_counts["generated"]),
        ("reused_units", status_counts["reused"]),
        ("skipped_empty_units", status_counts["skipped_empty"]),
        ("failed_units", status_counts["failed"]),
        ("fit_ok_count", fit_counts["ok"]),
        ("fit_fitted_count", fit_counts["fitted"]),
        ("fit_ng_count", fit_counts["ng"]),
    ):
        if metrics[field] != expected_count:
            raise RuntimeError(f"TTS {field} does not match manifest items.")
    if metrics["failed_units"]:
        raise RuntimeError(f"TTS failed_units={metrics['failed_units']}")
    return metrics, problems


def _audio_quality(manifest: dict, job_dir: Path, job_id: str,
                   tts_manifest: dict) -> dict:
    if not isinstance(manifest, dict) or manifest.get("job_id") != job_id:
        raise RuntimeError("Audio QA manifest is missing or has a mismatched job_id.")
    if manifest.get("schema_version") != 1:
        raise RuntimeError("Audio QA manifest has an unsupported schema_version.")
    items = manifest.get("items")
    if not isinstance(items, list) or not isinstance(tts_manifest.get("items"), list):
        raise RuntimeError("Audio QA manifest is missing items.")
    total = _quality_count(manifest.get("total_items"), "total_items")
    processed = _quality_count(manifest.get("processed_items"), "processed_items")
    warnings = _quality_count(manifest.get("warnings_count"), "warnings_count")
    if total != len(items) or processed != total or total != len(tts_manifest["items"]):
        raise RuntimeError("Audio QA item counts do not match the TTS manifest.")
    wav_path = _job_artifact(job_dir, manifest.get("output_wav"), "Audio QA")
    audio_duration, sample_rate = _wav_duration(wav_path, "Audio QA")
    wav_params = manifest.get("wav_params")
    if not isinstance(wav_params, dict):
        raise RuntimeError("Audio QA manifest is missing wav_params.")
    for field in ("nchannels", "sampwidth", "framerate"):
        _quality_count(wav_params.get(field), f"wav_params.{field}")
        if wav_params[field] == 0:
            raise RuntimeError(f"Audio QA manifest has invalid wav_params.{field}.")
    with wave.open(str(wav_path), "rb") as wav:
        if (wav.getnchannels() != wav_params["nchannels"]
                or wav.getsampwidth() != wav_params["sampwidth"]
                or wav.getframerate() != wav_params["framerate"]
                or wav.getframerate() != sample_rate):
            raise RuntimeError("Audio QA WAV properties do not match the manifest.")
    time_tolerance = 1 / sample_rate
    clipped_count = overflow_count = warning_items = 0
    latest_end = 0.0
    for index, (item, tts_item) in enumerate(zip(items, tts_manifest["items"]), start=1):
        if not isinstance(item, dict) or item.get("segment_id") != tts_item.get("segment_id"):
            raise RuntimeError(f"Audio QA item {index} has a missing or mismatched segment_id.")
        if (_quality_count(item.get("index"), "audio item.index") != index
                or item.get("status") != tts_item.get("status")):
            raise RuntimeError(f"Audio QA item {index} has a mismatched status.")
        clipped = item.get("clipped")
        if not isinstance(clipped, bool):
            raise RuntimeError(f"Audio QA item {index} has an invalid clipped value.")
        timing_status = item.get("timing_status")
        if (not isinstance(timing_status, str)
                or timing_status not in {"ok", "skipped_empty", "overflow_clipped"}):
            raise RuntimeError(f"Audio QA item {index} has an invalid timing_status.")
        if clipped:
            clipped_count += 1
        if timing_status == "overflow_clipped":
            overflow_count += 1
        warning = item.get("warning")
        if clipped:
            if (not isinstance(warning, dict) or warning.get("clipped") is not True
                    or warning.get("timing_status") != timing_status
                    or not _quality_number(warning.get("overflow_seconds"))
                    or warning["overflow_seconds"] < 0):
                raise RuntimeError(f"Audio QA item {index} has invalid warning details.")
            warning_items += 1
        elif warning is not None:
            raise RuntimeError(f"Audio QA item {index} has unexpected warning details.")
        for field in ("target_start", "target_end", "actual_start", "actual_end"):
            value = item.get(field)
            if not _quality_number(value) or value < 0:
                raise RuntimeError(f"Audio QA item {index} has an invalid {field}.")
        if item["target_end"] <= item["target_start"] or item["actual_end"] < item["actual_start"]:
            raise RuntimeError(f"Audio QA item {index} has invalid timing.")
        if item["target_start"] != tts_item.get("start") or item["target_end"] != tts_item.get("end"):
            raise RuntimeError(f"Audio QA item {index} has mismatched target timing.")
        if abs(item["actual_start"] - item["target_start"]) > time_tolerance:
            raise RuntimeError(f"Audio QA item {index} is misplaced on the timeline.")
        actual_tts_duration = item.get("actual_tts_duration")
        if not _quality_number(actual_tts_duration) or actual_tts_duration < 0:
            raise RuntimeError(f"Audio QA item {index} has an invalid actual_tts_duration.")
        actual_duration = item["actual_end"] - item["actual_start"]
        if abs(actual_duration - actual_tts_duration) > time_tolerance:
            raise RuntimeError(f"Audio QA item {index} has inconsistent actual speech duration.")
        if tts_item["status"] == "skipped_empty":
            if (timing_status != "skipped_empty" or actual_tts_duration != 0
                    or abs(item["actual_end"] - item["actual_start"]) > time_tolerance):
                raise RuntimeError(f"Audio QA empty item {index} has invalid timing.")
        elif (not clipped and (
                not _quality_number(tts_item.get("final_tts_duration"))
                or actual_tts_duration <= 0
                or abs(actual_tts_duration - tts_item["final_tts_duration"]) > time_tolerance)):
            raise RuntimeError(f"Audio QA item {index} does not match the TTS duration.")
        end_limit = item["target_end"]
        if index < len(tts_manifest["items"]):
            next_start = tts_manifest["items"][index].get("start")
            if not _quality_number(next_start) or next_start < 0:
                raise RuntimeError(f"Audio QA item {index} has invalid next-segment timing.")
            end_limit = min(end_limit, next_start)
        if item["actual_end"] > end_limit + time_tolerance:
            raise RuntimeError(f"Audio QA item {index} extends beyond its fixed timeline window.")
        latest_end = max(latest_end, item["actual_end"])
        if clipped != (timing_status == "overflow_clipped"):
            raise RuntimeError(f"Audio QA item {index} has inconsistent clipped/timing status.")
    if warnings != warning_items or warnings != clipped_count or overflow_count != clipped_count:
        raise RuntimeError("Audio QA warning aggregates do not match manifest items.")
    if audio_duration + 1 / sample_rate < latest_end:
        raise RuntimeError("Audio QA output WAV is shorter than its item timeline.")
    qa = {"warnings_count": warnings, "clipped_count": clipped_count,
          "overflow_count": overflow_count}
    if any(qa.values()):
        raise RuntimeError("Audio QA rejected clipped or overflowing audio: " + str(qa))
    return qa


def _stage_result(name: str, result: object) -> dict | str:
    """Keep STAGES bounded; detailed segment data belongs in quality sections."""
    if not isinstance(result, dict):
        return ""
    if name == "Translation":
        return {key: result[key] for key in (
            "provider", "chunk_count", "segment_count", "cache_hits", "cache_misses"
        ) if key in result}
    if name == "TTS":
        metrics = result.get("run_metrics", {})
        return {"provider": result.get("tts_provider"), **{
            key: metrics[key] for key in ("selected_units", "generated_units", "reused_units",
                                           "failed_units", "fit_ok_count", "fit_fitted_count",
                                           "fit_ng_count") if key in metrics}}
    return ""


def _acquisition_summary(job_path: Path) -> str:
    """Return only the compact source acquisition fields needed in run diagnostics."""
    if not job_path.exists():
        return ""
    acquisition = _json(job_path).get("acquisition", {})
    attempted = ",".join(acquisition.get("attempted_strategies", [])) or "none"
    failures = ",".join(acquisition.get("strategy_failures", [])) or "none"
    successful = acquisition.get("successful_strategy") or "none"
    reused = str(bool(acquisition.get("source_reused", False))).lower()
    return (f"source_reused={reused} attempted_strategies={attempted} "
            f"strategy_failures={failures} successful_strategy={successful}")


def _quality_problem(item: dict) -> dict:
    result = {key: item.get(key) for key in (
        "segment_id", "start", "end", "available_duration", "text", "raw_tts_duration",
        "original_converted_duration", "removed_leading_silence", "removed_trailing_silence",
        "final_speech_duration", "final_tts_duration", "rate", "fit_status", "coalesced", "voice")}
    result["actual_text_sent_to_tts"] = item.get("text")
    return result


def _failed_tts_item(item: dict) -> dict:
    """Keep only the bounded, provider-safe fields needed to diagnose a failure."""
    return {key: item.get(key) for key in (
        "segment_id", "start", "end", "text", "error_type", "error_message", "coalesced")}


def _record_tts_diagnostics(report, manifest: dict) -> None:
    report.data["quality"]["tts_aggregate"] = manifest.get("run_metrics", {})
    report.data["tts"] = [_quality_problem(item) for item in manifest.get("items", [])]
    report.data["failed_tts_items"] = [
        _failed_tts_item(item) for item in manifest.get("items", [])
        if item.get("status") == "failed"
    ]
    report.data["quality"]["failed_tts_evidence"] = report.data["failed_tts_items"]


def _load_lightweight_diagnostics(report, paths) -> None:
    """Snapshot text/timing evidence before successful work-tree removal."""
    def load(path, default):
        try:
            return _json(path)
        except (OSError, ValueError):
            return default
    raw = load(paths.transcript_raw_json_path, {})
    normalized = load(paths.transcript_normalized_json_path, {})
    final = load(paths.translated_segments_json_path, {})
    report.data["source"] = {"original_transcript": raw, "normalized_transcript": normalized}
    source_rows = (normalized if isinstance(normalized, list) else
                   normalized.get("units", normalized.get("segments", [])))
    final_rows = final.get("segments", final if isinstance(final, list) else [])
    sources = {str(row.get("segment_id", row.get("unit_id", row.get("id")))): row for row in source_rows}
    report.data["translation"] = [{
        "segment_id": row.get("segment_id", row.get("id")), "start": row.get("start"),
        "end": row.get("end"),
        "source_text": row.get("source_text") or sources.get(str(row.get("segment_id", row.get("id"))), {}).get("source_text") or sources.get(str(row.get("segment_id", row.get("id"))), {}).get("text"),
        "final_translated_text": row.get("translated_text") or row.get("text"),
    } for row in final_rows]
    report.data["quality"].update(
        original_problems=report.data.get("quality_problems", []),
        repair_history=report.data.get("repairs", []), audio_qa=report.data.get("audio_qa", {}))


def _publish_source_audio(paths, *, ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe") -> None:
    """Atomically retain only the primary source audio, without re-encoding."""
    paths.cache_dir.mkdir(parents=True, exist_ok=True)
    temporary = paths.cache_dir / ".source_audio.mka.tmp.mka"
    temporary.unlink(missing_ok=True)
    try:
        subprocess.run([ffmpeg_bin, "-y", "-i", str(paths.source_video_path), "-map", "0:a:0",
                        "-vn", "-c:a", "copy", str(temporary)], check=True,
                       capture_output=True, text=True)
        probe = subprocess.run([ffprobe_bin, "-v", "error", "-select_streams", "a:0",
                                "-show_entries", "stream=codec_name:format=duration", "-of", "json",
                                str(temporary)], check=True, capture_output=True, text=True)
        payload = json.loads(probe.stdout)
        if not payload.get("streams") or float(payload.get("format", {}).get("duration", 0)) <= 0:
            raise RuntimeError("source audio validation failed")
        os.replace(temporary, paths.source_audio_cache_path)
    finally:
        temporary.unlink(missing_ok=True)


def _compact_success(paths, report) -> None:
    if not paths.dubbed_video_path.is_file() or paths.dubbed_video_path.stat().st_size <= 0:
        raise RuntimeError("final dubbed video is missing or empty")
    _load_lightweight_diagnostics(report, paths)
    _publish_source_audio(paths)
    report.finalize(success=True, video=paths.dubbed_video_path)
    # Both cache publications now exist and parse; only then remove bulky evidence.
    json.loads(paths.diagnostic_path.read_text(encoding="utf-8"))
    shutil.rmtree(paths.work_dir)


def _mux_diagnostics(manifest: dict) -> dict:
    fields = ("source_video_codec", "output_video_codec", "video_mode",
              "compatibility_task_started", "compatibility_cache_reused",
              "compatibility_background_used", "compatibility_encoder",
              "compatibility_transcode_seconds", "compatibility_wait_seconds",
              "compatibility_failure", "compatibility_fallback_used",
              "compatibility_synchronous_fallback_used")
    return {field: manifest[field] for field in fields if field in manifest}


def run(url: str, *, output_dir: str = "output", voice: str = MALE_VOICE,
        max_repair_rounds: int = 5, tts_workers: int = 4,
        tts_engine: str = "edge", speaker_id: int | None = None,
        voice_label: str | None = None,
        translation_model: str | None = DEFAULT_CODEX_MODEL_ID,
        stages: dict | None = None) -> Path:
    from path_layout import build_job_paths
    from run_diagnostics import RunReport

    if tts_workers < 1:
        raise ValueError("tts_workers must be at least 1")
    translation_model = translation_model or DEFAULT_CODEX_MODEL_ID
    url, job_id = _canonical_youtube_input(url)
    if not job_id:
        raise RuntimeError("Prepare failed: YouTube URLから動画IDを取得できませんでした。")
    paths = build_job_paths(output_dir, job_id)
    report = RunReport(output_dir, job_id, url)
    actual_workers = tts_workers if tts_engine == "edge" else 1
    report.data["configuration"] = {"tts_engine": tts_engine, "japanese_voice": voice,
                                    "voice_label": voice_label, "speaker_id": speaker_id,
                                    "translation_model": translation_model,
                                    "tts_worker_count": actual_workers,
                                    "max_repair_rounds": max_repair_rounds,
                                    "fixed_source_timeline": True, "original_audio_db": -38.0}
    injected = stages is not None
    compatibility_task = None
    compatibility_result = None
    if stages is None:
        from providers import translation_provider
        from providers.translation.codex_cli import repair_translations
        prepare, build = _load("run_prepare.py"), _load("04_build_translated_segments.py")
        preflight = _load("05_preflight_local_run.py")
        tts = _load("06_generate_edge_tts_segments.py" if tts_engine == "edge"
                    else "06_generate_tts_segments.py")
        audio, mux = _load("07_build_dub_audio.py"), _load("08_mux_video.py")
        video_compat = _load("video_compat.py")
        common = [f"--job-id={job_id}", "--output-dir", output_dir]
        def translation_progress(completed: int, total: int) -> None:
            percent = completed * 100 // total
            print(f"Translation..... {percent:3d}% ({completed}/{total})")

        def generate_tts():
            if tts_engine == "edge":
                return tts.generate_job(job_id=job_id, output_dir=output_dir, voice=voice,
                                        resume=True, workers=tts_workers)
            if tts_engine != "aivis" or speaker_id is None:
                raise ValueError("invalid TTS engine or missing AivisSpeech speaker ID")
            result = tts.main([f"--job-id={job_id}", "--output-dir", output_dir,
                               "--base-url", AIVIS_BASE_URL, "--speaker-id", str(speaker_id),
                               "--resume"])
            if result != 0:
                raise RuntimeError(f"AivisSpeech TTS returned exit code {result}")
            return _json(paths.tts_manifest_path)

        stages = {
            "Prepare": lambda: prepare.main(["--youtube-url", url, "--output-dir", output_dir, "--quiet"]),
            "Translation": lambda: translation_provider("codex_cli")(
                input_dir=paths.translation_input_dir, output_dir=paths.translation_output_dir,
                manifest_path=paths.translation_manifest_path, rules_path=REPO_ROOT / "docs/translation_mode.md",
                progress_callback=translation_progress, model=translation_model,
                context_title=(_json(paths.job_json_path).get("title")
                               if paths.job_json_path.exists() else None)),
            "Build": lambda: build.main(common), "Preflight": lambda: preflight.main(common),
            "TTS": generate_tts,
            "Repair": lambda: repair_translations(retry_path=paths.duration_retry_required_path,
                input_dir=paths.translation_input_dir, output_dir=paths.translation_output_dir,
                manifest_path=paths.translation_manifest_path, rules_path=REPO_ROOT / "docs/translation_mode.md",
                model=translation_model,
                context_title=(_json(paths.job_json_path).get("title")
                               if paths.job_json_path.exists() else None)),
            "Audio": lambda: audio.main(common),
            "Mux": lambda: mux.mux_job(job_id=job_id, output_dir=output_dir, quiet=True,
                                         compatibility_result=compatibility_result),
        }
    last_success = "none"
    current = "Prepare"
    try:
        for name in ("Prepare", "Translation", "Build", "Preflight", "TTS"):
            current, started = name, monotonic()
            result = (_call_stage(name, stages[name]) if name in SPINNER_STAGES else stages[name]())
            if result not in (None, 0) and not isinstance(result, dict):
                raise RuntimeError(f"stage returned exit code {result}")
            stage_result = (_acquisition_summary(paths.job_json_path) if name == "Prepare"
                            else _stage_result(name, result))
            report.stage(name, "OK", monotonic() - started, stage_result)
            print(f"{name:.<16} OK  {monotonic() - started:.1f}s")
            last_success = name
            if name == "Prepare" and not injected:
                compatibility_task = video_compat.start_job(job_id, output_dir)
            if name == "Translation" and isinstance(result, dict):
                report.data["translation"] = {key: result[key] for key in (
                    "chunk_count", "segment_count", "cache_hits", "cache_misses"
                ) if key in result}
        manifest = _json(paths.tts_manifest_path) if paths.tts_manifest_path.exists() else {}
        _record_tts_diagnostics(report, manifest)
        metrics, problems = _tts_quality(manifest, paths.job_dir, job_id)
        report.data["quality_problems"] = [_quality_problem(item) for item in problems]
        round_number = 0
        while problems and round_number < max_repair_rounds:
            round_number += 1
            current, started = f"Repair #{round_number}", monotonic()
            if injected and "Repair" not in stages:
                raise RuntimeError("TTS contains NG segments and no repair stage is configured")
            def repair_round():
                changes = stages["Repair"]()
                if not changes or any(
                    change.get("text_after") == change.get("text_before")
                    for change in changes
                ):
                    raise RuntimeError("Repair made no new translation text; stopping repeated retries.")
                if not injected:
                    stages["Build"]()
                return changes, stages["TTS"]()

            changes, tts_result = _call_stage(current, repair_round)
            before = {x["segment_id"]: x for x in problems}
            manifest = _json(paths.tts_manifest_path) if paths.tts_manifest_path.exists() else {}
            _record_tts_diagnostics(report, manifest)
            metrics, problems = _tts_quality(manifest, paths.job_dir, job_id)
            after = {x["segment_id"]: x for x in manifest.get("items", [])}
            next_targets = {}
            for change in changes or []:
                segment_id = change["segment_id"]
                old, new = before.get(segment_id, {}), after.get(segment_id, {})
                entry = {"repair_round": round_number, **change,
                    "duration_before": old.get("final_tts_duration"), "duration_after": new.get("final_tts_duration"),
                    "final_fit_status": new.get("fit_status")}
                report.data["repairs"].append(entry)
                if new.get("fit_status") == "ng" and change.get("target_chars") is not None:
                    next_targets[segment_id] = change["target_chars"]
                if (new.get("fit_status") == "ng"
                        and _quality_number(old.get("final_tts_duration"))
                        and _quality_number(new.get("final_tts_duration"))
                        and new["final_tts_duration"] >= old["final_tts_duration"] - 0.01):
                    raise RuntimeError(
                        f"Repair made no measurable duration improvement for {segment_id}; "
                        "stopping repeated retries."
                    )
            if next_targets:
                _tighten_repair_targets(paths.duration_retry_required_path, next_targets)
            report.stage(current, "OK", monotonic() - started, f"remaining_ng={len(problems)}")
            print(f"{current:.<16} OK  remaining NG={len(problems)}")
            last_success = current
        report.data["quality"]["tts_aggregate"] = metrics
        # Keep the original failure evidence even when repair succeeds.
        known = {x.get("segment_id") for x in report.data["quality_problems"]}
        report.data["quality_problems"].extend(_quality_problem(x) for x in problems
                                                if x.get("segment_id") not in known)
        if problems:
            raise RuntimeError(f"fit_ng_count={len(problems)} after {max_repair_rounds} repair rounds")
        for name in ("Audio",):
            current, started = name, monotonic(); result = stages[name]()
            if result not in (None, 0) and not isinstance(result, dict): raise RuntimeError(f"stage returned exit code {result}")
            report.stage(name, "OK", monotonic() - started); last_success = name
            print(f"{name:.<16} OK  {monotonic() - started:.1f}s")
        current, started = "Audio QA", monotonic()
        audio_manifest = (_json(paths.dub_audio_manifest_path)
                          if paths.dub_audio_manifest_path.exists() else {})
        qa = _audio_quality(audio_manifest, paths.job_dir, job_id, manifest)
        report.data["audio_qa"] = qa; report.stage(current, "OK", monotonic() - started, qa); last_success = current
        print(f"{current:.<16} OK")
        if compatibility_task is not None:
            compatibility_result = compatibility_task.finish()
        current, started = "Mux", monotonic(); result = _call_stage("Mux", stages["Mux"])
        if result not in (None, 0) and not isinstance(result, dict): raise RuntimeError(f"stage returned exit code {result}")
        mux_manifest_path = paths.audio_dir / "fast_mux_manifest.json"
        mux_manifest = (result if isinstance(result, dict) else
                        (_json(mux_manifest_path) if mux_manifest_path.exists() else {}))
        report.stage(current, "OK", monotonic() - started, _mux_diagnostics(mux_manifest)); last_success = current
        report.data["quality"]["mux"] = _mux_diagnostics(mux_manifest)
        print(f"{current:.<16} OK  {monotonic() - started:.1f}s")
        current = "Cleanup"
        if injected and (not paths.dubbed_video_path.exists() or not paths.source_video_path.exists()):
            _load_lightweight_diagnostics(report, paths)
            report.finalize(success=True, video=paths.dubbed_video_path)
        else:
            _compact_success(paths, report)
        open_job_folder_in_finder(paths.job_dir)
        return paths.dubbed_video_path
    except (Exception, KeyboardInterrupt) as exc:
        report.stage(current, "FAILED", 0, exc)
        report.finalize(success=False, failure={"failed_stage": current, "error_type": type(exc).__name__,
            "message": exc, "last_successful_stage": last_success, "same_command_can_resume": True})
        if isinstance(exc, KeyboardInterrupt):
            raise
        raise RuntimeError(f"{current} failed: {exc}") from exc
    finally:
        # Also runs for KeyboardInterrupt, which is intentionally not wrapped as a stage failure.
        if compatibility_task is not None:
            compatibility_task.cancel()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url"); parser.add_argument("--output-dir", default="output")
    parser.add_argument("--translation-model", type=lambda value: value.strip())
    parser.add_argument("--voice"); parser.add_argument("--max-repair-rounds", type=int, default=5)
    parser.add_argument("--tts-workers", type=int, default=4)
    args = parser.parse_args(argv); os.chdir(REPO_ROOT)
    if args.tts_workers < 1:
        parser.error("--tts-workers must be at least 1")
    if args.translation_model == "":
        parser.error("--translation-model must not be blank")
    choice = (VoiceChoice(args.voice) if args.voice else
              (_select_voice() if args.url is None else VoiceChoice(MALE_VOICE)))
    try:
        translation_model = (args.translation_model if args.translation_model is not None else
                             (_select_translation_model() if args.url is None else
                              DEFAULT_CODEX_MODEL_ID))
    except ValueError as exc:
        print(f"Translation model selection failed: {exc}")
        return 1
    url = args.url or input("YouTube URLを貼ってください:\n\n> ").strip()
    if not url: print("入力が空だったため終了しました。"); return 1
    if not _canonical_youtube_input(url)[1]:
        print("Prepare failed: YouTube URLから動画IDを取得できませんでした。")
        return 1
    try: video = run(url, output_dir=args.output_dir, voice=choice.voice,
                     max_repair_rounds=args.max_repair_rounds, tts_workers=args.tts_workers,
                     tts_engine=choice.engine, speaker_id=choice.speaker_id,
                     voice_label=choice.label, translation_model=translation_model)
    except RuntimeError as exc: print(exc); print(f"Diagnostic: {Path(args.output_dir) / _canonical_youtube_input(url)[1] / '.cache/diagnostic.json'}"); return 1
    print(f"\nCompleted.\nVideo: {video.as_posix()}\nDiagnostic: {video.parent / '.cache/diagnostic.json'}")
    return 0


if __name__ == "__main__": raise SystemExit(main())
