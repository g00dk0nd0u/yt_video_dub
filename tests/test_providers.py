import json
import subprocess
from pathlib import Path

import pytest


def test_provider_selection_and_existing_aivis_route():
    from providers import translation_provider, tts_provider

    assert translation_provider("codex_cli").__name__ == "translate_job"
    assert tts_provider("edge").__name__ == "EdgeTTSProvider"
    assert tts_provider("aivis")(base_url="http://aivis/", speaker_id=7) == {
        "tts_provider": "aivis", "base_url": "http://aivis", "voice": "7", "speaker_id": 7,
    }
    with pytest.raises(ValueError, match="Unknown"):
        tts_provider("other")


def _translation_job(tmp_path):
    input_dir = tmp_path / "repo/job/03_translation_input"
    output_dir = tmp_path / "repo/job/04_translation_output"
    input_dir.mkdir(parents=True)
    source = {"segment_id": "u1", "start": 0.0, "end": 1.0,
              "duration": 1.0, "text": "hello"}
    (input_dir / "chunk_0001.txt").write_text(json.dumps(source) + "\n")
    manifest = input_dir / "manifest.json"
    manifest.write_text(json.dumps({"total_segments": 1,
                                    "chunks": [{"file": "chunk_0001.txt"}]}))
    rules = tmp_path / "rules.md"
    rules.write_text("rules")
    return input_dir, output_dir, manifest, rules, source


def test_codex_missing(tmp_path, monkeypatch):
    from providers.translation import codex_cli

    args = _translation_job(tmp_path)
    monkeypatch.setattr(codex_cli.shutil, "which", lambda _: None)
    with pytest.raises(codex_cli.CodexTranslationError, match="not found"):
        codex_cli.translate_job(input_dir=args[0], output_dir=args[1],
                                manifest_path=args[2], rules_path=args[3])


@pytest.mark.parametrize("mode", ["valid", "missing", "metadata", "malformed", "nonzero"])
def test_codex_validation_and_isolation(tmp_path, monkeypatch, mode):
    from providers.translation import codex_cli

    input_dir, output_dir, manifest, rules, source = _translation_job(tmp_path)
    monkeypatch.setattr(codex_cli.shutil, "which", lambda _: "/usr/bin/codex")
    observed = {}

    def runner(command, **kwargs):
        workspace = Path(kwargs["cwd"])
        observed["workspace"] = workspace
        observed["command"] = command
        if mode not in {"missing", "nonzero"}:
            translated = dict(source, text="こんにちは")
            if mode == "metadata":
                translated["start"] = 0.2
            content = "not json\n" if mode == "malformed" else json.dumps(translated) + "\n"
            (workspace / "output/chunk_0001.txt").write_text(content)
        return type("Result", (), {"returncode": 1 if mode == "nonzero" else 0})()

    if mode == "valid":
        metadata = codex_cli.translate_job(
            input_dir=input_dir, output_dir=output_dir, manifest_path=manifest,
            rules_path=rules, runner=runner)
        assert metadata == {"provider": "codex_cli", "model": "gpt-6-luna",
                            "chunk_count": 1, "cache_hits": 0, "cache_misses": 1,
                            "status": "completed"}
        assert json.loads((output_dir / "chunk_0001.txt").read_text())["text"] == "こんにちは"
        assert observed["workspace"] != input_dir.parents[1]
        assert "--skip-git-repo-check" in observed["command"]
        assert observed["command"][observed["command"].index("-C") + 1] == str(
            observed["workspace"]
        )
        assert observed["command"][observed["command"].index("--model") + 1] == "gpt-6-luna"
    else:
        with pytest.raises(codex_cli.CodexTranslationError):
            codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
                                    manifest_path=manifest, rules_path=rules, runner=runner)
        assert not (output_dir / "chunk_0001.txt").exists()


def test_codex_translation_timeout_is_bounded_and_sanitized(tmp_path, monkeypatch):
    from providers.translation import codex_cli

    input_dir, output_dir, manifest, rules, _ = _translation_job(tmp_path)
    monkeypatch.setattr(codex_cli.shutil, "which", lambda _: "/usr/bin/codex")
    observed = {}

    def runner(command, **kwargs):
        observed.update(kwargs)
        raise subprocess.TimeoutExpired(
            command, kwargs["timeout"], output="private source", stderr="secret token")

    with pytest.raises(codex_cli.CodexTranslationError) as error:
        codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
                                manifest_path=manifest, rules_path=rules, runner=runner)
    assert observed["timeout"] == codex_cli.CODEX_TIMEOUT_SECONDS
    assert "timed out" in str(error.value)
    assert "private source" not in str(error.value)
    assert "secret token" not in str(error.value)
    assert "no automatic retry" in str(error.value)


def test_codex_nonzero_exit_diagnostic_includes_only_exit_code(tmp_path, monkeypatch):
    from providers.translation import codex_cli

    input_dir, output_dir, manifest, rules, _ = _translation_job(tmp_path)
    monkeypatch.setattr(codex_cli.shutil, "which", lambda _: "/usr/bin/codex")

    def runner(command, **kwargs):
        return type("Result", (), {"returncode": 17, "stdout": "private source",
                                   "stderr": "secret token"})()

    with pytest.raises(codex_cli.CodexTranslationError, match="exited with code 17") as error:
        codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
                                manifest_path=manifest, rules_path=rules, runner=runner)
    assert "private source" not in str(error.value)
    assert "secret token" not in str(error.value)


def test_codex_cannot_rewrite_validation_source(tmp_path, monkeypatch):
    from providers.translation import codex_cli

    input_dir, output_dir, manifest, rules, source = _translation_job(tmp_path)
    monkeypatch.setattr(codex_cli.shutil, "which", lambda _: "/usr/bin/codex")

    def runner(command, **kwargs):
        workspace = Path(kwargs["cwd"])
        changed = dict(source, start=9.0, text="改変")
        content = json.dumps(changed) + "\n"
        (workspace / "input/chunk_0001.txt").write_text(content)
        (workspace / "output/chunk_0001.txt").write_text(content)
        return type("Result", (), {"returncode": 0})()

    with pytest.raises(codex_cli.CodexTranslationError):
        codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
                                manifest_path=manifest, rules_path=rules, runner=runner)
    assert json.loads((input_dir / "chunk_0001.txt").read_text()) == source
    assert not (output_dir / "chunk_0001.txt").exists()


def test_codex_reports_progress_per_chunk(tmp_path, monkeypatch):
    from providers.translation import codex_cli

    input_dir, output_dir, manifest, rules, source = _translation_job(tmp_path)
    second = dict(source, segment_id="u2", text="world")
    (input_dir / "chunk_0002.txt").write_text(json.dumps(second) + "\n")
    manifest.write_text(json.dumps({"total_segments": 2, "chunks": [
        {"file": "chunk_0001.txt"}, {"file": "chunk_0002.txt"}
    ]}))
    monkeypatch.setattr(codex_cli.shutil, "which", lambda _: "/usr/bin/codex")
    observed_inputs = []

    def runner(command, **kwargs):
        workspace = Path(kwargs["cwd"])
        input_files = list((workspace / "input").iterdir())
        observed_inputs.append([path.name for path in input_files])
        item = source if input_files[0].name == "chunk_0001.txt" else second
        (workspace / "output" / input_files[0].name).write_text(
            json.dumps(dict(item, text="こんにちは")) + "\n")
        return type("Result", (), {"returncode": 0})()

    progress = []
    codex_cli.translate_job(
        input_dir=input_dir, output_dir=output_dir, manifest_path=manifest,
        rules_path=rules, runner=runner,
        progress_callback=lambda completed, total: progress.append((completed, total)),
    )
    assert progress == [(1, 2), (2, 2)]
    assert observed_inputs == [["chunk_0001.txt"], ["chunk_0002.txt"]]


def test_codex_translation_batches_250_segments_into_five_calls_and_reuses_cache(tmp_path, monkeypatch):
    from providers.translation import codex_cli

    input_dir = tmp_path / "input"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    chunks = []
    for chunk_index in range(5):
        filename = f"chunk_{chunk_index + 1:04}.txt"
        rows = [
            {"segment_id": f"u{chunk_index * 50 + offset}",
             "start": chunk_index * 50 + offset, "end": chunk_index * 50 + offset + 1,
             "duration": 1, "text": f"source {chunk_index * 50 + offset}"}
            for offset in range(50)
        ]
        (input_dir / filename).write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        chunks.append({"file": filename})
    manifest = input_dir / "manifest.json"
    manifest.write_text(json.dumps({"total_segments": 250, "chunks": chunks}), encoding="utf-8")
    rules = tmp_path / "rules.md"
    rules.write_text("rules", encoding="utf-8")
    monkeypatch.setattr(codex_cli.shutil, "which", lambda _: "/usr/bin/codex")
    calls = []
    contexts = []

    def runner(command, **kwargs):
        workspace = Path(kwargs["cwd"])
        contexts.append(json.loads((workspace / "context.json").read_text(encoding="utf-8")))
        source_file = next((workspace / "input").iterdir())
        calls.append(source_file.name)
        translated = [
            dict(row, text="翻訳") for row in
            codex_cli.load_jsonl(source_file)
        ]
        (workspace / "output" / source_file.name).write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in translated),
            encoding="utf-8",
        )
        return type("Result", (), {"returncode": 0})()

    first = codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
                                    manifest_path=manifest, rules_path=rules, runner=runner,
                                    context_title="Lesson title")
    assert len(calls) == 5
    assert first["cache_misses"] == 5
    assert contexts[0]["title"] == "Lesson title"
    assert len(contexts[0]["next_source"]) == 2
    assert json.loads(next((output_dir / ".codex_cache").glob("*.json")).read_text())["content"]
    second = codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
                                     manifest_path=manifest, rules_path=rules, runner=runner,
                                     context_title="Lesson title")
    assert len(calls) == 5
    assert second["cache_hits"] == 5

    changed_path = input_dir / "chunk_0003.txt"
    rows = codex_cli.load_jsonl(changed_path)
    rows[25]["text"] = "updated source"
    changed_path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    third = codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
                                    manifest_path=manifest, rules_path=rules, runner=runner,
                                    context_title="Lesson title")
    assert len(calls) == 6
    assert third["cache_hits"] == 4
    assert third["cache_misses"] == 1

    model_changed = codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
                                            manifest_path=manifest, rules_path=rules,
                                            runner=runner, context_title="Lesson title",
                                            model="gpt-6.1-terra")
    assert len(calls) == 11
    assert model_changed["cache_hits"] == 0
    rules.write_text("changed rules", encoding="utf-8")
    rules_changed = codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
                                            manifest_path=manifest, rules_path=rules,
                                            runner=runner, context_title="Lesson title",
                                            model="gpt-6.1-terra")
    assert len(calls) == 16
    assert rules_changed["cache_misses"] == 5
    context_changed = codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
                                              manifest_path=manifest, rules_path=rules,
                                              runner=runner, context_title="Other title",
                                              model="gpt-6.1-terra")
    assert len(calls) == 21
    assert context_changed["cache_misses"] == 5


def test_codex_partial_resume_keeps_old_outputs_and_reuses_successful_cache(tmp_path, monkeypatch):
    from providers.translation import codex_cli

    input_dir, output_dir, manifest, rules, source = _translation_job(tmp_path)
    second = dict(source, segment_id="u2", start=1.0, end=2.0, text="world")
    (input_dir / "chunk_0002.txt").write_text(json.dumps(second) + "\n")
    manifest.write_text(json.dumps({"total_segments": 2, "chunks": [
        {"file": "chunk_0001.txt"}, {"file": "chunk_0002.txt"}
    ]}))
    output_dir.mkdir()
    old_output = json.dumps(dict(source, text="previous good output")) + "\n"
    (output_dir / "chunk_0001.txt").write_text(old_output)
    monkeypatch.setattr(codex_cli.shutil, "which", lambda _: "/usr/bin/codex")
    first_calls = []

    def failing_runner(command, **kwargs):
        workspace = Path(kwargs["cwd"])
        name = next((workspace / "input").iterdir()).name
        first_calls.append(name)
        if name == "chunk_0002.txt":
            return type("Result", (), {"returncode": 1})()
        (workspace / "output" / name).write_text(
            json.dumps(dict(source, text="new translation")) + "\n")
        return type("Result", (), {"returncode": 0})()

    with pytest.raises(codex_cli.CodexTranslationError):
        codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
                                manifest_path=manifest, rules_path=rules, runner=failing_runner)
    assert first_calls == ["chunk_0001.txt", "chunk_0002.txt"]
    assert (output_dir / "chunk_0001.txt").read_text() == old_output

    retry_calls = []

    def retry_runner(command, **kwargs):
        workspace = Path(kwargs["cwd"])
        name = next((workspace / "input").iterdir()).name
        retry_calls.append(name)
        item = second if name == "chunk_0002.txt" else source
        (workspace / "output" / name).write_text(
            json.dumps(dict(item, text="translated")) + "\n")
        return type("Result", (), {"returncode": 0})()

    result = codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
                                     manifest_path=manifest, rules_path=rules, runner=retry_runner)
    assert retry_calls == ["chunk_0002.txt"]
    assert result["cache_hits"] == 1
    assert result["cache_misses"] == 1
    assert json.loads((output_dir / "chunk_0001.txt").read_text())["text"] == "new translation"


def test_repaired_translation_is_preserved_by_later_cache_resume(tmp_path, monkeypatch):
    from providers.translation import codex_cli

    input_dir, output_dir, manifest, rules, source = _translation_job(tmp_path)
    monkeypatch.setattr(codex_cli.shutil, "which", lambda _: "/usr/bin/codex")

    def initial_runner(command, **kwargs):
        workspace = Path(kwargs["cwd"])
        (workspace / "output/chunk_0001.txt").write_text(
            json.dumps(dict(source, text="初訳")) + "\n", encoding="utf-8")
        return type("Result", (), {"returncode": 0})()

    codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
                            manifest_path=manifest, rules_path=rules, runner=initial_runner,
                            context_title="Title")
    retry_path = tmp_path / "retry.jsonl"
    retry_path.write_text(json.dumps({"segment_id": "u1", "target_chars": 5}) + "\n")
    repair_input = {}

    def repair_runner(command, **kwargs):
        workspace = Path(kwargs["cwd"])
        rows = codex_cli.load_jsonl(workspace / "input/duration_retry_required.jsonl")
        repair_input.update(rows[0])
        (workspace / "output/duration_retry_required.jsonl").write_text(
            json.dumps(dict(rows[0], text="修正版"), ensure_ascii=False) + "\n",
            encoding="utf-8")
        return type("Result", (), {"returncode": 0})()

    codex_cli.repair_translations(
        retry_path=retry_path, input_dir=input_dir, output_dir=output_dir,
        manifest_path=manifest, rules_path=rules, runner=repair_runner, context_title="Title",
    )
    assert repair_input["source_text"] == "hello"
    assert repair_input["text"] == "初訳"
    resumed = codex_cli.translate_job(
        input_dir=input_dir, output_dir=output_dir, manifest_path=manifest, rules_path=rules,
        runner=lambda *_args, **_kwargs: pytest.fail("repaired cache should be reused"),
        context_title="Title",
    )
    assert resumed["cache_hits"] == 1
    assert json.loads((output_dir / "chunk_0001.txt").read_text())["text"] == "修正版"


@pytest.mark.parametrize("model", ["gpt-6.2-sol", "future-model-test"])
def test_codex_model_is_passed_as_argv_and_recorded(tmp_path, monkeypatch, model):
    from providers.translation import codex_cli

    input_dir, output_dir, manifest, rules, source = _translation_job(tmp_path)
    monkeypatch.setattr(codex_cli.shutil, "which", lambda _: "/usr/bin/codex")
    commands = []

    def runner(command, **kwargs):
        commands.append(command)
        workspace = Path(kwargs["cwd"])
        (workspace / "output/chunk_0001.txt").write_text(
            json.dumps(dict(source, text="こんにちは")) + "\n")
        return type("Result", (), {"returncode": 0})()

    metadata = codex_cli.translate_job(input_dir=input_dir, output_dir=output_dir,
        manifest_path=manifest, rules_path=rules, runner=runner, model=model)
    assert commands[0][commands[0].index("--model") + 1] == model
    assert metadata["model"] == model


def test_aivis_cache_rejects_edge_manifest(load_script):
    module = load_script("06_generate_tts_segments.py")
    segment = {"segment_id": "u1", "start": 0.0, "end": 1.0, "text": "訳"}
    assert not module._is_reusable_tts(
        segment, segment, {"tts_provider": "edge", "voice": "x"},
        {"tts_provider": "aivis", "voice": "1", "speaker_id": 1,
         "base_url": "http://aivis"})
