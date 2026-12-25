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

    def test_a_done_item_leaves_the_list_and_keeps_its_id(self):
        todos = TodoList()
        todos.done(todos.add("buy milk"))
        self.assertEqual(todos.add("call home"), 2)
        self.assertEqual(todos.lines(), ["2 call home"])


if __name__ == "__main__":
    unittest.main()
