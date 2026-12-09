"""Command line for Release 1a: rules, shortlist, squad, transfers, scoring and journal.

Run `uclfa --help` for the list of commands.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy.orm import Session

from uclfa import decisions, service
from uclfa.db import store
from uclfa.rules import (
    Chip,
    MatchEvents,
    Player,
    Position,
    Result,
    Role,
    Squad,
    SquadSlot,
    Transfer,
    load_rules,
    save_confirmation,
    score_player,
    validate_lineup,
    validate_squad,
    validate_transfers,
)
from uclfa.rules.model import CONFIRMABLE_VALUES
from uclfa.rules.validators import sale_value


def _print_result(result: Result, heading: str) -> None:
    print(f"{heading}: {result.status.upper()}")
    for v in result.violations:
        print(f"  RULE BROKEN [{v.rule_id}] {v.message}")
    for b in result.blocks:
        print(f"  BLOCKED [{b.rule_id}] {b.message}")
    for n in result.notes:
        print(f"  note: {n}")


def _session() -> Session:
    path = store.db_path()
    if not path.exists():
        sys.exit(f"No database at {path}. Run `uclfa init-db` first.")
    return Session(store.make_engine(path))


def _money(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


# -- rules ---------------------------------------------------------------------------


def cmd_rules_status(_args: argparse.Namespace) -> int:
    rules = load_rules()
    print(f"Rules for season {rules.season}, read from UEFA on {rules.read_on}")
    for rule_id, entry in rules.rule_register.items():
        status = rules.status(rule_id).value
        confirmed = rules.confirmations.get(rule_id)
        extra = (
            f" (you confirmed: {confirmed.value} on {confirmed.confirmed_on})" if confirmed else ""
        )
        print(f"  {status:<17} {rule_id}{extra}")
        if status != "confirmed":
            print(f"      {entry.summary}")
            if entry.blocks:
                print(f"      Blocks: {entry.blocks}")
    return 0


def cmd_rules_confirm(args: argparse.Namespace) -> int:
    try:
        save_confirmation(args.rule_id, args.value, args.note or "")
    except ValueError as exc:
        sys.exit(str(exc))
    print(f"Recorded: {args.rule_id} = {args.value}")
    return 0


# -- database, players, shortlist ----------------------------------------------------


def cmd_init_db(_args: argparse.Namespace) -> int:
    path = store.migrate()
    print(f"Database ready at {path}")
    return 0


def cmd_player_add(args: argparse.Namespace) -> int:
    with _session() as session:
        row = store.get_or_create_player(session, args.name, args.club, Position(args.position))
        if args.price is not None:
            store.record_fact(session, row, "price", value_num=args.price)
        if args.ownership is not None:
            store.record_fact(session, row, "ownership", value_num=args.ownership)
        store.add_to_shortlist(session, row, args.note)
        session.commit()
        print(f"Shortlisted {row.name} ({args.club}, {row.position}) id={row.id}")
    return 0


def cmd_shortlist(_args: argparse.Namespace) -> int:
    with _session() as session:
        rows = store.shortlist(session)
        if not rows:
            print("The shortlist is empty. Add players with `uclfa player add`.")
            return 0
        print(f"{'id':>4}  {'pos':<4}{'name':<26}{'club':<22}{'price':>6}{'own %':>7}")
        for row, price, owned in rows:
            print(
                f"{row.id:>4}  {row.position:<4}{row.name:<26}{row.club.name:<22}"
                f"{_money(price):>6}{_money(owned):>7}"
            )
    return 0


# -- squad ---------------------------------------------------------------------------


def _load_yaml(path: str) -> dict:
    file = Path(path)
    if not file.exists():
        sys.exit(f"File not found: {file}")
    data = yaml.safe_load(file.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        sys.exit(f"{file} must contain a YAML mapping.")
    return data


def cmd_squad_import(args: argparse.Namespace) -> int:
    data = _load_yaml(args.file)
    rules = load_rules()
    try:
        matchday = int(data["matchday"])
        bank = float(data["bank"])
        entries = data["players"]
    except (KeyError, TypeError, ValueError) as exc:
        sys.exit(f"Squad file needs matchday, bank and players: {exc}")
    free_raw = data.get("free_transfers")
    free_known = free_raw is not None
    free = None if free_raw in (None, "unlimited") else int(free_raw)
    try:
        chips_used = frozenset(Chip(c) for c in data.get("chips_used") or [])
    except ValueError as exc:
        sys.exit(f"Unknown chip in chips_used: {exc}")

    with _session() as session:
        slots = []
        for e in entries:
            try:
                row = store.get_or_create_player(
                    session, e["name"], e["club"], Position(e["position"])
                )
            except (KeyError, ValueError) as exc:
                sys.exit(f"Problem with player entry {e!r}: {exc}")
            price = e.get("price")
            if price is not None:
                store.record_fact(session, row, "price", value_num=float(price), matchday=matchday)
            if e.get("sale_value") is not None:
                store.record_fact(
                    session, row, "sale_value", value_num=float(e["sale_value"]), matchday=matchday
                )
            store.add_to_shortlist(session, row)
            slots.append(
                SquadSlot(
                    player=store.to_domain_player(row, float(price) if price is not None else None),
                    role=Role(e.get("role", "starter")),
                    bench_order=e.get("bench_order"),
                    is_captain=bool(e.get("captain", False)),
                    purchase_price=e.get("purchase_price"),
                    sale_value=e.get("sale_value"),
                )
            )
        squad = Squad(tuple(slots))
        # A squad copied from the game may legitimately sit over a club limit after a
        # real-world move, so the limit is reported here and enforced on the next transfer.
        result = validate_squad(squad, matchday, rules, enforce_club_limit=False).merged(
            validate_lineup(squad, rules)
        )
        _print_result(result, f"Squad for matchday {matchday}")
        if result.violations:
            session.rollback()
            print("Nothing was saved.")
            return 1
        if not free_known:
            session.rollback()
            print(
                "Nothing was saved: free_transfers is missing. Enter the number the game "
                'shows, or "unlimited".'
            )
            return 1
        snap = store.save_squad_snapshot(
            session,
            matchday=matchday,
            label=str(data.get("label", "pre_deadline")),
            bank=bank,
            free_transfers=free,
            chips_used=chips_used,
            squad=squad,
            note=data.get("note"),
            overall_rank=data.get("overall_rank"),
            overall_points=data.get("overall_points"),
            mini_league_rank=data.get("mini_league_rank"),
        )
        session.commit()
        print(f"Saved squad snapshot {snap.id}.")
    return 0


def _show_squad(state: store.TeamState) -> None:
    rules = load_rules()
    free = "unlimited" if state.free_transfers is None else state.free_transfers
    chips = ", ".join(sorted(c.value for c in state.chips_used)) or "none"
    print(
        f"Matchday {state.matchday} ({state.label})  bank {state.bank:.1f}m  "
        f"free transfers {free}  chips used: {chips}"
    )
    positions = list(Position)
    starters = sorted(state.squad.starters, key=lambda s: positions.index(s.player.position))
    for title, group in (("Starting eleven", starters), ("Bench", state.squad.bench)):
        print(title)
        for slot in group:
            mark = " (C)" if slot.is_captain else ""
            order = f"{slot.bench_order}. " if slot.bench_order else "   "
            print(
                f"  {order}{slot.player.position.value:<4}{slot.player.name + mark:<28}"
                f"{slot.player.club:<22}price {_money(slot.player.price):>5}  "
                f"sale {_money(sale_value(slot, rules)):>5}"
            )
    if rules.confirmed_value("selling_value") is None:
        print("Sale values show '-' until entered: the selling-value rule is unverified.")


def cmd_squad_show(args: argparse.Namespace) -> int:
    with _session() as session:
        state = store.latest_team_state(session, args.matchday)
        if state is None:
            print("No squad saved yet. Use `uclfa squad import FILE`.")
            return 1
        _show_squad(state)
    return 0


def cmd_squad_validate(args: argparse.Namespace) -> int:
    rules = load_rules()
    with _session() as session:
        state = store.latest_team_state(session, args.matchday)
        if state is None:
            print("No squad saved yet.")
            return 1
        result = validate_squad(
            state.squad, state.matchday, rules, enforce_club_limit=False
        ).merged(validate_lineup(state.squad, rules))
        _print_result(result, f"Squad for matchday {state.matchday}")
        return 0 if not result.violations else 1


# -- transfers -----------------------------------------------------------------------


def cmd_transfers_check(args: argparse.Namespace) -> int:
    data = _load_yaml(args.file)
    rules = load_rules()
    with _session() as session:
        state = store.latest_team_state(session)
        if state is None:
            sys.exit("No squad saved yet. Import your squad first.")
        by_name = {s.player.name.casefold(): s.player for s in state.squad.slots}
        transfers = []
        for item in data.get("transfers") or []:
            out_player = by_name.get(str(item.get("out", "")).casefold())
            if out_player is None:
                sys.exit(f"{item.get('out')!r} is not in the saved squad.")
            inc = item.get("in") or {}
            try:
                incoming = Player(
                    id=f"new:{inc['name']}|{inc['club']}",
                    name=inc["name"],
                    club=inc["club"],
                    position=Position(inc["position"]),
                    price=float(inc["price"]) if inc.get("price") is not None else None,
                )
            except (KeyError, ValueError) as exc:
                sys.exit(f"Incoming player needs name, club, position and price: {exc}")
            transfers.append(Transfer(out_id=out_player.id, incoming=incoming))
        chip = Chip(data["chip"]) if data.get("chip") else None
        matchday = int(data.get("matchday", state.matchday))
        outcome = validate_transfers(
            state.squad,
            transfers,
            matchday=matchday,
            bank=state.bank,
            free_transfers=state.free_transfers,
            rules=rules,
            chip=chip,
            chips_used=state.chips_used,
        )
        _print_result(
            outcome.result, f"{outcome.transfers_made} transfer(s) for matchday {matchday}"
        )
        print(f"  points deducted: {outcome.points_cost}")
        print(f"  bank afterwards: {_money(outcome.bank_after)}")
        print(f"  free transfers next matchday: {outcome.free_transfers_next_matchday}")
        return 0 if outcome.result.ok else 1


# -- scoring -------------------------------------------------------------------------


def cmd_score(args: argparse.Namespace) -> int:
    rules = load_rules()
    try:
        events = MatchEvents(
            minutes_played=args.minutes,
            goals=args.goals,
            goals_outside_box=args.outside_box,
            assists=args.assists,
            balls_recovered=args.recoveries,
            saves=args.saves,
            penalties_saved=args.penalty_saves,
            goals_conceded_on_pitch=args.conceded,
            goals_conceded_after_red=args.conceded_after_red,
            player_of_the_match=args.potm,
            penalties_won=args.penalties_won,
            penalties_conceded=args.penalties_conceded,
            penalties_missed=args.penalties_missed,
            yellow_cards=args.yellow,
            red_card=args.red,
            own_goals=args.own_goals,
        )
    except ValueError as exc:
        sys.exit(str(exc))
    breakdown = score_player(Position(args.position), events, rules)
    for name, value in breakdown.components.items():
        print(f"  {name:<22}{value:>4}")
    print(f"  {'total':<22}{breakdown.total:>4}")
    return 0


# -- load from the repository ---------------------------------------------------------


def cmd_load(args: argparse.Namespace) -> int:
    """Rebuild the database from the files kept in the repository.

    Used at the start of a Claude session, where the database does not persist: squads
    are imported in file-name order, so the last file is the current state, and the
    journal file is loaded after them.
    """
    from uclfa.rules.model import REPO_ROOT

    root = Path(args.root) if args.root else REPO_ROOT
    path = store.db_path()
    if path.exists() and not args.keep:
        path.unlink()
    store.migrate(path)
    squad_files = sorted((root / "squads").glob("*.yaml"))
    if not squad_files:
        print(f"No squad files found in {root / 'squads'}.")
    for file in squad_files:
        print(f"-- {file.name}")
        code = cmd_squad_import(argparse.Namespace(file=str(file)))
        if code != 0:
            print(f"Stopped: {file.name} did not import.")
            return code
    journal_file = root / "journal" / "journal.yaml"
    count = 0
    if journal_file.exists():
        data = yaml.safe_load(journal_file.read_text(encoding="utf-8")) or {}
        with _session() as session:
            for item in data.get("entries") or []:
                try:
                    entry = store.add_journal(
                        session,
                        kind=item["kind"],
                        summary=item["summary"],
                        matchday=item.get("matchday"),
                        estimate=item.get("estimate"),
                        estimate_author=item.get("estimate_author"),
                        estimate_tag=item.get("estimate_tag", "analyst_estimate"),
                        decision=item.get("decision"),
                    )
                    entry.outcome = item.get("outcome")
                except KeyError as exc:
                    sys.exit(f"Journal entry needs kind and summary; missing {exc}: {item!r}")
                count += 1
            session.commit()
    print(f"Loaded {len(squad_files)} squad file(s); journal entries: {count}.")
    return 0


# -- ingestion -----------------------------------------------------------------------


def _print_outcomes(outcomes) -> int:
    for o in outcomes:
        print(f"{o.status.upper():<9}{o.title}")
        print(f"         {o.message}")
        if o.quota:
            print("         quota: " + ", ".join(f"{k}={v}" for k, v in o.quota.items()))
        if o.problems:
            print(f"         {len(o.problems)} record(s) could not be read; first: {o.problems[0]}")
    # A skipped source (no key) is not a failure; a failed or rejected one is.
    return 1 if any(o.status in ("failed", "rejected") for o in outcomes) else 0


def cmd_fetch(args: argparse.Namespace) -> int:
    from uclfa.ingest.run import fetch_all

    try:
        outcomes = fetch_all(args.source or None)
    except ValueError as exc:
        sys.exit(str(exc))
    return _print_outcomes(outcomes)


def cmd_probe(_args: argparse.Namespace) -> int:
    from uclfa.ingest.run import fetch_all, write_probe_report

    outcomes = fetch_all()
    report = write_probe_report(outcomes)
    _print_outcomes(outcomes)
    print(f"Report written to {report}")
    return 0


def cmd_fixtures(args: argparse.Namespace) -> int:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from uclfa.ingest.run import latest_snapshot

    snapshot = latest_snapshot("fixtures")
    if snapshot is None:
        print("No fixtures have been fetched yet. Fixtures are unavailable.")
        return 1
    athens = ZoneInfo("Europe/Athens")
    rows = [
        r for r in snapshot["records"] if args.matchday is None or r["matchday"] == args.matchday
    ]
    rows.sort(key=lambda r: r["kickoff_utc"])
    print(f"Source: {snapshot['title']}, fetched {snapshot['fetched_at'][:16]} UTC")
    for r in rows:
        kickoff = datetime.fromisoformat(r["kickoff_utc"]).astimezone(athens)
        score = (
            f"{r['home_goals']}-{r['away_goals']}" if r["home_goals"] is not None else r["status"]
        )
        print(
            f"  MD{r['matchday']}  {kickoff:%a %d %b %H:%M}  {r['home']} v {r['away']}  [{score}]"
        )
    if args.matchday is not None and rows:
        rules = load_rules()
        deadline = rules.matchday(args.matchday).deadline_utc
        first = datetime.fromisoformat(rows[0]["kickoff_utc"])
        if deadline is None:
            print(
                f"First kick-off {first.astimezone(athens):%d %b %H:%M} Athens; no deadline "
                "time is recorded in the rules file to compare with."
            )
        elif deadline == first:
            print("First kick-off matches the deadline recorded from the game.")
        else:
            print(
                f"WARNING: first kick-off {first.isoformat()} differs from the recorded "
                f"deadline {deadline.isoformat()}. Check the game."
            )
    return 0


def _saved_state() -> Any:
    engine = store.make_readonly_engine(store.db_path())
    with Session(engine) as session:
        state = store.latest_team_state(session)
    engine.dispose()
    return state


def _span(args: argparse.Namespace, rules: Any, state: Any) -> tuple[int, int]:
    first = args.first or (state.matchday + 1 if state else 1)
    last = args.last or service.horizon_end(first, rules)
    return first, last


def _cell(entry: dict[str, Any] | None) -> str:
    if entry is None:
        return "no match"
    head = f"{entry['opponent'][:12]} ({entry['venue']})"
    if entry["tag"] == "unavailable":
        return f"{head} ?"
    mark = "" if entry["source"] == "odds" else "~"
    return (
        f"{head} {entry['goals_for']:.1f}-{entry['goals_against']:.1f} "
        f"CS{entry['clean_sheet'] * 100:.0f}%{mark}"
    )


def cmd_team_outlook(args: argparse.Namespace) -> int:
    rules = load_rules()
    state = _saved_state() if store.db_path().exists() else None
    first, last = _span(args, rules, state)
    view = service.team_outlook_view(first, last)
    if args.json:
        print(json.dumps(view, indent=1, ensure_ascii=False))
        return 0
    clubs = view["clubs"]
    if args.mine and state is not None:
        from uclfa.ingest.clubs import make_resolver
        from uclfa.ingest.run import DATA_DIR, latest_snapshot

        resolve, _ = make_resolver(latest_snapshot("fixtures", DATA_DIR), DATA_DIR)
        mine = {resolve(sl.player.club) for sl in state.squad.slots}
        clubs = {c: v for c, v in clubs.items() if c in mine}

    def strength(club: str) -> float:
        rows = [e for e in clubs[club].values() if e["tag"] != "unavailable"]
        return sum(e["goals_for"] - e["goals_against"] for e in rows)

    print(
        f"Fixture outlook, matchdays {first}-{last}. ANALYST ESTIMATE. "
        f"Each cell: opponent, expected goals for-against, clean-sheet chance."
    )
    print("~ = projected from team ratings (no odds yet); rougher than odds-based numbers.")
    print()
    for club in sorted(clubs, key=lambda c: -strength(c)):
        cells = [_cell(clubs[club].get(md)) for md in range(first, last + 1)]
        print(
            f"{club[:24]:24} "
            + " | ".join(f"MD{md} {c}" for md, c in zip(range(first, last + 1), cells, strict=True))
        )
    return 0


def cmd_player_outlook(args: argparse.Namespace) -> int:
    rules = load_rules()
    state = _saved_state() if store.db_path().exists() else None
    first, last = _span(args, rules, state)
    owned = {sl.player.name for sl in state.squad.slots} if state else set()
    names = list(args.names or [])
    if args.mine:
        names += sorted(owned - set(names))
    if not names:
        print("Name at least one player, or use --mine.")
        return 1
    table = service.horizon_table(service.horizon_views(first, last, rules, squad_names=owned))
    unknown = [n for n in names if n not in table]
    if unknown:
        print(f"Not in the player pool: {', '.join(unknown)}")
        return 1
    mds = list(range(first, last + 1))
    print(f"Expected points, matchdays {first}-{last}. ANALYST ESTIMATE, not official data.")
    print("~ = match projected from team ratings (no odds yet).")
    print()
    print(
        f"{'Player':22} {'Pos':3} "
        + " ".join(f"{'MD' + str(md):>20}" for md in mds)
        + f" {'Total':>6}"
    )
    rows = []
    for name in names:
        cells, total = [], 0.0
        for md in mds:
            r = table[name].get(md)
            if r is None or r["expected_points"] is None:
                reason = (r or {}).get("reason", "no data")
                cells.append(f"{'n/a':>20}")
                if args.verbose:
                    print(f"  {name} MD{md}: {reason}")
                continue
            mark = "~" if r.get("match_source") == "projection" else " "
            opp = r.get("opponent", "")[:12]
            cells.append(f"{opp:>12} {r['expected_points']:5.1f}{mark}")
            total += r["expected_points"]
        first_row = next(iter(table[name].values()))
        rows.append(
            (
                total,
                f"{name[:22]:22} {first_row['position']:3} " + " ".join(cells) + f" {total:6.1f}",
            )
        )
    for _, line in sorted(rows, key=lambda x: -x[0]):
        print(line)
    return 0


def cmd_evaluate(args: argparse.Namespace) -> int:
    rules = load_rules()
    state = _saved_state()
    if state is None:
        print("No saved squad. Run `uclfa load` first.")
        return 1
    ev = service.evaluate_move_view(state, rules, args.out, args.incoming, args.matchday, args.last)
    if args.json:
        print(json.dumps(ev, indent=1, ensure_ascii=False))
        return 0 if ev["tag"] != "unavailable" else 1
    if ev["tag"] == "unavailable":
        print(ev["note"])
        return 1
    mds = ev["matchdays"]
    move = ", ".join(f"{m['out']} -> {m['in']}" for m in ev["move"])
    print(f"Evaluating {move} at matchday {mds[0]}, judged over matchdays {mds[0]}-{mds[-1]}.")
    print("ANALYST ESTIMATE: best lineup and captain each matchday, with and without the move.")
    print()
    bank = "?" if ev["bank_after"] is None else f"{ev['bank_after']:.1f}m"
    print(
        f"Rules check: {ev['rules_status'].upper()}. Free transfers at MD{mds[0]}: "
        f"{ev['free_transfers']}; hit: -{ev['hit_points']}; bank after: {bank}."
    )
    for message in ev["rules_messages"] + ev["warnings"]:
        print(f"  ! {message}")
    print()

    def md_label(md: int) -> str:
        return f"MD{md}" + ("" if ev["sources"][md] == "odds" else "~")

    print(f"{'':24} " + " ".join(f"{md_label(md):>7}" for md in mds) + f" {'Total':>7}")
    outs = {m["out"] for m in ev["move"]}
    for name, vals in ev["players"].items():
        cells = " ".join(f"{'n/a' if x is None else f'{x:.1f}':>7}" for x in vals)
        label = ("out: " if name in outs else "in: ") + name
        print(f"{label[:24]:24} {cells} {sum(x or 0 for x in vals):7.1f}")
    for label, vals in (("team, keep", ev["team_keep"]), ("team, with move", ev["team_with_move"])):
        print(f"{label:24} " + " ".join(f"{x:7.1f}" for x in vals) + f" {sum(vals):7.1f}")
    gains = ev["gain_by_matchday"]
    print(f"{'gain':24} " + " ".join(f"{g:+7.1f}" for g in gains) + f" {sum(gains):+7.1f}")
    print()
    print(
        f"Verdict: {ev['verdict']} ({ev['net_gain']:+.1f} after any hit; "
        f"within ±{ev['verdict_margin']:.0f} counts as too close to call)."
    )
    print("~ = projected matchday (no odds yet). Team points count only players who would start.")
    return 0


def cmd_lineup(args: argparse.Namespace) -> int:
    rules = load_rules()
    state = _saved_state()
    if state is None:
        print("No saved squad. Run `uclfa load` first.")
        return 1
    view = service.lineup_view(state, rules, args.matchday)
    if args.json:
        print(json.dumps(view, indent=1, ensure_ascii=False))
        return 0
    print(
        f"Matchday {view['matchday']} lineup. ANALYST ESTIMATE, {view['points']:.1f} points "
        "with the captain, before any between-days change."
    )
    for note in view["notes"]:
        print(f"  * {note}")

    def line(e: dict, mark: str = "") -> str:
        xp = "n/a" if e["expected_points"] is None else f"{e['expected_points']:.1f}"
        return (
            f"  {e['position']:3} {(e['name'] + mark)[:22]:22} {xp:>5}  "
            f"{(e['kickoff_athens'] or '')[:3]:3} {e['opponent'] or ''}"
        )

    print("Starters:")
    for e in view["starters"]:
        print(line(e, " (C)" if e["name"] == view["captain"] else ""))
    print("Bench:")
    for e in view["bench"]:
        print(line(e, " (later)" if e["name"] in view["later_bench"] else ""))
    return 0


def cmd_outlook(args: argparse.Namespace) -> int:
    if args.matchday is None:
        return cmd_team_outlook(args)
    view = service.match_outlook_view(args.matchday)
    if args.json:
        print(json.dumps(view, indent=1, ensure_ascii=False))
        return 0 if view.get("matches") else 1
    if not view.get("matches"):
        print(view.get("note", "Unavailable."))
        return 1
    print(
        f"Matchday {view['matchday']} outlook. ANALYST ESTIMATE from bookmaker odds, "
        "not official data."
    )
    print(
        f"Odds fetched {view['odds_fetched_at'][:16]} UTC ({view['odds_age_hours']} h ago); "
        f"{view['fitted']} fitted, {view['unavailable']} unavailable."
    )
    print()
    print(f"{'Kick-off (Athens)':17} {'Match':44} {'xG':>9} {'CS %':>9} {'Max err':>7}  Conf")
    for m in view["matches"]:
        name = f"{m['home']} v {m['away']}"[:44]
        if m["status"] != "fitted":
            print(f"{m['kickoff_athens']:17} {name:44} unavailable: {m['reason']}")
            continue
        xg = f"{m['expected_goals']['home']:.2f}-{m['expected_goals']['away']:.2f}"
        cs = f"{m['clean_sheet']['home'] * 100:.0f}/{m['clean_sheet']['away'] * 100:.0f}"
        print(
            f"{m['kickoff_athens']:17} {name:44} {xg:>9} {cs:>9} "
            f"{m['max_error_points']:>6.1f}p  {m['confidence']}"
        )
        for reason in m["reasons"]:
            print(f"{'':19}- {reason}")
    for stray in view["odds_not_matched_to_a_fixture"]:
        print(f"Odds not matched to a fixture: {stray}")
    print()
    print("xG = expected goals home-away. CS = clean-sheet chance home/away, team level only.")
    return 0


def cmd_points(args: argparse.Namespace) -> int:
    rules = load_rules()
    squad_names: set[str] | None = None
    if store.db_path().exists():
        engine = store.make_readonly_engine(store.db_path())
        with Session(engine) as session:
            state = store.latest_team_state(session)
            if state is not None:
                squad_names = {slot.player.name for slot in state.squad.slots}
        engine.dispose()
    view = service.player_points_view(args.matchday, rules, squad_names=squad_names)
    if args.json:
        print(json.dumps(view, indent=1, ensure_ascii=False))
        return 0 if view.get("players") else 1
    if not view.get("players"):
        print(view.get("note", "Unavailable."))
        return 1
    rows = [
        r
        for r in view["players"]
        if (args.position is None or r["position"] == args.position)
        and (not args.mine or r["in_squad"])
    ]
    print(
        f"Matchday {view['matchday']} expected points. ANALYST ESTIMATE, not official data. "
        f"Pool as of {view['pool_as_of']}; odds {view['odds_age_hours']} h old."
    )
    print(f"{'':2}{'Player':22} {'Pos':3} {'Price':>6} {'Opponent':30} {'xPts':>5} {'Starts':>6}")
    for r in rows:
        price = r["price"]["value"]
        price_text = (
            "?" if price is None else f"{price:.1f}{'*' if r['price']['tag'] != 'entered' else ''}"
        )
        mark = "> " if r["in_squad"] else "  "
        if r["expected_points"] is None:
            print(
                f"{mark}{r['name'][:22]:22} {r['position']:3} {price_text:>6} "
                f"unavailable: {r['reason']}"
            )
            continue
        print(
            f"{mark}{r['name'][:22]:22} {r['position']:3} {price_text:>6} "
            f"{r.get('opponent', '')[:30]:30} {r['expected_points']:>5.2f} {r['if_starts']:>6.2f}"
        )
    print()
    print("> in your squad. * price from a third-party site. Starts = points if he starts.")
    return 0


def cmd_pool_build(args: argparse.Namespace) -> int:
    from uclfa.ingest.run import DATA_DIR
    from uclfa.model.player import PlayerInputs
    from uclfa.model.pool import build_pool, load_baseline

    folder = DATA_DIR / "players"
    league = [p for p in folder.glob("ffscout-*.txt") if not p.name.startswith("ffscout-ucl-")]
    stats = Path(args.stats) if args.stats else max(league, default=None)
    if stats is None or not stats.exists():
        print("No stats file found in data/players.")
        return 1
    news_files = sorted(folder.glob("news-*.yaml"))
    news = yaml.safe_load(news_files[-1].read_text(encoding="utf-8")) if news_files else None
    ucl = None
    ucl_files = sorted(folder.glob("ffscout-ucl-*.txt"))
    if ucl_files:
        from uclfa.ingest.clubs import make_resolver
        from uclfa.ingest.run import latest_snapshot
        from uclfa.model.calibration import load_calibration_settings, parse_ucl_stats

        fixtures = latest_snapshot("fixtures", DATA_DIR)
        resolve, _ = make_resolver(fixtures, DATA_DIR)
        cutoff = ucl_files[-1].stem.split("-", 2)[2]  # date the file was saved
        played: dict[str, list[int]] = {}
        for f in fixtures["records"]:
            if f.get("status") != "FINISHED" or f["kickoff_utc"][:10] > cutoff:
                continue
            for side, goals in ((f["home"], f["home_goals"]), (f["away"], f["away_goals"])):
                played.setdefault(side, [0, 0])
                played[side][0] += 1
                played[side][1] += goals
        rows = parse_ucl_stats(ucl_files[-1])
        teams = {}
        for _, club in rows:
            canonical = resolve(club)
            if canonical in played:
                teams[club] = tuple(played[canonical])
        ucl = {
            "rows": rows,
            "teams": teams,
            "scoring": load_rules().scoring,
            "settings": load_calibration_settings(),
            "source": f"data/players/{ucl_files[-1].name}",
            "date": cutoff,
        }
    pool = build_pool(stats, folder / "overrides.yaml", load_baseline(), news, ucl=ucl)
    for player in pool["players"]:
        PlayerInputs.model_validate(player)  # refuse to write a pool the model cannot read
    header = (
        "# GENERATED by `uclfa pool build`. Edit data/players/overrides.yaml, not this file.\n"
        "# Prices: entered = Patrick read it in the game; third_party = public site, dated.\n"
        "# Model inputs are Claude's baseline estimates (model/settings.yaml, pool_baseline).\n"
    )
    text = yaml.safe_dump(pool, sort_keys=False, allow_unicode=True, width=100)
    (folder / "pool.yaml").write_text(header + text, encoding="utf-8")
    entered = sum(p.get("price_tag") == "entered" for p in pool["players"])
    print(f"Wrote {len(pool['players'])} players from {stats.name}; {entered} with entered prices.")
    if news_files:
        print(f"Team news applied from {news_files[-1].name}.")
    if ucl is not None:
        blended = sum(1 for p in pool["players"] if p.get("baseline"))
        print(f"UCL record blended in for {blended} players from {ucl_files[-1].name}.")
    return 0


def cmd_optimize(args: argparse.Namespace) -> int:
    import dataclasses

    from uclfa.ingest.clubs import make_resolver
    from uclfa.ingest.run import DATA_DIR, latest_snapshot
    from uclfa.optimize import candidates_from_view, load_optimizer_settings, optimise

    rules = load_rules()
    engine = store.make_readonly_engine(store.db_path())
    with Session(engine) as session:
        state = store.latest_team_state(session)
    engine.dispose()
    if state is None:
        print("No saved squad. Run `uclfa load` first.")
        return 1
    resolve, _ = make_resolver(latest_snapshot("fixtures", DATA_DIR), DATA_DIR)
    # One spelling per club, so the club limit compares like with like.
    slots = tuple(
        dataclasses.replace(
            sl,
            player=dataclasses.replace(sl.player, club=resolve(sl.player.club) or sl.player.club),
        )
        for sl in state.squad.slots
    )
    state = dataclasses.replace(state, squad=Squad(slots))
    names = {sl.player.name for sl in slots}
    if args.last:
        return _optimize_stretch(args, rules, state, names, resolve)
    view = service.player_points_view(args.matchday, rules, squad_names=names)
    if not view.get("players"):
        print(view.get("note", "Unavailable."))
        return 1
    result = optimise(
        candidates_from_view(view, state, resolve),
        state,
        args.matchday,
        rules,
        load_optimizer_settings(),
        frozenset(args.sell or []),
    )
    if args.json:
        print(json.dumps(result, indent=1, ensure_ascii=False, default=lambda o: o.__dict__))
        return 0
    print(
        f"Matchday {args.matchday} plans. ANALYST ESTIMATE, not official data. "
        f"Budget {result['budget']:.1f}m (bank {state.bank:.1f}m + squad sale value); "
        f"free transfers {state.free_transfers}; Wildcard {result['wildcard_status']}."
    )
    if result["force_out"]:
        print(f"Every plan sells: {', '.join(result['force_out'])}.")
    print()
    print(f"{'Plan':16} {'Rules':8} {'xPts':>6} {'Hit':>4} {'Net':>6}  Changes")
    for plan in result["plans"]:
        moves = ", ".join(
            f"{o} -> {i}" for o, i in zip(plan.transfers_out, plan.transfers_in, strict=True)
        )
        mark = "*" if plan.label == result["recommended"] else " "
        print(
            f"{mark}{plan.label:15} {plan.status:8} {plan.expected_points:>6.1f} "
            f"{-plan.hit_points:>4} {plan.net_points:>6.1f}  {moves or 'none'}"
        )
        for message in plan.messages:
            print(f"{'':18}! {message}")
    best = next(p for p in result["plans"] if p.label == result["recommended"])
    print()
    print(f"Recommended: {best.label}. Captain {best.captain}. Bank after {best.bank_after:.1f}m.")
    print(f"  Starting XI: {', '.join(best.starters)}")
    print(f"  Bench (GK, then 1-2-3): {', '.join(best.bench)}")
    if best.unknown_starters:
        print(f"  ! No estimate for: {', '.join(best.unknown_starters)}")
    print("* recommended. Net = expected points minus transfer hits. One matchday only.")
    return 0


def _optimize_stretch(
    args: argparse.Namespace, rules: Any, state: Any, names: set[str], resolve: Any
) -> int:
    from uclfa.horizon import free_transfers_at
    from uclfa.optimize import Candidate, load_optimizer_settings, optimise_horizon

    first, last = args.matchday, args.last
    views = service.horizon_views(first, last, rules, squad_names=names)
    table = service.horizon_table(views)
    owned = {sl.player.name: sl for sl in state.squad.slots}
    missing = sorted(set(owned) - set(table))
    if missing:
        print(f"Squad players not in the pool: {', '.join(missing)}")
        return 1
    cands = []
    for name, rows in table.items():
        row = next(iter(rows.values()))
        price = owned[name].player.price if name in owned else row["price"]["value"]
        if price is None:
            continue
        cands.append(
            Candidate(
                name=name,
                club=resolve(row["club"]) or row["club"],
                position=Position(row["position"]),
                price=float(price),
                xp=0.0,
                owned=name in owned,
                known=True,
                price_tag=row["price"]["tag"],
            )
        )
    xp_by_md = {
        md: {n: rs[md]["expected_points"] for n, rs in table.items() if md in rs}
        for md in range(first, last + 1)
    }
    free = free_transfers_at(state, first, rules)
    result = optimise_horizon(
        cands,
        xp_by_md,
        state,
        rules,
        load_optimizer_settings(),
        None if free in (None, "unlimited") else int(free),
        frozenset(args.sell or []),
    )
    if args.json:
        print(json.dumps(result, indent=1, ensure_ascii=False))
        return 0
    print(
        f"Transfers at matchday {first}, judged over matchdays {first}-{last}. "
        "ANALYST ESTIMATE, suggestions only."
    )
    print(f"Free transfers at MD{first}: {free}. Later matchdays' transfers are not planned here.")
    print()
    header = " ".join(f"{'MD' + str(md):>6}" for md in result["matchdays"])
    print(f"{'Plan':15} {'Rules':8} {header} {'Hit':>4} {'Net':>6}  Changes")
    for plan in result["plans"]:
        mark = "*" if plan["label"] == result["best"] else " "
        cells = " ".join(f"{x:6.1f}" for x in plan["points_by_matchday"])
        moves = ", ".join(
            f"{o} -> {i}" for o, i in zip(plan["transfers_out"], plan["transfers_in"], strict=True)
        )
        print(
            f"{mark}{plan['label']:14} {plan['status']:8} {cells} {-plan['hit_points']:>4} "
            f"{plan['net_points']:6.1f}  {moves or 'none'}"
        )
        for message in plan["messages"]:
            print(f"{'':17}! {message}")
    print()
    print("* best net total. Prices of players not owned are third-party unless entered.")
    print("Check any single move with `uclfa evaluate`.")
    return 0


def cmd_predictions_save(args: argparse.Namespace) -> int:
    from uclfa.ingest.run import DATA_DIR

    rules = load_rules()
    state = _saved_state() if store.db_path().exists() else None
    names = {sl.player.name for sl in state.squad.slots} if state else None
    frozen = service.freeze_predictions(args.matchday, args.as_of, rules, squad_names=names)
    estimated = sum(p["expected_points"] is not None for p in frozen["players"])
    if not estimated:
        print("No estimates for that matchday and date; nothing saved.")
        return 1
    folder = DATA_DIR / "predictions"
    folder.mkdir(exist_ok=True)
    path = folder / f"md{args.matchday:02d}.json"
    if path.exists() and not args.replace:
        print(f"{path.name} already exists; predictions are frozen. Use --replace to overwrite.")
        return 1
    path.write_text(json.dumps(frozen, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(
        f"Froze {estimated} players' estimates for matchday {args.matchday} "
        f"(odds as of {args.as_of}) in data/predictions/{path.name}."
    )
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    view = service.review_view(args.matchday)
    if args.json:
        print(json.dumps(view, indent=1, ensure_ascii=False))
        return 0 if view["tag"] != "unavailable" else 1
    if view["tag"] == "unavailable":
        print(view["note"])
        return 1
    print(
        f"Matchday {args.matchday}: Claude's estimates (frozen {view['predictions_as_of']}) "
        f"against actual points ({' -> '.join(view['actual_from'])})."
    )
    print()

    def line(label: str, s: dict) -> str:
        if not s.get("players"):
            return f"{label:10} no players"
        corr = "n/a" if s["correlation"] is None else f"{s['correlation']:.2f}"
        return (
            f"{label:10} {s['players']:>4} {s['predicted_mean']:>7.2f} {s['actual_mean']:>7.2f} "
            f"{s['bias']:>+6.2f} {s['mean_abs_error']:>7.2f} "
            f"{s['mean_abs_error_flat_guess']:>8.2f} {corr:>6}"
        )

    print(
        f"{'':10} {'n':>4} {'pred':>7} {'actual':>7} {'bias':>6} {'error':>7} "
        f"{'flat err':>8} {'corr':>6}"
    )
    print(line("all", view["overall"]))
    for pos, s in view["by_position"].items():
        print(line(pos, s))
    print(line("your squad", view["squad"]))
    print()
    print("bias > 0: the model was too low. error: average miss per player. flat err: the miss")
    print("if every player were given the actual average; the model should beat it.")
    print()
    print("Your squad:")
    for r in sorted((r for r in view["rows"] if r["in_squad"]), key=lambda r: -r["actual"]):
        print(
            f"  {r['name'][:22]:22} {r['position']:3} predicted {r['predicted']:5.1f}  "
            f"actual {r['actual']:>3}  ({r['error']:+.1f})"
        )
    print()
    print("Biggest misses in the pool:")
    for r in view["rows"][: args.top]:
        print(
            f"  {r['name'][:22]:22} {r['position']:3} predicted {r['predicted']:5.1f}  "
            f"actual {r['actual']:>3}  ({r['error']:+.1f})"
        )
    return 0


def cmd_clubs(_args: argparse.Namespace) -> int:
    from uclfa.ingest.clubs import match_report

    report = match_report()
    if "error" in report:
        print(report["error"])
        return 1
    print(f"Clubs in the fixtures: {report['reference_clubs']}")
    if "odds" in report:
        print(f"Odds names matched: {report['odds']['matched']}")
        for name in report["odds"]["unmatched_names"]:
            print(f"  unmatched odds name: {name}")
    return 0


# -- decisions -----------------------------------------------------------------------


def _parse_risks(items: list[str] | None) -> list[decisions.AutoSubRisk]:
    """Each item: "Player|probability of not playing|replacement expected points"."""
    risks = []
    for item in items or []:
        try:
            player, probability, replacement = (part.strip() for part in item.split("|"))
            risks.append(decisions.AutoSubRisk(player, float(probability), float(replacement)))
        except ValueError as exc:
            sys.exit(f'--risk must look like "Player|0.15|3.0": {exc}')
    return risks


def _print_decision(decision, author: str) -> None:
    print(decision.summary())
    print(f"  label: {decision.tag} (estimates by {author})")
    print(f"  automatic-substitution cost: {decision.automatic_substitution_cost:.2f}")
    print("  assumptions:")
    for line in decision.assumptions:
        print(f"    - {line}")


def _log_decision(args: argparse.Namespace, kind: str, decision) -> None:
    if not args.log:
        return
    with _session() as session:
        entry = store.add_journal(
            session,
            kind=kind,
            summary=decision.summary(),
            matchday=args.matchday,
            estimate=str(args.candidate if kind == "captain" else args.swap),
            estimate_author=args.author,
            decision=None,
        )
        session.commit()
        print(f"  journal entry {entry.id} saved.")


def cmd_decide_captain(args: argparse.Namespace) -> int:
    candidates = []
    for item in args.candidate:
        try:
            name, expected = item.rsplit("=", 1)
            candidates.append(decisions.CaptainCandidate(name.strip(), float(expected)))
        except ValueError as exc:
            sys.exit(f'--candidate must look like "Name=6.4": {exc}')
    decision = decisions.captain_switch_value(
        args.points,
        candidates,
        load_rules(),
        auto_sub_risks=_parse_risks(args.risk),
        automatic_substitutions_already_disabled=args.autosubs_off,
        estimate_author=args.author,
    )
    for name, gain in sorted(decision.gains.items(), key=lambda kv: kv[1], reverse=True):
        print(f"  switch to {name:<26} gain {gain:+.2f}")
    _print_decision(decision, args.author)
    _log_decision(args, "captain", decision)
    return 0


def cmd_decide_sub(args: argparse.Namespace) -> int:
    swaps = []
    for item in args.swap:
        parts = [part.strip() for part in item.split("|")]
        try:
            if len(parts) not in (4, 5):
                raise ValueError("expected 4 or 5 fields")
            out_name, out_points, in_name, in_expected = parts[:4]
            still_to_play = len(parts) == 5 and parts[4] == "to-play"
            if len(parts) == 5 and not still_to_play:
                raise ValueError('the fifth field can only be "to-play"')
            swaps.append(
                decisions.Swap(
                    out_name=out_name,
                    in_name=in_name,
                    in_expected_points=float(in_expected),
                    out_realised_points=None if still_to_play else float(out_points),
                    out_expected_points=float(out_points) if still_to_play else None,
                )
            )
        except ValueError as exc:
            sys.exit(
                '--swap must look like "Out|7|In|6.4" (out has played, 7 points) or '
                f'"Out|4.5|In|6.4|to-play": {exc}'
            )
    decision = decisions.substitution_value(
        swaps,
        load_rules(),
        auto_sub_risks=_parse_risks(args.risk),
        automatic_substitutions_already_disabled=args.autosubs_off,
        estimate_author=args.author,
    )
    for value in decision.swaps:
        print(
            f"  {value.out_name} -> {value.in_name}: gives up {value.points_given_up:.2f} "
            f"({value.points_given_up_tag}), expects {value.in_expected_points:.2f}, "
            f"gain {value.gain:+.2f}"
        )
    _print_decision(decision, args.author)
    _log_decision(args, "substitution", decision)
    return 0


def cmd_mcp(_args: argparse.Namespace) -> int:
    from uclfa.mcp_server import main as run_server

    run_server()
    return 0


# -- journal -------------------------------------------------------------------------


def cmd_journal_add(args: argparse.Namespace) -> int:
    with _session() as session:
        entry = store.add_journal(
            session,
            kind=args.kind,
            summary=args.summary,
            matchday=args.matchday,
            estimate=args.estimate,
            estimate_author=args.author,
            decision=args.decision,
        )
        session.commit()
        print(f"Journal entry {entry.id} saved.")
    return 0


def cmd_journal_list(_args: argparse.Namespace) -> int:
    from sqlalchemy import select

    from uclfa.db.models import JournalEntry

    with _session() as session:
        entries = session.scalars(select(JournalEntry).order_by(JournalEntry.id)).all()
        if not entries:
            print("The journal is empty.")
        for e in entries:
            md = f"MD{e.matchday}" if e.matchday else "-"
            print(f"{e.id:>3} {e.created_at:%Y-%m-%d} {md:<5}{e.kind:<14}{e.summary}")
            if e.estimate:
                print(
                    f"      estimate ({e.estimate_tag}, "
                    f"by {e.estimate_author or 'unknown'}): {e.estimate}"
                )
            if e.decision:
                print(f"      decision: {e.decision}")
            if e.outcome:
                print(f"      outcome: {e.outcome}")
    return 0


# -- parser --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="uclfa", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="create or upgrade the database").set_defaults(func=cmd_init_db)

    rules = sub.add_parser("rules", help="show rule status or confirm an open rule")
    rules_sub = rules.add_subparsers(dest="rules_command", required=True)
    rules_sub.add_parser("status", help="list every rule and its verification status").set_defaults(
        func=cmd_rules_status
    )
    confirm = rules_sub.add_parser("confirm", help="record a rule you checked in the game")
    confirm.add_argument("rule_id", choices=sorted(CONFIRMABLE_VALUES))
    confirm.add_argument("--value", required=True)
    confirm.add_argument("--note")
    confirm.set_defaults(func=cmd_rules_confirm)

    player = sub.add_parser("player", help="add a player to the shortlist")
    player_sub = player.add_subparsers(dest="player_command", required=True)
    add = player_sub.add_parser("add", help="add or update a shortlisted player")
    add.add_argument("--name", required=True)
    add.add_argument("--club", required=True)
    add.add_argument("--position", required=True, choices=[p.value for p in Position])
    add.add_argument("--price", type=float)
    add.add_argument("--ownership", type=float)
    add.add_argument("--note")
    add.set_defaults(func=cmd_player_add)

    sub.add_parser("shortlist", help="list shortlisted players").set_defaults(func=cmd_shortlist)

    squad = sub.add_parser("squad", help="import, show or validate your squad")
    squad_sub = squad.add_subparsers(dest="squad_command", required=True)
    imp = squad_sub.add_parser("import", help="validate and save a squad from a YAML file")
    imp.add_argument("file")
    imp.set_defaults(func=cmd_squad_import)
    for name, func in (("show", cmd_squad_show), ("validate", cmd_squad_validate)):
        p = squad_sub.add_parser(name)
        p.add_argument("--matchday", type=int)
        p.set_defaults(func=func)

    transfers = sub.add_parser("transfers", help="check transfers against the rules")
    transfers_sub = transfers.add_subparsers(dest="transfers_command", required=True)
    check = transfers_sub.add_parser("check", help="validate transfers listed in a YAML file")
    check.add_argument("file")
    check.set_defaults(func=cmd_transfers_check)

    score = sub.add_parser("score", help="score one player's match with the official rules")
    score.add_argument("--position", required=True, choices=[p.value for p in Position])
    score.add_argument("--minutes", type=int, required=True)
    for flag in (
        "goals",
        "outside-box",
        "assists",
        "recoveries",
        "saves",
        "penalty-saves",
        "conceded",
        "conceded-after-red",
        "penalties-won",
        "penalties-conceded",
        "penalties-missed",
        "yellow",
        "own-goals",
    ):
        score.add_argument(f"--{flag}", type=int, default=0)
    score.add_argument("--potm", action="store_true")
    score.add_argument("--red", action="store_true")
    score.set_defaults(func=cmd_score)

    decide = sub.add_parser("decide", help="captain and substitution calculators")
    decide_sub = decide.add_subparsers(dest="decide_command", required=True)
    cap = decide_sub.add_parser("captain", help="value of moving the armband between playing days")
    cap.add_argument("--points", type=float, required=True, help="points your captain scored")
    cap.add_argument("--candidate", action="append", required=True, help='"Name=expected points"')
    cap.set_defaults(func=cmd_decide_captain)
    sw = decide_sub.add_parser("sub", help="value of manual substitutions between playing days")
    sw.add_argument("--swap", action="append", required=True, help='"Out|points|In|expected"')
    sw.set_defaults(func=cmd_decide_sub)
    for p in (cap, sw):
        p.add_argument("--author", required=True, help="who made the estimates")
        p.add_argument("--risk", action="append", help='"Player|P(not playing)|replacement points"')
        p.add_argument("--autosubs-off", action="store_true", help="already disabled this matchday")
        p.add_argument("--log", action="store_true", help="save the result to the journal")
        p.add_argument("--matchday", type=int)

    sub.add_parser("mcp", help="run the read-only tool server for Claude").set_defaults(
        func=cmd_mcp
    )

    fetch = sub.add_parser("fetch", help="fetch fixtures and odds into data/snapshots")
    fetch.add_argument("--source", action="append", choices=["fixtures", "odds"])
    fetch.set_defaults(func=cmd_fetch)
    sub.add_parser(
        "probe", help="test each source once and write data/probe/report.md"
    ).set_defaults(func=cmd_probe)
    fx = sub.add_parser("fixtures", help="list fetched fixtures in Athens time")
    fx.add_argument("--matchday", type=int)
    fx.set_defaults(func=cmd_fixtures)
    outlook = sub.add_parser("outlook", help="team goal expectations for a matchday (estimate)")
    outlook.add_argument("--matchday", type=int, help="one matchday, match by match")
    outlook.add_argument("--from", dest="first", type=int, help="fixture run: first matchday")
    outlook.add_argument("--to", dest="last", type=int, help="fixture run: last matchday")
    outlook.add_argument("--mine", action="store_true", help="only clubs in the saved squad")
    outlook.add_argument("--json", action="store_true", help="print the full view as JSON")
    outlook.set_defaults(func=cmd_outlook)
    pout = sub.add_parser("player-outlook", help="players' expected points over matchdays")
    pout.add_argument("names", nargs="*")
    pout.add_argument("--mine", action="store_true", help="add every player in the squad")
    pout.add_argument("--from", dest="first", type=int)
    pout.add_argument("--to", dest="last", type=int)
    pout.add_argument("--verbose", action="store_true", help="say why a number is missing")
    pout.set_defaults(func=cmd_player_outlook)
    evaluate = sub.add_parser("evaluate", help="judge transfers over the coming matchdays")
    evaluate.add_argument("--out", action="append", required=True)
    evaluate.add_argument("--in", dest="incoming", action="append", required=True)
    evaluate.add_argument("--matchday", type=int, required=True, help="matchday of the move")
    evaluate.add_argument("--to", dest="last", type=int, help="last matchday to judge over")
    evaluate.add_argument("--json", action="store_true")
    evaluate.set_defaults(func=cmd_evaluate)
    lineup = sub.add_parser("lineup", help="suggested eleven, first-day players first")
    lineup.add_argument("--matchday", type=int, required=True)
    lineup.add_argument("--json", action="store_true")
    lineup.set_defaults(func=cmd_lineup)
    points = sub.add_parser("points", help="player expected points for a matchday (estimate)")
    points.add_argument("--matchday", type=int, required=True)
    points.add_argument("--position", choices=["GK", "DEF", "MID", "FWD"])
    points.add_argument("--mine", action="store_true", help="only players in the saved squad")
    points.add_argument("--json", action="store_true")
    points.set_defaults(func=cmd_points)
    pool = sub.add_parser("pool", help="player pool for the points model")
    pool_sub = pool.add_subparsers(dest="pool_command", required=True)
    pool_build = pool_sub.add_parser("build", help="rebuild pool.yaml from the saved stats file")
    pool_build.add_argument("--stats", help="stats file; default is the newest in data/players")
    pool_build.set_defaults(func=cmd_pool_build)
    optimize = sub.add_parser("optimize", help="best squad, transfers and captain (estimate)")
    optimize.add_argument("--matchday", type=int, required=True)
    optimize.add_argument("--json", action="store_true")
    optimize.add_argument("--to", dest="last", type=int, help="judge over matchdays up to this one")
    optimize.add_argument(
        "--sell", action="append", help="player every plan must sell (repeatable)"
    )
    optimize.set_defaults(func=cmd_optimize)
    preds = sub.add_parser("predictions", help="frozen estimates, for review after a matchday")
    preds_sub = preds.add_subparsers(dest="predictions_command", required=True)
    psave = preds_sub.add_parser("save", help="freeze each player's estimate for a matchday")
    psave.add_argument("--matchday", type=int, required=True)
    psave.add_argument("--as-of", required=True, help="use snapshots saved up to YYYY-MM-DD")
    psave.add_argument("--replace", action="store_true")
    psave.set_defaults(func=cmd_predictions_save)
    rev = sub.add_parser("review", help="estimates against actual points for a matchday")
    rev.add_argument("--matchday", type=int, required=True)
    rev.add_argument("--top", type=int, default=10, help="how many biggest misses to list")
    rev.add_argument("--json", action="store_true")
    rev.set_defaults(func=cmd_review)
    sub.add_parser("clubs", help="report club names that do not match across sources").set_defaults(
        func=cmd_clubs
    )

    load = sub.add_parser("load", help="rebuild the database from squads/ and journal/")
    load.add_argument("--root", help="repository folder; defaults to this one")
    load.add_argument("--keep", action="store_true", help="add to the existing database")
    load.set_defaults(func=cmd_load)

    journal = sub.add_parser("journal", help="record or list decisions")
    journal_sub = journal.add_subparsers(dest="journal_command", required=True)
    jadd = journal_sub.add_parser("add")
    jadd.add_argument("--kind", required=True)
    jadd.add_argument("--summary", required=True)
    jadd.add_argument("--matchday", type=int)
    jadd.add_argument("--estimate")
    jadd.add_argument("--author")
    jadd.add_argument("--decision")
    jadd.set_defaults(func=cmd_journal_add)
    journal_sub.add_parser("list").set_defaults(func=cmd_journal_list)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
