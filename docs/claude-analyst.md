# Using Claude as your Fantasy analyst

Chosen route (decision of 13 November 2026): a Claude chat with this repository attached.
Claude runs the rules engine and calculators itself. It works from the desktop app and
from your phone, needs no connector, and uses your subscription, not the API.

## Starting a session

Open a Claude chat that has `mohican4me-beep/patrick-fantasy` attached and say what you
need, for example "check this transfer" or "day one is finished, here are my points".
Claude's first step in a new session is:

```
git pull
pip install -e ".[dev]"
uclfa load
uclfa outlook --matchday N
```

`uclfa load` rebuilds the database from `squads/` and `journal/`, because a session's
database does not persist. `uclfa outlook` gives team goal expectations and clean-sheet
chances from the latest odds (see `docs/model.md`); Claude checks the age of the odds first.

## Where your data lives

| Data | File | How it changes |
|---|---|---|
| Squad states | `squads/mdNN-S-label.yaml`, one per state | You send a screenshot or the changes; Claude writes the next file and commits it |
| Decisions | `journal/journal.yaml` | Claude appends an entry and commits it |
| Rules you confirmed | `rules/confirmations.yaml` | `uclfa rules confirm ...`, then commit |

Squad files are imported in file-name order and the last one is the current state. Name
them by matchday and step: `md05-1-pre-deadline.yaml`, `md05-2-after-day-1.yaml`,
`md06-1-pre-deadline.yaml`.

The repository is private. Whatever Claude reads in a session is sent to Anthropic as
part of that conversation.

## What to send Claude

- **Before a deadline:** any transfers you are weighing, with the incoming player's club,
  position and current price from the game.
- **After a playing day:** each of your players' points so far, and which teams have
  played. A screenshot of the points screen is enough.
- **After the matchday:** total points, overall rank and mini-league rank, and the new
  squad screen if you made changes.

## What Claude will and will not do

- It validates every proposed transfer, substitution and captain change with the rules
  engine before presenting it.
- It labels every expected-points figure as its own estimate. The match model gives
  team-level estimates only; player points are Claude's judgement until Phase C.
- It records each decision, the estimate behind it and later the outcome.
- It never changes your UEFA team. You make every change in the UEFA app.
- It does not fetch anything from UEFA.

## Matchdays played over two days

The game's between-days rules decide how a lineup is suggested (`rules/2026-27.yaml`, and
your confirmations in `rules/confirmations.yaml`):

- Changes open when all of a day's matches are over and close at the next day's first
  kick-off. They are made from team news; later line-ups are not out in time.
- Only a bench player whose team is still to play can come on, and the player taken off
  scores 0. A goalkeeper replaces a goalkeeper, so with both keepers on the same day the
  outfield bench players are the only possible swaps.
- The armband can move to a later player (also one just brought on), never back.
- Confirmed changes cannot be reversed, and any manual change turns off automatic subs.

So before a deadline Claude suggests the eleven with `uclfa lineup --matchday N`: **every
first-day player starts where the formation allows**, the later-day players fill the rest
and the bench, and the captain is a first-day player. A first-day player on the bench is
lost for the matchday; a later-day bench player is an option after day one. Claude checks
its own advice against the confirmations file before stating a between-days rule.

## The other routes

The read-only tool server (`uclfa mcp`) is built and tested, and stays available. Setup
for the desktop app and Claude Code is in `docs/claude-setup.md`. On this PC the desktop
app reads its config from
`%LOCALAPPDATA%\Claude-Data\claude_pzs8sxrjxfjjc\claude_desktop_config.json`, not from
either location the public documentation gives. That connection was not completed.
