"""Sealed fixed-window feedback spot checks.

A fixed-window audit seals a segment-stratified sample of exposed
announcements at one logical cutoff.  The batch identifier is derived from
the window definition, the sample seats and every frozen feedback label are
persisted, and rerunning the same window only reads the original batch:

* feedback whose ``received`` timestamp is after the seal cutoff is absent
  from the frozen snapshot and can never enter the readability ratio;
* feedback arriving later is written to ``outcome`` but never joined back
  into a sealed batch, so late records cannot rewrite an audit;
* when the quota cannot cover every segment, a deterministic allocator chooses
  between population-proportional coverage and minority visibility and the
  response discloses the seats (and records) sacrificed by that choice.
"""
import json
import math
from hashlib import blake2s

from ..codec import payload_hash
from ..errors import ServiceError
from .editions import identifier, integer

MODES = ('balanced', 'proportional', 'equal')
DEFAULT_QUOTA = 100
MAX_QUOTA = 1000
DEFAULT_FLOOR = 2
MAX_FLOOR = 50
SELECTION = 'systematic-by-seq-v1'

STATE_READ = 'announcement_read'
STATE_DELAYED = 'announcement_delayed'
STATE_PENDING = 'pending'

IDENTITY_FIELDS = ('scope', 'epoch', 'from', 'until', 'sealed_at', 'quota', 'floor', 'mode')


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS feedback_audit(
        batch TEXT PRIMARY KEY,
        spec_hash TEXT NOT NULL UNIQUE,
        scope TEXT NOT NULL,
        epoch INTEGER,
        win_from INTEGER NOT NULL,
        win_until INTEGER NOT NULL,
        sealed_at INTEGER NOT NULL,
        quota INTEGER NOT NULL,
        mode TEXT NOT NULL,
        floor_seats INTEGER NOT NULL,
        population INTEGER NOT NULL,
        sampled INTEGER NOT NULL,
        manifest TEXT NOT NULL
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS feedback_audit_sample(
        batch TEXT NOT NULL REFERENCES feedback_audit(batch),
        position INTEGER NOT NULL,
        segment_position INTEGER NOT NULL,
        receipt TEXT NOT NULL,
        seq INTEGER NOT NULL,
        scope TEXT NOT NULL,
        segment TEXT NOT NULL,
        epoch INTEGER NOT NULL,
        exposed_at INTEGER NOT NULL,
        item TEXT,
        label TEXT,
        outcome_event TEXT,
        outcome_at INTEGER,
        received INTEGER,
        state TEXT NOT NULL,
        PRIMARY KEY(batch, position),
        UNIQUE(batch, receipt)
    )''')
    db.execute('''CREATE INDEX IF NOT EXISTS feedback_audit_sample_segment
        ON feedback_audit_sample(batch, segment, position)''')


def parse_spec(data):
    """Validate the immutable window + allocation definition."""
    scope = identifier(data['scope'], 'scope')
    raw_epoch = data.get('epoch')
    epoch = None if raw_epoch is None else integer(raw_epoch, 'epoch', 1)
    start = integer(data.get('from', data.get('start')), 'from')
    end = integer(data.get('until', data.get('end')), 'until')
    if start >= end:
        raise ValueError('until must follow from')
    sealed_at = integer(data.get('sealed_at', data.get('at')), 'sealed_at')
    quota = integer(
        data.get('limit', data.get('quota', data.get('budget',
                  data.get('sample_size', DEFAULT_QUOTA)))),
        'limit', 1, MAX_QUOTA)
    floor = integer(
        data.get('min_per_segment', data.get('segment_floor',
                  data.get('floor', DEFAULT_FLOOR))),
        'min_per_segment', 0, MAX_FLOOR)
    mode = data.get('mode', data.get('allocation', 'balanced'))
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError('mode must be one of balanced, proportional, equal')
    raw_batch = data.get('batch', data.get('batch_id'))
    batch = identifier(raw_batch, 'batch') if raw_batch is not None else None
    return {'scope': scope, 'epoch': epoch, 'from': start, 'until': end,
            'sealed_at': sealed_at, 'quota': quota, 'floor': floor,
            'mode': mode, 'batch': batch}


def identity(spec):
    return {field: spec[field] for field in IDENTITY_FIELDS}


def fingerprint(spec):
    return payload_hash(identity(spec))


def default_batch(spec_hash):
    return 'audit-' + blake2s(spec_hash.encode('ascii'), digest_size=10).hexdigest()


def hamilton(populations, seats):
    """Largest-remainder apportionment of ``seats`` over integer populations.

    Deterministic: fractional remainders are resolved with segment name as
    the tie breaker.  With ``seats <= total population`` every allocation is
    naturally capped by its population.
    """
    keys = sorted(populations)
    total = sum(populations[k] for k in keys)
    alloc = {k: 0 for k in keys}
    if total == 0 or seats <= 0:
        return alloc
    seats = min(seats, total)
    if seats == total:
        return dict(populations)
    raw = {k: seats * populations[k] / total for k in keys}
    for key in keys:
        alloc[key] = int(math.floor(raw[key]))
    leftover = seats - sum(alloc.values())
    order = sorted(keys, key=lambda k: (-(raw[k] - math.floor(raw[k])), k))
    for key in order:
        if leftover == 0:
            break
        if alloc[key] < populations[key]:
            alloc[key] += 1
            leftover -= 1
    return alloc


def round_robin(populations, seats, order):
    """Spread seats one per pass in ``order`` until the quota is spent."""
    plan = {segment: 0 for segment in populations}
    while sum(plan.values()) < seats:
        moved = False
        for segment in order:
            if plan[segment] < populations[segment]:
                plan[segment] += 1
                moved = True
                if sum(plan.values()) >= seats:
                    break
        if not moved:
            break
    return plan


def plan_allocation(spec, populations):
    """Choose the segment seat plan and explain the scarcity decision."""
    segments = sorted(populations)
    total_population = sum(populations.values())
    seats = min(spec['quota'], total_population) if total_population else 0
    proportional = hamilton(populations, seats) if total_population else {s: 0 for s in segments}

    if total_population == 0:
        plan = {s: 0 for s in segments}
        strategy, scarcity = 'empty', False
        decision = 'The window contains no exposed announcements; the sealed batch is empty.'
    elif seats == total_population:
        plan = dict(populations)
        strategy, scarcity = 'census', False
        decision = ('The quota covers every exposed record in the window; the whole '
                    'window is sealed and segment proportions are exact.')
    elif spec['mode'] == 'proportional':
        plan = dict(proportional)
        strategy, scarcity = 'proportional', False
        decision = ('Seats follow each segment population share by largest remainder, '
                    'preserving overall segment proportions; small segments may receive no seat.')
    elif spec['mode'] == 'equal':
        order = sorted(segments, key=lambda s: (populations[s], s))
        plan = round_robin(populations, seats, order)
        strategy, scarcity = 'equal_segment', seats < len(segments)
        decision = ('Seats are spread evenly across segments, ordering the smallest '
                    'populations first while the quota is tight.')
    else:
        guaranteed = {s: min(spec['floor'], populations[s]) for s in segments}
        guaranteed_total = sum(guaranteed.values())
        if guaranteed_total <= seats:
            plan = dict(guaranteed)
            remaining_weights = {s: populations[s] - guaranteed[s] for s in segments}
            extra = hamilton(remaining_weights, seats - guaranteed_total)
            for segment in segments:
                plan[segment] += extra[segment]
            strategy, scarcity = 'floor_then_proportional', False
            decision = (
                f'Each of {len(segments)} segments first keeps {spec["floor"]} guaranteed seat(s) '
                '(or its whole population); the remaining '
                f'{seats - guaranteed_total} seat(s) follow population shares. Minority visibility '
                'is protected while overall segment proportions stay as close as the floor allows.')
        else:
            # The configured floor cannot be honoured for every segment.  The
            # system explicitly chooses minority visibility: one seat to the
            # smallest segments first (name breaks ties), until quota is gone.
            plan = {s: 0 for s in segments}
            for segment in sorted(segments, key=lambda s: (populations[s], s))[:seats]:
                plan[segment] = 1
            strategy, scarcity = 'minority_first_one_seat', True
            decision = (
                f'Quota {seats} is smaller than the {guaranteed_total} seats required for the '
                f'configured floor of {spec["floor"]} across {len(segments)} segments. The system '
                'chooses minority visibility and gives one seat to the smallest segments first; '
                'population-proportional allocation is not preserved.')

    return plan, strategy, decision, scarcity, proportional


def build_manifest(spec, populations, plan, strategy, decision, scarcity, proportional):
    """Freeze the allocation ledger and the explicit tradeoff disclosure."""
    segments = sorted(populations)
    total_population = sum(populations.values())
    sampled = sum(plan.values())
    ledger = []
    for segment in segments:
        population = populations[segment]
        ledger.append({
            'segment': segment,
            'population': population,
            'population_share': round(population / total_population, 6) if total_population else 0,
            'ideal_seats': round(sampled * population / total_population, 4) if total_population else 0,
            'proportional_seats': proportional[segment],
            'allocated': plan[segment],
            'allocation_share': round(plan[segment] / sampled, 6) if sampled else 0,
            'deviation_seats': round(plan[segment] - sampled * population / total_population, 4)
            if total_population else 0,
        })

    unseen = [{'segment': s, 'population': populations[s],
               'population_share': round(populations[s] / total_population, 6) if total_population else 0}
              for s in segments if plan[s] == 0]
    over_represented = [{'segment': s, 'proportional_seats': proportional[s],
                         'allocated': plan[s], 'extra': plan[s] - proportional[s]}
                        for s in segments if plan[s] > proportional[s]]
    under_represented = [{'segment': s, 'proportional_seats': proportional[s],
                          'allocated': plan[s], 'missing': proportional[s] - plan[s]}
                         for s in segments if plan[s] < proportional[s]]
    shifted_seats = sum(abs(plan[s] - proportional[s]) for s in segments) // 2

    unseen_population = sum(item['population'] for item in unseen)
    if strategy == 'census':
        chosen, sacrificed = 'complete_window', 'none'
        message = (f'All {total_population} exposed records are sealed; no record is left '
                   'unsampled and every segment rate is a full-population rate.')
    elif strategy == 'proportional':
        chosen, sacrificed = 'overall_proportionality', 'minority_segment_visibility'
        names = ', '.join(f"{item['segment']}({item['population']})" for item in unseen) or 'none'
        message = (f'{sampled} of {total_population} window records are allocated by population '
                   f'share. {len(unseen)} segment(s) receive no seat [{names}] and their readability '
                   f'is not judged by this batch; {total_population - sampled} records are not sampled.')
    elif strategy == 'equal_segment':
        chosen, sacrificed = 'equal_segment_visibility', 'overall_proportionality'
        message = (f'Seats are spread evenly across {len(segments)} segments instead of matching '
                   f'population shares; large segments are under-sampled as shown by deviation_seats. '
                   f'{total_population - sampled} of {total_population} records are not sampled.')
    elif strategy == 'minority_first_one_seat':
        chosen, sacrificed = 'minority_visibility', 'overall_proportionality_and_coverage'
        names = ', '.join(f"{item['segment']}({item['population']})" for item in unseen) or 'none'
        share = unseen_population / total_population if total_population else 0
        message = (f'Under quota {spec["quota"]} only {sampled} seat(s) fit; one seat each goes to '
                   f'the smallest segment(s). {len(unseen)} segment(s) are unseen [{names}], covering '
                   f'{unseen_population} of {total_population} records ({share:.1%} of the window) with '
                   f'no rate in this batch; {total_population - sampled} records are not sampled.')
    else:
        chosen, sacrificed = 'minority_visibility_with_proportional_remainder', 'strict_population_proportionality'
        guaranteed_seats = sum(min(spec['floor'], populations[s]) for s in segments)
        coverage = 'Every segment is represented.' if not unseen else (
            f'{len(unseen)} segment(s) still receive no seat: '
            + ', '.join(item['segment'] for item in unseen) + '.')
        message = (f'Floor guarantees commit {guaranteed_seats} seats across {len(segments)} segments; '
                   f'relative to pure proportional allocation {shifted_seats} seat(s) shift toward '
                   f'guaranteed or minority segments. {total_population - sampled} of {total_population} '
                   f'records are not sampled. {coverage}')

    tradeoff = {
        'objective_chosen': chosen,
        'objective_sacrificed': sacrificed,
        'decision': message,
        'quota_requested': spec['quota'],
        'seats_used': sampled,
        'population': total_population,
        'sampling_fraction': round(sampled / total_population, 6) if total_population else 0,
        'unsampled_records': total_population - sampled,
        'unseen_segments': unseen,
        'reallocated_vs_proportional_seats': shifted_seats,
        'over_represented': over_represented,
        'under_represented': under_represented,
    }
    return {'policy': strategy, 'mode': spec['mode'], 'selection': SELECTION,
            'decision': decision, 'scarcity': scarcity, 'segments': ledger,
            'tradeoff': tradeoff}


def draw_sample(rows, seats):
    """Deterministic evenly spaced systematic draw in receipt sequence order."""
    population = len(rows)
    if seats <= 0:
        return []
    if seats >= population:
        return list(rows)
    indices = []
    used = set()
    for index in range(seats):
        chosen = min(int((index + 0.5) * population / seats), population - 1)
        while chosen in used:  # defensive; spacing guarantees distinct centers
            chosen = (chosen + 1) % population
        used.add(chosen)
        indices.append(chosen)
    return [rows[index] for index in indices]


def rate(good, denominator):
    return round(good / denominator, 5) if denominator else None


def segment_statistics(db, batch):
    rows = db.execute(
        '''SELECT segment, state, count(*) AS n
           FROM feedback_audit_sample WHERE batch=? GROUP BY segment, state''',
        (batch,)).fetchall()
    stats = {}
    for row in rows:
        bucket = stats.setdefault(row['segment'], {
            'sampled': 0, 'read': 0, 'delayed': 0, 'pending': 0, 'labeled': 0,
            'read_rate': None, 'confirmed_read_rate': None})
        bucket['sampled'] += row['n']
        if row['state'] == STATE_READ:
            bucket['read'] += row['n']
        elif row['state'] == STATE_DELAYED:
            bucket['delayed'] += row['n']
        else:
            bucket['pending'] += row['n']
    for bucket in stats.values():
        bucket['labeled'] = bucket['read'] + bucket['delayed']
        bucket['read_rate'] = rate(bucket['read'], bucket['labeled'])
        bucket['confirmed_read_rate'] = rate(bucket['read'], bucket['sampled'])
    return stats


def overall_statistics(stats):
    totals = {'sampled': 0, 'read': 0, 'delayed': 0, 'pending': 0, 'labeled': 0}
    for bucket in stats.values():
        for key in totals:
            totals[key] += bucket[key]
    totals['read_rate'] = rate(totals['read'], totals['labeled'])
    totals['confirmed_read_rate'] = rate(totals['read'], totals['sampled'])
    return totals


def fetch_items(db, batch, limit, after, segment):
    if limit is None:
        rows = db.execute(
            'SELECT * FROM feedback_audit_sample WHERE batch=? ORDER BY position', (batch,)).fetchall()
        return [dict(row) for row in rows], None
    sql = 'SELECT * FROM feedback_audit_sample WHERE batch=? AND position>? ORDER BY position LIMIT ?'
    args = [batch, after, limit + 1]
    if segment is not None:
        sql = ('SELECT * FROM feedback_audit_sample WHERE batch=? AND segment=? AND position>? '
               'ORDER BY position LIMIT ?')
        args = [batch, segment, after, limit + 1]
    rows = db.execute(sql, args).fetchall()
    page = rows[:limit]
    next_cursor = page[-1]['position'] if len(rows) > limit else None
    return [dict(row) for row in page], next_cursor


def build_view(db, row, created, *, items_limit=100, after=0, segment=None):
    manifest = json.loads(row['manifest'])
    stats = segment_statistics(db, row['batch'])
    empty = {'sampled': 0, 'read': 0, 'delayed': 0, 'pending': 0, 'labeled': 0,
             'read_rate': None, 'confirmed_read_rate': None}
    segments = []
    for entry in manifest['segments']:
        segments.append({**entry, **stats.get(entry['segment'], dict(empty))})
    items, next_cursor = fetch_items(db, row['batch'], items_limit, after, segment)
    return {
        'batch': row['batch'],
        'created': created,
        'status': 'sealed',
        'window': {'scope': row['scope'], 'epoch': row['epoch'],
                   'from': row['win_from'], 'until': row['win_until']},
        'sealed_at': row['sealed_at'],
        'quota': row['quota'],
        'mode': row['mode'],
        'allocation_policy': manifest['policy'],
        'decision': manifest['decision'],
        'scarcity': manifest['scarcity'],
        'selection': manifest['selection'],
        'population': row['population'],
        'sampled': row['sampled'],
        'overall': overall_statistics(stats),
        'segments': segments,
        'tradeoff': manifest['tradeoff'],
        'items': items,
        'next': next_cursor,
    }


def create(db, data, policy):
    spec = parse_spec(data)
    if spec['epoch'] is not None and db.execute(
            'SELECT 1 FROM transition WHERE epoch=?', (spec['epoch'],)).fetchone() is None:
        raise ServiceError(404, 'unknown_epoch', 'The requested publication epoch has not existed')
    spec_hash = fingerprint(spec)

    existing = None
    if spec['batch'] is not None:
        existing = db.execute('SELECT * FROM feedback_audit WHERE batch=?',
                              (spec['batch'],)).fetchone()
        if existing is not None and existing['spec_hash'] != spec_hash:
            raise ServiceError(409, 'audit_conflict',
                               'Batch identifier was already sealed with a different window or quota')
    if existing is None:
        # Same window definition rerun under another (or no) client batch id
        # must read the original batch instead of drawing a second sample.
        existing = db.execute('SELECT * FROM feedback_audit WHERE spec_hash=?',
                              (spec_hash,)).fetchone()
    if existing is not None:
        return build_view(db, existing, False, items_limit=None)

    batch = spec['batch'] or default_batch(spec_hash)
    sql = '''SELECT r.seq, r.receipt, r.scope, r.segment, r.epoch, r.at AS exposed_at, r.item,
                    o.label, o.event AS outcome_event, o.at AS outcome_at, o.received
             FROM dispatch_receipt r
             LEFT JOIN outcome o ON o.receipt = r.receipt AND o.received <= ?
             WHERE r.scope = ? AND r.at BETWEEN ? AND ? AND r.item IS NOT NULL'''
    args = [spec['sealed_at'], spec['scope'], spec['from'], spec['until']]
    if spec['epoch'] is not None:
        sql += ' AND r.epoch = ?'
        args.append(spec['epoch'])
    sql += ' ORDER BY r.segment ASC, r.seq ASC'
    receipts = db.execute(sql, args).fetchall()

    grouped = {}
    for receipt in receipts:
        grouped.setdefault(receipt['segment'], []).append(receipt)
    populations = {segment: len(rows) for segment, rows in grouped.items()}
    plan, strategy, decision, scarcity, proportional = plan_allocation(spec, populations)
    manifest = build_manifest(spec, populations, plan, strategy, decision, scarcity, proportional)

    db.execute('''INSERT INTO feedback_audit(batch, spec_hash, scope, epoch, win_from, win_until,
            sealed_at, quota, mode, floor_seats, population, sampled, manifest)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
               (batch, spec_hash, spec['scope'], spec['epoch'], spec['from'], spec['until'],
                spec['sealed_at'], spec['quota'], spec['mode'], spec['floor'],
                len(receipts), sum(plan.values()), json.dumps(manifest, ensure_ascii=False, sort_keys=True)))

    position = 0
    for segment in sorted(grouped):
        drawn = draw_sample(grouped[segment], plan[segment])
        for segment_position, receipt in enumerate(drawn, 1):
            position += 1
            state = receipt['label'] if receipt['label'] in policy.LABELS else STATE_PENDING
            db.execute('''INSERT INTO feedback_audit_sample(
                    batch, position, segment_position, receipt, seq, scope, segment, epoch,
                    exposed_at, item, label, outcome_event, outcome_at, received, state)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                       (batch, position, segment_position, receipt['receipt'], receipt['seq'],
                        receipt['scope'], segment, receipt['epoch'], receipt['exposed_at'],
                        receipt['item'], receipt['label'], receipt['outcome_event'],
                        receipt['outcome_at'], receipt['received'], state))

    sealed = db.execute('SELECT * FROM feedback_audit WHERE batch=?', (batch,)).fetchone()
    return build_view(db, sealed, True, items_limit=None)


def read(db, data):
    batch_id = data.get('batch', data.get('batch_id'))
    if batch_id is not None:
        batch_id = identifier(batch_id, 'batch')
        row = db.execute('SELECT * FROM feedback_audit WHERE batch=?', (batch_id,)).fetchone()
        if row is None:
            raise ServiceError(404, 'unknown_audit_batch', 'No sealed feedback audit has this batch identifier')
    else:
        spec = parse_spec(data)
        spec_hash = fingerprint(spec)
        row = db.execute('SELECT * FROM feedback_audit WHERE spec_hash=?', (spec_hash,)).fetchone()
        if row is None:
            raise ServiceError(404, 'audit_not_sealed',
                                'No sealed audit matches this window; call create-feedback-audit first')
    limit = integer(data.get('limit', 100), 'limit', 1, MAX_QUOTA)
    after = integer(data.get('after', 0), 'after', 0)
    segment = data.get('segment')
    if segment is not None:
        segment = identifier(segment, 'segment')
    return build_view(db, row, False, items_limit=limit, after=after, segment=segment)


def list_batches(db, data):
    limit = integer(data.get('limit', 20), 'limit', 1, 100)
    clauses, args = [], []
    if data.get('scope') is not None:
        clauses.append('scope = ?')
        args.append(identifier(data['scope'], 'scope'))
    if data.get('epoch') is not None:
        clauses.append('epoch = ?')
        args.append(integer(data['epoch'], 'epoch', 1))
    sql = ('SELECT batch, scope, epoch, win_from, win_until, sealed_at, quota, mode, '
           'floor_seats, population, sampled FROM feedback_audit')
    if clauses:
        sql += ' WHERE ' + ' AND '.join(clauses)
    sql += ' ORDER BY rowid DESC LIMIT ?'
    args.append(limit)
    return {'batches': [dict(row) for row in db.execute(sql, args).fetchall()]}
