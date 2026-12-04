#!/usr/bin/env python3
"""mail: search and read several Gmail inboxes from the terminal, and save draft replies.

There is no send command, on purpose. Drafts land in Gmail for a person to review and send.
"""
import argparse
import concurrent.futures
import html
import json
import pathlib
import sys

import gmail_api
import messages
from gmail_api import DRAFT_SCOPE, MailError

BODY_LIMIT = 20000


def client_for(inbox):
    """The Gmail client for one inbox. Tests replace this with a fake."""
    return gmail_api.GmailClient(inbox)


def target_inboxes(name):
    boxes = gmail_api.load_inboxes()
    if not boxes:
        raise MailError('No inbox is signed in yet. Run:  mail login work')
    if not name:
        raise MailError('Say which inbox:  --inbox ' + ' | '.join(list(boxes) + ['all']))
    if name == 'all':
        return [n for n in boxes if gmail_api.token_path(n).exists()]
    if name not in boxes:
        raise MailError(f'Unknown inbox "{name}". Signed in: {", ".join(boxes)}.')
    return [name]


def one_inbox(args, what):
    boxes = target_inboxes(args.inbox)
    if len(boxes) != 1:
        raise MailError(f'{what} needs one inbox, for example:  mail --inbox work {what} ...')
    return boxes[0]


# ---------- search, list, read ----------

def thread_rows(inbox, query, limit, labels=None):
    client = client_for(inbox)
    params = {'maxResults': min(limit, 100)}
    if query:
        params['q'] = query
    if labels:
        params['labelIds'] = labels
    ids, page = [], None
    while len(ids) < limit:
        if page:
            params['pageToken'] = page
        res = client.request('threads', params)
        ids += [t['id'] for t in res.get('threads', [])]
        page = res.get('nextPageToken')
        if not page:
            break

    def one(tid):
        t = client.request(f'threads/{tid}', {'format': 'metadata', 'metadataHeaders': ['From', 'Subject']})
        msgs = t.get('messages', [])
        first, last = msgs[0], msgs[-1]
        return {
            'inbox': inbox, 'threadId': tid, 'date': messages.when(last),
            'ts': int(last.get('internalDate', 0)),
            'from': messages.short_from(messages.headers(last).get('from', '')),
            'subject': messages.headers(first).get('subject', '(no subject)'),
            'messages': len(msgs),
            'unread': any('UNREAD' in m.get('labelIds', []) for m in msgs),
            'snippet': html.unescape(last.get('snippet', '')),
        }

    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        return list(ex.map(one, ids[:limit]))


def print_rows(rows, as_json, many):
    rows.sort(key=lambda r: r['ts'], reverse=True)
    if as_json:
        print(json.dumps(rows, indent=1, ensure_ascii=False))
        return
    if not rows:
        print('No results.')
        return
    for r in rows:
        flag = '*' if r['unread'] else ' '
        count = f" ({r['messages']})" if r['messages'] > 1 else ''
        box = f"[{r['inbox']}] " if many else ''
        print(f"{flag} {r['date']}  {box}{r['threadId']}  {r['from']}")
        print(f"      {r['subject']}{count}")
        if r['snippet']:
            print(f"      {r['snippet'][:160]}")
    print(f'\n{len(rows)} thread(s). * = unread. Open one with:  mail --inbox NAME read THREAD_ID')


def cmd_search(args):
    boxes = target_inboxes(args.inbox)
    rows = [r for name in boxes for r in thread_rows(name, args.query, args.max)]
    print_rows(rows, args.json, len(boxes) > 1)


def cmd_list(args):
    query = ' '.join((['is:unread'] if args.unread else []) + ([args.query] if args.query else []))
    boxes = target_inboxes(args.inbox)
    rows = [r for name in boxes for r in thread_rows(name, query, args.max, [args.label.upper()])]
    print_rows(rows, args.json, len(boxes) > 1)


def cmd_read(args):
    inbox = one_inbox(args, 'read')
    client = client_for(inbox)
    try:
        msgs = client.request(f'threads/{args.id}', {'format': 'full'}).get('messages', [])
    except MailError as thread_err:
        try:
            msgs = [client.request(f'messages/{args.id}', {'format': 'full'})]
        except MailError:
            raise thread_err
    out = [messages.parse_message(m, args.html) for m in msgs]
    if args.last:
        out = out[-args.last:]
    if args.json:
        print(json.dumps({'inbox': inbox, 'messages': out}, indent=1, ensure_ascii=False))
        return
    print(f"Thread {msgs[0].get('threadId')} in {inbox}: {len(msgs)} message(s)")
    for i, m in enumerate(out, 1):
        print('\n' + '=' * 72)
        print(f"[{i}/{len(out)}] {m['date']}   message id {m['id']}")
        print(f"From:    {m['from']}")
        print(f"To:      {m['to']}")
        if m['cc']:
            print(f"Cc:      {m['cc']}")
        print(f"Subject: {m['subject']}")
        for a in m['attachments']:
            print(f"Attachment: {a['filename']} ({a['mimeType']}, {a['size']} bytes)")
        print('-' * 72)
        body = m['body'] or '(no text body)'
        if not args.full and len(body) > BODY_LIMIT:
            body = body[:BODY_LIMIT] + f'\n[... cut at {BODY_LIMIT} characters; add --full for everything]'
        print(body)


# ---------- drafts (never send) ----------

def read_body(args):
    if args.body_file == '-':
        text = sys.stdin.read()
    elif args.body_file:
        text = pathlib.Path(args.body_file).expanduser().read_text()
    elif args.body is not None:
        text = args.body
    else:
        raise MailError('Give the text with --body-file FILE, --body "text", or --body-file - for stdin.')
    if not text.strip():
        raise MailError('The draft text is empty.')
    return text


def cmd_draft_reply(args):
    inbox = one_inbox(args, 'draft reply')
    if DRAFT_SCOPE not in gmail_api.scopes_of(inbox):
        raise MailError(f'Inbox "{inbox}" is read-only. To allow drafts there, run:  mail login {inbox} --drafts')
    client = client_for(inbox)
    thread = client.request(f'threads/{args.thread}', {'format': 'full'}).get('messages', [])
    me = gmail_api.load_inboxes().get(inbox, '')
    try:
        msg, thread_id = messages.build_reply(thread, me, read_body(args), reply_all=args.all,
                                              quote=not args.no_quote, target_id=args.message)
    except ValueError as e:
        raise MailError(str(e))
    if args.dry_run:
        print(msg.as_string())
        return
    draft = client.request('drafts', method='POST', body=messages.draft_payload(msg, thread_id))
    print(f"Draft saved in {inbox}. NOT sent.\n  draft id: {draft.get('id')}\n  To:       {msg['To']}")
    if msg['Cc']:
        print(f"  Cc:       {msg['Cc']}")
    print(f"  Subject:  {msg['Subject']}\nReview and send it yourself in Gmail.")


def cmd_draft_list(args):
    inbox = one_inbox(args, 'draft list')
    client = client_for(inbox)
    ids = [d['id'] for d in client.request('drafts', {'maxResults': min(args.max, 100)}).get('drafts', [])]
    if not ids:
        print('No drafts.')
    for did in ids:
        m = client.request(f'drafts/{did}', {'format': 'metadata'}).get('message', {})
        h = messages.headers(m)
        print(f"{did}  To: {h.get('to') or '(nobody yet)'}\n      {h.get('subject', '(no subject)')}")


# ---------- inboxes and sign-in ----------

def cmd_inboxes(args):
    rows = []
    for name, address in gmail_api.load_inboxes().items():
        signed_in = gmail_api.token_path(name).exists()
        access = None
        if signed_in:
            access = 'read + drafts' if DRAFT_SCOPE in gmail_api.scopes_of(name) else 'read-only'
        rows.append({'inbox': name, 'email': address, 'signed_in': signed_in, 'access': access})
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    if not rows:
        print('No inbox signed in yet. Run:  mail login work')
    for r in rows:
        state = f"signed in, {r['access']}" if r['signed_in'] else f"NOT signed in -> mail login {r['inbox']}"
        print(f"{r['inbox']:<10} {r['email']:<28} {state}")


def cmd_setup(args):
    dest = gmail_api.store_client(args.file, args.client_for, args.replace)
    print(f'OK: client stored at {dest} (private). Next:  mail login {args.client_for or "work"}')


def cmd_login(args):
    address, granted = gmail_api.login(args.name, args.drafts, args.address, not args.no_browser)
    can = 'read mail and save drafts (it cannot send)' if DRAFT_SCOPE in granted else 'read mail only'
    print(f'OK: inbox "{args.name}" = {address}. This tool can {can}.')


def cmd_logout(args):
    revoked = gmail_api.logout(args.name)
    print(f'Removed the sign-in for "{args.name}"' + (' and revoked it at Google.' if revoked else
          '. The revoke call failed: remove access in your Google account settings.'))


# ---------- command line ----------

def build_parser():
    ap = argparse.ArgumentParser(prog='mail', description='Search and read several Gmail inboxes. Saves drafts; never sends.')
    ap.add_argument('--inbox', '-i', help='inbox name (work, personal, shared, ...) or "all"')
    sub = ap.add_subparsers(dest='cmd', required=True)

    def common(p, json_flag=True):
        # --inbox may also come after the command. SUPPRESS keeps it from overwriting the global one.
        p.add_argument('--inbox', '-i', default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        if json_flag:
            p.add_argument('--json', action='store_true', help='machine-readable output')

    p = sub.add_parser('search', help='search with a Gmail query, e.g. "from:billing newer_than:7d"')
    p.add_argument('query')
    p.add_argument('--max', type=int, default=20)
    common(p)
    p.set_defaults(fn=cmd_search)

    p = sub.add_parser('list', help='latest threads under a label (default INBOX)')
    p.add_argument('--unread', action='store_true')
    p.add_argument('--label', default='INBOX')
    p.add_argument('--query', '-q', help='extra Gmail query')
    p.add_argument('--max', type=int, default=20)
    common(p)
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser('read', help='print a thread (or one message) as text')
    p.add_argument('id', help='thread id or message id')
    p.add_argument('--last', type=int, help='only the last N messages')
    p.add_argument('--full', action='store_true', help="don't cut long bodies")
    p.add_argument('--html', action='store_true', help='raw HTML body instead of text')
    common(p)
    p.set_defaults(fn=cmd_read)

    p = sub.add_parser('draft', help='save drafts (this tool never sends)')
    dsub = p.add_subparsers(dest='draft_cmd', required=True)
    q = dsub.add_parser('reply', help='draft a reply inside a thread')
    q.add_argument('thread', help='thread id')
    q.add_argument('--message', help='reply to this message id instead of the latest one from the other side')
    q.add_argument('--all', action='store_true', help='reply to everyone (others go in Cc)')
    q.add_argument('--no-quote', action='store_true', help="don't quote the original")
    q.add_argument('--dry-run', action='store_true', help='print the message, save nothing')
    q.add_argument('--body-file', help='file with the text ("-" reads stdin)')
    q.add_argument('--body', help='the text itself')
    common(q, json_flag=False)
    q.set_defaults(fn=cmd_draft_reply)
    q = dsub.add_parser('list', help='list drafts')
    q.add_argument('--max', type=int, default=20)
    common(q, json_flag=False)
    q.set_defaults(fn=cmd_draft_list)

    p = sub.add_parser('inboxes', help='which inboxes are signed in')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=cmd_inboxes)

    p = sub.add_parser('setup', help='store the OAuth client file downloaded from Google Cloud')
    p.add_argument('file')
    p.add_argument('--for', dest='client_for', help='store it for this one inbox only')
    p.add_argument('--replace', action='store_true', help='replace a different client already stored')
    p.set_defaults(fn=cmd_setup)

    p = sub.add_parser('login', help='sign one inbox in (opens the browser)')
    p.add_argument('name', help='short inbox name, e.g. work')
    p.add_argument('--address', help='only accept this exact mailbox address')
    p.add_argument('--drafts', action='store_true', help='also allow saving drafts (never sending)')
    p.add_argument('--no-browser', action='store_true', help='print the link instead of opening it')
    p.set_defaults(fn=cmd_login)

    p = sub.add_parser('logout', help='delete one stored sign-in and revoke it at Google')
    p.add_argument('name')
    p.set_defaults(fn=cmd_logout)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        args.fn(args)
    except MailError as e:
        print(f'mail: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
