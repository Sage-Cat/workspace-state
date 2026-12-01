"""Codex command lines that capture recognizes; synthetic arguments only."""
import unittest

from workspace_state.capture import _explicit_resume_uuid, _interactive_codex

SESSION = "11111111-1111-4111-8111-111111111111"


def argv(*items):
    return [item.encode() for item in ("codex", *items)]


class CodexArgvTests(unittest.TestCase):
    def test_the_shared_daemon_flag_keeps_an_interactive_client_interactive(self):
        for items in (("--no-daemon", "resume", SESSION), ("--no-daemon",), ("resume", "--no-daemon", SESSION)):
            with self.subTest(items=items):
                self.assertIs(_interactive_codex(argv(*items)), True)
        self.assertIs(_interactive_codex(argv("--no-daemon", "exec", "task")), False)

    def test_the_resume_uuid_is_read_around_value_less_flags(self):
        for items in (("--no-daemon", "resume", SESSION), ("resume", "--no-daemon", SESSION),
                      ("resume", "--no-alt-screen", "--no-daemon", SESSION), ("resume", SESSION)):
            with self.subTest(items=items):
                self.assertEqual(_explicit_resume_uuid(argv(*items)), SESSION)
        for items in (("--no-daemon", "resume"), ("--no-daemon", "exec", SESSION), ("--model", "x", "resume", SESSION),
                      ("resume", "--last", SESSION), ("resume", f"Mention {SESSION}")):
            with self.subTest(items=items):
                self.assertIsNone(_explicit_resume_uuid(argv(*items)))


if __name__ == "__main__":
    unittest.main()
