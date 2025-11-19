from fastapi import APIRouter, Depends, HTTPException, status, File, UploadFile, Form
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel, Field
from typing import List, Dict, Any, Optional
from datetime import date
import httpx
from database import get_db_connection
import logging
import os
import uuid
from pathlib import Path
from routers.notifications import check_and_notify_low_stock, get_current_user_id

# image storage config
ROUTER_BASE_DIR = Path(__file__).resolve().parent.parent
UPLOAD_DIRECTORY_PHYSICAL = ROUTER_BASE_DIR / "images"
UPLOAD_DIRECTORY_PHYSICAL.mkdir(parents=True, exist_ok=True)
IMAGE_DB_PATH_PREFIX = "/images"
IMAGE_URL_STATIC_PREFIX = "/images"
IS_EXTERNAL_BASE_URL = os.getenv("IS_EXTERNAL_URL", "http://localhost:8002")

def _construct_full_url_for_is_response(db_image_path: Optional[str]) -> Optional[str]:
    if db_image_path and db_image_path.startswith(IMAGE_DB_PATH_PREFIX):
        return f"{IS_EXTERNAL_BASE_URL}{db_image_path}"
    return None

# config
logger = logging.getLogger(__name__)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="http://localhost:4000/auth/token")
router = APIRouter()

BLOCKCHAIN_URL = "http://localhost:8006/blockchain/merchandise"

# helper to get user ID from token
async def get_user_id_from_token(token: str) -> int:
    USER_SERVICE_ME_URL = "http://localhost:4000/auth/users/me"
    async with httpx.AsyncClient() as client:
        response = await client.get(USER_SERVICE_ME_URL, headers={"Authorization": f"Bearer {token}"})
        response.raise_for_status()
        user_data = response.json()
        return user_data.get("userId")
    
# helper function
def row_to_dict(row: Optional[Any]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return dict(zip([column[0] for column in row.cursor_description], row))

# threshold for stock status
def get_status(quantity: int) -> str:
    if quantity == 0:
        return "Not Available"
    elif quantity < 10:
        return "Low Stock"
    else:
        return "Available"

# auth validation
async def validate_token_and_roles(token: str, allowed_roles: List[str]):
    USER_SERVICE_ME_URL = "http://localhost:4000/auth/users/me"
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(USER_SERVICE_ME_URL, headers={"Authorization": f"Bearer {token}"})
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            error_detail = f"Merchandise Auth service error: {e.response.status_code}"
            try: error_detail += f" - {e.response.json().get('detail', e.response.text)}"
            except: error_detail += f" - {e.response.text}"
            logger.error(error_detail)
            raise HTTPException(status_code=e.response.status_code, detail=error_detail)
        except httpx.RequestError as e:
            logger.error(f"Merchandise Auth service unavailable: {e}")
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"Merchandise Auth service unavailable: {e}")

    user_data = response.json()
    user_role = user_data.get("userRole")
    if user_role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access denied. Required role not met. User has role: '{user_role}'"
        )

# fifo deduction from batches
async def fifo_deduct_merchandise_batches(conn, merchandise_id, amount_to_deduct):
    async with conn.cursor() as cursor:
        # get total available in main table
        await cursor.execute("SELECT MerchandiseQuantity FROM Merchandise WHERE MerchandiseID = ?", merchandise_id)
        row = await cursor.fetchone()
        total_available = int(row.MerchandiseQuantity if row else 0)
        if amount_to_deduct > total_available:
            raise HTTPException(status_code=400, detail=f"Not enough stock for merchandise {merchandise_id}. Requested: {amount_to_deduct}, Available: {total_available}")

        # get available batches
        await cursor.execute("""
            SELECT BatchID, Quantity
            FROM MerchandiseBatches
            WHERE MerchandiseID = ? AND Quantity > 0 AND Status = 'Available'
            ORDER BY BatchDate ASC
        """, merchandise_id)
        batches = await cursor.fetchall()

        if not batches:
            # if no batches, deduct directly from main table
            await cursor.execute(
                "UPDATE Merchandise SET MerchandiseQuantity = MerchandiseQuantity - ? WHERE MerchandiseID = ?",
                amount_to_deduct,
                merchandise_id
            )
            return

        # fifo deduction
        remaining = amount_to_deduct
        for batch in batches:
            batch_id = batch.BatchID
            batch_qty = batch.Quantity
            if batch_qty >= remaining:
                new_qty = batch_qty - remaining
                await cursor.execute(
                    "UPDATE MerchandiseBatches SET Quantity = ?, Status = ? WHERE BatchID = ?",
                    new_qty,
                    "Used" if new_qty == 0 else "Available",
                    batch_id
                )
                remaining = 0
                break
            else:
                await cursor.execute(
                    "UPDATE MerchandiseBatches SET Quantity = 0, Status = 'Used' WHERE BatchID = ?",
                    batch_id
                )
                remaining -= batch_qty

        if remaining > 0:
            raise HTTPException(status_code=400, detail=f"Not enough batch stock for merchandise {merchandise_id}")

        # update accordingly
        await cursor.execute(
            "UPDATE Merchandise SET MerchandiseQuantity = MerchandiseQuantity - ? WHERE MerchandiseID = ?",
            amount_to_deduct,
            merchandise_id
        )

# models
class MerchandiseCreate(BaseModel):
    MerchandiseName: str
    MerchandiseQuantity: int
    MerchandiseDateAdded: date
    MerchandisePrice: float

class MerchandiseUpdate(BaseModel):
    MerchandiseName: str
    MerchandiseQuantity: int
    MerchandiseDateAdded: date
    MerchandisePrice: float

class MerchandiseOut(BaseModel):
    MerchandiseID: int
    MerchandiseName: str
    MerchandiseQuantity: int
    MerchandiseDateAdded: date
    Status: str
    MerchandisePrice: float
    MerchandiseImage: Optional[str]

class DeductionItem(BaseModel):
    name: str
    quantity: int

class SpillageItem(BaseModel):
    product_name: str
    category: str
    quantity: int = Field(..., gt=0)

class SpillageEditRequest(BaseModel):
    old_spillage: SpillageItem
    new_spillage: SpillageItem

# get merch
@router.get("/", response_model=List[MerchandiseOut])
async def get_all_merchandise(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "user"])
    conn = None
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            await cursor.execute("SELECT * FROM Merchandise")
            rows = await cursor.fetchall()
            return [
                {
                    "MerchandiseID": row.MerchandiseID,
                    "MerchandiseName": row.MerchandiseName,
                    "MerchandiseQuantity": row.MerchandiseQuantity,
                    "MerchandiseDateAdded": row.MerchandiseDateAdded,
                    "Status": row.Status,
                    "MerchandisePrice": float(row.MerchandisePrice or 0.0),
                    "MerchandiseImage": _construct_full_url_for_is_response(row.MerchandiseImage)
                }
                for row in rows
            ]
    finally:
        if conn: await conn.close()

# create merch
@router.post("/", response_model=MerchandiseOut)
async def add_merchandise(
    MerchandiseName: str = Form(...),
    MerchandiseQuantity: int = Form(...),
    MerchandiseDateAdded: date = Form(...),
    MerchandisePrice: float = Form(...),
    MerchandiseImageFile: Optional[UploadFile] = File(None),
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "user"])
    conn = None
    status_value = get_status(MerchandiseQuantity)
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            # duplicate check
            await cursor.execute("""
                SELECT 1 FROM Merchandise
                WHERE MerchandiseName COLLATE Latin1_General_CI_AS = ?
            """, MerchandiseName)
            if await cursor.fetchone():
                raise HTTPException(status_code=400, detail="Merchandise name already exists.")

            is_db_image_path = None
            if MerchandiseImageFile:
                if not MerchandiseImageFile.content_type.startswith("image/"):
                    raise HTTPException(status_code=400, detail="Uploaded file is not a valid image.")
                ext = Path(MerchandiseImageFile.filename).suffix.lower()
                if ext not in [".png", ".jpg", ".jpeg", ".gif", ".webp"]:
                    raise HTTPException(status_code=400, detail=f"Unsupported image extension: {ext}")
                unique_filename = f"{uuid.uuid4()}{ext}"
                physical_file_loc = UPLOAD_DIRECTORY_PHYSICAL / unique_filename
                with open(physical_file_loc, "wb") as f:
                    f.write(await MerchandiseImageFile.read())
                is_db_image_path = f"{IMAGE_DB_PATH_PREFIX}/{unique_filename}"
                await MerchandiseImageFile.close()

            await cursor.execute("""
                INSERT INTO Merchandise (MerchandiseName, MerchandiseQuantity, MerchandiseDateAdded, Status, LastStatusChange, MerchandisePrice, MerchandiseImage)
                OUTPUT INSERTED.*
                VALUES (?, ?, ?, ?, GETDATE(), ?, ?)
            """, MerchandiseName, MerchandiseQuantity, MerchandiseDateAdded, status_value, MerchandisePrice, is_db_image_path)

            row = await cursor.fetchone()
            await conn.commit()

            # log to blockchain
            try:
                user_id = await get_user_id_from_token(token)
                block_payload = {
                    "action": "CREATE",
                    "user_id": user_id,
                    "MerchandiseID": row.MerchandiseID,
                    "MerchandiseName": row.MerchandiseName,
                    "MerchandiseQuantity": int(row.MerchandiseQuantity),
                    "MerchandiseDateAdded": str(row.MerchandiseDateAdded),
                    "Status": row.Status,
                    "MerchandisePrice": float(row.MerchandisePrice or 0.0),
                    "MerchandiseImage": row.MerchandiseImage,
                    "old_values": None,
                    "new_values": {
                        "MerchandiseName": row.MerchandiseName,
                        "MerchandiseQuantity": int(row.MerchandiseQuantity),
                        "MerchandiseDateAdded": str(row.MerchandiseDateAdded),
                        "Status": row.Status,
                        "MerchandisePrice": float(row.MerchandisePrice or 0.0),
                        "MerchandiseImage": row.MerchandiseImage,
                    }
                }
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                    text = resp.text
                    entry = {"action": "CREATE", "merchandise_id": row.MerchandiseID, "status_code": resp.status_code, "response_text": text}
                    try:
                        resp_json = resp.json()
                        entry["response_json"] = resp_json
                        entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                    except Exception:
                        entry["response_json"] = None
                    blockchain_logs.append(entry)
                    if resp.status_code not in (200, 201):
                        logger.warning("Blockchain POST returned %s for MerchandiseID %s: %s", resp.status_code, row.MerchandiseID, text)
            except Exception as e:
                logger.exception("Blockchain merchandise log failed: %s", e)
                blockchain_logs.append({"action": "CREATE", "error": str(e)})

            # send notifs
            user_id = await get_current_user_id(token)
            await check_and_notify_low_stock(conn, user_id)
            out = {
                "MerchandiseID": row.MerchandiseID,
                "MerchandiseName": row.MerchandiseName,
                "MerchandiseQuantity": row.MerchandiseQuantity,
                "MerchandiseDateAdded": row.MerchandiseDateAdded,
                "Status": row.Status,
                "MerchandisePrice": float(row.MerchandisePrice or 0.0),
                "MerchandiseImage": _construct_full_url_for_is_response(row.MerchandiseImage)
            }
            return {**out, "blockchain_logs": blockchain_logs}
    finally:
        if conn: await conn.close()

# update merch
@router.put("/{merchandise_id}", response_model=MerchandiseOut)
async def update_merchandise(
    merchandise_id: int,
    MerchandiseName: str = Form(...),
    MerchandiseQuantity: int = Form(...),
    MerchandiseDateAdded: date = Form(...),
    MerchandisePrice: float = Form(...),
    MerchandiseImageFile: Optional[UploadFile] = File(None),
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "user"])
    conn = None
    status_value = get_status(MerchandiseQuantity)
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            # get old values for blockchain logging
            await cursor.execute("SELECT * FROM Merchandise WHERE MerchandiseID = ?", merchandise_id)
            old_row = await cursor.fetchone()
            if not old_row:
                raise HTTPException(status_code=404, detail="Merchandise not found.")

            old_values = {
                "MerchandiseName": old_row.MerchandiseName,
                "MerchandiseQuantity": int(old_row.MerchandiseQuantity),
                "MerchandiseDateAdded": str(old_row.MerchandiseDateAdded),
                "Status": old_row.Status,
                "MerchandisePrice": float(old_row.MerchandisePrice or 0.0),
                "MerchandiseImage": old_row.MerchandiseImage
            }

            is_db_image_path_for_update = old_row.MerchandiseImage
            if MerchandiseImageFile:
                ext = Path(MerchandiseImageFile.filename).suffix.lower()
                unique_filename = f"{uuid.uuid4()}{ext}"
                physical_file_loc = UPLOAD_DIRECTORY_PHYSICAL / unique_filename
                with open(physical_file_loc, "wb") as f:
                    f.write(await MerchandiseImageFile.read())
                is_db_image_path_for_update = f"{IMAGE_DB_PATH_PREFIX}/{unique_filename}"
                await MerchandiseImageFile.close()
                if old_row.MerchandiseImage:
                    old_file_path = UPLOAD_DIRECTORY_PHYSICAL / Path(old_row.MerchandiseImage).name
                    if old_file_path.exists(): os.remove(old_file_path)

            await cursor.execute("""
                UPDATE Merchandise
                SET MerchandiseName = ?, MerchandiseQuantity = ?, MerchandiseDateAdded = ?, Status = ?, LastStatusChange = GETDATE(), MerchandisePrice = ?, MerchandiseImage = ?
                WHERE MerchandiseID = ?
            """, MerchandiseName, MerchandiseQuantity, MerchandiseDateAdded, status_value, MerchandisePrice, is_db_image_path_for_update, merchandise_id)

            await cursor.execute("SELECT * FROM Merchandise WHERE MerchandiseID = ?", merchandise_id)
            row = await cursor.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Merchandise not found")

            await conn.commit()

            # log to blockchain
            try:
                user_id = await get_user_id_from_token(token)
                block_payload = {
                    "action": "UPDATE",
                    "user_id": user_id,
                    "MerchandiseID": row.MerchandiseID,
                    "MerchandiseName": row.MerchandiseName,
                    "MerchandiseQuantity": int(row.MerchandiseQuantity),
                    "MerchandiseDateAdded": str(row.MerchandiseDateAdded),
                    "Status": row.Status,
                    "MerchandisePrice": float(row.MerchandisePrice or 0.0),
                    "MerchandiseImage": row.MerchandiseImage,
                    "old_values": old_values,
                    "new_values": {
                        "MerchandiseName": row.MerchandiseName,
                        "MerchandiseQuantity": int(row.MerchandiseQuantity),
                        "MerchandiseDateAdded": str(row.MerchandiseDateAdded),
                        "Status": row.Status,
                        "MerchandisePrice": float(row.MerchandisePrice or 0.0),
                        "MerchandiseImage": row.MerchandiseImage,
                    }
                }
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                    text = resp.text
                    entry = {"action": "UPDATE", "merchandise_id": row.MerchandiseID, "status_code": resp.status_code, "response_text": text}
                    try:
                        resp_json = resp.json()
                        entry["response_json"] = resp_json
                        entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                    except Exception:
                        entry["response_json"] = None
                    blockchain_logs.append(entry)
                    if resp.status_code not in (200, 201):
                        logger.warning("Blockchain POST returned %s for MerchandiseID %s: %s", resp.status_code, row.MerchandiseID, text)
            except Exception as e:
                logger.exception("Blockchain merchandise log failed: %s", e)
                blockchain_logs.append({"action": "UPDATE", "error": str(e)})

            # send notifs
            user_id = await get_current_user_id(token)
            await check_and_notify_low_stock(conn, user_id)
            out = {
                "MerchandiseID": row.MerchandiseID,
                "MerchandiseName": row.MerchandiseName,
                "MerchandiseQuantity": row.MerchandiseQuantity,
                "MerchandiseDateAdded": row.MerchandiseDateAdded,
                "Status": row.Status,
                "MerchandisePrice": float(row.MerchandisePrice or 0.0),
                "MerchandiseImage": _construct_full_url_for_is_response(row.MerchandiseImage)
            }
            return {**out, "blockchain_logs": blockchain_logs}
    finally:
        if conn: await conn.close()

# delete merch
@router.delete("/{merchandise_id}", response_model=dict)
async def delete_merchandise(merchandise_id: int, token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "user"])
    conn = None
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            # get old values for blockchain logging
            await cursor.execute("SELECT * FROM Merchandise WHERE MerchandiseID = ?", merchandise_id)
            old_row = await cursor.fetchone()
            if not old_row:
                raise HTTPException(status_code=404, detail="Merchandise not found")
            old_values = {
                "MerchandiseName": old_row.MerchandiseName,
                "MerchandiseQuantity": int(old_row.MerchandiseQuantity),
                "MerchandiseDateAdded": str(old_row.MerchandiseDateAdded),
                "Status": old_row.Status,
                "MerchandisePrice": float(old_row.MerchandisePrice or 0.0),
                "MerchandiseImage": old_row.MerchandiseImage
            }

            await cursor.execute("DELETE FROM Merchandise WHERE MerchandiseID = ?", merchandise_id)
            await conn.commit()
            if old_row.MerchandiseImage:
                physical_file = UPLOAD_DIRECTORY_PHYSICAL / Path(old_row.MerchandiseImage).name
                if physical_file.exists(): os.remove(physical_file)
            
            # log to blockchain
            try:
                user_id = await get_user_id_from_token(token)
                block_payload = {
                    "action": "DELETE",
                    "user_id": user_id,
                    "MerchandiseID": merchandise_id,
                    "MerchandiseName": old_row.MerchandiseName,
                    "MerchandiseQuantity": int(old_row.MerchandiseQuantity),
                    "MerchandiseDateAdded": str(old_row.MerchandiseDateAdded),
                    "Status": old_row.Status,
                    "MerchandisePrice": float(old_row.MerchandisePrice or 0.0),
                    "MerchandiseImage": old_row.MerchandiseImage,
                    "old_values": old_values,
                    "new_values": None
                }
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(
                        BLOCKCHAIN_URL,
                        json=block_payload,
                        headers={"Authorization": f"Bearer {token}"}
                    )
                    text = resp.text
                    entry = {
                        "action": "DELETE",
                        "merchandise_id": merchandise_id,
                        "status_code": resp.status_code,
                        "response_text": text
                    }
                    try:
                        resp_json = resp.json()
                        entry["response_json"] = resp_json
                        entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                    except Exception:
                        entry["response_json"] = None
                    blockchain_logs.append(entry)
                    if resp.status_code not in (200, 201):
                        logger.warning("Blockchain POST returned %s for MerchandiseID %s: %s", resp.status_code, merchandise_id, text)
            except Exception as e:
                logger.exception("Blockchain merchandise log failed: %s", e)
                blockchain_logs.append({"action": "DELETE", "error": str(e)})
        
        # send notifs
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn, user_id)

        result = {"message": "Merchandise deleted successfully"}
        if blockchain_logs:
            result["blockchain_logs"] = blockchain_logs
        return result
    finally:
        if conn: await conn.close()

# get merchandise count
@router.get("/count")
async def get_merchandise_count(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "user"])
    conn = None
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            await cursor.execute("SELECT COUNT(*) as count FROM Merchandise")
            row = await cursor.fetchone()
            return {"count": row.count if row else 0}
    finally:
        if conn: await conn.close()

# get stock status counts
@router.get("/stock-status-counts")
async def get_stock_status_counts(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "cashier", "user"])
    conn = None
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            await cursor.execute("""
                SELECT
                    SUM(CASE WHEN Status = 'Available' THEN 1 ELSE 0 END) AS available_count,
                    SUM(CASE WHEN Status = 'Low Stock' THEN 1 ELSE 0 END) AS low_stock_count,
                    SUM(CASE WHEN Status = 'Not Available' THEN 1 ELSE 0 END) AS not_available_count
                FROM Merchandise
            """)
            row = await cursor.fetchone()
            return {
                "available": row.available_count or 0,
                "low_stock": row.low_stock_count or 0,
                "not_available": row.not_available_count or 0
            }
    finally:
        if conn: await conn.close()

# get low stock items
@router.get("/low-stock", response_model=List[dict])
async def get_low_stock_merchandise(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "cashier", "user"])
    conn = await get_db_connection()
    try:
        async with conn.cursor() as cursor:
            # fetch all merchandise
            await cursor.execute("""
                SELECT MerchandiseID, MerchandiseName, MerchandiseQuantity, Status
                FROM Merchandise
            """)
            rows = await cursor.fetchall()

            low_items = []
            for row in rows:
                merch_id, name, amount, status = row

                if status in ("Low Stock", "Not Available"):
                    # get latest restock date from MerchandiseBatches
                    await cursor.execute("""
                        SELECT TOP 1 RestockDate
                        FROM MerchandiseBatches
                        WHERE MerchandiseID = ?
                        ORDER BY RestockDate DESC
                    """, merch_id)
                    restock_row = await cursor.fetchone()
                    last_restocked = restock_row[0] if restock_row else None

                    low_items.append({
                        "id": merch_id,
                        "name": name,
                        "in_stock": amount,
                        "last_restocked": last_restocked,
                        "status": "Critical" if amount <= 0 else "Low"
                    })

        return low_items
    finally:
        await conn.close()

# get menu merchandise
@router.get("/menu", response_model=List[MerchandiseOut])
async def get_menu_merchandise(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "cashier", "user"])
    conn = None
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            await cursor.execute("SELECT * FROM Merchandise WHERE Status != 'Not Available'")
            rows = await cursor.fetchall()
            return [
                {
                    "MerchandiseID": row.MerchandiseID,
                    "MerchandiseName": row.MerchandiseName,
                    "MerchandiseQuantity": row.MerchandiseQuantity,
                    "MerchandiseDateAdded": row.MerchandiseDateAdded,
                    "Status": row.Status,
                    "MerchandisePrice": float(row.MerchandisePrice or 0.0),
                    "MerchandiseImage": _construct_full_url_for_is_response(row.MerchandiseImage)
                }
                for row in rows
            ]
    finally:
        if conn: await conn.close()

# oos menu - public
@router.get("/public/menu", response_model=List[MerchandiseOut])
async def get_public_menu_merchandise():
    conn = await get_db_connection()
    try:
        async with conn.cursor() as cursor:
            await cursor.execute("SELECT * FROM Merchandise WHERE Status != 'Not Available'")
            rows = await cursor.fetchall()
            return [
                {
                    "MerchandiseID": row.MerchandiseID,
                    "MerchandiseName": row.MerchandiseName,
                    "MerchandiseQuantity": row.MerchandiseQuantity,
                    "MerchandiseDateAdded": row.MerchandiseDateAdded,
                    "Status": row.Status,
                    "MerchandisePrice": float(row.MerchandisePrice or 0.0),
                    "MerchandiseImage": _construct_full_url_for_is_response(row.MerchandiseImage)
                }
                for row in rows
            ]
    finally:
        await conn.close()

# deduct from pos
@router.post("/deduct-from-sale", status_code=status.HTTP_200_OK)
async def deduct_merchandise_from_sale(
    request: dict,
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "cashier", "user"])
    cart_items_raw = request.get("cartItems", [])
    if not cart_items_raw:
        logger.warning("No cart items found in deduction request.")
        return {"message": "No items to process for merchandise deduction."}
    items = []
    for item_data in cart_items_raw:
        try:
            items.append(DeductionItem(
                name=item_data["name"],
                quantity=item_data["quantity"]
            ))
        except KeyError as e:
            logger.error(f"Missing required field in cart item: {e}")
            raise HTTPException(status_code=400, detail=f"Invalid cart item structure: missing {e}")
    logger.info(f"Received merchandise deduction request for items: {[item.dict() for item in items]}")
    conn = None
    old_new_logs = {}
    try:
        conn = await get_db_connection()
        conn.autocommit = False  
        async with conn.cursor() as cursor:
            for item in items:
                await cursor.execute(
                    "SELECT * FROM Merchandise WHERE MerchandiseName = ?", 
                    item.name
                )
                old_row = await cursor.fetchone()
                if not old_row:
                    logger.warning(f"Merchandise '{item.name}' sold but not found in inventory. Skipping deduction.")
                    continue
                old_values = {
                    "MerchandiseName": old_row.MerchandiseName,
                    "MerchandiseQuantity": int(old_row.MerchandiseQuantity),
                    "MerchandiseDateAdded": str(old_row.MerchandiseDateAdded),
                    "Status": old_row.Status,
                    "MerchandisePrice": float(old_row.MerchandisePrice or 0.0),
                    "MerchandiseImage": old_row.MerchandiseImage
                }
                await fifo_deduct_merchandise_batches(conn, old_row.MerchandiseID, item.quantity)
                await cursor.execute(
                    "SELECT * FROM Merchandise WHERE MerchandiseID = ?", old_row.MerchandiseID
                )
                new_row = await cursor.fetchone()
                if new_row:
                    old_new_logs[old_row.MerchandiseID] = {
                        "old": old_values,
                        "new": {
                            "MerchandiseName": new_row.MerchandiseName,
                            "MerchandiseQuantity": int(new_row.MerchandiseQuantity),
                            "MerchandiseDateAdded": str(new_row.MerchandiseDateAdded),
                            "Status": new_row.Status,
                            "MerchandisePrice": float(new_row.MerchandisePrice or 0.0),
                            "MerchandiseImage": new_row.MerchandiseImage
                        },
                        "deduction": {
                            "quantity_deducted": item.quantity,
                            "source": "Sale"
                        }
                    }
        await conn.commit()
    except Exception as e:
        if conn:
            logger.error("Database error during deduction. Rolling back transaction.")
            await conn.rollback()
        logger.error(f"Failed to process merchandise deduction in database: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Database error during merchandise deduction.")
    finally:
        if conn:
            conn.autocommit = True 
            await conn.close()

    # log to blockchain
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        blockchain_user_id = await get_user_id_from_token(token)
        async with httpx.AsyncClient(timeout=10.0) as client:
            for merch_id, val in old_new_logs.items():
                block_payload = {
                    "action": "POS DEDUCTION",
                    "user_id": blockchain_user_id,
                    "MerchandiseID": merch_id,
                    "MerchandiseName": val["new"]["MerchandiseName"],
                    "MerchandiseQuantity": val["new"]["MerchandiseQuantity"],
                    "MerchandiseDateAdded": val["new"]["MerchandiseDateAdded"],
                    "Status": val["new"]["Status"],
                    "MerchandisePrice": val["new"]["MerchandisePrice"],
                    "MerchandiseImage": val["new"]["MerchandiseImage"],
                    "deduction_details": val.get("deduction"),
                    "old_values": val.get("old"),
                    "new_values": val.get("new")
                }
                try:
                    resp = await client.post(
                        BLOCKCHAIN_URL,
                        json=block_payload,
                        headers={"Authorization": f"Bearer {token}"}
                    )
                    text = resp.text
                    entry = {
                        "action": "POS DEDUCTION",
                        "merchandise_id": merch_id,
                        "status_code": resp.status_code,
                        "response_text": text
                    }
                    try:
                        resp_json = resp.json()
                        entry["response_json"] = resp_json
                        entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                    except Exception:
                        entry["response_json"] = None
                    blockchain_logs.append(entry)
                    if resp.status_code not in (200, 201):
                        logger.warning("Blockchain POST returned %s for MerchandiseID %s: %s", resp.status_code, merch_id, text)
                except Exception as e:
                    logger.exception("Blockchain merchandise log failed for MerchandiseID %s: %s", merch_id, e)
                    blockchain_logs.append({"merchandise_id": merch_id, "error": str(e)})
    except Exception as e:
        logger.exception("Failed to prepare/send blockchain merchandise logs: %s", e)

    # handle notif
    conn_notify = None
    try:
        conn_notify = await get_db_connection()
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn_notify, user_id)
        logger.info("Post-deduction notification check completed.")
    except Exception as e:
        logger.warning(f"Post-deduction low stock notification failed: {e}", exc_info=True)
    finally:
        if conn_notify:
            await conn_notify.close()

    result = {"message": "Merchandise deduction processed successfully."}
    if blockchain_logs:
        result["blockchain_logs"] = blockchain_logs
    return result

# restock from cancelled order
@router.post("/restock-from-cancelled-order", status_code=status.HTTP_200_OK)
async def restock_merchandise_from_cancelled_order(
    request: dict,
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "cashier", "user"])
    cart_items_raw = request.get("cartItems", [])
    if not cart_items_raw:
        logger.warning("No cart items found in merchandise restock request.")
        return {"message": "No merchandise items to restock."}
    items = []
    for item_data in cart_items_raw:
        try:
            items.append(DeductionItem(
                name=item_data["name"],
                quantity=item_data["quantity"]
            ))
        except KeyError as e:
            logger.error(f"Missing required field in cart item: {e}")
            raise HTTPException(status_code=400, detail=f"Invalid cart item structure: missing {e}")
    logger.info(f"Received merchandise restock request for items: {[item.dict() for item in items]}")
    conn = None
    old_new_logs = {}
    try:
        conn = await get_db_connection()
        conn.autocommit = False  
        async with conn.cursor() as cursor:
            for item in items:
                await cursor.execute(
                    "SELECT * FROM Merchandise WHERE MerchandiseName = ?", 
                    item.name
                )
                old_row = await cursor.fetchone()
                if not old_row:
                    logger.warning(f"Merchandise '{item.name}' not found in inventory. Skipping restock.")
                    continue
                old_values = {
                    "MerchandiseName": old_row.MerchandiseName,
                    "MerchandiseQuantity": int(old_row.MerchandiseQuantity),
                    "MerchandiseDateAdded": str(old_row.MerchandiseDateAdded),
                    "Status": old_row.Status,
                    "MerchandisePrice": float(old_row.MerchandisePrice or 0.0),
                    "MerchandiseImage": old_row.MerchandiseImage
                }
                new_quantity = old_row.MerchandiseQuantity + item.quantity
                new_status = get_status(new_quantity)
                await cursor.execute(
                    """
                    UPDATE Merchandise
                    SET MerchandiseQuantity = ?, Status = ?, LastStatusChange = GETDATE()
                    WHERE MerchandiseName = ?
                    """,
                    new_quantity,
                    new_status,
                    item.name
                )
                await cursor.execute(
                    "SELECT * FROM Merchandise WHERE MerchandiseName = ?", item.name
                )
                new_row = await cursor.fetchone()
                if new_row:
                    old_new_logs[old_row.MerchandiseID] = {
                        "old": old_values,
                        "new": {
                            "MerchandiseName": new_row.MerchandiseName,
                            "MerchandiseQuantity": int(new_row.MerchandiseQuantity),
                            "MerchandiseDateAdded": str(new_row.MerchandiseDateAdded),
                            "Status": new_row.Status,
                            "MerchandisePrice": float(new_row.MerchandisePrice or 0.0),
                            "MerchandiseImage": new_row.MerchandiseImage
                        },
                        "restocked": {
                            "amount_restocked": item.quantity,
                            "source": "Cancelled Order"
                        }
                    }
        await conn.commit()
    except Exception as e:
        if conn:
            logger.error("Database error during restock. Rolling back transaction.")
            await conn.rollback()
        logger.error(f"Failed to process merchandise restock in database: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Database error during merchandise restock.")
    finally:
        if conn:
            conn.autocommit = True 
            await conn.close()
            
    # log to blockchain
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        blockchain_user_id = await get_user_id_from_token(token)
        async with httpx.AsyncClient(timeout=10.0) as client:
            for merch_id, val in old_new_logs.items():
                block_payload = {
                    "action": "ORDER CANCELLED",
                    "user_id": blockchain_user_id,
                    "MerchandiseID": merch_id,
                    "MerchandiseName": val["new"]["MerchandiseName"],
                    "MerchandiseQuantity": val["new"]["MerchandiseQuantity"],
                    "MerchandiseDateAdded": val["new"]["MerchandiseDateAdded"],
                    "Status": val["new"]["Status"],
                    "MerchandisePrice": val["new"]["MerchandisePrice"],
                    "MerchandiseImage": val["new"]["MerchandiseImage"],
                    "deduction_details": val.get("restocked"),
                    "old_values": val.get("old"),
                    "new_values": val.get("new")
                }
                try:
                    resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                    text = resp.text
                    entry = {"action": "ORDER CANCELLED", "merchandise_id": merch_id, "status_code": resp.status_code, "response_text": text}
                    try:
                        resp_json = resp.json()
                        entry["response_json"] = resp_json
                        entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                    except Exception:
                        entry["response_json"] = None
                    blockchain_logs.append(entry)
                    if resp.status_code not in (200, 201):
                        logger.warning("Blockchain POST returned %s for MerchandiseID %s: %s", resp.status_code, merch_id, text)
                except Exception as e:
                    logger.exception("Blockchain merchandise log failed for MerchandiseID %s: %s", merch_id, e)
                    blockchain_logs.append({"merchandise_id": merch_id, "error": str(e)})
    except Exception as e:
        logger.exception("Failed to prepare/send blockchain merchandise logs: %s", e)

    # handle notif
    conn_notify = None
    try:
        conn_notify = await get_db_connection()
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn_notify, user_id)
        logger.info("Post-restock notification check completed.")
    except Exception as e:
        logger.warning(f"Post-restock low stock notification failed: {e}", exc_info=True)
    finally:
        if conn_notify:
            await conn_notify.close()

    result = {"message": "Merchandise restock processed successfully."}
    if blockchain_logs:
        result["blockchain_logs"] = blockchain_logs
    return result

# restock and deduct for spillage edit
@router.post("/restock-and-deduct-spillage-edit", status_code=status.HTTP_200_OK)
async def restock_and_deduct_spillage_edit(
    spillage_edit_data: SpillageEditRequest, 
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "cashier", "manager", "staff"])
    conn = None
    old_new_logs = {}
    
    try:
        conn = await get_db_connection()
        conn.autocommit = False
        
        async with conn.cursor() as cursor:
            old_item = spillage_edit_data.old_spillage
            
            await cursor.execute(
                "SELECT * FROM Merchandise WHERE MerchandiseName = ?", 
                old_item.product_name
            )
            old_merch_row = await cursor.fetchone()
            
            if old_merch_row:
                old_values = {
                    "MerchandiseName": old_merch_row.MerchandiseName,
                    "MerchandiseQuantity": int(old_merch_row.MerchandiseQuantity),
                    "MerchandiseDateAdded": str(old_merch_row.MerchandiseDateAdded),
                    "Status": old_merch_row.Status,
                    "MerchandisePrice": float(old_merch_row.MerchandisePrice or 0.0),
                    "MerchandiseImage": old_merch_row.MerchandiseImage
                }
                
                # restock the old quantity
                new_quantity = old_merch_row.MerchandiseQuantity + old_item.quantity
                new_status = get_status(new_quantity)
                
                await cursor.execute(
                    """
                    UPDATE Merchandise
                    SET MerchandiseQuantity = ?, Status = ?, LastStatusChange = GETDATE()
                    WHERE MerchandiseID = ?
                    """,
                    new_quantity,
                    new_status,
                    old_merch_row.MerchandiseID
                )
                
                await cursor.execute(
                    "SELECT * FROM Merchandise WHERE MerchandiseID = ?", 
                    old_merch_row.MerchandiseID
                )
                new_row = await cursor.fetchone()
                
                if new_row:
                    old_new_logs[old_merch_row.MerchandiseID] = {
                        "type": "restock",
                        "old": old_values,
                        "new": {
                            "MerchandiseName": new_row.MerchandiseName,
                            "MerchandiseQuantity": int(new_row.MerchandiseQuantity),
                            "MerchandiseDateAdded": str(new_row.MerchandiseDateAdded),
                            "Status": new_row.Status,
                            "MerchandisePrice": float(new_row.MerchandisePrice or 0.0),
                            "MerchandiseImage": new_row.MerchandiseImage
                        },
                        "restocked": {
                            "amount_restocked": old_item.quantity,
                            "source": "Spillage Edit - Restock"
                        }
                    }
                
                logger.info(f"SPILLAGE EDIT - RESTOCK: Added back {old_item.quantity} to merchandise '{old_item.product_name}'")
      
            new_item = spillage_edit_data.new_spillage
            
            await cursor.execute(
                "SELECT * FROM Merchandise WHERE MerchandiseName = ?", 
                new_item.product_name
            )
            new_merch_row = await cursor.fetchone()
            
            if not new_merch_row:
                logger.warning(f"Merchandise '{new_item.product_name}' not found for deduction")
            else:
                deduct_old_values = {
                    "MerchandiseName": new_merch_row.MerchandiseName,
                    "MerchandiseQuantity": int(new_merch_row.MerchandiseQuantity),
                    "MerchandiseDateAdded": str(new_merch_row.MerchandiseDateAdded),
                    "Status": new_merch_row.Status,
                    "MerchandisePrice": float(new_merch_row.MerchandisePrice or 0.0),
                    "MerchandiseImage": new_merch_row.MerchandiseImage
                }
                
                # deduct using FIFO
                await fifo_deduct_merchandise_batches(conn, new_merch_row.MerchandiseID, new_item.quantity)
                
                await cursor.execute(
                    "SELECT * FROM Merchandise WHERE MerchandiseID = ?", 
                    new_merch_row.MerchandiseID
                )
                deduct_new_row = await cursor.fetchone()
                
                if deduct_new_row:
                    merch_id = new_merch_row.MerchandiseID
                    if merch_id not in old_new_logs:
                        old_new_logs[merch_id] = {}
                    
                    old_new_logs[merch_id]["deduct"] = {
                        "old": deduct_old_values,
                        "new": {
                            "MerchandiseName": deduct_new_row.MerchandiseName,
                            "MerchandiseQuantity": int(deduct_new_row.MerchandiseQuantity),
                            "MerchandiseDateAdded": str(deduct_new_row.MerchandiseDateAdded),
                            "Status": deduct_new_row.Status,
                            "MerchandisePrice": float(deduct_new_row.MerchandisePrice or 0.0),
                            "MerchandiseImage": deduct_new_row.MerchandiseImage
                        },
                        "deduction": {
                            "quantity_deducted": new_item.quantity,
                            "source": "Spillage Edit - Deduct"
                        }
                    }
                
                logger.info(f"SPILLAGE EDIT - DEDUCT: Deducted {new_item.quantity} from merchandise '{new_item.product_name}'")
        
        await conn.commit()
    except Exception as e:
        if conn:
            logger.error("Database error during spillage edit. Rolling back transaction.")
            await conn.rollback()
        logger.error(f"Failed to process merchandise spillage edit: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Database error during merchandise spillage edit: {str(e)}")
    finally:
        if conn:
            conn.autocommit = True
            await conn.close()
    
    # log to blockchain
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        blockchain_user_id = await get_user_id_from_token(token)
        async with httpx.AsyncClient(timeout=10.0) as client:
            for merch_id, logs in old_new_logs.items():
                # log restock if exists
                if "restock" in logs or logs.get("type") == "restock":
                    restock_log = logs if logs.get("type") == "restock" else logs["restock"]
                    block_payload = {
                        "action": "SPILLAGE EDIT - RESTOCK",
                        "user_id": blockchain_user_id,
                        "MerchandiseID": merch_id,
                        "MerchandiseName": restock_log["new"]["MerchandiseName"],
                        "MerchandiseQuantity": restock_log["new"]["MerchandiseQuantity"],
                        "MerchandiseDateAdded": restock_log["new"]["MerchandiseDateAdded"],
                        "Status": restock_log["new"]["Status"],
                        "MerchandisePrice": restock_log["new"]["MerchandisePrice"],
                        "MerchandiseImage": restock_log["new"]["MerchandiseImage"],
                        "deduction_details": restock_log.get("restocked"),
                        "old_values": restock_log.get("old"),
                        "new_values": restock_log.get("new")
                    }
                    try:
                        resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                        text = resp.text
                        entry = {"action": "SPILLAGE EDIT - RESTOCK", "merchandise_id": merch_id, "status_code": resp.status_code, "response_text": text}
                        try:
                            resp_json = resp.json()
                            entry["response_json"] = resp_json
                            entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                        except Exception:
                            entry["response_json"] = None
                        blockchain_logs.append(entry)
                    except Exception as e:
                        logger.exception("Blockchain merchandise restock log failed for MerchandiseID %s: %s", merch_id, e)
                        blockchain_logs.append({"merchandise_id": merch_id, "action": "restock", "error": str(e)})
                
                # log deduct if exists
                if "deduct" in logs:
                    deduct_log = logs["deduct"]
                    block_payload = {
                        "action": "SPILLAGE EDIT - DEDUCT",
                        "user_id": blockchain_user_id,
                        "MerchandiseID": merch_id,
                        "MerchandiseName": deduct_log["new"]["MerchandiseName"],
                        "MerchandiseQuantity": deduct_log["new"]["MerchandiseQuantity"],
                        "MerchandiseDateAdded": deduct_log["new"]["MerchandiseDateAdded"],
                        "Status": deduct_log["new"]["Status"],
                        "MerchandisePrice": deduct_log["new"]["MerchandisePrice"],
                        "MerchandiseImage": deduct_log["new"]["MerchandiseImage"],
                        "deduction_details": deduct_log.get("deduction"),
                        "old_values": deduct_log.get("old"),
                        "new_values": deduct_log.get("new")
                    }
                    try:
                        resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                        text = resp.text
                        entry = {"action": "SPILLAGE EDIT - DEDUCT", "merchandise_id": merch_id, "status_code": resp.status_code, "response_text": text}
                        try:
                            resp_json = resp.json()
                            entry["response_json"] = resp_json
                            entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                        except Exception:
                            entry["response_json"] = None
                        blockchain_logs.append(entry)
                    except Exception as e:
                        logger.exception("Blockchain merchandise deduct log failed for MerchandiseID %s: %s", merch_id, e)
                        blockchain_logs.append({"merchandise_id": merch_id, "action": "deduct", "error": str(e)})
    except Exception as e:
        logger.exception("Failed to prepare/send blockchain merchandise logs: %s", e)
    
    # send notifs
    conn_notify = None
    try:
        conn_notify = await get_db_connection()
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn_notify, user_id)
        logger.info("Post-spillage-edit notification check completed.")
    except Exception as e:
        logger.warning(f"Post-spillage-edit low stock notification failed: {e}", exc_info=True)
    finally:
        if conn_notify:
            await conn_notify.close()
    
    result = {
        "message": "Merchandise restocked from old spillage and deducted for new spillage successfully.",
        "affected_merchandise": list(old_new_logs.keys())
    }
    if blockchain_logs:
        result["blockchain_logs"] = blockchain_logs
    return result

# restock from deleted spillage
@router.post("/restock-from-deleted-spillage", status_code=status.HTTP_200_OK)
async def restock_merchandise_from_deleted_spillage(
    request: dict,
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "cashier", "manager", "staff"])
    
    spillage_item = request.get("spillage_item")
    if not spillage_item:
        raise HTTPException(status_code=400, detail="Missing spillage_item in request")
    
    conn = None
    old_new_logs = {}
    
    try:
        conn = await get_db_connection()
        conn.autocommit = False
        
        async with conn.cursor() as cursor:
            # find merchandise by name
            await cursor.execute(
                "SELECT * FROM Merchandise WHERE MerchandiseName = ?", 
                spillage_item["product_name"]
            )
            merch_row = await cursor.fetchone()
            
            if not merch_row:
                logger.warning(f"Merchandise '{spillage_item['product_name']}' not found. Skipping restock.")
                return {"message": "Merchandise not found. No restock performed."}
            
            old_values = {
                "MerchandiseName": merch_row.MerchandiseName,
                "MerchandiseQuantity": int(merch_row.MerchandiseQuantity),
                "MerchandiseDateAdded": str(merch_row.MerchandiseDateAdded),
                "Status": merch_row.Status,
                "MerchandisePrice": float(merch_row.MerchandisePrice or 0.0),
                "MerchandiseImage": merch_row.MerchandiseImage
            }
            
            # restock the quantity
            new_quantity = merch_row.MerchandiseQuantity + spillage_item["quantity"]
            new_status = get_status(new_quantity)
            
            await cursor.execute(
                """
                UPDATE Merchandise
                SET MerchandiseQuantity = ?, Status = ?, LastStatusChange = GETDATE()
                WHERE MerchandiseID = ?
                """,
                new_quantity,
                new_status,
                merch_row.MerchandiseID
            )
            
            await cursor.execute(
                "SELECT * FROM Merchandise WHERE MerchandiseID = ?", 
                merch_row.MerchandiseID
            )
            new_row = await cursor.fetchone()
            
            if new_row:
                old_new_logs[merch_row.MerchandiseID] = {
                    "old": old_values,
                    "new": {
                        "MerchandiseName": new_row.MerchandiseName,
                        "MerchandiseQuantity": int(new_row.MerchandiseQuantity),
                        "MerchandiseDateAdded": str(new_row.MerchandiseDateAdded),
                        "Status": new_row.Status,
                        "MerchandisePrice": float(new_row.MerchandisePrice or 0.0),
                        "MerchandiseImage": new_row.MerchandiseImage
                    },
                    "restocked": {
                        "amount_restocked": spillage_item["quantity"],
                        "source": "Spillage Deleted"
                    }
                }
            
            logger.info(f"SPILLAGE DELETE - RESTOCK: Added back {spillage_item['quantity']} to merchandise '{spillage_item['product_name']}'")
        
        await conn.commit()
        
    except Exception as e:
        if conn:
            logger.error("Database error during spillage delete restock. Rolling back.")
            await conn.rollback()
        logger.error(f"Failed to restock merchandise: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to restock merchandise: {str(e)}")
    finally:
        if conn:
            conn.autocommit = True
            await conn.close()
    
    # log to blockchain
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        blockchain_user_id = await get_user_id_from_token(token)
        async with httpx.AsyncClient(timeout=10.0) as client:
            for merch_id, val in old_new_logs.items():
                block_payload = {
                    "action": "SPILLAGE DELETED - RESTOCK",
                    "user_id": blockchain_user_id,
                    "MerchandiseID": merch_id,
                    "MerchandiseName": val["new"]["MerchandiseName"],
                    "MerchandiseQuantity": val["new"]["MerchandiseQuantity"],
                    "MerchandiseDateAdded": val["new"]["MerchandiseDateAdded"],
                    "Status": val["new"]["Status"],
                    "MerchandisePrice": val["new"]["MerchandisePrice"],
                    "MerchandiseImage": val["new"]["MerchandiseImage"],
                    "deduction_details": val.get("restocked"),
                    "old_values": val.get("old"),
                    "new_values": val.get("new")
                }
                try:
                    resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                    text = resp.text
                    entry = {"action": "SPILLAGE DELETED - RESTOCK", "merchandise_id": merch_id, "status_code": resp.status_code, "response_text": text}
                    try:
                        resp_json = resp.json()
                        entry["response_json"] = resp_json
                        entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                    except Exception:
                        entry["response_json"] = None
                    blockchain_logs.append(entry)
                except Exception as e:
                    logger.exception("Blockchain restock (deleted spillage) log failed for MerchandiseID %s: %s", merch_id, e)
                    blockchain_logs.append({"merchandise_id": merch_id, "error": str(e)})
    except Exception as e:
        logger.exception("Failed to prepare/send blockchain merchandise logs: %s", e)
    
    # send notifs
    conn_notify = None
    try:
        conn_notify = await get_db_connection()
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn_notify, user_id)
    except Exception as e:
        logger.warning(f"Notification failed: {e}")
    finally:
        if conn_notify:
            await conn_notify.close()
    
    result = {"message": "Merchandise restocked from deleted spillage successfully."}
    if blockchain_logs:
        result["blockchain_logs"] = blockchain_logs
    return result

# deduct from spillage
@router.post("/deduct-from-spillage", status_code=status.HTTP_200_OK)
async def deduct_merchandise_from_spillage(
    request: dict,
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "cashier", "user"])
    
    spillage_item = request.get("spillage_item")
    if not spillage_item:
        raise HTTPException(status_code=400, detail="Missing spillage_item in request")
    
    product_name = spillage_item.get("product_name")
    quantity = spillage_item.get("quantity")
    category = spillage_item.get("category")
    
    if not product_name or not quantity:
        raise HTTPException(status_code=400, detail="Missing product_name or quantity")
    
    logger.info(f"Received merchandise spillage deduction: {product_name} qty={quantity} category={category}")
    
    conn = None
    old_new_logs = {}
    
    try:
        conn = await get_db_connection()
        conn.autocommit = False
        
        async with conn.cursor() as cursor:
            # find merchandise by name
            await cursor.execute(
                "SELECT * FROM Merchandise WHERE MerchandiseName = ?", 
                product_name
            )
            merch_row = await cursor.fetchone()
            
            if not merch_row:
                logger.warning(f"Merchandise '{product_name}' not found for spillage deduction. Skipping.")
                return {"message": f"Merchandise '{product_name}' not found. No deduction performed."}
            
            old_values = {
                "MerchandiseName": merch_row.MerchandiseName,
                "MerchandiseQuantity": int(merch_row.MerchandiseQuantity),
                "MerchandiseDateAdded": str(merch_row.MerchandiseDateAdded),
                "Status": merch_row.Status,
                "MerchandisePrice": float(merch_row.MerchandisePrice or 0.0),
                "MerchandiseImage": merch_row.MerchandiseImage
            }
            
            # deduct using FIFO
            await fifo_deduct_merchandise_batches(conn, merch_row.MerchandiseID, quantity)
            
            # get updated values
            await cursor.execute(
                "SELECT * FROM Merchandise WHERE MerchandiseID = ?", 
                merch_row.MerchandiseID
            )
            new_row = await cursor.fetchone()
            
            if new_row:
                old_new_logs[merch_row.MerchandiseID] = {
                    "old": old_values,
                    "new": {
                        "MerchandiseName": new_row.MerchandiseName,
                        "MerchandiseQuantity": int(new_row.MerchandiseQuantity),
                        "MerchandiseDateAdded": str(new_row.MerchandiseDateAdded),
                        "Status": new_row.Status,
                        "MerchandisePrice": float(new_row.MerchandisePrice or 0.0),
                        "MerchandiseImage": new_row.MerchandiseImage
                    },
                    "deduction": {
                        "quantity_deducted": quantity,
                        "source": "Spillage"
                    }
                }
            
            logger.info(f"SPILLAGE - Deducted {quantity} from merchandise '{product_name}'")
        
        await conn.commit()
        
    except Exception as e:
        if conn:
            logger.error("Database error during spillage deduction. Rolling back.")
            await conn.rollback()
        logger.error(f"Failed to deduct merchandise from spillage: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to deduct merchandise: {str(e)}")
    finally:
        if conn:
            conn.autocommit = True
            await conn.close()
    
    # log to blockchain
    try:
        blockchain_user_id = await get_user_id_from_token(token)
        for merch_id, val in old_new_logs.items():
            block_payload = {
                "action": "SPILLAGE DEDUCTION",
                "user_id": blockchain_user_id,
                "MerchandiseID": merch_id,
                "MerchandiseName": val["new"]["MerchandiseName"],
                "MerchandiseQuantity": val["new"]["MerchandiseQuantity"],
                "MerchandiseDateAdded": val["new"]["MerchandiseDateAdded"],
                "Status": val["new"]["Status"],
                "MerchandisePrice": val["new"]["MerchandisePrice"],
                "MerchandiseImage": val["new"]["MerchandiseImage"],
                "deduction_details": val.get("deduction"),
                "old_values": val.get("old"),
                "new_values": val.get("new")
            }
            async with httpx.AsyncClient() as client:
                await client.post(
                    BLOCKCHAIN_URL,
                    json=block_payload,
                    headers={"Authorization": f"Bearer {token}"}
                )
    except Exception as e:
        logger.error(f"Blockchain log failed: {str(e)}")
    
    # send notifs
    conn_notify = None
    try:
        conn_notify = await get_db_connection()
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn_notify, user_id)
    except Exception as e:
        logger.warning(f"Notification failed: {e}")
    finally:
        if conn_notify:
            await conn_notify.close()
    
    return {"message": f"Merchandise '{product_name}' deducted successfully from spillage."}
