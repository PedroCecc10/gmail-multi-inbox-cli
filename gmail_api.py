"""Local config, Google OAuth sign-in and a small Gmail REST client.

Standard library only. No address or secret is written in the code: each inbox learns its
address from the Google sign-in, and the client file and tokens live in the config folder,
outside the repository (default ~/.config/gmail-multi-inbox, or $MAIL_CLI_HOME).
"""
import base64
import hashlib
import http.server
import json
import os
import pathlib
import re
import secrets
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

READ_SCOPE = 'https://www.googleapis.com/auth/gmail.readonly'
# Google has no drafts-only permission. "compose" would also allow sending, which is why
# the CLI has no send command at all.
DRAFT_SCOPE = 'https://www.googleapis.com/auth/gmail.compose'
AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
REVOKE_URL = 'https://oauth2.googleapis.com/revoke'
API_ROOT = 'https://gmail.googleapis.com/gmail/v1/users/me'
NAME_RE = re.compile(r'[a-z0-9][a-z0-9_-]*')


class MailError(Exception):
    pass


# ---------- config files ----------

def conf_dir():
    return pathlib.Path(os.environ.get('MAIL_CLI_HOME') or pathlib.Path.home() / '.config' / 'gmail-multi-inbox')


def write_private(path, data):
    """Write JSON readable by the owner only (folder 700, file 600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(path.suffix + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def read_json(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def load_inboxes():
    """Inbox name -> address, as recorded at sign-in."""
    return read_json(conf_dir() / 'inboxes.json', {})


def save_inboxes(boxes):
    write_private(conf_dir() / 'inboxes.json', boxes)


def token_path(name):
    return conf_dir() / 'tokens' / f'{name}.json'


def scopes_of(name):
    return read_json(token_path(name), {}).get('scopes', [])


def check_name(name):
    if not NAME_RE.fullmatch(name or '') or name == 'all':
        raise MailError('Inbox names are short lowercase words, for example work, personal or shared.')


def client_path(name=None):
    """An inbox's own OAuth client (clients/NAME.json) when it has one, else the shared client.json."""
    own = conf_dir() / 'clients' / f'{name}.json' if name else None
    return own if own and own.exists() else conf_dir() / 'client.json'


def load_client(name=None):
    path = client_path(name)
    if not path.exists():
        raise MailError('No Google OAuth client stored yet. Create one (README, "Set up"), then run:  mail setup FILE')
    raw = json.loads(path.read_text())
    client = raw.get('installed') or raw
    if 'client_id' not in client:
        raise MailError(f'{path.name} is not a Google OAuth client file.')
    return client


def store_client(src, name=None, replace=False):
    """Copy a downloaded "Desktop app" client file into the config folder (mode 600)."""
    if name:
        check_name(name)
    raw = json.loads(pathlib.Path(src).expanduser().read_text())
    client = raw.get('installed')
    if not client or 'client_id' not in client:
        raise MailError('That is not a "Desktop app" OAuth client file. Create the client with type Desktop app.')
    dest = conf_dir() / 'clients' / f'{name}.json' if name else conf_dir() / 'client.json'
    old = read_json(dest)
    if old and (old.get('installed') or old).get('client_id') != client['client_id'] and not replace:
        raise MailError(f'A different client is already stored at {dest}. Add --replace to swap it '
                        '(every inbox that uses it must then sign in again).')
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(dest.parent, 0o700)
    shutil.copyfile(src, dest)
    os.chmod(dest, 0o600)
    return dest


# ---------- HTTP ----------

def post_form(url, fields):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode())
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read()
            return json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read())
        except ValueError:
            err = {}
        raise MailError(f"Google refused the request: {err.get('error', e.code)}")
    except urllib.error.URLError as e:
        raise MailError(f'Could not reach Google: {e.reason}')


def fresh_access_token(name):
    """A valid access token for an inbox, refreshed from its stored refresh token when needed."""
    path = token_path(name)
    tok = read_json(path)
    if not tok:
        raise MailError(f'Inbox "{name}" is not signed in yet. Run:  mail login {name}')
    if tok.get('access_token') and tok.get('expires_at', 0) > time.time() + 60:
        return tok['access_token']
    client = load_client(name)
    try:
        new = post_form(TOKEN_URL, {
            'client_id': client['client_id'], 'client_secret': client.get('client_secret', ''),
            'refresh_token': tok['refresh_token'], 'grant_type': 'refresh_token'})
    except MailError as e:
        raise MailError(f'Sign-in for "{name}" expired or was revoked ({e}). Run:  mail login {name}')
    tok['access_token'] = new['access_token']
    tok['expires_at'] = time.time() + int(new.get('expires_in', 3600))
    write_private(path, tok)
    return tok['access_token']


class GmailClient:
    """Thin wrapper over the Gmail REST API for one inbox."""

    def __init__(self, inbox, access_token=None):
        self.inbox = inbox
        self._token = access_token

    def token(self):
        if self._token is None:
            self._token = fresh_access_token(self.inbox)
        return self._token

    def request(self, path, params=None, method='GET', body=None):
        url = f'{API_ROOT}/{path}'
        if params:
            url += '?' + urllib.parse.urlencode(params, doseq=True)
        head = {'Authorization': 'Bearer ' + self.token()}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            head['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=data, headers=head, method=method)
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    raw = r.read()
                    return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503) and method == 'GET' and attempt < 3:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if e.code == 404:
                    raise MailError(f'Not found in "{self.inbox}": {path.split("/")[-1]} (ids are per inbox).')
                raise MailError(f'Gmail API error {e.code} for "{self.inbox}".')
            except urllib.error.URLError as e:
                raise MailError(f'Could not reach Gmail: {e.reason}')


# ---------- sign-in ----------

class _Catch(http.server.BaseHTTPRequestHandler):
    """Receives the one redirect from Google on 127.0.0.1."""
    result = {}

    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if 'code' not in q and 'error' not in q:
            self.send_response(204)
            self.end_headers()
            return
        type(self).result = {k: v[0] for k, v in q.items()}
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.end_headers()
        self.wfile.write(b'Done. You can close this tab.')

    def log_message(self, *args):
        pass


def login(name, drafts=False, expected=None, open_browser=True):
    """Browser sign-in for one inbox (PKCE, loopback redirect). Returns (address, granted scopes)."""
    check_name(name)
    boxes = load_inboxes()
    expected = (expected or boxes.get(name) or '').lower()
    client = load_client(name)
    _Catch.result = {}
    srv = http.server.HTTPServer(('127.0.0.1', 0), _Catch)
    redirect = f'http://127.0.0.1:{srv.server_port}'
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    state = secrets.token_urlsafe(16)
    scopes = [READ_SCOPE] + ([DRAFT_SCOPE] if drafts else [])
    url = AUTH_URL + '?' + urllib.parse.urlencode({
        'client_id': client['client_id'], 'redirect_uri': redirect, 'response_type': 'code',
        'scope': ' '.join(scopes), 'access_type': 'offline', 'prompt': 'consent select_account',
        'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256'})
    print(f'Pick the Google account for the "{name}" inbox in the browser, then click Allow.')
    if not (open_browser and webbrowser.open(url)):
        print('Open this link yourself:\n' + url)
    srv.timeout = 1
    deadline = time.time() + 300
    while not _Catch.result and time.time() < deadline:
        srv.handle_request()
    srv.server_close()
    res = _Catch.result
    if not res or 'error' in res or res.get('state') != state:
        raise MailError('Sign-in did not complete. Run the login command again.')
    tok = post_form(TOKEN_URL, {
        'client_id': client['client_id'], 'client_secret': client.get('client_secret', ''),
        'code': res['code'], 'code_verifier': verifier,
        'grant_type': 'authorization_code', 'redirect_uri': redirect})
    if 'refresh_token' not in tok:
        raise MailError('Google did not return a lasting sign-in. Run the login command again.')
    address = GmailClient(name, tok['access_token']).request('profile')['emailAddress'].lower()
    taken = [n for n, a in boxes.items() if a.lower() == address and n != name]
    if (expected and address != expected) or taken:
        try:
            post_form(REVOKE_URL, {'token': tok['refresh_token']})
        except MailError:
            pass
        raise MailError(f'Signed in as {address}, which is not the account meant for "{name}". Nothing was saved.')
    granted = tok.get('scope', ' '.join(scopes)).split()
    write_private(token_path(name), {
        'email': address, 'scopes': granted, 'client_id': client['client_id'],
        'refresh_token': tok['refresh_token'], 'access_token': tok['access_token'],
        'expires_at': time.time() + int(tok.get('expires_in', 3600))})
    boxes[name] = address
    save_inboxes(boxes)
    return address, granted


def logout(name):
    """Delete an inbox's stored sign-in and revoke it at Google."""
    tok = read_json(token_path(name))
    if not tok:
        raise MailError(f'Inbox "{name}" has no stored sign-in.')
    try:
        post_form(REVOKE_URL, {'token': tok['refresh_token']})
        revoked = True
    except MailError:
        revoked = False
    token_path(name).unlink()
    boxes = load_inboxes()
    if boxes.pop(name, None):
        save_inboxes(boxes)
    return revoked
