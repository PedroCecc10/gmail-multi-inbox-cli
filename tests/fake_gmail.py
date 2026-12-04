"""An in-memory stand-in for the Gmail REST API, with invented sample mail."""
import base64

from gmail_api import MailError

DAY_MS = 86_400_000
T0 = 1_780_000_000_000   # a fixed point in time, so tests do not depend on the clock


def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip('=')


def message(mid, thread, frm, to, subject, ts, text=None, html=None, cc=None, labels=(), message_id=None):
    hdrs = [{'name': 'From', 'value': frm}, {'name': 'To', 'value': to}, {'name': 'Subject', 'value': subject},
            {'name': 'Message-ID', 'value': message_id or f'<{mid}@mail.example.com>'}]
    if cc:
        hdrs.append({'name': 'Cc', 'value': cc})
    parts = []
    if text is not None:
        parts.append({'mimeType': 'text/plain', 'body': {'data': b64(text)}})
    if html is not None:
        parts.append({'mimeType': 'text/html', 'body': {'data': b64(html)}})
    return {'id': mid, 'threadId': thread, 'internalDate': str(ts), 'labelIds': list(labels),
            'snippet': (text or 'html mail')[:40],
            'payload': {'mimeType': 'multipart/alternative', 'headers': hdrs, 'parts': parts}}


def sample_mailboxes():
    """Three inboxes of invented mail. Every address is on example.com."""
    return {
        'work': {
            't-w1': [
                message('m-w1a', 't-w1', 'Mira Okafor <mira@example.com>', 'work@example.com',
                        'Quarterly report', T0, text='Here is the draft of the report.', labels=['INBOX']),
                message('m-w1b', 't-w1', 'work@example.com', 'Mira Okafor <mira@example.com>',
                        'Re: Quarterly report', T0 + 1000, text='Thanks, reading it now.', labels=['SENT']),
                message('m-w1c', 't-w1', 'Mira Okafor <mira@example.com>', 'work@example.com',
                        'Re: Quarterly report', T0 + 2 * DAY_MS, text='Any comments on section 2?',
                        cc='Jonas Lindqvist <jonas@example.com>, work@example.com', labels=['INBOX', 'UNREAD']),
            ],
            't-w2': [
                message('m-w2a', 't-w2', 'Tessa Varga <tessa@example.com>', 'work@example.com',
                        'Room booking', T0 - DAY_MS, labels=['INBOX'],
                        html='<html><head><style>p{}</style></head><body><p>Room 4 is booked.</p>'
                             '<p>Details <a href="https://example.com/rooms/4">here</a>.</p></body></html>'),
            ],
        },
        'personal': {
            't-p1': [
                message('m-p1a', 't-p1', 'Mira Okafor <mira@example.com>', 'personal@example.com',
                        'Saturday run', T0 + DAY_MS, text='Meet at the park at 8?', labels=['INBOX']),
            ],
        },
        'shared': {
            't-s1': [
                message('m-s1a', 't-s1', 'Leo Marchetti <leo@example.com>', 'shared@example.com',
                        'Invoice question', T0 - 2 * DAY_MS, text='Could you resend the invoice?', labels=['INBOX']),
            ],
        },
    }


class FakeGmail:
    """Serves the few endpoints the CLI uses and records every call.

    Any other endpoint (messages/send, for example) fails the test.
    """

    def __init__(self, inbox, store, calls):
        self.inbox, self.threads, self.calls = inbox, store[inbox], calls
        self.drafts = {}

    def _matches(self, msgs, query, labels):
        if labels and not any(set(labels) & set(m.get('labelIds', [])) for m in msgs):
            return False
        for word in (query or '').split():
            if word.startswith('from:'):
                who = word[5:].lower()
                if not any(who in h['value'].lower() for m in msgs for h in m['payload']['headers']
                           if h['name'] == 'From'):
                    return False
            elif word == 'is:unread':
                if not any('UNREAD' in m.get('labelIds', []) for m in msgs):
                    return False
        return True

    def request(self, path, params=None, method='GET', body=None):
        self.calls.append((self.inbox, method, path, params, body))
        params = params or {}
        if method == 'GET' and path == 'threads':
            hits = [{'id': tid} for tid, msgs in self.threads.items()
                    if self._matches(msgs, params.get('q'), params.get('labelIds'))]
            return {'threads': hits[:params.get('maxResults', 100)]}
        if method == 'GET' and path.startswith('threads/'):
            tid = path.split('/', 1)[1]
            if tid not in self.threads:
                raise MailError(f'Not found in "{self.inbox}": {tid}')
            return {'id': tid, 'messages': self.threads[tid]}
        if method == 'GET' and path.startswith('messages/'):
            mid = path.split('/', 1)[1]
            for msgs in self.threads.values():
                for m in msgs:
                    if m['id'] == mid:
                        return m
            raise MailError(f'Not found in "{self.inbox}": {mid}')
        if method == 'POST' and path == 'drafts':
            did = f'd-{len(self.drafts) + 1}'
            self.drafts[did] = body
            return {'id': did, 'message': {'threadId': body['message'].get('threadId')}}
        if method == 'GET' and path == 'drafts':
            return {'drafts': [{'id': d} for d in self.drafts]}
        raise AssertionError(f'unexpected Gmail call: {method} {path}')
