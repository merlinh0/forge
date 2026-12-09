from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_forge.sync import (
    Entry,
    File,
    Item,
    JsonEntry,
    JsonKey,
    Link,
    Manifest,
    SyncError,
    apply,
    load_manifest,
    plan,
    save_manifest,
)


def run(items: list[Item], owned: dict[str, Entry], backups: Path, force: bool = False) -> dict[str, Entry]:
    apply(plan(items, owned), owned, backups, force)
    return owned


def test_creates_then_is_idempotent(tmp_path: Path) -> None:
    target, skill = tmp_path / "h/AGENTS.md", tmp_path / "profile/skills/ship"
    skill.mkdir(parents=True)
    items: list[Item] = [File(target, "hello\n"), Link(tmp_path / "h/skills/ship", skill)]

    owned = run(items, {}, tmp_path / "bk")

    assert target.read_text() == "hello\n"
    assert (tmp_path / "h/skills/ship").readlink() == skill
    again = plan(items, owned)
    assert again.changes == () and again.conflicts == ()


def test_updates_what_it_owns(tmp_path: Path) -> None:
    target = tmp_path / "AGENTS.md"
    owned = run([File(target, "v1")], {}, tmp_path / "bk")

    run([File(target, "v2")], owned, tmp_path / "bk")

    assert target.read_text() == "v2"


def test_leaves_unowned_file_alone_until_forced_then_backs_it_up(tmp_path: Path) -> None:
    target = tmp_path / "h/CLAUDE.md"
    target.parent.mkdir()
    target.write_text("hand-written")

    result = plan([File(target, "generated")], {})
    assert [(c.change.address, c.reason) for c in result.conflicts] == [(str(target), "exists and was not written by forge")]
    owned = run([File(target, "generated")], {}, tmp_path / "bk")
    assert target.read_text() == "hand-written" and owned == {}

    run([File(target, "generated")], owned, tmp_path / "bk", force=True)

    assert target.read_text() == "generated"
    assert (tmp_path / "bk" / str(target).lstrip("/")).read_text() == "hand-written"


def test_edit_made_after_sync_is_a_conflict(tmp_path: Path) -> None:
    target = tmp_path / "RULES.md"
    owned = run([File(target, "v1")], {}, tmp_path / "bk")
    target.write_text("edited by hand")

    result = plan([File(target, "v2")], owned)

    assert [c.reason for c in result.conflicts] == ["changed since forge wrote it"]
    assert result.pending == ()


def test_identical_existing_content_is_adopted_without_writing(tmp_path: Path) -> None:
    target = tmp_path / "AGENTS.md"
    target.write_text("same")

    result = plan([File(target, "same")], {})

    assert [c.action for c in result.changes] == ["record"] and result.pending == ()


def test_removed_items_are_deleted_only_when_untouched(tmp_path: Path) -> None:
    kept, edited = tmp_path / "a.md", tmp_path / "b.md"
    owned = run([File(kept, "a"), File(edited, "b")], {}, tmp_path / "bk")
    edited.write_text("b, edited")

    result = plan([], owned)
    apply(result, owned, tmp_path / "bk", force=False)

    assert not kept.exists()
    assert edited.read_text() == "b, edited"
    assert [c.change.address for c in result.conflicts] == [str(edited)]


def test_vanished_owned_path_is_forgotten(tmp_path: Path) -> None:
    target = tmp_path / "a.md"
    owned = run([File(target, "a")], {}, tmp_path / "bk")
    target.unlink()

    assert run([], owned, tmp_path / "bk") == {}


def test_json_key_preserves_other_keys_and_is_removed_alone(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"model": "opus", "hooks": {"Stop": []}}))
    attribution = JsonKey(settings, "attribution", {"commit": "", "pr": ""})

    owned = run([attribution], {}, tmp_path / "bk")
    assert json.loads(settings.read_text()) == {"model": "opus", "hooks": {"Stop": []}, "attribution": {"commit": "", "pr": ""}}

    run([], owned, tmp_path / "bk")
    assert json.loads(settings.read_text()) == {"model": "opus", "hooks": {"Stop": []}}


def test_existing_different_json_value_is_a_conflict(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"attribution": {"commit": "by me"}}))

    result = plan([JsonKey(settings, "attribution", {"commit": ""})], {})

    assert [c.reason for c in result.conflicts] == ["exists and was not written by forge"]


def test_invalid_json_fails_closed(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text("{ not json")

    with pytest.raises(SyncError, match="not valid JSON"):
        plan([JsonKey(settings, "attribution", {})], {})
    assert settings.read_text() == "{ not json"


def test_link_replaces_owned_directory_only_when_forced(tmp_path: Path) -> None:
    target, skill = tmp_path / "skills/ship", tmp_path / "profile/ship"
    skill.mkdir(parents=True)
    (target / "old").mkdir(parents=True)

    owned = run([Link(target, skill)], {}, tmp_path / "bk", force=True)

    assert target.readlink() == skill
    assert (tmp_path / "bk" / str(target).lstrip("/") / "old").is_dir()
    assert str(target) in owned


def test_rejects_two_items_for_one_address(tmp_path: Path) -> None:
    with pytest.raises(SyncError, match="produced twice"):
        plan([File(tmp_path / "a", "1"), File(tmp_path / "a", "2")], {})


def test_manifest_round_trips_and_rejects_corruption(tmp_path: Path) -> None:
    path = tmp_path / "state/manifest.json"
    manifest = Manifest(
        {"x": Entry("json", Path("/s.json"), "k", "json:abc")}, frozenset({"omp:a@b"}), {"omp:modelRoles#fast": "json:def"}
    )

    save_manifest(path, manifest)
    assert load_manifest(path) == manifest

    path.write_text(json.dumps({"version": 1, "entries": {"x": {"kind": "dir", "path": "/", "digest": "d"}}, "plugins": []}))
    with pytest.raises(SyncError, match="corrupt"):
        load_manifest(path)


def test_manifest_written_before_omp_settings_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"version": 1, "entries": {}, "plugins": ["omp:a@b"]}))

    assert load_manifest(path) == Manifest({}, frozenset({"omp:a@b"}), {})


HOOK = {"matcher": "Bash", "hooks": [{"type": "command", "command": "/opt/forge hook claude-pre-tool-use"}]}


def test_json_entry_joins_the_users_array_and_leaves_with_only_itself(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    theirs = {"matcher": "", "hooks": [{"type": "http", "url": "http://localhost:7842/event"}]}
    settings.write_text(json.dumps({"model": "opus", "hooks": {"PreToolUse": [theirs], "Stop": [theirs]}}))
    entry = JsonEntry(settings, ("hooks", "PreToolUse"), HOOK)

    owned = run([entry], {}, tmp_path / "bk")
    assert json.loads(settings.read_text())["hooks"]["PreToolUse"] == [theirs, HOOK]
    assert plan([entry], owned).changes == ()

    run([], owned, tmp_path / "bk")
    assert json.loads(settings.read_text()) == {"model": "opus", "hooks": {"PreToolUse": [theirs], "Stop": [theirs]}}


def test_json_entry_creates_missing_keys_and_replaces_a_changed_value(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    old = JsonEntry(settings, ("hooks", "PreToolUse"), HOOK)
    new = JsonEntry(settings, ("hooks", "PreToolUse"), {**HOOK, "matcher": "Bash|Write"})

    owned = run([old], {}, tmp_path / "bk")
    run([new], owned, tmp_path / "bk")

    assert json.loads(settings.read_text()) == {"hooks": {"PreToolUse": [new.value]}}


def test_json_entry_refuses_a_non_array_in_its_place(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"hooks": {"PreToolUse": {"oops": True}}}))

    with pytest.raises(SyncError, match=r"hooks\.PreToolUse is not a JSON array"):
        plan([JsonEntry(settings, ("hooks", "PreToolUse"), HOOK)], {})


# ---------------------------------------------------------------- regressions from the pre-push review


def test_json_write_goes_through_a_symlinked_settings_file(tmp_path: Path) -> None:
    dotfiles = tmp_path / "dotfiles/settings.json"
    dotfiles.parent.mkdir()
    dotfiles.write_text(json.dumps({"model": "opus"}))
    settings = tmp_path / "settings.json"
    settings.symlink_to(dotfiles)

    run([JsonKey(settings, "attribution", {"commit": ""})], {}, tmp_path / "bk")

    assert settings.is_symlink()
    assert json.loads(dotfiles.read_text()) == {"model": "opus", "attribution": {"commit": ""}}


def test_forced_backup_keeps_the_original_when_one_file_has_two_conflicts(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"a": "orig-a", "b": "orig-b"}))

    run([JsonKey(settings, "a", "new-a"), JsonKey(settings, "b", "new-b")], {}, tmp_path / "bk", force=True)

    backup = tmp_path / "bk" / str(settings).lstrip("/")
    assert json.loads(backup.read_text()) == {"a": "orig-a", "b": "orig-b"}


def test_a_link_takes_over_a_directory_made_only_of_forge_files_and_back(tmp_path: Path) -> None:
    skill_dir, mine = tmp_path / "skills/preflight", tmp_path / "profile/preflight"
    mine.mkdir(parents=True)
    builtin: list[Item] = [File(skill_dir / "SKILL.md", "built-in")]

    owned = run(builtin, {}, tmp_path / "bk")
    result = plan([Link(skill_dir, mine)], owned)
    assert result.conflicts == ()
    apply(result, owned, tmp_path / "bk", force=False)
    assert skill_dir.readlink() == mine

    mine.rmdir()  # the profile skill is removed: its link is now broken
    run(builtin, owned, tmp_path / "bk")
    assert (skill_dir / "SKILL.md").read_text() == "built-in"


def test_rewriting_a_file_keeps_its_mode(tmp_path: Path) -> None:
    target = tmp_path / "AGENTS.md"
    owned = run([File(target, "v1")], {}, tmp_path / "bk")
    target.chmod(0o600)

    run([File(target, "v2")], owned, tmp_path / "bk")

    assert target.read_text() == "v2" and target.stat().st_mode & 0o777 == 0o600
