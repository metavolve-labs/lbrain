"""No home, model, network, service, archive extra or keys required."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
import importlib.util

BASE = Path(__file__).resolve().parents[1]/'lbrain/archive'
SID = '12345678-1111-2222-3333-444444444444'
OTHER = '12345678-9999-2222-3333-444444444444'
AT = '2026-12-16T03:43:00Z'
OLD = '2026-07-12T00:00:00Z'


class Capture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        (self.home/'capture-staging').mkdir()
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('create table archives(txid, source_hash, snapshot, shredded)')
        self.put('1', SID, OLD)
        self.put('2', OTHER, AT)
        self.hash = self.put('3', SID, AT)

    def put(self, key, sid, at):
        stem = self.home/'capture-staging'/key
        digest = hashlib.sha256(key.encode()).hexdigest()
        stem.with_suffix('.meta.json').write_text(json.dumps(dict(session_id=sid, captured_at=at, sha256=digest)))
        stem.with_suffix('.swept.json').write_text(json.dumps(dict(txid=key)))
        self.db.execute("insert into archives values(?,?,?,0)", (key,digest,'similar subject '+key))
        return digest

    def find(self, sid=SID, at=AT):
        self.assertIn('recall-session', (BASE/'cli.py').read_text())
        spec = importlib.util.spec_from_file_location('exact_boundary', BASE/'exact_boundary.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.lookup(self.db, self.home, sid, at, self.hash)

    def test_correct_session_and_cut(self):
        self.assertEqual(self.find()['snapshot'], 'similar subject 3')

    def test_no_prefix_or_other_session(self):
        self.assertIsNone(self.find(SID[:8]))
        self.assertIsNone(self.find(OTHER))

    def test_same_time_disambiguated(self):
        self.put('4', SID, AT)
        self.assertEqual(self.find()['txid'], '3')

    def test_older_only_or_unindexed(self):
        self.db.execute("delete from archives where txid='3'")
        self.assertIsNone(self.find())

    def test_wrong_time(self):
        self.assertIsNone(self.find(at=OLD))

    def test_empty_or_shredded(self):
        for update in ["snapshot='  '", "snapshot='ok', shredded=1", "shredded=0,source_hash='other'"]:
            self.db.execute("update archives set "+update+" where txid='3'")
            self.assertIsNone(self.find())

    def test_no_receipt(self):
        (self.home/'capture-staging/3.swept.json').write_text('{}')
        self.assertIsNone(self.find())

    def test_large_record(self):
        record = self.find()
        body = "A message\nΩ"*12000
        record["snapshot"] = body
        spec = importlib.util.spec_from_file_location('exact_boundary', BASE/'exact_boundary.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        first, text = module.render(record).split("\n",1)
        self.assertTrue(first.startswith("LBRAIN-CAPTURE "))
        self.assertLess(len(first),1000)
        metadata = json.loads(first.split(" ",1)[1])
        self.assertNotIn("snapshot",metadata)
        self.assertEqual(metadata["snapshot_sha256"],hashlib.sha256(body.encode()).hexdigest())
        self.assertEqual(metadata["snapshot_chars"],len(body))
        self.assertEqual(text,body)
        self.assertEqual(metadata["txid"],"3")
        self.assertIn("click.echo(render(result)", (BASE/"cli.py").read_text())
