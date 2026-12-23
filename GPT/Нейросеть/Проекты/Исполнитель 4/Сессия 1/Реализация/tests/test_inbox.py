import json
import sys

import pytest

from sfra_memory.inbox import InboxPlanError, build_inbox_plan


def _make_root(tmp_path, request_ids):
    root = tmp_path / "inbox" / "v1"
    (root / "requests").mkdir(parents=True)
    (root / "payloads").mkdir()
    for request_id in request_ids:
        (root / "requests" / f"{request_id}.json").write_text("{}", encoding="utf-8")
    return root


def _write_rejection(root, request_id, replacement_request_id, **overrides):
    value = {
        "format": "sfra.memory.inbox-rejection.v1",
        "schema_version": 1,
        "request_id": request_id,
        "rejected_at": "2026-12-09T16:00:00Z",
        "reason_code": "payload_digest_mismatch",
        "replacement_request_id": replacement_request_id,
    }
    value.update(overrides)
    directory = root / "rejections"
    directory.mkdir(exist_ok=True)
    path = directory / f"{request_id}.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_plan_skips_only_explicitly_rejected_request_and_keeps_replacement(tmp_path):
    root = _make_root(tmp_path, ["bad-request", "replacement-request", "other-request"])
    _write_rejection(root, "bad-request", "replacement-request")

    plan = build_inbox_plan(root)

    assert plan.pending_requests == (
        "requests/other-request.json",
        "requests/replacement-request.json",
    )
    assert plan.rejected_request_ids == ("bad-request",)


def test_rejection_requires_existing_original_and_replacement(tmp_path):
    root = _make_root(tmp_path, ["replacement-request"])
    _write_rejection(root, "missing-request", "replacement-request")
    with pytest.raises(InboxPlanError, match="missing request"):
        build_inbox_plan(root)

    (root / "rejections" / "missing-request.json").unlink()
    _write_rejection(root, "replacement-request", "missing-replacement")
    with pytest.raises(InboxPlanError, match="replacement request is missing"):
        build_inbox_plan(root)


def test_rejection_replacement_cannot_be_rejected_too(tmp_path):
    root = _make_root(tmp_path, ["first", "second", "third"])
    _write_rejection(root, "first", "second")
    _write_rejection(root, "second", "third")
    with pytest.raises(InboxPlanError, match="itself rejected"):
        build_inbox_plan(root)


def test_rejection_json_duplicate_keys_are_rejected(tmp_path):
    root = _make_root(tmp_path, ["bad", "good"])
    directory = root / "rejections"
    directory.mkdir()
    (directory / "bad.json").write_text(
        '{"format":"sfra.memory.inbox-rejection.v1","format":"sfra.memory.inbox-rejection.v1"}',
        encoding="utf-8",
    )
    with pytest.raises(InboxPlanError, match="duplicate"):
        build_inbox_plan(root)


def test_rejection_contract_rejects_naive_time_and_unknown_fields(tmp_path):
    root = _make_root(tmp_path, ["bad", "good"])
    _write_rejection(root, "bad", "good", rejected_at="2026-12-09T16:00:00")
    with pytest.raises(InboxPlanError, match="timezone"):
        build_inbox_plan(root)

    (root / "rejections" / "bad.json").unlink()
    _write_rejection(root, "bad", "good", unexpected="value")
    with pytest.raises(InboxPlanError, match="fields"):
        build_inbox_plan(root)


def test_plan_rejects_unexpected_paths_and_symlinks(tmp_path):
    root = _make_root(tmp_path, ["one"])
    (root / "other.txt").write_text("no", encoding="utf-8")
    with pytest.raises(InboxPlanError, match="outside"):
        build_inbox_plan(root)

    (root / "other.txt").unlink()
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    (root / "requests" / "linked.json").symlink_to(target)
    with pytest.raises(InboxPlanError, match="symlink"):
        build_inbox_plan(root)



def test_rejection_schema_version_rejects_boolean_one(tmp_path):
    root = _make_root(tmp_path, ["bad", "good"])
    _write_rejection(root, "bad", "good", schema_version=True)

    with pytest.raises(InboxPlanError, match="unsupported"):
        build_inbox_plan(root)


def test_rejection_deep_json_is_normalized_to_inbox_plan_error(tmp_path):
    root = _make_root(tmp_path, ["bad", "good"])
    path = _write_rejection(root, "bad", "good")
    raw = path.read_text(encoding="utf-8")
    nested = "[" * 1_500 + "0" + "]" * 1_500
    raw = raw.replace(
        '"request_id": ',
        '"nested": ' + nested + ', "request_id": ',
    )
    path.write_text(raw, encoding="utf-8")

    assert path.stat().st_size <= 4096
    with pytest.raises(
        InboxPlanError,
        match="JSON decoding limits",
    ):
        build_inbox_plan(root)


def test_plan_rejects_inbox_tree_entry_overflow(tmp_path, monkeypatch):
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["one"])
    payload = root / "payloads" / f"{'a' * 64}.bin"
    payload.touch()
    metadata = payload.stat()

    def repeated_payload_entries(_root_descriptor):
        for _ in range(10_001):
            yield f"payloads/{payload.name}", metadata

    monkeypatch.setattr(
        inbox_module,
        "_iter_inbox_tree_entries",
        repeated_payload_entries,
    )
    with pytest.raises(
        InboxPlanError,
        match="tree entry count exceeds",
    ):
        build_inbox_plan(root)


@pytest.mark.parametrize("reason_code", [[], {}, True, None])
def test_rejection_reason_code_rejects_non_string_json_values(tmp_path, reason_code):
    root = _make_root(tmp_path, ["bad", "good"])
    _write_rejection(root, "bad", "good", reason_code=reason_code)

    with pytest.raises(InboxPlanError, match="reason_code is unsupported"):
        build_inbox_plan(root)



def test_plan_validates_bounded_tree_in_deterministic_path_order(tmp_path, monkeypatch):
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["one"])
    unexpected_directory = root / "a-unexpected"
    unexpected_directory.mkdir()
    unexpected_file = root / "z-unexpected.txt"
    unexpected_file.touch()

    def reverse_tree_entries(_root_descriptor):
        yield "z-unexpected.txt", unexpected_file.stat()
        yield "a-unexpected", unexpected_directory.stat()

    monkeypatch.setattr(
        inbox_module,
        "_iter_inbox_tree_entries",
        reverse_tree_entries,
    )
    with pytest.raises(InboxPlanError, match="unexpected directory"):
        build_inbox_plan(root)


@pytest.mark.skipif(
    not hasattr(sys, "set_int_max_str_digits"),
    reason="Python does not expose the integer-string conversion limit",
)
def test_rejection_oversized_integer_json_token_is_normalized(tmp_path):
    root = _make_root(tmp_path, ["bad", "good"])
    path = _write_rejection(root, "bad", "good")
    raw = path.read_text(encoding="utf-8")
    oversized_integer = "9" * 700
    raw = raw.replace(
        '"request_id": "bad",',
        '"oversized": ' + oversized_integer + ', "request_id": "bad",',
    )
    path.write_text(raw, encoding="utf-8")
    assert path.stat().st_size <= 4096

    previous_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(640)
        with pytest.raises(InboxPlanError, match="JSON decoding limits"):
            build_inbox_plan(root)
    finally:
        sys.set_int_max_str_digits(previous_limit)


def test_rejection_file_read_is_bounded_even_when_fstat_size_is_stale(
    tmp_path,
    monkeypatch,
) -> None:
    import os
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["bad", "good"])
    path = _write_rejection(root, "bad", "good")
    path.write_bytes(b" " * (inbox_module._MAX_REJECTION_BYTES + 1024))

    original_fstat = os.fstat
    original_lstat = path.lstat
    original_read = os.read
    target_stat = original_lstat()
    target_identity = (target_stat.st_dev, target_stat.st_ino)
    read_sizes: list[int] = []
    read_bytes: list[int] = []

    class StaleSmallStat:
        def __init__(self, value):
            self._value = value
            self.st_size = 1

        def __getattr__(self, name):
            return getattr(self._value, name)

    def stale_fstat(descriptor):
        value = original_fstat(descriptor)
        if (value.st_dev, value.st_ino) == target_identity:
            return StaleSmallStat(value)
        return value

    original_lstat_for = type(path).lstat

    def stale_lstat(self):
        return (
            StaleSmallStat(original_lstat())
            if self == path
            else original_lstat_for(self)
        )

    def observe_bounded_read(descriptor, size):
        read_sizes.append(size)
        chunk = original_read(descriptor, size)
        read_bytes.append(len(chunk))
        return chunk

    monkeypatch.setattr(inbox_module.os, "fstat", stale_fstat)
    monkeypatch.setattr(type(path), "lstat", stale_lstat)
    monkeypatch.setattr(inbox_module.os, "read", observe_bounded_read)

    with pytest.raises(InboxPlanError, match="size is outside the configured limit"):
        build_inbox_plan(root)

    assert read_sizes
    assert max(read_sizes) <= inbox_module._MAX_REJECTION_BYTES + 1
    assert sum(read_bytes) <= inbox_module._MAX_REJECTION_BYTES + 1


def test_plan_rejects_directory_entry_added_after_inventory_before_final_recheck(
    tmp_path,
    monkeypatch,
) -> None:
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["existing"])
    original_iterator = inbox_module._iter_inbox_tree_entries
    added_request = root / "requests" / "late-arrival.json"

    def add_request_after_inventory(root_descriptor):
        yield from original_iterator(root_descriptor)
        added_request.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(
        inbox_module,
        "_iter_inbox_tree_entries",
        add_request_after_inventory,
    )

    with pytest.raises(
        InboxPlanError,
        match="inbox directory changed during plan construction",
    ):
        build_inbox_plan(root)

    assert added_request.is_file()


def test_plan_normalizes_lazy_tree_enumeration_failures(tmp_path, monkeypatch):
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["one"])
    expected_entry = root / "requests" / "one.json"

    def failing_tree_scan(_root_descriptor):
        yield "requests/one.json", expected_entry.stat()
        raise PermissionError("private filesystem path")

    monkeypatch.setattr(
        inbox_module,
        "_iter_inbox_tree_entries",
        failing_tree_scan,
    )
    with pytest.raises(
        InboxPlanError,
        match="inbox tree could not be enumerated safely",
    ) as exc:
        build_inbox_plan(root)

    assert "private filesystem path" not in str(exc.value)


def test_rejection_file_rejects_same_size_mutation_during_bounded_read(
    tmp_path,
    monkeypatch,
) -> None:
    import os
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["bad", "good"])
    path = _write_rejection(root, "bad", "good")
    original_bytes = path.read_bytes()
    original_stat = path.stat()
    mutated_bytes = original_bytes.replace(b'"good"', b'"evil"')
    assert len(mutated_bytes) == len(original_bytes)

    original_read = os.read
    read_sizes: list[int] = []
    read_bytes: list[int] = []
    mutated = False
    same_inode = False

    def mutate_after_first_read(descriptor, size):
        nonlocal mutated, same_inode
        read_sizes.append(size)
        chunk = original_read(descriptor, size)
        read_bytes.append(len(chunk))
        if chunk and not mutated:
            mutated = True
            path.write_bytes(mutated_bytes)
            current = path.stat()
            same_inode = (
                current.st_dev == original_stat.st_dev
                and current.st_ino == original_stat.st_ino
            )
            # Make the mtime difference observable even on filesystems with
            # coarse timestamp resolution; the content size and inode remain
            # unchanged by the in-place rewrite.
            os.utime(
                path,
                ns=(current.st_atime_ns, current.st_mtime_ns + 2_000_000_000),
            )
        return chunk

    monkeypatch.setattr(inbox_module.os, "read", mutate_after_first_read)

    with pytest.raises(
        InboxPlanError,
        match="rejection record changed during bounded read",
    ):
        build_inbox_plan(root)

    assert mutated is True
    assert same_inode is True
    assert path.stat().st_size == len(original_bytes)
    assert read_sizes
    assert sum(read_bytes) <= inbox_module._MAX_REJECTION_BYTES + 1


def test_inbox_tree_rejects_excessive_directory_depth_before_descending(
    tmp_path,
    monkeypatch,
) -> None:
    from pathlib import Path
    import sfra_memory.inbox as inbox_module

    root = tmp_path / "inbox"
    (root / "requests" / "nested").mkdir(parents=True)
    (root / "requests" / "nested" / "deeper").touch()
    enumerated: list[str] = []
    original_scandir = inbox_module.os.scandir

    class ObservedScandir:
        def __init__(self, descriptor):
            self._iterator = original_scandir(descriptor)

        def __enter__(self):
            self._iterator.__enter__()
            return self

        def __exit__(self, *args):
            return self._iterator.__exit__(*args)

        def __iter__(self):
            return self

        def __next__(self):
            item = next(self._iterator)
            enumerated.append(item.name)
            return item

    monkeypatch.setattr(inbox_module.os, "scandir", ObservedScandir)

    with pytest.raises(
        InboxPlanError,
        match="directory-depth limit of 2",
    ):
        inbox_module.build_inbox_plan(root)

    assert "nested" in enumerated
    assert "deeper" not in enumerated

def test_rejection_parent_directory_symlink_swap_is_rejected_before_file_open(
    tmp_path,
    monkeypatch,
) -> None:
    import os
    from pathlib import Path
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["bad", "good"])
    rejection = _write_rejection(root, "bad", "good")
    parent = rejection.parent
    parked_parent = root / "rejections-original"
    outside = tmp_path / "outside-rejections"
    outside.mkdir()
    (outside / rejection.name).write_bytes(rejection.read_bytes())
    original_open = os.open
    observed: list[tuple[str, bool]] = []

    def swap_parent_before_open(file, flags, mode=0o777, *, dir_fd=None):
        # The reader now pins inbox_root first and opens "rejections"
        # relative to that descriptor. Swap precisely that relative child.
        if dir_fd is not None and file == "rejections":
            parent.rename(parked_parent)
            parent.symlink_to(outside, target_is_directory=True)
            observed.append(("parent", bool(flags & getattr(os, "O_NOFOLLOW", 0))))
            return original_open(file, flags, mode, dir_fd=dir_fd)
        return original_open(file, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(inbox_module.os, "open", swap_parent_before_open)
    try:
        with pytest.raises(
            InboxPlanError,
            match="inbox directory changed or is unsafe during tree enumeration",
        ):
            build_inbox_plan(root)
    finally:
        if parent.is_symlink():
            parent.unlink()
        if parked_parent.exists():
            parked_parent.rename(parent)

    assert observed == [("parent", True)]
    assert outside.joinpath(rejection.name).read_bytes() == rejection.read_bytes()


def test_rejection_root_symlink_swap_before_root_open_is_rejected(
    tmp_path,
    monkeypatch,
):
    import os
    import shutil
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["bad", "good"])
    _write_rejection(root, "bad", "good")
    outside = tmp_path / "outside-inbox"
    shutil.copytree(root, outside)
    outside_record = outside / "rejections" / "bad.json"
    value = json.loads(outside_record.read_text(encoding="utf-8"))
    value["reason_code"] = "not-an-allowed-reason"
    outside_record.write_text(json.dumps(value), encoding="utf-8")

    original_root = root.with_name("inbox-original")
    original_open = os.open
    observed_root_flags: list[int] = []

    def swap_root_before_open(file, flags, mode=0o777, *, dir_fd=None):
        if dir_fd is not None and file == root.name:
            root.rename(original_root)
            root.symlink_to(outside, target_is_directory=True)
            observed_root_flags.append(flags)
            return original_open(file, flags, mode, dir_fd=dir_fd)
        return original_open(file, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(inbox_module.os, "open", swap_root_before_open)
    try:
        with pytest.raises(InboxPlanError, match="inbox root changed"):
            build_inbox_plan(root)
    finally:
        if root.is_symlink():
            root.unlink()
        if original_root.exists():
            original_root.rename(root)

    assert len(observed_root_flags) == 1
    assert observed_root_flags[0] & getattr(os, "O_NOFOLLOW", 0)
    assert outside_record.read_text(encoding="utf-8") == json.dumps(value)


def test_tree_inventory_is_anchored_when_root_path_is_swapped_and_restored(
    tmp_path,
    monkeypatch,
) -> None:
    import shutil
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["one"])
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    (root / "requests" / "linked.json").symlink_to(target)

    outside = tmp_path / "outside-inbox"
    shutil.copytree(root, outside, symlinks=False)
    assert (outside / "requests" / "linked.json").is_file()
    assert not (outside / "requests" / "linked.json").is_symlink()

    parked_root = root.with_name("inbox-original")
    original_scandir = inbox_module.os.scandir
    swapped = False
    restored = False

    class RestoreRootAfterAnchoredScan:
        def __init__(self, descriptor):
            self._iterator = original_scandir(descriptor)

        def __enter__(self):
            self._iterator.__enter__()
            return self

        def _restore(self):
            nonlocal restored
            if restored:
                return
            if root.is_symlink():
                root.unlink()
            if parked_root.exists():
                parked_root.rename(root)
            restored = True

        def __exit__(self, *args):
            try:
                return self._iterator.__exit__(*args)
            finally:
                self._restore()

        def __iter__(self):
            return self

        def __next__(self):
            try:
                return next(self._iterator)
            except StopIteration:
                self._restore()
                raise

    def swap_root_during_fd_scan(descriptor):
        nonlocal swapped
        if isinstance(descriptor, int) and not swapped:
            root.rename(parked_root)
            root.symlink_to(outside, target_is_directory=True)
            swapped = True
            return RestoreRootAfterAnchoredScan(descriptor)
        return original_scandir(descriptor)

    monkeypatch.setattr(
        inbox_module.os,
        "scandir",
        swap_root_during_fd_scan,
    )
    try:
        with pytest.raises(InboxPlanError, match="inbox tree contains a symlink"):
            build_inbox_plan(root)
    finally:
        if root.is_symlink():
            root.unlink()
        if parked_root.exists():
            parked_root.rename(root)

    assert swapped is True
    assert restored is True
    assert (root / "requests" / "linked.json").is_symlink()
    assert (outside / "requests" / "linked.json").is_file()




@pytest.mark.parametrize(
    ("subdirectory", "filename"),
    [
        ("requests", "one.json"),
        ("payloads", ("a" * 64) + ".bin"),
        ("rejections", "bad.json"),
    ],
)
def test_plan_rejects_hard_linked_inbox_entries_before_reading_tombstones(
    tmp_path,
    monkeypatch,
    subdirectory: str,
    filename: str,
) -> None:
    import os
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["one", "bad", "good"])
    target_directory = root / subdirectory
    target_directory.mkdir(exist_ok=True)
    target = target_directory / filename
    if target.exists():
        target.unlink()
    outside = tmp_path / "outside-private-file.bin"
    outside.write_bytes(b"not an inbox-owned inode")
    os.link(outside, target)
    assert target.stat().st_nlink == 2

    original_read = os.read
    read_sizes: list[int] = []

    def observe_read(descriptor: int, size: int) -> bytes:
        read_sizes.append(size)
        return original_read(descriptor, size)

    monkeypatch.setattr(inbox_module.os, "read", observe_read)
    with pytest.raises(InboxPlanError, match="hard-linked"):
        build_inbox_plan(root)

    assert read_sizes == []


def test_rejection_reader_rechecks_link_count_after_inventory_before_read(
    tmp_path,
    monkeypatch,
) -> None:
    import os
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["bad", "good"])
    rejection = _write_rejection(root, "bad", "good")
    outside = tmp_path / "outside-rejection-link.json"
    original_open = os.open
    original_read = os.read
    linked = False
    read_sizes: list[int] = []

    def add_link_before_rejection_open(file, flags, mode=0o777, *, dir_fd=None):
        nonlocal linked
        if dir_fd is not None and file == rejection.name and not linked:
            os.link(rejection, outside)
            linked = True
        return original_open(file, flags, mode, dir_fd=dir_fd)

    def observe_read(descriptor: int, size: int) -> bytes:
        read_sizes.append(size)
        return original_read(descriptor, size)

    monkeypatch.setattr(inbox_module.os, "open", add_link_before_rejection_open)
    monkeypatch.setattr(inbox_module.os, "read", observe_read)
    with pytest.raises(
        InboxPlanError,
        match="single-link regular file",
    ):
        build_inbox_plan(root)

    assert linked is True
    assert outside.samefile(rejection)
    assert read_sizes == []




def test_rejection_reader_rechecks_link_count_after_bounded_read(
    tmp_path,
    monkeypatch,
) -> None:
    import os
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["bad", "good"])
    rejection = _write_rejection(root, "bad", "good")
    outside = tmp_path / "outside-rejection-link-after-read.json"
    original_read = os.read
    linked = False
    read_sizes: list[int] = []
    read_bytes: list[int] = []

    def add_link_after_read(descriptor: int, size: int) -> bytes:
        nonlocal linked
        read_sizes.append(size)
        chunk = original_read(descriptor, size)
        read_bytes.append(len(chunk))
        if chunk and not linked:
            os.link(rejection, outside)
            linked = True
        return chunk

    monkeypatch.setattr(inbox_module.os, "read", add_link_after_read)
    with pytest.raises(
        InboxPlanError,
        match="rejection record changed during bounded read",
    ):
        build_inbox_plan(root)

    assert linked is True
    assert outside.samefile(rejection)
    assert read_sizes
    assert max(read_sizes) <= inbox_module._MAX_REJECTION_BYTES + 1
    assert sum(read_bytes) <= inbox_module._MAX_REJECTION_BYTES + 1

@pytest.mark.parametrize(
    "directory_name",
    ["root", "requests", "payloads", "rejections"],
)
def test_inbox_plan_rejects_directory_entry_added_after_inventory(
    tmp_path,
    monkeypatch,
    directory_name: str,
) -> None:
    import os
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["keep"])
    (root / "rejections").mkdir()
    directory = root if directory_name == "root" else root / directory_name
    metadata = os.stat(directory, follow_symlinks=False)
    target_identity = (metadata.st_dev, metadata.st_ino)
    original_scandir = inbox_module.os.scandir
    injected = False

    class AddEntryAfterScan:
        def __init__(self, descriptor: int) -> None:
            self.iterator = original_scandir(descriptor)

        def __enter__(self):
            self.iterator.__enter__()
            return self

        def __exit__(self, *args):
            nonlocal injected
            try:
                return self.iterator.__exit__(*args)
            finally:
                if not injected:
                    (directory / "late-unexpected-entry.txt").write_text(
                        "added after inventory",
                        encoding="utf-8",
                    )
                    injected = True

        def __iter__(self):
            return self

        def __next__(self):
            return next(self.iterator)

    def scandir_after_mutation(path):
        if type(path) is int:
            opened = os.fstat(path)
            if (opened.st_dev, opened.st_ino) == target_identity and not injected:
                return AddEntryAfterScan(path)
        return original_scandir(path)

    monkeypatch.setattr(inbox_module.os, "scandir", scandir_after_mutation)

    with pytest.raises(
        InboxPlanError,
        match="changed during plan construction",
    ):
        build_inbox_plan(root)

    assert injected is True
    assert (directory / "late-unexpected-entry.txt").is_file()


def test_inbox_plan_rechecks_directory_after_file_identity_validation(
    tmp_path,
    monkeypatch,
) -> None:
    import os
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["keep"])
    requests_directory = root / "requests"
    requests_metadata = os.stat(requests_directory, follow_symlinks=False)
    requests_identity = (requests_metadata.st_dev, requests_metadata.st_ino)
    original_stat = inbox_module.os.stat
    request_file_stats = 0
    injected = False

    def add_entry_after_final_file_stat(path, *args, **kwargs):
        nonlocal request_file_stats, injected
        result = original_stat(path, *args, **kwargs)
        directory_descriptor = kwargs.get("dir_fd")
        if (
            path == "keep.json"
            and directory_descriptor is not None
            and not injected
        ):
            parent = os.fstat(directory_descriptor)
            if (parent.st_dev, parent.st_ino) == requests_identity:
                request_file_stats += 1
                # The first matching stat is the initial inventory read.
                # The second is the later file identity recheck. Inject after
                # that result so the final signature sweep must detect it.
                if request_file_stats == 2:
                    (requests_directory / "late-unexpected-entry.txt").write_text(
                        "added during file identity validation",
                        encoding="utf-8",
                    )
                    injected = True
        return result

    monkeypatch.setattr(inbox_module.os, "stat", add_entry_after_final_file_stat)

    with pytest.raises(
        InboxPlanError,
        match="directory changed during plan construction",
    ):
        build_inbox_plan(root)

    assert request_file_stats == 2
    assert injected is True
    assert (requests_directory / "late-unexpected-entry.txt").is_file()


@pytest.mark.parametrize(
    ("target", "expected_error"),
    [
        ("root", "inbox root changed during plan construction"),
        ("payloads", "inbox directory changed during plan construction"),
    ],
)
def test_inbox_plan_rechecks_early_directories_after_later_directory_validation(
    tmp_path,
    monkeypatch,
    target: str,
    expected_error: str,
) -> None:
    import os
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["keep"])
    (root / "rejections").mkdir()
    root_metadata = os.stat(root, follow_symlinks=False)
    root_identity = (root_metadata.st_dev, root_metadata.st_ino)
    original_stat = inbox_module.os.stat
    rejection_directory_stats = 0
    injected = False

    def mutate_earlier_directory_during_later_check(path, *args, **kwargs):
        nonlocal rejection_directory_stats, injected
        result = original_stat(path, *args, **kwargs)
        directory_descriptor = kwargs.get("dir_fd")
        if (
            path == "rejections"
            and directory_descriptor is not None
            and not injected
        ):
            parent = os.fstat(directory_descriptor)
            if (parent.st_dev, parent.st_ino) == root_identity:
                rejection_directory_stats += 1
                # Two calls belong to initial enumeration. The third is the
                # first final sweep, after "payloads" was checked. Mutate the
                # root or that earlier child so the second sweep must detect it.
                if rejection_directory_stats == 3:
                    location = root if target == "root" else root / "payloads"
                    (location / "late-unexpected-entry.txt").write_text(
                        "added during final sibling validation",
                        encoding="utf-8",
                    )
                    injected = True
        return result

    monkeypatch.setattr(
        inbox_module.os,
        "stat",
        mutate_earlier_directory_during_later_check,
    )

    with pytest.raises(InboxPlanError, match=expected_error):
        build_inbox_plan(root)

    assert rejection_directory_stats == 3
    assert injected is True
    late_entry = root / "late-unexpected-entry.txt" if target == "root" else (
        root / "payloads" / "late-unexpected-entry.txt"
    )
    assert late_entry.is_file()


def test_rejection_file_replacement_after_inventory_is_rejected(
    tmp_path,
    monkeypatch,
) -> None:
    import os
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["bad", "good"])
    rejection = _write_rejection(root, "bad", "good")
    original_path = rejection.with_name("bad.original.json")
    original_open = os.open
    replaced = False

    def replace_before_rejection_open(file, flags, mode=0o777, *, dir_fd=None):
        nonlocal replaced
        if dir_fd is not None and file == rejection.name and not replaced:
            rejection.rename(original_path)
            rejection.write_bytes(original_path.read_bytes())
            replaced = True
        return original_open(file, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(inbox_module.os, "open", replace_before_rejection_open)
    with pytest.raises(
        InboxPlanError,
        match="rejection record changed during bounded read",
    ):
        build_inbox_plan(root)

    assert replaced is True
    assert original_path.is_file()
    assert rejection.is_file()




@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b'{"value":NaN}', id="nan"),
        pytest.param(b'{"value":Infinity}', id="positive-infinity"),
        pytest.param(b'{"value":-Infinity}', id="negative-infinity"),
        pytest.param(b'{"value":1e10000}', id="float-overflow"),
    ],
)
def test_rejection_parser_rejects_non_finite_json_numbers(
    tmp_path,
    raw: bytes,
) -> None:
    root = _make_root(tmp_path, ["bad", "good"])
    rejection = _write_rejection(root, "bad", "good")
    rejection.write_bytes(raw)

    with pytest.raises(
        InboxPlanError,
        match="rejection record exceeds the configured JSON decoding limits",
    ):
        build_inbox_plan(root)


def test_ancestor_symlink_swap_during_root_open_is_rejected_before_inventory(
    tmp_path,
    monkeypatch,
) -> None:
    import os
    import sfra_memory.inbox as inbox_module

    root = _make_root(tmp_path, ["inside"])
    parent = root.parent
    parked_parent = parent.with_name("inbox-original")
    outside_parent = tmp_path / "outside-inbox"
    outside_root = outside_parent / root.name
    (outside_root / "requests").mkdir(parents=True)
    (outside_root / "payloads").mkdir()
    (outside_root / "requests" / "outside.json").write_text(
        "{}",
        encoding="utf-8",
    )

    original_open = os.open
    original_scandir = inbox_module.os.scandir
    swapped = False
    scan_calls: list[object] = []

    def swap_ancestor_before_root_child_open(file, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if dir_fd is not None and file == root.name and not swapped:
            parent.rename(parked_parent)
            parent.symlink_to(outside_parent, target_is_directory=True)
            swapped = True
        return original_open(file, flags, mode, dir_fd=dir_fd)

    def observe_scandir(path):
        scan_calls.append(path)
        return original_scandir(path)

    monkeypatch.setattr(inbox_module.os, "open", swap_ancestor_before_root_child_open)
    monkeypatch.setattr(inbox_module.os, "scandir", observe_scandir)
    try:
        with pytest.raises(
            InboxPlanError,
            match="inbox root path changed or is unsafe",
        ):
            build_inbox_plan(root)
    finally:
        if parent.is_symlink():
            parent.unlink()
        if parked_parent.exists():
            parked_parent.rename(parent)

    assert swapped is True
    assert scan_calls == []
