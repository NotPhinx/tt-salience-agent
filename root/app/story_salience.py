"""
Computes the average salience of the stories in the server's session files.

    python3 story_salience.py sessions/
    python3 story_salience.py sessions/ --manifest eval_gm.csv eval_player.csv
    python3 story_salience.py sessions/ --csv stories.csv
    python3 story_salience.py sessions/ --show <session ID>

How a story's salience is measured
----------------------------------
The same rule as the agent, applied by an outside observer to the whole story,
so that stories from any pair of agents are measured the same way:

  * Every entity starts at salience 0.
  * Each time an action is chosen, its score is the average salience of the
    entities in its signature, measured BEFORE the action itself is counted.
    This is how connected the action is to what came before it.
  * After scoring, every entity's salience is multiplied by DECAY, and the
    entities in the action just chosen are set to REFRESH.

An action is scored once, when it is first chosen. When one agent proposes an
action and the other answers it (SUCCEED or FAIL), the answer is not scored
again; it would always score 1.0, because the proposal just mentioned the same
entities. PASS turns have no action and are skipped.

A story's average salience is the mean score of its actions. The first action
of every story scores 0, since nothing has been mentioned yet.
"""
import argparse
import csv
import json
import os
import statistics
import sys
from collections import Counter, defaultdict

# These match the agent's constants.
DECAY = 0.5
REFRESH = 1.0

GAME_MASTER = 'GAME_MASTER'
PLAYER = 'PLAYER'
SUCCEED = 'SUCCEED'
FAIL = 'FAIL'
PROPOSE = 'PROPOSE'


def entity_ids(action):
    """IDs of the distinct entities in an action's signature."""
    arguments = (action.get('signature') or {}).get('arguments') or []
    return {
        argument['id'] for argument in arguments
        if isinstance(argument, dict)
        and argument.get('type') == 'Entity'
        and argument.get('id') is not None
    }


def scored_actions(session):
    """
    Walk a story in order and score each chosen action. Returns a list of
    dicts: {'role', 'type', 'name', 'score'}.
    """
    salience = {}
    scored = []
    # (action code, role that proposed it) while a proposal awaits an answer.
    proposal = None
    for event in session.get('events') or []:
        turn = event.get('turn')
        if not turn:
            continue  # the first event is the start of the story
        action = turn.get('action')
        if not isinstance(action, dict):
            proposal = None
            continue  # PASS
        code = action.get('code', action.get('id'))
        if (
            proposal is not None
            and turn.get('type') in (SUCCEED, FAIL)
            and proposal == (code, _other(turn.get('role')))
        ):
            # The answer to a proposal, not a new choice of action.
            proposal = None
            continue
        entities = entity_ids(action)
        score = (
            sum(salience.get(entity, 0.0) for entity in entities) / len(entities)
            if entities else 0.0
        )
        scored.append({
            'role': turn.get('role'),
            'type': turn.get('type'),
            'name': action.get('name'),
            'score': score,
        })
        for entity in salience:
            salience[entity] *= DECAY
        for entity in entities:
            salience[entity] = REFRESH
        proposal = (code, turn.get('role')) if turn.get('type') == PROPOSE else None
    return scored


def _other(role):
    return PLAYER if role == GAME_MASTER else GAME_MASTER


def _mean(values):
    values = list(values)
    return sum(values) / len(values) if values else None


# Each metric maps one story's scored actions to a number (or None).
METRICS = {
    'avg_salience': lambda actions: _mean(a['score'] for a in actions),
    'avg_salience_gm_choices': lambda actions: _mean(
        a['score'] for a in actions if a['role'] == GAME_MASTER),
    'avg_salience_player_choices': lambda actions: _mean(
        a['score'] for a in actions if a['role'] == PLAYER),
}


def outcome(session):
    """The ending's name, or why the session stopped without one."""
    result = session.get('result') or {}
    ending = result.get('ending')
    if ending:
        return ending.get('name', 'ending')
    message = result.get('message')
    return f'no ending: {message}' if message else 'no ending'


def read_story(path):
    with open(path, encoding='utf-8') as file:
        session = json.load(file)
    actions = scored_actions(session)
    story = {
        'session': os.path.splitext(os.path.basename(path))[0],
        'gm': (session.get('gm') or {}).get('name'),
        'player': (session.get('player') or {}).get('name'),
        'world': (session.get('world') or {}).get('name'),
        'outcome': outcome(session),
        'actions': len(actions),
    }
    for name, metric in METRICS.items():
        story[name] = metric(actions)
    return story


def show_story(path):
    """Print every scored action of one story, to check the scoring by hand."""
    with open(path, encoding='utf-8') as file:
        session = json.load(file)
    actions = scored_actions(session)
    gm = (session.get('gm') or {}).get('name')
    player = (session.get('player') or {}).get('name')
    print(f'game master: {gm}   player: {player}   outcome: {outcome(session)}')
    print('  score  chosen by    type     action')
    for action in actions:
        print(f"  {action['score']:.3f}  {action['role']:<12} {action['type']:<8} {action['name']}")
    for name, metric in METRICS.items():
        value = metric(actions)
        print(f"{name}: {'no data' if value is None else format(value, '.3f')}")


def manifest_ids(paths):
    """
    Map each session ID to the run it came from, named after its manifest
    file (eval_gm.csv -> eval_gm). The run keeps stories apart that have the
    same agents but different settings, such as filters on and off.
    """
    ids = {}
    for path in paths:
        run = os.path.splitext(os.path.basename(path))[0]
        with open(path, newline='') as file:
            for row in csv.DictReader(file):
                if row.get('session'):
                    ids[row['session']] = run
    return ids


def summarize(stories):
    groups = defaultdict(list)
    for story in stories:
        groups[(story['run'], story['gm'], story['player'], story['world'])].append(story)
    for (run, gm, player, world), group in sorted(groups.items(), key=lambda item: str(item[0])):
        with_actions = [s for s in group if s['actions'] > 0]
        print()
        if run:
            print(f'run: {run}')
        print(f'game master: {gm}   player: {player}   world: {world}')
        print(f'  stories: {len(group)}  (with at least one action: {len(with_actions)})')
        if with_actions:
            print(f"  actions per story: {_mean(s['actions'] for s in with_actions):.1f}")
        for name in METRICS:
            values = [s[name] for s in group if s[name] is not None]
            if not values:
                print(f'  {name}: no data')
                continue
            spread = statistics.stdev(values) if len(values) > 1 else 0.0
            print(
                f'  {name}: {_mean(values):.3f}'
                f'  (std {spread:.3f}, min {min(values):.3f}, max {max(values):.3f},'
                f' {len(values)} stories)'
            )
        print('  how the stories ended:')
        for label, count in Counter(s['outcome'] for s in group).most_common():
            print(f'    {count:5d}  {label}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(
        description='Average salience of the stories in a folder of session files.')
    parser.add_argument('sessions', help='folder containing the <session ID>.json files')
    parser.add_argument('--manifest', nargs='+', default=[],
                        help='only use sessions listed in these evaluate.py CSV files; '
                             'stories are grouped by the file they came from')
    parser.add_argument('--world', help='only use stories from this world')
    parser.add_argument('--csv', help='also write one row per story to this CSV file')
    parser.add_argument('--show', metavar='SESSION_ID',
                        help='print the scored actions of one story and stop')
    args = parser.parse_args()

    if args.show:
        show_story(os.path.join(args.sessions, args.show.removesuffix('.json') + '.json'))
        sys.exit()

    wanted = manifest_ids(args.manifest) if args.manifest else None
    stories, unreadable = [], 0
    for filename in sorted(os.listdir(args.sessions)):
        if not filename.endswith('.json'):
            continue
        if wanted is not None and os.path.splitext(filename)[0] not in wanted:
            continue
        try:
            story = read_story(os.path.join(args.sessions, filename))
        except (ValueError, OSError, AttributeError, TypeError):
            unreadable += 1
            continue
        if args.world and story['world'] != args.world:
            continue
        story['run'] = wanted.get(story['session'], '') if wanted is not None else ''
        stories.append(story)

    if not stories:
        sys.exit(f'No session files found in {args.sessions}.')
    if wanted is not None:
        missing = len(wanted) - len({s['session'] for s in stories})
        if missing > 0:
            print(f'{missing} sessions from the manifest have no file in {args.sessions}.')
    if unreadable:
        print(f'{unreadable} files could not be read and were skipped.')

    summarize(stories)

    if args.csv:
        fields = ['session', 'run', 'gm', 'player', 'world', 'outcome', 'actions'] + list(METRICS)
        with open(args.csv, 'w', newline='') as file:
            writer = csv.DictWriter(file, fieldnames=fields)
            writer.writeheader()
            for story in stories:
                writer.writerow({
                    key: (f'{value:.4f}' if isinstance(value, float) else value)
                    for key, value in story.items()
                })
        print(f'\nWrote {len(stories)} stories to {args.csv}.')