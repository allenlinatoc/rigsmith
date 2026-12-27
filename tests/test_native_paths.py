import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

from rigsmith.core import RigsmithError, digest
from rigsmith.native_paths import (create_directory_exclusive, create_file_exclusive, create_file_guarded, delete_empty_directory, guard_existing_directory,
                                   guard_or_create_directory, guard_owned_file, rename_directory_no_replace, rename_guarded_file_no_replace,
                                   reserve_absent_file, watch_directory_changes, volume_is_read_only, set_directory_junction, guard_owned_link,
                                   _verify_posix_directory_chain)
from rigsmith.native_skills import inspect_link_destination
from rigsmith.project_discovery import _observe_skills, guard_observed_user_skills


class NativeDirectoryGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    @unittest.skipUnless(os.name == "nt", "Windows file sharing is required")
    def test_read_only_owned_file_guard_blocks_replacement_and_writes(self):
        path = self.root / "role.toml"
        path.write_bytes(b"role")
        with guard_existing_directory(self.root, prevent_replacement=True) as parent:
            with guard_owned_file(parent, path.name, digest(b"role"), allow_delete=False,
                                  prevent_replacement=True) as held:
                with self.assertRaises(PermissionError):
                    path.rename(self.root / "moved.toml")
                with self.assertRaises(PermissionError):
                    path.write_bytes(b"changed")
                held["verify"]()
        path.rename(self.root / "moved.toml")
        self.assertEqual((self.root / "moved.toml").read_bytes(), b"role")

    @unittest.skipUnless(os.name == "nt", "Windows transactional NTFS is required")
    def test_transactional_reservation_blocks_competing_file_creation_and_rolls_back(self):
        path = self.root / "profile.json"
        with reserve_absent_file(path) as verify:
            self.assertFalse(path.exists())
            with self.assertRaises(OSError):
                path.write_bytes(b"foreign")
            verify()
        self.assertFalse(path.exists())
        path.write_bytes(b"foreign")
        self.assertEqual(path.read_bytes(), b"foreign")

    @unittest.skipUnless(os.name == "nt", "Windows transactional NTFS is required")
    def test_transactional_reservation_can_allow_sibling_replacement(self):
        path = self.root / "state.db"
        active = self.root / "active.json"
        staged = self.root / "staged.json"
        active.write_bytes(b"old")
        staged.write_bytes(b"new")
        with reserve_absent_file(path, allow_sibling_writes=True) as verify:
            with self.assertRaises(OSError):
                path.write_bytes(b"foreign")
            os.replace(staged, active)
            verify()
        self.assertEqual(active.read_bytes(), b"new")
        self.assertFalse(path.exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional NTFS is required")
    def test_sibling_write_reservation_requires_existing_parent(self):
        with self.assertRaisesRegex(RigsmithError, "existing reservation parent"):
            with reserve_absent_file(self.root / "missing" / "state.db", allow_sibling_writes=True):
                pass

    @unittest.skipUnless(os.name == "nt", "Windows transactional NTFS is required")
    def test_transactional_reservation_handles_missing_parent_and_body_failure(self):
        parent = self.root / "profiles"
        path = parent / "profile.json"
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            with reserve_absent_file(path) as verify:
                self.assertFalse(parent.exists())
                with self.assertRaises(OSError) as error:
                    parent.mkdir()
                self.assertEqual(error.exception.winerror, 6800)
                verify()
                raise RuntimeError("interrupted")
        self.assertFalse(parent.exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional NTFS is required")
    def test_transactional_reservation_never_adopts_an_existing_file(self):
        path = self.root / "profile.json"
        path.write_bytes(b"foreign")
        with self.assertRaises(OSError):
            with reserve_absent_file(path):
                pass
        self.assertEqual(path.read_bytes(), b"foreign")

    @unittest.skipUnless(os.name == "nt", "Windows directory case behavior is required")
    def test_transactional_reservation_rejects_case_sensitive_parent(self):
        parent = self.root / "case-sensitive"
        parent.mkdir()
        result = subprocess.run(["fsutil.exe", "file", "setCaseSensitiveInfo", str(parent), "enable"],
                                capture_output=True, text=True)
        if result.returncode:
            self.skipTest("Case-sensitive directory setup is unavailable")
        foreign = parent / "profile.JSON"
        foreign.write_bytes(b"foreign")
        with self.assertRaisesRegex(RigsmithError, "Case-sensitive native directory"):
            with reserve_absent_file(parent / "profile.json"):
                pass
        self.assertEqual(foreign.read_bytes(), b"foreign")

    @unittest.skipUnless(os.name == "nt", "Windows directory oplocks are required")
    def test_directory_watch_detects_create_delete_even_when_tree_is_restored(self):
        path = self.root / "temporary.toml"
        with self.assertRaisesRegex(RigsmithError, "Directory changed"):
            with watch_directory_changes(self.root) as verify:
                verify()
                path.write_bytes(b"foreign")
                path.unlink()
                with self.assertRaisesRegex(RigsmithError, "Directory changed"):
                    verify()
                with self.assertRaisesRegex(RigsmithError, "Directory changed"):
                    verify()

    @unittest.skipUnless(os.name == "nt", "Windows directory oplocks are required")
    def test_directory_watch_detects_modify_restore_and_ignores_nested_changes(self):
        role = self.root / "role.toml"
        role.write_bytes(b"before")
        nested = self.root / "nested"
        nested.mkdir()
        with watch_directory_changes(self.root) as verify:
            (nested / "child").write_bytes(b"nested")
            verify()
        with self.assertRaisesRegex(RigsmithError, "Directory changed"):
            with watch_directory_changes(self.root) as verify:
                role.write_bytes(b"changed")
                role.write_bytes(b"before")
                with self.assertRaisesRegex(RigsmithError, "Directory changed"):
                    verify()

    @unittest.skipUnless(os.name == "nt", "Windows directory notifications are required")
    def test_name_watch_ignores_content_changes_but_detects_transient_names(self):
        existing = self.root / "existing"
        existing.write_bytes(b"before")
        with watch_directory_changes(self.root, names_only=True) as verify:
            existing.write_bytes(b"after")
            verify()
        transient = self.root / "transient"
        with self.assertRaisesRegex(RigsmithError, "Directory changed"):
            with watch_directory_changes(self.root, names_only=True) as verify:
                transient.write_bytes(b"foreign")
                transient.unlink()
                with self.assertRaisesRegex(RigsmithError, "Directory changed"):
                    verify()

    @unittest.skipUnless(os.name == "nt", "Windows directory notifications are required")
    def test_recursive_name_watch_detects_nested_transient_names(self):
        nested = self.root / "nested"
        nested.mkdir()
        with self.assertRaisesRegex(RigsmithError, "Directory changed"):
            with watch_directory_changes(self.root, names_only=True, subtree=True) as verify:
                transient = nested / "SKILL.md"
                transient.write_bytes(b"foreign")
                transient.unlink()
                verify()

    @unittest.skipUnless(os.name == "nt", "Windows file sharing and notifications are required")
    def test_user_skill_guard_holds_existing_files_and_detects_nested_names(self):
        nested = self.root / "nested"
        nested.mkdir()
        skill = nested / "SKILL.md"
        skill.write_bytes(b"---\nname: example\n---\n")
        observed = _observe_skills(self.root, "user", root_exists=True)
        with guard_observed_user_skills(self.root, observed) as verify:
            with self.assertRaises(PermissionError):
                skill.write_bytes(b"changed")
            verify()
        with self.assertRaisesRegex(RigsmithError, "Directory changed"):
            with guard_observed_user_skills(self.root, observed) as verify:
                new = nested / "new"
                new.mkdir()
                new.rmdir()
                verify()
        self.assertEqual(skill.read_bytes(), b"---\nname: example\n---\n")

    @unittest.skipUnless(os.name == "nt", "Windows directory notifications are required")
    def test_user_skill_guard_detects_transient_missing_root(self):
        root = self.root / "missing" / "skills"
        observed = _observe_skills(root, "user", root_exists=False)
        with self.assertRaisesRegex(RigsmithError, "Directory changed"):
            with guard_observed_user_skills(root, observed) as verify:
                root.parent.mkdir()
                root.parent.rmdir()
                verify()

    def test_posix_chain_verification_uses_held_parent_and_rejects_replacement(self):
        root = Path("anchor")
        child = root / "child"
        directory = lambda inode: SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_dev=1, st_ino=inode)
        original = [(root, directory(10), 100), (child, directory(11), 101)]
        with patch("rigsmith.native_paths.os.stat", side_effect=[directory(10), directory(11)]) as observe, \
                patch("rigsmith.native_paths.os.fstat", side_effect=[directory(10), directory(11)]):
            _verify_posix_directory_chain(original)
        self.assertEqual(observe.call_args_list,
                         [call(root, follow_symlinks=False), call("child", dir_fd=100, follow_symlinks=False)])
        with patch("rigsmith.native_paths.os.stat", side_effect=[directory(10), directory(12)]), \
                patch("rigsmith.native_paths.os.fstat", side_effect=[directory(10), directory(11)]):
            with self.assertRaisesRegex(RigsmithError, "directory changed"):
                _verify_posix_directory_chain(original)
        link = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_dev=1, st_ino=11)
        with patch("rigsmith.native_paths.os.stat", side_effect=[directory(10), link]), \
                patch("rigsmith.native_paths.os.fstat", side_effect=[directory(10), directory(11)]):
            with self.assertRaisesRegex(RigsmithError, "directory changed"):
                _verify_posix_directory_chain(original)

    def test_guarded_writable_temporary_volume_is_not_read_only(self):
        probe = self.root / "probe"
        probe.write_bytes(b"writable")
        with guard_existing_directory(self.root) as directory:
            self.assertFalse(volume_is_read_only(directory))
        self.assertEqual(probe.read_bytes(), b"writable")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound junction retarget")
    def test_guarded_junction_retarget_preserves_link_identity_and_targets(self):
        first = self.root / "first"
        second = self.root / "second"
        first.mkdir()
        second.mkdir()
        (first / "resource").write_bytes(b"first")
        (second / "resource").write_bytes(b"second")
        with guard_existing_directory(self.root, allow_create=True, allow_rename=True) as parent:
            with create_directory_exclusive(parent, "probe") as directory:
                set_directory_junction(directory, first)
            old = inspect_link_destination(self.root, "probe")
            with guard_owned_link(parent, "probe", old, allow_retarget=True) as link:
                changed = link["retarget"](second)
                link["verify"]()
                self.assertEqual(changed["identity"], old["identity"])
                self.assertEqual((self.root / "probe" / "resource").read_bytes(), b"second")
            with self.assertRaisesRegex(RigsmithError, "changed since receipt"):
                with guard_owned_link(parent, "probe", old):
                    pass
        self.assertEqual((first / "resource").read_bytes(), b"first")
        self.assertEqual((second / "resource").read_bytes(), b"second")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound junction retarget")
    def test_junction_retarget_requires_explicit_guard_and_absolute_target(self):
        target = self.root / "target"
        target.mkdir()
        with guard_existing_directory(self.root, allow_create=True, allow_rename=True) as parent:
            with create_directory_exclusive(parent, "probe") as directory:
                set_directory_junction(directory, target)
            old = inspect_link_destination(self.root, "probe")
            with guard_owned_link(parent, "probe", old) as link:
                with self.assertRaisesRegex(RigsmithError, "Invalid native junction retarget"):
                    link["retarget"](target)
            with guard_owned_link(parent, "probe", old, allow_retarget=True) as link:
                with self.assertRaisesRegex(RigsmithError, "Invalid native junction retarget"):
                    link["retarget"](Path("relative"))
                link["verify"]()
            self.assertEqual(inspect_link_destination(self.root, "probe"), old)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound junction creation")
    def test_exclusive_directory_can_become_junction_without_touching_target(self):
        target = self.root / "target"
        target.mkdir()
        (target / "resource").write_bytes(b"preserve")
        with guard_existing_directory(self.root, allow_create=True) as parent:
            with create_directory_exclusive(parent, "probe") as directory:
                set_directory_junction(directory, target)
        link = self.root / "probe"
        self.assertEqual(getattr(link.lstat(), "st_reparse_tag", 0), 0xA0000003)
        self.assertEqual((link / "resource").read_bytes(), b"preserve")
        link.rmdir()
        self.assertEqual((target / "resource").read_bytes(), b"preserve")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound junction creation")
    def test_junction_creation_rejects_nonempty_directory(self):
        target = self.root / "target"
        target.mkdir()
        with guard_existing_directory(self.root, allow_create=True) as parent:
            with create_directory_exclusive(parent, "probe") as directory:
                (directory["path"] / "user-file").write_bytes(b"preserve")
                with self.assertRaisesRegex(RigsmithError, "not empty"):
                    set_directory_junction(directory, target)
        self.assertEqual((self.root / "probe" / "user-file").read_bytes(), b"preserve")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound junction creation")
    def test_junction_creation_preserves_file_added_after_empty_check(self):
        from contextlib import contextmanager

        target = self.root / "target"
        target.mkdir()
        original_scandir = os.scandir
        with guard_existing_directory(self.root, allow_create=True) as parent:
            with create_directory_exclusive(parent, "probe") as directory:
                injected = False

                @contextmanager
                def add_after_check(path):
                    nonlocal injected
                    with original_scandir(path) as entries:
                        yield entries
                    (directory["path"] / "user-file").write_bytes(b"preserve")
                    injected = True

                with patch("rigsmith.native_paths.os.scandir", side_effect=add_after_check):
                    with self.assertRaises(OSError):
                        set_directory_junction(directory, target)
                self.assertTrue(injected)
        self.assertEqual((self.root / "probe" / "user-file").read_bytes(), b"preserve")

    def test_guard_holds_or_detects_directory_rename(self):
        original = self.root / "original"
        moved = self.root / "moved"
        original.mkdir()
        with guard_existing_directory(original) as guard:
            guard["verify"]()
            try:
                original.rename(moved)
            except OSError:
                # Some filesystems enforce the open-handle sharing restriction.
                pass
            else:
                original.mkdir()
                with self.assertRaises((RigsmithError, OSError)):
                    guard["verify"]()
                original.rmdir()
                moved.rename(original)
        original.rename(moved)
        self.assertTrue(moved.is_dir())

    def test_guard_rejects_directory_link(self):
        target = self.root / "target"
        target.mkdir()
        link = self.root / "link"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        with self.assertRaises(RigsmithError):
            with guard_existing_directory(link):
                pass

    def test_guard_detects_replacement_with_directory_link(self):
        original = self.root / "original"
        moved = self.root / "moved"
        original.mkdir()
        with guard_existing_directory(original) as guard:
            try:
                original.rename(moved)
            except OSError as exc:
                self.skipTest(f"Filesystem prevents replacement while guarded: {exc}")
            try:
                original.symlink_to(moved, target_is_directory=True)
            except OSError as exc:
                moved.rename(original)
                self.skipTest(f"Directory symlinks unavailable: {exc}")
            try:
                with self.assertRaises((RigsmithError, OSError)):
                    guard["verify"]()
            finally:
                original.unlink()
                moved.rename(original)

    def test_handle_rename_publishes_without_overwriting(self):
        source = self.root / "staged"
        source.mkdir()
        (source / "skill").write_bytes(b"content")
        foreign = self.root / "foreign"
        foreign.mkdir()
        (foreign / "user").write_bytes(b"preserve")
        with guard_existing_directory(self.root, allow_create=True) as parent:
            with guard_existing_directory(source, allow_rename=True) as staged:
                if os.name != "nt":
                    with self.assertRaisesRegex(RigsmithError, "unavailable"):
                        rename_directory_no_replace(parent, staged, "published")
                    self.assertEqual((source / "skill").read_bytes(), b"content")
                    return
                with self.assertRaises(FileExistsError):
                    rename_directory_no_replace(parent, staged, "foreign")
                self.assertEqual((foreign / "user").read_bytes(), b"preserve")
                self.assertEqual((source / "skill").read_bytes(), b"content")
                rename_directory_no_replace(parent, staged, "published")
        self.assertFalse(source.exists())
        self.assertEqual((self.root / "published" / "skill").read_bytes(), b"content")

    @unittest.skipUnless(os.name == "nt", "Windows handle-sharing behavior")
    def test_rename_handle_blocks_source_move_during_commit(self):
        source = self.root / "staged"
        outside = self.root / "outside"
        source.mkdir()
        outside.mkdir()
        with guard_existing_directory(self.root, allow_create=True) as parent:
            with guard_existing_directory(source, allow_rename=True) as staged:
                verify = staged["verify"]

                def race():
                    verify()
                    source.rename(outside / "staged")

                staged["verify"] = race
                with self.assertRaises(OSError):
                    rename_directory_no_replace(parent, staged, "published")
        self.assertTrue(source.is_dir())
        self.assertFalse((outside / "staged").exists())
        self.assertFalse((self.root / "published").exists())

    def test_handle_relative_file_creation_never_overwrites(self):
        with guard_existing_directory(self.root, allow_create=True) as parent:
            create_file_exclusive(parent, "resource.txt", b"first")
            with self.assertRaises(FileExistsError):
                create_file_exclusive(parent, "resource.txt", b"replacement")
            self.assertEqual((self.root / "resource.txt").read_bytes(), b"first")
            for name in ("../escape", "AUX", "file:stream", "bad/name"):
                with self.subTest(name=name), self.assertRaises(RigsmithError):
                    create_file_exclusive(parent, name, b"data")

    def test_handle_relative_file_creation_does_not_follow_existing_link(self):
        target = self.root / "target"
        target.write_bytes(b"preserve")
        link = self.root / "resource"
        try:
            link.symlink_to(target)
        except OSError as exc:
            self.skipTest(f"File symlinks unavailable: {exc}")
        with guard_existing_directory(self.root, allow_create=True) as parent:
            with self.assertRaises(OSError):
                create_file_exclusive(parent, "resource", b"replacement")
        self.assertEqual(target.read_bytes(), b"preserve")

    def test_exclusive_directory_creation_keeps_held_identity_and_foreign_contents(self):
        with guard_existing_directory(self.root, allow_create=True) as parent:
            if os.name != "nt":
                with self.assertRaisesRegex(RigsmithError, "unavailable"):
                    with create_directory_exclusive(parent, "staged"):
                        pass
                return
            with create_directory_exclusive(parent, "staged") as staged:
                create_file_exclusive(staged, "resource.txt", b"content")
                with self.assertRaises(OSError):
                    with create_directory_exclusive(parent, "staged"):
                        pass
                rename_directory_no_replace(parent, staged, "published")
        self.assertEqual((self.root / "published" / "resource.txt").read_bytes(), b"content")

    def test_guard_or_create_preserves_existing_siblings(self):
        sibling = self.root / "user-file"
        sibling.write_bytes(b"preserve")
        destination = self.root / "new" / "skills"
        if os.name != "nt":
            with self.assertRaisesRegex(RigsmithError, "unavailable"):
                with guard_or_create_directory(destination):
                    pass
            self.assertFalse(destination.exists())
            return
        with guard_or_create_directory(destination) as guard:
            self.assertEqual([Path(item["path"]) for item in guard["created"]],
                             [self.root / "new", destination])
            create_file_exclusive(guard, "resource", b"data")
        self.assertEqual((destination / "resource").read_bytes(), b"data")
        self.assertEqual(sibling.read_bytes(), b"preserve")
        with guard_or_create_directory(destination) as guard:
            self.assertEqual(guard["created"], [])

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_cross_directory_rename_remains_handle_bound_and_no_replace(self):
        source_parent_path = self.root / "client"
        target_path = source_parent_path / "skills"
        target_path.mkdir(parents=True)
        with guard_existing_directory(source_parent_path, allow_create=True) as source_parent:
            with guard_existing_directory(target_path, allow_create=True) as target:
                with create_directory_exclusive(source_parent, ".rigsmith-stage-test") as stage:
                    create_file_exclusive(stage, "SKILL.md", b"content")
                    other_volume = {**target, "identity": (target["identity"][0] + 1, *target["identity"][1:])}
                    with self.assertRaisesRegex(RigsmithError, "different volumes"):
                        rename_directory_no_replace(other_volume, stage, "probe", source_parent=source_parent)
                    self.assertTrue((source_parent_path / ".rigsmith-stage-test" / "SKILL.md").is_file())
                    rename_directory_no_replace(target, stage, "probe", source_parent=source_parent)
        self.assertFalse((source_parent_path / ".rigsmith-stage-test").exists())
        self.assertEqual((target_path / "probe" / "SKILL.md").read_bytes(), b"content")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_directory_rename_rejects_held_verified_file(self):
        source_parent_path = self.root / "client"
        target_path = source_parent_path / "skills"
        target_path.mkdir(parents=True)
        with guard_existing_directory(source_parent_path, allow_create=True) as source_parent:
            with guard_existing_directory(target_path, allow_create=True) as target:
                with create_directory_exclusive(source_parent, ".rigsmith-stage-test") as stage:
                    create_file_exclusive(stage, "SKILL.md", b"content")
                    with guard_owned_file(stage, "SKILL.md", digest(b"content"), allow_delete=False):
                        with self.assertRaises(OSError):
                            (stage["path"] / "SKILL.md").write_bytes(b"changed")
                        with self.assertRaises(OSError):
                            rename_directory_no_replace(target, stage, "probe", source_parent=source_parent)
        self.assertEqual((source_parent_path / ".rigsmith-stage-test" / "SKILL.md").read_bytes(), b"content")
        self.assertFalse((target_path / "probe").exists())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native creation")
    def test_guarded_creation_keeps_new_file_unchanged_until_release(self):
        with guard_existing_directory(self.root, allow_create=True) as parent:
            with create_file_guarded(parent, "resource", b"content") as held:
                held["verify"]()
                with self.assertRaises(OSError):
                    (self.root / "resource").write_bytes(b"changed")
                with self.assertRaises(OSError):
                    (self.root / "resource").rename(self.root / "other")
                with self.assertRaises(FileExistsError):
                    with create_file_guarded(parent, "resource", b"foreign"):
                        pass
        self.assertEqual((self.root / "resource").read_bytes(), b"content")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native creation")
    def test_guarded_file_rename_preserves_existing_destination(self):
        destination = self.root / "SKILL.md"
        destination.write_bytes(b"foreign")
        with guard_existing_directory(self.root, allow_create=True) as parent:
            with create_file_guarded(parent, "temporary", b"complete") as held:
                with self.assertRaises(FileExistsError):
                    rename_guarded_file_no_replace(parent, held, destination.name)
                held["verify"]()
        self.assertEqual(destination.read_bytes(), b"foreign")
        self.assertEqual((self.root / "temporary").read_bytes(), b"complete")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native deletion")
    def test_owned_file_guard_blocks_edits_and_deletes_only_held_file(self):
        owned = self.root / "owned"
        owned.write_bytes(b"owned data")
        foreign = self.root / "foreign"
        foreign.write_bytes(b"preserve")
        with guard_existing_directory(self.root, allow_create=True) as parent:
            with guard_owned_file(parent, "owned", digest(b"owned data")) as held:
                with self.assertRaises(OSError):
                    owned.write_bytes(b"changed")
                with self.assertRaises(OSError):
                    owned.rename(self.root / "other")
                held["delete"]()
        self.assertFalse(owned.exists())
        self.assertEqual(foreign.read_bytes(), b"preserve")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native deletion")
    def test_owned_file_guard_rejects_modified_links_and_hardlinks(self):
        target = self.root / "target"
        target.write_bytes(b"preserve")
        with guard_existing_directory(self.root, allow_create=True) as parent:
            with self.assertRaises(RigsmithError):
                with guard_owned_file(parent, "target", digest(b"different")):
                    pass
            hardlink = self.root / "hardlink"
            os.link(target, hardlink)
            with self.assertRaises(RigsmithError):
                with guard_owned_file(parent, "target", digest(b"preserve")):
                    pass
            hardlink.unlink()
            link = self.root / "symlink"
            try:
                link.symlink_to(target)
            except OSError as exc:
                self.skipTest(f"File symlinks unavailable: {exc}")
            with self.assertRaises((RigsmithError, OSError)):
                with guard_owned_file(parent, "symlink", digest(b"preserve")):
                    pass
        self.assertEqual(target.read_bytes(), b"preserve")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native deletion")
    def test_empty_directory_deletion_preserves_nonempty_directory(self):
        directory = self.root / "owned"
        directory.mkdir()
        (directory / "user-file").write_bytes(b"preserve")
        with guard_existing_directory(directory, allow_rename=True, deny_write=True) as held:
            with self.assertRaisesRegex(RigsmithError, "not empty"):
                delete_empty_directory(held)
        self.assertEqual((directory / "user-file").read_bytes(), b"preserve")
        (directory / "user-file").unlink()
        with guard_existing_directory(directory, allow_rename=True, deny_write=True) as held:
            delete_empty_directory(held)
        self.assertFalse(directory.exists())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native deletion")
    def test_directory_deletion_does_not_remove_late_foreign_file(self):
        from rigsmith import native_paths

        directory = self.root / "owned"
        directory.mkdir()
        original_delete = native_paths._windows_mark_delete

        def add_foreign(handle):
            (directory / "user-file").write_bytes(b"preserve")
            original_delete(handle)

        with guard_existing_directory(directory, allow_rename=True, deny_write=True) as held:
            with patch("rigsmith.native_paths._windows_mark_delete", side_effect=add_foreign):
                with self.assertRaises(OSError):
                    delete_empty_directory(held)
        self.assertEqual((directory / "user-file").read_bytes(), b"preserve")


if __name__ == "__main__":
    unittest.main()
