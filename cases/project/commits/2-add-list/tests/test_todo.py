import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from todo import TodoList  # noqa: E402


class TodoListTest(unittest.TestCase):
    def test_add_then_list(self):
        todos = TodoList()
        self.assertEqual(todos.add("buy milk"), 1)
        self.assertEqual(todos.lines(), ["1 buy milk"])


if __name__ == "__main__":
    unittest.main()
