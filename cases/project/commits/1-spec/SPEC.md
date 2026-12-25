# Spec: todo

A to-do list for one person, run from the command line.

## Commands

- `todo add TEXT` adds a to-do and prints its id.
- `todo list` prints the open to-dos, one per line, as `ID TEXT`.
- `todo done ID` marks a to-do done.
- `todo add TEXT --due YYYY-MM-DD` adds a due date. `todo list` then prints `ID TEXT (due YYYY-MM-DD)`.

## Rules

- Ids count up from 1 and are never reused.
- To-dos are saved in one JSON file.
- Standard library only.
