import uuid

import pytest
from app.core import keys
from app.db import models  # noqa: F401 — регистрирует таблицы
from app.db.base import Base
from app.settings import Settings
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr
from sqlalchemy.engine import make_url

TRICKY_PASSWORD = "p@ss:w/rd%?#'\" ;"


def test_db_url_escapes_password() -> None:
    settings = Settings(pg_host="db", pg_port=5433, app_db_password=SecretStr(TRICKY_PASSWORD))
    url = settings.app_db_url()
    rendered = url.render_as_string(hide_password=False)
    parsed = make_url(rendered)
    assert parsed.password == TRICKY_PASSWORD
    assert (parsed.host, parsed.port, parsed.database) == ("db", 5433, "app")
    assert parsed.drivername == "postgresql+psycopg"


def test_checkpoints_conninfo_escapes_password() -> None:
    settings = Settings(app_db_password=SecretStr(TRICKY_PASSWORD))
    params = conninfo_to_dict(settings.checkpoints_conninfo())
    assert params["password"] == TRICKY_PASSWORD
    assert params["dbname"] == "checkpoints"
    assert params["user"] == "app_user"


def test_every_table_has_indexed_owner_id() -> None:
    assert set(Base.metadata.tables) == {
        "users",
        "jobs",
        "presentations",
        "presentation_versions",
        "documents",
        "chunks",
        "slide_sources",
    }
    for name, table in Base.metadata.tables.items():
        column = table.columns.get("owner_id")
        assert column is not None, f"{name}: нет owner_id"
        assert not column.nullable, f"{name}: owner_id допускает NULL"
        indexed = any("owner_id" in idx.columns for idx in table.indexes) or column.unique
        assert indexed, f"{name}: нет индекса по owner_id"


# ---------------------------------------------------------------- ключи S3


@pytest.mark.parametrize(
    "key",
    [
        "uploads/default/0d1f/abc.pptx",
        "versions/u1/p1/v1.pptx",
        "previews/u1/v1/001.png",
        "parsed/u1/d1.json",
        "images/u1/x.jpg",
    ],
)
def test_valid_keys(key: str) -> None:
    assert keys.validate_key(key) == key


@pytest.mark.parametrize(
    "key",
    [
        "",
        "uploads",
        "uploads/",
        "/uploads/a/b.pptx",
        "uploads/../versions/a.pptx",
        "uploads/a/../../etc/passwd",
        "uploads/a/..hidden",
        "uploads/a/.hidden",
        "uploads\\a\\b.pptx",
        "uploads/a/b c.pptx",
        "uploads/a/b\x00.pptx",
        "uploads/a/b\n.pptx",
        "secrets/a/b.txt",
        "UPLOADS/a/b.pptx",
        "uploads//b.pptx",
        "uploads/" + "a" * 600,
        "uploads/a/файл.pptx",
    ],
)
def test_invalid_keys_rejected(key: str) -> None:
    with pytest.raises(keys.InvalidKeyError):
        keys.validate_key(key)


def test_key_builders() -> None:
    job, pres, ver, doc = (uuid.uuid4() for _ in range(4))
    upload = keys.upload_key("default", job, ".PPTX")
    assert upload.startswith(f"uploads/default/{job}/")
    assert upload.endswith(".pptx")
    assert keys.version_key("u1", pres, ver) == f"versions/u1/{pres}/{ver}.pptx"
    assert keys.preview_key("u1", ver, 3) == f"previews/u1/{ver}/003.png"
    assert keys.parsed_key("u1", doc) == f"parsed/u1/{doc}.json"
    assert keys.owner_of(upload) == "default"
    assert keys.upload_key("u1", job, ".pdf") != keys.upload_key("u1", job, ".pdf")


@pytest.mark.parametrize("owner", ["", "../x", "a/b", "a b", "x" * 65, "владелец"])
def test_bad_owner_rejected(owner: str) -> None:
    with pytest.raises(keys.InvalidKeyError):
        keys.upload_key(owner, uuid.uuid4(), ".pdf")


@pytest.mark.parametrize("ext", ["pdf", ".p/df", "..pdf", ".pdf ", ".toolongext"])
def test_bad_extension_rejected(ext: str) -> None:
    with pytest.raises(keys.InvalidKeyError):
        keys.upload_key("u1", uuid.uuid4(), ext)
