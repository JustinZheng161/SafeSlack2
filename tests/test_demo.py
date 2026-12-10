from contextlib import closing
import copy
import http.client
import json
import pathlib
import threading
import unittest

from demo_intake import SAMPLES
from run import Handler
from http.server import ThreadingHTTPServer
from safeslack.ai import rule_extract, to_donation, validate
from safeslack.bench import NAMES

ROOT = pathlib.Path(__file__).resolve().parents[1]

def post(port, data):
    with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=30)) as req:
        req.request('POST', '/solve', body=json.dumps(data), headers={'Content-Type': 'application/json'})
        resp = req.getresponse()
        return resp.status, json.loads(resp.read())

class DemoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]
        cls.payload = json.loads((ROOT / 'samples/demo.json').read_text())

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_local_solve_compares_seven_and_excludes_pending(self):
        code, body = post(self.port, self.payload)
        self.assertEqual(code, 200, body)
        scene = body['scenario']
        self.assertEqual(tuple(scene['algos']), NAMES)
        self.assertEqual(scene['meta']['n_unconfirmed'], 1)
        for algo in scene['algos'].values():
            self.assertEqual(algo['violations'], 0)
            self.assertTrue(all(a['i'] != 'D03' for a in algo['plan']))
            self.assertLessEqual(algo['metrics']['frozen_15'], algo['metrics']['delivered'])
        self.assertEqual(scene['algos']['SafeSlack']['metrics']['delivered'], 55)

    def test_requires_an_explicit_boolean_confirmation(self):
        invalid = copy.deepcopy(self.payload)
        invalid['donations'][2]['confirmed'] = 'false'
        code, body = post(self.port, invalid)
        self.assertEqual(code, 400)
        self.assertIn('confirmed', body['field'])

    def test_intake_never_confirms_and_ambiguous_deadline_is_blank(self):
        a = rule_extract(SAMPLES['ambiguous'])
        self.assertIsNone(a['handoff_deadline'])
        self.assertTrue(a['ambiguous_time'])
        self.assertTrue(a['needs_confirmation'])
        b = rule_extract(SAMPLES['explicit'])
        self.assertEqual(validate(b), [])
        self.assertFalse(to_donation(b, 'DEMO', loc='P0', day_start='08:00').confirmed)

    def test_does_not_serve_project_source(self):
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)) as req:
            req.request('GET', '/request_schema.py')
            response = req.getresponse()
            self.assertEqual(response.status, 404)

if __name__ == '__main__':
    unittest.main()
