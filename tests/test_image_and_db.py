"""Tests for image preprocessing and the local-art DB helpers."""
import asyncio
import io
import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from custom_components.samsung_frame_art_director.api import (
    DeviceUnavailableError,
    SamsungFrameClient,
)
from custom_components.samsung_frame_art_director.file_access import media_identifier


def _jpeg(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (10, 20, 30)).save(buf, "JPEG")
    return buf.getvalue()


def _cleanup_samsungtvws(available_ids, deleted_ids, current_ids=()):
    """Return a fake TV boundary that records cleanup deletions."""

    current_ids = iter(current_ids)

    class FakeArt:
        def get_current(self):
            content_id = next(current_ids, None)
            if content_id is None:
                return None
            return {"content_id": content_id}

        def available(self):
            return [{"content_id": content_id} for content_id in available_ids]

        def delete_list(self, content_ids):
            deleted_ids.extend(content_ids)

    class FakeTV:
        token = "token"

        def __init__(self, *_args, **_kwargs):
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    return SimpleNamespace(SamsungTVWS=FakeTV)


async def test_preprocess_crop_outputs_target_size(hass):
    client = SamsungFrameClient(hass, "1.2.3.4")
    client.set_resize_mode("crop")
    out = await client.async_preprocess_image(_jpeg(1000, 1500))
    with Image.open(io.BytesIO(out)) as im:
        assert im.size == (3840, 2160)


async def test_tracking_art_migrates_legacy_dimension_columns(hass, tmp_path):
    """Using an older library upgrades columns required by the current schema."""
    db_path = tmp_path / "legacy-art.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE art_library (
                content_id TEXT PRIMARY KEY,
                created_at TIMESTAMP,
                last_displayed_at TIMESTAMP,
                on_tv INTEGER DEFAULT 0,
                is_favorite INTEGER DEFAULT 0,
                tags TEXT,
                category TEXT,
                source_file TEXT,
                deleted_at TIMESTAMP
            )
            """
        )

    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(db_path))
    await client.async_track_art(
        "MY-MIGRATED",
        source_file="/media/frame/library/migrated.jpg",
    )

    with closing(sqlite3.connect(db_path)) as conn, conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(art_library)")}
    assert {"width", "height"} <= columns


async def test_tracking_canonicalizes_source_off_the_event_loop(hass, tmp_path):
    """Local source resolution must not perform filesystem work on HA's loop."""
    event_loop_thread = threading.get_ident()
    canonicalization_threads = []

    def _record_canonicalization(_hass, source):
        canonicalization_threads.append(threading.get_ident())
        return source

    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    with patch(
        "custom_components.samsung_frame_art_director.api."
        "_canonical_source_identity",
        side_effect=_record_canonicalization,
    ):
        await client.async_track_art(
            "MY-OFF-LOOP",
            source_file="/media/frame/library/off-loop.jpg",
        )

    assert canonicalization_threads
    assert all(
        thread_id != event_loop_thread for thread_id in canonicalization_threads
    )


@pytest.mark.parametrize(
    "schema_failure",
    [False, True],
    ids=["success", "schema-error"],
)
async def test_library_operation_closes_its_sqlite_connections(
    tmp_path, schema_failure
):
    """A completed library operation releases every SQLite connection it opened."""
    client = SamsungFrameClient(SimpleNamespace(), "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    client.set_local_db_path(str(tmp_path / "local-art.db"))
    real_connect = sqlite3.connect
    opened_connections = []

    class TrackedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=(), /):
            if schema_failure and "CREATE TABLE IF NOT EXISTS art_library" in sql:
                raise sqlite3.OperationalError("forced schema failure")
            return super().execute(sql, parameters)

    def _tracked_connect(*args, **kwargs):
        kwargs["check_same_thread"] = False
        kwargs["factory"] = TrackedConnection
        connection = real_connect(*args, **kwargs)
        opened_connections.append(connection)
        return connection

    try:
        with patch("sqlite3.connect", side_effect=_tracked_connect):
            if schema_failure:
                with pytest.raises(
                    sqlite3.OperationalError,
                    match="forced schema failure",
                ):
                    await client.async_get_library_data()
            else:
                assert await client.async_get_library_data() == {"items": []}

        assert opened_connections
        for connection in opened_connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                connection.execute("SELECT 1")
    finally:
        for connection in opened_connections:
            connection.close()


async def test_database_migration_preserves_and_canonicalizes_legacy_sources(
    hass, tmp_path
):
    """Legacy provenance remains usable after an in-place schema upgrade."""
    db_path = tmp_path / "legacy-source-art.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE art_library (
                content_id TEXT PRIMARY KEY,
                date_added TIMESTAMP,
                last_seen TIMESTAMP,
                source TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO art_library (content_id, date_added, last_seen, source)
            VALUES (?, ?, ?, ?)
            """,
            (
                "MY-LEGACY",
                "2025-01-01T10:00:00",
                "2025-02-02T11:00:00",
                "HTTPS://Render.Local:443/gallery/../sunrise.jpg#preview",
            ),
        )

    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(db_path))
    await client.async_initialize_database()

    with closing(sqlite3.connect(db_path)) as conn, conn:
        migrated = conn.execute(
            """
            SELECT created_at, last_displayed_at, source_file
            FROM art_library WHERE content_id = ?
            """,
            ("MY-LEGACY",),
        ).fetchone()

    assert migrated == (
        "2025-01-01T10:00:00",
        "2025-02-02T11:00:00",
        "https://render.local/sunrise.jpg",
    )


async def test_database_migration_canonicalizes_existing_source_file(hass, tmp_path):
    """A current-schema source alias is normalized during the DB upgrade."""
    db_path = tmp_path / "aliased-source-art.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE art_library (
                content_id TEXT PRIMARY KEY,
                source_file TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO art_library (content_id, source_file) VALUES (?, ?)",
            (
                "MY-ALIASED",
                "HTTPS://Render.Local:443/gallery/../sunrise.jpg#preview",
            ),
        )

    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(db_path))
    await client.async_initialize_database()

    with closing(sqlite3.connect(db_path)) as conn, conn:
        source_file = conn.execute(
            "SELECT source_file FROM art_library WHERE content_id = ?",
            ("MY-ALIASED",),
        ).fetchone()[0]

    assert source_file == "https://render.local/sunrise.jpg"


async def test_preprocess_fit_outputs_target_size(hass):
    client = SamsungFrameClient(hass, "1.2.3.4")
    client.set_resize_mode("fit")
    out = await client.async_preprocess_image(_jpeg(1000, 1500))
    with Image.open(io.BytesIO(out)) as im:
        assert im.size == (3840, 2160)


async def test_upload_image_returns_tv_content_id(hass):
    """Upload returns the TV ID, persists a refreshed token, and closes sockets."""
    art_clients = []
    persisted_tokens = []

    class FakeArt:
        def __init__(self):
            self.token = "OLD"
            self.token_file = "obsolete-token-file"
            self.closed = False
            art_clients.append(self)

        def supported(self):
            return True

        def get_artmode(self):
            return "on"

        def get_current(self):
            return {"content_id": "MY-CONTENT-123"}

        def available(self):
            return []

        def upload(self, _image, **_kwargs):
            assert self.token is None
            assert self.token_file is None
            self.token = "NEW"
            return "MY-CONTENT-123"

        def select_image(self, _content_id, *, show=True):
            return show

        def change_matte(self, *_args, **_kwargs):
            return True

        def close(self):
            self.closed = True

    class FakeTV:
        def __init__(self, *_args, **kwargs):
            self.token = kwargs.get("token")
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    fake_samsungtvws = SimpleNamespace(SamsungTVWS=FakeTV)
    client = SamsungFrameClient(hass, "1.2.3.4", token="OLD")
    client.set_token_persister(persisted_tokens.append)

    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        content_id = await client.async_upload_image(_jpeg(100, 100))

    assert content_id == "MY-CONTENT-123"
    assert persisted_tokens == ["NEW"]
    assert art_clients
    assert all(art.closed for art in art_clients)


async def test_upload_selection_timeout_does_not_duplicate_upload(hass):
    """A post-upload selection timeout must not upload the image again."""
    upload_calls = 0

    class FakeArt:
        def supported(self):
            return True

        def get_artmode(self):
            return "on"

        def upload(self, _image, **_kwargs):
            nonlocal upload_calls
            upload_calls += 1
            return f"MY-CONTENT-{upload_calls}"

        def select_image(self, _content_id, *, show=True):
            assert show is True
            time.sleep(0.2)

        def change_matte(self, *_args, **_kwargs):
            return True

    class FakeTV:
        token = "token"

        def __init__(self, *_args, **_kwargs):
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    fake_samsungtvws = SimpleNamespace(SamsungTVWS=FakeTV)
    client = SamsungFrameClient(hass, "1.2.3.4")
    real_wait_for = asyncio.wait_for

    async def short_wait_for(awaitable, timeout):
        return await real_wait_for(awaitable, timeout=0.05)

    with (
        patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}),
        patch(
            "custom_components.samsung_frame_art_director.api.asyncio.wait_for",
            side_effect=short_wait_for,
        ),
    ):
        content_id = await client.async_upload_image(_jpeg(100, 100))

    assert content_id == "MY-CONTENT-1"
    assert upload_calls == 1


@pytest.mark.parametrize("matte", ["none", "shadowbox_polar"])
async def test_upload_matte_fallback_does_not_overwrite_portrait_matte(
    hass,
    matte,
):
    """LS03D/F accepts a landscape matte when portrait matte is omitted."""
    matte_calls = []
    applied_mattes = []

    class FakeResponseError(Exception):
        pass

    class FakeArt:
        token = "token"

        def supported(self):
            return True

        def get_artmode(self):
            return "on"

        def upload(self, _image, **_kwargs):
            return "MY-MATTE"

        def select_image(self, _content_id, *, show=True):
            assert show is True

        def change_matte(
            self,
            content_id,
            matte_id=None,
            portrait_matte=None,
        ):
            matte_calls.append((content_id, matte_id, portrait_matte))
            if portrait_matte is not None:
                raise FakeResponseError(
                    "`change_matte` request failed with error number -7"
                )
            applied_mattes.append(matte_id)

        def close(self):
            return None

    class FakeTV:
        token = "token"

        def __init__(self, *_args, **_kwargs):
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    fake_samsungtvws = SimpleNamespace(SamsungTVWS=FakeTV)
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")

    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        content_id = await client.async_upload_image(
            _jpeg(100, 100),
            matte=matte,
        )

    assert content_id == "MY-MATTE"
    assert matte_calls == [("MY-MATTE", matte, None)]
    assert applied_mattes == [matte]


async def test_upload_reuses_existing_content_for_the_same_source(hass, tmp_path):
    """An already uploaded source is selected instead of uploaded again."""
    upload_calls = 0
    matte_calls = []
    selected_ids = []

    class FakeArt:
        token = "token"

        def supported(self):
            return True

        def get_artmode(self):
            return "on"

        def get_current(self):
            return {"content_id": "MY-EXISTING"}

        def available(self):
            return [{"content_id": "MY-EXISTING"}]

        def upload(self, _image, **_kwargs):
            nonlocal upload_calls
            upload_calls += 1
            return "MY-NEW"

        def select_image(self, content_id, *, show=True):
            assert show is True
            selected_ids.append(content_id)

        def change_matte(self, content_id, matte_id=None, portrait_matte=None):
            matte_calls.append((content_id, matte_id, portrait_matte))

        def close(self):
            return None

    class FakeTV:
        token = "token"

        def __init__(self, *_args, **_kwargs):
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    source_file = "/media/frame/library/sunrise.jpg"
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    await client.async_track_art("MY-EXISTING", source_file=source_file)

    fake_samsungtvws = SimpleNamespace(SamsungTVWS=FakeTV)
    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        content_id = await client.async_upload_image(
            _jpeg(100, 100),
            matte="shadowbox_polar",
            source_file=source_file,
        )

    assert content_id == "MY-EXISTING"
    assert upload_calls == 0
    assert matte_calls == [("MY-EXISTING", "shadowbox_polar", None)]
    assert selected_ids == ["MY-EXISTING"]


async def test_upload_reuse_propagates_matte_failure_without_upload(hass, tmp_path):
    """A reused image cannot report success when its requested matte failed."""
    upload_calls = 0

    class FakeResponseError(Exception):
        pass

    class FakeArt:
        token = "token"

        def available(self):
            return [{"content_id": "MY-EXISTING"}]

        def upload(self, _image, **_kwargs):
            nonlocal upload_calls
            upload_calls += 1
            return "MY-NEW"

        def select_image(self, _content_id, *, show=True):
            assert show is True

        def change_matte(self, _content_id, matte_id=None):
            raise FakeResponseError(f"matte rejected: {matte_id}")

        def close(self):
            return None

    class FakeTV:
        token = "token"

        def __init__(self, *_args, **_kwargs):
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    source_file = "/media/frame/library/sunrise.jpg"
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    await client.async_track_art("MY-EXISTING", source_file=source_file)

    fake_samsungtvws = SimpleNamespace(SamsungTVWS=FakeTV)
    with (
        patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}),
        pytest.raises(FakeResponseError, match="matte rejected"),
    ):
        await client.async_upload_image(
            _jpeg(100, 100),
            matte="shadowbox_polar",
            source_file=source_file,
        )

    assert upload_calls == 0


async def test_upload_does_not_reuse_source_missing_from_target_tv(hass, tmp_path):
    """A source mapping from another TV cannot suppress a required upload."""
    upload_calls = 0
    selected_ids = []

    class FakeArt:
        token = "token"

        def supported(self):
            return True

        def get_artmode(self):
            return "on"

        def get_current(self):
            return {"content_id": "MY-NEW"}

        def available(self):
            return []

        def upload(self, _image, **_kwargs):
            nonlocal upload_calls
            upload_calls += 1
            return "MY-NEW"

        def select_image(self, content_id, *, show=True, **_kwargs):
            assert show is True
            selected_ids.append(content_id)

        def close(self):
            return None

    class FakeTV:
        token = "token"

        def __init__(self, *_args, **_kwargs):
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    source_file = "/media/frame/library/sunrise.jpg"
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    await client.async_track_art("MY-OTHER-TV", source_file=source_file)

    fake_samsungtvws = SimpleNamespace(SamsungTVWS=FakeTV)
    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        content_id = await client.async_upload_image(
            _jpeg(100, 100),
            source_file=source_file,
        )

    assert content_id == "MY-NEW"
    assert upload_calls == 1
    assert selected_ids == ["MY-NEW"]


async def test_upload_checks_all_source_ids_for_the_target_tv(hass, tmp_path):
    """The target-TV list wins over stale global DB state from another TV."""
    upload_calls = 0
    selected_ids = []

    class FakeArt:
        token = "token"

        def available(self):
            return [{"content_id": "MY-THIS-TV"}]

        def upload(self, _image, **_kwargs):
            nonlocal upload_calls
            upload_calls += 1
            return "MY-NEW"

        def select_image(self, content_id, *, show=True, **_kwargs):
            assert show is True
            selected_ids.append(content_id)

        def close(self):
            return None

    class FakeTV:
        token = "token"

        def __init__(self, *_args, **_kwargs):
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    source_file = "/media/frame/library/sunrise.jpg"
    db_path = tmp_path / "art.db"
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(db_path))
    await client.async_track_art("MY-THIS-TV", source_file=source_file)
    await client.async_track_art("MY-OTHER-TV", source_file=source_file)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE art_library SET last_displayed_at = ?, on_tv = 0 "
            "WHERE content_id = ?",
            (1, "MY-THIS-TV"),
        )
        conn.execute(
            "UPDATE art_library SET last_displayed_at = ? WHERE content_id = ?",
            (2, "MY-OTHER-TV"),
        )

    fake_samsungtvws = SimpleNamespace(SamsungTVWS=FakeTV)
    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        content_id = await client.async_upload_image(
            _jpeg(100, 100),
            source_file=source_file,
        )

    assert content_id == "MY-THIS-TV"
    assert upload_calls == 0
    assert selected_ids == ["MY-THIS-TV"]


async def test_upload_does_not_duplicate_when_reuse_check_fails(hass, tmp_path):
    """A transient target-TV check failure must not trigger a fresh upload."""
    upload_calls = 0
    client_timeouts = []

    class FakeArt:
        token = "token"

        def available(self):
            raise ConnectionError("target TV unavailable")

        def upload(self, _image, **_kwargs):
            nonlocal upload_calls
            upload_calls += 1
            return "MY-NEW"

        def close(self):
            return None

    class FakeTV:
        token = "token"

        def __init__(self, *_args, **kwargs):
            client_timeouts.append(kwargs.get("timeout"))
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    source_file = "/media/frame/library/sunrise.jpg"
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    await client.async_track_art("MY-EXISTING", source_file=source_file)

    fake_samsungtvws = SimpleNamespace(SamsungTVWS=FakeTV)
    with (
        patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}),
        pytest.raises(ConnectionError, match="target TV unavailable"),
    ):
        await client.async_upload_image(
            _jpeg(100, 100),
            source_file=source_file,
        )

    assert upload_calls == 0
    assert client_timeouts == [30]


async def test_upload_does_not_proceed_when_source_lookup_fails(hass, tmp_path):
    """A DB error cannot be mistaken for proof that the source is absent."""
    source_file = "/media/frame/library/sunrise.jpg"
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    await client.async_track_art("MY-EXISTING", source_file=source_file)

    with (
        patch("sqlite3.connect", side_effect=sqlite3.OperationalError("locked")),
        patch.object(
            client,
            "async_preprocess_image",
            side_effect=AssertionError("upload path reached"),
        ),
        pytest.raises(sqlite3.OperationalError, match="locked"),
    ):
        await client.async_upload_image(
            _jpeg(100, 100),
            source_file=source_file,
        )


async def test_cancelled_reuse_check_does_not_leave_an_art_worker(hass, tmp_path):
    """Cancellation waits for the blocking Art worker before releasing lock."""
    check_started = threading.Event()
    release_check = threading.Event()
    worker_finished = threading.Event()

    class FakeArt:
        token = "token"

        def available(self):
            check_started.set()
            release_check.wait(timeout=1)
            return [{"content_id": "MY-EXISTING"}]

        def select_image(self, _content_id, *, show=True, **_kwargs):
            assert show is True
            worker_finished.set()

        def close(self):
            return None

    class FakeTV:
        token = "token"

        def __init__(self, *_args, **_kwargs):
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    source_file = "/media/frame/library/sunrise.jpg"
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    await client.async_track_art("MY-EXISTING", source_file=source_file)

    fake_samsungtvws = SimpleNamespace(SamsungTVWS=FakeTV)
    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        task = asyncio.create_task(
            client.async_upload_image(
                _jpeg(100, 100),
                source_file=source_file,
            )
        )
        await asyncio.to_thread(check_started.wait, 1)
        assert check_started.is_set()

        task.cancel()
        await asyncio.sleep(0.05)
        worker_is_contained = not task.done()
        release_check.set()

        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.to_thread(worker_finished.wait, 1)

    assert worker_is_contained
    assert worker_finished.is_set()


async def test_concurrent_uploads_create_only_one_tv_copy(hass, tmp_path):
    """Concurrent first displays of one source share the first TV upload."""
    upload_calls = 0
    uploaded_ids = []

    class FakeArt:
        token = "token"

        def supported(self):
            return True

        def get_artmode(self):
            return "on"

        def available(self):
            return [{"content_id": content_id} for content_id in uploaded_ids]

        def upload(self, _image, **_kwargs):
            nonlocal upload_calls
            upload_calls += 1
            content_id = f"MY-NEW-{upload_calls}"
            uploaded_ids.append(content_id)
            return content_id

        def select_image(self, _content_id, *, show=True, **_kwargs):
            assert show is True

        def close(self):
            return None

    class FakeTV:
        token = "token"

        def __init__(self, *_args, **_kwargs):
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    source_file = "/media/frame/library/sunrise.jpg"
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))

    fake_samsungtvws = SimpleNamespace(SamsungTVWS=FakeTV)
    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        results = await asyncio.gather(
            client.async_upload_image(
                _jpeg(100, 100),
                source_file=source_file,
            ),
            client.async_upload_image(
                _jpeg(100, 100),
                source_file=source_file,
            ),
        )

    assert results == ["MY-NEW-1", "MY-NEW-1"]
    assert upload_calls == 1


@pytest.mark.parametrize(
    "source_aliases",
    [
        (
            "/media/frame/library/paintings/../sunrise.jpg",
            "/media/frame/library/sunrise.jpg",
        ),
        (
            "HTTPS://Render.Local:443/gallery/../sunrise.jpg#preview",
            "https://render.local/sunrise.jpg",
        ),
    ],
)
async def test_upload_reuses_content_for_equivalent_source_paths(
    hass, tmp_path, source_aliases
):
    """Harmless local and URL aliases identify one tracked upload."""
    upload_calls = 0
    uploaded_ids = []

    class FakeArt:
        token = "token"

        def available(self):
            return [{"content_id": content_id} for content_id in uploaded_ids]

        def upload(self, _image, **_kwargs):
            nonlocal upload_calls
            upload_calls += 1
            content_id = f"MY-NEW-{upload_calls}"
            uploaded_ids.append(content_id)
            return content_id

        def select_image(self, _content_id, *, show=True, **_kwargs):
            assert show is True

        def close(self):
            return None

    class FakeTV:
        token = "token"

        def __init__(self, *_args, **_kwargs):
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))

    fake_samsungtvws = SimpleNamespace(SamsungTVWS=FakeTV)
    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        results = [
            await client.async_upload_image(_jpeg(100, 100), source_file=source)
            for source in source_aliases
        ]

    assert results == ["MY-NEW-1", "MY-NEW-1"]
    assert upload_calls == 1


async def test_cleanup_never_deletes_manual_tv_art(hass, tmp_path):
    """Automatic cleanup only deletes art with integration provenance."""
    deleted_ids = []

    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    await client.async_track_art("MY-MANUAL")
    await client.async_track_art(
        "MY-INTEGRATION",
        source_file="/media/frame/library/managed.jpg",
    )

    fake_samsungtvws = _cleanup_samsungtvws(
        ["MY-MANUAL", "MY-INTEGRATION"],
        deleted_ids,
    )
    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        summary = await client.async_cleanup_storage(
            max_items=0,
            only_integration_managed=False,
            preserve_current=False,
        )

    assert summary["deleted"] == ["MY-INTEGRATION"]
    assert deleted_ids == ["MY-INTEGRATION"]


async def test_cleanup_retries_tv_deletion_without_forgetting_database_state(
    hass, tmp_path
):
    """A failed TV deletion remains tracked and succeeds on a later cleanup."""
    deletion_fails = True
    deleted_ids = []

    class FakeArt:
        def get_current(self):
            return {"content_id": "MY-OTHER"}

        def available(self):
            return [{"content_id": "MY-RETRY"}]

        def delete_list(self, content_ids):
            if deletion_fails:
                raise ConnectionError("TV rejected batch delete")
            deleted_ids.extend(content_ids)

        def delete(self, content_id):
            if deletion_fails:
                raise ConnectionError("TV rejected delete")
            deleted_ids.append(content_id)

    class FakeTV:
        token = "token"

        def __init__(self, *_args, **_kwargs):
            self._art = FakeArt()

        def art(self):
            return self._art

        def close(self):
            return None

    db_path = tmp_path / "art.db"
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(db_path))
    await client.async_track_art(
        "MY-RETRY",
        source_file="/media/frame/library/retry.jpg",
    )

    fake_samsungtvws = SimpleNamespace(SamsungTVWS=FakeTV)
    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        failed = await client.async_cleanup_storage(
            max_items=0,
            preserve_current=False,
        )
        with closing(sqlite3.connect(db_path)) as conn, conn:
            failed_row = conn.execute(
                "SELECT on_tv, deleted_at FROM art_library WHERE content_id=?",
                ("MY-RETRY",),
            ).fetchone()

        deletion_fails = False
        retried = await client.async_cleanup_storage(
            max_items=0,
            preserve_current=False,
        )

    with closing(sqlite3.connect(db_path)) as conn, conn:
        retried_row = conn.execute(
            "SELECT on_tv, deleted_at FROM art_library WHERE content_id=?",
            ("MY-RETRY",),
        ).fetchone()

    assert failed["deleted"] == []
    assert failed["errors"]
    assert failed_row == (1, None)
    assert retried["deleted"] == ["MY-RETRY"]
    assert deleted_ids == ["MY-RETRY"]
    assert retried_row[0] == 0
    assert retried_row[1] is not None


async def test_cleanup_max_items_counts_only_managed_tv_art(hass, tmp_path):
    """Manual TV art must not force managed art below its configured limit."""
    deleted_ids = []
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    for content_id in ("MY-MANAGED-1", "MY-MANAGED-2"):
        await client.async_track_art(
            content_id,
            source_file=f"/media/frame/library/{content_id}.jpg",
        )

    available_ids = ["MY-MANUAL-1", "MY-MANUAL-2", "MY-MANAGED-1", "MY-MANAGED-2"]
    fake_samsungtvws = _cleanup_samsungtvws(available_ids, deleted_ids)
    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        summary = await client.async_cleanup_storage(
            max_items=2,
            preserve_current=False,
        )

    assert summary["to_delete"] == []
    assert summary["deleted"] == []
    assert deleted_ids == []


@pytest.mark.parametrize("dry_run", [False, True])
async def test_cleanup_preserving_unknown_current_art_fails_closed(
    hass, tmp_path, dry_run
):
    """Cleanup must not plan or perform deletion when current art is unknown."""
    deleted_ids = []
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    await client.async_track_art(
        "MY-MANAGED",
        source_file="/media/frame/library/managed.jpg",
    )

    fake_samsungtvws = _cleanup_samsungtvws(["MY-MANAGED"], deleted_ids)
    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        summary = await client.async_cleanup_storage(
            max_items=0,
            preserve_current=True,
            dry_run=dry_run,
        )

    assert summary["to_delete"] == []
    assert summary["deleted"] == []
    assert summary["errors"] == [
        "Current artwork could not be determined; deletion aborted"
    ]
    assert deleted_ids == []


@pytest.mark.parametrize("dry_run", [False, True])
async def test_cleanup_aborts_when_current_art_becomes_unknown_before_deletion(
    hass, tmp_path, dry_run
):
    """A partial second TV response must not bypass current-art protection."""
    deleted_ids = []
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    await client.async_track_art(
        "MY-MANAGED",
        source_file="/media/frame/library/managed.jpg",
    )

    fake_samsungtvws = _cleanup_samsungtvws(
        ["MY-MANAGED"],
        deleted_ids,
        current_ids=["MY-OTHER", None],
    )
    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        summary = await client.async_cleanup_storage(
            max_items=0,
            preserve_current=True,
            dry_run=dry_run,
        )

    assert summary["to_delete"] == []
    assert summary["deleted"] == []
    assert summary["errors"] == [
        "Current artwork could not be revalidated; deletion aborted"
    ]
    assert deleted_ids == []


@pytest.mark.parametrize("dry_run", [False, True])
async def test_cleanup_revalidates_changed_current_art_in_both_modes(
    hass, tmp_path, dry_run
):
    """Dry-run and destructive planning protect the same latest current art."""
    deleted_ids = []
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    await client.async_track_art(
        "MY-MANAGED",
        source_file="/media/frame/library/managed.jpg",
    )

    fake_samsungtvws = _cleanup_samsungtvws(
        ["MY-MANAGED"],
        deleted_ids,
        current_ids=["MY-OTHER", "MY-MANAGED"],
    )
    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        summary = await client.async_cleanup_storage(
            max_items=0,
            preserve_current=True,
            dry_run=dry_run,
        )

    assert summary["to_delete"] == []
    assert summary["deleted"] == []
    assert summary["errors"] == []
    assert summary["skipped_current"] == ["MY-OTHER", "MY-MANAGED"]
    assert deleted_ids == []


async def test_cleanup_without_provenance_db_deletes_nothing(hass):
    """Cleanup fails closed when no provenance database is configured."""
    deleted_ids = []
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    fake_samsungtvws = _cleanup_samsungtvws(["MY-MANUAL"], deleted_ids)

    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        summary = await client.async_cleanup_storage(
            max_items=0,
            only_integration_managed=False,
            preserve_current=False,
        )

    assert summary["to_delete"] == []
    assert summary["deleted"] == []
    assert deleted_ids == []


async def test_cleanup_dry_run_excludes_manual_tv_art(hass, tmp_path):
    """The reported dry-run scenario contains no manual deletion candidates."""
    deleted_ids = []
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(tmp_path / "art.db"))
    await client.async_track_art("MY-MANUAL")
    fake_samsungtvws = _cleanup_samsungtvws(["MY-MANUAL"], deleted_ids)

    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        summary = await client.async_cleanup_storage(
            max_items=0,
            only_integration_managed=False,
            preserve_current=False,
            dry_run=True,
        )

    assert summary["to_delete"] == []
    assert summary["deleted"] == []
    assert deleted_ids == []


async def test_get_state_reports_unavailable_without_tv(hass):
    """A failed poll must make the coordinator unavailable, not look empty."""
    client = SamsungFrameClient(hass, "127.0.0.1")
    with (
        patch.object(client, "_make_tv", side_effect=OSError("TV offline")),
        pytest.raises(DeviceUnavailableError, match="State refresh"),
    ):
        await client.async_get_state()
    assert client.is_connected is False


async def test_entry_databases_share_local_art_without_sharing_tv_state(
    hass, tmp_path
):
    """Local metadata is shared while Samsung content IDs stay per Frame."""
    shared_path = tmp_path / "shared-local.db"
    first = SamsungFrameClient(hass, "frame-a.local")
    second = SamsungFrameClient(hass, "frame-b.local")
    first.set_db_path(str(tmp_path / "frame-a.db"))
    second.set_db_path(str(tmp_path / "frame-b.db"))
    first.set_local_db_path(str(shared_path))
    second.set_local_db_path(str(shared_path))
    await first.async_initialize_database()
    await second.async_initialize_database()

    image_path = Path(hass.config.path("www", "shared.png"))
    image_path.parent.mkdir(parents=True, exist_ok=True)
    image_path.write_bytes(b"shared")
    await first.async_add_local_art(
        str(image_path), "shared", "shared", 1, 1, 6
    )
    await first.async_track_art("MY-SAME", source_file=str(image_path))
    await second.async_track_art("MY-SAME", source_file=str(image_path))

    first_items = (await first.async_get_library_data())["items"]
    second_items = (await second.async_get_library_data())["items"]
    assert [item["id"] for item in first_items] == [
        item["id"] for item in second_items
    ]
    with closing(sqlite3.connect(tmp_path / "frame-a.db")) as connection, connection:
        assert connection.execute(
            "SELECT content_id FROM art_library"
        ).fetchall() == [("MY-SAME",)]
    with closing(sqlite3.connect(tmp_path / "frame-b.db")) as connection, connection:
        assert connection.execute(
            "SELECT content_id FROM art_library"
        ).fetchall() == [("MY-SAME",)]


async def test_get_state_retains_art_token_and_closes_art_socket(hass):
    """State polling keeps a rotated Art token and closes its child socket."""
    art_clients = []
    tv_clients = []
    persisted_tokens = []

    class FakeArt:
        def __init__(self):
            self.token = "OLD"
            self.closed = False
            art_clients.append(self)

        def get_artmode(self):
            self.token = "NEW"
            return "on"

        def get_current(self):
            return {"content_id": "MY-CURRENT"}

        def close(self):
            self.closed = True

    class FakeTV:
        token = "OLD"

        def __init__(self, *_args, **_kwargs):
            self.closed = False
            tv_clients.append(self)

        def art(self):
            return FakeArt()

        def close(self):
            self.closed = True

    fake_samsungtvws = SimpleNamespace(SamsungTVWS=FakeTV)
    client = SamsungFrameClient(hass, "1.2.3.4", token="OLD")
    client.set_token_persister(persisted_tokens.append)

    with patch.dict(sys.modules, {"samsungtvws": fake_samsungtvws}):
        state = await client.async_get_state()

    assert state == {"status": "on", "content_id": "MY-CURRENT"}
    assert persisted_tokens == ["NEW"]
    assert len(art_clients) == 1
    assert art_clients[0].closed is True
    assert tv_clients[0].closed is True


def test_manifest_requires_pypi_samsungtvws():
    # HACS/hassfest discourage git+ requirements. Guard against regressing to a
    # VCS dependency: the requirement must resolve from PyPI.
    import json
    from pathlib import Path

    manifest = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "custom_components"
            / "samsung_frame_art_director"
            / "manifest.json"
        ).read_text(encoding="utf-8")
    )
    reqs = manifest["requirements"]
    assert any(r.startswith("samsungtvws") for r in reqs)
    assert not any("git+" in r or "@git" in r for r in reqs), reqs


async def test_local_art_crud(hass, tmp_path):
    client = SamsungFrameClient(hass, "1.2.3.4")
    client.set_db_path(str(tmp_path / "art.db"))
    local_path = Path(hass.config.path("www", "a.jpg"))
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_bytes(_jpeg(10, 10))

    await client.async_add_local_art(
        str(local_path), "tag1,tag2", "desc", 100, 100, local_path.stat().st_size
    )

    paths = await client.async_get_local_art_paths()
    assert str(local_path) in paths

    data = await client.async_get_library_data()
    assert data["items"][0]["id"].startswith("local-")
    assert data["items"][0]["name"] == "a.jpg"
    assert data["items"][0]["content_type"] == "image/jpeg"
    assert "source" not in data["items"][0]
    assert str(local_path.resolve()) not in repr(data)

    assert await client.async_remove_local_art_by_path(str(local_path))
    assert await client.async_get_local_art_paths() == []


async def test_delete_art_accepts_only_an_opaque_tracked_identifier(hass, tmp_path):
    """The delete boundary refuses a raw path even when that file exists."""
    client = SamsungFrameClient(hass, "1.2.3.4")
    client.set_db_path(str(tmp_path / "art.db"))
    local_path = Path(hass.config.path("www", "protected.jpg"))
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_bytes(_jpeg(10, 10))
    await client.async_add_local_art(
        str(local_path), "test", "protected", 10, 10, local_path.stat().st_size
    )

    assert await client.async_delete_art(str(local_path)) is False
    assert local_path.exists()
    assert (await client.async_get_library_data())["items"]


async def test_delete_art_removes_an_opaque_tracked_local_item(hass, tmp_path):
    """A database-backed media ID deletes its file and library record together."""
    client = SamsungFrameClient(hass, "1.2.3.4")
    client.set_db_path(str(tmp_path / "art.db"))
    local_path = Path(hass.config.path("www", "delete-me.jpg"))
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_bytes(_jpeg(10, 10))
    await client.async_add_local_art(
        str(local_path), "test", "delete", 10, 10, local_path.stat().st_size
    )
    media_id = (await client.async_get_library_data())["items"][0]["id"]

    assert await client.async_delete_art(media_id) is True
    assert not local_path.exists()
    assert (await client.async_get_library_data())["items"] == []


async def test_delete_art_keeps_database_record_when_disk_delete_fails(
    hass,
    tmp_path,
):
    """A failed file deletion remains visible so the user can retry it."""
    client = SamsungFrameClient(hass, "1.2.3.4")
    client.set_db_path(str(tmp_path / "art.db"))
    local_path = Path(hass.config.path("www", "busy.jpg"))
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_bytes(_jpeg(10, 10))
    await client.async_add_local_art(
        str(local_path), "test", "busy", 10, 10, local_path.stat().st_size
    )
    media_id = (await client.async_get_library_data())["items"][0]["id"]

    with patch("pathlib.Path.unlink", side_effect=PermissionError("busy")):
        assert await client.async_delete_art(media_id) is False

    assert (await client.async_get_library_data())["items"][0]["id"] == media_id


async def test_delete_art_refuses_a_tracked_out_of_root_file(hass, tmp_path):
    """Even a database row cannot authorize deletion outside trusted HA roots."""
    client = SamsungFrameClient(hass, "1.2.3.4")
    client.set_db_path(str(tmp_path / "art.db"))
    config_root = Path(hass.config.path())
    outside = config_root.with_name(f"{config_root.name}-outside") / "keep.jpg"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_bytes(_jpeg(10, 10))
    await client.async_add_local_art(
        str(outside), "test", "outside", 10, 10, outside.stat().st_size
    )

    assert await client.async_delete_art(media_identifier(outside)) is False
    assert outside.exists()
    assert str(outside) in await client.async_get_local_art_paths()


async def test_folder_rotation_rejects_a_prefix_collision(hass):
    """A similarly named directory cannot pass the folder rotation boundary."""
    client = SamsungFrameClient(hass, "1.2.3.4")
    config_root = Path(hass.config.path())
    outside = config_root.with_name(f"{config_root.name}-outside-rotation")
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "art.jpg").write_bytes(_jpeg(10, 10))
    client.async_upload_image = AsyncMock()

    assert await client.async_rotate_from_folder(str(outside)) is False
    client.async_upload_image.assert_not_awaited()


async def test_rotate_favorites_reads_db_off_event_loop(hass, tmp_path):
    """Favorite filtering must not run blocking SQLite on the event loop."""
    db_path = tmp_path / "art.db"
    client = SamsungFrameClient(hass, "1.2.3.4", token="token")
    client.set_db_path(str(db_path))
    await client.async_initialize_database()
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executemany(
            "INSERT INTO art_library (content_id, on_tv, is_favorite) VALUES (?, ?, ?)",
            [("MY-FAVORITE", 1, 1), ("MY-OTHER", 1, 0)],
        )

    loop_thread = threading.get_ident()
    db_threads: list[int] = []
    original_get_db = client._get_db

    def _tracking_get_db():
        db_threads.append(threading.get_ident())
        return original_get_db()

    client._get_db = _tracking_get_db
    client._async_select_image_id = AsyncMock(return_value="MY-FAVORITE")

    assert await client.async_rotate_art(source="favorites") is True

    client._async_select_image_id.assert_awaited_once()
    assert client._async_select_image_id.await_args.args[0] == "MY-FAVORITE"
    assert db_threads, "expected the rotation to read the library DB"
    assert loop_thread not in db_threads
