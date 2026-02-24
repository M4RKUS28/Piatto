import os
import logging
import uuid
import mimetypes
from datetime import datetime
from typing import List, Optional, Dict, Any

from fastapi import HTTPException
from botocore.exceptions import ClientError

from ..bucket_session import BucketSession, BucketEngine

logger = logging.getLogger(__name__)

# ------ Policy / Limits ------
MAX_FILE_BYTES = 50 * 1024 * 1024  # 50 MB

ALLOWED_MIME: set[str] = {
    # Images
    "image/jpeg", "image/png", "image/webp",
    # Documents
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

# ------ Helpers ------
def _generate_storage_key(user_id: str, category: str, original_filename: str) -> str:
    """
    Generiert einen eindeutigen Storage-Key:
    users/<user_id>/<category>/<day-month-year>/<random_uuid>.<extension>
    """
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required")
    if not category:
        raise HTTPException(status_code=400, detail="category is required")
    if not original_filename:
        raise HTTPException(status_code=400, detail="filename is required")
    
    # Datum: DD-MM-YYYY
    date_str = datetime.utcnow().strftime("%d-%m-%Y")
    
    # Extension extrahieren
    _, ext = os.path.splitext(original_filename)
    if not ext:
        ext = ".bin"  # Fallback für Dateien ohne Extension
    
    # Eindeutige ID generieren
    unique_id = uuid.uuid4().hex
    
    return f"users/{user_id}/{category}/{date_str}/{unique_id}{ext}"


def _validate_upload_inputs(content_type: Optional[str], file_size: int) -> None:
    if file_size > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail=f"File too large. Max {MAX_FILE_BYTES // (1024*1024)} MB")
    if content_type and content_type not in ALLOWED_MIME:
        raise HTTPException(status_code=415, detail=f"Unsupported MIME type: {content_type}")


def _resolve_content_type(original_filename: str, provided: Optional[str]) -> str:
    if provided:
        return provided

    if original_filename:
        guessed, _ = mimetypes.guess_type(original_filename)
        if guessed:
            return guessed

    raise HTTPException(status_code=400, detail="content_type is required for image upload")

def verify_user_access(key: str, user_id: str) -> None:
    """
    Verifiziert ob der gegebene user_id Zugriff auf die Datei mit dem Key hat.
    Wir gehen davon aus, dass der Key das Format "users/<user_id>/..." hat.
    """
    if not user_id or '/' in user_id:
        raise HTTPException(status_code=400, detail="Invalid user_id")
    if not key.startswith(f"users/{user_id}/"):
        raise HTTPException(status_code=403, detail="Forbidden: You do not have access to this file.")

# ============================================================
# Public API (funktional, erwartet BucketSession als Parameter)
# ============================================================

async def upload_file(
    sess: BucketSession,
    user_id: str,
    category: str,
    tmp_path: str,
    original_filename: str,
    content_type: Optional[str],
) -> Dict[str, Any]:
    """
    Lädt eine Datei hoch und speichert sie mit generiertem Key.

    Returns:
        Dict mit:
        - key: Storage-Key (UUID-basiert)
        - original_filename: Originaler Dateiname
        - content_type: MIME-Type
        - size: Dateigröße in Bytes
        - category: Kategorie
        - uploaded_at: ISO-Timestamp
    """
    if not os.path.exists(tmp_path):
        raise HTTPException(status_code=400, detail="Temp file not found")

    try:
        size = os.path.getsize(tmp_path)
    except OSError:
        raise HTTPException(status_code=400, detail="Cannot stat temp file")

    _validate_upload_inputs(content_type, size)

    key = _generate_storage_key(user_id, category, original_filename)
    uploaded_at = datetime.utcnow().isoformat()

    metadata = {
        "original_filename": original_filename,
        "category": category,
        "uploaded_at": uploaded_at,
    }

    logger.info("S3 upload -> s3://%s/%s (%d bytes, %s)", sess.bucket_name, key, size, content_type)

    try:
        await BucketEngine._retry(
            sess.client.upload_file,
            tmp_path,
            sess.bucket_name,
            key,
            ExtraArgs={
                "ContentType": content_type or "application/octet-stream",
                "Metadata": metadata,
            },
        )
    except ClientError as e:
        logger.exception("Upload failed for s3://%s/%s: %s", sess.bucket_name, key, e)
        raise HTTPException(status_code=500, detail="Upload failed") from e

    return {
        "key": key,
        "original_filename": original_filename,
        "content_type": content_type,
        "size": size,
        "category": category,
        "uploaded_at": uploaded_at,
        "status": "uploaded",
    }


async def get_file_info(sess: BucketSession, key: str) -> Dict[str, Any]:
    """
    Holt File-Informationen inkl. Metadata.
    """
    try:
        response = await BucketEngine._retry(
            sess.client.head_object,
            Bucket=sess.bucket_name,
            Key=key,
        )
    except ClientError as e:
        code = int(e.response["Error"]["Code"])
        if code == 404:
            raise HTTPException(status_code=404, detail="File not found")
        logger.error("Failed to get file info for s3://%s/%s: %s", sess.bucket_name, key, e)
        raise HTTPException(status_code=500, detail="Failed to get file info") from e

    meta = response.get("Metadata", {})
    return {
        "key": key,
        "original_filename": meta.get("original_filename", "unknown"),
        "content_type": response.get("ContentType"),
        "size": response.get("ContentLength"),
        "category": meta.get("category", "uncategorized"),
        "uploaded_at": meta.get("uploaded_at"),
        "public_url": None,  # MinIO-URLs werden über presigned URLs oder eigenen Endpoint gehandhabt
        "status": "exists",
    }


async def get_file(sess: BucketSession, key: str) -> bytes:
    """
    Lädt den kompletten Dateiinhalt als bytes herunter.
    """
    try:
        response = await BucketEngine._retry(
            sess.client.get_object,
            Bucket=sess.bucket_name,
            Key=key,
        )
        content = await BucketEngine._run_blocking(response["Body"].read)
        logger.info("Downloaded file s3://%s/%s (%d bytes)", sess.bucket_name, key, len(content))
        return content
    except ClientError as e:
        code = int(e.response["Error"]["Code"])
        if code == 404:
            raise HTTPException(status_code=404, detail="File not found")
        logger.error("Download failed for s3://%s/%s: %s", sess.bucket_name, key, e)
        raise HTTPException(status_code=500, detail="Download failed") from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Download failed for s3://%s/%s: %s", sess.bucket_name, key, e)
        raise HTTPException(status_code=500, detail="Download failed") from e


async def make_file_public(
    private_sess: BucketSession,
    public_sess: BucketSession,
    key: str,
) -> Dict[str, Any]:
    """
    Kopiert eine Datei vom privaten Bucket in den öffentlichen Bucket und gibt die
    öffentliche URL zurück.

    Parameters
    ----------
    private_sess : BucketSession
        Session des privaten Buckets (Quelle).
    public_sess : BucketSession
        Session des öffentlichen Buckets (Ziel).
    key : str
        Objekt-Key (identisch in beiden Buckets).
    """
    # Metadaten der Quelldatei lesen
    file_info = await get_file_info(private_sess, key)
    content_type = file_info.get("content_type", "application/octet-stream")

    # Stream-Kopie: privat → öffentlich (kein kompletter Download in den Speicher nötig)
    def _copy():
        import io
        resp = private_sess.client.get_object(Bucket=private_sess.bucket_name, Key=key)
        body_stream = resp["Body"]
        public_sess.client.upload_fileobj(
            body_stream,
            public_sess.bucket_name,
            key,
            ExtraArgs={
                "ContentType": content_type,
                "Metadata": file_info.get("metadata", {}),
            },
        )

    try:
        await BucketEngine._run_blocking(_copy)
    except ClientError as e:
        logger.error("Copy to public bucket failed for key '%s': %s", key, e)
        raise HTTPException(status_code=500, detail="Failed to copy file to public bucket") from e

    # Öffentliche URL konstruieren
    endpoint = (
        os.getenv("MINIO_PUBLIC_URL")
        or os.getenv("MINIO_ENDPOINT", "localhost:9000")
    )
    if not endpoint.startswith(("http://", "https://")):
        use_ssl = os.getenv("MINIO_USE_SSL", "false").lower() == "true"
        endpoint = ("https://" if use_ssl else "http://") + endpoint

    public_url = f"{endpoint}/{public_sess.bucket_name}/{key}"
    logger.info("File '%s' copied to public bucket, URL: %s", key, public_url)

    file_info["public_url"] = public_url
    file_info["status"] = "public"
    return file_info


def _presigned_url_for_browser(internal_url: str) -> str:
    """
    Schreibt eine intern generierte presigned URL (z. B. http://minio:9000/...)
    auf den nginx-Proxy-Pfad um (Standard: /minio/...).

    Nginx muss den Request an minio:9000 mit 'Host: minio:9000' weiterleiten,
    damit MinIO die Signatur korrekt verifizieren kann.

    Konfigurierbar via:
      MINIO_ENDPOINT   – interner Hostname:Port  (Default: localhost:9000)
      MINIO_PROXY_PATH – nginx-Pfad-Prefix       (Default: /minio)
    """
    endpoint = os.getenv("MINIO_ENDPOINT", "localhost:9000")
    if not endpoint.startswith(("http://", "https://")):
        endpoint = "http://" + endpoint
    proxy_path = os.getenv("MINIO_PROXY_PATH", "/minio")
    return internal_url.replace(endpoint, proxy_path, 1)


async def generate_signed_get_url(
    sess: BucketSession,
    key: str,
    minutes: int = 60,
) -> Dict[str, Any]:
    """
    Erzeugt eine presigned GET-URL (Standard: 60 Minuten gültig).
    Die zurückgegebene URL zeigt auf den nginx-Proxy-Pfad (/minio/...),
    nicht direkt auf minio:9000, damit Browser sie erreichen können.
    """
    # Prüfe ob Datei existiert
    file_info = await get_file_info(sess, key)

    try:
        url = await BucketEngine._run_blocking(
            sess.client.generate_presigned_url,
            "get_object",
            Params={"Bucket": sess.bucket_name, "Key": key},
            ExpiresIn=minutes * 60,
        )
        # Vom internen Docker-Hostname (minio:9000) auf nginx-Proxy-Pfad umschreiben
        url = _presigned_url_for_browser(url)
        file_info["signed_url"] = url
        file_info["expires_in_minutes"] = minutes
        file_info["status"] = "signed_url_generated"
        return file_info
    except ClientError as e:
        logger.error("presigned GET url failed for s3://%s/%s: %s", sess.bucket_name, key, e)
        raise HTTPException(status_code=500, detail="Failed to generate signed URL") from e


async def generate_signed_put_url(
    sess: BucketSession,
    user_id: str,
    category: str,
    original_filename: str,
    content_type: str,
    minutes: int = 15,
) -> Dict[str, Any]:
    """
    Erzeugt eine presigned PUT-URL, damit das Frontend direkt zu MinIO/S3 hochladen kann.

    WICHTIG: Client muss beim PUT den Header setzen:
    - Content-Type: <gleicher content_type wie hier>
    """
    if content_type not in ALLOWED_MIME:
        raise HTTPException(status_code=415, detail=f"Unsupported MIME type: {content_type}")

    key = _generate_storage_key(user_id, category, original_filename)
    uploaded_at = datetime.utcnow().isoformat()

    try:
        url = await BucketEngine._run_blocking(
            sess.client.generate_presigned_url,
            "put_object",
            Params={
                "Bucket": sess.bucket_name,
                "Key": key,
                "ContentType": content_type,
            },
            ExpiresIn=minutes * 60,
        )

        return {
            "key": key,
            "signed_url": url,
            "method": "PUT",
            "content_type": content_type,
            "expires_in_minutes": minutes,
            "original_filename": original_filename,
            "category": category,
            "uploaded_at": uploaded_at,
            "required_headers": {
                "Content-Type": content_type,
            },
            "status": "upload_url_generated",
        }
    except ClientError as e:
        logger.error("presigned PUT url failed for s3://%s/%s: %s", sess.bucket_name, key, e)
        raise HTTPException(status_code=500, detail="Failed to generate upload URL") from e


async def delete_file(sess: BucketSession, key: str) -> Dict[str, Any]:
    """
    Löscht eine Datei anhand des Keys.
    """
    # Hole Info vor dem Löschen (wirft 404 wenn nicht existent)
    file_info = await get_file_info(sess, key)

    try:
        await BucketEngine._retry(
            sess.client.delete_object,
            Bucket=sess.bucket_name,
            Key=key,
        )
        file_info["status"] = "deleted"
        return file_info
    except HTTPException:
        raise
    except ClientError as e:
        code = int(e.response["Error"]["Code"])
        if code == 404:
            raise HTTPException(status_code=404, detail="File not found")
        logger.error("Delete failed for s3://%s/%s: %s", sess.bucket_name, key, e)
        raise HTTPException(status_code=500, detail="Delete failed") from e


async def file_exists(sess: BucketSession, key: str) -> Dict[str, Any]:
    """
    Prüft ob Datei existiert und gibt Info zurück.
    """
    try:
        return await get_file_info(sess, key)
    except HTTPException as e:
        if e.status_code == 404:
            return {
                "key": key,
                "exists": False,
                "status": "not_found",
            }
        raise


async def list_files(
    sess: BucketSession,
    user_id: str,
    category: Optional[str] = None,
    date_prefix: Optional[str] = None,
    max_results: int = 1000
) -> List[Dict[str, Any]]:
    """
    Listet Dateien eines Users auf, optional gefiltert nach Kategorie und/oder Datum.
    """
    if category and date_prefix:
        pre = f"users/{user_id}/{category}/{date_prefix}"
    elif category:
        pre = f"users/{user_id}/{category}/"
    else:
        pre = f"users/{user_id}/"

    try:
        def _list_objects():
            result = []
            paginator = sess.client.get_paginator("list_objects_v2")
            pages = paginator.paginate(
                Bucket=sess.bucket_name,
                Prefix=pre,
                PaginationConfig={"MaxItems": max_results},
            )
            for page in pages:
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    # Hole Metadata via head_object (list liefert keine user metadata)
                    try:
                        head = sess.client.head_object(Bucket=sess.bucket_name, Key=key)
                        meta = head.get("Metadata", {})
                        content_type = head.get("ContentType")
                        size = head.get("ContentLength")
                    except ClientError:
                        meta = {}
                        content_type = None
                        size = obj.get("Size")

                    result.append({
                        "key": key,
                        "original_filename": meta.get("original_filename", "unknown"),
                        "content_type": content_type,
                        "size": size,
                        "category": meta.get("category", "uncategorized"),
                        "uploaded_at": meta.get("uploaded_at"),
                        "status": "exists",
                    })
            return result

        files = await BucketEngine._run_blocking(_list_objects)
        return files
    except ClientError as e:
        logger.error("List files failed under s3://%s/%s: %s", sess.bucket_name, pre, e)
        raise HTTPException(status_code=500, detail="List files failed") from e


async def save_image_bytes(
    sess: BucketSession,
    user_id: str,
    category: str,
    image_bytes: bytes,
    original_filename: str,
    content_type: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Speichert ein Bild direkt aus Bytes im Bucket.
    """
    if not isinstance(image_bytes, (bytes, bytearray)):
        raise HTTPException(status_code=400, detail="image_bytes must be bytes-like")

    if not image_bytes:
        raise HTTPException(status_code=400, detail="image_bytes is empty")

    resolved_content_type = _resolve_content_type(original_filename, content_type)
    size = len(image_bytes)
    _validate_upload_inputs(resolved_content_type, size)

    key = _generate_storage_key(user_id, category, original_filename)
    uploaded_at = datetime.utcnow().isoformat()

    metadata = {
        "original_filename": original_filename,
        "category": category,
        "uploaded_at": uploaded_at,
    }

    logger.info("S3 upload (bytes) -> s3://%s/%s (%d bytes, %s)", sess.bucket_name, key, size, resolved_content_type)

    import io
    try:
        await BucketEngine._retry(
            sess.client.upload_fileobj,
            io.BytesIO(bytes(image_bytes)),
            sess.bucket_name,
            key,
            ExtraArgs={
                "ContentType": resolved_content_type,
                "Metadata": metadata,
            },
        )
    except ClientError as e:
        logger.exception("Upload (bytes) failed for s3://%s/%s: %s", sess.bucket_name, key, e)
        raise HTTPException(status_code=500, detail="Upload failed") from e

    return {
        "key": key,
        "original_filename": original_filename,
        "content_type": resolved_content_type,
        "size": size,
        "category": category,
        "uploaded_at": uploaded_at,
        "status": "uploaded",
    }
