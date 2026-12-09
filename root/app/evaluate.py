"""
Plays an agent against a partner agent for a fixed number of story sessions.

    python3 evaluate.py --role gm --sessions 1000
    python3 evaluate.py --role player --sessions 1000
    python3 evaluate.py --agent random --role gm --sessions 1000
    python3 evaluate.py --role gm --partner salience --sessions 1000

The partner (the agent named "random" unless
--partner says otherwise) must already be connected to the same server and
waiting for a game. Each client started here asks the server for that partner,
plays one story, and disconnects; this script repeats that until the requested
number of sessions have finished.

One line per finished session is appended to a CSV file (--out) with the
server's session ID, so the session files the server saves can be matched to
this run. If the script is stopped, running the same command again continues
where it left off.
"""
import argparse
import csv
import os
import random
import threading
import time

# The server uses a self-signed certificate. run.dev.sh normally points Python
# at it; do the same here so this script can be started directly.
_CERT = '/etc/tt/certs/tt-fullchain.pem'
if 'SSL_CERT_FILE' not in os.environ and os.path.exists(_CERT):
    os.environ['SSL_CERT_FILE'] = _CERT

import tt  # noqa: E402
import main  # noqa: E402
from main import SalienceAgent  # noqa: E402

ROLES = {'gm': tt.GM, 'player': tt.PLAYER}
FIELDS = ['session', 'role', 'partner', 'world', 'ending', 'stop_message', 'turns_seen', 'seconds']


def join_message(client):
    """
    Return the client's join request. Depending on the version of the client
    library it is stored as `join_message` or `join`.
    """
    for name in ('join_message', 'join'):
        value = getattr(client, name, None)
        if isinstance(value, dict):
            return value
    raise RuntimeError('Could not find the join message on the client.')


class Settings:
    """What every client started by this script asks the server for."""
    role = None
    partner = None
    world = None
    server = ('localhost', tt.DEFAULT_PORT)
    agent_class = None
    # Set once any session has started, so the script can tell "no partner is
    # available" apart from "slow".
    any_started = False


class EvalMixin:
    """Makes a client ask for the role, partner and world in Settings."""

    def on_connect(self, connect):
        # The library documents on_connect as the last chance to change the
        # join request before it is sent.
        join = join_message(self)
        join['role'] = Settings.role
        join['partner'] = Settings.partner
        join['world'] = Settings.world

    def on_start(self, world, role, state):
        Settings.any_started = True
        super().on_start(world, role, state)

    def on_warning(self, message):
        # Skip the per-client warnings (API key, protocol version).
        pass


class EvalSalience(EvalMixin, SalienceAgent):
    """The salience agent from main.py."""


class EvalRandom(EvalMixin, tt.Client):
    """
    The baseline. It follows the same policy as the reference random agent
    (tt-random-agent-python):

    - Asked to answer a proposal, it accepts 80% of the time.
    - Otherwise it passes 30% of the time, and the rest of the time picks one
      of the other choices uniformly at random.
    """

    def __init__(self, url='localhost', port=tt.DEFAULT_PORT):
        super().__init__('random', None, None, None, None, None, url, port)

    def on_choice(self, status):
        choices = status['choices']
        count = len(choices)
        if count == 2 and choices[0]['type'] == tt.SUCCEED and choices[1]['type'] == tt.FAIL:
            choice = 0 if random.randint(1, 10) <= 8 else 1
        elif count == 1:
            choice = 0
        elif random.randint(1, 10) <= 3:
            choice = count - 1  # PASS is always the last choice
        else:
            choice = random.randint(0, count - 2)
        # A short wait, as in the salience agent, so a choice is never sent
        # after the story has already stopped.
        time.sleep(0.1)
        return choice


AGENTS = {'salience': EvalSalience, 'random': EvalRandom}


def play_one():
    """Play one session. Returns a CSV row, or raises if no session finished."""
    started = time.time()
    client = Settings.agent_class(*Settings.server)
    session = client.run()
    if session is None:
        raise RuntimeError('The connection closed before a session finished.')
    status = client.status or {}
    ending = status.get('ending') or {}
    stop = getattr(client, 'stop', None) or {}
    return {
        'session': session,
        'role': client.role,
        'partner': Settings.partner,
        'world': (client.world or {}).get('name'),
        'ending': ending.get('name', ''),
        'stop_message': stop.get('message', '') if isinstance(stop, dict) else '',
        'turns_seen': len(status.get('history') or []),
        'seconds': round(time.time() - started, 1),
    }


def already_done(path):
    if not os.path.exists(path):
        return 0
    with open(path, newline='') as file:
        return sum(1 for row in csv.DictReader(file) if row.get('session'))


def run(args):
    Settings.role = ROLES[args.role]
    Settings.partner = args.partner
    Settings.world = args.world
    Settings.server = (args.url, args.port)
    Settings.agent_class = AGENTS[args.agent]
    if not args.verbose:
        # Replace `print` inside main.py only, so the agent's per-turn score
        # lists are not written a thousand times over.
        main.print = lambda *a, **k: None

    done = already_done(args.out)
    if done >= args.sessions:
        print(f'{args.out} already has {done} sessions. Nothing to do.')
        return
    if done:
        print(f'Resuming: {done} sessions already recorded in {args.out}.')

    lock = threading.Lock()
    state = {'claimed': done, 'done': done, 'failures': 0, 'abort': None}
    new_file = not os.path.exists(args.out)
    out = open(args.out, 'a', newline='')
    writer = csv.DictWriter(out, fieldnames=FIELDS)
    if new_file:
        writer.writeheader()
        out.flush()

    def worker():
        while True:
            with lock:
                if state['abort'] or state['claimed'] >= args.sessions:
                    return
                state['claimed'] += 1
            try:
                row = play_one()
            except Exception as error:
                with lock:
                    # Give the slot back so the session is played again.
                    state['claimed'] -= 1
                    state['failures'] += 1
                    if state['failures'] >= args.max_failures:
                        state['abort'] = f'{type(error).__name__}: {error}'
                time.sleep(1)
                continue
            with lock:
                state['failures'] = 0
                state['done'] += 1
                writer.writerow(row)
                out.flush()

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(args.workers)]
    began = time.time()
    for thread in threads:
        thread.start()

    print(
        f'Playing {args.sessions - done} sessions with the {args.agent} agent as '
        f'{Settings.role} against "{args.partner}" in world "{args.world}", '
        f'{args.workers} at a time, salience filters {"on" if SalienceAgent.FILTERS else "off"}.'
    )
    hinted = False
    last_reported = done
    last_finished, last_progress, stalled = done, time.time(), False
    try:
        while any(thread.is_alive() for thread in threads):
            time.sleep(2)
            with lock:
                finished = state['done']
            if finished != last_finished:
                last_finished, last_progress, stalled = finished, time.time(), False
            elif not stalled and Settings.any_started and time.time() - last_progress > args.stall:
                print(
                    f'  No session has finished in the last {args.stall} seconds. '
                    f'Check that the "{args.partner}" agent is still running; this '
                    f'script will carry on by itself once it is back.'
                )
                stalled = True
            if finished - last_reported >= args.report_every or finished >= args.sessions:
                rate = (finished - done) / max(time.time() - began, 1e-9) * 60
                print(f'  {finished}/{args.sessions} sessions  ({rate:.1f} per minute)')
                last_reported = finished
            if not hinted and not Settings.any_started and time.time() - began > 30:
                print(
                    f'  No session has started yet. Is an agent named "{args.partner}" '
                    f'connected to {args.url}:{args.port} and waiting for a game?'
                )
                hinted = True
    except KeyboardInterrupt:
        print('\nStopped. Run the same command again to continue.')
    finally:
        out.close()

    if state['abort']:
        print(f"Gave up after {args.max_failures} failures in a row. Last error: {state['abort']}")
    print(f"{state['done']} sessions recorded in {args.out}.")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--agent', choices=sorted(AGENTS), default='salience',
                        help='the agent this script plays as (default salience)')
    parser.add_argument('--role', choices=sorted(ROLES), required=True,
                        help='the role that agent plays')
    parser.add_argument('--sessions', type=int, default=1000,
                        help='total number of sessions to record (default 1000)')
    parser.add_argument('--partner', default='random',
                        help='name of the agent to play against (default random)')
    parser.add_argument('--world', default='crown',
                        help='story world to play in (default crown)')
    parser.add_argument('--workers', type=int, default=4,
                        help='sessions to play at the same time (default 4)')
    parser.add_argument('--out', default=None,
                        help='CSV file to append results to (default eval_<role>.csv; '
                             'eval_random_<role>.csv for the random agent; '
                             '..._vs_<partner>.csv for a partner other than random)')
    parser.add_argument('--url', default='localhost')
    parser.add_argument('--port', type=int, default=tt.DEFAULT_PORT)
    parser.add_argument('--report-every', type=int, default=25,
                        help='print progress after this many sessions (default 25)')
    parser.add_argument('--stall', type=int, default=300,
                        help='warn if no session finishes for this many seconds (default 300)')
    parser.add_argument('--max-failures', type=int, default=5,
                        help='stop after this many failed attempts in a row (default 5)')
    parser.add_argument('--verbose', action='store_true',
                        help="keep the agent's own per-turn output")
    arguments = parser.parse_args()
    if arguments.out is None:
        prefix = 'eval' if arguments.agent == 'salience' else f'eval_{arguments.agent}'
        suffix = '' if arguments.partner == 'random' else f'_vs_{arguments.partner}'
        # Runs with the salience agent's filters off go to their own file.
        uses_salience = arguments.agent == 'salience' or arguments.partner == 'salience'
        if uses_salience and not SalienceAgent.FILTERS:
            suffix += '_nofilters'
        arguments.out = f'{prefix}_{arguments.role}{suffix}.csv'
    run(arguments)