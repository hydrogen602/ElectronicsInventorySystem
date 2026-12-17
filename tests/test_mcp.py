from contextlib import asynccontextmanager
from typing import Any, Generator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from electronic_inv_sys.main import app, mcp_server
from electronic_inv_sys.services import ServicesProviderSingleton
from tests.test_main import mock_services

ITEM_ID = "123456789012345678901234"
HEADERS = {"Accept": "application/json, text/event-stream"}


@asynccontextmanager
async def mock_lifespan_with_mcp(app: FastAPI):
    async with mock_services() as s, mcp_server.session_manager.run():
        ServicesProviderSingleton(s)
        yield
        ServicesProviderSingleton.delete_instance()


@pytest.fixture(scope="module")
def client() -> Generator[TestClient, None, None]:
    original = app.router.lifespan_context
    app.router.lifespan_context = mock_lifespan_with_mcp
    with TestClient(app) as c:
        yield c
    app.router.lifespan_context = original


def rpc(client: TestClient, method: str, params: dict[str, Any]) -> dict[str, Any]:
    r = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers=HEADERS,
    )
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    assert "error" not in body, body
    return body["result"]


def call_tool(client: TestClient, name: str, **args: Any) -> dict[str, Any]:
    return rpc(client, "tools/call", {"name": name, "arguments": args})


def test_initialize(client: TestClient):
    result = rpc(
        client,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    )
    assert result["serverInfo"]["name"] == "electronic-inventory"


def test_list_tools(client: TestClient):
    names = {t["name"] for t in rpc(client, "tools/list", {})["tools"]}
    assert {"search_inventory", "get_item", "check_bom_availability"} <= names


def test_get_item_and_slot(client: TestClient):
    result = call_tool(client, "get_item", item_id=ITEM_ID)
    assert not result["isError"]
    item = result["structuredContent"]
    assert item["description"] == "Test item"
    assert item["slots"] == ["01"]

    slot = call_tool(client, "get_slot_contents", slot="01")["structuredContent"]
    assert [i["id"] for i in slot["result"]] == [ITEM_ID]


def test_adjust_quantity(client: TestClient):
    before = call_tool(client, "get_item", item_id=ITEM_ID)["structuredContent"]
    after = call_tool(client, "adjust_item_quantity", item_id=ITEM_ID, delta=-2)
    assert (
        after["structuredContent"]["available_quantity"]
        == before["available_quantity"] - 2
    )

    too_many = call_tool(client, "adjust_item_quantity", item_id=ITEM_ID, delta=-1000)
    assert too_many["isError"]


def test_slots_add_remove(client: TestClient):
    r = call_tool(client, "add_item_to_slot", item_id=ITEM_ID, slot="1a")
    assert "1A" in r["structuredContent"]["slots"]
    r = call_tool(client, "remove_item_from_slot", item_id=ITEM_ID, slot="1A")
    assert "1A" not in r["structuredContent"]["slots"]


def test_unknown_item_is_tool_error(client: TestClient):
    r = call_tool(client, "get_item", item_id="ffffffffffffffffffffffff")
    assert r["isError"]
    r = call_tool(client, "get_item", item_id="not-an-id")
    assert r["isError"]


def test_bom_tools(client: TestClient):
    bom_id = client.post(
        "/api/bom",
        json={
            "info_line": None,
            "project": {"name": "Proj", "author_names": None, "comments": ""},
            "name": "b",
            "rows": [
                {
                    "qty": 2,
                    "value": "10k",
                    "device": "R0603",
                    "parts": ["R1", "R2"],
                    "description": None,
                    "manufacturer": None,
                    "comments": "",
                    "inventory_item_mapping_ids": [],
                    "fusion360_ext": None,
                }
            ],
        },
    ).json()["_id"]

    assert [b["id"] for b in call_tool(client, "list_boms")["structuredContent"]["result"]] == [bom_id]

    avail = call_tool(client, "check_bom_availability", bom_id=bom_id)["structuredContent"]
    assert avail["unmapped"] == 1

    row = call_tool(
        client, "map_bom_row_to_items", bom_id=bom_id, row_index=0, item_ids=[ITEM_ID]
    )["structuredContent"]
    assert row["mapped_item_ids"] == [ITEM_ID]

    avail = call_tool(client, "check_bom_availability", bom_id=bom_id, boards=1000)[
        "structuredContent"
    ]
    assert avail["short"] == 1


def test_import_item_by_part_number(client: TestClient):
    args = dict(
        digikey_part_number="RMCF1206FT10K0CT-ND",
        quantity=100,
        sales_order_id=78272590,
        invoice_id=93089831,
        country_of_origin="TAIWAN",
        description="RES 10K OHM 1% 1/4W 1206",
        manufacturer_part_number="RMCF1206FT10K0",
        manufacturer_name="Stackpole Electronics Inc",
        slots=["2b"],
    )
    r = call_tool(client, "import_item_by_part_number", **args)
    assert not r["isError"], r
    item = r["structuredContent"]
    assert item["import_result"] == "new"
    assert item["available_quantity"] == 100
    assert item["description"] == "RES 10K OHM 1% 1/4W 1206"
    assert item["slots"] == ["2B"]

    # same order again: recognized as duplicate, quantity unchanged
    r = call_tool(client, "import_item_by_part_number", **args)
    assert r["structuredContent"]["import_result"] == "duplicate_order"
    assert r["structuredContent"]["available_quantity"] == 100

    # a different order of the same part adds to the quantity
    r = call_tool(
        client, "import_item_by_part_number", **{**args, "sales_order_id": 1, "invoice_id": 2, "quantity": 5}
    )
    assert r["structuredContent"]["import_result"] == "merged"
    assert r["structuredContent"]["available_quantity"] == 105

    r = call_tool(
        client, "import_item_by_part_number", **{**args, "manufacturer_name": "Yageo"}
    )
    assert r["isError"]
