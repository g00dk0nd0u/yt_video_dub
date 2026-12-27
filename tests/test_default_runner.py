import importlib.util
import inspect
import io
from functools import wraps
import threading
import time
import types
import wave
from pathlib import Path

import pytest
import json


def _module():
    path = Path(__file__).parents[1] / "user_tools/00_dub_youtube.py"
    spec = importlib.util.spec_from_file_location("default_runner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    production_run = module.run
    @wraps(production_run)
    def run_with_valid_test_manifests(url, **kwargs):
        return production_run(url, **_with_valid_test_manifests(module, url, kwargs))
    module.run = run_with_valid_test_manifests
    module._run_without_test_manifests = production_run
    return module


def _write_test_wav(path, duration):
    path.parent.mkdir(parents=True, exist_ok=True)
    rate = 16000
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\0\0" * max(1, round(rate * duration)))


def _publish_fake_tts(job_dir, job_id, result, provider="edge"):
    raw_items = result.get("items", []) if isinstance(result, dict) else []
    if not raw_items:
        raw_items = [{"segment_id": "u1", "start": 0.0, "end": 1.0,
                      "text": "translated", "fit_status": "ok"}]
    items, expected = [], []
    for index, raw in enumerate(raw_items, 1):
        item = dict(raw)
        item.setdefault("index", index)
        item.setdefault("segment_id", f"u{index}")
        item.setdefault("start", float(index - 1))
        item.setdefault("end", float(index))
        item.setdefault("text", "translated")
        item.setdefault("status", "generated")
        if item["status"] == "failed":
            item.setdefault("fit_status", None)
        else:
            item.setdefault("fit_status", "ok")
        expected.append({"segment_id": item["segment_id"], "start": item["start"],
                         "end": item["end"], "text": item["text"]})
        if item["status"] in {"generated", "reused"}:
            duration = float(item.get("final_tts_duration", .5))
            item["final_tts_duration"] = duration
            item["wav_path"] = f".cache/work/06_tts/segment_{index:06}.wav"
            _write_test_wav(job_dir / item["wav_path"], duration)
        elif item["status"] == "skipped_empty":
            item["text"] = ""
            item["wav_path"] = None
        items.append(item)
    segment_path = job_dir / ".cache/work/05_segments/translated_segments.json"
    segment_path.parent.mkdir(parents=True, exist_ok=True)
    segment_path.write_text(json.dumps({"segments": expected}), encoding="utf-8")
    statuses = {name: sum(item["status"] == name for item in items)
                for name in ("generated", "reused", "skipped_empty", "failed")}
    fitted = [item for item in items if item["status"] in {"generated", "reused"}]
    metrics = {
        "selected_units": len(items), "generated_units": statuses["generated"],
        "reused_units": statuses["reused"],
        "skipped_empty_units": statuses["skipped_empty"],
        "failed_units": statuses["failed"],
        "fit_ok_count": sum(item["fit_status"] == "ok" for item in fitted),
        "fit_fitted_count": sum(item["fit_status"] == "fitted" for item in fitted),
        "fit_ng_count": sum(item["fit_status"] == "ng" for item in fitted),
    }
    manifest = {"schema_version": 1, "job_id": job_id, "tts_provider": provider, "total_segments": len(items),
                "run_metrics": metrics, "items": items}
    path = job_dir / ".cache/work/06_tts/tts_manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def _publish_fake_audio(job_dir, job_id):
    tts = json.loads((job_dir / ".cache/work/06_tts/tts_manifest.json").read_text())
    items, timeline_end = [], 0.0
    for item in tts["items"]:
        start, end = item["start"], item["end"]
        actual_end = (start if item["status"] == "skipped_empty"
                      else min(end, start + item["final_tts_duration"]))
        timeline_end = max(timeline_end, actual_end)
        items.append({
            "index": item["index"], "segment_id": item["segment_id"],
            "status": item["status"], "target_start": start, "target_end": end,
            "actual_start": start, "actual_end": actual_end,
            "actual_tts_duration": actual_end - start,
            "timing_status": "skipped_empty" if item["status"] == "skipped_empty" else "ok",
            "clipped": False, "warning": None,
        })
    _write_test_wav(job_dir / ".cache/work/07_audio/dub_audio.wav", max(timeline_end, .01))
    manifest = {"schema_version": 1, "job_id": job_id,
                "total_items": len(items), "processed_items": len(items),
                "warnings_count": 0,
                "wav_params": {"nchannels": 1, "sampwidth": 2, "framerate": 16000,
                               "comptype": "NONE", "compname": "not compressed"},
                "items": items,
                "output_wav": ".cache/work/07_audio/dub_audio.wav"}
    path = job_dir / ".cache/work/07_audio/dub_audio_manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def _with_valid_test_manifests(module, url, kwargs):
    stages = kwargs.get("stages")
    if stages is None or "TTS" not in stages or "Audio" not in stages:
        return kwargs
    stages = dict(stages)
    _, job_id = module._canonical_youtube_input(url)
    job_dir = Path(kwargs.get("output_dir", "output")) / job_id
    tts_path = job_dir / ".cache/work/06_tts/tts_manifest.json"

    original_tts = stages["TTS"]

    def write_tts():
        result = original_tts()
        _publish_fake_tts(job_dir, job_id, result)
        return result

    original_audio = stages["Audio"]

    def write_audio():
        result = original_audio()
        _publish_fake_audio(job_dir, job_id)
        return result

    stages["TTS"] = write_tts
    stages["Audio"] = write_audio
    kwargs["stages"] = stages
    return kwargs


def test_stage_order_job_propagation_and_canonical_path(tmp_path):
    module = _module()
    calls = []
    stages = {name: (lambda name=name: calls.append(name)) for name in
              ("Prepare", "Translation", "Build", "Preflight", "TTS", "Audio", "Mux")}
    result = module.run("https://www.youtube.com/watch?v=abc123", output_dir=str(tmp_path),
                        stages=stages)
    assert calls == ["Prepare", "Translation", "Build", "Preflight", "TTS", "Audio", "Mux"]
    assert result == tmp_path / "abc123/dubbed_video.mp4"


def _install_default_workflow_fakes(module, monkeypatch, tmp_path, calls, task):
    import providers
    import providers.translation.codex_cli as codex_cli

    job = tmp_path / "abc123"
    def translation_provider(_name):
        return lambda **_kwargs: calls.append("Translation") or {}
    monkeypatch.setattr(providers, "translation_provider", translation_provider)
    monkeypatch.setattr(codex_cli, "repair_translations", lambda **_kwargs: [
        {"segment_id": "u1", "text_before": "before", "text_after": "after"}])
    monkeypatch.setattr(module, "_compact_success",
                        lambda paths, report: report.finalize(
                            success=True, video=paths.dubbed_video_path))

    def prepare(_args):
        calls.append("Prepare")
        path = job / ".cache/work/01_source/job.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"acquisition": {}}))
    def audio(_args):
        calls.append("Audio")
        _publish_fake_audio(job, "abc123")
    def aivis(args):
        calls.append(("Aivis TTS", args))
        _publish_fake_tts(job, "abc123", {}, provider="aivis")
        return 0
    def edge_tts(**_kwargs):
        calls.append("TTS")
        return _publish_fake_tts(job, "abc123", {})
    modules = {
        "run_prepare.py": types.SimpleNamespace(main=prepare),
        "04_build_translated_segments.py": types.SimpleNamespace(main=lambda _a: calls.append("Build")),
        "05_preflight_local_run.py": types.SimpleNamespace(main=lambda _a: calls.append("Preflight")),
        "06_generate_edge_tts_segments.py": types.SimpleNamespace(generate_job=edge_tts),
        "06_generate_tts_segments.py": types.SimpleNamespace(main=aivis),
        "07_build_dub_audio.py": types.SimpleNamespace(main=audio),
        "08_mux_video.py": types.SimpleNamespace(mux_job=lambda **kwargs:
            calls.append(("Mux", kwargs["compatibility_result"])) or {}),
        "video_compat.py": types.SimpleNamespace(start_job=lambda *_a: calls.append("Compat start") or task),
    }
    monkeypatch.setattr(module, "_load", lambda filename: modules[filename])


def test_default_workflow_starts_compatibility_before_translation(tmp_path, monkeypatch):
    module = _module()
    calls = []
    task = types.SimpleNamespace(
        finish=lambda: calls.append("Compat finish") or {"compatibility_background_used": True},
        cancel=lambda: calls.append("Compat cancel"))
    _install_default_workflow_fakes(module, monkeypatch, tmp_path, calls, task)

    module.run("https://youtu.be/abc123", output_dir=str(tmp_path))

    assert calls.index("Prepare") < calls.index("Compat start") < calls.index("Translation")
    assert calls.index("Audio") < calls.index("Compat finish")
    mux_call = next(item for item in calls if isinstance(item, tuple) and item[0] == "Mux")
    assert mux_call[1]["compatibility_background_used"] is True


def test_default_workflow_does_not_skip_cleanup_for_missing_media(tmp_path, monkeypatch):
    module = _module()
    calls = []
    task = types.SimpleNamespace(finish=lambda: {}, cancel=lambda: None)
    _install_default_workflow_fakes(module, monkeypatch, tmp_path, calls, task)
    def cleanup(paths, _report):
        assert not paths.dubbed_video_path.exists()
        assert not paths.source_video_path.exists()
        raise RuntimeError("production media validation ran")
    monkeypatch.setattr(module, "_compact_success", cleanup)

    with pytest.raises(RuntimeError, match="Cleanup failed: production media validation ran"):
        module.run("https://youtu.be/abc123", output_dir=str(tmp_path))


def test_aivis_selection_routes_style_id_and_records_serial_configuration(tmp_path, monkeypatch):
    module = _module(); calls = []
    task = types.SimpleNamespace(finish=lambda: {}, cancel=lambda: None)
    _install_default_workflow_fakes(module, monkeypatch, tmp_path, calls, task)

    module.run("https://youtu.be/abc123", output_dir=str(tmp_path), voice="42",
               tts_engine="aivis", speaker_id=42, voice_label="AivisSpeech：話者（通常）",
               tts_workers=8)

    invocation = next(item for item in calls if isinstance(item, tuple) and item[0] == "Aivis TTS")
    assert invocation[1][invocation[1].index("--speaker-id") + 1] == "42"
    assert "--resume" in invocation[1]
    configuration = json.loads((tmp_path / "abc123/.cache/diagnostic.json").read_text())["configuration"]
    assert configuration == {"tts_engine": "aivis", "japanese_voice": "42",
        "voice_label": "AivisSpeech：話者（通常）", "speaker_id": 42,
        "translation_model": "gpt-6-luna",
        "tts_worker_count": 1, "max_repair_rounds": 5,
        "fixed_source_timeline": True, "original_audio_db": -38.0}


def test_aivis_failure_stops_audio_and_mux(tmp_path, monkeypatch):
    module = _module(); calls = []
    task = types.SimpleNamespace(finish=lambda: {}, cancel=lambda: None)
    _install_default_workflow_fakes(module, monkeypatch, tmp_path, calls, task)
    original_load = module._load
    def load(filename):
        if filename == "06_generate_tts_segments.py":
            return types.SimpleNamespace(main=lambda _args: (_ for _ in ()).throw(
                RuntimeError("AivisSpeech stopped")))
        return original_load(filename)
    monkeypatch.setattr(module, "_load", load)

    with pytest.raises(RuntimeError, match="TTS failed: AivisSpeech stopped"):
        module.run("https://youtu.be/abc123", output_dir=str(tmp_path), voice="42",
                   tts_engine="aivis", speaker_id=42)

    assert "Audio" not in calls
    assert not any(isinstance(item, tuple) and item[0] == "Mux" for item in calls)
    diagnostic = json.loads((tmp_path / "abc123/.cache/diagnostic.json").read_text())
    assert diagnostic["configuration"]["tts_engine"] == "aivis"
    assert diagnostic["failure"]["failed_stage"] == "TTS"


def test_pipeline_failure_cancels_background_task(tmp_path, monkeypatch):
    module = _module()
    calls = []
    task = types.SimpleNamespace(finish=lambda: {}, cancel=lambda: calls.append("Compat cancel"))
    _install_default_workflow_fakes(module, monkeypatch, tmp_path, calls, task)
    import providers
    monkeypatch.setattr(providers, "translation_provider", lambda _name:
                        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("translation failed")))

    with pytest.raises(RuntimeError, match="Translation failed"):
        module.run("https://youtu.be/abc123", output_dir=str(tmp_path))

    assert "Compat cancel" in calls
    assert not any(isinstance(item, tuple) and item[0] == "Mux" for item in calls)


@pytest.mark.parametrize("failed,not_called", [
    ("Translation", "TTS"), ("Preflight", "TTS"), ("TTS", "Mux"),
])
def test_failure_stops_downstream(failed, not_called):
    module = _module()
    calls = []
    def callback(name):
        calls.append(name)
        if name == failed:
            raise RuntimeError("boom")
    stages = {name: (lambda name=name: callback(name)) for name in
              ("Prepare", "Translation", "Build", "Preflight", "TTS", "Audio", "Mux")}
    with pytest.raises(RuntimeError, match=f"{failed} failed"):
        module.run("https://youtu.be/abc123", stages=stages)
    assert not_called not in calls


def test_empty_url_exits_after_voice_and_url_prompts(monkeypatch):
    module = _module()
    prompts = []
    answers = iter(["", "1", ""])
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or next(answers))
    assert module.main([]) == 1
    assert len(prompts) == 3


@pytest.mark.parametrize("selections,expected", [
    (["", "1", "https://youtu.be/abc123"], "ja-JP-KeitaNeural"),
    (["2", "1", "https://youtu.be/abc123"], "ja-JP-NanamiNeural"),
    (["invalid", "1", "1", "https://youtu.be/abc123"], "ja-JP-KeitaNeural"),
])
def test_interactive_voice_selection(monkeypatch, tmp_path, selections, expected):
    module = _module()
    monkeypatch.setattr(module, "_available_aivis_voices", lambda: [])
    answers = iter(selections)
    used = []
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    monkeypatch.setattr(module, "run", lambda _url, **kwargs: used.append(kwargs["voice"]) or tmp_path / "video.mp4")
    monkeypatch.setattr(module.os, "chdir", lambda _path: None)

    assert module.main([]) == 0
    assert used == [expected]


def test_interactive_prompt_order_is_voice_then_model_then_url(monkeypatch, tmp_path):
    module = _module()
    monkeypatch.setattr(module, "_available_aivis_voices", lambda: [])
    monkeypatch.setattr(module, "load_codex_models", lambda: [
        {"id": "model-a", "label": "Model A"},
        {"id": "model-b", "label": "Model B"},
    ])
    prompts = []
    answers = iter(["", "2", "https://youtu.be/abc123"])
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or next(answers))
    used = []
    monkeypatch.setattr(module, "run", lambda _url, **kwargs:
                        used.append(kwargs["translation_model"]) or tmp_path / "video.mp4")
    monkeypatch.setattr(module.os, "chdir", lambda _path: None)

    assert module.main([]) == 0
    assert prompts == ["\n> ", "\n> ", "YouTube URLを貼ってください:\n\n> "]
    assert used == ["model-b"]


def test_model_menu_reprompts_empty_and_invalid_selection(monkeypatch, capsys):
    module = _module()
    monkeypatch.setattr(module, "load_codex_models", lambda: [
        {"id": "second", "label": "Second"}, {"id": "future", "label": "Future"}])
    answers = iter(["invalid", "3", "2"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    assert module._select_translation_model() == "future"
    output = capsys.readouterr().out
    assert "1. Second\n2. Future" in output
    assert output.count("1 から 2 の番号を入力してください。") == 2


def test_model_menu_empty_selection_uses_gpt_6_luna(monkeypatch):
    module = _module()
    monkeypatch.setattr(module, "load_codex_models", lambda: [
        {"id": "gpt-6-luna", "label": "GPT-6 Luna"},
        {"id": "other", "label": "Other"},
    ])
    monkeypatch.setattr("builtins.input", lambda _prompt: "")
    assert module._select_translation_model() == "gpt-6-luna"


def test_model_menu_automatically_displays_synthetic_fifth_entry(monkeypatch, capsys):
    module = _module()
    models = [{"id": f"model-{number}", "label": f"Model {number}"}
              for number in range(1, 6)]
    monkeypatch.setattr(module, "load_codex_models", lambda: models)
    monkeypatch.setattr("builtins.input", lambda _prompt: "5")
    assert module._select_translation_model() == "model-5"
    assert "4. Model 4\n5. Model 5" in capsys.readouterr().out


def test_explicit_future_model_bypasses_registry_and_is_trimmed(monkeypatch, tmp_path):
    module = _module(); used = []
    monkeypatch.setattr(module, "load_codex_models", lambda: (_ for _ in ()).throw(
        AssertionError("registry must not load")))
    monkeypatch.setattr(module, "run", lambda _url, **kwargs:
                        used.append(kwargs["translation_model"]) or tmp_path / "video.mp4")
    monkeypatch.setattr(module.os, "chdir", lambda _path: None)
    assert module.main(["--url", "OEkxKdhtQng", "--translation-model", " future-model-test "]) == 0
    assert used == ["future-model-test"]


def test_url_without_model_uses_explicit_default_without_loading_registry(monkeypatch, tmp_path):
    module = _module(); used = []
    monkeypatch.setattr("builtins.input", lambda _prompt: (_ for _ in ()).throw(
        AssertionError("must not prompt")))
    monkeypatch.setattr(module, "load_codex_models", lambda: (_ for _ in ()).throw(
        AssertionError("registry must not load")))
    monkeypatch.setattr(module, "run", lambda _url, **kwargs:
                        used.append(kwargs["translation_model"]) or tmp_path / "video.mp4")
    monkeypatch.setattr(module.os, "chdir", lambda _path: None)
    assert module.main(["--url", "OEkxKdhtQng"]) == 0
    assert used == ["gpt-6-luna"]


def test_blank_explicit_model_is_rejected(monkeypatch):
    module = _module()
    monkeypatch.setattr(module.os, "chdir", lambda _path: None)
    with pytest.raises(SystemExit, match="2"):
        module.main(["--url", "OEkxKdhtQng", "--translation-model", "  "])


def test_model_menu_uses_registry_order_labels_and_numbering(monkeypatch, capsys):
    module = _module()
    monkeypatch.setattr(module, "load_codex_models", lambda: [
        {"id": "model-a", "label": "Model A"},
        {"id": "model-b", "label": "Model B"},
        {"id": "model-c", "label": "Model C"},
    ])
    monkeypatch.setattr("builtins.input", lambda _prompt: "3")
    assert module._select_translation_model() == "model-c"
    assert capsys.readouterr().out == (
        "翻訳モデルを選んでください:\n\n"
        "1. Model A\n"
        "2. Model B\n"
        "3. Model C\n"
    )


def test_pipeline_propagates_model_to_translation_repair_and_diagnostic(tmp_path, monkeypatch):
    module = _module(); calls = []
    task = types.SimpleNamespace(finish=lambda: {}, cancel=lambda: None)
    _install_default_workflow_fakes(module, monkeypatch, tmp_path, calls, task)
    import providers
    import providers.translation.codex_cli as codex_cli
    models = []
    monkeypatch.setattr(providers, "translation_provider", lambda _name:
                        lambda **kwargs: models.append(("translation", kwargs["model"])) or {})
    monkeypatch.setattr(codex_cli, "repair_translations", lambda **kwargs:
                        models.append(("repair", kwargs["model"])) or [
                            {"segment_id": "u1", "text_before": "before", "text_after": "after"}])
    original_load = module._load
    tts_runs = iter([
        {"run_metrics": {"failed_units": 0, "fit_ng_count": 1},
         "items": [{"segment_id": "u1", "fit_status": "ng",
                    "final_tts_duration": 1.5}]},
        {"run_metrics": {"failed_units": 0, "fit_ng_count": 0}, "items": []},
    ])

    def load(filename):
        if filename == "06_generate_edge_tts_segments.py":
            return types.SimpleNamespace(generate_job=lambda **_kwargs:
                _publish_fake_tts(tmp_path / "abc123", "abc123", next(tts_runs)))
        return original_load(filename)

    monkeypatch.setattr(module, "_load", load)
    module.run("https://youtu.be/abc123", output_dir=str(tmp_path),
               translation_model="future-model-test")
    assert models == [("translation", "future-model-test"),
                      ("repair", "future-model-test")]
    configuration = json.loads(
        (tmp_path / "abc123/.cache/diagnostic.json").read_text())["configuration"]
    assert configuration["translation_model"] == "future-model-test"


def test_diagnostic_records_explicit_default_model(tmp_path):
    module = _module()
    stages = {name: (lambda: None) for name in
              ("Prepare", "Translation", "Build", "Preflight", "TTS", "Audio", "Mux")}
    module.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)
    configuration = json.loads(
        (tmp_path / "abc123/.cache/diagnostic.json").read_text())["configuration"]
    assert configuration["translation_model"] == "gpt-6-luna"


class _SpeakersResponse:
    def __init__(self, payload=None, error=None):
        self.payload, self.error = payload, error

    def raise_for_status(self):
        if self.error:
            raise self.error

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


@pytest.mark.parametrize("response", [
    pytest.param(_SpeakersResponse(error=__import__("requests").HTTPError("500")), id="http"),
    pytest.param(_SpeakersResponse(ValueError("bad json")), id="json"),
    pytest.param(_SpeakersResponse({"speakers": []}), id="structure"),
    pytest.param(_SpeakersResponse([]), id="empty"),
])
def test_aivis_discovery_failures_fall_back_to_edge_choices(monkeypatch, response):
    module = _module()
    monkeypatch.setattr(module.requests, "get", lambda *_args, **_kwargs: response)
    monkeypatch.setattr("builtins.input", lambda _prompt: "2")
    assert module._select_voice().voice == module.FEMALE_VOICE


@pytest.mark.parametrize("error", [
    __import__("requests").ConnectionError("offline"),
    __import__("requests").Timeout("slow"),
])
def test_aivis_connection_failure_uses_short_timeout(monkeypatch, error):
    module = _module(); observed = []
    def get(_url, **kwargs):
        observed.append(kwargs["timeout"])
        raise error
    monkeypatch.setattr(module.requests, "get", get)
    assert module._available_aivis_voices() == []
    assert observed == [module.AIVIS_DISCOVERY_TIMEOUT]


def test_aivis_styles_are_listed_and_map_menu_number_to_style_id(monkeypatch, capsys):
    module = _module()
    payload = [
        {"name": "話者A", "styles": [{"name": "ノーマル", "id": 41},
                                      {"name": "別スタイル", "id": 99}]},
        {"name": "壊れた話者", "styles": [{"name": "IDなし"}, None]},
        {"name": "話者B", "styles": [{"name": "ノーマル", "id": 7}]},
        "invalid",
    ]
    monkeypatch.setattr(module.requests, "get", lambda *_a, **_k: _SpeakersResponse(payload))
    answers = iter(["8", "4"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    choice = module._select_voice()
    output = capsys.readouterr().out
    assert "3. AivisSpeech：話者A（ノーマル）" in output
    assert "4. AivisSpeech：話者A（別スタイル）" in output
    assert "5. AivisSpeech：話者B（ノーマル）" in output
    assert "1 から 5" in output
    assert (choice.engine, choice.speaker_id, choice.voice) == ("aivis", 99, "99")


def test_url_and_explicit_voice_skip_aivis_discovery(monkeypatch, tmp_path):
    module = _module(); calls = []
    monkeypatch.setattr(module, "_available_aivis_voices", lambda: calls.append("discovery"))
    monkeypatch.setattr(module, "run", lambda *_a, **_k: tmp_path / "video.mp4")
    monkeypatch.setattr(module.os, "chdir", lambda _path: None)
    assert module.main(["--url", "OEkxKdhtQng"]) == 0
    assert module.main(["--url", "OEkxKdhtQng", "--voice", "custom"]) == 0
    assert calls == []


def test_explicit_voice_skips_voice_menu_but_selects_model_before_url(monkeypatch, tmp_path):
    module = _module()
    monkeypatch.setattr(module, "load_codex_models", lambda: [
        {"id": "model-a", "label": "Model A"},
        {"id": "model-b", "label": "Model B"},
    ])
    prompts = []
    used = []
    answers = iter(["2", "https://youtu.be/abc123"])
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or next(answers))
    monkeypatch.setattr(module, "run", lambda _url, **kwargs:
                        used.append((kwargs["voice"], kwargs["translation_model"]))
                        or tmp_path / "video.mp4")
    monkeypatch.setattr(module.os, "chdir", lambda _path: None)

    assert module.main(["--voice", "custom-voice"]) == 0
    assert used == [("custom-voice", "model-b")]
    assert prompts == ["\n> ", "YouTube URLを貼ってください:\n\n> "]


def test_interactive_registry_error_is_reported_without_url_or_run(monkeypatch, capsys):
    module = _module()
    prompts = []
    monkeypatch.setattr(module, "_available_aivis_voices", lambda: [])
    monkeypatch.setattr(module, "load_codex_models", lambda: (_ for _ in ()).throw(
        ValueError("Codex model registry could not be loaded: missing.json")))
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "")
    monkeypatch.setattr(module, "run", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("run must not be reached")))
    monkeypatch.setattr(module.os, "chdir", lambda _path: None)

    assert module.main([]) == 1
    captured = capsys.readouterr()
    assert captured.out.endswith(
        "Translation model selection failed: "
        "Codex model registry could not be loaded: missing.json\n")
    assert captured.err == ""
    assert prompts == ["\n> "]


class _TTYBuffer(io.StringIO):
    def __init__(self, is_tty):
        super().__init__()
        self._is_tty = is_tty

    def isatty(self):
        return self._is_tty


def test_spinner_is_disabled_for_non_tty(monkeypatch):
    module = _module()
    output = _TTYBuffer(False)
    monkeypatch.setattr(module.sys, "stdout", output)
    with module._spinner("Translation", interval=0.001):
        time.sleep(0.005)
    assert output.getvalue() == ""


def test_spinner_preserves_callback_stdout_without_collision(monkeypatch):
    module = _module()
    output = _TTYBuffer(True)
    monkeypatch.setattr(module.sys, "stdout", output)

    def callback():
        time.sleep(0.005)
        print("Created translation chunks")

    module._call_stage("Translation", callback)
    rendered = output.getvalue()
    assert "Created translation chunks\n" in rendered
    assert rendered.rfind("Translation") < rendered.index("Created translation chunks")


@pytest.mark.parametrize("raises", [False, True])
def test_spinner_cleanup_on_completion_and_exception(monkeypatch, raises):
    module = _module()
    output = _TTYBuffer(True)
    monkeypatch.setattr(module.sys, "stdout", output)

    def exercise():
        with module._spinner("Translation", interval=0.001):
            time.sleep(0.005)
            if raises:
                raise RuntimeError("boom")

    if raises:
        with pytest.raises(RuntimeError, match="boom"):
            exercise()
    else:
        exercise()
    assert not any(thread.name == "dub-stage-spinner" for thread in threading.enumerate())
    assert "Translation" in output.getvalue()


def test_default_max_repair_rounds_is_five():
    assert inspect.signature(_module().run).parameters["max_repair_rounds"].default == 5


def test_default_tts_workers_is_four_and_rejects_zero():
    module = _module()
    assert inspect.signature(module.run).parameters["tts_workers"].default == 4
    with pytest.raises(ValueError, match="at least 1"):
        module.run("https://youtu.be/abc123", tts_workers=0, stages={})


def test_cli_forwards_tts_workers(monkeypatch, tmp_path):
    module = _module()
    used = []
    monkeypatch.setattr(module, "run", lambda _url, **kwargs:
                        used.append(kwargs["tts_workers"]) or tmp_path / "video.mp4")
    monkeypatch.setattr(module.os, "chdir", lambda _path: None)
    assert module.main(["--url", "OEkxKdhtQng", "--tts-workers", "1"]) == 0
    assert used == [1]


def test_invalid_url_does_not_advertise_stale_diagnostic(tmp_path, capsys):
    module = _module()
    stale = tmp_path / "previous/.cache/diagnostic.json"
    stale.parent.mkdir(parents=True)
    stale.write_text("previous run")
    assert module.main(["--url", "https://example.com/not-youtube",
                        "--output-dir", str(tmp_path)]) == 1
    output = capsys.readouterr().out
    assert "Diagnostic:" not in output
    assert stale.read_text() == "previous run"


def test_success_writes_diagnostics_and_zero_quality_summary(tmp_path):
    module = _module()
    job = tmp_path / "abc123"
    def audio():
        path = job / ".cache/work/07_audio/dub_audio_manifest.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"warnings_count": 0, "items": []}))
    stages = {name: (lambda: None) for name in
              ("Prepare", "Translation", "Build", "Preflight", "Audio", "Mux")}
    stages["TTS"] = lambda: {"run_metrics": {"failed_units": 0, "fit_ng_count": 0}, "items": []}
    stages["Audio"] = audio
    module.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)
    summary = json.loads((job / ".cache/diagnostic.json").read_text())
    assert summary["final"]["success"] is True
    assert summary["audio_qa"] == {"warnings_count": 0, "clipped_count": 0, "overflow_count": 0}
    assert (job / ".cache/diagnostic.json").exists()


@pytest.mark.parametrize("mux_diagnostic", [
    {"source_video_codec": "av1", "output_video_codec": "h264",
     "video_mode": "transcode", "compatibility_fallback_used": True},
    {"source_video_codec": "av1", "output_video_codec": "h264", "video_mode": "copy",
     "compatibility_task_started": True, "compatibility_cache_reused": False,
     "compatibility_background_used": True, "compatibility_encoder": "libx264",
     "compatibility_transcode_seconds": 67.0, "compatibility_wait_seconds": 0.2,
     "compatibility_failure": None, "compatibility_fallback_used": True,
     "compatibility_synchronous_fallback_used": False},
    {"source_video_codec": "h264", "output_video_codec": "h264",
     "video_mode": "copy", "compatibility_fallback_used": False},
])
def test_mux_codec_decision_is_in_primary_diagnostics(tmp_path, mux_diagnostic):
    module = _module()
    job = tmp_path / "abc123"

    def audio():
        path = job / ".cache/work/07_audio/dub_audio_manifest.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"warnings_count": 0, "items": []}))

    stages = {name: (lambda: None) for name in
              ("Prepare", "Translation", "Build", "Preflight")}
    stages.update(TTS=lambda: {
        "run_metrics": {"failed_units": 0, "fit_ng_count": 0}, "items": []},
        Audio=audio, Mux=lambda: mux_diagnostic)

    module.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)

    summary = json.loads((job / ".cache/diagnostic.json").read_text())
    mux_result = next(stage for stage in summary["stages"]
                      if stage["name"] == "Mux")["result"]
    diagnostic = (job / ".cache/diagnostic.json").read_text()
    for key, value in mux_diagnostic.items():
        rendered = str(value).lower()
        assert key in mux_result and rendered in mux_result.lower()
        assert key in diagnostic and rendered in diagnostic.lower()
    assert "'video_codec':" not in mux_result
    assert "'video_codec':" not in diagnostic


@pytest.mark.parametrize("acquisition,expected", [
    ({"source_reused": False,
      "attempted_strategies": ["yt-dlp-default", "youtube-android-vr"],
      "strategy_failures": ["yt-dlp-default:download:http_403=true"],
      "successful_strategy": "youtube-android-vr"},
     ["attempted_strategies=yt-dlp-default,youtube-android-vr",
      "successful_strategy=youtube-android-vr"]),
    ({"source_reused": True, "attempted_strategies": [], "strategy_failures": []},
     ["source_reused=true"]),
])
def test_success_diagnostic_has_compact_acquisition_summary(tmp_path, acquisition, expected):
    module = _module()
    job = tmp_path / "abc123"

    def prepare():
        path = job / ".cache/work/01_source/job.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"acquisition": acquisition}))

    def audio():
        path = job / ".cache/work/07_audio/dub_audio_manifest.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"warnings_count": 0, "items": []}))

    stages = {name: (lambda: None) for name in
              ("Translation", "Build", "Preflight", "Mux")}
    stages.update(Prepare=prepare, TTS=lambda: {
        "run_metrics": {"failed_units": 0, "fit_ng_count": 0}, "items": []}, Audio=audio)
    module.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)
    diagnostic = (job / ".cache/diagnostic.json").read_text()
    summary = json.loads((job / ".cache/diagnostic.json").read_text())
    prepare_result = next(stage for stage in summary["stages"]
                          if stage["name"] == "Prepare")["result"]
    for item in expected:
        assert item in diagnostic
        assert item in prepare_result


def test_ng_fails_before_audio_and_finalizes_diagnostic(tmp_path):
    module = _module()
    calls = []
    stages = {name: (lambda name=name: calls.append(name)) for name in
              ("Prepare", "Translation", "Build", "Preflight", "Audio", "Mux")}
    stages["TTS"] = lambda: {"run_metrics": {"failed_units": 0, "fit_ng_count": 1},
                              "items": [{"segment_id": "s1", "fit_status": "ng",
                                         "final_tts_duration": 1.5}]}
    with pytest.raises(RuntimeError, match="no repair stage"):
        module.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)
    assert "Audio" not in calls and "Mux" not in calls
    text = (tmp_path / "abc123/.cache/diagnostic.json").read_text()
    assert "Repair #1" in text
    assert "segment_id" in text


def test_closed_repair_loop_reaches_zero_clip_success(tmp_path):
    module = _module()
    job = tmp_path / "abc123"
    calls, tts_round = [], iter([
        {"tts_provider": "edge", "run_metrics": {"failed_units": 0, "fit_ng_count": 1,
          "generated_units": 2, "reused_units": 0}, "items": [
            {"segment_id": "keep", "fit_status": "ok", "final_tts_duration": .7},
            {"segment_id": "repair", "start": 1, "end": 2, "text": "長い文",
             "available_duration": 1, "raw_tts_duration": 1.4,
             "final_tts_duration": 1.4, "rate": "+0%", "fit_status": "ng"}]},
        {"tts_provider": "edge", "run_metrics": {"failed_units": 0, "fit_ng_count": 0,
          "generated_units": 1, "reused_units": 1}, "items": [
            {"segment_id": "keep", "status": "reused", "fit_status": "ok", "final_tts_duration": .7},
            {"segment_id": "repair", "status": "generated", "fit_status": "ok",
             "final_tts_duration": .8}]},
    ])
    def audio():
        calls.append("Audio")
        path = job / ".cache/work/07_audio/dub_audio_manifest.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"warnings_count": 0, "items": [
            {"clipped": False, "timing_status": "ok"}]}))
    stages = {name: (lambda name=name: calls.append(name)) for name in
              ("Prepare", "Translation", "Build", "Preflight", "Mux")}
    stages.update(TTS=lambda: next(tts_round), Repair=lambda: [{"segment_id": "repair",
        "text_before": "長い文", "text_after": "短文", "target_chars": 2}], Audio=audio)
    module.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)
    summary = json.loads((job / ".cache/diagnostic.json").read_text())
    assert "Mux" in calls
    assert summary["quality"]["tts_aggregate"]["fit_ng_count"] == 0
    assert summary["quality"]["tts_aggregate"]["reused_units"] == 1
    assert summary["audio_qa"] == {"warnings_count": 0, "clipped_count": 0, "overflow_count": 0}
    assert summary["repairs"][0]["duration_after"] == .8
    assert "items" not in next(x for x in summary["stages"] if x["name"] == "TTS")["result"]


def test_remaining_ng_after_five_rounds_never_muxes(tmp_path):
    module = _module()
    calls = []
    ng = {"run_metrics": {"failed_units": 0, "fit_ng_count": 1},
          "items": [{"segment_id": "x", "fit_status": "ng",
                     "final_tts_duration": 1.5}]}
    stages = {name: (lambda name=name: calls.append(name)) for name in
              ("Prepare", "Translation", "Build", "Preflight", "Audio", "Mux")}
    stages.update(TTS=lambda: ng, Repair=lambda: calls.append("Repair") or [])
    with pytest.raises(RuntimeError, match="no new translation text"):
        module.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)
    assert calls.count("Repair") == 1
    assert "Audio" not in calls and "Mux" not in calls


@pytest.mark.parametrize("success_round", [3, 4, 5])
def test_repair_can_succeed_in_rounds_three_through_five(tmp_path, success_round):
    module = _module()
    calls = []
    tts_call = 0

    def tts():
        nonlocal tts_call
        duration = 2.0 - (0.1 * tts_call)
        fit_status = "ok" if tts_call == success_round else "ng"
        tts_call += 1
        return {"run_metrics": {"failed_units": 0,
                                 "fit_ng_count": int(fit_status == "ng")},
                "items": [{"segment_id": "x", "start": 0,
                           "end": 2.0 - .1 * success_round,
                           "fit_status": fit_status,
                           "final_tts_duration": duration}]}

    def audio():
        calls.append("Audio")
        path = tmp_path / "abc123/.cache/work/07_audio/dub_audio_manifest.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"warnings_count": 0, "items": []}))

    stages = {name: (lambda name=name: calls.append(name)) for name in
              ("Prepare", "Translation", "Build", "Preflight", "Mux")}
    stages.update(TTS=tts, Repair=lambda: calls.append("Repair") or [{
        "segment_id": "x", "text_before": "long", "text_after": "short"}],
        Audio=audio)

    module.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)

    assert calls.count("Repair") == success_round
    assert "Audio" in calls and "Mux" in calls


def test_unchanged_repair_stops_before_repeating_codex_call(tmp_path):
    module = _module(); calls = []
    ng = {"run_metrics": {"failed_units": 0, "fit_ng_count": 1}, "items": [
        {"segment_id": "x", "text": "same", "fit_status": "ng", "final_tts_duration": 2.0}]}
    stages = {name: (lambda name=name: calls.append(name)) for name in
              ("Prepare", "Translation", "Build", "Preflight", "Audio", "Mux")}
    stages["TTS"] = lambda: ng
    stages["Repair"] = lambda: calls.append("Repair") or [{"segment_id": "x",
        "text_before": "same", "text_after": "same"}]
    with pytest.raises(RuntimeError, match="no new translation text"):
        module.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)
    assert calls.count("Repair") == 1
    assert "Audio" not in calls and "Mux" not in calls


def test_unchanged_repair_text_is_not_repeated(tmp_path):
    module = _module(); calls = []
    texts = iter([
        ("最高ですよね。", "最高ですよね。"),
        ("最高ですよね。", "最高ですよ。"),
        ("最高ですよ。", "最高です。"),
        ("最高です。", "最高。"),
    ])
    tts_results = iter([
        {"run_metrics": {"failed_units": 0, "fit_ng_count": 1}, "items": [
            {"segment_id": "utt_0014", "fit_status": "ng", "final_tts_duration": 1.235375}]},
        {"run_metrics": {"failed_units": 0, "fit_ng_count": 1}, "items": [
            {"segment_id": "utt_0014", "fit_status": "ng", "final_tts_duration": 1.235375}]},
        {"run_metrics": {"failed_units": 0, "fit_ng_count": 1}, "items": [
            {"segment_id": "utt_0014", "fit_status": "ng", "final_tts_duration": 1.230375}]},
        {"run_metrics": {"failed_units": 0, "fit_ng_count": 1}, "items": [
            {"segment_id": "utt_0014", "fit_status": "ng", "final_tts_duration": 1.1}]},
        {"run_metrics": {"failed_units": 0, "fit_ng_count": 0}, "items": [
            {"segment_id": "utt_0014", "fit_status": "ok", "final_tts_duration": .8}]},
    ])

    def repair():
        calls.append("Repair")
        before, after = next(texts)
        return [{"segment_id": "utt_0014", "text_before": before,
                 "text_after": after, "target_chars": 5}]

    def audio():
        calls.append("Audio")
        path = tmp_path / "abc123/.cache/work/07_audio/dub_audio_manifest.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"warnings_count": 0, "items": []}))

    stages = {name: (lambda name=name: calls.append(name)) for name in
              ("Prepare", "Translation", "Build", "Preflight", "Mux")}
    stages.update(TTS=lambda: next(tts_results), Repair=repair, Audio=audio)

    with pytest.raises(RuntimeError, match="no new translation text"):
        module.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)
    assert calls.count("Repair") == 1
    assert "Audio" not in calls and "Mux" not in calls


def test_tighten_repair_target_is_gradual_each_round(tmp_path):
    module = _module()
    retry = tmp_path / "duration_retry_required.jsonl"
    retry.write_text(json.dumps({"segment_id": "utt_0014", "target_chars": 5}) + "\n")

    targets = []
    previous = 5
    for _round in range(4):
        module._tighten_repair_targets(retry, {"utt_0014": previous})
        previous = json.loads(retry.read_text())["target_chars"]
        targets.append(previous)

    assert targets == [4, 3, 2, 1]


def test_duration_no_progress_runs_all_five_rounds(tmp_path):
    module = _module(); calls = []
    durations = iter([2.0, 1.995, 1.99, 1.985, 1.98, 1.975])

    def tts():
        return {"run_metrics": {"failed_units": 0, "fit_ng_count": 1}, "items": [
            {"segment_id": "x", "fit_status": "ng",
             "final_tts_duration": next(durations)}]}

    stages = {name: (lambda name=name: calls.append(name)) for name in
              ("Prepare", "Translation", "Build", "Preflight", "Audio", "Mux")}
    stages.update(TTS=tts, Repair=lambda: calls.append("Repair") or [{
        "segment_id": "x", "text_before": "long", "text_after": "short"}])

    with pytest.raises(RuntimeError, match="no measurable duration improvement"):
        module.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)

    assert calls.count("Repair") == 1
    assert "Audio" not in calls and "Mux" not in calls


def test_tts_stage_summary_does_not_duplicate_segment_items():
    module = _module()
    result = module._stage_result("TTS", {"tts_provider": "edge", "items": [
        {"segment_id": str(index), "text": "長文" * 100} for index in range(1000)],
        "run_metrics": {"selected_units": 1000, "generated_units": 1000,
                        "reused_units": 0, "failed_units": 0, "fit_ng_count": 0}})
    assert result == {"provider": "edge", "selected_units": 1000, "generated_units": 1000,
                      "reused_units": 0, "failed_units": 0, "fit_ng_count": 0}


def test_failed_tts_details_are_diagnostic_and_stop_audio_mux(tmp_path):
    module = _module()
    calls = []
    stages = {name: (lambda name=name: calls.append(name)) for name in
              ("Prepare", "Translation", "Build", "Preflight", "Audio", "Mux")}
    stages["TTS"] = lambda: {
        "run_metrics": {"failed_units": 1, "fit_ng_count": 0},
        "items": [{"status": "failed", "segment_id": "utt_0002", "start": 7.86,
                   "end": 9.97, "text": ">>", "error_type": "EdgeTTSError",
                   "error_message": "Edge TTS request failed.", "coalesced": False,
                   "provider_internal": "must not leak"}],
    }

    with pytest.raises(RuntimeError, match="TTS failed_units=1"):
        module.run("https://youtu.be/abc123", output_dir=str(tmp_path), stages=stages)

    assert "Audio" not in calls and "Mux" not in calls
    summary = json.loads((tmp_path / "abc123/.cache/diagnostic.json").read_text())
    assert summary["failed_tts_items"] == [{
        "segment_id": "utt_0002", "start": 7.86, "end": 9.97, "text": ">>",
        "error_type": "EdgeTTSError", "error_message": "Edge TTS request failed.",
        "coalesced": False,
    }]
    diagnostic = (tmp_path / "abc123" / ".cache/diagnostic.json").read_text()
    assert "failed_tts_items" in diagnostic
    assert "utt_0002" in diagnostic
    assert "provider_internal" not in diagnostic


def test_bare_video_id_is_canonicalized(tmp_path):
    module = _module()
    captured = {}
    stages = {name: (lambda: None) for name in
              ("Translation", "Build", "Preflight", "Audio", "Mux")}
    stages["Prepare"] = lambda: captured.update(url="called")
    stages["TTS"] = lambda: {"run_metrics": {"failed_units": 0, "fit_ng_count": 0}, "items": []}
    def audio():
        path = tmp_path / "OEkxKdhtQng/.cache/work/07_audio/dub_audio_manifest.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"warnings_count": 0, "items": []}))
    stages["Audio"] = audio
    result = module.run("OEkxKdhtQng", output_dir=str(tmp_path), stages=stages)
    summary = json.loads((tmp_path / "OEkxKdhtQng/.cache/diagnostic.json").read_text())
    assert result == tmp_path / "OEkxKdhtQng/dubbed_video.mp4"
    assert summary["run"]["input_url"] == "https://www.youtube.com/watch?v=OEkxKdhtQng"
