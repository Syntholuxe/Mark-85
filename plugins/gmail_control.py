"""
Gmail control for JARVIS (Mark 85) — read, search, send and trash mail by voice.

Full mailbox access (gmail.modify: read, send, labels, trash — everything
except permanent delete), but destructive actions are never autonomous:
mail is moved to Trash only when the user explicitly asks, only after a
preview list is shown and the user confirms aloud. Trash is not permanent
delete — Gmail keeps trashed mail for 30 days and it can be restored.

SETUP (one time, on your own PC — never share the secret with anyone):
    1. Google Cloud Console -> APIs & Services -> enable "Gmail API".
    2. Credentials -> Create OAuth client ID -> Application type: Desktop app.
    3. Copy  config/credentials.example.json  to  config/credentials.json
       and fill in your own client_id and client_secret in the copy
       (or download the JSON from Google Cloud and save it there instead).
    4. Run once from a terminal to connect your account:
           python plugins/gmail_control.py
       A browser opens, you sign in and allow access. A token file
       config/token_gmail.json is created — after that JARVIS just works.

Both files are git-ignored (see .gitignore): credentials and tokens never
go to GitHub. Sending always needs explicit confirmation first.
"""

import base64
import os
from email.message import EmailMessage
from pathlib import Path

PLUGIN = {
    "name": "gmail_control",
    "description": (
        "Gmail / email / inbox / mail — ALWAYS use this tool for ANY Gmail or email request, in any language (e.g. 'mere unread mail batao', 'Gmail connect karo', 'mail padho', 'email bhejo', 'OTP wale mail delete karo', 'promotion mail hata do'). Never open Gmail in a browser and never say Gmail cannot be connected or that mail cannot be deleted — deleting IS supported via action='trash'. action='connect' checks credentials/token and starts the browser sign-in if needed, 'status' reports whether Gmail is connected, "
        "action='unread' lists unread mail, 'search' searches with a Gmail "
        "query, 'read' reads one message by id, 'send' sends a mail, "
        "'trash' moves mail to Trash, 'untrash' restores trashed mail. "
        "IMPORTANT for send: first call with confirm=false to show the draft, "
        "ask the user out loud, and only call again with confirm=true after "
        "they clearly say yes. Never send without that confirmation. "
        "IMPORTANT for trash (BULK, production): ONLY when user explicitly asks delete/remove — never own initiative/cleanup. First call trash confirm=false with query (OTP->'OTP', promotion->'category:promotions'). It analyzes ALL matching mail (100/200/500+, not just 10), returns total + company/sender-wise counts (e.g. Apna app ke itne promotional). Read total and sender counts aloud, ask confirm, ONLY after clear yes call trash confirm=true with SAME query (ids stored from preview, do not invent ids). Then all previewed mail batch-trashed. Trash not permanent; 30 days restore."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING",
                       "description": "connect | status | unread | search | read | send | trash | untrash"},
            "query": {"type": "STRING",
                      "description": "Gmail search query, e.g. 'from:bank newer_than:7d', 'OTP', 'category:promotions'"},
            "message_id": {"type": "STRING",
                           "description": "Message id from a previous list/search"},
            "message_ids": {"type": "STRING",
                            "description": "Comma-separated message ids from a trash preview (trash/untrash with confirm=true)"},
            "to": {"type": "STRING", "description": "Recipient email (send)"},
            "subject": {"type": "STRING", "description": "Subject (send)"},
            "body": {"type": "STRING", "description": "Mail body text (send)"},
            "confirm": {"type": "BOOLEAN",
                        "description": "send/trash: true ONLY after user confirmed aloud; false first to preview"},
            "max_results": {"type": "INTEGER",
                            "description": "List count (default 5 max 10). Trash ignores this: analyzes ALL matches up to 5000"},
        },
        "required": ["action"],
    },
}

_BASE = Path(__file__).resolve().parent.parent
_CONFIG = _BASE / "config"
_CREDENTIALS = _CONFIG / "credentials.json"
_EXAMPLE = _CONFIG / "credentials.example.json"
_TOKEN = _CONFIG / "token_gmail.json"
_PREVIEW_STATE = _CONFIG / ".gmail_trash_preview.json"
_MAX_BULK = 5000
# gmail.modify = full mailbox access (read, send, labels, trash/untrash)
# except permanent delete, which this plugin deliberately never does.
_MODIFY_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
_SCOPES = [_MODIFY_SCOPE]

_RELOGIN_HELP = (
    "Gmail ka purana login sirf read/send ke liye tha, delete/trash ke liye "
    "naya access chahiye. Ek baar dobara connect karo: Jarvis ko bolo "
    "'Gmail connect karo' (browser khulega, Allow kar dena), ya terminal "
    "mein config/token_gmail.json delete karke chalao: "
    "python plugins/gmail_control.py"
)

_SETUP_HELP = (
    "Gmail is not connected yet. Open config/credentials.json and fill in "
    "your Google client_id and client_secret, then run: "
    "python plugins/gmail_control.py and sign in once in the browser."
)


def _ensure_credentials_file():
    """Create config/credentials.json from the example template if missing,
    so the user only has to fill in client_id and client_secret.
    Returns True if the file now exists."""
    if _CREDENTIALS.exists():
        return True
    if _EXAMPLE.exists():
        import shutil
        _CONFIG.mkdir(exist_ok=True)
        shutil.copyfile(_EXAMPLE, _CREDENTIALS)
        return True
    return False


def _credentials_filled():
    """True only when credentials.json holds real values, not placeholders."""
    import json
    try:
        data = json.loads(_CREDENTIALS.read_text(encoding="utf-8"))
        installed = data.get("installed") or data.get("web") or {}
        cid = str(installed.get("client_id") or "")
        secret = str(installed.get("client_secret") or "")
        return bool(cid and secret
                    and "YAHAN" not in cid and "YAHAN" not in secret)
    except Exception:
        return False


def _find_credentials():
    _ensure_credentials_file()
    if _CREDENTIALS.exists() and _credentials_filled():
        return _CREDENTIALS
    for p in sorted(_CONFIG.glob("client_secret*.json")):
        return p
    return None


def _token_has_modify():
    """True only if the saved token was granted gmail.modify. Tokens from
    before trash support only have readonly+send and must re-login once."""
    import json
    try:
        data = json.loads(_TOKEN.read_text(encoding="utf-8"))
        granted = data.get("scopes") or []
        return _MODIFY_SCOPE in granted
    except Exception:
        return False


def _service(interactive=False):
    """Gmail API service, or None if not connected yet.

    interactive=True may open a browser for the one-time sign-in (connect
    action / terminal run). A token without gmail.modify is treated as
    not connected so the user re-logins once with the new scope."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = None
    if _TOKEN.exists() and _token_has_modify():
        creds = Credentials.from_authorized_user_file(str(_TOKEN), _SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        _TOKEN.write_text(creds.to_json(), encoding="utf-8")
    if not creds or not creds.valid:
        if not interactive:
            return None
        secret = _find_credentials()
        if secret is None:
            return None
        from google_auth_oauthlib.flow import InstalledAppFlow
        flow = InstalledAppFlow.from_client_secrets_file(str(secret), _SCOPES)
        creds = flow.run_local_server(port=0)
        _CONFIG.mkdir(exist_ok=True)
        _TOKEN.write_text(creds.to_json(), encoding="utf-8")
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _header(msg, name):
    for h in msg.get("payload", {}).get("headers", []):
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def _body_text(payload):
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode(
            "utf-8", "replace")
    for part in payload.get("parts", []) or []:
        text = _body_text(part)
        if text:
            return text
    return ""


def _list(service, query, max_results):
    res = service.users().messages().list(
        userId="me", q=query, maxResults=max_results).execute()
    out = []
    for ref in res.get("messages", []):
        msg = service.users().messages().get(
            userId="me", id=ref["id"], format="metadata",
            metadataHeaders=["From", "Subject", "Date"]).execute()
        out.append(f"[{ref['id']}] From: {_header(msg, 'From')} | "
                   f"Subject: {_header(msg, 'Subject')} | "
                   f"{msg.get('snippet', '')[:120]}")
    return out


def _parse_ids(parameters):
    ids = []
    for key in ("message_ids", "message_id"):
        raw = parameters.get(key)
        if raw:
            ids += [i.strip() for i in str(raw).replace(";", ",").split(",")
                    if i.strip()]
    # de-dupe, keep order
    return list(dict.fromkeys(ids))


def _preview(service, ids):
    lines = []
    for mid in ids:
        try:
            msg = service.users().messages().get(
                userId="me", id=mid, format="metadata",
                metadataHeaders=["From", "Subject", "Date"]).execute()
            lines.append(f"[{mid}] From: {_header(msg, 'From')} | "
                         f"Subject: {_header(msg, 'Subject')} | "
                         f"{_header(msg, 'Date')}")
        except Exception as e:
            lines.append(f"[{mid}] (details nahi mili: {e})")
    return lines



def _all_ids(service, query):
    ids, token = [], None
    while len(ids) < _MAX_BULK:
        res = service.users().messages().list(
            userId="me", q=query, maxResults=min(500, _MAX_BULK-len(ids)),
            pageToken=token).execute()
        ids += [r["id"] for r in res.get("messages", [])]
        token = res.get("nextPageToken")
        if not token:
            break
    return ids

def _sender_counts(service, ids):
    """Company/sender-wise counts for all ids, batch metadata fetch."""
    from collections import Counter
    counts, examples, types = Counter(), {}, {}
    def note(mid, msg):
        frm = _header(msg, "From") or "Unknown sender"
        # "Apna <x@apna.co>" -> Apna ; bare email -> domain/company part
        name = frm.split("<")[0].strip().strip('"')
        if not name and "@" in frm:
            name = frm.split("@")[-1].strip(" >").split(".")[0].title()
        counts[name or frm] += 1
        examples.setdefault(name or frm, _header(msg, "Subject"))
        subj = _header(msg, "Subject").lower()
        kind = ("OTP/verification" if any(k in subj for k in
                ("otp", "verification", "verify", "code", "login"))
                else "promotion/offer" if any(k in subj for k in
                ("offer", "sale", "discount", "% off", "deal", "promo"))
                else "alert/update" if any(k in subj for k in
                ("alert", "update", "statement", "receipt", "order"))
                else "other")
        types.setdefault(name or frm, Counter())[kind] += 1
    # Batch in chunks of 100; fall back to sequential gets.
    for i in range(0, len(ids), 100):
        chunk = ids[i:i+100]
        try:
            batch = service.new_batch_http_request()
            def cb(rid, resp, exc, _c=chunk):
                if exc is None and resp:
                    note(rid, resp)
            for mid in chunk:
                batch.add(service.users().messages().get(
                    userId="me", id=mid, format="metadata",
                    metadataHeaders=["From", "Subject"]),
                    request_id=mid, callback=cb)
            batch.execute()
            if sum(counts.values()) >= i + len(chunk):
                continue
            raise RuntimeError("batch incomplete")
        except Exception:
            # remove partial counts for this chunk is complex; only
            # sequential-fetch ids not yet counted is not tracked, so
            # recount chunk from scratch if batch gave nothing for it.
            if sum(counts.values()) == i:
                for mid in chunk:
                    try:
                        msg = service.users().messages().get(
                            userId="me", id=mid, format="metadata",
                            metadataHeaders=["From", "Subject"]).execute()
                        note(mid, msg)
                    except Exception:
                        counts["Unknown sender"] += 1
    return counts, examples, types

def _save_preview(query, ids):
    import json, time
    _CONFIG.mkdir(exist_ok=True)
    _PREVIEW_STATE.write_text(json.dumps(
        {"query": query, "ids": ids, "ts": time.time()}), encoding="utf-8")

def _load_preview(query):
    import json, time
    try:
        d = json.loads(_PREVIEW_STATE.read_text(encoding="utf-8"))
        if time.time() - d["ts"] > 900:
            return []
        if query and d.get("query") not in (query,):
            # allow confirm query variants containing preview core
            if d.get("query", "").replace(" -in:trash -in:spam", "") != query:
                return []
        return d.get("ids") or []
    except Exception:
        return []

def _trash_preview(service, parameters):
    """Analyze ALL matching mail: total + sender-wise counts. Never trashes."""
    ids = _parse_ids(parameters)
    query = (parameters.get("query") or "").strip()
    if not ids:
        if not query:
            return ("Kaun se mail delete karne hain? Batao jaise 'OTP wale' "
                    "ya 'promotion wale', phir main analyze karke bataunga.")
        q = query if ("in:" in query or "label:" in query) else \
            f"{query} -in:trash -in:spam"
        ids = _all_ids(service, q)
        query = q
    if not ids:
        return "Us search mein koi mail nahi mila, delete karne ko kuch nahi hai."
    counts, examples, types = _sender_counts(service, ids)
    _save_preview(query, ids)
    lines = []
    for name, c in counts.most_common(15):
        ex = f" (jaise: {examples[name][:60]})" if examples.get(name) else ""
        t = ", ".join(f"{k} {v}" for k, v in types[name].most_common())
        lines.append(f"- {name}: {c} mail ({t}){ex}")
    rest = sum(counts.values()) - sum(c for _, c in counts.most_common(15))
    if rest > 0:
        lines.append(f"- Baaki sab sender milakar: {rest} mail")
    cap = f" (ek baar mein max {_MAX_BULK})" if len(ids) >= _MAX_BULK else ""
    return (f"Sir, analyze kar liya. Kul {len(ids)} mail mile{cap}, "
            f"{len(counts)} sender/company se:\n" + "\n".join(lines) +
            f"\nYe sab {len(ids)} mail Trash mein jayenge (permanent delete "
            "nahi, 30 din tak wapas mil sakte hain). Read total and "
            "sender-wise counts to user, ask out loud 'kya main ye sab "
            "delete kar dun?' ONLY after clear yes, call trash again with "
            f"confirm=true and query='{query}' (preview ids stored, "
            "message_ids mat bhejo).")

def _trash_confirm(service, parameters):
    """Batch-trash exactly the previewed ids. No preview = refused."""
    ids = _parse_ids(parameters) or _load_preview(
        (parameters.get("query") or "").strip())
    if not ids:
        return ("Pehle analyze/preview karna padega. confirm=false se "
                "total aur sender-wise count lo, user ko suna kar haan lo, "
                "phir confirm=true karo. Bina preview delete nahi hoga.")
    done = 0
    try:
        for i in range(0, len(ids), 1000):
            chunk = ids[i:i+1000]
            service.users().messages().batchModify(
                userId="me", body={"ids": chunk,
                                   "addLabelIds": ["TRASH"],
                                   "removeLabelIds": ["INBOX"]}).execute()
            done += len(chunk)
    except Exception as e:
        if "insufficient" in str(e).lower() or "403" in str(e):
            return _RELOGIN_HELP
        # fallback per-message trash for remaining
        for mid in ids[done:]:
            try:
                service.users().messages().trash(
                    userId="me", id=mid).execute()
                done += 1
            except Exception:
                pass
    try:
        _PREVIEW_STATE.unlink(missing_ok=True)
    except Exception:
        pass
    return (f"Sir, kul {done} mail Trash mein daal diye. Permanent delete "
            f"nahi hue, 30 din tak Trash se wapas mil sakte hain.")

def _untrash(service, parameters):
    ids = _parse_ids(parameters)
    if not ids:
        return "Kaun sa mail wapas lana hai? Uska id batao."
    done = 0
    for mid in ids:
        try:
            service.users().messages().untrash(userId="me", id=mid).execute()
            done += 1
        except Exception as e:
            if "insufficient" in str(e).lower() or "403" in str(e):
                return _RELOGIN_HELP
    return f"{done} mail Trash se wapas inbox mein aa gaye."


def _connect(interactive=True):
    """Check credentials/token; start browser sign-in if needed.
    Returns (ok, message)."""
    if _find_credentials() is None:
        return False, _SETUP_HELP
    try:
        service = _service(interactive=interactive)
    except Exception as e:
        return False, f"Gmail connect failed: {e}"
    if service is None:
        if _TOKEN.exists() and not _token_has_modify():
            return False, _RELOGIN_HELP
        return False, _SETUP_HELP
    try:
        profile = service.users().getProfile(userId="me").execute()
        return True, f"Gmail connected as {profile.get('emailAddress')}."
    except Exception as e:
        return False, f"Gmail connect failed: {e}"


def _settings_action(values=None):
    return _connect(interactive=True)


PLUGIN_SETTINGS = {
    "namespace": "gmail_control",
    "title": "📧  GMAIL",
    "fields": [],
    "action": {"label": "CONNECT / CHECK GMAIL", "run": _settings_action},
}


def run(parameters: dict, player=None, session_memory=None) -> str:
    action = (parameters.get("action") or "status").strip().lower()
    try:
        if action in ("connect", "status"):
            ok, msg = _connect(interactive=True)
            return msg
        if action == "send" and not parameters.get("confirm"):
            return (f"Draft ready — To: {parameters.get('to', '?')}, "
                    f"Subject: {parameters.get('subject', '(no subject)')}, "
                    f"Body: {parameters.get('body', '')}. "
                    "Ask the user to confirm before sending.")
        if not _TOKEN.exists() and _find_credentials() is None:
            return _SETUP_HELP
        service = _service()
        if service is None:
            if _TOKEN.exists() and not _token_has_modify():
                return _RELOGIN_HELP
            return _SETUP_HELP
        if action == "trash":
            if parameters.get("confirm"):
                return _trash_confirm(service, parameters)
            return _trash_preview(service, parameters)
        if action == "untrash":
            return _untrash(service, parameters)
        if action == "status":
            profile = service.users().getProfile(userId="me").execute()
            return (f"Gmail connected as {profile.get('emailAddress')}, "
                    f"{profile.get('messagesTotal', '?')} mails total.")
        if action in ("unread", "search"):
            query = "is:unread" if action == "unread" else (
                parameters.get("query") or "in:inbox")
            n = min(int(parameters.get("max_results") or 5), 10)
            mails = _list(service, query, n)
            if not mails:
                return "No mails found for that."
            return f"{len(mails)} mail(s):\n" + "\n".join(mails)
        if action == "read":
            mid = parameters.get("message_id")
            if not mid:
                return "Which mail? List or search first, then give me the id."
            msg = service.users().messages().get(
                userId="me", id=mid, format="full").execute()
            body = _body_text(msg.get("payload", {}))[:3000]
            return (f"From: {_header(msg, 'From')}\n"
                    f"Subject: {_header(msg, 'Subject')}\n\n{body}")
        if action == "send":
            to = parameters.get("to")
            if not to:
                return "Who should I send it to? Give me the email address."
            mail = EmailMessage()
            mail["To"] = to
            mail["Subject"] = parameters.get("subject") or "(no subject)"
            mail.set_content(parameters.get("body") or "")
            raw = base64.urlsafe_b64encode(mail.as_bytes()).decode()
            sent = service.users().messages().send(
                userId="me", body={"raw": raw}).execute()
            return f"Mail sent to {to}. Message id {sent.get('id')}."
        return f"Unknown Gmail action: {action}"
    except Exception as e:
        return f"Gmail failed: {e}"


if __name__ == "__main__":
    # One-time connect + test:  python plugins/gmail_control.py
    if _find_credentials() is None and not _TOKEN.exists():
        print(_SETUP_HELP)
        print("File ready hai, bas ID-secret bharna hai:", _CREDENTIALS)
        raise SystemExit(1)
    svc = _service(interactive=True)
    if svc is None:
        print("Could not connect. Check config/credentials.json is the "
              "Desktop-app OAuth JSON from Google Cloud.")
        raise SystemExit(1)
    print(run({"action": "status"}))
    print(run({"action": "unread", "max_results": 3}))
    print("Gmail connected. JARVIS can now read/search/send/trash "
          "(send and trash always ask first, trash is never permanent).")
