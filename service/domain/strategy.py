"""Decision inputs, operator previews, and the service-specific policy."""
import unicodedata
from .editions import identifier, identifiers, integer, switch


def text(value, label, limit=120):
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text')
    clean = ' '.join(unicodedata.normalize('NFKC', value).strip().casefold().split())
    if not 1 <= len(clean) <= limit:
        raise ValueError(f'{label} must contain 1–{limit} characters')
    return clean


def integer_field(record, key, maximum, minimum=0):
    return integer(record[key], key, minimum, maximum)


def window(data):
    start = integer_field(data, 'from', 86400)
    end = integer_field(data, 'until', 86400)
    if start >= end:
        raise ValueError('until must follow from')
    return start, end


def settings(data):
    return {'holdout_bp': integer(data.get('holdout_bp', 0), 'holdout_bp', 0, 10000),
            'min_sample': integer(data.get('min_sample', 3), 'min_sample', 1, 500),
            'budget': integer(data.get('budget', 180), 'budget', 1, 3600),
            'scope_floor': integer(data.get('scope_floor', 2), 'scope_floor', 1, 30)}


def assignment_key(request):
    ctx = request['input']
    return request['scope'] + ':' + ctx.get('subject', request['receipt'])


def segment(request):
    return request['segment']


def lease(request, assignment, current):
    return None


def choice(key, score, reason, **details):
    return {'key': key, 'score': round(score, 5), 'reason': reason, **details}


def score_order(options):
    return sorted(options, key=lambda row: (-row['score'], row['key']))


def key_and_label(data):
    return {'key': identifier(data['key'], 'key'), 'label': text(data['label'], 'label')}


def preview(data):
    """Compare inputs without recording real exposures or traffic leases."""
    context_values = context(data['context'])
    options = data['entries']
    if not isinstance(options, list) or not 1 <= len(options) <= 40:
        raise ValueError('entries must contain 1–40 candidate objects')
    candidates, observation_states = {}, {}
    for item in options:
        if not isinstance(item, dict):
            raise ValueError('Each entry must be an object')
        normalized = option(item)
        key = normalized['key']
        if key in candidates:
            raise ValueError('Candidate key is duplicated')
        candidates[key] = normalized
        proposed = item.get('frame')
        if proposed is None:
            observation_states[key] = {'state': 'missing', 'values': {}}
            continue
        if not isinstance(proposed, dict) or not isinstance(proposed.get('payload'), dict):
            raise ValueError('A frame needs a schema version and payload')
        schema = integer(proposed['schema'], 'schema', 1, 99)
        try:
            values = observation(schema, proposed['payload'])
        except (KeyError, TypeError, ValueError):
            observation_states[key] = {'state': 'invalid', 'values': {}}
        else:
            observation_states[key] = {'state': 'fresh', 'values': values, 'schema': schema}
    baseline = identifier(data['baseline'], 'baseline')
    if baseline not in candidates:
        raise ValueError('baseline must identify a candidate')
    config = {'settings': settings(data), 'baseline': baseline, 'entries': candidates}
    order = select(config, context_values, observation_states, {}, integer(data.get('bucket', 0), 'bucket', 0, 9999))
    return {'results': order, 'missing': sorted(set(candidates) - {item['key'] for item in order}),
            'states': {key: frame['state'] for key, frame in observation_states.items()}}


LABELS = ('announcement_read', 'announcement_delayed')
WINDOW = 100
SHADOW = False
ACTIONS = dict(stage='stage-scoreboard-program', publish='activate-scoreboard-program', bind='bind-display-controller',
               observe='ingest-scoreboard-frame', decide='choose-announcement-output', feedback='record-announcement-result')


def option(data):
    return {**key_and_label(data), 'channels': identifiers(data['channels'], 'channels'),
            'height': integer_field(data, 'height', 250, 12), 'caption_columns': integer_field(data, 'caption_columns', 200, 10),
            'audio': switch(data['audio'], 'audio'), 'manual': switch(data['manual'], 'manual'),
            'static_brightness': integer_field(data, 'static_brightness', 6000, 1)}


def observation(schema, data):
    if schema == 1:
        return {'online': switch(data['connected'], 'connected'), 'brightness': integer_field(data, 'nits', 6000),
                'audio_lag_ms': None, 'frame_age_ms': None, 'verified_cues': []}
    if schema != 2:
        raise ValueError('Unsupported controller version')
    return {'online': switch(data['playable'], 'playable'), 'brightness': integer_field(data, 'measured_nits', 6000),
            'audio_lag_ms': integer_field(data, 'audio_sync_ms', 10000), 'frame_age_ms': integer_field(data, 'frame_age_ms', 30000),
            'verified_cues': identifiers(data['cues'], 'cues')}


def context(data):
    return {'segment': identifier(data['discipline'], 'discipline'), 'channel': identifier(data['channel'], 'channel'),
            'reading_distance': integer_field(data,'reading_distance',100,3), 'entries': integer_field(data,'entries',25,1),
            'requires_audio': switch(data['requires_audio'],'requires_audio'), 'min_nits': integer_field(data,'min_nits',6000),
            'max_lag': integer_field(data,'max_lag_ms',5000), 'cue': identifier(data['cue'],'cue')}


def suitability(item, state, ask):
    if ask['channel'] not in item['channels'] or item['height'] < ask['reading_distance'] * 2:
        return None
    if ask['requires_audio'] and not item['audio']:
        return None
    capacity = item['caption_columns'] // max(6, ask['reading_distance'] // 4)
    if capacity < ask['entries'] or state['state'] == 'disabled':
        return None
    if state['state'] != 'fresh':
        if not item['manual'] or item['static_brightness'] < ask['min_nits']:
            return None
        return (10, 'manual_' + state['state'], capacity)
    live = state['values']
    if not live['online'] or live['brightness'] < ask['min_nits']:
        return None
    if live['frame_age_ms'] is None:
        return (20, 'manual_legacy', capacity) if item['manual'] else None
    if live['frame_age_ms'] > 1500 or ask['cue'] not in live['verified_cues']:
        return None
    if ask['requires_audio'] and live['audio_lag_ms'] > ask['max_lag']:
        return None
    return (100 - live['frame_age_ms'] / 100, 'verified_frame', capacity)


def select(active, ask, sources, history, bucket):
    results = []
    for key, config in active['entries'].items():
        evaluated = suitability(config, sources[key], ask)
        if evaluated is None:
            continue
        strength, reason, capacity = evaluated
        results.append(choice(key, strength + min(capacity - ask['entries'], 8) / 8, reason,
                              caption_entries=capacity, label=config['label']))
    return score_order(results)
