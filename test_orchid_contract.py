import copy
import unittest

import orchid_contract as contract


class OrchidContractTests(unittest.TestCase):
    def test_generic_products_share_contract_and_preserve_source_text(self):
        for product in ('prism', 'image-inspector'):
            descriptor = {'product_id': product, 'product_version': '0.0.1', 'orchid_contract_version': 1,
                          'display_name': product, 'theme': 'light', 'screens': [
                              {'screen_id': 'overview', 'label': 'Overview', 'slot': 'records'}], 'actions': []}
            self.assertEqual(contract.product_descriptor(descriptor), descriptor)
            snapshot = contract.snapshot({'product_id': product, 'object_type': 'record', 'object_id': 'one'},
                                         1, 100, {'source': '<script>alert(1)</script>', 'token_usage': 15, 'author': 'me'})
            self.assertEqual(snapshot['data']['source'], '<script>alert(1)</script>')

    def test_action_schema_revision_and_product_fences(self):
        actions = {'rename': {'available': True, 'mutating': True, 'parameter_schema': {
            'type': 'object', 'properties': {'name': {'type': 'string', 'minLength': 1}}, 'required': ['name']}}}
        request = {'request_id': 'r1', 'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': 'p1'},
                   'action_id': 'rename', 'params': {'name': 'Next'}, 'expected_revision': 2}
        self.assertEqual(contract.action_request(request, actions, product_id='prism', current_revision=2), request)
        for field, value in (('action_id', 'shell'), ('expected_revision', True), ('expected_revision', 1),
                             ('params', {'name': 'Next', 'shell': 'touch /tmp/unexpected'})):
            bad = {**request, field: value}
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                contract.action_request(bad, actions, product_id='prism', current_revision=2)
        bad = copy.deepcopy(request)
        bad['ref']['product_id'] = 'another'
        with self.assertRaises(ValueError):
            contract.action_request(bad, actions, product_id='prism', current_revision=2)

    def test_private_nonfinite_oversized_and_deep_payloads_rejected(self):
        nested = []
        for _ in range(50):
            nested = [nested]
        for data in ({'access_token': 'secret'}, {'nested': [{'Authorization': 'private'}]},
                     {'value': float('nan')}, {'value': 'x' * contract.MAX_BYTES}, nested):
            with self.subTest(kind=type(data)), self.assertRaises(ValueError):
                contract.json_value(data)
        self.assertEqual(contract.json_value({'owner_token': 'private'}, public=False), {'owner_token': 'private'})

    def test_result_states_are_distinct(self):
        for state in ('accepted', 'completed', 'rejected', 'unknown'):
            self.assertEqual(contract.action_result(state, 2, 'op-1')['status'], state)
        with self.assertRaises(ValueError):
            contract.action_result('running', 2)


if __name__ == '__main__':
    unittest.main()
