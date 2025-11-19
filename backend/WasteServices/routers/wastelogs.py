from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel
from typing import List, Dict, Any, Optional, Literal
from datetime import date, datetime
import httpx
from database import get_db_connection
import logging, decimal

# configure logging
logger = logging.getLogger(__name__)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="http://localhost:4000/auth/token")
router = APIRouter()

BLOCKCHAIN_URL = "http://localhost:8006/blockchain/waste"

# helper to get user ID from token
async def get_user_id_from_token(token: str) -> int:
    USER_SERVICE_ME_URL = "http://localhost:4000/auth/users/me"
    async with httpx.AsyncClient() as client:
        response = await client.get(USER_SERVICE_ME_URL, headers={"Authorization": f"Bearer {token}"})
        response.raise_for_status()
        user_data = response.json()
        return user_data.get("userId")

# convert decimal to float
def convert_decimal_to_float(obj):
    if isinstance(obj, dict):
        return {k: convert_decimal_to_float(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [convert_decimal_to_float(v) for v in obj]
    if isinstance(obj, decimal.Decimal):
        return float(obj)
    return obj

# notification trigger
async def trigger_low_stock_notification(token):
    STOCKSERVICES_URL = "http://127.0.0.1:8002/notifications/check-low-stock-after-waste"
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient() as client:
        try:
            await client.post(STOCKSERVICES_URL, headers=headers)
        except Exception as e:
            logger.error(f"Failed to trigger low stock notification: {e}")

# auth validation
async def validate_token_and_roles(token: str, allowed_roles: List[str]):
    USER_SERVICE_ME_URL = "http://localhost:4000/auth/users/me"
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(USER_SERVICE_ME_URL, headers={"Authorization": f"Bearer {token}"})
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            error_detail = f"Waste Auth service error: {e.response.status_code}"
            try: error_detail += f" - {e.response.json().get('detail', e.response.text)}"
            except: error_detail += f" - {e.response.text}"
            logger.error(error_detail)
            raise HTTPException(status_code=e.response.status_code, detail=error_detail)
        except httpx.RequestError as e:
            logger.error(f"Waste Auth service unavailable: {e}")
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"Waste Auth service unavailable: {e}")

    user_data = response.json()
    user_role = user_data.get("userRole")
    if user_role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access denied. Required role not met. User has role: '{user_role}'"
        )

# models
class WasteCreate(BaseModel):
    item_type: Literal["ingredient", "material", "merchandise"]
    item_id: int
    amount: float
    unit: Optional[str] = None
    waste_reason: str
    logged_by: str
    notes: Optional[str] = None

class WasteOut(BaseModel):
    WasteID: int
    ItemType: str
    ItemID: int
    BatchID: Optional[int]
    BatchDate: Optional[date]
    Amount: float
    Unit: str
    WasteReason: str
    WasteDate: datetime
    LoggedBy: str
    Notes: Optional[str]

# log waste
@router.post("/", response_model=List[WasteOut])
async def log_waste(waste: WasteCreate, token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff"])
    conn = await get_db_connection()
    results: List[WasteOut] = []
    waste_results_for_chain: List[Dict[str, Any]] = []
    try:
        async with conn.cursor() as cursor:
            table_map = {
                "ingredient": ("Ingredients", "IngredientID", "Amount", "IngredientBatches", "BatchID"),
                "material": ("Materials", "MaterialID", "MaterialQuantity", "MaterialBatches", "BatchID"),
                "merchandise": ("Merchandise", "MerchandiseID", "MerchandiseQuantity", "MerchandiseBatches", "BatchID")
            }

            if waste.item_type not in table_map:
                raise HTTPException(status_code=400, detail="Invalid item_type.")

            main_table, id_col, qty_col, batch_table, batch_id_col = table_map[waste.item_type]

            unit = waste.unit
            if waste.item_type == "merchandise":
                if not unit or unit.strip() == "":
                    unit = "pcs"

            # get old values
            await cursor.execute(f"SELECT {qty_col}, Status FROM {main_table} WHERE {id_col} = ?", (waste.item_id,))
            old_main_row = await cursor.fetchone()
            old_qty = old_main_row[0] if old_main_row else None
            old_status = old_main_row[1] if old_main_row else None
            old_values_main = { "quantity": old_qty, "status": old_status }

            # deduct from main stock only
            await cursor.execute(
                f"UPDATE {main_table} SET {qty_col} = {qty_col} - ? WHERE {id_col} = ?",
                (waste.amount, waste.item_id)
            )

            # get new quantity
            await cursor.execute(
                f"SELECT {qty_col} FROM {main_table} WHERE {id_col} = ?",
                (waste.item_id,)
            )
            row = await cursor.fetchone()
            new_qty = row[0] if row else None

            # determine threshold and status
            threshold = 1
            if waste.item_type == "ingredient":
                threshold = 50 if unit == "g" else 0.5 if unit == "kg" else 100 if unit == "ml" else 0.5 if unit == "l" else 1
            elif waste.item_type == "material":
                threshold = 10 if unit == "pcs" else 5 if unit in ["box", "pack"] else 1
            elif waste.item_type == "merchandise":
                threshold = 10

            new_status = "Low Stock" if new_qty is not None and new_qty <= threshold else "Available"
            if new_qty is not None and new_qty <= 0:
                new_status = "Not Available"

            # update Status and LastStatusChange
            await cursor.execute(
                f"UPDATE {main_table} SET Status = ?, LastStatusChange = GETDATE() WHERE {id_col} = ?",
                (new_status, waste.item_id)
            )

            # fifo logic for batching, but do not update batch table quantity
            remaining = waste.amount
            await cursor.execute(
                f"""
                SELECT {batch_id_col}, Quantity 
                FROM {batch_table} 
                WHERE {id_col} = ? AND Quantity > 0 
                ORDER BY RestockDate ASC
                """,
                (waste.item_id,)
            )
            batches = await cursor.fetchall()
            for batch in batches:
                if remaining <= 0:
                    break
                batch_id = getattr(batch, batch_id_col)
                batch_qty = float(batch.Quantity)
                to_deduct = min(remaining, batch_qty)
                await cursor.execute("""
                    INSERT INTO WasteManagement (
                        ItemType, ItemID, BatchID, Amount, Unit, WasteReason, WasteDate, LoggedBy, Notes
                    )
                    OUTPUT INSERTED.*
                    VALUES (?, ?, ?, ?, ?, ?, GETDATE(), ?, ?)
                """, (waste.item_type, waste.item_id, batch_id, to_deduct, unit, waste.waste_reason, waste.logged_by, waste.notes))

                log = await cursor.fetchone()
                batch_date = None
                if log.BatchID:
                    if waste.item_type == "ingredient":
                        await cursor.execute("SELECT BatchDate FROM IngredientBatches WHERE BatchID = ?", log.BatchID)
                        r = await cursor.fetchone()
                        batch_date = r.BatchDate if r else None
                    elif waste.item_type == "material":
                        await cursor.execute("SELECT BatchDate FROM MaterialBatches WHERE BatchID = ?", log.BatchID)
                        r = await cursor.fetchone()
                        batch_date = r.BatchDate if r else None
                    elif waste.item_type == "merchandise":
                        await cursor.execute("SELECT BatchDate FROM MerchandiseBatches WHERE BatchID = ?", log.BatchID)
                        r = await cursor.fetchone()
                        batch_date = r.BatchDate if r else None

                waste_result = WasteOut(
                    WasteID=log.WasteID,
                    ItemType=log.ItemType,
                    ItemID=log.ItemID,
                    BatchID=log.BatchID,
                    BatchDate=batch_date,
                    Amount=log.Amount,
                    Unit=log.Unit,
                    WasteReason=log.WasteReason,
                    WasteDate=log.WasteDate,
                    LoggedBy=log.LoggedBy,
                    Notes=log.Notes,
                )
                results.append(waste_result)
                # store a clear dict entry for blockchain logging (old_values from main table, new_values reflect updated main row)
                waste_results_for_chain.append({
                    "waste": waste_result,
                    "old_values": old_values_main,
                    "new_values": { "quantity": new_qty, "status": new_status },
                    "deduction_details": { "amount": float(waste_result.Amount), "unit": waste_result.Unit, "source": "Waste", "reason": waste_result.WasteReason }
                })

                remaining -= to_deduct

            if remaining > 0:
                await cursor.execute("""
                    INSERT INTO WasteManagement (
                        ItemType, ItemID, BatchID, Amount, Unit, WasteReason, WasteDate, LoggedBy, Notes
                    )
                    OUTPUT INSERTED.*
                    VALUES (?, ?, NULL, ?, ?, ?, GETDATE(), ?, ?)
                """, (waste.item_type, waste.item_id, remaining, unit, waste.waste_reason, waste.logged_by, waste.notes))

                log = await cursor.fetchone()

                batch_date = None
                if waste.item_type == "ingredient":
                    await cursor.execute("SELECT BestBeforeDate FROM Ingredients WHERE IngredientID = ?", log.ItemID)
                    r = await cursor.fetchone()
                    batch_date = r.BestBeforeDate if r else None
                elif waste.item_type == "material":
                    await cursor.execute("SELECT DateAdded FROM Materials WHERE MaterialID = ?", log.ItemID)
                    r = await cursor.fetchone()
                    batch_date = r.DateAdded if r else None
                elif waste.item_type == "merchandise":
                    await cursor.execute("SELECT MerchandiseDateAdded FROM Merchandise WHERE MerchandiseID = ?", log.ItemID)
                    r = await cursor.fetchone()
                    batch_date = r.MerchandiseDateAdded if r else None

                waste_result = WasteOut(
                    WasteID=log.WasteID,
                    ItemType=log.ItemType,
                    ItemID=log.ItemID,
                    BatchID=None,
                    BatchDate=batch_date,
                    Amount=log.Amount,
                    Unit=log.Unit,
                    WasteReason=log.WasteReason,
                    WasteDate=log.WasteDate,
                    LoggedBy=log.LoggedBy,
                    Notes=log.Notes,
                )
                results.append(waste_result)
                waste_results_for_chain.append({
                    "waste": waste_result,
                    "old_values": old_values_main,
                    "new_values": { "quantity": new_qty, "status": new_status },
                    "deduction_details": { "amount": float(waste_result.Amount), "unit": waste_result.Unit, "source": "Waste", "reason": waste_result.WasteReason }
                })
            # send notifs
            await conn.commit()
            await trigger_low_stock_notification(token)
    finally:
        await conn.close()

    # log to blockchain
    tx_hashes_for_results: List[Optional[str]] = []
    try:
        blockchain_user_id = await get_user_id_from_token(token)
        async with httpx.AsyncClient(timeout=10.0) as client:
            for entry in waste_results_for_chain:
                waste_result: WasteOut = entry["waste"]
                tx_hash_for_entry = None
                try:
                    block_payload = {
                        "action": "WASTE",
                        "user_id": blockchain_user_id,
                        "WasteID": waste_result.WasteID,
                        "ItemType": waste_result.ItemType,
                        "ItemID": waste_result.ItemID,
                        "BatchID": waste_result.BatchID,
                        "Amount": float(waste_result.Amount),
                        "Unit": waste_result.Unit,
                        "WasteReason": waste_result.WasteReason,
                        "WasteDate": str(waste_result.WasteDate),
                        "LoggedBy": waste_result.LoggedBy,
                        "Notes": waste_result.Notes,
                        "Status": entry["new_values"].get("status"),
                        "deduction_details": entry.get("deduction_details"),
                        "old_values": entry.get("old_values"),
                        "new_values": entry.get("new_values")
                    }
                    # convert decimal to float
                    block_payload = convert_decimal_to_float(block_payload)
                    resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                    if resp.status_code in (200, 201):
                        try:
                            resp_json = resp.json()
                            tx_hash_for_entry = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx")
                        except Exception:
                            tx_hash_for_entry = None
                except Exception as e:
                    logger.error(f"Blockchain waste log failed for WasteID {waste_result.WasteID}: {e}")
                tx_hashes_for_results.append(tx_hash_for_entry)
    except Exception as e:
        logger.error(f"Failed to send blockchain waste logs: {e}")

    if any(tx_hashes_for_results):
        tx_map = {}
        for i, entry in enumerate(waste_results_for_chain):
            waste_obj: WasteOut = entry["waste"]
            tx_map[waste_obj.WasteID] = tx_hashes_for_results[i]
        return {"wastes": results, "tx_map": tx_map}

    return results

# get all waste logs
@router.get("/", response_model=List[WasteOut])
async def get_all_wastes(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff"])
    conn = await get_db_connection()
    try:
        async with conn.cursor() as cursor:
            await cursor.execute("""
                SELECT
                    wm.*,
                    ib.BatchDate AS IngredientBatchDate,
                    i.BestBeforeDate AS IngredientMainDate,
                    mb.BatchDate AS MaterialBatchDate,
                    m.DateAdded AS MaterialMainDate,
                    mmb.BatchDate AS MerchandiseBatchDate,
                    mm.MerchandiseDateAdded AS MerchandiseMainDate
                FROM WasteManagement wm
                LEFT JOIN IngredientBatches ib ON wm.BatchID = ib.BatchID AND wm.ItemType = 'ingredient'
                LEFT JOIN Ingredients i ON wm.ItemID = i.IngredientID AND wm.ItemType = 'ingredient'
                LEFT JOIN MaterialBatches mb ON wm.BatchID = mb.BatchID AND wm.ItemType = 'material'
                LEFT JOIN Materials m ON wm.ItemID = m.MaterialID AND wm.ItemType = 'material'
                LEFT JOIN MerchandiseBatches mmb ON wm.BatchID = mmb.BatchID AND wm.ItemType = 'merchandise'
                LEFT JOIN Merchandise mm ON wm.ItemID = mm.MerchandiseID AND wm.ItemType = 'merchandise'
                ORDER BY wm.WasteDate DESC
            """)
            logs = await cursor.fetchall()
            result = []
            for log in logs:
                batch_date = None
                if log.ItemType == "ingredient":
                    batch_date = log.IngredientBatchDate or log.IngredientMainDate
                elif log.ItemType == "material":
                    batch_date = log.MaterialBatchDate or log.MaterialMainDate
                elif log.ItemType == "merchandise":
                    batch_date = log.MerchandiseBatchDate or log.MerchandiseMainDate

                result.append({
                    "WasteID": log.WasteID,
                    "ItemType": log.ItemType,
                    "ItemID": log.ItemID,
                    "BatchID": log.BatchID,
                    "BatchDate": batch_date,
                    "Amount": log.Amount,
                    "Unit": log.Unit,
                    "WasteReason": log.WasteReason,
                    "WasteDate": log.WasteDate,
                    "LoggedBy": log.LoggedBy,
                    "Notes": log.Notes,
                })
            return result
    finally:
        await conn.close()