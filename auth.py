import base64
import os
import pickle
import tempfile

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/contacts"]

_TMP_TOKEN = os.path.join(tempfile.gettempdir(), "gc_token.pickle")
_TMP_CREDS = os.path.join(tempfile.gettempdir(), "gc_credentials.json")


def _detect_cloud() -> bool:
    """Streamlit Community Cloud repoyu /mount/src altına klonlar.
    GC_ENV=cloud|local ortam değişkeni ile elle de belirlenebilir."""
    env = os.environ.get("GC_ENV", "").strip().lower()
    if env in ("cloud", "local"):
        return env == "cloud"
    return os.path.isdir("/mount/src")


IS_CLOUD = _detect_cloud()

EXPIRED_MSG = (
    "Google oturumunun süresi dolmuş veya iptal edilmiş (invalid_grant).\n\n"
    "**Kalıcı çözüm:** Google Cloud Console → OAuth consent screen → "
    "Publishing status'u **In production** yap (Testing modunda token 7 günde ölür).\n\n"
    "**Sonra:** Lokalde proje klasöründe `python auth.py` çalıştır, tarayıcıda giriş yap; "
    "çıkan yeni token'ı hem `.streamlit/secrets.toml` hem Streamlit Cloud → App settings → "
    "Secrets içindeki `REFRESH_TOKEN`'a yapıştır."
)


class AuthExpiredError(Exception):
    """Refresh token geçersiz — kullanıcının yeniden yetki vermesi gerekiyor."""

    def __init__(self, msg: str = EXPIRED_MSG):
        super().__init__(msg)


def _st_secrets():
    try:
        import streamlit as st
        return st.secrets
    except Exception:
        return {}


def _load_token_from_secrets():
    """Secrets'tan refresh_token kullanarak Credentials nesnesi oluştur."""
    try:
        from google.oauth2.credentials import Credentials
        s = _st_secrets()
        refresh_token = s.get("REFRESH_TOKEN", "")
        if not refresh_token:
            return None
        return Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri=s.get("TOKEN_URI", "https://oauth2.googleapis.com/token"),
            client_id=s.get("CLIENT_ID", ""),
            client_secret=s.get("CLIENT_SECRET", ""),
            scopes=["https://www.googleapis.com/auth/contacts"],
        )
    except Exception:
        return None


def _credentials_file() -> str:
    """credentials.json yolunu döndürür; secrets'tan geldiyse /tmp'e yazar."""
    try:
        import json
        s = _st_secrets()
        client_id = s.get("CLIENT_ID", "")
        if client_id:
            data = {"installed": {
                "client_id": client_id,
                "client_secret": s.get("CLIENT_SECRET", ""),
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": s.get("TOKEN_URI", "https://oauth2.googleapis.com/token"),
                "redirect_uris": ["http://localhost"],
            }}
            with open(_TMP_CREDS, "w") as f:
                json.dump(data, f)
            return _TMP_CREDS
    except Exception:
        pass
    if os.path.exists("credentials.json"):
        return "credentials.json"
    return ""


def _load_pickle(path: str):
    try:
        with open(path, "rb") as fh:
            return pickle.load(fh)
    except Exception:
        return None


def get_credentials():
    """Sırayla dener: /tmp token → secrets → token.pickle → (sadece lokal) tarayıcı girişi.

    Bir kaynaktaki refresh token ölmüşse bir sonrakine geçer. Web'de hiçbiri
    çalışmazsa AuthExpiredError fırlatır (sunucuda tarayıcı akışı asılı kalır).
    """
    sources = [
        ("tmp", lambda: _load_pickle(_TMP_TOKEN) if os.path.exists(_TMP_TOKEN) else None),
        ("secrets", _load_token_from_secrets),
        ("pickle", lambda: _load_pickle("token.pickle") if os.path.exists("token.pickle") else None),
    ]
    refresh_failed = False
    for name, loader in sources:
        creds = loader()
        if creds is None:
            continue
        if creds.valid:
            return creds
        if creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError:
                refresh_failed = True
                if name == "tmp":  # bayat önbellek — bir dahakine takılmasın
                    os.remove(_TMP_TOKEN)
                continue
            _save(creds)
            return creds

    if IS_CLOUD:
        if refresh_failed:
            raise AuthExpiredError()
        return None

    # OAuth browser akışı — sadece local dev için
    creds_file = _credentials_file()
    if not creds_file:
        return None

    return _run_browser_flow(creds_file)


def _run_browser_flow(creds_file: str):
    flow = InstalledAppFlow.from_client_secrets_file(creds_file, SCOPES)
    creds = flow.run_local_server(port=0)
    _save(creds)
    # Lokalde kalıcı kopya — yeniden başlatmalarda tekrar giriş istemesin
    with open("token.pickle", "wb") as fh:
        pickle.dump(creds, fh)
    return creds


def has_cloud_token() -> bool:
    """Secrets'ta token var mı? (otomatik giriş kararı için)"""
    try:
        s = _st_secrets()
        return bool(s["REFRESH_TOKEN"])
    except Exception:
        return False


def revoke():
    for path in (_TMP_TOKEN, "token.pickle"):
        if os.path.exists(path):
            os.remove(path)


def _save(creds):
    with open(_TMP_TOKEN, "wb") as fh:
        pickle.dump(creds, fh)


if __name__ == "__main__":
    # Token yenileme yardımcısı (sadece lokalde):  python auth.py
    # Tarayıcıda giriş yaptırır ve yeni REFRESH_TOKEN'ı yazdırır; bunu hem
    # .streamlit/secrets.toml'a hem Streamlit Cloud → Secrets'a yapıştır.
    path = _credentials_file()
    if not path:
        raise SystemExit("credentials.json (veya secrets'ta CLIENT_ID) bulunamadı.")
    new_creds = _run_browser_flow(path)
    print("\nYeni REFRESH_TOKEN (secrets'a yapıştır):\n")
    print(new_creds.refresh_token)
