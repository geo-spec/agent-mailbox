import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from exchange.core import Exchange, Refused  # noqa: E402


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class Case(unittest.TestCase):
    """Три поддельных участника: claude и codex пишут друг другу всё, guest - только вопросы и данные для claude."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name) / "home"
        self.clock = Clock()
        self.x = Exchange(self.home, self.clock)
        self.keys = {name: self.x.add(name, level) for name, level in
                     (("claude", "about_me"), ("codex", "about_me"), ("guest", "open"))}
        for src, dst, tasks in (("claude", "codex", True), ("codex", "claude", True), ("claude", "guest", True), ("guest", "claude", False)):
            self.x.link(src, dst, tasks)

    def refused(self, code, call, *args, **kwargs):
        with self.assertRaises(Refused) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, caught.exception.text)

    def texts(self, name):
        return [message["text"] for message in self.x.inbox(name)["messages"]]
