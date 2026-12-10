import io
import os

import pytest
from cryptography.fernet import Fernet
from PIL import Image

from social.config import Settings
from social.connections import requested_scopes, store_tokens
from social.db import Base, make_engine, now, sessions
from social.facts import load_facts
from social.models import Account
from social.publishing.pipeline import bootstrap, draft, generate
from social.storage import ingest


@pytest.fixture
def browser_binary():
    binary = os.getenv("BROWSER_BINARY")
    if not binary:
        pytest.skip("BROWSER_BINARY is not configured")
    return binary


@pytest.fixture(autouse=True)
def unsaved_usage():
    """AI requests are recorded in memory until saved; no test sees another test's."""
    from social.reporting import usage

    usage.reset()
    yield
    usage.reset()


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        media_dir=tmp_path / "media",
        watch_dir=tmp_path / "inbox",
        token_encryption_key=Fernet.generate_key().decode(),
        session_secret="test-session-secret",
    )


@pytest.fixture
def db(settings):
    engine = make_engine(settings.database_url)
    Base.metadata.create_all(engine)
    with sessions(engine)() as session:
        bootstrap(session)
        yield session
    engine.dispose()


@pytest.fixture
def connect_x_ads(db, settings):
    def connect():
        settings.app_base_url = "https://studio.example.test"
        settings.x_client_id, settings.x_client_secret = "studio-app", settings.token_encryption_key
        account = db.get(Account, "x")
        account.external_id, account.validated_at = "studio-user", now()
        store_tokens(db, settings, account, {
            "access_token": "shared-x-token", "refresh_token": "shared-x-refresh", "expires_in": 7200,
            "scope": requested_scopes(settings, "x") + " ads.read ads.write",
        })
        db.commit()
        return account

    return connect


@pytest.fixture
def assets(db, settings):
    stream = io.BytesIO()
    Image.new("RGB", (720, 720), "green").save(stream, format="JPEG", comment=b"provenance fixture")
    asset = ingest(
        db, settings, stream.getvalue(), "company.jpg", rights="Owned by company", tags={"product": "demo"}
    )
    db.commit()
    return [asset]


@pytest.fixture
def house_logo(db, settings):
    """The Tudelu logo every video ends on; videos can't be made without one in the library."""
    stream = io.BytesIO()
    Image.new("RGBA", (400, 100), (23, 61, 53, 255)).save(stream, format="PNG")
    asset = ingest(db, settings, stream.getvalue(), "house-logo.png", rights="public", tags={"brand_logo": True})
    db.commit()
    return asset


@pytest.fixture
def post(db, settings, assets):
    facts = load_facts(db, settings.facts_path)
    p = draft(db, "linkedin", "test", [a.id for a in assets], facts.id, product="demo", human_review_required=False)
    generate(db, settings, p)
    return p
