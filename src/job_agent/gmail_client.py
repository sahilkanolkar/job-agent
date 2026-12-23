"""Gmail access for job-agent: read-only scope, Alerts label only."""
import os
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
EXPECTED_ACCOUNT = "sahil.d.kanolkar@gmail.com"
CONFIG_DIR = Path.home() / ".config" / "job-agent"
CREDENTIALS = CONFIG_DIR / "credentials.json"
TOKEN = CONFIG_DIR / "token.json"
AUTH_PORT = 8765


def _save_token(creds):
    fd = os.open(TOKEN, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())


def get_service():
    creds = None
    if TOKEN.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS), SCOPES)
            creds = flow.run_local_server(port=AUTH_PORT, open_browser=False)
        _save_token(creds)
    service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    account = service.users().getProfile(userId="me").execute()["emailAddress"]
    if account != EXPECTED_ACCOUNT:
        TOKEN.unlink(missing_ok=True)
        raise SystemExit(f"Signed in as {account}, expected {EXPECTED_ACCOUNT}. Token removed.")
    return service


def label_id(service, name):
    for label in service.users().labels().list(userId="me").execute().get("labels", []):
        if label["name"] == name:
            return label["id"]
    raise SystemExit(f"Label '{name}' not found")


if __name__ == "__main__":
    svc = get_service()
    print("Signed in as:", EXPECTED_ACCOUNT)
    msgs = svc.users().messages().list(
        userId="me", labelIds=[label_id(svc, "Alerts")], maxResults=10
    ).execute().get("messages", [])
    print(f"Alerts: {len(msgs)} message(s), showing up to 10")
    for m in msgs:
        meta = svc.users().messages().get(
            userId="me", id=m["id"], format="metadata", metadataHeaders=["From", "Subject"]
        ).execute()
        h = {x["name"]: x["value"] for x in meta["payload"]["headers"]}
        print("-", h.get("From", "?"), "|", h.get("Subject", "?"))
