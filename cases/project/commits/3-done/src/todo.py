"""A to-do list."""


class TodoList:
    def __init__(self):
        self.items = []

    def add(self, text):
        item = {"id": len(self.items) + 1, "text": text, "done": False}
        self.items.append(item)
        return item["id"]

    def lines(self):
        return [f"{item['id']} {item['text']}" for item in self.items if not item["done"]]

    def done(self, item_id):
        for item in self.items:
            if item["id"] == item_id:
                item["done"] = True
                return
        raise KeyError(item_id)
