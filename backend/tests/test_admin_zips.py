from datetime import timedelta
import zipfile

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.admin as admin
import app.services as services
from app.models import Asset, Base, Task, User, Wallet
from app.services import create_internal_batch_zip, now, serialize_datetime


class FakeLocalStorage:
    is_remote = False

    def __init__(self, root):
        self.root = root

    def ensure_local(self, storage_key: str):
        path = self.root / storage_key
        if not path.exists():
            raise FileNotFoundError(storage_key)
        return path

    def presign_download(self, storage_key: str, filename: str | None = None) -> str:
        raise AssertionError("local storage should not presign downloads")


class FakeRemoteZipStorage:
    is_remote = True

    def presign_download(self, storage_key: str, filename: str | None = None) -> str:
        return f"https://signed.example.test/{storage_key}?filename={filename}"


class FakeRemoteResultStorage:
    is_remote = True

    def __init__(self, existing_keys: set[str]) -> None:
        self.existing_keys = existing_keys

    def remote_exists(self, storage_key: str) -> bool:
        return storage_key in self.existing_keys


class FailingRemoteResultStorage:
    is_remote = True

    def remote_exists(self, _storage_key: str) -> bool:
        raise AssertionError("processing batch list should not verify remote result objects")


def test_admin_internal_batches_groups_batch_progress() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)

    with Session(engine) as db:
        user = User(id="batch-admin-user", email="batch-admin@example.com", name="Batch Admin User", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        db.add_all([user, wallet])

        for index, status in enumerate(["succeeded", "succeeded", "failed"], start=1):
            asset = Asset(
                id=f"batch-admin-asset-{index}",
                user_id=user.id,
                kind="video",
                original_name=f"episode-{index}.mp4",
                mime_type="video/mp4",
                storage_key=f"episode-{index}.mp4",
                url=f"/uploads/episode-{index}.mp4",
                size_bytes=10,
                duration_seconds=10,
                expires_at=now() + timedelta(days=1),
            )
            task = Task(
                id=f"batch-admin-task-{index}",
                user_id=user.id,
                tool_slug="subtitle-translate-workflow",
                input_asset_id=asset.id,
                status=status,
                params={"internalBatchId": "batch-admin", "internalBatchName": "101.批次聚合测试（4集）"},
                estimated_credits=1,
                frozen_credits=0,
                charged_credits=1 if status == "succeeded" else 0,
                provider="mock",
                provider_job_id=f"batch-admin-provider-{index}",
                progress_percent=100 if status != "queued" else 5,
                progress_stage="done" if status == "succeeded" else "failed",
                completed_at=now(),
            )
            db.add_all([asset, task])
        db.commit()

        payload = admin.admin_internal_batches(db)
        processing_payload = admin.admin_internal_batches(db, status="processing")

    assert payload["tabs"] == {"all": 1, "processing": 1, "succeeded": 0, "failed": 0}
    item = payload["items"][0]
    assert item["batchName"] == "101.批次聚合测试（4集）"
    assert item["total"] == 4
    assert item["created"] == 3
    assert item["succeeded"] == 2
    assert item["failed"] == 1
    assert item["missing"] == 1
    assert item["processing"] == 1
    assert item["status"] == "processing"
    assert processing_payload["page"]["total"] == 1


def test_admin_internal_batches_counts_available_results(monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(services, "storage", FakeRemoteResultStorage({"result-2.mp4"}))

    with Session(engine) as db:
        user = User(id="batch-result-user", email="batch-result@example.com", name="Batch Result User", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        db.add_all([user, wallet])

        for index in range(1, 4):
            input_asset = Asset(
                id=f"batch-result-input-{index}",
                user_id=user.id,
                kind="video",
                original_name=f"{index}.mp4",
                mime_type="video/mp4",
                storage_key=f"input-{index}.mp4",
                url=f"https://tos.example.test/input-{index}.mp4",
                size_bytes=10,
                duration_seconds=10,
                expires_at=now() + timedelta(days=1),
            )
            output_asset = Asset(
                id=f"batch-result-output-{index}",
                user_id=user.id,
                kind="result",
                original_name=f"{index}-result.mp4",
                mime_type="video/mp4",
                storage_key=f"result-{index}.mp4",
                url=f"https://tos.example.test/result-{index}.mp4",
                size_bytes=10,
                duration_seconds=0,
                expires_at=now() + timedelta(days=1),
            )
            task = Task(
                id=f"batch-result-task-{index}",
                user_id=user.id,
                tool_slug="subtitle-translate-workflow",
                input_asset_id=input_asset.id,
                output_asset_id=output_asset.id,
                status="succeeded",
                params={"internalBatchId": "batch-result-availability", "internalBatchName": "结果可用性测试（3集）", "internalBatchTotal": 3},
                estimated_credits=1,
                frozen_credits=0,
                charged_credits=1,
                provider="mock",
                provider_job_id=f"batch-result-provider-{index}",
                progress_percent=100,
                progress_stage="done",
                completed_at=now(),
            )
            db.add_all([input_asset, output_asset, task])
        db.commit()

        payload = admin.admin_internal_batches(db)

    item = payload["items"][0]
    assert item["succeeded"] == 3
    assert item["availableResults"] == 1
    assert item["missingResultCount"] == 2
    assert item["status"] == "failed"


def test_admin_internal_batches_processing_skips_remote_result_checks(monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(services, "storage", FailingRemoteResultStorage())

    with Session(engine) as db:
        user = User(id="batch-processing-user", email="batch-processing@example.com", name="Batch Processing", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        db.add_all([user, wallet])

        input_asset = Asset(
            id="batch-processing-input",
            user_id=user.id,
            kind="video",
            original_name="1.mp4",
            mime_type="video/mp4",
            storage_key="input-processing.mp4",
            url="https://tos.example.test/input-processing.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        output_asset = Asset(
            id="batch-processing-output",
            user_id=user.id,
            kind="result",
            original_name="1-result.mp4",
            mime_type="video/mp4",
            storage_key="result-processing.mp4",
            url="https://tos.example.test/result-processing.mp4",
            size_bytes=10,
            duration_seconds=0,
            expires_at=now() + timedelta(days=1),
        )
        task = Task(
            id="batch-processing-task",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=input_asset.id,
            output_asset_id=output_asset.id,
            status="succeeded",
            params={"internalBatchId": "batch-processing", "internalBatchName": "处理中跳过结果校验（2集）", "internalBatchTotal": 2},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=1,
            provider="mock",
            provider_job_id="batch-processing-provider",
            output_url="https://tos.example.test/result-processing.mp4",
            progress_percent=100,
            progress_stage="done",
            completed_at=now(),
        )
        db.add_all([input_asset, output_asset, task])
        db.commit()

        payload = admin.admin_internal_batches(db, status="processing")

    assert payload["page"]["total"] == 1
    assert payload["items"][0]["status"] == "processing"


def test_admin_internal_batch_zips_lists_ready_local_zip(tmp_path, monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(services.settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(services, "storage", FakeLocalStorage(tmp_path))
    monkeypatch.setattr(admin.settings, "upload_dir", str(tmp_path / "uploads"))

    result_path = tmp_path / "result.mp4"
    result_path.write_bytes(b"fake-video")
    subtitle_path = tmp_path / "subtitle-en.srt"
    subtitle_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")

    with Session(engine) as db:
        user = User(id="zip-user", email="zip@example.com", name="Zip User", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        input_asset = Asset(
            id="zip-input",
            user_id=user.id,
            kind="video",
            original_name="input.mp4",
            mime_type="video/mp4",
            storage_key="input.mp4",
            url="/uploads/input.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        output_asset = Asset(
            id="zip-output",
            user_id=user.id,
            kind="result",
            original_name="result.mp4",
            mime_type="video/mp4",
            storage_key="result.mp4",
            url="/uploads/result.mp4",
            size_bytes=result_path.stat().st_size,
            duration_seconds=0,
            expires_at=now() + timedelta(days=1),
        )
        task = Task(
            id="zip-task",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=input_asset.id,
            output_asset_id=output_asset.id,
            status="succeeded",
            params={
                "internalBatchId": "zip-batch",
                "internalBatchName": "后台 ZIP 测试",
                "subtitleArtifacts": [
                    {
                        "language": "en",
                        "filename": "en.srt",
                        "storage_key": "subtitle-en.srt",
                        "mime_type": "application/x-subrip",
                        "size_bytes": subtitle_path.stat().st_size,
                    }
                ],
            },
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=1,
            provider="mock",
            provider_job_id="zip-provider",
            output_url="/uploads/result.mp4",
            progress_percent=100,
            progress_stage="done",
            completed_at=now(),
        )
        db.add_all([user, wallet, input_asset, output_asset, task])
        db.commit()

        archive = create_internal_batch_zip(db, user.id, "zip-batch")
        monkeypatch.setattr(admin, "plan_internal_batch_zip", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("zip listing should not re-plan ready batches")))
        payload = admin.admin_internal_batch_zips(db)
        search_payload = admin.admin_internal_batch_zips(db, name="后台 ZIP")
        empty_search_payload = admin.admin_internal_batch_zips(db, name="不存在的批次")

    assert payload["page"]["total"] == 1
    item = payload["items"][0]
    assert item["batchId"] == "zip-batch"
    assert item["batchName"] == "后台 ZIP 测试"
    assert item["source"] == "local"
    assert item["sizeBytes"] > 0
    assert item["downloadUrl"] == "/api/admin/internal-batch-zips/zip-batch/download?userId=zip-user&part=1"
    with zipfile.ZipFile(archive["path"]) as zip_file:
        names = zip_file.namelist()
    assert any(name.endswith(".mp4") for name in names)
    assert any(name.endswith("-en.srt") for name in names)
    assert search_payload["page"]["total"] == 1
    assert empty_search_payload["page"]["total"] == 0


def test_admin_existing_zip_part_can_download_incomplete_remote_archive(tmp_path, monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(services.settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(admin, "storage", FakeRemoteZipStorage())

    batch_id = "zip-partial"
    batch_name = "后台 ZIP 测试（2集）"
    zip_dir = services.settings.upload_path / "internal-batch-zips"
    zip_dir.mkdir(parents=True, exist_ok=True)
    safe_name = admin.safe_storage_name(batch_name).removesuffix(".zip")
    zip_path = zip_dir / f"{safe_name}-{batch_id[:8]}-1-of-2.zip"
    zip_path.with_suffix(zip_path.suffix + ".remote.json").write_text(
        '{"url":"https://expired.example.test/archive.zip","storageKey":"model-plaza/output/zips/zip-partial/archive.zip","sizeBytes":1234}',
        encoding="utf-8",
    )

    with Session(engine) as db:
        user = User(id="zip-partial-user", email="zip-partial@example.com", name="Zip Partial User", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        input_asset = Asset(
            id="zip-partial-input",
            user_id=user.id,
            kind="video",
            original_name="input.mp4",
            mime_type="video/mp4",
            storage_key="input.mp4",
            url="/uploads/input.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        output_asset = Asset(
            id="zip-partial-output",
            user_id=user.id,
            kind="video",
            original_name="output.mp4",
            mime_type="video/mp4",
            storage_key="output.mp4",
            url="/uploads/output.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        succeeded_task = Task(
            id="zip-partial-task-1",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=input_asset.id,
            output_asset_id=output_asset.id,
            status="succeeded",
            params={"internalBatchId": batch_id, "internalBatchName": batch_name, "internalBatchTotal": 2, "internalBatchIndex": 1},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=1,
            provider="mock",
            provider_job_id="zip-partial-provider-1",
            progress_percent=100,
            progress_stage="done",
            completed_at=now(),
        )
        queued_task = Task(
            id="zip-partial-task-2",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=input_asset.id,
            status="queued",
            params={"internalBatchId": batch_id, "internalBatchName": batch_name, "internalBatchTotal": 2, "internalBatchIndex": 2},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=0,
            provider="mock",
            provider_job_id="zip-partial-provider-2",
            progress_percent=5,
            progress_stage="queued",
            completed_at=None,
        )
        db.add_all([user, wallet, input_asset, output_asset, succeeded_task, queued_task])
        db.commit()

        part = admin.admin_existing_internal_batch_zip_part(db, user.id, batch_id, part=1)

    assert part == {
        "filename": f"{safe_name}.zip",
        "remoteUrl": f"https://signed.example.test/model-plaza/output/zips/zip-partial/archive.zip?filename={safe_name}.zip",
        "path": str(zip_path),
    }


def test_internal_batch_zip_download_reuses_existing_archive_when_result_record_expired(tmp_path, monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(services.settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(services, "storage", FakeLocalStorage(tmp_path))

    result_path = tmp_path / "expired-result.mp4"
    result_path.write_bytes(b"fake-video")

    with Session(engine) as db:
        user = User(id="zip-expired-user", email="zip-expired@example.com", name="Zip Expired User", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        input_asset = Asset(
            id="zip-expired-input",
            user_id=user.id,
            kind="video",
            original_name="input.mp4",
            mime_type="video/mp4",
            storage_key="input.mp4",
            url="/uploads/input.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        output_asset = Asset(
            id="zip-expired-output",
            user_id=user.id,
            kind="result",
            original_name="expired-result.mp4",
            mime_type="video/mp4",
            storage_key="expired-result.mp4",
            url="/uploads/expired-result.mp4",
            size_bytes=result_path.stat().st_size,
            duration_seconds=0,
            expires_at=now() + timedelta(days=1),
        )
        task = Task(
            id="zip-expired-task",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=input_asset.id,
            output_asset_id=output_asset.id,
            status="succeeded",
            params={"internalBatchId": "zip-expired-batch", "internalBatchName": "已归档 ZIP 测试"},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=1,
            provider="mock",
            provider_job_id="zip-expired-provider",
            output_url="/uploads/expired-result.mp4",
            progress_percent=100,
            progress_stage="done",
            completed_at=now(),
        )
        db.add_all([user, wallet, input_asset, output_asset, task])
        db.commit()

        archive = create_internal_batch_zip(db, user.id, "zip-expired-batch")
        zip_path = archive["path"]
        assert zip_path.exists()

        task.output_asset_id = None
        db.commit()

        reused_archive = create_internal_batch_zip(db, user.id, "zip-expired-batch")

    assert reused_archive["path"] == zip_path
    assert reused_archive["parts"][0]["sizeBytes"] == zip_path.stat().st_size


def test_admin_summary_includes_active_zip_queue(monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(
        admin,
        "_zip_job_states",
        lambda include_failed=True: {
            ("zip-queue-user", "zip-queue-batch"): {
                "state": "queued",
                "position": 3,
                "jobId": "zip-job-1",
                "retriesLeft": None,
                "createdAt": 123,
                "startedAt": None,
                "endedAt": None,
            }
        },
    )

    with Session(engine) as db:
        user = User(id="zip-queue-user", email="zip-queue@example.com", name="Zip Queue", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        db.add_all([user, wallet])
        for index in range(1, 3):
            asset = Asset(
                id=f"zip-queue-input-{index}",
                user_id=user.id,
                kind="video",
                original_name=f"episode-{index}.mp4",
                mime_type="video/mp4",
                storage_key=f"episode-{index}.mp4",
                url=f"/uploads/episode-{index}.mp4",
                size_bytes=10,
                duration_seconds=10,
                expires_at=now() + timedelta(days=1),
            )
            output_asset = Asset(
                id=f"zip-queue-output-{index}",
                user_id=user.id,
                kind="result",
                original_name=f"episode-{index}-result.mp4",
                mime_type="video/mp4",
                storage_key=f"episode-{index}-result.mp4",
                url=f"/uploads/episode-{index}-result.mp4",
                size_bytes=10,
                duration_seconds=0,
                expires_at=now() + timedelta(days=1),
            )
            task = Task(
                id=f"zip-queue-task-{index}",
                user_id=user.id,
                tool_slug="subtitle-translate-workflow",
                input_asset_id=asset.id,
                output_asset_id=output_asset.id,
                status="succeeded",
                params={"internalBatchId": "zip-queue-batch", "internalBatchName": "ZIP 队列批次（2集）", "internalBatchTotal": 2},
                estimated_credits=1,
                frozen_credits=0,
                charged_credits=1,
                provider="mock",
                provider_job_id=f"zip-queue-provider-{index}",
                output_url=output_asset.url,
                progress_percent=100,
                progress_stage="done",
                completed_at=now(),
            )
            db.add_all([asset, output_asset, task])
        db.commit()

        payload = admin.admin_summary(db)

    assert len(payload["zipJobs"]) == 1
    assert payload["zipJobs"][0]["batchName"] == "ZIP 队列批次（2集）"
    assert payload["zipJobs"][0]["batchId"] == "zip-queue-batch"
    assert payload["zipJobs"][0]["state"] == "queued"
    assert payload["zipJobs"][0]["position"] == 3
    assert payload["zipJobs"][0]["succeeded"] == 2
    assert payload["zipJobs"][0]["total"] == 2


def test_admin_clear_failed_task_count_hides_failures_without_changing_status() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)

    with Session(engine) as db:
        user = User(id="clear-failed-user", email="clear-failed@example.com", name="Clear Failed", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        asset = Asset(
            id="clear-failed-input",
            user_id=user.id,
            kind="video",
            original_name="failed.mp4",
            mime_type="video/mp4",
            storage_key="failed.mp4",
            url="/uploads/failed.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        failed_task = Task(
            id="clear-failed-task",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=asset.id,
            status="failed",
            params={},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=0,
            provider="mock",
            provider_job_id="clear-failed-provider",
            progress_percent=5,
            progress_stage="GPU 任务失败",
            completed_at=now(),
        )
        already_cleared_task = Task(
            id="already-clear-failed-task",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=asset.id,
            status="failed",
            params={"failureClearedAt": serialize_datetime(now())},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=0,
            provider="mock",
            provider_job_id="already-clear-failed-provider",
            progress_percent=5,
            progress_stage="GPU 任务失败",
            completed_at=now(),
        )
        db.add_all([user, wallet, asset, failed_task, already_cleared_task])
        db.commit()

        before = admin.admin_summary(db)
        payload = admin.admin_clear_failed_task_count(db)
        after = admin.admin_summary(db)
        db.refresh(failed_task)
        db.refresh(already_cleared_task)

    assert before["failedTasks"] == 1
    assert before["clearedFailedTasks"] == 1
    assert payload == {"cleared": 1, "remainingFailedTasks": 0, "clearedFailedTasks": 2}
    assert after["failedTasks"] == 0
    assert after["clearedFailedTasks"] == 2
    assert failed_task.status == "failed"
    assert already_cleared_task.status == "failed"
    assert failed_task.params["failureClearedAt"]


def test_admin_delete_internal_batch_hides_batch_and_cancels_active_tasks(tmp_path, monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(admin.settings, "upload_dir", str(tmp_path / "uploads"))

    with Session(engine) as db:
        user = User(id="delete-internal-user", email="delete-internal@example.com", name="Delete Internal", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=3)
        db.add_all([user, wallet])
        for index, (status, frozen) in enumerate([("queued", 3), ("succeeded", 0)], start=1):
            asset = Asset(
                id=f"delete-internal-input-{index}",
                user_id=user.id,
                kind="video",
                original_name=f"episode-{index}.mp4",
                mime_type="video/mp4",
                storage_key=f"episode-{index}.mp4",
                url=f"/uploads/episode-{index}.mp4",
                size_bytes=10,
                duration_seconds=10,
                expires_at=now() + timedelta(days=1),
            )
            task = Task(
                id=f"delete-internal-task-{index}",
                user_id=user.id,
                tool_slug="subtitle-translate-workflow",
                input_asset_id=asset.id,
                status=status,
                params={"internalBatchId": "delete-internal-batch", "internalBatchName": "删除测试批次（2集）", "internalBatchTotal": 2},
                estimated_credits=frozen,
                frozen_credits=frozen,
                charged_credits=0,
                provider="mock",
                provider_job_id=f"delete-internal-provider-{index}",
                progress_percent=5 if status == "queued" else 100,
                progress_stage="等待处理" if status == "queued" else "done",
                completed_at=now() if status == "succeeded" else None,
            )
            db.add_all([asset, task])
        db.commit()

        before = admin.admin_internal_batches(db)
        payload = admin.admin_delete_internal_batch(db, user.id, "delete-internal-batch")
        after = admin.admin_internal_batches(db)
        cancelled_task = db.get(Task, "delete-internal-task-1")
        succeeded_task = db.get(Task, "delete-internal-task-2")
        wallet_after = db.get(Wallet, user.id)

        with pytest.raises(Exception):
            services.internal_batch_status(db, user.id, "delete-internal-batch")

    assert before["page"]["total"] == 1
    assert payload == {"deleted": 2, "cancelled": 1, "releasedCredits": 3}
    assert after["page"]["total"] == 0
    assert cancelled_task.status == "cancelled"
    assert cancelled_task.error_code == "ADMIN_DELETED"
    assert cancelled_task.params["internalBatchDeletedAt"]
    assert succeeded_task.params["internalBatchDeletedAt"]
    assert wallet_after.frozen_credits == 0
    assert (tmp_path / "uploads" / "delete-internal-task-1.cancel").exists()


def test_admin_delete_internal_batches_bulk_deduplicates_and_summarizes(tmp_path, monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(admin.settings, "upload_dir", str(tmp_path / "uploads"))

    with Session(engine) as db:
        user = User(id="bulk-delete-user", email="bulk-delete@example.com", name="Bulk Delete", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=5)
        db.add_all([user, wallet])
        for index, (batch_id, frozen) in enumerate([("bulk-batch-1", 2), ("bulk-batch-2", 3)], start=1):
            asset = Asset(
                id=f"bulk-delete-input-{index}",
                user_id=user.id,
                kind="video",
                original_name=f"bulk-{index}.mp4",
                mime_type="video/mp4",
                storage_key=f"bulk-{index}.mp4",
                url=f"/uploads/bulk-{index}.mp4",
                size_bytes=10,
                duration_seconds=10,
                expires_at=now() + timedelta(days=1),
            )
            task = Task(
                id=f"bulk-delete-task-{index}",
                user_id=user.id,
                tool_slug="subtitle-translate-workflow",
                input_asset_id=asset.id,
                status="queued",
                params={"internalBatchId": batch_id, "internalBatchName": f"批量删除测试 {index}", "internalBatchTotal": 1},
                estimated_credits=frozen,
                frozen_credits=frozen,
                charged_credits=0,
                provider="mock",
                provider_job_id=f"bulk-delete-provider-{index}",
                progress_percent=5,
                progress_stage="等待处理",
            )
            db.add_all([asset, task])
        db.commit()

        payload = admin.admin_delete_internal_batches(
            db,
            [
                {"userId": user.id, "batchId": "bulk-batch-1"},
                {"userId": user.id, "batchId": "bulk-batch-1"},
                {"userId": user.id, "batchId": "bulk-batch-2"},
            ],
        )
        page = admin.admin_internal_batches(db)
        wallet_after = db.get(Wallet, user.id)

    assert payload == {"deleted": 2, "cancelled": 2, "releasedCredits": 5, "failed": []}
    assert page["page"]["total"] == 0
    assert wallet_after.frozen_credits == 0


def test_admin_regenerate_internal_batch_zip_deletes_old_zip_and_prioritizes_queue(tmp_path, monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(services.settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(services, "storage", FakeLocalStorage(tmp_path))
    monkeypatch.setattr(admin.settings, "upload_dir", str(tmp_path / "uploads"))
    enqueued: list[tuple[str, str, bool]] = []
    monkeypatch.setattr(admin, "enqueue_internal_batch_zip", lambda user_id, batch_id, at_front=False, allow_partial=False: enqueued.append((user_id, batch_id, at_front, allow_partial)))

    result_path = tmp_path / "episode-1.mp4"
    result_path.write_bytes(b"episode-one")

    with Session(engine) as db:
        user = User(id="zip-user", email="zip@example.com", name="Zip User", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        input_asset = Asset(
            id="zip-input",
            user_id=user.id,
            kind="video",
            original_name="episode-1.mp4",
            mime_type="video/mp4",
            storage_key="episode-1-input.mp4",
            url="/uploads/episode-1-input.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        output_asset = Asset(
            id="zip-output",
            user_id=user.id,
            kind="result",
            original_name="episode-1.mp4",
            mime_type="video/mp4",
            storage_key="episode-1.mp4",
            url="/uploads/episode-1.mp4",
            size_bytes=result_path.stat().st_size,
            duration_seconds=0,
            expires_at=now() + timedelta(days=1),
        )
        task = Task(
            id="zip-task",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=input_asset.id,
            output_asset_id=output_asset.id,
            status="succeeded",
            params={"internalBatchId": "zip-batch", "internalBatchName": "后台 ZIP 测试", "internalBatchTotal": 1},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=1,
            provider="mock",
            provider_job_id="zip-provider",
            output_url="/uploads/result.mp4",
            progress_percent=100,
            progress_stage="done",
            completed_at=now(),
        )
        db.add_all([user, wallet, input_asset, output_asset, task])
        db.commit()

        archive = create_internal_batch_zip(db, user.id, "zip-batch")
        zip_path = archive["path"]
        assert zip_path.exists()

        payload = admin.admin_regenerate_internal_batch_zip(db, user.id, "zip-batch")

    assert payload == {"queued": True, "deleted": 1, "missing": 0, "failed": [], "partCount": 1}
    assert not zip_path.exists()
    assert enqueued == [("zip-user", "zip-batch", True, True)]


def test_admin_regenerate_internal_batch_zip_allows_partial_created_batch(tmp_path, monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(services.settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(services, "storage", FakeLocalStorage(tmp_path))
    monkeypatch.setattr(admin.settings, "upload_dir", str(tmp_path / "uploads"))
    enqueued: list[tuple[str, str, bool, bool]] = []
    monkeypatch.setattr(admin, "enqueue_internal_batch_zip", lambda user_id, batch_id, at_front=False, allow_partial=False: enqueued.append((user_id, batch_id, at_front, allow_partial)))

    result_path = tmp_path / "episode-1.mp4"
    result_path.write_bytes(b"episode-one")

    with Session(engine) as db:
        user = User(id="partial-zip-user", email="partial-zip@example.com", name="Partial Zip User", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        input_asset = Asset(
            id="partial-zip-input",
            user_id=user.id,
            kind="video",
            original_name="episode-1.mp4",
            mime_type="video/mp4",
            storage_key="episode-1-input.mp4",
            url="/uploads/episode-1-input.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        output_asset = Asset(
            id="partial-zip-output",
            user_id=user.id,
            kind="result",
            original_name="episode-1.mp4",
            mime_type="video/mp4",
            storage_key="episode-1.mp4",
            url="/uploads/episode-1.mp4",
            size_bytes=result_path.stat().st_size,
            duration_seconds=0,
            expires_at=now() + timedelta(days=1),
        )
        task = Task(
            id="partial-zip-task",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=input_asset.id,
            output_asset_id=output_asset.id,
            status="succeeded",
            params={"internalBatchId": "partial-zip-batch", "internalBatchName": "部分 ZIP 测试", "internalBatchTotal": 2},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=1,
            provider="mock",
            provider_job_id="partial-zip-provider",
            output_url="/uploads/result.mp4",
            progress_percent=100,
            progress_stage="done",
            completed_at=now(),
        )
        db.add_all([user, wallet, input_asset, output_asset, task])
        db.commit()

        payload = admin.admin_regenerate_internal_batch_zip(db, user.id, "partial-zip-batch")

    assert payload == {"queued": True, "deleted": 0, "missing": 1, "failed": [], "partCount": 1}
    assert enqueued == [("partial-zip-user", "partial-zip-batch", True, True)]


def test_admin_internal_batch_zips_reports_skipped_tasks_and_deletes_zip(tmp_path, monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(services.settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(services, "storage", FakeLocalStorage(tmp_path))
    monkeypatch.setattr(admin.settings, "upload_dir", str(tmp_path / "uploads"))

    result_path = tmp_path / "episode-1.mp4"
    result_path.write_bytes(b"episode-one")

    with Session(engine) as db:
        user = User(id="zip-user", email="zip@example.com", name="Zip User", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        input_one = Asset(
            id="zip-input-1",
            user_id=user.id,
            kind="video",
            original_name="episode-1.mp4",
            mime_type="video/mp4",
            storage_key="episode-1-input.mp4",
            url="/uploads/episode-1-input.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        input_two = Asset(
            id="zip-input-2",
            user_id=user.id,
            kind="video",
            original_name="episode-2.mp4",
            mime_type="video/mp4",
            storage_key="episode-2-input.mp4",
            url="/uploads/episode-2-input.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        output_asset = Asset(
            id="zip-output-1",
            user_id=user.id,
            kind="result",
            original_name="episode-1.mp4",
            mime_type="video/mp4",
            storage_key="episode-1.mp4",
            url="/uploads/episode-1.mp4",
            size_bytes=result_path.stat().st_size,
            duration_seconds=0,
            expires_at=now() + timedelta(days=1),
        )
        succeeded_task = Task(
            id="zip-task-1",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=input_one.id,
            output_asset_id=output_asset.id,
            status="succeeded",
            params={"internalBatchId": "zip-batch", "internalBatchName": "后台 ZIP 测试"},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=1,
            provider="mock",
            provider_job_id="zip-provider-1",
            output_url="/uploads/episode-1.mp4",
            progress_percent=100,
            progress_stage="done",
            completed_at=now(),
        )
        failed_task = Task(
            id="zip-task-2",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=input_two.id,
            output_asset_id=None,
            status="failed",
            params={"internalBatchId": "zip-batch", "internalBatchName": "后台 ZIP 测试"},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=0,
            provider="mock",
            provider_job_id="zip-provider-2",
            error_code="GPU_ERROR",
            output_url="",
            progress_percent=30,
            progress_stage="GPU 任务失败",
            completed_at=now(),
        )
        db.add_all([user, wallet, input_one, input_two, output_asset, succeeded_task, failed_task])
        db.commit()

        archive = create_internal_batch_zip(db, user.id, "zip-batch")
        zip_path = archive["path"]
        payload = admin.admin_internal_batch_zips(db)
        delete_payload = admin.admin_delete_internal_batch_zips(db, [{"userId": user.id, "batchId": "zip-batch", "partIndex": 1}])
        ready_after_delete = admin.admin_internal_batch_zips(db)
        failed_after_delete = admin.admin_internal_batch_zips(db, status="failed")
        processing_after_delete = admin.admin_internal_batch_zips(db, status="processing")

    item = payload["items"][0]
    assert item["succeeded"] == 1
    assert item["failed"] == 1
    assert len(item["skippedTasks"]) == 1
    skipped = item["skippedTasks"][0]
    assert skipped["taskId"] == "zip-task-2"
    assert skipped["episode"] == "2"
    assert skipped["inputAssetName"] == "episode-2.mp4"
    assert skipped["status"] == "failed"
    assert skipped["errorCode"] == "GPU_ERROR"
    assert skipped["progressStage"] == "GPU 任务失败"
    assert delete_payload == {"deleted": 1, "missing": 0, "failed": []}
    assert not zip_path.exists()
    assert ready_after_delete["page"]["total"] == 0
    assert failed_after_delete["page"]["total"] == 0
    assert processing_after_delete["page"]["total"] == 0


def test_admin_internal_batch_zips_marks_missing_remote_result_as_failed(tmp_path, monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(services.settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(admin.settings, "upload_dir", str(tmp_path / "uploads"))

    class FakeRemoteStorage:
        is_remote = True

        def remote_exists(self, _storage_key: str) -> bool:
            return False

    monkeypatch.setattr(services, "storage", FakeRemoteStorage())

    with Session(engine) as db:
        user = User(id="zip-missing-user", email="zip-missing@example.com", name="Zip Missing User", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        input_asset = Asset(
            id="zip-missing-input",
            user_id=user.id,
            kind="video",
            original_name="第01集.mp4",
            mime_type="video/mp4",
            storage_key="episode-1-input.mp4",
            url="https://tos.example.test/episode-1-input.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        output_asset = Asset(
            id="zip-missing-output",
            user_id=user.id,
            kind="result",
            original_name="第01集.mp4",
            mime_type="video/mp4",
            storage_key="model-plaza/output/videos/missing.mp4",
            url="https://tos.example.test/model-plaza/output/videos/missing.mp4",
            size_bytes=10,
            duration_seconds=0,
            expires_at=now() + timedelta(days=1),
        )
        task = Task(
            id="zip-missing-task",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=input_asset.id,
            output_asset_id=output_asset.id,
            status="succeeded",
            params={"internalBatchId": "zip-missing-batch", "internalBatchName": "缺失结果 ZIP 测试", "internalBatchTotal": 1, "internalBatchIndex": 1},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=1,
            provider="mock",
            provider_job_id="zip-missing-provider",
            output_url=output_asset.url,
            progress_percent=100,
            progress_stage="处理完成",
            completed_at=now(),
        )
        db.add_all([user, wallet, input_asset, output_asset, task])
        db.commit()

        failed_payload = admin.admin_internal_batch_zips(db, status="failed")
        processing_payload = admin.admin_internal_batch_zips(db, status="processing")

    assert failed_payload["tabs"]["failed"] == 1
    assert failed_payload["tabs"]["processing"] == 0
    item = failed_payload["items"][0]
    assert item["zipStatus"] == "failed"
    assert "结果文件缺失" in item["message"]
    assert len(item["skippedTasks"]) == 1
    skipped = item["skippedTasks"][0]
    assert skipped["taskId"] == "zip-missing-task"
    assert skipped["episode"] == "1"
    assert skipped["status"] == "succeeded"
    assert "结果对象存储文件不存在" in skipped["resultMissingReason"]
    assert processing_payload["items"] == []


def test_gpu_job_display_map_matches_remote_gpu_job_id() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)

    with Session(engine) as db:
        user = User(id="gpu-user", email="gpu@example.com", name="GPU User", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        input_asset = Asset(
            id="gpu-input",
            user_id=user.id,
            kind="video",
            original_name="第01集.mp4",
            mime_type="video/mp4",
            storage_key="episode-1.mp4",
            url="/uploads/episode-1.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        task = Task(
            id="gpu-task",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=input_asset.id,
            status="processing",
            params={
                "internalBatchId": "gpu-batch",
                "internalBatchName": "测试短剧（2集）",
                "remoteGpuJobId": "remote-gpu-1",
                "remoteGpuJobIds": ["remote-gpu-0", "remote-gpu-1"],
            },
            estimated_credits=1,
            frozen_credits=1,
            provider="mock",
            provider_job_id="provider-gpu-1",
            progress_percent=55,
            progress_stage="远端处理中",
        )
        db.add_all([user, wallet, input_asset, task])
        db.commit()

        display_map = admin._gpu_job_display_map(db, ["remote-gpu-1", "provider-gpu-1", "remote-gpu-0"])

    assert display_map["remote-gpu-1"]["displayName"] == "测试短剧（2集）"
    assert display_map["remote-gpu-1"]["displaySubtitle"] == "第01集.mp4"
    assert display_map["provider-gpu-1"]["inputAssetName"] == "第01集.mp4"
    assert display_map["remote-gpu-0"]["taskId"] == "gpu-task"


def test_admin_create_internal_batch_missing_task_uses_template_params(tmp_path, monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(services.settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(services, "storage", FakeLocalStorage(tmp_path))
    enqueued: list[tuple[str, bool]] = []
    monkeypatch.setattr(services, "enqueue_provider_job", lambda task_id, at_front=False: enqueued.append((task_id, at_front)))

    with Session(engine) as db:
        user = User(id="batch-user", email="batch@example.com", name="Batch User", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        existing_one = Asset(
            id="input-1",
            user_id=user.id,
            kind="video",
            original_name="01.mp4",
            mime_type="video/mp4",
            storage_key="01.mp4",
            url="/uploads/01.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        existing_three = Asset(
            id="input-3",
            user_id=user.id,
            kind="video",
            original_name="03.mp4",
            mime_type="video/mp4",
            storage_key="03.mp4",
            url="/uploads/03.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        missing_asset = Asset(
            id="input-2",
            user_id=user.id,
            kind="video",
            original_name="02.mp4",
            mime_type="video/mp4",
            storage_key="02.mp4",
            url="/uploads/02.mp4",
            size_bytes=10,
            duration_seconds=11,
            expires_at=now() + timedelta(days=1),
        )
        base_params = {
            "duration": 10,
            "mode": "manual",
            "regions": [{"x": 1, "y": 2, "width": 3, "height": 4}],
            "targetLanguage": "en",
            "subtitlePlacement": "bottom",
            "internalBatchId": "batch-missing",
            "internalBatchName": "补传测试（3集）",
            "internalBatchTotal": 3,
        }
        task_one = Task(
            id="task-1",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=existing_one.id,
            status="succeeded",
            params={**base_params, "internalBatchIndex": 1, "remoteGpuJobId": "remote-old"},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=1,
            provider="mock",
            provider_job_id="provider-1",
            progress_percent=100,
            progress_stage="done",
            completed_at=now(),
        )
        task_three = Task(
            id="task-3",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=existing_three.id,
            status="succeeded",
            params={**base_params, "internalBatchIndex": 3},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=1,
            provider="mock",
            provider_job_id="provider-3",
            progress_percent=100,
            progress_stage="done",
            completed_at=now(),
        )
        db.add_all([user, wallet, existing_one, existing_three, missing_asset, task_one, task_three])
        db.commit()

        payload = admin.admin_create_internal_batch_missing_task(db, user.id, "batch-missing", missing_asset.id, 2, duration_seconds=11)
        created_task = db.get(Task, payload["task"]["id"])
        assert created_task is not None
        created_task_id = created_task.id
        assert created_task.input_asset_id == "input-2"
        assert created_task.status == "queued"
        assert created_task.params["internalBatchIndex"] == 2
        assert created_task.params["internalBatchTotal"] == 3
        assert created_task.params["duration"] == 11
        assert created_task.params["targetLanguage"] == "en"
        assert created_task.params["regions"] == [{"x": 1, "y": 2, "width": 3, "height": 4}]
        assert "remoteGpuJobId" not in created_task.params
        assert payload["batch"]["created"] == 3

    assert enqueued == [(created_task_id, True)]


def test_admin_internal_batch_zips_deletes_processing_row_without_zip(tmp_path, monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(services.settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(services, "storage", FakeLocalStorage(tmp_path))
    monkeypatch.setattr(admin.settings, "upload_dir", str(tmp_path / "uploads"))

    with Session(engine) as db:
        user = User(id="zip-user", email="zip@example.com", name="Zip User", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        input_asset = Asset(
            id="zip-input",
            user_id=user.id,
            kind="video",
            original_name="waiting.mp4",
            mime_type="video/mp4",
            storage_key="waiting-input.mp4",
            url="/uploads/waiting-input.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        task = Task(
            id="zip-task",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=input_asset.id,
            output_asset_id=None,
            status="processing",
            params={"internalBatchId": "waiting-batch", "internalBatchName": "等待打包测试"},
            estimated_credits=1,
            frozen_credits=1,
            charged_credits=0,
            provider="mock",
            provider_job_id="zip-provider-waiting",
            output_url="",
            progress_percent=60,
            progress_stage="生成中",
            completed_at=None,
        )
        db.add_all([user, wallet, input_asset, task])
        db.commit()

        payload = admin.admin_internal_batch_zips(db, status="processing")
        delete_payload = admin.admin_delete_internal_batch_zips(db, [{"userId": user.id, "batchId": "waiting-batch", "partIndex": 0}])
        after_delete = admin.admin_internal_batch_zips(db, status="processing")

    assert payload["page"]["total"] == 1
    assert payload["items"][0]["partIndex"] == 0
    assert delete_payload == {"deleted": 1, "missing": 0, "failed": []}
    assert after_delete["page"]["total"] == 0


def test_admin_internal_batch_zips_processing_does_not_plan_archives(monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(admin, "plan_internal_batch_zip", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not plan incomplete zip")))

    with Session(engine) as db:
        user = User(id="zip-fast-user", email="zip-fast@example.com", name="Zip Fast", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        asset = Asset(
            id="zip-fast-input",
            user_id=user.id,
            kind="video",
            original_name="waiting.mp4",
            mime_type="video/mp4",
            storage_key="waiting-input.mp4",
            url="/uploads/waiting-input.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        task = Task(
            id="zip-fast-task",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=asset.id,
            status="processing",
            params={"internalBatchId": "zip-fast-batch", "internalBatchName": "快速打开测试"},
            estimated_credits=1,
            frozen_credits=1,
            charged_credits=0,
            provider="mock",
            provider_job_id="zip-fast-provider",
            progress_percent=30,
            progress_stage="生成中",
        )
        db.add_all([user, wallet, asset, task])
        db.commit()

        payload = admin.admin_internal_batch_zips(db, status="processing")

    assert payload["page"]["total"] == 1
    assert payload["items"][0]["batchId"] == "zip-fast-batch"


def test_zip_process_message_prefers_active_zip_job_for_partial_batch() -> None:
    batch = {
        "processing": 1,
        "missing": 1,
        "activeProcessing": 0,
        "succeeded": 99,
        "total": 100,
        "failed": 0,
        "cancelled": 0,
        "missingResultCount": 0,
        "created": 99,
    }

    stage, message = admin._zip_process_message(batch, "processing", {"state": "started"})

    assert stage == "gpu"
    assert message == "ZIP worker 已接单：GPU 正在打包或上传 TOS"


def test_admin_internal_batch_zips_lists_active_partial_zip_as_processing(monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(
        admin,
        "_zip_job_states",
        lambda include_failed=True: {
            ("partial-user", "partial-batch"): {
                "state": "started",
                "jobId": "partial-zip-job",
                "position": None,
                "retriesLeft": 5,
                "createdAt": 1,
                "startedAt": 2,
                "endedAt": None,
                "excInfo": "",
            }
        },
    )

    with Session(engine) as db:
        user = User(id="partial-user", email="partial@example.com", name="Partial", role="user", status="active")
        wallet = Wallet(user_id=user.id, credits=100, frozen_credits=0)
        input_asset = Asset(
            id="partial-input",
            user_id=user.id,
            kind="video",
            original_name="1.mp4",
            mime_type="video/mp4",
            storage_key="partial-input.mp4",
            url="/uploads/partial-input.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        output_asset = Asset(
            id="partial-output",
            user_id=user.id,
            kind="video",
            original_name="result.mp4",
            mime_type="video/mp4",
            storage_key="partial-output.mp4",
            url="/uploads/partial-output.mp4",
            size_bytes=10,
            duration_seconds=10,
            expires_at=now() + timedelta(days=1),
        )
        task = Task(
            id="partial-task",
            user_id=user.id,
            tool_slug="subtitle-translate-workflow",
            input_asset_id=input_asset.id,
            output_asset_id=output_asset.id,
            status="succeeded",
            params={"internalBatchId": "partial-batch", "internalBatchName": "部分打包测试（2集）", "internalBatchTotal": 1},
            estimated_credits=1,
            frozen_credits=0,
            charged_credits=1,
            provider="mock",
            provider_job_id="partial-provider",
            output_url="/uploads/partial-output.mp4",
            progress_percent=100,
            progress_stage="完成",
            completed_at=now(),
        )
        db.add_all([user, wallet, input_asset, output_asset, task])
        db.commit()

        payload = admin.admin_internal_batch_zips(db, status="processing", name="部分打包")

    assert payload["page"]["total"] == 1
    item = payload["items"][0]
    assert item["batchId"] == "partial-batch"
    assert item["zipStage"] == "gpu"
    assert item["zipJob"]["state"] == "started"


def test_workflow_zip_keeps_duplicate_inputs_and_languages_separate(tmp_path, monkeypatch) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(services.settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(services, "storage", FakeLocalStorage(tmp_path))
    expected = {}
    with Session(engine) as db:
        db.add(User(id="u", email="u@example.com", name="Test", role="user", status="active"))
        for index in (1, 2):
            extras = []
            for name in ("en.mp4", "clean.mp4", "original.srt", "ja.mp4", "en.srt", "ko.srt", "ja.m4a", "dubbing.json"):
                key = f"{index}-{name}"
                (tmp_path / key).write_bytes(key.encode())
                expected[f"{index:03d}-同名/{name}"] = key.encode()
                if name != "en.mp4":
                    extras.append({"filename": name, "storage_key": key, "size_bytes": len(key)})
            for kind in ("video", "result"):
                db.add(Asset(
                    id=f"{index}-{kind}", user_id="u", kind=kind, original_name="同名.mp4",
                    mime_type="video/mp4", storage_key=f"{index}-en.mp4" if kind == "result" else f"{index}-input.mp4",
                    url="/uploads/video.mp4", size_bytes=8, duration_seconds=1, expires_at=now() + timedelta(days=1),
                ))
            db.add(Task(
                id=f"task-{index}", user_id="u", tool_slug="subtitle-translate-workflow",
                input_asset_id=f"{index}-video", output_asset_id=f"{index}-result", status="succeeded",
                params={"internalBatchId": "batch", "internalBatchIndex": index, "internalBatchTotal": 2,
                        "internalBatchName": "测试", "hardSubtitleLanguages": ["en", "ja"],
                        "targetLanguage": "en", "subtitleArtifacts": extras},
                estimated_credits=1, frozen_credits=0, charged_credits=1, provider="mock",
                provider_job_id=f"provider-{index}", progress_percent=100, completed_at=now(),
            ))
        db.commit()
        archive = create_internal_batch_zip(db, "u", "batch")
    with zipfile.ZipFile(archive["path"]) as z:
        assert len(z.namelist()) == len(expected) + 1
        for name, contents in expected.items():
            assert z.read(name) == contents


def test_dubbing_adds_required_exports_and_deduplicates() -> None:
    params = {"targetLanguage": "ja", "dubLanguages": ["es", "es", "ja"], "targetLanguages": ["ko"]}
    services._normalize_dubbing(params)
    assert params["targetLanguages"] == ["ko", "es", "ja"]
    assert params["hardSubtitleLanguages"] == ["ja", "es"]
    assert params["dubLanguages"] == ["es", "ja"]
    assert params["generateSrt"] and params["dubMix"] == "music"


@pytest.mark.parametrize("overrides", [{"dubLanguages": ["../../unsafe"]}, {"dubVoice": "/tmp/wav"}, {"dubMix": "bad"}])
def test_invalid_dubbing_plan_rejected_before_queue(overrides) -> None:
    with pytest.raises(services.HTTPException) as exc:
        services._normalize_dubbing({"dubLanguages": ["en"], **overrides})
    assert exc.value.status_code == 400
