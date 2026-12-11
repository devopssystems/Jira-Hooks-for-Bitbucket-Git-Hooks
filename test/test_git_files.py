"""Unit tests for reading the changed files of commits in jhfb_hooks.git."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# Make the package importable when running from local-hooks/
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jhfb_hooks.git import (
    MAX_CHANGED_FILES,
    ZERO_SHA,
    CommitInfo,
    get_files_for_commits,
    get_staged_files,
    is_rebase_in_progress,
    parse_name_status,
    with_changed_files,
)

SHA_A = "a" * 40
SHA_B = "b" * 40


class ParseNameStatusTest(unittest.TestCase):
    def test_lists_paths_per_commit(self) -> None:
        output = f"{SHA_A}\0M\0src/Invoice.ts\0D\0old.md\0{SHA_B}\0A\0docs/guide.md\0"

        self.assertEqual(
            parse_name_status(output),
            {SHA_A: ["src/Invoice.ts", "old.md"], SHA_B: ["docs/guide.md"]},
        )

    def test_lists_old_and_new_path_of_a_rename_and_the_new_path_of_a_copy(self) -> None:
        output = f"{SHA_A}\0R100\0a.txt\0b c.txt\0C075\0template.md\0copy.md\0"

        self.assertEqual(parse_name_status(output), {SHA_A: ["a.txt", "b c.txt", "copy.md"]})

    def test_lists_paths_without_commit_id_under_the_empty_key(self) -> None:
        self.assertEqual(parse_name_status("A\0new.txt\0M\0src/a.ts\0"), {"": ["new.txt", "src/a.ts"]})

    def test_returns_empty_result_for_empty_output(self) -> None:
        self.assertEqual(parse_name_status(""), {})

    def test_rejects_unexpected_output(self) -> None:
        self.assertIsNone(parse_name_status("not a status\0path\0"))
        self.assertIsNone(parse_name_status(f"{SHA_A}\0R100\0only-old-path\0"))
        self.assertIsNone(parse_name_status("M\0\0"))


class WithChangedFilesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.commits = [
            CommitInfo(hash=SHA_A, message="ABC-1 first", author_display_name="Dev"),
            CommitInfo(hash=SHA_B, message="ABC-1 merge", author_display_name="Dev"),
        ]

    def test_attaches_the_files_of_each_commit(self) -> None:
        commits = with_changed_files(self.commits, {SHA_A: ["src/a.ts"]})

        self.assertEqual(commits[0].files, ("src/a.ts",))
        self.assertEqual(commits[1].files, ())
        self.assertEqual(commits[0].to_dict()["files"], ["src/a.ts"])

    def test_keeps_files_unknown_when_git_failed(self) -> None:
        commits = with_changed_files(self.commits, None)

        self.assertIsNone(commits[0].files)
        self.assertNotIn("files", commits[0].to_dict())

    def test_keeps_files_unknown_above_the_limit(self) -> None:
        half = [f"src/File{index}.ts" for index in range(MAX_CHANGED_FILES // 2)]

        at_limit = with_changed_files(self.commits, {SHA_A: half, SHA_B: half})
        above_limit = with_changed_files(self.commits, {SHA_A: half, SHA_B: [*half, "one-more.ts"]})

        self.assertEqual(len(at_limit[1].files or ()), MAX_CHANGED_FILES // 2)
        self.assertIsNone(above_limit[0].files)
        self.assertIsNone(above_limit[1].files)


class GitRepositoryTest(unittest.TestCase):
    """Reads changed files from a real temporary repository."""

    def setUp(self) -> None:
        self._previous_cwd = os.getcwd()
        self._directory = tempfile.TemporaryDirectory()
        os.chdir(self._directory.name)
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.email", "dev@example.com")
        self._git("config", "user.name", "Dev")

    def tearDown(self) -> None:
        os.chdir(self._previous_cwd)
        self._directory.cleanup()

    def _git(self, *args: str) -> str:
        return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout.strip()

    def _commit(self, message: str, files: dict[str, str], *extra: str) -> str:
        for name, content in files.items():
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            Path(name).write_text(content, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message, *extra)
        return self._git("rev-parse", "HEAD")

    def test_reads_the_files_of_root_rename_merge_and_empty_commits(self) -> None:
        root = self._commit("root", {"a.txt": "a\n"})
        self._git("mv", "a.txt", "b c.txt")
        rename = self._commit("rename", {"docs/guide.md": "g\n"})
        empty = self._commit("empty", {}, "--allow-empty")
        self._git("switch", "-q", "-c", "side", root)
        side = self._commit("side", {"src/side.ts": "s\n"})
        self._git("switch", "-q", "main")
        self._git("merge", "-q", "--no-edit", "side")
        merge = self._git("rev-parse", "HEAD")

        files = get_files_for_commits([root, rename, empty, side, merge])

        self.assertEqual(
            files,
            {
                root: ["a.txt"],
                rename: ["a.txt", "b c.txt", "docs/guide.md"],
                empty: [],
                side: ["src/side.ts"],
                merge: [],
            },
        )

    def test_reports_a_rebase_only_while_it_is_stopped(self) -> None:
        self._commit("root", {"a.txt": "root\n"})
        self._git("switch", "-q", "-c", "feature/ABC-1-rebase")
        self._commit("ABC-1 feature", {"a.txt": "feature\n"})
        self._git("switch", "-q", "main")
        self._commit("main", {"a.txt": "main\n"})
        self._git("switch", "-q", "feature/ABC-1-rebase")
        self.assertFalse(is_rebase_in_progress())

        conflict = subprocess.run(["git", "rebase", "-q", "main"], capture_output=True, text=True, check=False)

        self.assertNotEqual(conflict.returncode, 0)
        self.assertTrue(is_rebase_in_progress())
        self._git("rebase", "--abort")
        self.assertFalse(is_rebase_in_progress())

    def test_returns_none_for_an_unknown_commit(self) -> None:
        self._commit("root", {"a.txt": "a\n"})

        self.assertIsNone(get_files_for_commits(["0" * 40]))

    def test_reads_the_staged_files(self) -> None:
        self._commit("root", {"a.txt": "a\n"})
        Path("staged.txt").write_text("s\n", encoding="utf-8")
        Path("unstaged.txt").write_text("u\n", encoding="utf-8")
        self._git("add", "staged.txt")

        self.assertEqual(get_staged_files(), ["staged.txt"])

    def test_commit_of_the_commit_msg_hook_uses_the_zero_sha(self) -> None:
        commits = with_changed_files(
            [CommitInfo(hash=ZERO_SHA, message="ABC-1", author_display_name="Dev")],
            {ZERO_SHA: ["staged.txt"]},
        )

        self.assertEqual(commits[0].files, ("staged.txt",))


if __name__ == "__main__":
    unittest.main()
