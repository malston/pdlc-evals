import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from todo import TodoList  # noqa: E402


class TodoListTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "todo.json"

    def test_add_then_list(self):
        todos = TodoList(self.path)
        self.assertEqual(todos.add("buy milk"), 1)
        self.assertEqual(todos.lines(), ["1 buy milk"])

    def test_a_done_item_leaves_the_list_and_keeps_its_id(self):
        todos = TodoList(self.path)
        todos.done(todos.add("buy milk"))
        self.assertEqual(todos.add("call home"), 2)
        self.assertEqual(todos.lines(), ["2 call home"])

    def test_items_are_saved(self):
        TodoList(self.path).add("buy milk")
        self.assertEqual(TodoList(self.path).lines(), ["1 buy milk"])

    def test_a_due_date_is_listed(self):
        todos = TodoList(self.path)
        todos.add("pay rent", due="2030-01-31")
        self.assertEqual(todos.lines(), ["1 pay rent (due 2030-01-31)"])

    def test_a_due_date_must_be_year_month_day(self):
        with self.assertRaises(ValueError):
            TodoList(self.path).add("pay rent", due="tomorrow")


if __name__ == "__main__":
    unittest.main()
