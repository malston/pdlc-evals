"""A to-do list, saved in one JSON file."""

import json
from datetime import datetime
from pathlib import Path


class TodoList:
    def __init__(self, path):
        self.path = Path(path)
        self.items = json.loads(self.path.read_text()) if self.path.exists() else []

    def save(self):
        self.path.write_text(json.dumps(self.items, indent=2) + "\n")

    def add(self, text, due=None):
        if due is not None:
            datetime.strptime(due, "%Y-%m-%d")
        item = {"id": len(self.items) + 1, "text": text, "done": False, "due": due}
        self.items.append(item)
        self.save()
        return item["id"]

    def lines(self):
        return [self._line(item) for item in self.items if not item["done"]]

    @staticmethod
    def _line(item):
        due = f" (due {item['due']})" if item.get("due") else ""
        return f"{item['id']} {item['text']}{due}"

    def done(self, item_id):
        for item in self.items:
            if item["id"] == item_id:
                item["done"] = True
                self.save()
                return
        raise KeyError(item_id)
