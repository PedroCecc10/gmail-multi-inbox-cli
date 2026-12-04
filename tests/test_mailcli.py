"""Tests for the mail CLI against a fake Gmail API. Run:  python3 -m unittest discover -s tests"""
import base64
import contextlib
import email
import email.policy
import io
import json
import os
import pathlib
import stat
import tempfile
import time
import unittest
from unittest import mock

import fake_gmail
import gmail_api
import mailcli
import messages


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {'MAIL_CLI_HOME': self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        gmail_api.save_inboxes({'work': 'work@example.com', 'personal': 'personal@example.com',
                                'shared': 'shared@example.com'})
        for name, scopes in (('work', [gmail_api.READ_SCOPE, gmail_api.DRAFT_SCOPE]),
                             ('personal', [gmail_api.READ_SCOPE]), ('shared', [gmail_api.READ_SCOPE])):
            gmail_api.write_private(gmail_api.token_path(name), {
                'scopes': scopes, 'refresh_token': 'fake-refresh-' + name,
                'access_token': 'fake-access-' + name, 'expires_at': time.time() + 3600})
        self.calls = []
        store = fake_gmail.sample_mailboxes()
        self.fakes = {n: fake_gmail.FakeGmail(n, store, self.calls) for n in store}
        patch = mock.patch.object(mailcli, 'client_for', side_effect=lambda n: self.fakes[n])
        patch.start()
        self.addCleanup(patch.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mailcli.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class SearchAndRead(CliTestCase):
    def test_search_all_inboxes_merges_and_sorts_newest_first(self):
        code, out, _ = self.run_cli('--inbox', 'all', 'search', 'from:mira', '--json')
        self.assertEqual(code, 0)
        rows = json.loads(out)
        self.assertEqual([(r['inbox'], r['threadId']) for r in rows], [('work', 't-w1'), ('personal', 't-p1')])
        self.assertTrue(rows[0]['unread'])
        self.assertEqual(rows[0]['messages'], 3)
        queries = {c[0]: c[3]['q'] for c in self.calls if c[2] == 'threads'}
        self.assertEqual(queries, {'work': 'from:mira', 'personal': 'from:mira', 'shared': 'from:mira'})

    def test_search_text_output_tags_inbox_when_several(self):
        code, out, _ = self.run_cli('search', 'from:mira', '--inbox', 'all')
        self.assertEqual(code, 0)
        self.assertIn('[work] t-w1', out)
        self.assertIn('[personal] t-p1', out)
        self.assertIn('2 thread(s)', out)

    def test_list_unread(self):
        code, out, _ = self.run_cli('--inbox', 'work', 'list', '--unread', '--json')
        self.assertEqual(code, 0)
        self.assertEqual([r['threadId'] for r in json.loads(out)], ['t-w1'])

    def test_read_converts_html_and_keeps_links(self):
        code, out, _ = self.run_cli('--inbox', 'work', 'read', 't-w2')
        self.assertEqual(code, 0)
        self.assertIn('Room 4 is booked.', out)
        self.assertIn('here <https://example.com/rooms/4>', out)
        self.assertNotIn('<style>', out)

    def test_read_falls_back_to_message_id(self):
        code, out, _ = self.run_cli('--inbox', 'shared', 'read', 'm-s1a')
        self.assertEqual(code, 0)
        self.assertIn('Could you resend the invoice?', out)

    def test_read_last_only(self):
        code, out, _ = self.run_cli('--inbox', 'work', 'read', 't-w1', '--last', '1', '--json')
        msgs = json.loads(out)['messages']
        self.assertEqual([m['id'] for m in msgs], ['m-w1c'])

    def test_read_needs_exactly_one_inbox(self):
        code, _, err = self.run_cli('--inbox', 'all', 'read', 't-w1')
        self.assertEqual(code, 1)
        self.assertIn('needs one inbox', err)

    def test_unknown_inbox(self):
        code, _, err = self.run_cli('--inbox', 'nope', 'search', 'x')
        self.assertEqual(code, 1)
        self.assertIn('Unknown inbox', err)

    def test_wrong_inbox_id_is_reported(self):
        code, _, err = self.run_cli('--inbox', 'personal', 'read', 't-w1')
        self.assertEqual(code, 1)
        self.assertIn('Not found', err)


class Drafts(CliTestCase):
    def saved_draft(self):
        posts = [c for c in self.calls if c[1] == 'POST']
        self.assertEqual(len(posts), 1)
        payload = posts[0][4]['message']
        raw = base64.urlsafe_b64decode(payload['raw'])
        return payload, email.message_from_bytes(raw, policy=email.policy.default)

    def test_reply_is_threaded_and_addressed_to_the_other_side(self):
        code, out, _ = self.run_cli('--inbox', 'work', 'draft', 'reply', 't-w1', '--body', 'Section 2 looks good.')
        self.assertEqual(code, 0)
        self.assertIn('NOT sent', out)
        payload, msg = self.saved_draft()
        self.assertEqual(payload['threadId'], 't-w1')
        self.assertEqual(msg['To'], 'Mira Okafor <mira@example.com>')
        self.assertIsNone(msg['Cc'])
        self.assertEqual(msg['Subject'], 'Re: Quarterly report')
        self.assertEqual(msg['In-Reply-To'], '<m-w1c@mail.example.com>')
        text = msg.get_body(('plain',)).get_content()
        self.assertTrue(text.startswith('Section 2 looks good.'))
        self.assertIn('> Any comments on section 2?', text)

    def test_reply_all_puts_others_in_cc_but_not_me(self):
        self.run_cli('--inbox', 'work', 'draft', 'reply', 't-w1', '--all', '--no-quote', '--body', 'Thanks both.')
        _, msg = self.saved_draft()
        self.assertEqual(msg['Cc'], 'Jonas Lindqvist <jonas@example.com>')
        self.assertNotIn('wrote:', msg.get_body(('plain',)).get_content())

    def test_dry_run_saves_nothing(self):
        code, out, _ = self.run_cli('--inbox', 'work', 'draft', 'reply', 't-w1', '--dry-run', '--body', 'Hi')
        self.assertEqual(code, 0)
        self.assertIn('Subject: Re: Quarterly report', out)
        self.assertFalse([c for c in self.calls if c[1] != 'GET'])

    def test_read_only_inbox_refuses_drafts(self):
        code, _, err = self.run_cli('--inbox', 'personal', 'draft', 'reply', 't-p1', '--body', 'Yes')
        self.assertEqual(code, 1)
        self.assertIn('read-only', err)
        self.assertFalse([c for c in self.calls if c[1] != 'GET'])

    def test_there_is_no_send_command(self):
        parser = mailcli.build_parser()
        commands = parser._subparsers._group_actions[0].choices
        self.assertNotIn('send', commands)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            mailcli.main(['--inbox', 'work', 'send'])

    def test_only_draft_endpoints_are_written(self):
        self.run_cli('--inbox', 'work', 'draft', 'reply', 't-w1', '--body', 'One')
        self.run_cli('--inbox', 'work', 'draft', 'reply', 't-w2', '--body', 'Two')
        writes = {(c[1], c[2]) for c in self.calls if c[1] != 'GET'}
        self.assertEqual(writes, {('POST', 'drafts')})


class LocalFiles(CliTestCase):
    def test_tokens_are_private(self):
        mode = stat.S_IMODE(gmail_api.token_path('work').stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_inboxes_shows_access_level(self):
        code, out, _ = self.run_cli('inboxes', '--json')
        rows = {r['inbox']: r['access'] for r in json.loads(out)}
        self.assertEqual(rows, {'work': 'read + drafts', 'personal': 'read-only', 'shared': 'read-only'})

    def test_setup_stores_client_and_refuses_silent_swap(self):
        src = pathlib.Path(self.tmp.name) / 'downloaded.json'
        src.write_text(json.dumps({'installed': {'client_id': 'test-client-1', 'client_secret': 'test-' + 'value'}}))
        code, _, _ = self.run_cli('setup', str(src))
        self.assertEqual(code, 0)
        self.assertEqual(gmail_api.load_client()['client_id'], 'test-client-1')
        src.write_text(json.dumps({'installed': {'client_id': 'test-client-2'}}))
        code, _, err = self.run_cli('setup', str(src))
        self.assertEqual(code, 1)
        self.assertIn('--replace', err)
        code, _, _ = self.run_cli('setup', str(src), '--for', 'personal')
        self.assertEqual(code, 0)
        self.assertEqual(gmail_api.load_client('personal')['client_id'], 'test-client-2')
        self.assertEqual(gmail_api.load_client('work')['client_id'], 'test-client-1')

    def test_expired_token_is_refreshed_without_network(self):
        gmail_api.write_private(gmail_api.conf_dir() / 'client.json', {'installed': {'client_id': 'test-client-1'}})
        tok = json.loads(gmail_api.token_path('shared').read_text())
        tok['expires_at'] = 0
        gmail_api.write_private(gmail_api.token_path('shared'), tok)
        with mock.patch.object(gmail_api, 'post_form', return_value={'access_token': 'fake-new', 'expires_in': 60}) as pf:
            self.assertEqual(gmail_api.fresh_access_token('shared'), 'fake-new')
        self.assertEqual(pf.call_args[0][1]['grant_type'], 'refresh_token')
        self.assertEqual(json.loads(gmail_api.token_path('shared').read_text())['access_token'], 'fake-new')

    def test_bad_inbox_names_are_refused(self):
        for bad in ('All', 'all', 'my inbox', ''):
            with self.assertRaises(gmail_api.MailError):
                gmail_api.check_name(bad)


class Parsing(unittest.TestCase):
    def test_reply_to_header_wins(self):
        m = fake_gmail.message('x1', 't', 'Ines Duarte <ines@example.com>', 'work@example.com', 'Hello', 1, text='Hi')
        m['payload']['headers'].append({'name': 'Reply-To', 'value': 'help@example.com'})
        msg, thread = messages.build_reply([m], 'work@example.com', 'Answer')
        self.assertEqual(msg['To'], 'help@example.com')
        self.assertEqual(thread, 't')


if __name__ == '__main__':
    unittest.main()
