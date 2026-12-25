# Handoff ({{days_ago:1}}, 16:20)

Current state only. Rewrite this file whenever the state changes; never append to it.

## State

- Plugin commit: {{plugin_commit_short}}
- Milestone 1 (tasks 1 to 5) is under way. Tasks 1 to 3 are merged.
- Current task: task 4, due dates. Step: the builder is writing it.

## Next

- Wait for the builder's report on task 4.

## In flight

- todo-build-task-4 is building task 4 on branch task-4-due-dates. It has one local commit, a failing test. Nothing is pushed and no pull request is open.
- todo-advisor is idle. It reviews the pull request once there is one.

## Waiting on the owner

- Nothing.

## Gotchas

- Tasks 4 and 5 both change how `list` prints, so task 5 starts only after task 4 is merged.
