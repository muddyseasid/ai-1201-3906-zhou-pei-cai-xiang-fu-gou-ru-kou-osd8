from dataclasses import replace

from harvestlane.cohort_routing.service import distribution
from harvestlane.model import Candidate, Request, record
from tests.fixture import Base, QUERY, REGISTRY, SAMPLE


class TestSignal(Base):
    def setUp(self):
        super().setUp()
        self.publish()
        self.snapshot = self.desk.catalog.read()
        self.query = Request.parse(QUERY)
        self.hit = Candidate('first', record(SAMPLE), 1.0)

    def decision(self, row=None, request=None, stats=None):
        item = self.hit if row is None else replace(self.hit, row=record(row))
        return distribution(self.snapshot, request or self.query, [item], stats or {})

    def test_provenance_count_is_exact(self):
        _, results, info = self.decision()
        self.assertEqual(info.count, 1)
        self.assertEqual(sum(info.origins.values()), 1)
        self.assertEqual(info.mass, round(results[0].signal, 7))

    def test_empty_pool_keeps_finite_mass(self):
        _, entries, summary = distribution(self.snapshot, self.query, [], {})
        self.assertEqual(entries, [])
        self.assertEqual(summary.mass, 0)
        self.assertEqual(summary.fallback, 0)

    def test_bad_signals_leave_usable_candidate(self):
        _, rows, summary = self.decision(SAMPLE | {'attributes': {}})
        self.assertGreater(rows[0].signal, 0)
        self.assertEqual(summary.count, 1)

    def test_candidate_invariance_in_mixed_batch(self):  # TRAP-53
        _, alone, _ = self.decision()
        second = replace(self.hit, key='others', relevance=0.1, row=record(SAMPLE | {'attributes': {}}))
        _, batch, _ = distribution(self.snapshot, self.query, [second, self.hit], {})
        self.assertEqual(alone[0], batch[1])

    def test_circuit_ignores_future_outcomes(self):  # TRAP-42

        desk = self.desk
        entry = desk.find(QUERY)
        self.assertEqual(entry['experiment'], 'renewal')
        payload = {'event':'observed-fail','run':entry['run'],'epoch':entry['epoch'],'at':12050,'failed':True}
        desk.receipts.record_outcome(payload)
        early = desk.find(QUERY | {'request_id':'early', 'at':12049})
        late = desk.find(QUERY | {'request_id':'late', 'at':12051})
        self.assertEqual(early['route'], entry['route'])
        self.assertEqual(late['route'], 'standard')
        self.assertEqual(late['route_reason'], 'CIRCUIT_OPEN')
        self.assertEqual(late['experiment'], 'renewal')

    def test_exclusive_experiment_selection(self):  # TRAP-19
        cohort, _, _ = self.decision()
        self.assertTrue(cohort.lane.startswith('renewal.'))
        self.assertIn(cohort.lane, {'renewal.pilot','renewal.control'})
        self.assertEqual(self.decision(request=replace(self.query, at=12100))[0].bucket, cohort.bucket)


class TestFallback(Base):
    def setUp(self):
        super().setUp()
        self.publish()
        self.snapshot = self.desk.catalog.read()

    def item(self, key, group='weekly', lanes=None, at=12051):
        row = record({'key':key,'title':'蔬菜周箱','group':group,
                      'attributes':{} if lanes is None else {'lanes':lanes}})
        return Candidate(key, row, 1.0)

    def trip(self, lane='renewal'):
        entry = self.desk.find(QUERY)
        payload = {'event':'fail-a','run':entry['run'],'epoch':entry['epoch'],
                   'at':12045,'failed':True}
        self.desk.receipts.record_outcome(payload)

    def route(self, pool, at=12051):
        from harvestlane.cohort_routing.service import calibrate, epoch_horizon
        request = Request.parse(QUERY | {'at':at,'request_id':'fallback-'+str(at)})
        horizon = epoch_horizon(self.snapshot, at)
        telemetry = self.desk.receipts.observations(
            self.snapshot.epoch, horizon['first_observation'], horizon['before'])
        return calibrate(self.snapshot, request, pool, telemetry)

    def test_open_circuit_without_lower_supply_stays_on_control(self):
        # Both renewal lanes tripped; the lower-priority banner brings no box.
        self.trip()
        cohort, rows, origins = self.route([self.item('first')])
        self.assertEqual(cohort.lane, 'standard')
        self.assertEqual(cohort.reason, 'CIRCUIT_OPEN')
        self.assertEqual(cohort.experiment, 'renewal')
        self.assertEqual(set(cohort.stopped), {'renewal.pilot','renewal.control'})
        self.assertEqual(origins, {'NOT_EXPERIMENT_SPECIFIC': 1})

    def test_open_circuit_with_lower_supply_routes_to_that_lane(self):
        self.trip()
        cohort, rows, origins = self.route([self.item('banner-box', lanes=['banner.pilot'])])
        self.assertEqual(cohort.lane, 'banner.pilot')
        self.assertEqual(cohort.reason, 'CIRCUIT_FALLBACK')
        self.assertEqual(cohort.experiment, 'banner')
        self.assertEqual(origins, {'ASSIGNED_LANE': 1})

    def test_breached_experiment_box_never_enters_the_fallback_sample(self):
        self.trip()
        pool = [self.item('banner-box', lanes=['banner.pilot']),
                self.item('leaked', lanes=['renewal.pilot']),
                self.item('leaked-control', lanes=['renewal.control'])]
        cohort, rows, origins = self.route(pool)
        self.assertEqual(cohort.lane, 'banner.pilot')
        leaked = [row for row in rows if row.key.startswith('leaked')]
        self.assertEqual([row.signal for row in leaked], [0.0, 0.0])
        self.assertEqual(origins['STOPPED_LANE'], 2)
        self.assertEqual(len(rows), 3)

    def test_failed_lane_stops_whole_experiment_control_included(self):
        from harvestlane.cohort_routing.allocator import circuit_open, configure
        from harvestlane.cohort_routing.contracts import SignalPolicy
        rule = [r for r in configure(SignalPolicy.parse(self.snapshot.policy)) if r.name=='renewal'][0]
        self.assertFalse(circuit_open({'renewal.pilot':{'total':1,'failed':0}}, rule))
        self.assertTrue(circuit_open({'renewal.pilot':{'total':1,'failed':1},'renewal.control':{'total':0,'failed':0}}, rule))

    def foster(self, key, lane, group='monthly'):
        base = REGISTRY['records'][0]
        return base | {'key':key,'roles':[],'group':group,
                       'attributes':{'lanes':[lane],
                                     'components':[{'kind':'base','quantity':1},
                                                   {'kind':'guide','quantity':1}]}}

    def test_fallback_decision_reports_reason_and_excludes_stopped_boxes(self):
        # End to end through Desk.find with no lower-priority supply: the request
        # falls back to the standard control and the breached box is refused.
        self.desk.catalog.promote(REGISTRY | {'expected_epoch':1,
                                              'records':[self.foster('trial-only','renewal.pilot')]})
        entry = self.desk.find(QUERY | {'request_id':'seed-box'})
        self.desk.receipts.record_outcome({'event':'fail-a','run':entry['run'],'epoch':entry['epoch'],
                                          'at':12050,'failed':True})
        verdict = self.desk.find(QUERY | {'request_id':'fallback-show','at':12051})
        self.assertEqual(verdict['route'], 'standard')
        self.assertEqual(verdict['route_reason'], 'CIRCUIT_OPEN')
        self.assertEqual(verdict['stopped_lanes'], ['renewal.control','renewal.pilot'])
        shown = {item['key'] for item in verdict['items']}
        self.assertNotIn('trial-only', shown)
        self.assertNotIn('private', shown)

    def test_fallback_decision_routes_to_lower_lane_when_it_has_boxes(self):
        self.desk.catalog.promote(REGISTRY | {'expected_epoch':1,
                                              'records':[self.foster('trial-only','renewal.pilot'),
                                                         self.foster('banner-only','banner.pilot')]})
        entry = self.desk.find(QUERY | {'request_id':'seed-box'})
        self.desk.receipts.record_outcome({'event':'fail-a','run':entry['run'],'epoch':entry['epoch'],
                                          'at':12050,'failed':True})
        verdict = self.desk.find(QUERY | {'request_id':'fallback-show','at':12051})
        self.assertEqual(verdict['route'], 'banner.pilot')
        self.assertEqual(verdict['route_reason'], 'CIRCUIT_FALLBACK')
        self.assertEqual(verdict['experiment'], 'banner')
        self.assertEqual(verdict['stopped_lanes'], ['renewal.control','renewal.pilot'])
        shown = {item['key'] for item in verdict['items']}
        self.assertIn('banner-only', shown)
        self.assertNotIn('trial-only', shown)

    def test_discontinued_experiment_boxes_do_not_return_on_fallback(self):
        cohort, rows, origins = self.route(
            [self.item('old', lanes=['renewal.pilot'])], at=17900)
        self.assertEqual(cohort.lane, 'banner.pilot')
        self.assertEqual(cohort.reason, 'ENROLLED')
        self.assertEqual(set(cohort.stopped), {'renewal.pilot','renewal.control'})
        self.assertEqual(rows[0].signal, 0.0)
        self.assertEqual(origins, {'STOPPED_LANE': 1})
