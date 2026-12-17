import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lts_mcp.server import dispatch_rpc


class ScienceTopicLookupTest(unittest.TestCase):
    def test_science_query_matches_subject_tags(self):
        rows = [
            {'id': 'couette', 'title': 'Couette flow', 'statement': 'An exact Reynolds number.',
             'fields': ['Fluid Dynamics', 'Nonlinear Dynamics & Chaos']},
            {'id': 'vortices', 'title': 'Eight point vortices', 'fields': ['Fluid Dynamics']},
            {'id': 'no-tags', 'title': 'A different question'},
            {'id': 'not-list', 'fields': 'Fluid Dynamics'},
            {'id': 'not-text', 'fields': [None, 42]},
        ]
        cases = [
            ('  FLUID dynamics ', 1, ['couette'], 2),
            ('chaos', 20, ['couette'], 1),
            ('exact Reynolds', 20, ['couette'], 1),
            ('vortices', 20, ['vortices'], 1),
            ('nonsuch', 20, [], 0),
            ('none', 20, [], 0),
            ('', 20, [p['id'] for p in rows], len(rows)),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for query, limit, ids, count in cases:
                with self.subTest(query=query), patch(
                    'lts_mcp.server.http_get_json', return_value={'count': len(rows), 'problems': rows},
                ) as get_json:
                    response = dispatch_rpc({
                        'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                        'params': {'name': 'lts_science_problems',
                                   'arguments': {'domain': 'physics', 'query': query, 'limit': limit}},
                    }, folder / 'corpus.sqlite', folder, site='https://lefttosolve.com')
                    result = json.loads(response['result']['content'][0]['text'])
                    self.assertEqual([p['id'] for p in result['items']], ids)
                    self.assertEqual(result['matched'], count)
                    self.assertEqual(result['total'], len(rows))
                    get_json.assert_called_once_with('https://lefttosolve.com/api/physics', timeout=10.0)
