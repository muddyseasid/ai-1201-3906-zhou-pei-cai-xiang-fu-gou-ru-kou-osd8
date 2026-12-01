from dataclasses import dataclass
from hashlib import blake2s

from ..model import Conflict, ContractError, identifier, integer, mapping, number, sequence
from .contracts import Cohort


@dataclass(frozen=True)
class Experiment:
    name: str
    priority: int
    traffic: int
    started: int
    ends: int
    minimum: int
    alarm_rate: float


def configure(policy):
    rule = sequence(policy.source.get('experiments', []), 'experiments', 12)
    result = []
    names = set()
    for raw in rule:
        entry = mapping(raw, 'experiment')
        name = identifier(entry.get('name'), 'experiment name')
        begin = integer(entry.get('starts', 0), 'start')
        end = integer(entry.get('ends', 2**53-1), 'end')
        if begin >= end or name in names or name == 'standard':
            raise Conflict('EXPERIMENT_CONFIG_CONFLICT')
        names.add(name)
        result.append(Experiment(name, integer(entry.get('priority', 0), 'priority', 0, 200),
                                 integer(entry.get('traffic', 0), 'traffic', 0, 10000), begin, end,
                                 integer(entry.get('minimum', 8), 'minimum', 1, 1000),
                                 number(entry.get('alarm_rate', .3), 'alarm rate', .01, 1)))
    return tuple(sorted(result, key=lambda rule: (-rule.priority, rule.name)))


def bucket(scope, subject):
    digest = blake2s(f'{scope}\x00{subject}'.encode(), digest_size=8).digest()
    return int.from_bytes(digest, 'big') * 10000 // (2**64)


def seen_types(entry):
    choices = entry.get('lanes', [])
    if not isinstance(choices,list):
        return None
    supported = set()
    for name in choices:
        if not isinstance(name,str) or not name or len(name)>100:
            return None
        supported.add(name)
    return supported


def experiment_lanes(rule):
    return {rule.name + '.pilot', rule.name + '.control'}


def lane_supply(boxes, lane):
    # Only a box that declares this lane can carry the fallback sample.
    # Generic boxes are served by every route and cannot justify one.
    for candidate in boxes:
        allowed = seen_types(candidate.row['attributes'])
        if allowed and lane in allowed:
            return True
    return False


def experiment_outcome(observations, rule, lane):
    outcome = observations.get(lane, {})
    total = outcome.get('total', 0)
    failed = outcome.get('failed', 0)
    return total, failed


def circuit_open(observations, rule):
    # The alarm belongs to the experiment, not one channel: a failing pilot
    # lane must stop the whole experiment, control lane included.
    total = failed = 0
    for lane in experiment_lanes(rule):
        seen, bad = experiment_outcome(observations, rule, lane)
        total += seen
        failed += bad
    return total >= rule.minimum and failed/total >= rule.alarm_rate


def pick_route(request, observations, limits, boxes=()):
    stopped = set()
    opened = None
    opened_cell = None
    for rule in limits:
        lanes = experiment_lanes(rule)
        if request.at >= rule.ends:
            # A discontinued experiment never serves again; its boxes are closed too.
            stopped |= lanes
            continue
        if request.at < rule.started:
            continue
        cell = bucket(rule.name, request.actor)
        if cell >= rule.traffic:
            continue
        lane = rule.name + ('.pilot' if bucket(rule.name+'.assignment', request.actor) < 5000 else '.control')
        if circuit_open(observations, rule):
            # The whole experiment stops; its boxes must not leak into a later sample.
            stopped |= lanes
            if opened is None:
                opened, opened_cell = rule, cell
            continue
        if opened is not None:
            # A lower-priority experiment may absorb the supply, but only when it
            # actually brings boxes of its own; otherwise fall back to the control.
            if lane_supply(boxes, lane):
                return Cohort(lane, rule.name, 'CIRCUIT_FALLBACK', cell, tuple(sorted(stopped)))
            continue
        return Cohort(lane, rule.name, 'ENROLLED', cell, tuple(sorted(stopped)))
    if opened is not None:
        return Cohort('standard', opened.name, 'CIRCUIT_OPEN', opened_cell, tuple(sorted(stopped)))
    return Cohort('standard', '', 'DEFAULT_ROUTE', None, tuple(sorted(stopped)))


def weight(row, request, cohort, policy, limits):
    allowed = seen_types(row['attributes'])
    if allowed is None:
        return 0.0, 'BAD_LANE_DECLARATION'
    if not allowed:
        return policy.baseline, 'NOT_EXPERIMENT_SPECIFIC'
    if cohort.stopped and set(cohort.stopped).intersection(allowed):
        return 0.0, 'STOPPED_LANE'
    return (1.12, 'ASSIGNED_LANE') if cohort.lane in allowed else (0.0, 'LANE_MISMATCH')
