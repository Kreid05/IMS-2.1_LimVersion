from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel, Field
from typing import List, Dict, Any, Optional, Union
from datetime import date
import httpx
import decimal
from database import get_db_connection
import logging
from routers.notifications import check_and_notify_low_stock, get_current_user_id

# config
logger = logging.getLogger(__name__)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="http://localhost:4000/auth/token")
router = APIRouter()

BLOCKCHAIN_URL = "http://localhost:8006/blockchain/material"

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
    elif isinstance(obj, list):
        return [convert_decimal_to_float(v) for v in obj]
    elif isinstance(obj, decimal.Decimal):
        return float(obj)
    else:
        return obj
    
# helper function
def row_to_dict(row: Optional[Any]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return dict(zip([column[0] for column in row.cursor_description], row))

# threshold for stock status
thresholds = {
    "pcs": 10,
    "box": 5,
    "pack": 5,
}

# determine stock status
def get_status(quantity: float, measurement: str):
    meas_lower = (measurement or "").lower()
    if quantity <= 0: return "Not Available"
    if quantity <= thresholds.get(meas_lower, 1): return "Low Stock"
    return "Available"

# notification trigger
async def trigger_low_stock_notification(token):
    STOCKSERVICES_URL = "http://127.0.0.1:8002/notifications/check-low-stock-after-waste"
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient() as client:
        try:
            await client.post(STOCKSERVICES_URL, headers=headers)
        except Exception as e:
            logger.error(f"Failed to trigger low stock notification: {e}")

# fifo deduction from batches
async def fifo_deduct_material_batches(conn, material_id, amount_to_deduct):
    async with conn.cursor() as cursor:
        # get total available in main table
        await cursor.execute("SELECT MaterialQuantity FROM Materials WHERE MaterialID = ?", material_id)
        row = await cursor.fetchone()
        total_available = row.MaterialQuantity if row else decimal.Decimal('0')
        deduction_amount_decimal = decimal.Decimal(str(amount_to_deduct))

        if deduction_amount_decimal > total_available:
            raise HTTPException(
                status_code=400,
                detail=f"Not enough stock for material {material_id}. Requested: {float(deduction_amount_decimal)}, Available: {float(total_available)}"
            )

        # get available batches
        await cursor.execute("""
            SELECT BatchID, Quantity
            FROM MaterialBatches
            WHERE MaterialID = ? AND Quantity > 0 AND Status = 'Available'
            ORDER BY BatchDate ASC
        """, material_id)
        batches = await cursor.fetchall()

        if not batches:
            # if no batches, deduct directly from main table
            await cursor.execute(
                "UPDATE Materials SET MaterialQuantity = MaterialQuantity - ? WHERE MaterialID = ?",
                deduction_amount_decimal,
                material_id
            )
            return

        # fifo deduction
        remaining = deduction_amount_decimal
        for batch in batches:
            if remaining <= 0:
                break
            batch_id = batch.BatchID
            batch_qty = batch.Quantity if isinstance(batch.Quantity, decimal.Decimal) else decimal.Decimal(str(batch.Quantity))
            if batch_qty >= remaining:
                new_qty = batch_qty - remaining
                await cursor.execute(
                    "UPDATE MaterialBatches SET Quantity = ?, Status = ? WHERE BatchID = ?",
                    new_qty,
                    "Used" if new_qty == 0 else "Available",
                    batch_id
                )
                remaining = decimal.Decimal('0')
                break
            else:
                await cursor.execute(
                    "UPDATE MaterialBatches SET Quantity = 0, Status = 'Used' WHERE BatchID = ?",
                    batch_id
                )
                remaining -= batch_qty

        if remaining > 0:
            raise HTTPException(status_code=400, detail=f"Not enough batch stock for material {material_id}")

        await cursor.execute(
            "UPDATE Materials SET MaterialQuantity = MaterialQuantity - ? WHERE MaterialID = ?",
            deduction_amount_decimal,
            material_id
        )
            
# models
class MaterialCreate(BaseModel):
    MaterialName: str
    MaterialQuantity: float
    MaterialMeasurement: str
    DateAdded: date

class MaterialUpdate(BaseModel):
    MaterialName: str
    MaterialQuantity: float
    MaterialMeasurement: str
    DateAdded: date

class MaterialOut(BaseModel):
    MaterialID: int
    MaterialName: str
    MaterialQuantity: float
    MaterialMeasurement: str
    DateAdded: date
    Status: str

class SoldItem(BaseModel):
    name: str = Field(..., alias="name")
    quantity: int = Field(..., gt=0)

class DeductSaleRequest(BaseModel):
    cartItems: List[SoldItem]

class CancelledItem(BaseModel):
    product_name: str
    quantity: int
    category: str

class RestockRequest(BaseModel):
    cancelled_items: List[CancelledItem]

class SpillageItem(BaseModel):
    product_name: str
    category: str
    quantity: int = Field(..., gt=0)

class DeductSpillageRequest(BaseModel):
    spillage_item: SpillageItem

class SpillageEditRequest(BaseModel):
    old_spillage: SpillageItem
    new_spillage: SpillageItem

# auth validation
async def validate_token_and_roles(token: str, allowed_roles: List[str]):
    USER_SERVICE_ME_URL = "http://localhost:4000/auth/users/me"
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(USER_SERVICE_ME_URL, headers={"Authorization": f"Bearer {token}"})
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            error_detail = f"Materials Auth service error: {e.response.status_code}"
            try: error_detail += f" - {e.response.json().get('detail', e.response.text)}"
            except: error_detail += f" - {e.response.text}"
            logger.error(error_detail)
            raise HTTPException(status_code=e.response.status_code, detail=error_detail)
        except httpx.RequestError as e:
            logger.error(f"Materials Auth service unavailable: {e}")
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"Materials Auth service unavailable: {e}")

    user_data = response.json()
    user_role = user_data.get("userRole")
    if user_role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access denied. Required role not met. User has role: '{user_role}'"
        )
    
# get materials
@router.get("/", response_model=List[MaterialOut])
async def get_all_materials(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff"])
    conn = None
    try :
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            await cursor.execute("SELECT * FROM Materials")
            rows = await cursor.fetchall()
            return [
                {
                    "MaterialID": row.MaterialID,
                    "MaterialName": row.MaterialName,
                    "MaterialQuantity": row.MaterialQuantity,
                    "MaterialMeasurement": row.MaterialMeasurement,
                    "DateAdded": row.DateAdded,
                    "Status": row.Status
                }
                for row in rows
            ]
    finally:
        if conn: await conn.close()

# create material
@router.post("/", response_model=Union[dict, Dict[str, Any]], status_code=status.HTTP_201_CREATED)
async def add_material(material: MaterialCreate, token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff"])
    conn = None
    tx_hash_for_response: Optional[str] = None
    try:
        material_data = material.dict()

        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            await cursor.execute("""
                SELECT 1 FROM Materials
                WHERE MaterialName COLLATE Latin1_General_CI_AS = ?
            """, material_data["MaterialName"])
            if await cursor.fetchone():
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Material name already exists.")

            status_val = get_status(material_data["MaterialQuantity"], material_data["MaterialMeasurement"])

            await cursor.execute("""
                INSERT INTO Materials (MaterialName, MaterialQuantity, MaterialMeasurement, DateAdded, Status, LastStatusChange)
                OUTPUT INSERTED.MaterialID, INSERTED.MaterialName, INSERTED.MaterialQuantity, 
                       INSERTED.MaterialMeasurement, INSERTED.DateAdded, INSERTED.Status
                VALUES (?, ?, ?, ?, ?, GETDATE())
            """, material_data["MaterialName"], material_data["MaterialQuantity"],
                 material_data["MaterialMeasurement"], material_data["DateAdded"], status_val)

            row = await cursor.fetchone()
            await conn.commit()

            # log to blockchain
            try:
                user_id = await get_user_id_from_token(token)
                block_payload = {
                    "action": "CREATE",
                    "user_id": user_id,
                    "MaterialID": row.MaterialID,
                    "MaterialName": row.MaterialName,
                    "MaterialQuantity": float(row.MaterialQuantity),
                    "MaterialMeasurement": row.MaterialMeasurement,
                    "DateAdded": str(row.DateAdded),
                    "Status": row.Status,
                    "old_values": None,
                    "new_values": {
                        "MaterialName": row.MaterialName,
                        "MaterialQuantity": float(row.MaterialQuantity),
                        "MaterialMeasurement": row.MaterialMeasurement,
                        "DateAdded": str(row.DateAdded),
                        "Status": row.Status
                    }
                }
                block_payload = convert_decimal_to_float(block_payload)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                    logger.info("Blockchain material CREATE response: %s", await resp.text())
                    if resp.status_code in (200, 201):
                        try:
                            resp_json = resp.json()
                            tx_hash_for_response = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                        except Exception:
                            tx_hash_for_response = None
            except Exception as e:
                logger.exception("Blockchain material log failed: %s", e)

            # send notifs
            user_id = await get_current_user_id(token)
            await check_and_notify_low_stock(conn, user_id)

            out = convert_decimal_to_float(row_to_dict(row))
            if tx_hash_for_response:
                return {"material": out, "tx_hash": tx_hash_for_response}
            return out
    finally:
        if conn:
            await conn.close()

# update material
@router.put("/{material_id}", response_model=Union[dict, Dict[str, Any]])
async def update_material(material_id: int, material: MaterialUpdate, token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff"])
    conn = None
    tx_hash_for_response: Optional[str] = None
    try:
        material_data = material.dict()

        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            # get old values for blockchain logging
            await cursor.execute("SELECT * FROM Materials WHERE MaterialID = ?", material_id)
            old_row = await cursor.fetchone()
            if not old_row:
                raise HTTPException(status_code=404, detail="Material not found")
            old_values = {
                "MaterialName": old_row.MaterialName,
                "MaterialQuantity": float(old_row.MaterialQuantity),
                "MaterialMeasurement": old_row.MaterialMeasurement,
                "DateAdded": str(old_row.DateAdded),
                "Status": old_row.Status
            }

            # duplicate check
            await cursor.execute("""
                SELECT 1 FROM Materials
                WHERE MaterialName COLLATE Latin1_General_CI_AS = ?
                AND MaterialID != ?
            """, material_data["MaterialName"], material_id)
            if await cursor.fetchone():
                raise HTTPException(status_code=400, detail="Material name already exists.")

            status = get_status(material_data["MaterialQuantity"], material_data["MaterialMeasurement"])
            await cursor.execute("""
                UPDATE Materials
                SET MaterialName = ?, MaterialQuantity = ?, MaterialMeasurement = ?, DateAdded = ?, Status = ?, LastStatusChange = GETDATE()
                WHERE MaterialID = ?
            """, material_data["MaterialName"], material_data["MaterialQuantity"],
                material_data["MaterialMeasurement"], material_data["DateAdded"], status, material_id)

            await cursor.execute("SELECT * FROM Materials WHERE MaterialID = ?", material_id)
            row = await cursor.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Material not found")
            await conn.commit()

            # send notifs
            try:
                user_id_for_notif = await get_current_user_id(token)
                await check_and_notify_low_stock(conn, user_id_for_notif)
            except Exception as e:
                logger.exception("Low stock notification trigger failed after material update: %s", e)

            # log to blockchain
            try:
                user_id = await get_user_id_from_token(token)
                block_payload = {
                    "action": "UPDATE",
                    "user_id": user_id,
                    "MaterialID": row.MaterialID,
                    "MaterialName": row.MaterialName,
                    "MaterialQuantity": float(row.MaterialQuantity),
                    "MaterialMeasurement": row.MaterialMeasurement,
                    "DateAdded": str(row.DateAdded),
                    "Status": row.Status,
                    "old_values": old_values,
                    "new_values": {
                        "MaterialName": row.MaterialName,
                        "MaterialQuantity": float(row.MaterialQuantity),
                        "MaterialMeasurement": row.MaterialMeasurement,
                        "DateAdded": str(row.DateAdded),
                        "Status": row.Status
                    }
                }
                block_payload = convert_decimal_to_float(block_payload)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                    logger.info("Blockchain material UPDATE response: %s", resp.text)
                    if resp.status_code in (200, 201):
                        try:
                            resp_json = resp.json()
                            tx_hash_for_response = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx")
                        except Exception:
                            tx_hash_for_response = None
            except Exception as e:
                logger.exception("Blockchain material log failed: %s", e)

            out = {
                "MaterialID": row.MaterialID,
                "MaterialName": row.MaterialName,
                "MaterialQuantity": row.MaterialQuantity,
                "MaterialMeasurement": row.MaterialMeasurement,
                "DateAdded": row.DateAdded,
                "Status": row.Status
            }
            out = convert_decimal_to_float(out)
            if tx_hash_for_response:
                return {"material": out, "tx_hash": tx_hash_for_response}
            return out
    finally:
        if conn:
            await conn.close()

# delete material
@router.delete("/{material_id}", response_model=Dict[str, Any])
async def delete_material(material_id: int, token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff"])
    conn = None
    tx_hash_for_response: Optional[str] = None
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            # get old values for blockchain logging
            await cursor.execute("SELECT * FROM Materials WHERE MaterialID = ?", material_id)
            old_row = await cursor.fetchone()
            if not old_row:
                raise HTTPException(status_code=404, detail="Material not found")
            old_values = {
                "MaterialName": old_row.MaterialName,
                "MaterialQuantity": float(old_row.MaterialQuantity),
                "MaterialMeasurement": old_row.MaterialMeasurement,
                "DateAdded": str(old_row.DateAdded),
                "Status": old_row.Status
            }
            await cursor.execute("DELETE FROM Materials WHERE MaterialID = ?", material_id)
            await conn.commit()

            # log to blockchain
            try:
                user_id = await get_user_id_from_token(token)
                block_payload = {
                    "action": "DELETE",
                    "user_id": user_id,
                    "MaterialID": material_id,
                    "MaterialName": old_row.MaterialName,
                    "MaterialQuantity": float(old_row.MaterialQuantity),
                    "MaterialMeasurement": old_row.MaterialMeasurement,
                    "DateAdded": str(old_row.DateAdded),
                    "Status": old_row.Status,
                    "old_values": old_values,
                    "new_values": None
                }
                block_payload = convert_decimal_to_float(block_payload)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                    logger.info("Blockchain material DELETE response: %s", await resp.text())
                    if resp.status_code in (200, 201):
                        try:
                            resp_json = resp.json()
                            tx_hash_for_response = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx")
                        except Exception:
                            tx_hash_for_response = None
            except Exception as e:
                logger.exception("Blockchain material log failed: %s", e)

        # send notifs
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn, user_id)

        msg = "Material deleted successfully"
        if tx_hash_for_response:
            return {"message": msg, "tx_hash": tx_hash_for_response}
        return {"message": msg}
    finally:
        if conn:
            await conn.close()

# get material count
@router.get("/count")
async def get_material_count(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff"])
    conn = None
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            await cursor.execute("SELECT COUNT(*) as count FROM Materials")
            row = await cursor.fetchone()
            return {"count": row.count if row else 0}
    finally:
        if conn: await conn.close()

# get stock status counts
@router.get("/stock-status-counts")
async def get_stock_status_counts(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "cashier"])
    conn = None
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            await cursor.execute("""
                SELECT
                    SUM(CASE WHEN Status = 'Available' THEN 1 ELSE 0 END) AS available_count,
                    SUM(CASE WHEN Status = 'Low Stock' THEN 1 ELSE 0 END) AS low_stock_count,
                    SUM(CASE WHEN Status = 'Not Available' THEN 1 ELSE 0 END) AS not_available_count
                FROM Materials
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
async def get_low_stock_materials(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "cashier"])
    conn = await get_db_connection()
    try:
        async with conn.cursor() as cursor:
            # fetch all materials
            await cursor.execute("""
                SELECT MaterialID, MaterialName, MaterialQuantity, Status
                FROM Materials
            """)
            rows = await cursor.fetchall()

            low_items = []
            for row in rows:
                material_id, name, amount, status = row

                if status in ("Low Stock", "Not Available"):
                    # get latest restock date from MaterialBatches
                    await cursor.execute("""
                        SELECT TOP 1 RestockDate
                        FROM MaterialBatches
                        WHERE MaterialID = ?
                        ORDER BY RestockDate DESC
                    """, material_id)
                    restock_row = await cursor.fetchone()
                    last_restocked = restock_row[0] if restock_row else None

                    low_items.append({
                        "id": material_id,
                        "name": name,
                        "in_stock": amount,
                        "last_restocked": last_restocked,
                        "status": "Critical" if amount <= 0 else "Low"
                    })

        return low_items
    finally:
        await conn.close()

# deduct materials from pos
@router.post("/deduct-from-sale", status_code=status.HTTP_200_OK)
async def deduct_materials_from_sale(
    sale_data: DeductSaleRequest, 
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "cashier", "manager", "staff"])   
    conn = None
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        conn = await get_db_connection() 
        materials_to_update = {}
        material_old_new_logs = {}

        async with conn.cursor() as cursor:        
            for item in sale_data.cartItems:
                # find recipe for the product
                await cursor.execute("""
                    SELECT r.RecipeID 
                    FROM Recipes r
                    JOIN Products p ON r.ProductID = p.ProductID
                    WHERE p.ProductName = ?
                """, item.name)
                recipe_row = await cursor.fetchone()
                
                # skip if no recipe found
                if not recipe_row:
                    logger.info(f"No recipe for product '{item.name}'. Skipping material deduction.")
                    continue
                
                recipe_id = recipe_row.RecipeID
                
                # get all materials for the recipe
                await cursor.execute("SELECT MaterialID, Quantity FROM RecipeMaterials WHERE RecipeID = ?", recipe_id)
                recipe_materials = await cursor.fetchall()
                
                # calculate total deductions
                for recipe_material in recipe_materials:
                    total_to_deduct = decimal.Decimal(str(recipe_material.Quantity)) * decimal.Decimal(str(item.quantity))
                    material_id = recipe_material.MaterialID

                    # get old values before deduction for blockchain logging
                    await cursor.execute("SELECT * FROM Materials WHERE MaterialID = ?", material_id)
                    old_row = await cursor.fetchone()
                    if not old_row:
                        continue
                    old_values = {
                        "MaterialName": old_row.MaterialName,
                        "MaterialQuantity": float(old_row.MaterialQuantity),
                        "MaterialMeasurement": old_row.MaterialMeasurement,
                        "DateAdded": str(old_row.DateAdded),
                        "Status": old_row.Status
                    }
                    
                    materials_to_update[material_id] = materials_to_update.get(material_id, decimal.Decimal('0')) + total_to_deduct
                    material_old_new_logs[material_id] = {"old": old_values, "item": item}

            if materials_to_update:
                for material_id, total_deduction in materials_to_update.items():
                    await fifo_deduct_material_batches(conn, material_id, total_deduction)
                    logger.info(f"Deducting {float(total_deduction)} units from MaterialID {material_id}")

                    # get new values after deduction for blockchain logging
                    await cursor.execute("SELECT * FROM Materials WHERE MaterialID = ?", material_id)
                    new_row = await cursor.fetchone()
                    if new_row:
                        material_old_new_logs[material_id]["new"] = {
                            "MaterialName": new_row.MaterialName,
                            "MaterialQuantity": float(new_row.MaterialQuantity),
                            "MaterialMeasurement": new_row.MaterialMeasurement,
                            "DateAdded": str(new_row.DateAdded),
                            "Status": new_row.Status
                        }
                        material_old_new_logs[material_id]["deduction"] = {
                            "product_name": material_old_new_logs[material_id]["item"].name,
                            "quantity_deducted": material_old_new_logs[material_id]["item"].quantity,
                            "amount_deducted": float(total_deduction),
                            "source": "Sale"
                        }
            
            # update status for all materials after deductions
            await cursor.execute("""
                UPDATE Materials
                SET Status = CASE
                    WHEN MaterialQuantity <= 0 THEN 'Not Available'
                    WHEN (LOWER(MaterialMeasurement) = 'pcs' AND MaterialQuantity <= 10) OR
                         (LOWER(MaterialMeasurement) = 'box' AND MaterialQuantity <= 5) OR
                         (LOWER(MaterialMeasurement) = 'pack' AND MaterialQuantity <= 5) OR
                         (LOWER(MaterialMeasurement) NOT IN ('pcs', 'box', 'pack') AND MaterialQuantity <= 1)
                    THEN 'Low Stock'
                    ELSE 'Available' END,
                    LastStatusChange = GETDATE()
            """)
            
            await conn.commit()
            
        # send notifs
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn, user_id)

        # log to blockchain
        try:
            blockchain_user_id = await get_user_id_from_token(token)
            async with httpx.AsyncClient(timeout=10.0) as client:
                for material_id, val in material_old_new_logs.items():
                    if "new" not in val:
                        continue
                    block_payload = {
                        "action": "POS DEDUCTION",
                        "user_id": blockchain_user_id,
                        "MaterialID": material_id,
                        "MaterialName": val["new"]["MaterialName"],
                        "MaterialQuantity": val["new"]["MaterialQuantity"],
                        "MaterialMeasurement": val["new"]["MaterialMeasurement"],
                        "DateAdded": val["new"]["DateAdded"],
                        "Status": val["new"]["Status"],
                        "deduction_details": val.get("deduction"),
                        "old_values": val.get("old"),
                        "new_values": val.get("new")
                    }
                    block_payload = convert_decimal_to_float(block_payload)
                    try:
                        resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                        text = await resp.text()
                        entry: Dict[str, Any] = {
                            "material_id": material_id,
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
                            logger.warning("Blockchain POST returned %s for MaterialID %s: %s", resp.status_code, material_id, text)
                    except Exception as e:
                        logger.exception("Blockchain material log failed for MaterialID %s: %s", material_id, e)
                        blockchain_logs.append({"material_id": material_id, "error": str(e)})
        except Exception as e:
            logger.exception("Failed to prepare/send blockchain material logs: %s", e)

        return {"message": "Materials inventory deducted successfully.", "blockchain_logs": blockchain_logs}

    except Exception as e:
        if conn: await conn.rollback()
        logger.error(f"Failed to deduct materials from sale. Transaction rolled back. Error: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to update materials inventory.")
    finally:
        if conn: await conn.close()

# restock from cancelled order
@router.post("/restock-from-cancelled-order", status_code=status.HTTP_200_OK, summary="Restock materials from a list of cancelled products")
async def restock_from_cancelled_order(
    request: RestockRequest, 
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "cashier"])
    conn = None
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        conn = await get_db_connection()      
        materials_to_restock = {}
        material_old_new_logs = {}

        async with conn.cursor() as cursor:           
            for item in request.cancelled_items:
                # verify product exists
                await cursor.execute("""
                    SELECT r.RecipeID 
                    FROM Recipes r
                    JOIN Products p ON r.ProductID = p.ProductID
                    WHERE p.ProductName = ? AND p.ProductCategory = ?
                """, (item.product_name, item.category))
                recipe_row = await cursor.fetchone()

                if not recipe_row:
                    logger.warning(
                        f"Verification failed or no recipe for product '{item.product_name}' "
                        f"in category '{item.category}'. Skipping restock for this item."
                    )
                    continue
                
                recipe_id = recipe_row.RecipeID
                
                # get all materials for the recipe
                await cursor.execute("SELECT MaterialID, Quantity FROM RecipeMaterials WHERE RecipeID = ?", recipe_id)
                recipe_materials = await cursor.fetchall()

                # calculate totals and add to dict
                for mat in recipe_materials:
                    total_to_add_back = decimal.Decimal(str(mat.Quantity)) * decimal.Decimal(str(item.quantity))
                    material_id = mat.MaterialID
                    materials_to_restock[material_id] = materials_to_restock.get(material_id, decimal.Decimal('0')) + total_to_add_back

            # get old values before restock for blockchain logging
            for material_id in materials_to_restock:
                await cursor.execute("SELECT * FROM Materials WHERE MaterialID = ?", material_id)
                old_row = await cursor.fetchone()
                if old_row:
                    material_old_new_logs[material_id] = {
                        "old": {
                            "MaterialName": old_row.MaterialName,
                            "MaterialQuantity": float(old_row.MaterialQuantity),
                            "MaterialMeasurement": old_row.MaterialMeasurement,
                            "DateAdded": str(old_row.DateAdded),
                            "Status": old_row.Status
                        }
                    }

            if materials_to_restock:
                for material_id, total_quantity in materials_to_restock.items():
                    await cursor.execute(
                        "UPDATE Materials SET MaterialQuantity = MaterialQuantity + ? WHERE MaterialID = ?",
                        total_quantity,
                        material_id
                    )
                    logger.info(f"Adding back {float(total_quantity)} to MaterialID {material_id}")

            # update status 
            await cursor.execute("""
                UPDATE Materials
                SET Status = CASE
                    WHEN MaterialQuantity <= 0 THEN 'Not Available'
                    WHEN (LOWER(MaterialMeasurement) = 'pcs' AND MaterialQuantity <= 10) OR
                         (LOWER(MaterialMeasurement) = 'box' AND MaterialQuantity <= 5) OR
                         (LOWER(MaterialMeasurement) = 'pack' AND MaterialQuantity <= 5) OR
                         (LOWER(MaterialMeasurement) NOT IN ('pcs', 'box', 'pack') AND MaterialQuantity <= 1)
                    THEN 'Low Stock'
                    ELSE 'Available' END,
                    LastStatusChange = GETDATE()
            """)

            # get new values after restock for blockchain logging
            for material_id in materials_to_restock:
                await cursor.execute("SELECT * FROM Materials WHERE MaterialID = ?", material_id)
                new_row = await cursor.fetchone()
                if new_row:
                    material_old_new_logs[material_id]["new"] = {
                        "MaterialName": new_row.MaterialName,
                        "MaterialQuantity": float(new_row.MaterialQuantity),
                        "MaterialMeasurement": new_row.MaterialMeasurement,
                        "DateAdded": str(new_row.DateAdded),
                        "Status": new_row.Status
                    }
                    material_old_new_logs[material_id]["restocked"] = {
                        "amount_restocked": float(materials_to_restock[material_id]),
                        "source": "Cancelled Order"
                    }

            await conn.commit()
        # send notifs
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn, user_id)

        # log to blockchain with diagnostics and tx_hash extraction
        try:
            blockchain_user_id = await get_user_id_from_token(token)
            async with httpx.AsyncClient(timeout=10.0) as client:
                for material_id, val in material_old_new_logs.items():
                    if "new" not in val:
                        continue
                    block_payload = {
                        "action": "ORDER CANCELLED",
                        "user_id": blockchain_user_id,
                        "MaterialID": material_id,
                        "MaterialName": val["new"]["MaterialName"],
                        "MaterialQuantity": val["new"]["MaterialQuantity"],
                        "MaterialMeasurement": val["new"]["MaterialMeasurement"],
                        "DateAdded": val["new"]["DateAdded"],
                        "Status": val["new"]["Status"],
                        "deduction_details": val.get("restocked"),
                        "old_values": val.get("old"),
                        "new_values": val.get("new")
                    }
                    block_payload = convert_decimal_to_float(block_payload)
                    try:
                        resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                        text = await resp.text()
                        entry = {"material_id": material_id, "status_code": resp.status_code, "response_text": text}
                        try:
                            resp_json = resp.json()
                            entry["response_json"] = resp_json
                            entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                        except Exception:
                            entry["response_json"] = None
                        blockchain_logs.append(entry)
                        if resp.status_code not in (200, 201):
                            logger.warning("Blockchain POST returned %s for MaterialID %s: %s", resp.status_code, material_id, text)
                    except Exception as e:
                        logger.exception("Blockchain material log failed for MaterialID %s: %s", material_id, e)
                        blockchain_logs.append({"material_id": material_id, "error": str(e)})
        except Exception as e:
            logger.exception("Failed to prepare/send blockchain material logs: %s", e)

        return {"message": "Materials stock successfully updated from cancelled order.", "blockchain_logs": blockchain_logs}

    except Exception as e:
        if conn: await conn.rollback()
        logger.error(f"Failed to restock materials. Transaction rolled back. Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="An internal error occurred while restocking materials.")
    finally:
        if conn: await conn.close()

# deduct materials from spillage
@router.post("/deduct-from-spillage", status_code=status.HTTP_200_OK)
async def deduct_materials_from_spillage(
    spillage_data: DeductSpillageRequest, 
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "cashier", "manager", "staff"])   
    conn = None
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        conn = await get_db_connection() 
        materials_to_update = {}
        material_old_new_logs = {}

        async with conn.cursor() as cursor:        
            item = spillage_data.spillage_item
            
            # find recipe for the product based on name and category
            await cursor.execute("""
                SELECT r.RecipeID 
                FROM Recipes r
                JOIN Products p ON r.ProductID = p.ProductID
                WHERE p.ProductName = ? AND p.ProductCategory = ?
            """, item.product_name, item.category)
            recipe_row = await cursor.fetchone()
            
            # skip if no recipe found
            if not recipe_row:
                logger.info(f"No recipe for product '{item.product_name}' in category '{item.category}'. No materials deducted.")
                return {"message": "No recipe found for this product. No materials deducted."}
            
            recipe_id = recipe_row.RecipeID
            
            # get all materials for the recipe
            await cursor.execute(
                "SELECT MaterialID, Quantity FROM RecipeMaterials WHERE RecipeID = ?", 
                recipe_id
            )
            recipe_materials = await cursor.fetchall()
            
            if not recipe_materials:
                logger.info(f"Recipe found but no materials defined for '{item.product_name}'.")
                return {"message": "No materials found in recipe."}
            
            # calculate total deductions
            for recipe_material in recipe_materials:
                total_to_deduct = decimal.Decimal(str(recipe_material.Quantity)) * decimal.Decimal(str(item.quantity))
                material_id = recipe_material.MaterialID

                # get old values before deduction for blockchain logging
                await cursor.execute("SELECT * FROM Materials WHERE MaterialID = ?", material_id)
                old_row = await cursor.fetchone()
                if not old_row:
                    continue
                old_values = {
                    "MaterialName": old_row.MaterialName,
                    "MaterialQuantity": float(old_row.MaterialQuantity),
                    "MaterialMeasurement": old_row.MaterialMeasurement,
                    "DateAdded": str(old_row.DateAdded),
                    "Status": old_row.Status
                }
                materials_to_update[material_id] = materials_to_update.get(material_id, decimal.Decimal('0')) + total_to_deduct
                material_old_new_logs[material_id] = {"old": old_values, "item": item}
     
            # deduct using FIFO
            if materials_to_update:
                for material_id, total_deduction in materials_to_update.items():
                    await fifo_deduct_material_batches(conn, material_id, total_deduction)
                    logger.info(f"SPILLAGE: Deducting {float(total_deduction)} units from MaterialID {material_id}")
            
                    # get new values after deduction for blockchain logging
                    await cursor.execute("SELECT * FROM Materials WHERE MaterialID = ?", material_id)
                    new_row = await cursor.fetchone()
                    if new_row:
                        material_old_new_logs[material_id]["new"] = {
                            "MaterialName": new_row.MaterialName,
                            "MaterialQuantity": float(new_row.MaterialQuantity),
                            "MaterialMeasurement": new_row.MaterialMeasurement,
                            "DateAdded": str(new_row.DateAdded),
                            "Status": new_row.Status
                        }
                        material_old_new_logs[material_id]["deduction"] = {
                            "product_name": item.product_name,
                            "quantity_deducted": item.quantity,
                            "amount_deducted": float(total_deduction),
                            "source": "Spillage"
                        }

            # update status for all materials after deductions
            await cursor.execute("""
                UPDATE Materials
                SET Status = CASE
                    WHEN MaterialQuantity <= 0 THEN 'Not Available'
                    WHEN (LOWER(MaterialMeasurement) = 'pcs' AND MaterialQuantity <= 10) OR
                         (LOWER(MaterialMeasurement) = 'box' AND MaterialQuantity <= 5) OR
                         (LOWER(MaterialMeasurement) = 'pack' AND MaterialQuantity <= 5) OR
                         (LOWER(MaterialMeasurement) NOT IN ('pcs', 'box', 'pack') AND MaterialQuantity <= 1)
                    THEN 'Low Stock'
                    ELSE 'Available' END,
                    LastStatusChange = GETDATE()
            """)
            
            await conn.commit()
            
        # send notifs
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn, user_id)

        # log to blockchain
        try:
            blockchain_user_id = await get_user_id_from_token(token)
            async with httpx.AsyncClient(timeout=10.0) as client:
                for material_id, val in material_old_new_logs.items():
                    if "new" not in val:
                        continue
                    block_payload = {
                        "action": "SPILLAGE",
                        "user_id": blockchain_user_id,
                        "MaterialID": material_id,
                        "MaterialName": val["new"]["MaterialName"],
                        "MaterialQuantity": val["new"]["MaterialQuantity"],
                        "MaterialMeasurement": val["new"]["MaterialMeasurement"],
                        "DateAdded": val["new"]["DateAdded"],
                        "Status": val["new"]["Status"],
                        "deduction_details": val.get("deduction"),
                        "old_values": val.get("old"),
                        "new_values": val.get("new")
                    }
                    block_payload = convert_decimal_to_float(block_payload)
                    try:
                        resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                        text = await resp.text()
                        entry = {"material_id": material_id, "status_code": resp.status_code, "response_text": text}
                        try:
                            resp_json = resp.json()
                            entry["response_json"] = resp_json
                            entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                        except Exception:
                            entry["response_json"] = None
                        blockchain_logs.append(entry)
                        if resp.status_code not in (200, 201):
                            logger.warning("Blockchain POST returned %s for MaterialID %s: %s", resp.status_code, material_id, text)
                    except Exception as e:
                        logger.exception("Blockchain material log failed for MaterialID %s: %s", material_id, e)
                        blockchain_logs.append({"material_id": material_id, "error": str(e)})
        except Exception as e:
            logger.exception("Failed to prepare/send blockchain material logs: %s", e)
        
        return {
            "message": "Materials deducted from spillage successfully.",
            "affected_materials": list(materials_to_update.keys()),
            "blockchain_logs": blockchain_logs
        }

    except Exception as e:
        if conn: await conn.rollback()
        logger.error(f"Failed to deduct materials from spillage. Transaction rolled back. Error: {e}")
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, 
            detail=f"Failed to deduct materials from spillage: {str(e)}"
        )
    finally:
        if conn: await conn.close()

# restock from edited spillage (old value) and deduct new spillage
@router.post("/restock-and-deduct-spillage-edit", status_code=status.HTTP_200_OK)
async def restock_and_deduct_spillage_edit(
    spillage_edit_data: SpillageEditRequest, 
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "cashier", "manager", "staff"])   
    conn = None
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        conn = await get_db_connection() 
        materials_to_update = {}
        material_old_new_logs = {}

        async with conn.cursor() as cursor:
            # STEP 1: Restock the old spillage values
            old_item = spillage_edit_data.old_spillage
            
            # find recipe for the old product
            await cursor.execute("""
                SELECT r.RecipeID 
                FROM Recipes r
                JOIN Products p ON r.ProductID = p.ProductID
                WHERE p.ProductName = ? AND p.ProductCategory = ?
            """, old_item.product_name, old_item.category)
            old_recipe_row = await cursor.fetchone()
            
            if old_recipe_row:
                old_recipe_id = old_recipe_row.RecipeID
                
                # get all materials for the old recipe
                await cursor.execute(
                    "SELECT MaterialID, Quantity FROM RecipeMaterials WHERE RecipeID = ?", 
                    old_recipe_id
                )
                old_recipe_materials = await cursor.fetchall()
                
                # restock each material
                for mat in old_recipe_materials:
                    material_id = mat.MaterialID
                    
                    # get old values before restock for blockchain logging
                    await cursor.execute("SELECT * FROM Materials WHERE MaterialID = ?", material_id)
                    old_row = await cursor.fetchone()
                    if not old_row:
                        continue
                    old_values = {
                        "MaterialName": old_row.MaterialName,
                        "MaterialQuantity": float(old_row.MaterialQuantity),
                        "MaterialMeasurement": old_row.MaterialMeasurement,
                        "DateAdded": str(old_row.DateAdded),
                        "Status": old_row.Status
                    }
                    
                    total_to_add_back = decimal.Decimal(str(mat.Quantity)) * decimal.Decimal(str(old_item.quantity))
                    
                    await cursor.execute(
                        "UPDATE Materials SET MaterialQuantity = MaterialQuantity + ? WHERE MaterialID = ?",
                        total_to_add_back,
                        material_id
                    )
                    logger.info(f"SPILLAGE EDIT - RESTOCK: Adding back {float(total_to_add_back)} to MaterialID {material_id} from old spillage")
                    
                    # get new values after restock for blockchain logging
                    await cursor.execute("SELECT * FROM Materials WHERE MaterialID = ?", material_id)
                    new_row = await cursor.fetchone()
                    if new_row:
                        if material_id not in material_old_new_logs:
                            material_old_new_logs[material_id] = {}
                        
                        material_old_new_logs[material_id]["restock"] = {
                            "old": old_values,
                            "new": {
                                "MaterialName": new_row.MaterialName,
                                "MaterialQuantity": float(new_row.MaterialQuantity),
                                "MaterialMeasurement": new_row.MaterialMeasurement,
                                "DateAdded": str(new_row.DateAdded),
                                "Status": new_row.Status
                            },
                            "restocked": {
                                "product_name": old_item.product_name,
                                "amount_restocked": float(total_to_add_back),
                                "source": "Spillage Edit - Restock"
                            }
                        }
            
            new_item = spillage_edit_data.new_spillage
            
            # find recipe for the new product
            await cursor.execute("""
                SELECT r.RecipeID 
                FROM Recipes r
                JOIN Products p ON r.ProductID = p.ProductID
                WHERE p.ProductName = ? AND p.ProductCategory = ?
            """, new_item.product_name, new_item.category)
            new_recipe_row = await cursor.fetchone()
            
            if not new_recipe_row:
                logger.info(f"No recipe for new product '{new_item.product_name}' in category '{new_item.category}'. No materials deducted.")
            else:
                new_recipe_id = new_recipe_row.RecipeID
                
                # get all materials for the new recipe
                await cursor.execute(
                    "SELECT MaterialID, Quantity FROM RecipeMaterials WHERE RecipeID = ?", 
                    new_recipe_id
                )
                new_recipe_materials = await cursor.fetchall()
                
                # deduct each material using FIFO
                for recipe_material in new_recipe_materials:
                    total_to_deduct = decimal.Decimal(str(recipe_material.Quantity)) * decimal.Decimal(str(new_item.quantity))
                    material_id = recipe_material.MaterialID

                    # get old values before deduction for blockchain logging
                    await cursor.execute("SELECT * FROM Materials WHERE MaterialID = ?", material_id)
                    old_row = await cursor.fetchone()
                    if not old_row:
                        continue
                    deduct_old_values = {
                        "MaterialName": old_row.MaterialName,
                        "MaterialQuantity": float(old_row.MaterialQuantity),
                        "MaterialMeasurement": old_row.MaterialMeasurement,
                        "DateAdded": str(old_row.DateAdded),
                        "Status": old_row.Status
                    }
                    
                    await fifo_deduct_material_batches(conn, material_id, total_to_deduct)
                    logger.info(f"SPILLAGE EDIT - DEDUCT: Deducting {float(total_to_deduct)} units from MaterialID {material_id} for new spillage")
                    
                    # get new values after deduction for blockchain logging
                    await cursor.execute("SELECT * FROM Materials WHERE MaterialID = ?", material_id)
                    new_row = await cursor.fetchone()
                    if new_row:
                        if material_id not in material_old_new_logs:
                            material_old_new_logs[material_id] = {}
                        
                        material_old_new_logs[material_id]["deduct"] = {
                            "old": deduct_old_values,
                            "new": {
                                "MaterialName": new_row.MaterialName,
                                "MaterialQuantity": float(new_row.MaterialQuantity),
                                "MaterialMeasurement": new_row.MaterialMeasurement,
                                "DateAdded": str(new_row.DateAdded),
                                "Status": new_row.Status
                            },
                            "deduction": {
                                "product_name": new_item.product_name,
                                "quantity_deducted": new_item.quantity,
                                "amount_deducted": float(total_to_deduct),
                                "source": "Spillage Edit - Deduct"
                            }
                        }

            # update status for all materials after changes
            await cursor.execute("""
                UPDATE Materials
                SET Status = CASE
                    WHEN MaterialQuantity <= 0 THEN 'Not Available'
                    WHEN (LOWER(MaterialMeasurement) = 'pcs' AND MaterialQuantity <= 10) OR
                         (LOWER(MaterialMeasurement) = 'box' AND MaterialQuantity <= 5) OR
                         (LOWER(MaterialMeasurement) = 'pack' AND MaterialQuantity <= 5) OR
                         (LOWER(MaterialMeasurement) NOT IN ('pcs', 'box', 'pack') AND MaterialQuantity <= 1)
                    THEN 'Low Stock'
                    ELSE 'Available' END,
                    LastStatusChange = GETDATE()
            """)
            
            await conn.commit()
            
        # send notifs
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn, user_id)

        # log to blockchain
        try:
            blockchain_user_id = await get_user_id_from_token(token)
            async with httpx.AsyncClient(timeout=10.0) as client:
                for material_id, logs in material_old_new_logs.items():
                    # log restock if exists
                    if "restock" in logs:
                        restock_log = logs["restock"]
                        block_payload = {
                            "action": "SPILLAGE EDIT - RESTOCK",
                            "user_id": blockchain_user_id,
                            "MaterialID": material_id,
                            "MaterialName": restock_log["new"]["MaterialName"],
                            "MaterialQuantity": restock_log["new"]["MaterialQuantity"],
                            "MaterialMeasurement": restock_log["new"]["MaterialMeasurement"],
                            "DateAdded": restock_log["new"]["DateAdded"],
                            "Status": restock_log["new"]["Status"],
                            "deduction_details": restock_log["restocked"],
                            "old_values": restock_log["old"],
                            "new_values": restock_log["new"]
                        }
                        block_payload = convert_decimal_to_float(block_payload)
                        try:
                            resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                            text = await resp.text()
                            entry = {"material_id": material_id, "action": "restock", "status_code": resp.status_code, "response_text": text}
                            try:
                                resp_json = resp.json()
                                entry["response_json"] = resp_json
                                entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                            except Exception:
                                entry["response_json"] = None
                            blockchain_logs.append(entry)
                        except Exception as e:
                            logger.exception("Blockchain material restock log failed for MaterialID %s: %s", material_id, e)
                            blockchain_logs.append({"material_id": material_id, "action": "restock", "error": str(e)})
                    
                    # log deduct if exists
                    if "deduct" in logs:
                        deduct_log = logs["deduct"]
                        block_payload = {
                            "action": "SPILLAGE EDIT - DEDUCT",
                            "user_id": blockchain_user_id,
                            "MaterialID": material_id,
                            "MaterialName": deduct_log["new"]["MaterialName"],
                            "MaterialQuantity": deduct_log["new"]["MaterialQuantity"],
                            "MaterialMeasurement": deduct_log["new"]["MaterialMeasurement"],
                            "DateAdded": deduct_log["new"]["DateAdded"],
                            "Status": deduct_log["new"]["Status"],
                            "deduction_details": deduct_log["deduction"],
                            "old_values": deduct_log["old"],
                            "new_values": deduct_log["new"]
                        }
                        block_payload = convert_decimal_to_float(block_payload)
                        try:
                            resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                            text = await resp.text()
                            entry = {"material_id": material_id, "action": "deduct", "status_code": resp.status_code, "response_text": text}
                            try:
                                resp_json = resp.json()
                                entry["response_json"] = resp_json
                                entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                            except Exception:
                                entry["response_json"] = None
                            blockchain_logs.append(entry)
                        except Exception as e:
                            logger.exception("Blockchain material deduct log failed for MaterialID %s: %s", material_id, e)
                            blockchain_logs.append({"material_id": material_id, "action": "deduct", "error": str(e)})
        except Exception as e:
            logger.exception("Failed to prepare/send blockchain material logs: %s", e)
        
        return {
            "message": "Materials restocked from old spillage and deducted for new spillage successfully.",
            "affected_materials": list(material_old_new_logs.keys()),
            "blockchain_logs": blockchain_logs
        }

    except Exception as e:
        if conn: await conn.rollback()
        logger.error(f"Failed to restock and deduct materials from spillage edit. Transaction rolled back. Error: {e}")
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, 
            detail=f"Failed to process materials for spillage edit: {str(e)}"
        )
    finally:
        if conn: await conn.close()

# restock from deleted spillage
@router.post("/restock-from-deleted-spillage", status_code=status.HTTP_200_OK)
async def restock_materials_from_deleted_spillage(
    request: dict,
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "cashier", "manager", "staff"])
    
    spillage_item = request.get("spillage_item")
    if not spillage_item:
        raise HTTPException(status_code=400, detail="Missing spillage_item in request")
    
    conn = None
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        conn = await get_db_connection()
        conn.autocommit = False

        materials_to_restock = {}
        material_old_new_logs = {}

        async with conn.cursor() as cursor:
            # find recipe for the product based on name and category
            await cursor.execute("""
                SELECT r.RecipeID 
                FROM Recipes r
                JOIN Products p ON r.ProductID = p.ProductID
                WHERE p.ProductName = ? AND p.ProductCategory = ?
            """, spillage_item["product_name"], spillage_item["category"])
            recipe_row = await cursor.fetchone()
            
            if not recipe_row:
                logger.warning(f"No recipe found for product '{spillage_item['product_name']}' in category '{spillage_item['category']}'. No materials restocked.")
                return {"message": "No recipe found for this product. No materials restocked."}
            
            recipe_id = recipe_row.RecipeID
            
            # get all materials for the recipe
            await cursor.execute(
                "SELECT MaterialID, Quantity FROM RecipeMaterials WHERE RecipeID = ?", 
                recipe_id
            )
            recipe_materials = await cursor.fetchall()
            
            if not recipe_materials:
                logger.warning(f"Recipe found but no materials defined for '{spillage_item['product_name']}'.")
                return {"message": "No materials found in recipe."}
            
            # calculate total amount to restock for each material
            for mat in recipe_materials:
                total_to_add_back = decimal.Decimal(str(mat.Quantity)) * decimal.Decimal(str(spillage_item["quantity"]))
                material_id = mat.MaterialID
                materials_to_restock[material_id] = materials_to_restock.get(material_id, decimal.Decimal('0')) + total_to_add_back
            
            # get old values before restock for blockchain logging
            for material_id in materials_to_restock:
                await cursor.execute(
                    "SELECT * FROM Materials WHERE MaterialID = ?", 
                    material_id
                )
                old_row = await cursor.fetchone()
                if old_row:
                    material_old_new_logs[material_id] = {
                        "old": {
                            "MaterialName": old_row.MaterialName,
                            "MaterialQuantity": float(old_row.MaterialQuantity),
                            "MaterialMeasurement": old_row.MaterialMeasurement,
                            "DateAdded": str(old_row.DateAdded),
                            "Status": old_row.Status
                        }
                    }
            
            # restock each material
            if materials_to_restock:
                for material_id, total_quantity in materials_to_restock.items():
                    await cursor.execute(
                        "UPDATE Materials SET MaterialQuantity = MaterialQuantity + ? WHERE MaterialID = ?",
                        total_quantity,
                        material_id
                    )
                    logger.info(f"SPILLAGE DELETE - RESTOCK: Adding back {float(total_quantity)} to MaterialID {material_id}")
            
            # update status for all materials
            await cursor.execute("""
                UPDATE Materials
                SET Status = CASE
                    WHEN MaterialQuantity <= 0 THEN 'Not Available'
                    WHEN (LOWER(MaterialMeasurement) = 'pcs' AND MaterialQuantity <= 10) OR
                         (LOWER(MaterialMeasurement) = 'box' AND MaterialQuantity <= 5) OR
                         (LOWER(MaterialMeasurement) = 'pack' AND MaterialQuantity <= 5) OR
                         (LOWER(MaterialMeasurement) NOT IN ('pcs', 'box', 'pack') AND MaterialQuantity <= 1)
                    THEN 'Low Stock'
                    ELSE 'Available' END,
                    LastStatusChange = GETDATE()
            """)
            
            # get new values after restock for blockchain logging
            for material_id in materials_to_restock:
                await cursor.execute(
                    "SELECT * FROM Materials WHERE MaterialID = ?", 
                    material_id
                )
                new_row = await cursor.fetchone()
                if new_row:
                    material_old_new_logs[material_id]["new"] = {
                        "MaterialName": new_row.MaterialName,
                        "MaterialQuantity": float(new_row.MaterialQuantity),
                        "MaterialMeasurement": new_row.MaterialMeasurement,
                        "DateAdded": str(new_row.DateAdded),
                        "Status": new_row.Status
                    }
                    material_old_new_logs[material_id]["restocked"] = {
                        "amount_restocked": float(materials_to_restock[material_id]),
                        "product_name": spillage_item["product_name"],
                        "quantity": spillage_item["quantity"],
                        "source": "Spillage Deleted - Restock"
                    }
            
            await conn.commit()
        # send notifs
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn, user_id)
        
        # Log to blockchain
        try:
            blockchain_user_id = await get_user_id_from_token(token)
            async with httpx.AsyncClient(timeout=10.0) as client:
                for material_id, val in material_old_new_logs.items():
                    if "new" not in val:
                        continue
                    block_payload = {
                        "action": "SPILLAGE DELETED - RESTOCK",
                        "user_id": blockchain_user_id,
                        "MaterialID": material_id,
                        "MaterialName": val["new"]["MaterialName"],
                        "MaterialQuantity": val["new"]["MaterialQuantity"],
                        "MaterialMeasurement": val["new"]["MaterialMeasurement"],
                        "DateAdded": val["new"]["DateAdded"],
                        "Status": val["new"]["Status"],
                        "deduction_details": val.get("restocked"),
                        "old_values": val.get("old"),
                        "new_values": val.get("new")
                    }
                    block_payload = convert_decimal_to_float(block_payload)
                    try:
                        resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                        text = await resp.text()
                        entry = {"material_id": material_id, "status_code": resp.status_code, "response_text": text}
                        try:
                            resp_json = resp.json()
                            entry["response_json"] = resp_json
                            entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                        except Exception:
                            entry["response_json"] = None
                        blockchain_logs.append(entry)
                    except Exception as e:
                        logger.exception("Blockchain material restock log failed for MaterialID %s: %s", material_id, e)
                        blockchain_logs.append({"material_id": material_id, "error": str(e)})
        except Exception as e:
            logger.exception("Failed to prepare/send blockchain material logs: %s", e)
        
        return {
            "message": "Materials restocked from deleted spillage successfully.",
            "affected_materials": list(materials_to_restock.keys()),
            "blockchain_logs": blockchain_logs
        }
    
    except Exception as e:
        if conn: 
            await conn.rollback()
        logger.error(f"Failed to restock materials from deleted spillage. Transaction rolled back. Error: {e}", exc_info=True)
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, 
            detail=f"Failed to restock materials from deleted spillage: {str(e)}"
        )
    finally:
        if conn:
            conn.autocommit = True
            await conn.close()