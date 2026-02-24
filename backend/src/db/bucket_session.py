"""
MinIO / S3-kompatibler Object Storage Session Manager.

Ersetzt die frühere Google Cloud Storage (GCS) Implementierung.
Nutzt boto3 mit dem S3-kompatiblen MinIO-API.
Die Schnittstelle (BucketSession, BucketEngine, get_bucket_session, get_async_bucket_session)
bleibt identisch, damit consumer-Code keine Änderungen benötigt.
"""
import os
import logging
import asyncio
from dataclasses import dataclass
from typing import Optional, Callable
from contextlib import asynccontextmanager

import boto3
from botocore.client import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)

DEFAULT_MAX_RETRIES = 5
DEFAULT_INITIAL_BACKOFF = 1.0  # seconds
DEFAULT_TIMEOUT = 30.0         # per request

# Botocore retryable HTTP status codes
_RETRYABLE_STATUS = {500, 502, 503, 504}


@dataclass(slots=True)
class BucketSession:
    """Leichtgewichtige Session analog zur alten GCS-BucketSession."""
    client: object        # boto3 S3 client
    bucket_name: str
    timeout: float


class BucketEngine:
    """
    Singleton-ähnliche Engine für MinIO/S3 (boto3).
    Analog zur früheren GCS-BucketEngine.
    """

    def __init__(
        self,
        bucket_name: str,
        timeout: float = DEFAULT_TIMEOUT,
        endpoint_url: Optional[str] = None,
        access_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        use_ssl: bool = False,
        region: str = "us-east-1",
    ) -> None:
        self._bucket_name = bucket_name
        self._timeout = timeout
        self._endpoint_url = endpoint_url
        self._access_key = access_key
        self._secret_key = secret_key
        self._use_ssl = use_ssl
        self._region = region
        self._client = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        """Initialisiert boto3-Client und stellt sicher, dass der Bucket existiert (idempotent)."""
        if self._client is not None:
            return
        async with self._lock:
            if self._client is not None:
                return

            # Konfiguration aus Env-Vars oder Konstruktor-Parametern
            endpoint = self._endpoint_url or os.getenv("MINIO_ENDPOINT", "localhost:9000")
            if not endpoint.startswith(("http://", "https://")):
                prefix = "https://" if self._use_ssl else "http://"
                endpoint = prefix + endpoint

            access_key = self._access_key or os.getenv("MINIO_ACCESS_KEY") or os.getenv("MINIO_ROOT_USER")
            secret_key = self._secret_key or os.getenv("MINIO_SECRET_KEY") or os.getenv("MINIO_ROOT_PASSWORD")
            use_ssl = self._use_ssl or os.getenv("MINIO_USE_SSL", "false").lower() == "true"
            region = self._region or os.getenv("MINIO_REGION", "us-east-1")

            logger.info("S3/MinIO: connecting to %s (SSL=%s)", endpoint, use_ssl)

            self._client = boto3.client(
                "s3",
                endpoint_url=endpoint,
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name=region,
                config=Config(
                    signature_version="s3v4",
                    connect_timeout=10,
                    read_timeout=int(self._timeout),
                    retries={"max_attempts": 1},  # Retry-Logik übernehmen wir selbst
                ),
            )

            # Bucket anlegen falls nicht vorhanden
            try:
                await self._run_blocking(self._client.head_bucket, Bucket=self._bucket_name)
                logger.info("✅ S3/MinIO bucket '%s' exists", self._bucket_name)
            except ClientError as e:
                code = int(e.response["Error"]["Code"])
                if code == 404:
                    logger.info("Bucket '%s' nicht gefunden – wird angelegt...", self._bucket_name)
                    try:
                        await self._run_blocking(self._client.create_bucket, Bucket=self._bucket_name)
                        logger.info("✅ Bucket '%s' erstellt", self._bucket_name)
                    except Exception as create_exc:
                        logger.exception("❌ Fehler beim Erstellen des Buckets '%s': %s", self._bucket_name, create_exc)
                        raise
                else:
                    logger.exception("❌ Fehler beim Zugriff auf Bucket '%s': %s", self._bucket_name, e)
                    raise

    def session(self) -> BucketSession:
        assert self._client is not None, "BucketEngine not started. Call await engine.start() first."
        return BucketSession(
            client=self._client,
            bucket_name=self._bucket_name,
            timeout=self._timeout,
        )

    # ---------- Retry Helper ----------
    @staticmethod
    async def _retry(
        fn: Callable,
        *args,
        max_retries: int = DEFAULT_MAX_RETRIES,
        initial_backoff: float = DEFAULT_INITIAL_BACKOFF,
        **kwargs,
    ):
        backoff = initial_backoff
        last_exc = None
        for attempt in range(1, max_retries + 1):
            try:
                return await BucketEngine._run_blocking(fn, *args, **kwargs)
            except ClientError as e:
                status = int(e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))
                if status in _RETRYABLE_STATUS:
                    last_exc = e
                    logger.warning(
                        "S3 transient error on attempt %d/%d: %s (retrying in %.1fs)",
                        attempt, max_retries, e, backoff,
                    )
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 16.0)
                else:
                    raise e
            except BotoCoreError as e:
                last_exc = e
                logger.warning(
                    "BotoCoreError on attempt %d/%d: %s (retrying in %.1fs)",
                    attempt, max_retries, e, backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 16.0)
            except Exception as e:
                last_exc = e
                logger.error("S3 non-retryable error: %s", e)
                break
        raise last_exc

    @staticmethod
    async def _run_blocking(fn: Callable, *args, **kwargs):
        """boto3 ist synchron – in Thread ausführen."""
        return await asyncio.to_thread(fn, *args, **kwargs)


# ---- Global Singleton ----
_engine: Optional[BucketEngine] = None


async def get_bucket_engine(bucket_name: Optional[str] = None) -> BucketEngine:
    global _engine
    if _engine is None:
        name = bucket_name or os.getenv("MINIO_BUCKET_NAME", "piatto-bucket")
        _engine = BucketEngine(bucket_name=name)
        await _engine.start()
    return _engine


async def get_bucket_session() -> BucketSession:
    """
    FastAPI Dependency für bucket sessions.
    Verwendung: bucket_session: BucketSession = Depends(get_bucket_session)
    """
    engine = await get_bucket_engine()
    return engine.session()


@asynccontextmanager
async def get_async_bucket_session():
    """
    Async Context Manager für manuelle Verwendung außerhalb von FastAPI.
    Verwendung:
        async with get_async_bucket_session() as session:
            await upload_file(session, ...)
    """
    engine = await get_bucket_engine()
    session = engine.session()
    try:
        yield session
    finally:
        pass  # boto3 Client hält keine offenen Verbindungen über Sessions


