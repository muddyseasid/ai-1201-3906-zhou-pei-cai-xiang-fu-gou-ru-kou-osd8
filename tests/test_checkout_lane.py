from dataclasses import replace

from harvestlane.cohort_routing.contracts import Cohort
from harvestlane.checkout_lane.service import choose_with_metrics
from harvestlane.model import Candidate, Request, record
from tests.fixture import Base, QUERY, SAMPLE


class TestSelection(Base):
    def setUp(self):
        super().setUp()
        self.publish()
        self.snapshot = self.desk.catalog.read()
        self.request = Request.parse(QUERY)
        row = record(SAMPLE)
        self.hit = Candidate(row['key'], row, 1.0, ({'type':'passage','begin':0,'end':len(row['body']),'match':1.0},))

    def select(self, hits, request=None, state=None):
        return choose_with_metrics(state or self.snapshot, request or self.request, Cohort(), hits)

    def test_empty_pool_has_zero_coverage_without_division(self):
        result = self.select([])
        self.assertEqual(result['status'], 'no_match')
        self.assertIsNone(result['selection_metrics']['mean_score'])
        self.assertEqual(result['selection_metrics']['eligible'], 0)

    def test_zero_feature_never_escapes_selection(self):
        response = self.select([replace(self.hit, signal=0.0)])
        self.assertEqual(response['items'], [])
        self.assertEqual(response['below_floor'], 1)

    def test_selection_reports_actual_rows(self):
        out = self.select([self.hit])
        self.assertEqual([item['key'] for item in out['items']], ['first'])
        self.assertEqual(out['selection_metrics']['shown'], 1)
        self.assertEqual(out['selection_metrics']['mean_score'], 1.0)

    def test_selected_rows_do_not_expose_private_attributes(self):
        row = self.hit.row | {'attributes': {'internal_reference':'HIDDEN_TOKEN', 'entity':'xyz'}}
        clean = self.select([replace(self.hit, row=row)])
        self.assertNotIn('HIDDEN_TOKEN', repr(clean))
        self.assertNotIn('attributes', clean['items'][0])

    def test_largest_remainders_conserve_available_slots(self):
        from harvestlane.checkout_lane.quota import apportion
        self.assertEqual(apportion({'a':3,'b':2,'c':1},7), {'a':4,'b':2,'c':1})
        self.assertEqual(apportion({'z':1,'a':1},1), {'z':0,'a':1})
        self.assertEqual(apportion({}, 0), {})

    def test_redistribution_materializes_requested_slots(self):
        crowd = [replace(self.hit, key='hit-'+str(i), row=self.hit.row | {'group':'other'}) for i in range(3)]
        output = self.select([self.hit, *crowd], request=replace(self.request,limit=3))
        self.assertEqual(sum(output['allocation'].values()),3)
        self.assertEqual(sum(output['planned_allocation'].values()),3)
        self.assertEqual(output['unused_slots'],0)


class TestQuota(Base):
    def setUp(self):
        super().setUp()
        self.publish()
        self.snapshot = self.desk.catalog.read()
        self.request = Request.parse(QUERY)
        self.row = record(SAMPLE)

    def pool(self, group, count):
        return [Candidate(f'{group}-{i}', self.row | {'group':group}, 1.0) for i in range(count)]

    def output(self, hits, redistribute=False, limit=4):
        policy = dict(self.snapshot.policy)
        policy['selection'] = dict(policy['selection'], weights={'weekly':3,'monthly':2},
                                   redistribute=redistribute, max_per_group=10)
        return choose_with_metrics(replace(self.snapshot, policy=policy),
                                   replace(self.request, limit=limit), Cohort(), hits)

    def test_empty_group_keeps_its_quota_when_redistribution_off(self):
        # monthly is weighted but has no box; its share may not move to weekly.
        out = self.output(self.pool('weekly', 10), redistribute=False)
        self.assertEqual(out['planned_allocation'], {'weekly':2,'monthly':2})
        self.assertEqual(out['allocation']['weekly'], 2)
        self.assertEqual(out['allocation']['monthly'], 0)
        self.assertEqual(out['unused_slots'], 2)
        self.assertEqual(len(out['items']), 2)

    def test_empty_group_gap_is_left_open_even_when_neighbour_can_fill(self):
        # weekly has more boxes than its own quota, but must not absorb monthly's.
        out = self.output(self.pool('weekly', 10), redistribute=False, limit=6)
        self.assertEqual(out['planned_allocation'], {'weekly':4,'monthly':2})
        self.assertEqual(out['allocation'], {'weekly':4,'monthly':0})
        self.assertEqual(out['unused_slots'], 2)

    def test_explicit_redistribution_reclaims_vacant_quota(self):
        out = self.output(self.pool('weekly', 10), redistribute=True)
        self.assertEqual(out['allocation']['weekly'], 4)
        self.assertEqual(out['unused_slots'], 0)
        trace = {line['group']:line for line in out['slot_trace']}
        self.assertEqual(trace['monthly']['decision'], 'short')
        self.assertEqual(out['totals']['redistributed_entries'], 2)
