---
name: tidy
description: Checks this project's stale Tempo questions (open, with no news for 14 days or more) against the repo, and withdraws, rewords or keeps each one. Typed by the user as /tempo:tidy.
disable-model-invocation: true
allowed-tools: Bash("${CLAUDE_PLUGIN_ROOT}"/bin/tempo slash tidy *)
---

The user typed /tempo:tidy to check this project's stale questions in Tempo: open questions
with no news (asked, reworded, or context from you) and no check for 14 days or more. These
are all of them, with no weekly limit and no cap:

```!
"${CLAUDE_PLUGIN_ROOT}"/bin/tempo slash tidy --cwd "${CLAUDE_PROJECT_DIR}" <<'TEMPO_END_OF_TYPED_TEXT_9C4F2A7E'
$ARGUMENTS
TEMPO_END_OF_TYPED_TEXT_9C4F2A7E
```

If the output says nothing was recorded, tell the user why in one line and do nothing else.
If it says there are no stale questions, tell the user so in one line.

Otherwise follow the steps it ends with, for each question it lists. Use a subagent when
there are many. Here only `tempo withdraw`, `tempo reword` and `tempo checked` change a
question. Only the user answers or dismisses, so never run `tempo answer` or `tempo reply`,
nor `tempo dismiss`. When done, tell the user in a few lines what you withdrew, reworded and
kept, and why.
