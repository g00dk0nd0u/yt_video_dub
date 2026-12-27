import importlib.util
import json
import wave
from pathlib import Path

import pytest


def _runner():
    path = Path(__file__).parents[1] / "user_tools/00_dub_youtube.py"
    spec = importlib.util.spec_from_file_location("quality_gate_runner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_wav(path, duration):
    path.parent.mkdir(parents=True, exist_ok=True)
    rate = 16000
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\0\0" * round(rate * duration))


def _quality_fixtures(tmp_path):
    job_dir = tmp_path / "job"
    segment_dir = job_dir / ".cache/work/05_segments"
    tts_dir = job_dir / ".cache/work/06_tts"
    audio_dir = job_dir / ".cache/work/07_audio"
    segment_dir.mkdir(parents=True)
    segments = [{"segment_id": "u1", "start": 0.0, "end": 1.0, "text": "訳"}]
    (segment_dir / "translated_segments.json").write_text(
        json.dumps({"segments": segments}), encoding="utf-8")
    _write_wav(tts_dir / "segment_000001.wav", 0.5)
    tts = {
        "schema_version": 1, "job_id": "job", "tts_provider": "edge", "total_segments": 1,
        "run_metrics": {
            "selected_units": 1, "generated_units": 1, "reused_units": 0,
            "skipped_empty_units": 0, "failed_units": 0, "fit_ok_count": 1,
            "fit_fitted_count": 0, "fit_ng_count": 0,
        },
        "items": [{
            "index": 1, "segment_id": "u1", "start": 0.0, "end": 1.0,
            "text": "訳", "status": "generated", "fit_status": "ok",
            "wav_path": ".cache/work/06_tts/segment_000001.wav",
            "final_tts_duration": 0.5,
        }],
    }
    _write_wav(audio_dir / "dub_audio.wav", 1.0)
    audio = {
        "schema_version": 1, "job_id": "job", "total_items": 1, "processed_items": 1,
        "wav_params": {"nchannels": 1, "sampwidth": 2, "framerate": 16000,
                       "comptype": "NONE", "compname": "not compressed"},
        "warnings_count": 0, "output_wav": ".cache/work/07_audio/dub_audio.wav",
        "items": [{
            "index": 1, "segment_id": "u1", "status": "generated",
            "target_start": 0.0, "target_end": 1.0, "actual_start": 0.0,
            "actual_end": 0.5, "actual_tts_duration": 0.5,
            "timing_status": "ok", "clipped": False, "warning": None,
        }],
    }
    return job_dir, tts, audio


def test_valid_tts_and_audio_manifests_pass(tmp_path):
    module = _runner()
    job_dir, tts, audio = _quality_fixtures(tmp_path)
    metrics, problems = module._tts_quality(tts, job_dir, "job")
    assert metrics["fit_ok_count"] == 1
    assert problems == []
    assert module._audio_quality(audio, job_dir, "job", tts) == {
        "warnings_count": 0, "clipped_count": 0, "overflow_count": 0,
    }


def test_tts_actual_overrun_becomes_repair_problem_and_rejects_false_fit(tmp_path):
    module = _runner()
    job_dir, tts, audio = _quality_fixtures(tmp_path)
    tts_wav = job_dir / tts["items"][0]["wav_path"]
    _write_wav(tts_wav, 1.5)
    tts["items"][0]["final_tts_duration"] = 1.5
    tts["items"][0]["fit_status"] = "ng"
    tts["run_metrics"]["fit_ok_count"] = 0
    tts["run_metrics"]["fit_ng_count"] = 1
    metrics, problems = module._tts_quality(tts, job_dir, "job")
    assert metrics["fit_ng_count"] == 1
    assert [item["segment_id"] for item in problems] == ["u1"]

    _write_wav(job_dir / audio["output_wav"], 1.5)
    audio["items"][0]["actual_end"] = 1.5
    audio["items"][0]["actual_tts_duration"] = 1.5
    with pytest.raises(RuntimeError, match="fixed timeline window"):
        module._audio_quality(audio, job_dir, "job", tts)

    tts["items"][0]["fit_status"] = "ok"
    tts["run_metrics"]["fit_ok_count"] = 1
    tts["run_metrics"]["fit_ng_count"] = 0
    with pytest.raises(RuntimeError, match="fit_status inconsistent"):
        module._tts_quality(tts, job_dir, "job")


def test_audio_cannot_overlap_next_target_start(tmp_path):
    module = _runner()
    job_dir, tts, audio = _quality_fixtures(tmp_path)
    first = tts["items"][0]
    first.update(end=2.0, final_tts_duration=.8)
    second = dict(first, index=2, segment_id="u2", start=.75, end=2.0,
                  final_tts_duration=.5)
    tts["items"].append(second)
    audio_first = audio["items"][0]
    audio_first.update(target_end=2.0, actual_end=.8, actual_tts_duration=.8)
    audio_second = dict(audio_first, index=2, segment_id="u2", target_start=.75,
                        target_end=2.0, actual_start=.75, actual_end=1.25,
                        actual_tts_duration=.5)
    audio["items"].append(audio_second)
    audio["total_items"] = audio["processed_items"] = 2
    _write_wav(job_dir / audio["output_wav"], 2.0)
    with pytest.raises(RuntimeError, match="fixed timeline window"):
        module._audio_quality(audio, job_dir, "job", tts)


@pytest.mark.parametrize("mutation", [
    "missing_schema", "missing_metrics", "missing_items", "mismatched_id", "wrong_count",
    "missing_wav", "wrong_duration", "truncated_wav", "aggregate",
])
def test_tts_quality_rejects_missing_invalid_or_inconsistent_data(tmp_path, mutation):
    module = _runner()
    job_dir, tts, _ = _quality_fixtures(tmp_path)
    tts = json.loads(json.dumps(tts))
    if mutation == "missing_schema":
        del tts["schema_version"]
    elif mutation == "missing_metrics":
        del tts["run_metrics"]
    elif mutation == "missing_items":
        del tts["items"]
    elif mutation == "mismatched_id":
        tts["items"][0]["segment_id"] = "other"
    elif mutation == "wrong_count":
        tts["total_segments"] = 2
    elif mutation == "missing_wav":
        (job_dir / tts["items"][0]["wav_path"]).unlink()
    elif mutation == "wrong_duration":
        tts["items"][0]["final_tts_duration"] = 0.75
    elif mutation == "truncated_wav":
        wav_path = job_dir / tts["items"][0]["wav_path"]
        wav_path.write_bytes(wav_path.read_bytes()[:-100])
    elif mutation == "aggregate":
        tts["run_metrics"]["fit_ok_count"] = 0
    with pytest.raises(RuntimeError):
        module._tts_quality(tts, job_dir, "job")


@pytest.mark.parametrize("mutation", [
    "missing_schema", "missing_manifest_value", "missing_item_status", "invalid_clipped",
    "warning_mismatch", "missing_output_wav", "wrong_id", "zero_duration", "misplaced",
])
def test_audio_quality_rejects_missing_invalid_or_inconsistent_data(tmp_path, mutation):
    module = _runner()
    job_dir, tts, audio = _quality_fixtures(tmp_path)
    audio = json.loads(json.dumps(audio))
    if mutation == "missing_schema":
        del audio["schema_version"]
    elif mutation == "missing_manifest_value":
        del audio["warnings_count"]
    elif mutation == "missing_item_status":
        del audio["items"][0]["timing_status"]
    elif mutation == "invalid_clipped":
        audio["items"][0]["clipped"] = "false"
    elif mutation == "warning_mismatch":
        audio["warnings_count"] = 1
    elif mutation == "missing_output_wav":
        (job_dir / audio["output_wav"]).unlink()
    elif mutation == "wrong_id":
        audio["items"][0]["segment_id"] = "other"
    elif mutation == "zero_duration":
        audio["items"][0]["actual_end"] = 0.0
        audio["items"][0]["actual_tts_duration"] = 0.0
    elif mutation == "misplaced":
        audio["items"][0]["actual_start"] = 0.2
        audio["items"][0]["actual_end"] = 0.7
    with pytest.raises(RuntimeError):
        module._audio_quality(audio, job_dir, "job", tts)


def test_missing_or_empty_quality_manifests_fail_closed(tmp_path):
    module = _runner()
    job_dir, _, _ = _quality_fixtures(tmp_path)
    with pytest.raises(RuntimeError):
        module._tts_quality({}, job_dir, "job")
    with pytest.raises(RuntimeError):
        module._audio_quality({}, job_dir, "job", {})
