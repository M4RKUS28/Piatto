"""
MinIO / S3-kompatibler Object Storage Session Manager.

Ersetzt die frühere Google Cloud Storage (GCS) Implementierung.
Nutzt boto3 mit dem S3-kompatiblen MinIO-API.

Zwei Buckets:
  - Privat  (MINIO_BUCKET_NAME)        – kein öffentlicher Zugriff; Zugriff über signed URLs
  - Öffentlich (MINIO_PUBLIC_BUCKET_NAME) – public-read Policy; direkt per URL erreichbar

make_file_public() kopiert eine Datei vom privaten in den öffentlichen Bucket.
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

    async def start(self, public_policy: bool = False) -> None:
        """Initialisiert boto3-Client und stellt sicher, dass der Bucket existiert (idempotent).

        Parameters
        ----------
        public_policy:
            True  → setzt eine public-read Bucket-Policy (öffentlicher Bucket).
            False → keine Policy gesetzt; Zugriff nur über Credentials / signed URLs (privater Bucket).
        """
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

            # Bucket-Policy: nur für den öffentlichen Bucket auf public-read setzen.
            # MinIO unterstützt kein per-Object ACL; der private Bucket bleibt ohne Policy.
            if public_policy:
                import json as _json
                public_read_policy = _json.dumps({
                    "Version": "2012-10-17",
                    "Statement": [{
                        "Effect": "Allow",
                        "Principal": {"AWS": ["*"]},
                        "Action": ["s3:GetObject"],
                        "Resource": [f"arn:aws:s3:::{self._bucket_name}/*"],
                    }],
                })
                try:
                    await self._run_blocking(
                        self._client.put_bucket_policy,
                        Bucket=self._bucket_name,
                        Policy=public_read_policy,
                    )
                    logger.info("✅ Bucket '%s' public-read policy gesetzt", self._bucket_name)
                except ClientError as policy_exc:
                    logger.warning("⚠️ Bucket-Policy konnte nicht gesetzt werden: %s", policy_exc)
            else:
                logger.info("🔒 Bucket '%s' bleibt privat (keine öffentliche Policy)", self._bucket_name)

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


# ---- Global Singletons ----
_engine: Optional[BucketEngine] = None          # privater Bucket
_public_engine: Optional[BucketEngine] = None   # öffentlicher Bucket


# ---------- Privater Bucket ----------

async def get_bucket_engine(bucket_name: Optional[str] = None) -> BucketEngine:
    """Gibt die Engine für den **privaten** Bucket zurück (kein öffentlicher Zugriff)."""
    global _engine
    if _engine is None:
        name = bucket_name or os.getenv("MINIO_BUCKET_NAME", "piatto-bucket")
        _engine = BucketEngine(bucket_name=name)
        await _engine.start(public_policy=False)
    return _engine


async def get_bucket_session() -> BucketSession:
    """
    FastAPI Dependency für den **privaten** Bucket.
    Verwendung: sess: BucketSession = Depends(get_bucket_session)
    """
    engine = await get_bucket_engine()
    return engine.session()


@asynccontextmanager
async def get_async_bucket_session():
    """
    Async Context Manager für die manuelle Verwendung des privaten Buckets außerhalb von FastAPI.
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


# ---------- Öffentlicher Bucket ----------

async def get_public_bucket_engine(bucket_name: Optional[str] = None) -> BucketEngine:
    """Gibt die Engine für den **öffentlichen** Bucket zurück (public-read Policy)."""
    global _public_engine
    if _public_engine is None:
        name = bucket_name or os.getenv("MINIO_PUBLIC_BUCKET_NAME", "piatto-public")
        _public_engine = BucketEngine(bucket_name=name)
        await _public_engine.start(public_policy=True)
    return _public_engine


async def get_public_bucket_session() -> BucketSession:
    """
    FastAPI Dependency für den **öffentlichen** Bucket.
    Verwendung: pub_sess: BucketSession = Depends(get_public_bucket_session)
    """
    engine = await get_public_bucket_engine()
    return engine.session()


@asynccontextmanager
async def get_async_public_bucket_session():
    """
    Async Context Manager für die manuelle Verwendung des öffentlichen Buckets.
    """
    engine = await get_public_bucket_engine()
    session = engine.session()
    try:
        yield session
    finally:
        pass


