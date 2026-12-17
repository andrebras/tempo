---
name: dismiss
description: Dismisses a Tempo question that no longer matters, without answering it. Typed by the user as /tempo:dismiss 57, optionally followed by why.
argument-hint: "[number, such as 57, then an optional note saying why]"
disable-model-invocation: true
allowed-tools: Bash("${CLAUDE_PLUGIN_ROOT}"/bin/tempo slash dismiss *)
---

The user dismissed a Tempo question by typing /tempo:dismiss. Tempo has already recorded the
dismissal and handed it to you here, so no hook passes it on again (unless another
session asked the question):

```!
"${CLAUDE_PLUGIN_ROOT}"/bin/tempo slash dismiss --cwd "${CLAUDE_PROJECT_DIR}" <<'TEMPO_END_OF_TYPED_TEXT_9C4F2A7E'
$ARGUMENTS
TEMPO_END_OF_TYPED_TEXT_9C4F2A7E
```

If the output says nothing was recorded, tell the user why in one line and do nothing else.
If it says another session asked this question, Tempo passes the dismissal on to that session,
which acts on it: tell the user so in one line and do nothing else.

The question no longer matters: stop waiting on it, drop any work that only waited on it, and
don't ask it again. If the note says why or what to do instead, follow it. Tell the user in
chat, in one or two lines, what you did. The dismissal is recorded: don't record it again.
Only the user answers or dismisses, so never run `tempo answer` or `tempo reply`, nor
`tempo dismiss`.
