"""
find_files via the server-side Data Management folder search
(`GET projects/{pid}/folders/{fid}/search`), its fallback to the folder walk, and the
token refresh that drops `data:search` for logins made before the scope was added.

All APS calls are intercepted by respx; the 3-legged auth helper is patched.
"""
import json
import urllib.parse

import httpx
import pytest
import respx
from unittest.mock import patch

import aps_mcp
from conftest import (
    FAKE_TOKEN,
    HUB_ID, PROJECT_ID, PROJECT_NAME,
    HUB_RESPONSE, PROJECTS_RESPONSE,
)
from tests.test_auth import FakeKeyring

BASE = aps_mcp.APS_BASE
TOKEN_URL = f"{BASE}/authentication/v2/token"

pytestmark = [pytest.mark.asyncio]

F_TOP = "urn:adsk.wipprod:fs.folder:co.top"
F_SUB = "urn:adsk.wipprod:fs.folder:co.sub"
F_DEEP = "urn:adsk.wipprod:fs.folder:co.deep"
ITEM1 = "urn:adsk.wipprod:dm.lineage:item1"
ITEM2 = "urn:adsk.wipprod:dm.lineage:item2"
ITEM3 = "urn:adsk.wipprod:dm.lineage:item3"

TOP_FOLDERS = {
    "data": [{"id": F_TOP, "type": "folders",
              "attributes": {"name": "Project Files", "displayName": "Project Files"}}]
}
SEARCH_URL = f"{BASE}/data/v1/projects/{PROJECT_ID}/folders/{F_TOP}/search"


def _version(item_id, name):
    return {"type": "versions", "id": f"{item_id}?version=1",
            "attributes": {"name": name, "lastModifiedTime": "2026-01-01"},
            "relationships": {"item": {"data": {"type": "items", "id": item_id}}}}


def _item(item_id, name, parent, modified):
    return {"type": "items", "id": item_id,
            "attributes": {"displayName": name, "lastModifiedTime": modified,
                           "lastModifiedUserName": "Alice"},
            "relationships": {"parent": {"data": {"type": "folders", "id": parent}}}}


def _folder(fid, name, parent):
    return {"data": {"type": "folders", "id": fid, "attributes": {"name": name},
                     "relationships": {"parent": {"data": {"type": "folders", "id": parent}}}}}


def _parse(result):
    assert result and result[0].type == "text"
    return json.loads(result[0].text)


async def _call(args):
    with patch("aps_mcp.get_access_token", return_value=FAKE_TOKEN):
        return await aps_mcp.call_tool("find_files", {"project_name": PROJECT_NAME, **args})


def _mock_project():
    respx.get(f"{BASE}/project/v1/hubs").mock(
        return_value=httpx.Response(200, json=HUB_RESPONSE))
    respx.get(f"{BASE}/project/v1/hubs/{HUB_ID}/projects").mock(
        return_value=httpx.Response(200, json=PROJECTS_RESPONSE))
    respx.get(f"{BASE}/project/v1/hubs/{HUB_ID}/projects/{PROJECT_ID}/topFolders").mock(
        return_value=httpx.Response(200, json=TOP_FOLDERS))


# ---------------------------------------------------------------------------
# Search path
# ---------------------------------------------------------------------------

@respx.mock
async def test_search_returns_hits_with_paths_and_no_walk():
    _mock_project()
    search = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, json={
        "data": [_version(ITEM1, "Floor plan.pdf"), _version(ITEM2, "FLOOR-02.dwg"),
                 _version(ITEM3, "Roof.pdf")],  # Roof can't match: dropped client-side
        "included": [_item(ITEM1, "Floor plan.pdf", F_DEEP, "2026-02-01"),
                     _item(ITEM2, "FLOOR-02.dwg", F_TOP, "2026-03-01"),
                     _item(ITEM3, "Roof.pdf", F_TOP, "2026-04-01")],
    }))
    respx.get(f"{BASE}/data/v1/projects/{PROJECT_ID}/folders/{F_DEEP}").mock(
        return_value=httpx.Response(200, json=_folder(F_DEEP, "Deep", F_SUB)))
    respx.get(f"{BASE}/data/v1/projects/{PROJECT_ID}/folders/{F_SUB}").mock(
        return_value=httpx.Response(200, json=_folder(F_SUB, "Sub", F_TOP)))
    contents = respx.get(url__regex=r".*/contents.*")

    data = _parse(await _call({"query": "floor"}))

    assert data["method"] == "search"
    assert "fallback_reason" not in data
    assert [f["path"] for f in data["files"]] == [
        "Project Files/FLOOR-02.dwg",               # newest first
        "Project Files/Sub/Deep/Floor plan.pdf",
    ]
    assert data["files"][0]["id"] == ITEM2
    assert not contents.called
    # Case-sensitive filter: the common casings are OR-ed in one filter value.
    params = urllib.parse.parse_qs(urllib.parse.urlparse(str(search.calls[0].request.url)).query)
    assert params["filter[attributes.name]-contains"] == ["floor,FLOOR,Floor"]


@respx.mock
async def test_search_follows_next_pages_and_skips_paths_when_asked():
    _mock_project()
    page2 = f"{SEARCH_URL}?page%5Bnumber%5D=1"
    respx.get(SEARCH_URL, params={"page[number]": "1"}).mock(return_value=httpx.Response(200, json={
        "data": [_version(ITEM2, "b-floor.dwg")],
        "included": [_item(ITEM2, "b-floor.dwg", F_SUB, "2026-01-02")],
    }))
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, json={
        "data": [_version(ITEM1, "a-floor.dwg")],
        "included": [_item(ITEM1, "a-floor.dwg", F_SUB, "2026-01-01")],
        "links": {"next": {"href": page2}},
    }))
    folder_get = respx.get(f"{BASE}/data/v1/projects/{PROJECT_ID}/folders/{F_SUB}")

    data = _parse(await _call({"query": "floor", "include_paths": False}))

    assert data["method"] == "search"
    assert [f["path"] for f in data["files"]] == ["b-floor.dwg", "a-floor.dwg"]
    assert not folder_get.called


# ---------------------------------------------------------------------------
# Fallback to the walk
# ---------------------------------------------------------------------------

def _mock_walk():
    respx.get(f"{BASE}/data/v1/projects/{PROJECT_ID}/folders/{F_TOP}/contents").mock(
        return_value=httpx.Response(200, json={"data": [
            {"id": ITEM1, "type": "items",
             "attributes": {"displayName": "floor.dwg", "lastModifiedTime": "2026-01-01"}},
        ]}))


@respx.mock
async def test_too_many_results_falls_back_to_walk(monkeypatch):
    monkeypatch.setattr(aps_mcp, "_SEARCH_MAX_PAGES", 1)
    _mock_project()
    _mock_walk()
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, json={
        "data": [], "links": {"next": {"href": f"{SEARCH_URL}?page%5Bnumber%5D=1"}},
    }))

    data = _parse(await _call({"query": "floor"}))

    assert data["method"] == "walk"
    assert data["fallback_reason"] == "too_many_results"
    assert data["files"][0]["path"] == "Project Files/floor.dwg"


@respx.mock
async def test_comma_in_query_walks_without_searching():
    _mock_project()
    _mock_walk()
    search = respx.get(SEARCH_URL)

    data = _parse(await _call({"query": "floor,"}))

    assert data["method"] == "walk"
    assert data["fallback_reason"] == "query_contains_comma"
    assert not search.called


@respx.mock
async def test_method_walk_never_searches():
    _mock_project()
    _mock_walk()
    search = respx.get(SEARCH_URL)

    data = _parse(await _call({"query": "floor", "method": "walk"}))

    assert data["method"] == "walk"
    assert "fallback_reason" not in data
    assert not search.called


@respx.mock
async def test_method_search_reports_error_instead_of_walking():
    _mock_project()
    contents = respx.get(url__regex=r".*/contents.*")
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(403, json={}))

    data = _parse(await _call({"query": "floor", "method": "search"}))

    assert data["error"] == "search_unavailable"
    assert data["reason"] == "search_http_403"
    assert "auth logout" in data["hint"]
    assert not contents.called


# ---------------------------------------------------------------------------
# Token refresh: a login made before data:search keeps working
# ---------------------------------------------------------------------------

@pytest.fixture
def fake_keyring(monkeypatch):
    kr = FakeKeyring()
    monkeypatch.setattr(aps_mcp, "_keyring", lambda: kr)
    return kr


def _rt_key():
    return (aps_mcp.KEYRING_SERVICE, f"refresh_token:{aps_mcp.APS_CLIENT_ID}")


@respx.mock
async def test_refresh_drops_search_scope_when_refused(fake_keyring):
    fake_keyring.store[_rt_key()] = "old_login_rt"
    scopes_sent = []

    def _token(request):
        scope = urllib.parse.parse_qs(request.content.decode())["scope"][0]
        scopes_sent.append(scope)
        if "data:search" in scope.split():
            return httpx.Response(400, json={"error": "invalid_scope"})
        return httpx.Response(200, json={"access_token": "at", "refresh_token": "rt2",
                                         "expires_in": 3600})

    respx.post(TOKEN_URL).mock(side_effect=_token)

    assert await aps_mcp.get_access_token() == "at"
    assert scopes_sent == [aps_mcp.SCOPES, "data:read data:write data:create account:read account:write"]
    assert fake_keyring.store[_rt_key()] == "rt2"


@respx.mock
async def test_refresh_with_search_scope_needs_one_call(fake_keyring):
    fake_keyring.store[_rt_key()] = "new_login_rt"
    route = respx.post(TOKEN_URL).mock(return_value=httpx.Response(
        200, json={"access_token": "at", "refresh_token": "rt2", "expires_in": 3600}))

    assert await aps_mcp.get_access_token() == "at"
    assert route.call_count == 1
