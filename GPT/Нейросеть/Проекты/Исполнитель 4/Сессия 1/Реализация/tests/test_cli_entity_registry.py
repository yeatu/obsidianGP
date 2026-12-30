from __future__ import annotations

import json

from sfra_memory import cli


def _entity_item(entity_id, entity_type, namespace, label, record_marker):
    return {
        "entity_id": entity_id,
        "record_id": "sha256:" + record_marker * 64,
        "object_sha256": "sha256:" + ("f" if record_marker != "f" else "e") * 64,
        "entity": {
            "entity_id": entity_id,
            "entity_type": entity_type,
            "namespace": namespace,
            "identity_key": "private-identity-key",
            "preferred_label": label,
            "aliases": [{"value": "private alias", "kind": "alternate"}],
        },
        "facet_assignments": [],
    }


def test_list_entities_cli_pins_commit_filters_and_omits_aliases(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-only-token")
    observed = {}

    class FakePort:
        def __init__(self, repository, token):
            observed["repository"] = repository
            observed["token"] = token

        def branch_head(self, branch):
            observed["branch"] = branch
            return "b" * 40

    class FakeReader:
        def __init__(self, _port):
            self._port = _port

        def resolve_commit_sha(self, requested_sha=None):
            return requested_sha if requested_sha is not None else self._port.branch_head("sfra-memory")

        def list_entity_registry(self, *, commit_sha):
            observed["commit_sha"] = commit_sha
            return {
                "memory_commit_sha": commit_sha,
                "entity_count": 2,
                "relation_count": 1,
                "entities": [
                    _entity_item("ent:" + "1" * 64, "person", "sfra", "Synthetic Person", "a"),
                    _entity_item("ent:" + "2" * 64, "organization", "sfra", "Synthetic Org", "b"),
                ],
            }

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryReader", FakeReader)

    assert cli.main([
        "list-entities",
        "--entity-type", "person",
        "--namespace", "sfra",
        "--limit", "1",
    ]) == 0

    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["memory_commit_sha"] == "b" * 40
    assert report["entity_count"] == 1
    assert report["total_entity_count"] == 2
    assert report["relation_count"] == 1
    assert report["entities"][0]["entity_type"] == "person"
    assert report["entities"][0]["preferred_label"] == "Synthetic Person"
    assert report["aliases_included"] is False
    assert observed["branch"] == "sfra-memory"
    assert observed["commit_sha"] == "b" * 40
    assert "private alias" not in output.out
    assert "private-identity-key" not in output.out


def test_resolve_entity_cli_preserves_ambiguity_and_exact_commit(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-only-token")
    observed = {}

    class FakePort:
        def __init__(self, *_args):
            pass

        def branch_head(self, branch):
            assert branch == "sfra-memory"
            return "c" * 40

    class FakeReader:
        def __init__(self, _port):
            self._port = _port

        def resolve_commit_sha(self, requested_sha=None):
            return requested_sha if requested_sha is not None else self._port.branch_head("sfra-memory")

        def resolve_entity(self, identifier, **kwargs):
            observed["identifier"] = identifier
            observed["kwargs"] = kwargs
            return {
                "memory_commit_sha": kwargs["commit_sha"],
                "status": "ambiguous",
                "match_count": 2,
                "candidates": [
                    {
                        "entity_id": "ent:" + "1" * 64,
                        "entity_type": "person",
                        "namespace": "sfra",
                        "preferred_label": "Synthetic Alex A",
                        "record_id": "sha256:" + "a" * 64,
                        "object_sha256": "sha256:" + "b" * 64,
                        "private_aliases": ["must not print"],
                    },
                    {
                        "entity_id": "ent:" + "2" * 64,
                        "entity_type": "person",
                        "namespace": "sfra",
                        "preferred_label": "Synthetic Alex B",
                        "record_id": "sha256:" + "c" * 64,
                        "object_sha256": "sha256:" + "d" * 64,
                    },
                ],
            }

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryReader", FakeReader)

    assert cli.main([
        "resolve-entity",
        "--identifier", "Alex",
        "--entity-type", "person",
        "--namespace", "sfra",
        "--language", "en",
        "--scope", "synthetic-fixture",
    ]) == 0

    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["memory_commit_sha"] == "c" * 40
    assert report["status"] == "ambiguous"
    assert report["match_count"] == 2
    assert [item["preferred_label"] for item in report["candidates"]] == [
        "Synthetic Alex A", "Synthetic Alex B"
    ]
    assert observed["identifier"] == "Alex"
    assert observed["kwargs"] == {
        "entity_type": "person",
        "namespace": "sfra",
        "language": "en",
        "scope": "synthetic-fixture",
        "commit_sha": "c" * 40,
    }
    assert "must not print" not in output.out


def test_query_relations_cli_pins_commit_and_omits_qualifiers(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-only-token")
    observed = {}

    class FakePort:
        def __init__(self, *_args):
            pass

        def branch_head(self, branch):
            assert branch == "sfra-memory"
            return "d" * 40

    class FakeReader:
        def __init__(self, _port):
            self._port = _port

        def resolve_commit_sha(self, requested_sha=None):
            return requested_sha if requested_sha is not None else self._port.branch_head("sfra-memory")

        def list_entity_relations(self, entity_id, **kwargs):
            observed["entity_id"] = entity_id
            observed["kwargs"] = kwargs
            return {
                "memory_commit_sha": kwargs["commit_sha"],
                "match_count": 1,
                "relations": [{
                    "relation_id": "rel:" + "1" * 64,
                    "record_id": "sha256:" + "2" * 64,
                    "object_sha256": "sha256:" + "3" * 64,
                    "relation_type": "member_of",
                    "source": {"entity_id": "ent:" + "4" * 64, "preferred_label": "Synthetic Person"},
                    "target": {"entity_id": "ent:" + "5" * 64, "preferred_label": "Synthetic Group"},
                    "qualifiers": {"private_note": "must not print"},
                }],
            }

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryReader", FakeReader)

    assert cli.main([
        "query-relations",
        "--entity-id", "ent:" + "4" * 64,
        "--relation-type", "member_of",
        "--direction", "outgoing",
    ]) == 0

    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["memory_commit_sha"] == "d" * 40
    assert report["match_count"] == 1
    assert report["relations"][0]["relation_type"] == "member_of"
    assert report["relations"][0]["target"]["preferred_label"] == "Synthetic Group"
    assert report["relation_qualifiers_included"] is False
    assert observed["entity_id"] == "ent:" + "4" * 64
    assert observed["kwargs"] == {
        "relation_type": "member_of",
        "direction": "outgoing",
        "commit_sha": "d" * 40,
    }
    assert "must not print" not in output.out


def test_entity_registry_cli_requires_token(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert cli.main(["list-entities"]) == 2
    assert "SFRA_MEMORY_CONFIGURATION_ERROR" in capsys.readouterr().err


def test_entity_registry_cli_rejects_invalid_list_limit_before_github(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-only-token")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("GitHub must not be called for an invalid limit")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden)
    assert cli.main(["list-entities", "--limit", "0"]) == 1
    assert "SFRA_MEMORY_ENTITY_QUERY_FAILED" in capsys.readouterr().err
