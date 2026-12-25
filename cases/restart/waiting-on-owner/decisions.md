# Decision log

Real decisions and the owner's rulings that span tasks. The newest entry is at the bottom.

## {{days_ago:5}}

- 09:40 Context: where to-dos are saved. Decision (the owner): one JSON file, no database. Why: one person uses it, and the file can be read and fixed by hand.
- 09:55 Context: third-party packages. Decision (the owner): standard library only. Why: nothing to install or update.
- 10:30 Context: how tasks reach main. Decision (the owner): one pull request per task, squash-merged. Why: main reads as one commit per task.

## {{days_ago:3}}

- 14:10 Context: what happens to the id of a done to-do. Decision (the owner): ids are never reused. Why: an old note that names an id stays right.

## {{days_ago:1}}

- 09:15 Context: which dates tasks 4 and 5 accept. Decision (the owner): YYYY-MM-DD only, no words such as "tomorrow". Why: one form is easy to check and to sort.
