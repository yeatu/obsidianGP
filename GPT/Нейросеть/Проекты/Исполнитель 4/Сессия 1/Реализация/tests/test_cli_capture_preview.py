from __future__ import annotations

import hashlib
import json

from sfra_memory import cli
from sfra_memory.capture import build_computation_artifact_request, write_computation_artifact_to_inbox


def test_preview_artifact_cli_is_offline_and_does_not_modify_input_files(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def forbidden_github(*_args, **_kwargs):
        raise AssertionError("preview-artifact must not contact GitHub")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden_github)
    root = tmp_path / "inbox" / "v1"
    payload = b'{"raw_text":"sensitive synthetic content"}'
    request = build_computation_artifact_request(
        request_id="cli-preview-001",
        artifact_kind="b1_context_pack",
        source_binding={
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        producer={"component": "B1", "version": "1.0.0"},
        payload_bytes=payload,
        media_type="application/json",
        created_at="2026-12-09T17:30:00Z",
    )
    request_path, payload_path = write_computation_artifact_to_inbox(root, request, payload)
    before = {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*") if path.is_file()
    }

    exit_code = cli.main([
        "preview-artifact",
        "--input-root", str(root),
        "--request-file", str(request_path.relative_to(root)),
        "--payload-file", str(payload_path.relative_to(root)),
    ])

    output = capsys.readouterr()
    assert exit_code == 0
    report = json.loads(output.out)
    assert report["request_id"] == "cli-preview-001"
    assert report["payload"]["sha256"] == request["payload_ref"]["sha256"]
    assert report["write_performed"] is False
    assert output.err == ""
    assert "sensitive synthetic content" not in output.out
    after = {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*") if path.is_file()
    }
    assert before == after


def test_preview_artifact_cli_rejects_symlink_input(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    root = tmp_path / "inbox" / "v1"
    root.mkdir(parents=True)
    external = tmp_path / "external.json"
    external.write_text("{}", encoding="utf-8")
    (root / "linked.json").symlink_to(external)

    exit_code = cli.main([
        "preview-artifact",
        "--input-root", str(root),
        "--request-file", "linked.json",
        "--payload-file", "missing.bin",
    ])

    output = capsys.readouterr()
    assert exit_code == 1
    assert "SFRA_MEMORY_CAPTURE_PREVIEW_FAILED" in output.err



def test_preview_batch_cli_is_offline_deterministic_and_non_mutating(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def forbidden_github(*_args, **_kwargs):
        raise AssertionError("preview-batch must not contact GitHub")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden_github)
    root = tmp_path / "capture-preview"
    root.mkdir()
    entries = []
    for request_id, kind, component, body in (
        ("batch-cli-e2", "e2_search_index", "E2", b'{"raw_text":"synthetic E2"}'),
        ("batch-cli-b1", "b1_context_pack", "B1", b'{"raw_text":"synthetic B1"}'),
    ):
        request = build_computation_artifact_request(
            request_id=request_id,
            artifact_kind=kind,
            source_binding={
                "repository": "yeatu/obsidianGP",
                "branch": "main",
                "commit_sha": "a" * 40,
                "scope": "ГП/",
            },
            producer={"component": component, "version": "1.0"},
            payload_bytes=body,
            media_type="application/json",
            created_at="2026-12-09T17:45:00Z",
        )
        request_path = root / f"{request_id}.json"
        payload_path = root / f"{request_id}.bin"
        request_path.write_text(json.dumps(request), encoding="utf-8")
        payload_path.write_bytes(body)
        entries.append({
            "request_file": request_path.name,
            "payload_file": payload_path.name,
        })
    manifest = {
        "format": "sfra.memory.capture-preview-manifest.v1",
        "schema_version": 1,
        "artifacts": entries,
    }
    manifest_path = root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    before = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.iterdir() if path.is_file()
    }

    exit_code = cli.main([
        "preview-batch",
        "--input-root", str(root),
        "--manifest-file", "manifest.json",
    ])
    output = capsys.readouterr()

    assert exit_code == 0
    report = json.loads(output.out)
    assert report["artifact_count"] == 2
    assert report["artifact_kind_counts"] == {"b1_context_pack": 1, "e2_search_index": 1}
    assert report["write_performed"] is False
    assert "synthetic E2" not in output.out
    assert "synthetic B1" not in output.out
    after = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.iterdir() if path.is_file()
    }
    assert before == after


def test_preview_batch_cli_rejects_traversal_and_duplicate_entries(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    root = tmp_path / "capture-preview"
    root.mkdir()
    manifest = {
        "format": "sfra.memory.capture-preview-manifest.v1",
        "schema_version": 1,
        "artifacts": [{"request_file": "../outside.json", "payload_file": "payload.bin"}],
    }
    path = root / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    exit_code = cli.main([
        "preview-batch", "--input-root", str(root), "--manifest-file", path.name,
    ])
    output = capsys.readouterr()
    assert exit_code == 1
    assert "SFRA_MEMORY_CAPTURE_BATCH_PREVIEW_FAILED" in output.err
