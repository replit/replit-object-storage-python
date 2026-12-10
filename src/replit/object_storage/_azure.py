"""Azure Blob Storage backend using the Azure Blob REST API over requests."""

import base64
import fnmatch
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from email.utils import formatdate
from typing import Dict, Iterable, List, Optional, Union
from urllib.parse import quote

import requests
from replit.object_storage._config import REPLIT_TOKEN_URL
from replit.object_storage.errors import (
    BucketNotFoundError,
    ForbiddenError,
    ObjectNotFoundError,
    TooManyRequestsError,
    UnauthorizedError,
)
from replit.object_storage.object import Object

AZURE_API_VERSION = "2023-11-03"
AZURE_BLOCK_SIZE_BYTES = 4 * 1024 * 1024
AZURE_DOWNLOAD_CHUNK_SIZE = 65536
TOKEN_REQUEST_TIMEOUT_SECONDS = 10
TOKEN_REFRESH_MARGIN_SECONDS = 60
DEFAULT_TOKEN_EXPIRES_IN_SECONDS = 3600.0
REQUEST_TIMEOUT_SECONDS = 60


@dataclass
class _AzureTokenConfig:
    """Configuration returned by the sidecar for Azure Blob Storage."""

    endpoint: str
    access_token: str
    expires_at: float


def _fetch_azure_token_config() -> Optional[_AzureTokenConfig]:
    """Queries the sidecar token endpoint and returns Azure config if active.

    Returns:
        An _AzureTokenConfig when the sidecar reports provider == "azure" and
        backend == "azblob" with a valid endpoint and access_token; otherwise None.
    """
    try:
        response = requests.post(
            REPLIT_TOKEN_URL,
            timeout=TOKEN_REQUEST_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except requests.RequestException:
        return None

    if not response.ok:
        return None

    try:
        data = response.json()
    except ValueError:
        return None

    if not isinstance(data, dict):
        return None

    if data.get("provider") != "azure" or data.get("backend") != "azblob":
        return None

    endpoint = data.get("endpoint")
    access_token = data.get("access_token")
    if (
        not isinstance(endpoint, str)
        or not endpoint.strip()
        or not isinstance(access_token, str)
        or not access_token
    ):
        return None

    raw_expires = data.get("expires_in")
    if (
        isinstance(raw_expires, (int, float))
        and not isinstance(raw_expires, bool)
        and raw_expires > 0
    ):
        expires_in = float(raw_expires)
    else:
        expires_in = DEFAULT_TOKEN_EXPIRES_IN_SECONDS

    return _AzureTokenConfig(
        endpoint=endpoint.strip().rstrip("/"),
        access_token=access_token,
        expires_at=time.monotonic() + expires_in,
    )


def _encode_block_id(index: int) -> str:
    return base64.b64encode(f"{index:08d}".encode("ascii")).decode("ascii")


def _extract_azure_error_code(response: requests.Response) -> str:
    code = response.headers.get("x-ms-error-code")
    if code:
        return code
    if not response.content:
        return ""
    try:
        root = ET.fromstring(response.content)
    except ET.ParseError:
        return ""
    return root.findtext("Code") or ""


def _raise_for_azure_error(response: requests.Response) -> None:
    if response.status_code < 400:
        return
    if response.status_code == 401:
        raise UnauthorizedError("The requested operation is not allowed.")
    if response.status_code == 403:
        raise ForbiddenError("Access to the requested resource is not allowed.")
    if response.status_code == 404:
        if _extract_azure_error_code(response) == "ContainerNotFound":
            raise BucketNotFoundError("The requested bucket could not be found.")
        raise ObjectNotFoundError("The requested object could not be found.")
    if response.status_code == 429:
        raise TooManyRequestsError("Rate limit exceeded.")
    response.raise_for_status()


class _AzureBlobBackend:
    """Storage backend targeting Azure Blob Storage via REST."""

    def __init__(self, initial_config: _AzureTokenConfig) -> None:
        self._config = initial_config

    def _get_config(self, force_refresh: bool = False) -> _AzureTokenConfig:
        if (
            force_refresh
            or time.monotonic()
            >= self._config.expires_at - TOKEN_REFRESH_MARGIN_SECONDS
        ):
            refreshed = _fetch_azure_token_config()
            if refreshed is None:
                raise UnauthorizedError("The requested operation is not allowed.")
            self._config = refreshed
        return self._config

    def _container_url(self, config: _AzureTokenConfig, bucket_id: str) -> str:
        return f"{config.endpoint}/{quote(bucket_id, safe='')}"

    def _blob_url(
        self, config: _AzureTokenConfig, bucket_id: str, object_name: str
    ) -> str:
        encoded_name = quote(object_name.lstrip("/"), safe="/")
        return f"{self._container_url(config, bucket_id)}/{encoded_name}"

    def _request(
        self,
        method: str,
        bucket_id: str,
        object_name: Optional[str] = None,
        *,
        params: Optional[Dict[str, str]] = None,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[bytes] = None,
        stream: bool = False,
    ) -> requests.Response:
        config = self._get_config()
        response = self._send(
            method,
            config,
            bucket_id,
            object_name,
            params=params,
            headers=headers,
            data=data,
            stream=stream,
        )
        if response.status_code == 401:
            response.close()
            config = self._get_config(force_refresh=True)
            response = self._send(
                method,
                config,
                bucket_id,
                object_name,
                params=params,
                headers=headers,
                data=data,
                stream=stream,
            )
        return response

    def _send(
        self,
        method: str,
        config: _AzureTokenConfig,
        bucket_id: str,
        object_name: Optional[str],
        *,
        params: Optional[Dict[str, str]],
        headers: Optional[Dict[str, str]],
        data: Optional[bytes],
        stream: bool,
    ) -> requests.Response:
        url = (
            self._container_url(config, bucket_id)
            if object_name is None
            else self._blob_url(config, bucket_id, object_name)
        )
        req_headers = {
            "Authorization": f"Bearer {config.access_token}",
            "x-ms-version": AZURE_API_VERSION,
            "x-ms-date": formatdate(usegmt=True),
        }
        if headers:
            req_headers.update(headers)
        return requests.request(
            method,
            url,
            params=params,
            headers=req_headers,
            data=data,
            stream=stream,
            timeout=REQUEST_TIMEOUT_SECONDS,
            allow_redirects=False,
        )

    def _put_blob(self, bucket_id: str, dest_object_name: str, data: bytes) -> None:
        response = self._request(
            "PUT",
            bucket_id,
            dest_object_name,
            headers={
                "x-ms-blob-type": "BlockBlob",
                "Content-Length": str(len(data)),
            },
            data=data,
        )
        _raise_for_azure_error(response)

    def _stage_block(
        self, bucket_id: str, dest_object_name: str, block_id: str, data: bytes
    ) -> None:
        response = self._request(
            "PUT",
            bucket_id,
            dest_object_name,
            params={"comp": "block", "blockid": block_id},
            headers={"Content-Length": str(len(data))},
            data=data,
        )
        _raise_for_azure_error(response)

    def _commit_block_list(
        self, bucket_id: str, dest_object_name: str, block_ids: List[str]
    ) -> None:
        items = "".join(f"<Latest>{block_id}</Latest>" for block_id in block_ids)
        xml_body = (
            f'<?xml version="1.0" encoding="utf-8"?><BlockList>{items}</BlockList>'
        ).encode("utf-8")
        response = self._request(
            "PUT",
            bucket_id,
            dest_object_name,
            params={"comp": "blocklist"},
            headers={
                "Content-Type": "application/xml",
                "Content-Length": str(len(xml_body)),
            },
            data=xml_body,
        )
        _raise_for_azure_error(response)

    def _upload_chunks(
        self, bucket_id: str, dest_object_name: str, chunks: Iterable[bytes]
    ) -> None:
        buffer = bytearray()
        block_ids: List[str] = []

        for chunk in chunks:
            if not chunk:
                continue
            buffer.extend(chunk)
            while len(buffer) > AZURE_BLOCK_SIZE_BYTES:
                block_data = bytes(buffer[:AZURE_BLOCK_SIZE_BYTES])
                del buffer[:AZURE_BLOCK_SIZE_BYTES]
                block_id = _encode_block_id(len(block_ids))
                self._stage_block(bucket_id, dest_object_name, block_id, block_data)
                block_ids.append(block_id)

        if not block_ids:
            self._put_blob(bucket_id, dest_object_name, bytes(buffer))
            return

        if buffer:
            block_id = _encode_block_id(len(block_ids))
            self._stage_block(bucket_id, dest_object_name, block_id, bytes(buffer))
            block_ids.append(block_id)

        self._commit_block_list(bucket_id, dest_object_name, block_ids)

    def copy(self, bucket_id: str, object_name: str, dest_object_name: str) -> None:
        """Copies an object within the same bucket."""
        response = self._request("GET", bucket_id, object_name, stream=True)
        try:
            _raise_for_azure_error(response)
            self._upload_chunks(
                bucket_id,
                dest_object_name,
                response.iter_content(chunk_size=AZURE_DOWNLOAD_CHUNK_SIZE),
            )
        finally:
            response.close()

    def delete(
        self, bucket_id: str, object_name: str, ignore_not_found: bool = False
    ) -> None:
        """Deletes an object from the bucket."""
        response = self._request("DELETE", bucket_id, object_name)
        if response.status_code == 404:
            if _extract_azure_error_code(response) == "ContainerNotFound":
                raise BucketNotFoundError("The requested bucket could not be found.")
            if ignore_not_found:
                return
            raise ObjectNotFoundError("The requested object could not be found.")
        _raise_for_azure_error(response)

    def download_as_bytes(self, bucket_id: str, object_name: str) -> bytes:
        """Downloads an object as bytes."""
        response = self._request("GET", bucket_id, object_name)
        _raise_for_azure_error(response)
        return response.content

    def download_as_text(self, bucket_id: str, object_name: str) -> str:
        """Downloads an object as a UTF-8 string."""
        return self.download_as_bytes(bucket_id, object_name).decode("utf-8")

    def download_to_filename(
        self, bucket_id: str, object_name: str, dest_filename: str
    ) -> None:
        """Downloads an object to a local file."""
        response = self._request("GET", bucket_id, object_name, stream=True)
        try:
            _raise_for_azure_error(response)
            with open(dest_filename, "wb") as dest_file:
                for chunk in response.iter_content(
                    chunk_size=AZURE_DOWNLOAD_CHUNK_SIZE
                ):
                    if chunk:
                        dest_file.write(chunk)
        finally:
            response.close()

    def exists(self, bucket_id: str, object_name: str) -> bool:
        """Checks whether an object exists."""
        response = self._request("HEAD", bucket_id, object_name)
        if response.status_code == 404:
            if _extract_azure_error_code(response) == "ContainerNotFound":
                raise BucketNotFoundError("The requested bucket could not be found.")
            return False
        _raise_for_azure_error(response)
        return True

    def list(
        self,
        bucket_id: str,
        end_offset: Optional[str] = None,
        match_glob: Optional[str] = None,
        max_results: Optional[int] = None,
        prefix: Optional[str] = None,
        start_offset: Optional[str] = None,
    ) -> List[Object]:
        """Lists objects in the bucket matching optional filters."""
        if max_results is not None and max_results <= 0:
            return []

        results: List[Object] = []
        marker: Optional[str] = None
        client_side_filter = (
            start_offset is not None
            or end_offset is not None
            or match_glob is not None
        )

        while True:
            params: Dict[str, str] = {"restype": "container", "comp": "list"}
            if prefix is not None:
                params["prefix"] = prefix
            if marker:
                params["marker"] = marker
            if max_results is not None and not client_side_filter:
                params["maxresults"] = str(max_results - len(results))

            response = self._request("GET", bucket_id, params=params)
            _raise_for_azure_error(response)

            root = ET.fromstring(response.content)
            for name_el in root.findall("./Blobs/Blob/Name"):
                name = name_el.text or ""
                if start_offset is not None and name < start_offset:
                    continue
                if end_offset is not None and name >= end_offset:
                    continue
                if match_glob is not None and not fnmatch.fnmatchcase(
                    name, match_glob
                ):
                    continue
                results.append(Object(name=name))
                if max_results is not None and len(results) >= max_results:
                    return results

            next_marker = root.findtext("./NextMarker") or ""
            if not next_marker:
                break
            marker = next_marker

        return results

    def upload_from_filename(
        self, bucket_id: str, dest_object_name: str, src_filename: str
    ) -> None:
        """Uploads an object from a local file."""
        def _file_chunks() -> Iterable[bytes]:
            with open(src_filename, "rb") as src_file:
                while True:
                    chunk = src_file.read(AZURE_BLOCK_SIZE_BYTES)
                    if not chunk:
                        break
                    yield chunk

        self._upload_chunks(bucket_id, dest_object_name, _file_chunks())

    def upload_from_bytes(
        self, bucket_id: str, dest_object_name: str, src_data: bytes
    ) -> None:
        """Uploads an object from bytes."""
        if len(src_data) <= AZURE_BLOCK_SIZE_BYTES:
            self._put_blob(bucket_id, dest_object_name, src_data)
            return

        chunks = (
            src_data[i : i + AZURE_BLOCK_SIZE_BYTES]
            for i in range(0, len(src_data), AZURE_BLOCK_SIZE_BYTES)
        )
        self._upload_chunks(bucket_id, dest_object_name, chunks)

    def upload_from_text(
        self, bucket_id: str, dest_object_name: str, src_data: Union[bytes, str]
    ) -> None:
        """Uploads an object from text or bytes."""
        payload = src_data.encode("utf-8") if isinstance(src_data, str) else src_data
        self.upload_from_bytes(bucket_id, dest_object_name, payload)
