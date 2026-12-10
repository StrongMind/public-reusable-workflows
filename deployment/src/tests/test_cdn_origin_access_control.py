import pytest
from botocore.exceptions import ClientError

from strongmind_deployment.container import find_cdn_origin_access_control_id


class PagedClient:
    def __init__(self, pages):
        self.pages = pages
        self.markers = []

    def list_origin_access_controls(self, **params):
        marker = params.get("Marker")
        self.markers.append(marker)
        return {"OriginAccessControlList": self.pages[marker]}


def oac(name, oac_id, origin_type="s3"):
    return {"Name": name, "Id": oac_id, "OriginAccessControlOriginType": origin_type}


def describe_find_cdn_origin_access_control_id():
    def it_finds_the_oac_on_a_later_page():
        client = PagedClient({
            None: {"Items": [oac("smi-graph-oac", "A")], "IsTruncated": True, "NextMarker": "p2"},
            "p2": {"Items": [oac("strongmind-cdn-stage", "B")], "IsTruncated": False},
        })

        assert find_cdn_origin_access_control_id(client, "strongmind-cdn-stage") == "B"
        assert client.markers == [None, "p2"]

    def it_ignores_an_oac_with_the_bucket_name_for_another_origin_type():
        client = PagedClient({
            None: {"Items": [oac("strongmind-cdn-stage", "M", origin_type="mediastore")], "IsTruncated": False},
        })

        assert find_cdn_origin_access_control_id(client, "strongmind-cdn-stage") is None

    def it_returns_none_when_the_account_has_no_oacs():
        client = PagedClient({None: {"IsTruncated": False}})

        assert find_cdn_origin_access_control_id(client, "strongmind-cdn-prod") is None

    def it_raises_api_errors_instead_of_treating_them_as_missing():
        class DeniedClient:
            def list_origin_access_controls(self, **params):
                raise ClientError({"Error": {"Code": "AccessDenied", "Message": "not authorized"}},
                                  "ListOriginAccessControls")

        with pytest.raises(ClientError, match="AccessDenied"):
            find_cdn_origin_access_control_id(DeniedClient(), "strongmind-cdn-stage")
