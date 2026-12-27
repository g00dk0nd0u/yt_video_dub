"""Translate a complete job through Codex CLI in an isolated workspace."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

from codex_models import DEFAULT_CODEX_MODEL_ID
from translation_handoff import load_jsonl, load_manifest, validate_chunk_pair


class CodexTranslationError(RuntimeError):
    """An actionable automatic-translation failure."""


CODEX_TIMEOUT_SECONDS = 600


def _task_text() -> str:
    return (
        "Read translation_mode.md and context.json. Use context.json only as read-only "
        "context for terminology and continuity; translate only the JSONL file in input/. "
        "Write the translated JSONL to output/ using exactly the same filenames. "
        "Preserve line order and segment_id, start, end, and duration exactly. "
        "Change only text from English to concise natural spoken Japanese. "
        "Do not write commentary or any other files."
    )


def _chunk_context(
    chunk_names: list[str],
    original_sources: dict[str, list[dict]],
    index: int,
    name: str,
    title: str | None,
) -> dict:
    previous_rows = original_sources[chunk_names[index - 2]][-2:] if index > 1 else []
    next_rows = original_sources[chunk_names[index]][:2] if index < len(chunk_names) else []
    return {
        "title": title,
        "previous_source": [
            {"segment_id": row.get("segment_id"), "text": row.get("text")} for row in previous_rows
        ],
        "next_source": [
            {"segment_id": row.get("segment_id"), "text": row.get("text")} for row in next_rows
        ],
        "target_chunk": name,
    }


def _chunk_fingerprint(
    name: str,
    source_path: Path,
    row_count: int,
    model: str,
    rules_hash: str,
    context: dict,
) -> str:
    payload = {
        "schema": 1,
        "source": hashlib.sha256(source_path.read_bytes()).hexdigest(),
        "model": model,
        "rules": rules_hash,
        "context": context,
        "settings": {"max_segments": row_count, "context_window": 2},
        "task": _task_text(),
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


def _codex_command(executable: str, workspace: Path, task: str, model: str | None) -> list[str]:
    command = [executable, "exec", "--model", model or DEFAULT_CODEX_MODEL_ID]
    command.extend(["--ephemeral", "--sandbox", "workspace-write",
                    "--skip-git-repo-check", "-C", str(workspace), task])
    return command


def _failure_message(action: str, model: str | None, returncode: int) -> str:
    message = f"Codex CLI {action} exited with code {returncode}."
    if model is not None:
        return (message + f" Verify that your Codex account can access model '{model}', "
                "or explicitly select an available model.")
    if action == "translation":
        return message + " Verify that Codex CLI is signed in and available."
    return message + " Verify Codex CLI authentication and usage limits."


def _run_codex(command: list[str], workspace: Path, action: str, model: str | None,
               runner: Callable[..., subprocess.CompletedProcess]) -> subprocess.CompletedProcess:
    try:
        result = runner(command, cwd=workspace, capture_output=True, text=True,
                        timeout=CODEX_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise CodexTranslationError(
            f"Codex CLI {action} timed out after {CODEX_TIMEOUT_SECONDS} seconds; "
            "no automatic retry was attempted."
        ) from exc
    except OSError as exc:
        raise CodexTranslationError(f"Codex CLI {action} could not be started.") from exc
    if result.returncode != 0:
        raise CodexTranslationError(_failure_message(action, model, result.returncode))
    return result


def translate_job(
    *, input_dir: Path, output_dir: Path, manifest_path: Path, rules_path: Path,
    codex_bin: str = "codex", runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    progress_callback: Callable[[int, int], None] | None = None,
    model: str | None = None,
    context_title: str | None = None,
) -> dict:
    executable = shutil.which(codex_bin)
    if executable is None:
        raise CodexTranslationError(
            "Codex CLI was not found.\n"
            "Install/sign in to Codex CLI before using automatic translation."
        )
    manifest = load_manifest(manifest_path)
    model = model or DEFAULT_CODEX_MODEL_ID
    chunk_names = [chunk["file"] for chunk in manifest["chunks"]]
    if len(chunk_names) != len(set(chunk_names)) or any(Path(name).name != name for name in chunk_names):
        raise CodexTranslationError("Translation manifest contains duplicate or unsafe chunk filenames.")
    original_sources = {
        name: load_jsonl(input_dir / name)
        for name in chunk_names
    }
    rules_hash = hashlib.sha256(rules_path.read_bytes()).hexdigest()
    cache_dir = output_dir / ".codex_cache"
    cache_hits = cache_misses = 0
    with tempfile.TemporaryDirectory(prefix="yt_video_dub_translation_") as temporary:
        workspace = Path(temporary)
        isolated_input = workspace / "input"
        isolated_output = workspace / "output"
        isolated_input.mkdir()
        isolated_output.mkdir()
        shutil.copy2(rules_path, workspace / "translation_mode.md")
        validated: dict[str, str] = {}
        for index, name in enumerate(chunk_names, start=1):
            context = _chunk_context(chunk_names, original_sources, index, name, context_title)
            fingerprint = _chunk_fingerprint(
                name, input_dir / name, len(original_sources[name]), model, rules_hash, context
            )
            cache_path = cache_dir / f"{name}.json"
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                cached_content = cached["content"]
                if cached.get("fingerprint") != fingerprint or not isinstance(cached_content, str):
                    raise ValueError("stale translation cache")
                cache_file = workspace / "cached_output.jsonl"
                cache_file.write_text(cached_content, encoding="utf-8")
                validate_chunk_pair(
                    original_sources[name], load_jsonl(cache_file), input_dir / name, cache_file,
                    reject_blank_translation=True,
                )
                validated[name] = cached_content
                cache_hits += 1
                if progress_callback is not None:
                    progress_callback(index, len(chunk_names))
                continue
            except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError,
                    RuntimeError, ValueError):
                cache_misses += 1
            for path in isolated_input.iterdir():
                path.unlink()
            for path in isolated_output.iterdir():
                path.unlink()
            shutil.copy2(input_dir / name, isolated_input / name)
            (workspace / "context.json").write_text(
                json.dumps(context, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            _run_codex(
                _codex_command(executable, workspace, _task_text(), model),
                workspace, "translation", model, runner,
            )
            try:
                source_path = input_dir / name
                translated_path = isolated_output / name
                translated = load_jsonl(translated_path)
                validate_chunk_pair(original_sources[name], translated, source_path, translated_path,
                                    reject_blank_translation=True)
                validated[name] = translated_path.read_text(encoding="utf-8")
                _atomic_write(cache_path, json.dumps(
                    {"fingerprint": fingerprint, "content": validated[name]},
                    ensure_ascii=False, separators=(",", ":"),
                ) + "\n")
            except (FileNotFoundError, RuntimeError) as exc:
                raise CodexTranslationError(
                    "Codex output did not pass validation. No translation files were updated."
                ) from exc
            if progress_callback is not None:
                progress_callback(index, len(chunk_names))

        staged = output_dir / ".codex_translation_staging"
        if staged.exists():
            shutil.rmtree(staged)
        staged.mkdir()
        try:
            for name, content in validated.items():
                (staged / name).write_text(content, encoding="utf-8")
            for name in chunk_names:
                os.replace(staged / name, output_dir / name)
        finally:
            shutil.rmtree(staged, ignore_errors=True)

    metadata = {"provider": "codex_cli", "model": model, "chunk_count": len(chunk_names),
                "cache_hits": cache_hits, "cache_misses": cache_misses, "status": "completed"}
    _atomic_write(output_dir / "translation_metadata.json",
                  json.dumps(metadata, ensure_ascii=False, indent=2) + "\n")
    return metadata


def repair_translations(
    *, retry_path: Path, input_dir: Path, output_dir: Path, manifest_path: Path,
    rules_path: Path, codex_bin: str = "codex",
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    model: str | None = None,
    context_title: str | None = None,
) -> list[dict]:
    """Atomically replace only requested texts, after strict timing/ID validation."""
    executable = shutil.which(codex_bin)
    if executable is None:
        raise CodexTranslationError("Codex CLI was not found. Install/sign in to Codex CLI.")
    requests = load_jsonl(retry_path)
    model = model or DEFAULT_CODEX_MODEL_ID
    requested = {row["segment_id"]: row for row in requests}
    if not requested:
        return []
    manifest = load_manifest(manifest_path)
    chunks = [chunk["file"] for chunk in manifest["chunks"]]
    if len(chunks) != len(set(chunks)) or any(Path(name).name != name for name in chunks):
        raise CodexTranslationError("Translation manifest contains duplicate or unsafe chunk filenames.")
    current = {name: load_jsonl(output_dir / name) for name in chunks}
    original_sources = {name: load_jsonl(input_dir / name) for name in chunks}
    selected = [item for name in chunks for item in current[name] if item.get("segment_id") in requested]
    if {item["segment_id"] for item in selected} != set(requested):
        raise CodexTranslationError("Repair segment IDs do not match translation output.")
    source_by_id = {row["segment_id"]: row for name in chunks for row in original_sources[name]}
    if not set(requested).issubset(source_by_id):
        raise CodexTranslationError("Repair segment IDs do not match source translation input.")
    with tempfile.TemporaryDirectory(prefix="yt_video_dub_repair_") as temporary:
        workspace = Path(temporary)
        (workspace / "input").mkdir()
        (workspace / "output").mkdir()
        shutil.copy2(rules_path, workspace / "translation_mode.md")
        repair_input = []
        for item in selected:
            row = dict(item)
            row["target_chars"] = requested[item["segment_id"]].get("target_chars")
            row["source_text"] = source_by_id[item["segment_id"]]["text"]
            repair_input.append(row)
        repair_file = workspace / "input" / "duration_retry_required.jsonl"
        repair_file.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in repair_input), encoding="utf-8")
        (workspace / "context.json").write_text(
            json.dumps({"mode": "repair", "instruction": "Preserve each row's source_text meaning.",
                        "target_segments": [row["segment_id"] for row in repair_input]},
                       ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        task = (_task_text().replace("every JSONL file", "duration_retry_required.jsonl")
                + " Each row includes source_text (the original English) and the previous Japanese text. "
                  "Preserve source meaning; use the English to avoid changing or omitting essential meaning. "
                  "Use target_chars as a strict maximum and make the Japanese shorter than the previous round. Rewrite only text. "
                  "Aim to reduce spoken duration with concise natural Japanese; remove only redundant wording, "
                  "such as よね only when redundant in context, without deleting meaning-critical words. "
                  "Output the same filename.")
        _run_codex(_codex_command(executable, workspace, task, model),
                   workspace, "repair", model, runner)
        try:
            repaired = load_jsonl(workspace / "output" / repair_file.name)
            validated = validate_chunk_pair(selected, repaired, repair_file, repair_file,
                                            reject_blank_translation=True)
        except (FileNotFoundError, RuntimeError) as exc:
            raise CodexTranslationError("Codex repair output did not pass validation. No files were updated.") from exc
        repaired_by_id = {x["segment_id"]: x for x in validated}
        changes = []
        staged = output_dir / ".codex_repair_staging"
        shutil.rmtree(staged, ignore_errors=True)
        staged.mkdir()
        for name in chunks:
            rows = current[name]
            for row in rows:
                replacement = repaired_by_id.get(row.get("segment_id"))
                if replacement:
                    before = row["text"]
                    row["text"] = replacement["text"]
                    changes.append({"segment_id": row["segment_id"], "text_before": before,
                                    "text_after": row["text"],
                                    "target_chars": requested[row["segment_id"]].get("target_chars")})
            (staged / name).write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows), encoding="utf-8")
        changed_names = {
            name for name in chunks
            if any(row.get("segment_id") in repaired_by_id for row in current[name])
        }
        rules_hash = hashlib.sha256(rules_path.read_bytes()).hexdigest()
        try:
            for index, name in enumerate(chunks, start=1):
                if name not in changed_names:
                    continue
                context = _chunk_context(chunks, original_sources, index, name, context_title)
                fingerprint = _chunk_fingerprint(
                    name, input_dir / name, len(original_sources[name]), model,
                    rules_hash, context,
                )
                cache_content = (staged / name).read_text(encoding="utf-8")
                _atomic_write(output_dir / ".codex_cache" / f"{name}.json", json.dumps(
                    {"fingerprint": fingerprint, "content": cache_content},
                    ensure_ascii=False, separators=(",", ":"),
                ) + "\n")
            for name in chunks:
                os.replace(staged / name, output_dir / name)
        finally:
            shutil.rmtree(staged, ignore_errors=True)
    return changes
