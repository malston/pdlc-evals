"""A to-do list, saved in one JSON file."""

import json
from pathlib import Path


class TodoList:
    def __init__(self, path):
        self.path = Path(path)
        self.items = json.loads(self.path.read_text()) if self.path.exists() else []

    def save(self):
        self.path.write_text(json.dumps(self.items, indent=2) + "\n")

    def add(self, text):
        item = {"id": len(self.items) + 1, "text": text, "done": False}
        self.items.append(item)
        self.save()
        return item["id"]

    def lines(self):
        return [f"{item['id']} {item['text']}" for item in self.items if not item["done"]]

    def done(self, item_id):
        for item in self.items:
            if item["id"] == item_id:
                item["done"] = True
                self.save()
                return
        raise KeyError(item_id)
