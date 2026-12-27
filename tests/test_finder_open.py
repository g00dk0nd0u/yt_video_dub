from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import wave
from pathlib import Path

import pytest

from finder import open_job_folder_in_finder


def _load_tool(filename: str, name: str):
    path = Path(__file__).parents[1] / "user_tools" / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_finder_helper_opens_exact_resolved_job_dir_on_macos(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("finder.sys.platform", "darwin")
    monkeypatch.setattr("finder.subprocess.run", lambda command, **kwargs: calls.append((command, kwargs)))

    job_dir = tmp_path / "output" / "video-id"
    open_job_folder_in_finder(job_dir)

    assert calls == [(["open", str(job_dir.resolve())], {
        "check": True, "capture_output": True, "text": True, "timeout": 10,
    })]


def test_finder_helper_is_noop_off_macos(tmp_path, monkeypatch):
    monkeypatch.setattr("finder.sys.platform", "linux")
    monkeypatch.setattr(
        "finder.subprocess.run", lambda *_args, **_kwargs: pytest.fail("open must not run")
    )

    open_job_folder_in_finder(tmp_path)


def test_finder_failure_only_warns(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("finder.sys.platform", "darwin")

    def fail(*_args, **_kwargs):
        raise subprocess.CalledProcessError(1, ["open"])

    monkeypatch.setattr("finder.subprocess.run", fail)
    assert open_job_folder_in_finder(tmp_path) is None
    assert "Warning: could not open output folder in Finder" in capsys.readouterr().err


def test_successful_normal_dub_opens_job_dir(tmp_path, monkeypatch):
    runner = _load_tool("00_dub_youtube.py", "finder_default_runner")
    opened = []
    monkeypatch.setattr(runner, "open_job_folder_in_finder", opened.append)
    job_dir = tmp_path / "abc123"
    segment = {"segment_id": "u1", "start": 0.0, "end": 1.0, "text": "translated"}
    tts_path = job_dir / ".cache/work/06_tts/segment_000001.wav"
    tts_path.parent.mkdir(parents=True)
    with wave.open(str(tts_path), "wb") as wav:
        wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
        wav.writeframes(b"\0\0" * 8000)
    translated = job_dir / ".cache/work/05_segments/translated_segments.json"
    translated.parent.mkdir(parents=True)
    translated.write_text(json.dumps({"segments": [segment]}))
    manifest = {"schema_version": 1, "job_id": "abc123", "tts_provider": "edge",
                "total_segments": 1, "run_metrics": {
                    "selected_units": 1, "generated_units": 1, "reused_units": 0,
                    "skipped_empty_units": 0, "failed_units": 0, "fit_ok_count": 1,
                    "fit_fitted_count": 0, "fit_ng_count": 0},
                "items": [{"index": 1, **segment, "status": "generated", "fit_status": "ok",
                           "wav_path": ".cache/work/06_tts/segment_000001.wav",
                           "final_tts_duration": 0.5}]}
    manifest_path = job_dir / ".cache/work/06_tts/tts_manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest))

    def audio():
        path = job_dir / ".cache/work/07_audio/dub_audio.wav"
        path.parent.mkdir(parents=True)
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
            wav.writeframes(b"\0\0" * 16000)
        manifest = {
            "schema_version": 1, "job_id": "abc123", "total_items": 1,
            "processed_items": 1, "warnings_count": 0,
            "wav_params": {"nchannels": 1, "sampwidth": 2, "framerate": 16000},
            "output_wav": ".cache/work/07_audio/dub_audio.wav",
            "items": [{"index": 1, "segment_id": "u1", "status": "generated",
                       "target_start": 0.0, "target_end": 1.0, "actual_start": 0.0,
                       "actual_end": 0.5, "actual_tts_duration": 0.5,
                       "timing_status": "ok", "clipped": False,
                       "warning": None}],
        }
        manifest_path = job_dir / ".cache/work/07_audio/dub_audio_manifest.json"
        manifest_path.write_text(json.dumps(manifest))

    stages = {name: (lambda: None) for name in (
        "Prepare", "Translation", "Build", "Preflight", "Mux"
    )}
    stages["TTS"] = lambda: None
    stages["Audio"] = audio

    result = runner.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)

    assert result == tmp_path / "abc123" / "dubbed_video.mp4"
    assert opened == [tmp_path / "abc123"]


def test_failed_normal_dub_does_not_open_job_dir(tmp_path, monkeypatch):
    runner = _load_tool("00_dub_youtube.py", "finder_failed_default_runner")
    opened = []
    monkeypatch.setattr(runner, "open_job_folder_in_finder", opened.append)
    stages = {name: (lambda: None) for name in (
        "Prepare", "Translation", "Build", "Preflight", "TTS", "Audio", "Mux"
    )}
    stages["Translation"] = lambda: (_ for _ in ()).throw(RuntimeError("translation failed"))

    with pytest.raises(RuntimeError, match="Translation failed"):
        runner.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)
    assert opened == []


def test_background_open_runs_only_after_success(tmp_path, monkeypatch):
    background = _load_tool("10_add_background_audio.py", "finder_background_tool")
    opened = []
    monkeypatch.setattr(background, "open_job_folder_in_finder", opened.append)
    output = tmp_path / "job" / "dubbed_video_with_bg.mp4"
    monkeypatch.setattr(background, "add_background_audio", lambda _args: output)

    assert background.main(["--job-id", "job", "--output-dir", str(tmp_path)]) == 0
    assert opened == [tmp_path / "job"]


def test_failed_background_does_not_open_job_dir(tmp_path, monkeypatch):
    background = _load_tool("10_add_background_audio.py", "finder_failed_background_tool")
    opened = []
    monkeypatch.setattr(background, "open_job_folder_in_finder", opened.append)
    monkeypatch.setattr(
        background, "add_background_audio",
        lambda _args: (_ for _ in ()).throw(background.BackgroundAudioError("mux failed")),
    )

    assert background.main(["--job-id", "job", "--output-dir", str(tmp_path)]) == 1
    assert opened == []


def test_finder_failure_does_not_change_successful_background_exit(tmp_path, monkeypatch):
    background = _load_tool("10_add_background_audio.py", "finder_warning_background_tool")
    output = tmp_path / "job" / "dubbed_video_with_bg.mp4"
    monkeypatch.setattr(background, "add_background_audio", lambda _args: output)
    monkeypatch.setattr(background, "open_job_folder_in_finder", lambda _path: None)

    assert background.main(["--job-id", "job", "--output-dir", str(tmp_path)]) == 0
