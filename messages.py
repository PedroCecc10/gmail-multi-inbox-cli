"""Turn Gmail API message resources into text, and build reply drafts. No network calls here."""
import base64
import datetime
import email.message
import email.policy
import email.utils
import html
import html.parser
import re


class _Text(html.parser.HTMLParser):
    """HTML mail to readable text: block tags become line breaks, links keep their URL."""
    BLOCK = {'p', 'div', 'br', 'tr', 'li', 'h1', 'h2', 'h3', 'h4', 'table', 'blockquote', 'hr'}
    HIDDEN = {'script', 'style', 'head', 'title'}

    def __init__(self):
        super().__init__()
        self.out, self.skip, self.href = [], 0, None

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDDEN:
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append('\n')
        elif tag == 'a':
            self.href = dict(attrs).get('href')

    def handle_endtag(self, tag):
        if tag in self.HIDDEN:
            self.skip = max(0, self.skip - 1)
        elif tag == 'a' and self.href:
            if self.href.startswith('http'):
                self.out.append(f' <{self.href}>')
            self.href = None
        elif tag in self.BLOCK:
            self.out.append('\n')

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(source):
    parser = _Text()
    parser.feed(source)
    text = html.unescape(''.join(parser.out)).replace('\xa0', ' ')
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r' ?\n ?', '\n', text)
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def b64decode(data):
    return base64.urlsafe_b64decode(data + '=' * (-len(data) % 4))


def headers(msg):
    return {h['name'].lower(): h['value'] for h in msg.get('payload', {}).get('headers', [])}


def when(msg):
    ms = int(msg.get('internalDate', 0))
    return datetime.datetime.fromtimestamp(ms / 1000).strftime('%Y-%m-%d %H:%M') if ms else ''


def short_from(value):
    name, addr = email.utils.parseaddr(value)
    return f'{name} <{addr}>' if name and addr else (addr or value)


def _walk(part, plain, rich, files):
    mime = part.get('mimeType', '')
    body = part.get('body', {})
    if part.get('filename'):
        files.append({'filename': part['filename'], 'mimeType': mime, 'size': body.get('size', 0)})
    elif body.get('data'):
        text = b64decode(body['data']).decode('utf-8', 'replace')
        if mime == 'text/plain':
            plain.append(text)
        elif mime == 'text/html':
            rich.append(text)
    for sub in part.get('parts') or []:
        _walk(sub, plain, rich, files)


def parse_message(msg, want_html=False):
    """A message resource (format=full) as a flat dict with a text body and attachment names."""
    h = headers(msg)
    plain, rich, files = [], [], []
    _walk(msg.get('payload', {}), plain, rich, files)
    if want_html and rich:
        body = '\n'.join(rich)
    elif ''.join(plain).strip():
        body = '\n'.join(plain).replace('\r\n', '\n').strip()
    elif rich:
        body = html_to_text('\n'.join(rich))
    else:
        body = ''
    return {
        'id': msg['id'], 'threadId': msg.get('threadId'), 'date': when(msg),
        'from': h.get('from', ''), 'to': h.get('to', ''), 'cc': h.get('cc', ''),
        'subject': h.get('subject', '(no subject)'), 'labels': msg.get('labelIds', []),
        'body': body, 'attachments': files,
    }


def _addresses(*values):
    return [(n, a) for n, a in email.utils.getaddresses([v for v in values if v]) if a]


def _format(pairs):
    return ', '.join(email.utils.formataddr(p) for p in pairs)


def build_reply(thread_messages, me, body, reply_all=False, quote=True, target_id=None):
    """A reply to the latest message from the other side (or to target_id).

    Returns (EmailMessage, threadId). Honours Reply-To, sets "Re:" and the threading
    headers, and quotes the original below the new text.
    """
    me = me.lower()
    msgs = [m for m in thread_messages if 'DRAFT' not in m.get('labelIds', [])]
    if not msgs:
        raise ValueError('The thread has no message to reply to.')
    if target_id:
        target = next((m for m in msgs if m['id'] == target_id), None)
        if target is None:
            raise ValueError(f'Message {target_id} is not in this thread.')
    else:
        theirs = [m for m in msgs if email.utils.parseaddr(headers(m).get('from', ''))[1].lower() != me]
        target = (theirs or msgs)[-1]
    h = headers(target)
    sender = email.utils.parseaddr(h.get('from', ''))[1].lower()
    to = _addresses(h.get('to')) if sender == me else _addresses(h.get('reply-to') or h.get('from'))
    cc = []
    if reply_all:
        seen = {a.lower() for _, a in to} | {me}
        for n, a in _addresses(h.get('to'), h.get('cc')):
            if a.lower() not in seen:
                seen.add(a.lower())
                cc.append((n, a))
    subject = h.get('subject', '')
    if not re.match(r'(?i)\s*re:', subject):
        subject = 'Re: ' + subject

    msg = email.message.EmailMessage(policy=email.policy.SMTP)
    msg['To'] = _format(to)
    if cc:
        msg['Cc'] = _format(cc)
    msg['Subject'] = subject
    if h.get('message-id'):
        msg['In-Reply-To'] = h['message-id']
        msg['References'] = ' '.join((h.get('references', '') + ' ' + h['message-id']).split())
    text = body.strip()
    if quote:
        original = parse_message(target)['body']
        text += f"\n\nOn {when(target)} {short_from(h.get('from', ''))} wrote:\n"
        text += '\n'.join('> ' + line for line in original.split('\n'))
    msg.set_content(text)
    msg.add_alternative('<div dir="ltr">' + html.escape(text).replace('\n', '<br>\n') + '</div>', subtype='html')
    return msg, target.get('threadId')


def draft_payload(msg, thread_id=None):
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    return {'message': {'raw': raw, **({'threadId': thread_id} if thread_id else {})}}
