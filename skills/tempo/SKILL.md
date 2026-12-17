---
name: tempo
description: Records every question Claude needs the user to decide on in the Tempo database, with full context and lettered options, and picks up the user's answers and follow-ups from its local page. Use whenever you are about to ask the user to choose or decide something that blocks or shapes the work, when the user asks about an open question or a Q number (like "Q12" or "12b"), or when hook output says there is something new from the user in Tempo. That includes yes/no confirmations and requests for permission.
---

# Tempo

Questions for the user live in a SQLite database, not only in chat. The user reads and answers
them on a local page at http://127.0.0.1:2204/ (started by this plugin's SessionStart hook
when the user turned the page on; the hook also lists the project's open questions). Don't
repeat that list in your updates: the page, the TUI (terminal UI) and the sidebars already
show it. Instead, end an update with one short line naming only the questions added, answered
or dismissed since your last update, as in `Added [Q3](http://127.0.0.1:2204/#/shop/3); Q2
answered.` Never print the bare link: the user clicks the number. With the page off, write the
numbers only (`Added Q3; Q2 answered.`). Leave the line out when no question changed.
If a reply asks the user something (lettered options,
a yes-or-no question, "May I…?", "Should I…?") without running `tempo add` (or `tempo reword`
or `tempo context`) or linking the question in the body of the reply, the Stop hook sends you
back once to add it. A link on a list item that names a Q number doesn't
count: to point at a question already in Tempo, link its number in a sentence or a heading,
as in `**[Q5](http://127.0.0.1:2204/#/shop/5): Pick a colour?**`.

The page is off unless the user turns it on (`tempo config page on|off`, or in the page's
Settings). While it is off, sessions don't start it, and the SessionStart note says so. In that mode, never give page
links: point to the terminal instead. When you add a question, give its `tempo show N` and
tell the user they answer with `tempo answer N <letter>`. To point at a
question already in Tempo, name its number (Q5) in a sentence. `tempo serve --background`
starts the page on demand, if the user asks for it.
Each question has a running number per project (Q1, Q2…) that is never reused, so the user can
answer anywhere with a short code like "12b".

The `tempo` command is on your PATH (`oq`, its old name, still works as an alias). The project
defaults to the one the user chose for the session's git repo folder (the one the session
started in, even after a `cd`) in the page's Settings, else the folder name. Use the name `tempo add` prints, which may differ from the folder name
(for example "Oak Shop" for `oakshop`). Don't pass `--project` unless asked: the user can rename
projects at any time.

## Asking a question

Write it so someone with no context can answer it cold:

- `--title`: the question itself, one sentence.
- `--context`: what this is about, why it matters now, and what each option leads to. Explain
  every acronym and technical term. Short sentences. Lay it out so it scans: a blank line
  between short paragraphs, `- ` bullets for lists of facts, `**bold**` for the key point and
  backticks for file names and commands. The page renders these; never one long paragraph.
- `--option`: one per option, written out in full; they are lettered (a), (b)… in order.
- `--recommended`: the letter you recommend, if any. Say why in the context.
- `--goal`: always. The piece of work the answer moves forward, for example "Q5 settings",
  "Release 0.4" or "WebApp test feed". Name it the same way on every question for that
  work: the page groups open questions by goal, the group with the newest question first.
- `--start-here "unlocks …"`: only when this question's answer really unlocks or sets the
  pattern for other questions in the same goal, for example "unlocks Q5 and Q6: it decides
  the data format". It shows a Start here badge with the reason and puts the question first
  in its goal. One per goal: marking another moves the mark. Don't use it to say a question
  is important; most goals need no mark.

The page also shows two facts it works out itself: **quick** (a recommended option, at most
three options, never reworded) and how long the question has been open. There is no
priority any more.

```bash
tempo add --title "Where should the export button go?" \
  --context "The export feature is built and needs a place in the UI. ..." \
  --option "In the toolbar, next to Share" \
  --option "In the ⋯ menu" \
  --recommended a \
  --goal "Export"
```

The command prints the number and a link (with the page off, the commands to show and answer
it). In chat, give the question in full with its options, its number linked to the page as in
`**[Q5](http://127.0.0.1:2204/#/shop/5): Where should the export button go?**` (with the page
off, the plain number), so the user can answer in either place. `tempo add` refuses incomplete questions
and reused numbers: fix the question, don't work around the check.
Never name a Q number before `tempo add` has printed it, and don't guess the next one.

Every choice you leave to the user goes into Tempo, however small, including the ones that
sneak into a list of next steps ("say whether you want X", "tell me if Y"). A question that
lives only in chat is easy to miss and never reaches the page.

That includes yes/no confirmations and requests for permission ("May I delete the old
branch?"): add them with the options Yes and No.

To continue numbering from an older list, run `tempo set-next <number>` once before the first add.

## Getting answers back

Answers and follow-ups reach you three ways, wherever the user gave them (the page, the
terminal or `tempo tui`):

1. **On the user's next message**: the UserPromptSubmit hook adds them to your context.
2. **While the session is idle**: while the project has open questions, Tempo's hooks keep a
   wait running in the background, and it wakes you with what the user wrote as soon as they
   answer or follow up. You don't start it, and you don't need `tempo wait`.
3. **When a reply ends**: the Stop hook hands you anything new and sends you back once to
   deal with it. If a follow-up reached you more than five minutes ago and you haven't
   answered it in the question, it sends you back once to answer it.

An answer whose note asks something comes with a line saying so: reply in the question with
`tempo context` (a reword would reopen the answered question).

A question the user **dismissed** arrives the same way, with their note if any: it no longer
matters. Stop waiting on it, drop the work that hung on it if that is what the note says,
and don't ask it again unless the user brings it back.

Each item is delivered once. `tempo inbox` prints anything not yet delivered.

## Handling an answer

**Only the user answers.** Never answer, reopen or follow up on a question yourself, and never
send anything to the page's API (`/api/...`); the page can't tell who is answering, so this rule
is what keeps answers genuine. The same goes for `tempo answer`, `tempo reply`, `tempo dismiss` and `tempo tui`: they are the
user's commands for answering from the terminal, so never run them. `tempo config` is the
user's too: change a setting only when the user asks. The user also has six slash commands
in the session: `/tempo:list`, `/tempo:show 57`, `/tempo:answer 57a` (with an optional note),
`/tempo:dive 57` (ask for more), `/tempo:dismiss 57` (close it unanswered) and `/tempo:tidy`
(check the stale questions, below). They record the answer, follow-up or dismissal themselves
and tell you what to do; never run or imitate them. A message in chat counts as an answer only when it clearly names
that question or its option ("26a"); a general "yes" or "let's do it" answers the thing the
user was replying to, not an open question. When unsure, ask in chat and let the user answer
on the page. Subagents follow the same rule.

Act on it, and tell the user in chat what you did with it. On the page an answer always
picks an option (a note may come with it); a note on its own arrives as a follow-up. An
answer given in chat can still be free text: follow it, and ask again only if truly unclear.
If the answer asks for more instead of deciding ("give me more options"), reword the
question: that opens it again for a new answer.

## Handling a follow-up ("ask for more context")

The user wants to understand the question better before answering. Answer it in the
question itself: `tempo reword <number> --note "Why it changed" --context "…"` (plus
`--title`, `--option` and `--recommended` when those change; passing `--option` replaces all
options, and the recommendation follows its option's text to its new letter, or is dropped
if that text is gone, so pass `--recommended` only to change it). The context box at the top is what the user reads;
old versions stay in the thread. `tempo reword` also takes `--goal`, `--start-here` and
`--no-start-here`.

Use `tempo context <number> "…"` only for a small extra fact that doesn't change the
question: it shows at the bottom of the thread, below the options, where it is easy to miss.

When answering needs research (reading code, docs, past decisions), hand it to a subagent and
have it run `tempo reword` itself. Then tell the user in chat that the question
was updated, with its number linked to it (the plain number with the page off).

## Other commands

- `tempo list` (`--status answered|archived|all`, `--all-projects`) and `tempo show <number>`
  (also takes a short code such as `12b`).
- `tempo goal <number> "…"` sets or changes the goal without rewording the question, so it
  stays quick. Add `--start-here "unlocks …"` or `--no-start-here` to move the mark
  (`tempo goal <number> --no-start-here` alone keeps the goal); `tempo goal <number> ""`
  removes the goal. A new goal drops the mark.
- `tempo withdraw <number> --note "why"` closes one of your open questions that no longer
  matters: you found the answer, the plan changed, or another question settled it. It moves
  to Archived, marked withdrawn with your reason, and the user can reopen it. Withdraw only
  what is truly settled or obsolete, never a choice the user still has to make, and say in
  chat which questions you withdrew and why.
- Stale questions: open ones with no news (asked, reworded, or your context) and no check
  for 14 days or more. At most once a week the SessionStart note names up to five; the
  user's `/tempo:tidy` and `tempo stale` list them all. Check each against the repo (code,
  branches, pull requests): withdraw it if settled or obsolete, reword it if out of date,
  run `tempo checked <number>` if still valid (it isn't named again for 14 days), and leave
  it if unsure. Never dismiss one and never touch another project's. When the user asks to
  tidy their questions in words, run `tempo stale` and do the same.
- Answered questions move to Archived by themselves 7 days after their latest answer.
  `tempo archive` archives all of the project's answered questions at once.
