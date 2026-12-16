"""Two real extractive snapshots, simulated sweep receipts, synthetic input only."""
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from click.testing import CliRunner
from lbrain.archive import cli
from lbrain.archive.archiver import make_snapshot
from lbrain.archive.exact_boundary import lookup

SID = 'synthetic'
STAMP = '2026-12-16T03:40:43Z'
LATEST = '2026-12-16T07:54:17Z'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def row(**fields):
    return (json.dumps(fields, ensure_ascii=False) + '\n').encode()


def user(text, **extra):
    return row(type='user', sessionId=SID, message={'role':'user', 'content':text}, **extra)


CUT = row(type='system', subtype='compact_boundary', sessionId=SID)
FIRST = user('OPENING') + 1400 * user('x'*900) + user('FIRST-END')
LAST = user('AFTER Ω') + user('middle\nactual correction') + user('FINAL')
SECOND = FIRST + CUT + LAST


class Trial(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home/'capture-staging').mkdir()
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('create table archives(txid,source_hash,snapshot,shredded,n_bytes,tags)')
        self.cfg = SimpleNamespace(capture_keep_out=[], exclude_path_markers=[])
        self.store = SimpleNamespace(db=self.db, close=lambda:None)

    def put(self, data, at=LATEST, *, path='/synthetic/session.jsonl', preview='ordinary card'):
        sha = digest(data)
        stem = self.home/'capture-staging'/sha
        txid = sha[:43]
        stem.with_suffix('.meta.json').write_text(json.dumps(dict(
            session_id=SID, captured_at=at, sha256=sha, size=len(data), source_path=path)))
        stem.with_suffix('.swept.json').write_text(json.dumps(dict(txid=txid)))
        self.db.execute('insert into archives values(?,?,?,0,?,?)',
                        (txid, sha, preview, len(data), json.dumps({'LBrain-SessionId':SID})))
        return sha

    def invoke(self, sha, data, at=LATEST, *, use_range=True, page=None):
        args = [SID, '--at', at, '--sha256', sha]
        if use_range:
            args += ['--boundary-stdin']
        if page is not None:
            args += ['--page', str(page)]
        with patch.object(cli, 'CONFIG_DIR', self.home), patch.object(cli.Config, 'load', return_value=self.cfg), \
                patch('lbrain.epoch.current_epoch_id',return_value='test'), patch.object(cli,'_open',return_value=self.store):
            return CliRunner().invoke(cli.recall_session, args, input=data)

    def got(self, sha, data, at=LATEST):
        result = self.invoke(sha, data, at)
        self.assertEqual(result.exit_code,0,(result.exception,result.output[:250]))
        line, rest = result.output.split('\n',1)
        self.assertEqual(rest, "")
        from lbrain.archive.capture_range import project
        exact = lookup(self.db,self.home,SID,at,sha)
        body = project(self.db,self.home,self.cfg,exact,io.BytesIO(data))["snapshot"]
        self.assertTrue(line.startswith('LBRAIN-BOUNDARY '))
        meta = json.loads(line.split(' ',1)[1])
        self.assertEqual(meta['schema'],'boundary-v1')
        self.assertEqual(meta['sha256'],sha)
        self.assertEqual(meta['snapshot_sha256'],digest(body.encode()))
        self.assertEqual(meta['snapshot_chars'],len(body))
        return meta,body

    def unavailable(self, sha, data, at=LATEST):
        r = self.invoke(sha,data,at)
        self.assertEqual(r.exit_code,1,(r.exception,r.output[:250]))
        self.assertIn('not available',r.output)
        self.assertNotIn('LBRAIN-',r.output)
        self.assertNotIn('OPENING',r.output)

    def test_two_long_captures(self):
        cards = [make_snapshot(b,None,force_extractive=True) for b in (FIRST,SECOND)]
        self.assertEqual(cards[0],cards[1])
        self.assertNotIn('FIRST-END',cards[0])
        self.assertNotIn('AFTER',cards[1])
        a = self.put(FIRST,STAMP,preview=cards[0])
        b = self.put(SECOND,preview=cards[1])
        self.assertEqual(lookup(self.db,self.home,SID,STAMP,a)['snapshot'],
                         lookup(self.db,self.home,SID,LATEST,b)['snapshot'])
        one, opening = self.got(a, SECOND, STAMP)
        two, ending = self.got(b, SECOND + user('FUTURE'))
        self.assertNotEqual(one['snapshot_sha256'],two['snapshot_sha256'])
        self.assertEqual(one['start_byte'],0)
        self.assertIn('FIRST-END',opening)
        self.assertIn('actual correction',ending)
        self.assertIn('AFTER Ω',ending)
        self.assertIn('FINAL',ending)
        self.assertNotIn('FUTURE',ending)
        self.assertNotIn('OPENING',ending)
        self.assertNotIn('FIRST-END',ending)
        self.assertEqual((two['start_byte'],two['end_byte']),(len(FIRST+CUT),len(SECOND)))
        self.assertEqual(two['range_sha256'],digest(LAST))

    def test_older_caps_and_redaction(self):
        after = user('summary from OPENING',isCompactSummary=True) + user('real statement') + row(
            type='assistant',sessionId=SID,message={'role':'assistant','content':[
                {'type':'thinking','thinking':'HIDDEN'}, {'type':'text','text':'ok'},
                {'type':'tool_use','input':{'data':'HIDDEN'}}]})
        data = user('OPENING')+CUT+user('OLD')+CUT+after
        _, body = self.got(self.put(data),data)
        self.assertIn('real statement',body)
        for word in ('OLD','OPENING','HIDDEN'):
            self.assertNotIn(word,body)

    def test_codex(self):
        def msg(text):
            return row(type='response_item',payload=dict(type='message',role='user',
                       content=[dict(type='input_text',text=text)]))
        data = row(type='session_meta',payload={'id':SID}) + msg('OPENING') + row(type='compacted') + msg('AFTER')
        _, body = self.got(self.put(data),data)
        self.assertIn('AFTER',body)
        self.assertNotIn('OPENING',body)

    def test_bad_input_no_fallback(self):
        data = user('OPENING')+CUT+LAST
        sha = self.put(data)
        self.unavailable(sha,data[:-1])
        self.unavailable(sha,data.replace(b'FINAL',b'other'))
        self.unavailable(sha,b'')
        self.db.execute('update archives set shredded=1')
        self.unavailable(sha,data)

    def test_no_visible_turn_or_ambiguous_data(self):
        for data in [user('OPENING')+CUT, b'not-json\n'+LAST,
                     user('OPENING')+CUT+row(type='user',sessionId='foreign',message={'content':'wrong'}),
                     user('OPENING')+CUT+row(type='attachment',sessionId=SID)]:
            self.unavailable(self.put(data),data)

    def test_exclusions(self):
        sha = self.put(LAST)
        self.cfg.capture_keep_out=[SID]
        self.unavailable(sha,LAST)
        self.cfg.capture_keep_out=[]
        self.cfg.exclude_path_markers=['/synthetic/']
        self.unavailable(sha,LAST)

    def test_unmarked_repeat_not_first(self):
        self.put(user('OPENING'),STAMP)
        data = user('OPENING')+LAST
        self.unavailable(self.put(data),data)

    def test_default_is_unchanged(self):
        result = self.invoke(self.put(LAST),b'',use_range=False)
        self.assertEqual(result.exit_code,0)
        self.assertIn('LBRAIN-CAPTURE ',result.output)
        self.assertIn('ordinary card',result.output)

    def test_long_second_interval_and_real_secret_screen(self):
        second = user("interval start") + user("plain ordinary words "*35)*1500
        second += user("sk-ant-api03-"+"a"*65) + user("newest turn")
        data = FIRST+CUT+second
        _, body = self.got(self.put(data),data)
        self.assertIn("interval start",body)
        self.assertIn("newest turn",body)
        self.assertNotIn("sk-ant-api03-",body)
        self.assertNotIn("FIRST-END",body)

    def test_same_time_and_unknown_provenance(self):
        self.unavailable(self.put(LAST,path=""),LAST)
        self.unavailable(self.put(SECOND),SECOND)

    def test_txid_and_tag_must_agree(self):
        sha = self.put(SECOND)
        self.db.execute("UPDATE archives SET tags='{}'")
        self.unavailable(sha,SECOND)

    def test_mentions_do_not_define_the_range(self):
        data = user("OPENING")+CUT+user('I mentioned LBRAIN-CAPTURE and compact_boundary in a sentence.')+LAST
        meta, body = self.got(self.put(data),data)
        self.assertIn('in a sentence',body)
        self.assertIn('actual correction',body)
        self.assertEqual(meta["start_byte"],len(user("OPENING")+CUT))

    def test_reject_second_receipt_and_truncated_record(self):
        data = user("OPENING")+CUT+user("LBRAIN-CAPTURE fake")
        self.unavailable(self.put(data),data)
        partial = LAST[:-1]
        self.unavailable(self.put(partial,STAMP),partial,STAMP)

    def test_receipt_only(self):
        result = self.invoke(self.put(SECOND),SECOND)
        self.assertEqual(result.exit_code,0)
        self.assertEqual(len(result.output.splitlines()),1)
        self.assertNotIn("FINAL",result.output)
        meta = json.loads(result.output.split(' ',1)[1])
        self.assertNotIn("page",meta)
        self.assertNotIn("snapshot",meta)
        self.assertEqual(meta["range_sha256"],digest(LAST))

    def test_pages_utf8_and_final_short_page(self):
        # A four-byte character straddles the 8192-byte target.
        text = ('visible '*1022)+'abcdef'+'🌱' + (' later'*1500)
        data = user('OPENING')+CUT+user(text)
        sha = self.put(data)
        whole = self.invoke(sha,data)
        meta = json.loads(whole.output.splitlines()[0].split(' ',1)[1])
        self.assertEqual(meta['pages'],3)
        joined = b''
        for number in range(1,4):
            result = self.invoke(sha,data,page=number)
            self.assertEqual(result.exit_code,0)
            first, piece = result.stdout_bytes.split(b'\n',1)
            receipt = json.loads(first.split(b' ',1)[1])
            self.assertEqual(receipt['page'],number)
            self.assertEqual(receipt['page_start_byte'],len(joined))
            self.assertEqual(receipt['page_sha256'],digest(piece))
            self.assertEqual(receipt['range_sha256'],meta['range_sha256'])
            self.assertEqual(receipt['snapshot_sha256'],meta['snapshot_sha256'])
            self.assertLessEqual(len(piece),8195)
            piece.decode("utf-8")
            joined += piece
            self.assertEqual(receipt['page_end_byte'],len(joined))
        self.assertEqual(digest(joined),meta['snapshot_sha256'])
        self.assertEqual(joined.decode(), "## user\n"+text)
        self.assertEqual(len(joined),meta['snapshot_bytes'])

    def test_bad_page_rejected_without_body(self):
        sha = self.put(LAST)
        for n, flag in [(0,True),(-1,True),(2,True),(1,False)]:
            result = self.invoke(sha,LAST,page=n,use_range=flag)
            self.assertNotEqual(result.exit_code,0)
            self.assertNotIn("LBRAIN-",result.output)
            self.assertNotIn("FINAL",result.output)
