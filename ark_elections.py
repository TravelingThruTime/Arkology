"""Authenticated, serialized ballot writes using the existing election schema."""
import datetime
import hashlib
import json
import math

from flask import jsonify, request
from ark_security import SESSION_MARKER


def cast_ballot(kind, ns):
    data = request.get_json(silent=True) or {}
    resident_id = data.get('resident_id') or data.get('residentId')
    resident = ns['_auth_resident'](resident_id, data.get('password') or SESSION_MARKER)
    if not resident:
        return jsonify(error='Sign in to cast your own ballot.'), 401
    rid = int(resident['res_num'])
    try:
        age = datetime.date.today().year - int(resident.get('year_born') or 0)
    except (ValueError, TypeError):
        return jsonify(error='A valid birth year is required.'), 403
    if not 20 <= age <= 70 or resident.get('immigration_approved') != 1:
        return jsonify(error='Resident is not eligible to vote.'), 403
    try:
        weight = ns['_get_vote_weight'](rid)
        if isinstance(weight, bool) or not isinstance(weight, int) or weight < 0 or weight > 1000000:
            raise ValueError()
    except Exception:
        return jsonify(error='Voting weight is unavailable.'), 503
    conn = ns['get_election_db']()
    try:
        # The reservation check and all ballot writes share one SQLite write transaction.
        # This also serializes legacy duplicate checks across workers.
        conn.execute('BEGIN IMMEDIATE')
        key = kind + '_open' if kind in ('hexarchy', 'charity') else 'democracy_open'
        state = conn.execute('SELECT value FROM election_state WHERE key=?', (key,)).fetchone()
        if not state or state[0] != '1':
            return jsonify(error='Voting is closed.'), 409
        voted_year = str(resident.get('election_year_voted') or '').strip()
        if voted_year in (str(datetime.date.today().year), str(float(datetime.date.today().year))):
            return jsonify(error='Your ballot for this year has already been applied.'), 409
        # A stable server-derived key replaces caller-chosen browser session identifiers.
        # Existing election reset clears these tables; this key grants no authentication.
        sid = 'resident-' + hashlib.sha256(str(rid).encode()).hexdigest()
        if kind in ('hexarchy', 'charity'):
            column = 'voted_hexarchy' if kind == 'hexarchy' else 'voted_charity'
            table = 'candidates' if kind == 'hexarchy' else 'election_charities'
            ballot = conn.execute(f'SELECT {column} FROM resident_ballots WHERE resident_id=?', (rid,)).fetchone()
            if ballot and ballot[0]:
                return jsonify(error='You have already submitted this ballot.'), 409
            values = data.get('ratings' if kind == 'hexarchy' else 'votes')
            if not isinstance(values, dict) or not values:
                return jsonify(error='A nonempty ballot is required.'), 400
            allowed = {int(r[0]) for r in conn.execute(f'SELECT id FROM {table} WHERE active=1')}
            parsed = {}
            try:
                for target, score in values.items():
                    target = int(target)
                    rating = _rating(score)
                    # Skip entries that aren't real options or duplicates, rather
                    # than rejecting the entire ballot. The UI submits every
                    # charity (many rated 0); a single stale/unknown id must not
                    # invalidate the whole submission.
                    if target not in allowed or target in parsed:
                        continue
                    parsed[target] = rating
            except (ValueError, TypeError, OverflowError):
                return jsonify(error='Invalid rating; use numbers from 0 to 10.'), 400
            if not any(score > 0 for score in parsed.values()):
                return jsonify(error='Rate at least one option.'), 400
            if kind == 'charity' and sum(score > 0 for score in parsed.values()) > 3:
                return jsonify(error='Choose no more than three charities.'), 400
            conn.execute('INSERT OR IGNORE INTO voter_sessions(session_id) VALUES (?)', (sid,))
            for target, score in parsed.items():
                conn.execute('INSERT INTO votes(session_id,vote_type,target_id,rating) VALUES (?,?,?,?)',
                             (sid, kind, target, score * weight))
            conn.execute(f'UPDATE voter_sessions SET {column}=1 WHERE session_id=?', (sid,))
            conn.execute('INSERT OR IGNORE INTO resident_ballots(resident_id) VALUES (?)', (rid,))
            conn.execute(f'UPDATE resident_ballots SET {column}=1,session_id=? WHERE resident_id=?', (sid, rid))
        else:
            try:
                pid = int(data.get('proposal_id'))
            except (ValueError, TypeError):
                return jsonify(error='A valid proposal is required.'), 400
            proposal = conn.execute('SELECT * FROM proposals WHERE id=? AND active=1', (pid,)).fetchone()
            if not proposal or (proposal['type'] == 'alliance') != (kind == 'alliance'):
                return jsonify(error='Proposal is unavailable or has the wrong ballot type.'), 400
            previous = conn.execute('SELECT id FROM resident_demo_votes WHERE resident_id=? AND proposal_id=? AND vote_type=?',
                                    (rid, pid, kind)).fetchone()
            if previous:
                return jsonify(error='You have already voted on this proposal.'), 409
            if kind == 'alliance':
                try:
                    options = json.loads(proposal['options'] or '[]')
                    ratings = data.get('ratings')
                    if not isinstance(options, list) or not options or not all(isinstance(o, str) for o in options):
                        raise ValueError()
                    if not isinstance(ratings, dict) or not ratings or set(ratings) - set(options):
                        raise ValueError()
                    scores = {opt: _rating(value) for opt, value in ratings.items()}
                except (ValueError, TypeError, OverflowError):
                    return jsonify(error='Invalid alliance options or ratings.'), 400
                for option, score in scores.items():
                    conn.execute('INSERT INTO alliance_votes(session_id,proposal_id,option_name,rating) VALUES (?,?,?,?)',
                                 (sid, pid, option, score * weight))
            else:
                choice = data.get('choice')
                if choice not in ('yes', 'no', 'abstain'):
                    return jsonify(error='Choose yes, no, or abstain.'), 400
                # Preserve existing tally representation; zero delegated weight writes no vote.
                for index in range(weight):
                    key_sid = sid if index == 0 else sid + '_w' + str(index)
                    conn.execute('INSERT INTO votes(session_id,vote_type,target_id,choice) VALUES (?,?,?,?)',
                                 (key_sid, kind, pid, choice))
            conn.execute('INSERT INTO resident_demo_votes(resident_id,proposal_id,vote_type) VALUES (?,?,?)', (rid, pid, kind))
            conn.execute('INSERT OR IGNORE INTO voter_sessions(session_id) VALUES (?)', (sid,))
        conn.commit()
        return jsonify(ok=True, voteWeight=weight)
    finally:
        # Roll back any rejected/failed partial request before releasing the connection.
        if conn.in_transaction:
            conn.rollback()
        conn.close()


def _rating(value):
    if isinstance(value, bool):
        raise ValueError()
    result = float(value)
    if not math.isfinite(result) or not 0 <= result <= 10:
        raise ValueError()
    return result
