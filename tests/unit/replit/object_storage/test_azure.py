import xml.etree.ElementTree as ET
from unittest.mock import MagicMock, patch

import pytest
import requests
from google.cloud import storage
from replit.object_storage import Client, Object
from replit.object_storage._azure import AZURE_BLOCK_SIZE_BYTES
from replit.object_storage._config import REPLIT_TOKEN_URL
from replit.object_storage.errors import (
    BucketNotFoundError,
    ForbiddenError,
    ObjectNotFoundError,
    TooManyRequestsError,
    UnauthorizedError,
)

from tests.unit.replit.object_storage.mocks import (
    build_mock_default_bucket_response,
    build_mock_gcs_client,
)

AZURE_ENDPOINT = "https://storage.example.test/azblob"
AZURE_TOKEN = "placeholder-azure-token"


def _make_response(
    status_code: int = 200,
    content: bytes = b"",
    headers=None,
    json_data=None,
) -> MagicMock:
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 400
    resp.content = content
    resp.headers = headers or {}
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("no json")
    resp.iter_content.return_value = [content] if content else []
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(
            f"HTTP {status_code}"
        )
    else:
        resp.raise_for_status.return_value = None
    return resp


def _azure_token_response(
    token: str = AZURE_TOKEN,
    endpoint: str = AZURE_ENDPOINT,
    expires_in: int = 3600,
) -> MagicMock:
    return _make_response(
        status_code=200,
        json_data={
            "provider": "azure",
            "backend": "azblob",
            "endpoint": endpoint,
            "access_token": token,
            "expires_in": expires_in,
        },
    )


class TestBackendSelection:
    def test_selects_azure_when_sidecar_returns_azblob(self):
        mock_gcs_ctor = build_mock_gcs_client()
        with patch.object(storage, "Client", mock_gcs_ctor), patch.object(
            requests, "post", return_value=_azure_token_response()
        ) as mock_post, patch.object(
            requests, "request", return_value=_make_response(200)
        ) as mock_req:
            assert Client("my-bucket").exists("hello.txt") is True

        mock_post.assert_called_once_with(
            REPLIT_TOKEN_URL, timeout=10, allow_redirects=False
        )
        mock_gcs_ctor.assert_not_called()
        call_args = mock_req.call_args
        assert call_args.args == ("HEAD", f"{AZURE_ENDPOINT}/my-bucket/hello.txt")
        assert call_args.kwargs["headers"]["Authorization"] == f"Bearer {AZURE_TOKEN}"

    @pytest.mark.parametrize(
        "token_payload",
        [
            {"access_token": "gcs-token", "expires_in": 3600},
            {
                "provider": "aws",
                "backend": "s3",
                "endpoint": "https://s3.example.test",
                "access_token": "tok",
            },
            {"provider": "azure", "backend": "azblob", "access_token": "tok"},
            {"provider": "azure", "backend": "azblob", "endpoint": AZURE_ENDPOINT},
        ],
    )
    def test_falls_back_to_gcs_for_non_azure_responses(self, token_payload):
        mock_gcs_ctor = build_mock_gcs_client()
        with patch.object(storage, "Client", mock_gcs_ctor), patch.object(
            requests, "post", return_value=_make_response(200, json_data=token_payload)
        ):
            assert Client("my-bucket").exists("hello.txt") is True

        mock_gcs_ctor.assert_called_once()

    def test_falls_back_to_gcs_on_sidecar_error(self):
        mock_gcs_ctor = build_mock_gcs_client()
        with patch.object(storage, "Client", mock_gcs_ctor), patch.object(
            requests, "post", side_effect=requests.ConnectionError("refused")
        ):
            assert Client("my-bucket").exists("hello.txt") is True

        mock_gcs_ctor.assert_called_once()

    def test_default_bucket_resolution_works_on_azure(self):
        with patch.object(
            requests, "post", return_value=_azure_token_response()
        ), patch.object(
            requests, "get", return_value=build_mock_default_bucket_response()
        ), patch.object(
            requests, "request", return_value=_make_response(200)
        ) as mock_req:
            assert Client().exists("file.txt") is True

        assert mock_req.call_args.args == (
            "HEAD",
            f"{AZURE_ENDPOINT}/bucket-id/file.txt",
        )


class TestAzureOperations:
    @pytest.fixture(autouse=True)
    def azure_sidecar(self):
        with patch.object(
            requests, "post", return_value=_azure_token_response()
        ) as mock_post:
            self.mock_post = mock_post
            yield

    def test_upload_from_bytes_single_put(self):
        with patch.object(
            requests, "request", return_value=_make_response(201)
        ) as mock_req:
            Client("my-bucket").upload_from_bytes("dir/hello world.bin", b"abc123")

        assert mock_req.call_args.args == (
            "PUT",
            f"{AZURE_ENDPOINT}/my-bucket/dir/hello%20world.bin",
        )
        assert mock_req.call_args.kwargs["headers"]["x-ms-blob-type"] == "BlockBlob"
        assert mock_req.call_args.kwargs["data"] == b"abc123"

    def test_upload_from_bytes_chunked_block_list(self):
        payload = b"x" * (AZURE_BLOCK_SIZE_BYTES + 10)
        with patch.object(
            requests, "request", return_value=_make_response(201)
        ) as mock_req:
            Client("my-bucket").upload_from_bytes("big.bin", payload)

        # 2 Put Block calls + 1 Put Block List call
        assert mock_req.call_count == 3
        first_call, second_call, commit_call = mock_req.call_args_list
        assert first_call.kwargs["params"]["comp"] == "block"
        assert len(first_call.kwargs["data"]) == AZURE_BLOCK_SIZE_BYTES
        assert second_call.kwargs["params"]["comp"] == "block"
        assert len(second_call.kwargs["data"]) == 10
        assert commit_call.kwargs["params"] == {"comp": "blocklist"}
        root = ET.fromstring(commit_call.kwargs["data"])
        block_ids = [el.text for el in root.findall("Latest")]
        assert block_ids == [
            first_call.kwargs["params"]["blockid"],
            second_call.kwargs["params"]["blockid"],
        ]

    def test_upload_from_text(self):
        with patch.object(
            requests, "request", return_value=_make_response(201)
        ) as mock_req:
            Client("my-bucket").upload_from_text("note.txt", "héllo")

        assert mock_req.call_args.kwargs["data"] == "héllo".encode("utf-8")

    def test_upload_from_filename(self, tmp_path):
        src = tmp_path / "sample.txt"
        src.write_bytes(b"file-body")
        with patch.object(
            requests, "request", return_value=_make_response(201)
        ) as mock_req:
            Client("my-bucket").upload_from_filename("sample.txt", str(src))

        assert mock_req.call_args.args == (
            "PUT",
            f"{AZURE_ENDPOINT}/my-bucket/sample.txt",
        )
        assert mock_req.call_args.kwargs["data"] == b"file-body"

    def test_download_as_bytes_and_text(self):
        with patch.object(
            requests, "request", return_value=_make_response(200, content=b"hello")
        ):
            client = Client("my-bucket")
            assert client.download_as_bytes("a.txt") == b"hello"
            assert client.download_as_text("a.txt") == "hello"

    def test_download_to_filename_writes_file(self, tmp_path):
        dest = tmp_path / "out.bin"
        resp = _make_response(200, content=b"chunked-data")
        resp.iter_content.return_value = [b"chunked-", b"data"]
        with patch.object(requests, "request", return_value=resp):
            Client("my-bucket").download_to_filename("a.bin", str(dest))

        assert dest.read_bytes() == b"chunked-data"
        resp.close.assert_called_once()

    def test_download_to_filename_not_found_does_not_create_file(self, tmp_path):
        dest = tmp_path / "missing.bin"
        resp = _make_response(404, headers={"x-ms-error-code": "BlobNotFound"})
        with patch.object(requests, "request", return_value=resp), pytest.raises(
            ObjectNotFoundError
        ):
            Client("my-bucket").download_to_filename("missing.bin", str(dest))

        assert not dest.exists()
        resp.close.assert_called_once()

    def test_exists_true_false_and_bucket_not_found(self):
        with patch.object(requests, "request", return_value=_make_response(200)):
            assert Client("my-bucket").exists("present.txt") is True

        with patch.object(
            requests,
            "request",
            return_value=_make_response(
                404, headers={"x-ms-error-code": "BlobNotFound"}
            ),
        ):
            assert Client("my-bucket").exists("absent.txt") is False

        with patch.object(
            requests,
            "request",
            return_value=_make_response(
                404, headers={"x-ms-error-code": "ContainerNotFound"}
            ),
        ), pytest.raises(BucketNotFoundError):
            Client("missing-bucket").exists("any.txt")

    def test_delete_success_not_found_and_ignore(self):
        with patch.object(
            requests, "request", return_value=_make_response(202)
        ) as mock_req:
            assert Client("my-bucket").delete("a.txt") is None
        assert mock_req.call_args.args == (
            "DELETE",
            f"{AZURE_ENDPOINT}/my-bucket/a.txt",
        )

        not_found = _make_response(404, headers={"x-ms-error-code": "BlobNotFound"})
        with patch.object(requests, "request", return_value=not_found), pytest.raises(
            ObjectNotFoundError
        ):
            Client("my-bucket").delete("a.txt")

        with patch.object(requests, "request", return_value=not_found):
            assert Client("my-bucket").delete("a.txt", ignore_not_found=True) is None

    def test_copy_streams_source_to_dest(self):
        get_resp = _make_response(200, content=b"copied-content")
        put_resp = _make_response(201)
        with patch.object(
            requests, "request", side_effect=[get_resp, put_resp]
        ) as mock_req:
            Client("my-bucket").copy("src.txt", "dst.txt")

        assert mock_req.call_args_list[0].args == (
            "GET",
            f"{AZURE_ENDPOINT}/my-bucket/src.txt",
        )
        assert mock_req.call_args_list[1].args == (
            "PUT",
            f"{AZURE_ENDPOINT}/my-bucket/dst.txt",
        )
        assert mock_req.call_args_list[1].kwargs["data"] == b"copied-content"

    def test_copy_source_not_found(self):
        resp = _make_response(404, headers={"x-ms-error-code": "BlobNotFound"})
        with patch.object(requests, "request", return_value=resp), pytest.raises(
            ObjectNotFoundError
        ):
            Client("my-bucket").copy("missing.txt", "dst.txt")

    def test_list_pagination_and_filters(self):
        page1 = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b"<EnumerationResults><Blobs>"
            b"<Blob><Name>a/1.txt</Name></Blob>"
            b"<Blob><Name>a/2.log</Name></Blob>"
            b"</Blobs><NextMarker>tok-2</NextMarker></EnumerationResults>"
        )
        page2 = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b"<EnumerationResults><Blobs>"
            b"<Blob><Name>a/3.txt</Name></Blob>"
            b"<Blob><Name>a/4.txt</Name></Blob>"
            b"</Blobs><NextMarker /></EnumerationResults>"
        )
        with patch.object(
            requests,
            "request",
            side_effect=[
                _make_response(200, content=page1),
                _make_response(200, content=page2),
            ],
        ) as mock_req:
            items = Client("my-bucket").list(
                prefix="a/",
                start_offset="a/1.txt",
                end_offset="a/4.txt",
                match_glob="a/*.txt",
                max_results=2,
            )

        assert items == [Object(name="a/1.txt"), Object(name="a/3.txt")]
        assert mock_req.call_args_list[0].kwargs["params"] == {
            "restype": "container",
            "comp": "list",
            "prefix": "a/",
        }
        assert mock_req.call_args_list[1].kwargs["params"] == {
            "restype": "container",
            "comp": "list",
            "prefix": "a/",
            "marker": "tok-2",
        }

    def test_token_refresh_on_401(self):
        self.mock_post.side_effect = [
            _azure_token_response(token="stale-token"),
            _azure_token_response(token="fresh-token"),
        ]
        with patch.object(
            requests,
            "request",
            side_effect=[
                _make_response(401),
                _make_response(200, content=b"ok"),
            ],
        ) as mock_req:
            result = Client("my-bucket").download_as_bytes("file.txt")

        assert result == b"ok"
        assert (
            mock_req.call_args_list[0].kwargs["headers"]["Authorization"]
            == "Bearer stale-token"
        )
        assert (
            mock_req.call_args_list[1].kwargs["headers"]["Authorization"]
            == "Bearer fresh-token"
        )

    @pytest.mark.parametrize(
        ("status_code", "headers", "body", "expected_error"),
        [
            (401, {}, b"", UnauthorizedError),
            (403, {}, b"", ForbiddenError),
            (404, {"x-ms-error-code": "BlobNotFound"}, b"", ObjectNotFoundError),
            (
                404,
                {},
                b"<Error><Code>ContainerNotFound</Code></Error>",
                BucketNotFoundError,
            ),
            (429, {}, b"", TooManyRequestsError),
        ],
    )
    def test_error_mapping(self, status_code, headers, body, expected_error):
        resp = _make_response(status_code, content=body, headers=headers)
        with patch.object(requests, "request", return_value=resp), pytest.raises(
            expected_error
        ):
            Client("my-bucket").download_as_bytes("file.txt")
