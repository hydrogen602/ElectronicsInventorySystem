# pyright: reportUnusedFunction=false

"""
MCP (Model Context Protocol) server exposing the inventory and BOMs as tools.

It is served by the main FastAPI app at `/mcp` over the streamable HTTP transport,
sharing the same services (database, DigiKey API) as the REST API.

Slot IDs are presented as hex strings (e.g. "1A"), matching the web UI.
"""

from collections.abc import Coroutine

from bson import ObjectId
from fastapi import HTTPException
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel

from electronic_inv_sys.contracts.models import (
    ExistingBom,
    ExistingInventoryItem,
    InventoryItemImport,
    ProductOrderInfo,
)
from electronic_inv_sys.infrastructure.env_config import EnvConfig
from electronic_inv_sys.logic.bom_matching import match_bom_entry_to_inventory
from electronic_inv_sys.logic.importer import new_item_importer, update_product_details
from electronic_inv_sys.logic.importer.merge import (
    ManufacturerInfoMismatchError,
    MergeResult,
)
from electronic_inv_sys.services import Services, ServicesProviderSingleton
from electronic_inv_sys.web_api.common_commands import import_by_barcode

INSTRUCTIONS = """\
Electronic component inventory. Each inventory item is a part (usually bought from DigiKey) \
with an available quantity and zero or more storage slots. Slot IDs are hex strings like "1A". \
Item and BOM IDs are 24-character hex ObjectIds. \
Use search_inventory to find parts, then get_item for full details. \
BOMs (bills of materials) list the parts a PCB project needs; check_bom_availability reports \
which rows are covered by inventory.\
"""


# ---------- output models (compact, LLM-friendly views of the domain models) ----------


class ItemSummary(BaseModel):
    id: str
    description: str
    available_quantity: int
    slots: list[str]
    manufacturer_name: str | None
    manufacturer_part_number: str | None
    digikey_part_number: str | None
    comments: str


class ItemDetails(ItemSummary):
    detailed_description: str | None
    product_url: str | None
    datasheet_url: str | None
    product_warnings: list[str] | None
    order_count: int


class ItemImportResult(ItemDetails):
    import_result: str
    """'new' (item created), 'merged' (quantity added to an existing item)
    or 'duplicate_order' (this order was already recorded; quantity unchanged)."""


class BomSummary(BaseModel):
    id: str
    name: str | None
    project_name: str | None
    row_count: int


class BomRow(BaseModel):
    row_index: int
    qty: int
    value: str | None
    device: str
    parts: list[str]
    description: str | None
    manufacturer: str | None
    manufacturer_part_number: str | None
    comments: str
    do_not_place: bool
    mapped_item_ids: list[str]


class BomDetails(BomSummary):
    author_names: str | None
    project_comments: str
    rows: list[BomRow]


class BomRowAvailability(BaseModel):
    row_index: int
    device: str
    value: str | None
    parts: list[str]
    required_qty: int
    do_not_place: bool
    mapped_items: list[ItemSummary]
    available_qty: int
    status: str
    """'ok', 'short' (mapped but not enough), 'unmapped' or 'skipped' (do-not-place)."""


class BomAvailability(BaseModel):
    bom_id: str
    boards: int
    ok: int
    short: int
    unmapped: int
    skipped: int
    rows: list[BomRowAvailability]


# ---------- helpers ----------


def _services() -> Services:
    return ServicesProviderSingleton.services()


def _slot_to_hex(slot_id: int) -> str:
    return f"{slot_id:02X}"


def _parse_slot(slot_hex: str) -> int:
    try:
        return int(slot_hex.strip(), 16)
    except ValueError:
        raise ValueError(f"Invalid slot ID {slot_hex!r}: expected a hex number like '1A'")


def _parse_id(id_: str) -> ObjectId:
    if not ObjectId.is_valid(id_):
        raise ValueError(f"Invalid ID {id_!r}: expected a 24-character hex ObjectId")
    return ObjectId(id_)


def _get_item(item_id: str) -> ExistingInventoryItem:
    try:
        return _services().inventory[_parse_id(item_id)]
    except KeyError:
        raise ValueError(f"No inventory item with ID {item_id}")


def _get_bom(bom_id: str) -> ExistingBom:
    try:
        return _services().bom[_parse_id(bom_id)]
    except KeyError:
        raise ValueError(f"No BOM with ID {bom_id}")


def _summary(item: ExistingInventoryItem) -> ItemSummary:
    return ItemSummary(
        id=str(item.id),
        description=item.item_description,
        available_quantity=item.available_quantity,
        slots=[_slot_to_hex(s) for s in sorted(item.slot_ids)],
        manufacturer_name=item.manufacturer_name,
        manufacturer_part_number=item.manufacturer_part_number,
        digikey_part_number=item.digikey_part_number,
        comments=item.comments,
    )


def _details(item: ExistingInventoryItem) -> ItemDetails:
    pd = item.product_details
    return ItemDetails(
        **_summary(item).model_dump(),
        detailed_description=pd.detailed_description if pd else None,
        product_url=pd.product_url if pd else None,
        datasheet_url=pd.datasheet_url if pd else None,
        product_warnings=pd.product_warnings if pd else None,
        order_count=len(item.digikey_orders),
    )


def _bom_summary(bom: ExistingBom) -> BomSummary:
    return BomSummary(
        id=str(bom.id),
        name=bom.name,
        project_name=bom.project.name,
        row_count=len(bom.rows),
    )


def _row_mpn(bom: ExistingBom, row_index: int) -> str | None:
    ext = bom.rows[row_index].fusion360_ext
    if ext is None:
        return None
    return ext.manufacturer_part_number or ext.mpn


async def _unwrap_http_errors[T](coro: Coroutine[object, object, T]) -> T:
    # the shared command layer raises HTTPException; turn it into a plain error for MCP
    try:
        return await coro
    except HTTPException as e:
        raise ValueError(str(e.detail))


# ---------- server ----------


def _transport_security(config: EnvConfig) -> TransportSecuritySettings:
    """
    DNS rebinding protection is enabled only if MCP_ALLOWED_HOSTS is set
    (space separated Host header values, e.g. "localhost:* inv.example.com").
    Otherwise /mcp is as open as the rest of the API.
    """
    hosts = (config.get("MCP_ALLOWED_HOSTS") or "").split()
    if not hosts:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    origins = (config.get("ALLOWED_FRONTEND_URLS") or "").split()
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


def create_mcp_server(config: EnvConfig) -> FastMCP:
    mcp = FastMCP(
        name="electronic-inventory",
        instructions=INSTRUCTIONS,
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=_transport_security(config),
    )

    # ----- inventory: read -----

    @mcp.tool()
    def search_inventory(query: str, max_results: int = 20) -> list[ItemSummary]:
        """Full-text search over inventory items (description, part numbers, manufacturer, comments)."""
        items = _services().inventory.text_search(query, max_results=max_results)
        return [_summary(i) for i in items[:max_results]]

    @mcp.tool()
    def list_inventory(
        offset: int = 0, limit: int = 100, in_stock_only: bool = False
    ) -> list[ItemSummary]:
        """List inventory items, paginated. Prefer search_inventory when looking for something specific."""
        items = list(_services().inventory.values())
        if in_stock_only:
            items = [i for i in items if i.available_quantity > 0]
        return [_summary(i) for i in items[offset : offset + limit]]

    @mcp.tool()
    def get_item(item_id: str) -> ItemDetails:
        """Get full details of an inventory item, including datasheet link and warnings."""
        return _details(_get_item(item_id))

    @mcp.tool()
    def get_slot_contents(slot: str) -> list[ItemSummary]:
        """List the items stored in a slot. `slot` is a hex slot ID like '1A'."""
        try:
            items = _services().inventory.get_slot(_parse_slot(slot))
        except KeyError:
            return []
        return [_summary(i) for i in items]

    # ----- inventory: write -----

    @mcp.tool()
    def set_item_quantity(item_id: str, quantity: int) -> ItemSummary:
        """Set the available quantity of an item (absolute value, not a delta)."""
        if quantity < 0:
            raise ValueError("quantity must be >= 0")
        item = _get_item(item_id)
        _services().inventory.set_quantity(item.id, quantity)
        return _summary(_get_item(item_id))

    @mcp.tool()
    def adjust_item_quantity(item_id: str, delta: int) -> ItemSummary:
        """Add (positive delta) or consume (negative delta) stock of an item."""
        item = _get_item(item_id)
        new_qty = item.available_quantity + delta
        if new_qty < 0:
            raise ValueError(
                f"Only {item.available_quantity} available; cannot remove {-delta}"
            )
        _services().inventory.set_quantity(item.id, new_qty)
        return _summary(_get_item(item_id))

    @mcp.tool()
    def set_item_comments(item_id: str, comments: str) -> ItemSummary:
        """Replace the free-text comments of an item."""
        item = _get_item(item_id)
        _services().inventory.set_comments(item.id, comments)
        return _summary(_get_item(item_id))

    @mcp.tool()
    def add_item_to_slot(item_id: str, slot: str) -> ItemSummary:
        """Record that an item is (also) stored in a slot. `slot` is hex like '1A'."""
        item = _get_item(item_id)
        _services().inventory.add_to_slot(item.id, _parse_slot(slot))
        return _summary(_get_item(item_id))

    @mcp.tool()
    def remove_item_from_slot(item_id: str, slot: str) -> ItemSummary:
        """Record that an item is no longer stored in a slot. `slot` is hex like '1A'."""
        item = _get_item(item_id)
        slot_id = _parse_slot(slot)
        if slot_id not in item.slot_ids:
            raise ValueError(f"Item {item_id} is not in slot {_slot_to_hex(slot_id)}")
        _services().inventory.remove_from_slot(item.id, slot_id)
        return _summary(_get_item(item_id))

    @mcp.tool()
    async def import_item_by_barcode(
        barcode: str, slots: list[str] | None = None
    ) -> ItemDetails:
        """
        Import a part from a DigiKey product label barcode (1D digits or 2D data matrix contents)
        using the DigiKey API. If the part already exists, its quantity/orders are merged.
        Optionally assign it to slots (hex IDs).
        """
        slot_ids = [_parse_slot(s) for s in slots or []]
        s = _services()
        item = await _unwrap_http_errors(import_by_barcode(barcode.strip(), s))
        for slot_id in slot_ids:
            s.inventory.add_to_slot(item.id, slot_id)
        return _details(s.inventory[item.id])

    @mcp.tool()
    async def import_item_by_part_number(
        digikey_part_number: str,
        quantity: int,
        sales_order_id: int | None = None,
        invoice_id: int | None = None,
        country_of_origin: str | None = None,
        description: str | None = None,
        manufacturer_part_number: str | None = None,
        manufacturer_name: str | None = None,
        slots: list[str] | None = None,
    ) -> ItemImportResult:
        """
        Import a part by DigiKey part number (e.g. a row from a DigiKey order CSV export),
        without a barcode. Product details are fetched from the DigiKey API (best effort).
        If the part already exists, the quantity is added and the order recorded; re-importing
        the same order (same invoice, sales order, quantity) is detected as a duplicate and changes nothing.
        Pass invoice_id (from the DigiKey invoice) when available: the server may require it
        (strict order matching), and it lets a later barcode scan of the same bag be recognized.
        Optionally assign it to slots (hex IDs).
        """
        dk_pn = digikey_part_number.strip()
        if not dk_pn:
            raise ValueError("digikey_part_number must not be empty")
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        if sales_order_id is not None and sales_order_id <= 0:
            raise ValueError("sales_order_id must be positive")
        if invoice_id is not None and invoice_id <= 0:
            raise ValueError("invoice_id must be positive")
        slot_ids = [_parse_slot(s) for s in slots or []]
        description = (description or "").strip() or None

        item = InventoryItemImport(
            quantity=quantity,
            item_description=description or dk_pn,
            is_description_placeholder=description is None,
            digikey_order=ProductOrderInfo(
                product_description=description,
                quantity=quantity,
                sales_order_id=sales_order_id,
                invoice_id=invoice_id,
                country_of_origin=(country_of_origin or "").strip() or None,
                lot_code=None,
            ),
            digikey_barcode_2d=None,
            digikey_barcode_1d=None,
            digikey_part_number=dk_pn,
            manufacturer_part_number=(manufacturer_part_number or "").strip() or None,
            manufacturer_name=(manufacturer_name or "").strip() or None,
            product_details=None,
        )

        s = _services()
        try:
            obj_id, merge_result = await new_item_importer(
                item, s.inventory, s.digikey_api, s.config
            )
        except ManufacturerInfoMismatchError as e:
            raise ValueError(f"Manufacturer info mismatch: {e}")

        for slot_id in slot_ids:
            s.inventory.add_to_slot(obj_id, slot_id)

        result = {
            MergeResult.NewItemWithoutDigikeyNumber: "new",
            MergeResult.NewItemWithDigikeyNumber: "new",
            MergeResult.NewItemMergedIntoExistingStock: "merged",
            MergeResult.DuplicateOrder: "duplicate_order",
        }[merge_result]
        return ItemImportResult(
            **_details(s.inventory[obj_id]).model_dump(), import_result=result
        )

    @mcp.tool()
    async def refresh_item_details(item_id: str) -> ItemDetails:
        """Re-fetch product details (datasheet, description, warnings) from DigiKey for an item."""
        s = _services()
        item = _get_item(item_id)
        await update_product_details(item, s.inventory, s.digikey_api)
        return _details(s.inventory[item.id])

    # ----- BOMs -----

    @mcp.tool()
    def list_boms() -> list[BomSummary]:
        """List all saved BOMs (bills of materials)."""
        return [_bom_summary(b) for b in _services().bom.values()]

    @mcp.tool()
    def get_bom(bom_id: str) -> BomDetails:
        """Get a BOM with all of its rows and the inventory items each row is mapped to."""
        bom = _get_bom(bom_id)
        return BomDetails(
            **_bom_summary(bom).model_dump(),
            author_names=bom.project.author_names,
            project_comments=bom.project.comments,
            rows=[
                BomRow(
                    row_index=i,
                    qty=r.qty,
                    value=r.value,
                    device=r.device,
                    parts=r.parts,
                    description=r.description,
                    manufacturer=r.manufacturer,
                    manufacturer_part_number=_row_mpn(bom, i),
                    comments=r.comments,
                    do_not_place=r.do_not_place,
                    mapped_item_ids=sorted(str(x) for x in r.inventory_item_mapping_ids),
                )
                for i, r in enumerate(bom.rows)
            ],
        )

    @mcp.tool()
    def suggest_items_for_bom_row(
        bom_id: str, row_index: int, max_results: int = 10
    ) -> list[ItemSummary]:
        """Suggest inventory items that could fulfil a BOM row (exact MPN matches first, then fuzzy)."""
        bom = _get_bom(bom_id)
        if not 0 <= row_index < len(bom.rows):
            raise ValueError(f"row_index must be in [0, {len(bom.rows)})")
        matches = match_bom_entry_to_inventory(
            bom.rows[row_index], _services().inventory, max_results=max_results
        )
        return [_summary(i) for i in matches]

    @mcp.tool()
    def check_bom_availability(bom_id: str, boards: int = 1) -> BomAvailability:
        """
        For building `boards` copies of a BOM, report per row whether the mapped inventory
        items have enough stock. Rows without a mapping are reported as 'unmapped'.
        """
        if boards < 1:
            raise ValueError("boards must be >= 1")
        s = _services()
        bom = _get_bom(bom_id)
        rows: list[BomRowAvailability] = []
        for i, r in enumerate(bom.rows):
            mapped: list[ExistingInventoryItem] = []
            for item_id in r.inventory_item_mapping_ids:
                try:
                    mapped.append(s.inventory[item_id])
                except KeyError:
                    pass
            available = sum(m.available_quantity for m in mapped)
            required = r.qty * boards
            if r.do_not_place:
                status = "skipped"
            elif not mapped:
                status = "unmapped"
            elif available < required:
                status = "short"
            else:
                status = "ok"
            rows.append(
                BomRowAvailability(
                    row_index=i,
                    device=r.device,
                    value=r.value,
                    parts=r.parts,
                    required_qty=required,
                    do_not_place=r.do_not_place,
                    mapped_items=[_summary(m) for m in mapped],
                    available_qty=available,
                    status=status,
                )
            )
        return BomAvailability(
            bom_id=bom_id,
            boards=boards,
            ok=sum(r.status == "ok" for r in rows),
            short=sum(r.status == "short" for r in rows),
            unmapped=sum(r.status == "unmapped" for r in rows),
            skipped=sum(r.status == "skipped" for r in rows),
            rows=rows,
        )

    @mcp.tool()
    def map_bom_row_to_items(bom_id: str, row_index: int, item_ids: list[str]) -> BomRow:
        """Set which inventory items fulfil a BOM row (replaces the existing mapping)."""
        bom = _get_bom(bom_id)
        if not 0 <= row_index < len(bom.rows):
            raise ValueError(f"row_index must be in [0, {len(bom.rows)})")
        for item_id in item_ids:
            _get_item(item_id)  # validate existence
        new_ids = {_parse_id(x) for x in item_ids}
        rows = list(bom.rows)
        rows[row_index] = rows[row_index].model_copy(
            update={"inventory_item_mapping_ids": new_ids}
        )
        _services().bom.set_existing_item(bom.model_copy(update={"rows": rows}))
        updated = get_bom(bom_id)
        return updated.rows[row_index]

    return mcp
