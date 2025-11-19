from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel, Field
from typing import List, Dict, Any, Optional, Union
from datetime import date
import httpx
from database import get_db_connection
import logging
import decimal
from routers.notifications import check_and_notify_low_stock, get_current_user_id

# config
logger = logging.getLogger(__name__)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="http://localhost:4000/auth/token")
router = APIRouter()

BLOCKCHAIN_URL = "http://localhost:8006/blockchain/ingredient"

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

# helper functions
def row_to_dict(row: Optional[Any]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return dict(zip([column[0] for column in row.cursor_description], row))

# threshold for stock status
thresholds = {
    "g": 50, "kg": 0.5, "ml": 100, "l": 0.5, "pcs": 10
}

# determine stock status
def get_status(amount: float, measurement: str, expiration_date: date):
    today = date.today()
    if amount <= 0:
        return "Not Available"
    if expiration_date and expiration_date <= today:
        return "Expired"
    meas_lower = (measurement or "").lower()
    if amount <= thresholds.get(meas_lower, 1):
        return "Low Stock"
    return "Available"

# unit conversion
def convert_units(amount: float, from_unit: str, to_unit: str) -> float:
    if not from_unit or not to_unit:
        raise ValueError("Both 'from_unit' and 'to_unit' must be specified.")

    from_u = from_unit.lower()
    to_u = to_unit.lower()

    if from_u == to_u:
        return amount

    conversion_factors = {
        ('g', 'kg'): 0.001,
        ('kg', 'g'): 1000,
        ('ml', 'l'): 0.001,
        ('l', 'ml'): 1000,
    }

    factor = conversion_factors.get((from_u, to_u))
    if factor is None:
        raise ValueError(f"Unsupported unit conversion from '{from_unit}' to '{to_unit}'.")

    return amount * factor

# fifo deduction from batches
async def fifo_deduct_ingredient_batches(conn, ingredient_id, amount_to_deduct: float):
    async with conn.cursor() as cursor:
        # get total available in main table
        await cursor.execute("SELECT Amount FROM Ingredients WHERE IngredientID = ?", ingredient_id)
        row = await cursor.fetchone()
        total_available = row.Amount if row else decimal.Decimal('0')
        
        deduction_amount_decimal = decimal.Decimal(str(amount_to_deduct))

        if deduction_amount_decimal > total_available:
            raise HTTPException(status_code=400, detail=f"Not enough stock for ingredient {ingredient_id}. Requested: {amount_to_deduct}, Available: {float(total_available)}")

        # get available batches
        await cursor.execute("""
            SELECT BatchID, Quantity
            FROM IngredientBatches
            WHERE IngredientID = ? AND Quantity > 0 AND Status = 'Available'
            ORDER BY BatchDate ASC
        """, ingredient_id)
        batches = await cursor.fetchall()

        if not batches:
            # if no batches, deduct directly from main table
            await cursor.execute(
                "UPDATE Ingredients SET Amount = Amount - ? WHERE IngredientID = ?",
                deduction_amount_decimal,
                ingredient_id
            )
            return

        # fifo deduction
        remaining = deduction_amount_decimal
        for batch in batches:
            if remaining <= 0:
                break
            
            batch_id = batch.BatchID
            batch_qty = batch.Quantity 

            if batch_qty >= remaining:
                new_qty = batch_qty - remaining 
                await cursor.execute(
                    "UPDATE IngredientBatches SET Quantity = ?, Status = ? WHERE BatchID = ?",
                    new_qty,
                    "Used" if new_qty == 0 else "Available",
                    batch_id
                )
                remaining = decimal.Decimal('0')
                break
            else:
                await cursor.execute(
                    "UPDATE IngredientBatches SET Quantity = 0, Status = 'Used' WHERE BatchID = ?",
                    batch_id
                )
                remaining -= batch_qty 
        if remaining > 0:
            logger.error(f"Not enough stock for ingredient {ingredient_id}.")
            deduction_amount_decimal -= remaining
        await cursor.execute(
            "UPDATE Ingredients SET Amount = Amount - ? WHERE IngredientID = ?",
            deduction_amount_decimal,
            ingredient_id
        )

# models
class IngredientCreate(BaseModel):
    IngredientName: str
    Amount: float
    Measurement: str
    BestBeforeDate: date
    ExpirationDate: date

class IngredientUpdate(BaseModel):
    IngredientName: str
    Amount: float
    Measurement: str
    BestBeforeDate: date
    ExpirationDate: date

class IngredientOut(BaseModel):
    IngredientID: int
    IngredientName: str
    Amount: float
    Measurement: str
    BestBeforeDate: date
    ExpirationDate: date
    Status: str

class AddonDetail(BaseModel):
    addonId: int = Field(..., alias='addon_id')
    addonName: str = Field(..., alias='addon_name')
    price: float
    quantity: int

class Config:
        populate_by_name = True

class SoldItem(BaseModel):
    name: str = Field(..., alias="name")
    quantity: int = Field(..., gt=0)
    addons: List[AddonDetail]

class DeductSaleRequest(BaseModel):
    cartItems: List[SoldItem]

class Config:
    allow_population_by_field_name = True

class CancelledItem(BaseModel):
    product_name: str
    quantity: int
    category: str

class CancelledAddon(BaseModel):
    addon_name: str
    quantity: int

class RestockRequest(BaseModel):
    cancelled_items: List[CancelledItem]
    cancelled_addons: Optional[List[CancelledAddon]] = []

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
            error_detail = f"Ingredients Auth service error: {e.response.status_code}"
            try: error_detail += f" - {e.response.json().get('detail', e.response.text)}"
            except: error_detail += f" - {e.response.text}"
            logger.error(error_detail)
            raise HTTPException(status_code=e.response.status_code, detail=error_detail)
        except httpx.RequestError as e:
            logger.error(f"Ingredients Auth service unavailable: {e}")
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"Ingredients Auth service unavailable: {e}")

    user_data = response.json()
    user_role = user_data.get("userRole")
    if user_role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access denied. Required role not met. User has role: '{user_role}'"
        )

# get ingredients
@router.get("/", response_model=List[IngredientOut])
async def get_all_ingredients(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "cashier"])
    conn = None
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            await cursor.execute("""
                SELECT IngredientID, IngredientName, Amount, Measurement, 
                       BestBeforeDate, ExpirationDate, Status 
                FROM Ingredients
            """)
            rows = await cursor.fetchall()
            result = []
            today = date.today()
            for row in rows:
                item = row_to_dict(row)
                computed_status = get_status(
                    item["Amount"], item["Measurement"], item["ExpirationDate"]
                )
                if computed_status == "Expired" and item.get("Status") != "Expired":
                    try:
                        await cursor.execute(
                            "UPDATE Ingredients SET Status = 'Expired', LastStatusChange = GETDATE() WHERE IngredientID = ?",
                            item["IngredientID"]
                        )
                        await conn.commit()
                        await cursor.execute("""
                            SELECT IngredientID, IngredientName, Amount, Measurement, 
                                   BestBeforeDate, ExpirationDate, Status 
                            FROM Ingredients WHERE IngredientID = ?
                        """, item["IngredientID"])
                        new_row = await cursor.fetchone()
                        if new_row:
                            item = row_to_dict(new_row)
                        else:
                            item["Status"] = "Expired"

                        try:
                            user_id = await get_current_user_id(token)
                            await check_and_notify_low_stock(conn, user_id)
                        except Exception as e:
                            logger.error(f"Notification after expiry update failed: {e}")
                    except Exception as e:
                        logger.error(f"Failed to update status to Expired for IngredientID {item.get('IngredientID')}: {e}", exc_info=True)
                        item["Status"] = "Expired"
                else:
                    item["Status"] = computed_status

                result.append(IngredientOut(**item))
            return result
    finally:
        if conn: await conn.close()

# create ingredients
@router.post("/", response_model=Union[IngredientOut, Dict], status_code=status.HTTP_201_CREATED)
async def add_ingredient(ingredient: IngredientCreate, token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff"])
    conn = None
    tx_hash_for_response: Optional[str] = None
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            await cursor.execute("SELECT 1 FROM Ingredients WHERE IngredientName COLLATE Latin1_General_CI_AS = ?", ingredient.IngredientName)
            if await cursor.fetchone():
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Ingredient name already exists.")

            status_val = get_status(ingredient.Amount, ingredient.Measurement, ingredient.ExpirationDate)
            
            # insert new ingredient
            await cursor.execute("""
                INSERT INTO Ingredients (IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status)
                VALUES (?, ?, ?, ?, ?, ?)
            """, ingredient.IngredientName, ingredient.Amount, ingredient.Measurement,
                ingredient.BestBeforeDate, ingredient.ExpirationDate, status_val)

            # get the newly created ingredient ID
            await cursor.execute("SELECT @@IDENTITY AS id;")
            new_id_row = await cursor.fetchone()
            new_ingredient_id = new_id_row.id

            # fetch and return the newly created ingredient
            await cursor.execute("""
                SELECT IngredientID, IngredientName, Amount, Measurement, 
                       BestBeforeDate, ExpirationDate, Status 
                FROM Ingredients WHERE IngredientID = ?
            """, new_ingredient_id)
            
            row = await cursor.fetchone()
            await conn.commit()

            # log to blockchain
            try:
                user_id = await get_user_id_from_token(token)
                block_payload = {
                    "action": "CREATE",
                    "user_id": user_id,
                    "IngredientID": new_ingredient_id,
                    "IngredientName": ingredient.IngredientName,
                    "Amount": float(ingredient.Amount),
                    "Measurement": ingredient.Measurement,
                    "BestBeforeDate": str(ingredient.BestBeforeDate),
                    "ExpirationDate": str(ingredient.ExpirationDate),
                    "Status": status_val,
                    "old_values": None,
                    "new_values": {
                        "IngredientName": ingredient.IngredientName,
                        "Amount": float(ingredient.Amount),
                        "Measurement": ingredient.Measurement,
                        "BestBeforeDate": str(ingredient.BestBeforeDate),
                        "ExpirationDate": str(ingredient.ExpirationDate),
                        "Status": status_val
                    }
                }
                block_payload = convert_decimal_to_float(block_payload)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(
                        BLOCKCHAIN_URL,
                        json=block_payload,
                        headers={"Authorization": f"Bearer {token}"}
                    )
                    if resp.status_code in (200, 201):
                        try:
                            resp_json = resp.json()
                            tx_hash_for_response = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx")
                        except Exception:
                            tx_hash_for_response = None
            except Exception as e:
                logger.error(f"Blockchain ingredient log failed: {str(e)}")

            # send notifs
            user_id = await get_current_user_id(token)
            await check_and_notify_low_stock(conn, user_id)
            out = IngredientOut(**row_to_dict(row))
            if tx_hash_for_response:
                return {"ingredient": out, "tx_hash": tx_hash_for_response}
            return out
    finally:
        if conn: await conn.close()
        
# update ingredients
@router.put("/{ingredient_id}", response_model=Union[IngredientOut, Dict])
async def update_ingredient(ingredient_id: int, ingredient: IngredientUpdate, token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff"])
    conn = None
    tx_hash_for_response: Optional[str] = None
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            # get old values for blockchain logging
            await cursor.execute("SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", ingredient_id)
            old_row = await cursor.fetchone()
            if not old_row:
                raise HTTPException(status_code=404, detail="Ingredient not found")
            old_values = {
                "IngredientName": old_row.IngredientName,
                "Amount": float(old_row.Amount),
                "Measurement": old_row.Measurement,
                "BestBeforeDate": str(old_row.BestBeforeDate),
                "ExpirationDate": str(old_row.ExpirationDate),
                "Status": old_row.Status
            }

            await cursor.execute("SELECT 1 FROM Ingredients WHERE IngredientID = ?", ingredient_id)
            if not await cursor.fetchone():
                raise HTTPException(status_code=404, detail="Ingredient not found")

            # duplicate check
            await cursor.execute("""
                SELECT 1 FROM Ingredients
                WHERE IngredientName COLLATE Latin1_General_CI_AS = ?
                AND IngredientID != ?
            """, ingredient.IngredientName, ingredient_id)
            if await cursor.fetchone():
                raise HTTPException(status_code=400, detail="Ingredient name already exists.")

            status_val = get_status(ingredient.Amount, ingredient.Measurement, ingredient.ExpirationDate)

            await cursor.execute("""
                UPDATE Ingredients
                SET IngredientName = ?, Amount = ?, Measurement = ?, BestBeforeDate = ?, ExpirationDate = ?, Status = ?
                WHERE IngredientID = ?
            """, ingredient.IngredientName, ingredient.Amount, ingredient.Measurement,
                ingredient.BestBeforeDate, ingredient.ExpirationDate, status_val, ingredient_id)
            
            await cursor.execute("""
                SELECT IngredientID, IngredientName, Amount, Measurement, 
                       BestBeforeDate, ExpirationDate, Status
                FROM Ingredients
                WHERE IngredientID = ?
            """, ingredient_id)
            
            row = await cursor.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Ingredient not found after update.")

            await conn.commit()

            # log to blockchain
            try:
                user_id = await get_user_id_from_token(token)
                block_payload = {
                    "action": "UPDATE",
                    "user_id": user_id,
                    "IngredientID": ingredient_id,
                    "IngredientName": ingredient.IngredientName,
                    "Amount": float(ingredient.Amount),
                    "Measurement": ingredient.Measurement,
                    "BestBeforeDate": str(ingredient.BestBeforeDate),
                    "ExpirationDate": str(ingredient.ExpirationDate),
                    "Status": status_val,
                    "old_values": old_values,
                    "new_values": {
                        "IngredientName": ingredient.IngredientName,
                        "Amount": float(ingredient.Amount),
                        "Measurement": ingredient.Measurement,
                        "BestBeforeDate": str(ingredient.BestBeforeDate),
                        "ExpirationDate": str(ingredient.ExpirationDate),
                        "Status": status_val
                    }
                }
                block_payload = convert_decimal_to_float(block_payload)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                    if resp.status_code in (200, 201):
                        try:
                            resp_json = resp.json()
                            tx_hash_for_response = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx")
                        except Exception:
                            tx_hash_for_response = None
            except Exception as e:
                logger.error(f"Blockchain ingredient log failed: {str(e)}")

            out = IngredientOut(**row_to_dict(row))
            if tx_hash_for_response:
                return {"ingredient": out, "tx_hash": tx_hash_for_response}
            return out
    finally:
        if conn: await conn.close()

# delete ingredient
@router.delete("/{ingredient_id}", response_model=Union[Dict, Dict[str, Any]], status_code=status.HTTP_200_OK)
async def delete_ingredient(ingredient_id: int, token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff"])
    conn = None
    tx_hash_for_response: Optional[str] = None
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            # get old values for blockchain logging
            await cursor.execute("SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", ingredient_id)
            old_row = await cursor.fetchone()
            if not old_row:
                raise HTTPException(status_code=404, detail="Ingredient not found")
            old_values = {
                "IngredientName": old_row.IngredientName,
                "Amount": float(old_row.Amount),
                "Measurement": old_row.Measurement,
                "BestBeforeDate": str(old_row.BestBeforeDate),
                "ExpirationDate": str(old_row.ExpirationDate),
                "Status": old_row.Status
            }

            await cursor.execute("DELETE FROM Ingredients WHERE IngredientID = ?", ingredient_id)
            await conn.commit()

            # log to blockchain
            try:
                user_id = await get_user_id_from_token(token)
                block_payload = {
                    "action": "DELETE",
                    "user_id": user_id,
                    "IngredientID": ingredient_id,
                    "IngredientName": old_row.IngredientName,
                    "Amount": float(old_row.Amount),
                    "Measurement": old_row.Measurement,
                    "BestBeforeDate": str(old_row.BestBeforeDate),
                    "ExpirationDate": str(old_row.ExpirationDate),
                    "Status": old_row.Status,
                    "old_values": old_values,
                    "new_values": None
                }
                block_payload = convert_decimal_to_float(block_payload)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                    if resp.status_code in (200, 201):
                        try:
                            resp_json = resp.json()
                            tx_hash_for_response = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx")
                        except Exception:
                            tx_hash_for_response = None
            except Exception as e:
                logger.error(f"Blockchain ingredient log failed: {str(e)}")
        
        # send notifs
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn, user_id)
        msg = "Ingredient deleted successfully"
        if tx_hash_for_response:
            return {"message": msg, "tx_hash": tx_hash_for_response}
        return {"message": msg}
    finally:
        if conn: await conn.close()

# get ingredient count
@router.get("/count")
async def get_ingredient_count(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "cashier"])
    conn = None
    try:
        conn = await get_db_connection()
        async with conn.cursor() as cursor:
            await cursor.execute("SELECT COUNT(*) as count FROM Ingredients")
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
            # Only count ingredients that are not expired
            await cursor.execute("""
                SELECT
                    SUM(CASE WHEN Status = 'Available' AND (ExpirationDate IS NULL OR ExpirationDate >= CAST(GETDATE() AS DATE)) THEN 1 ELSE 0 END) AS available_count,
                    SUM(CASE WHEN Status = 'Low Stock' AND (ExpirationDate IS NULL OR ExpirationDate >= CAST(GETDATE() AS DATE)) THEN 1 ELSE 0 END) AS low_stock_count,
                    SUM(CASE WHEN Status = 'Not Available' OR (ExpirationDate IS NOT NULL AND ExpirationDate < CAST(GETDATE() AS DATE)) THEN 1 ELSE 0 END) AS not_available_count
                FROM Ingredients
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
async def get_low_stock_ingredients(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "cashier"])
    conn = await get_db_connection()
    try:
        async with conn.cursor() as cursor:
            # fetch all ingredients, filter out expired
            await cursor.execute("""
                SELECT IngredientID, IngredientName, Amount, Status, ExpirationDate
                FROM Ingredients
                WHERE (Status = 'Low Stock' OR Status = 'Not Available')
                  AND (ExpirationDate IS NULL OR ExpirationDate >= CAST(GETDATE() AS DATE))
            """)
            rows = await cursor.fetchall()

            low_items = []
            for row in rows:
                ing_id, name, amount, status, expiration_date = row

                # get latest restock date from batches
                await cursor.execute("""
                    SELECT TOP 1 RestockDate
                    FROM IngredientBatches
                    WHERE IngredientID = ?
                    ORDER BY RestockDate DESC
                """, ing_id)
                restock_row = await cursor.fetchone()
                last_restocked = restock_row[0] if restock_row else None

                low_items.append({
                    "id": ing_id,
                    "name": name,
                    "in_stock": amount,
                    "last_restocked": last_restocked,
                    "status": "Critical" if amount <= 0 else "Low",
                    "expiration_date": expiration_date
                })

        return low_items
    finally:
        await conn.close()

# deduct ingredients from sale
@router.post("/deduct-from-sale", status_code=status.HTTP_200_OK)
async def deduct_ingredients_from_sale(
    sale_data: DeductSaleRequest, 
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "cashier", "manager"])    
    conn = None
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        conn = await get_db_connection()
        conn.autocommit = False  

        affected_ingredients = set()
        ingredient_old_new_logs = {}

        async with conn.cursor() as cursor:
            for item in sale_data.cartItems:
                # deduct main product ingredients
                await cursor.execute(
                    "SELECT r.RecipeID FROM Recipes r JOIN Products p ON r.ProductID = p.ProductID WHERE p.ProductName = ?", 
                    item.name
                )
                recipe_row = await cursor.fetchone()               
                if recipe_row:
                    recipe_id = recipe_row.RecipeID
                    await cursor.execute(
                        """
                        SELECT ri.IngredientID, ri.Amount AS RecipeAmount, ri.Measurement AS RecipeUnit, i.Measurement AS StockUnit
                        FROM RecipeIngredients ri JOIN Ingredients i ON ri.IngredientID = i.IngredientID
                        WHERE ri.RecipeID = ?
                        """, recipe_id
                    )
                    recipe_ingredients = await cursor.fetchall()
                    
                    for ing in recipe_ingredients:
                        affected_ingredients.add(ing.IngredientID)
                        # get old values before deduction for blockchain logging
                        await cursor.execute("SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", ing.IngredientID)
                        old_row = await cursor.fetchone()
                        if not old_row:
                            raise HTTPException(status_code=404, detail=f"Ingredient with ID {ing.IngredientID} not found.")
                        
                        old_values = {
                            "IngredientName": old_row.IngredientName,
                            "Amount": float(old_row.Amount),
                            "Measurement": old_row.Measurement,
                            "BestBeforeDate": str(old_row.BestBeforeDate),
                            "ExpirationDate": str(old_row.ExpirationDate),
                            "Status": old_row.Status
                        }

                        total_needed = ing.RecipeAmount * item.quantity
                        amount_to_deduct = convert_units(total_needed, ing.RecipeUnit, ing.StockUnit)
                        await fifo_deduct_ingredient_batches(conn, ing.IngredientID, amount_to_deduct)
                        logger.info(f"FIFO Deducted {amount_to_deduct:.3f} {ing.StockUnit} of IngredientID {ing.IngredientID} for {item.quantity}x {item.name}")

                        # get new values after deduction for blockchain logging
                        await cursor.execute("SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", ing.IngredientID)
                        new_row = await cursor.fetchone()
                        new_values = {
                            "IngredientName": new_row.IngredientName,
                            "Amount": float(new_row.Amount),
                            "Measurement": new_row.Measurement,
                            "BestBeforeDate": str(new_row.BestBeforeDate),
                            "ExpirationDate": str(new_row.ExpirationDate),
                            "Status": new_row.Status
                        }
                        ingredient_old_new_logs[ing.IngredientID] = (old_values, new_values, amount_to_deduct, item.name, item.quantity, "Sale")

                else:
                    logger.warning(f"No recipe for product '{item.name}'. Skipping main ingredient deduction.")

                # deduct ingredients for the add-ons
                if item.addons:
                    for addon in item.addons:
                        addon_recipe = None
                        lookup_method = None
                        
                        if addon.addonId and addon.addonId > 0:
                            await cursor.execute(
                                "SELECT AddOnID, IngredientID, Amount, Measurement FROM AddOns WHERE AddOnID = ?", 
                                addon.addonId
                            )
                            addon_recipe = await cursor.fetchone()
                            if addon_recipe:
                                lookup_method = "ID"
                        
                        if not addon_recipe:
                            await cursor.execute(
                                "SELECT AddOnID, IngredientID, Amount, Measurement FROM AddOns WHERE AddOnName = ?", 
                                addon.addonName
                            )
                            addon_recipe = await cursor.fetchone()
                            if addon_recipe:
                                lookup_method = "Name"
                        
                        if not addon_recipe:
                            logger.error(f"CRITICAL: No recipe found for addon ID '{addon.addonId}' or name '{addon.addonName}'. Skipping its deduction.")
                            continue

                        affected_ingredients.add(addon_recipe.IngredientID)
                        
                        await cursor.execute("SELECT Measurement FROM Ingredients WHERE IngredientID = ?", addon_recipe.IngredientID)
                        stock_unit_row = await cursor.fetchone()
                        if not stock_unit_row:
                             logger.warning(f"IngredientID {addon_recipe.IngredientID} for addon '{addon.addonName}' not found in inventory.")
                             continue
                        
                        stock_unit = stock_unit_row.Measurement                       
                        total_addon_quantity_needed = item.quantity * addon.quantity
                        total_ingredient_amount_needed = addon_recipe.Amount * total_addon_quantity_needed
                        amount_to_deduct = convert_units(total_ingredient_amount_needed, addon_recipe.Measurement, stock_unit)
                        
                        await fifo_deduct_ingredient_batches(conn, addon_recipe.IngredientID, amount_to_deduct)
                        logger.info(f"FIFO Deducted {amount_to_deduct:.3f} {stock_unit} of IngredientID {addon_recipe.IngredientID} for {total_addon_quantity_needed}x addon '{addon.addonName}' (looked up by {lookup_method})")

            # only update the status of affected ingredients
            if affected_ingredients:
                placeholders = ', '.join(['?'] * len(affected_ingredients))
                
                update_query = f"""
                UPDATE Ingredients 
                SET 
                    Status = CASE
                        WHEN Amount <= 0 THEN 'Not Available'
                        WHEN (LOWER(Measurement) = 'g' AND Amount <= 50) 
                            OR (LOWER(Measurement) = 'kg' AND Amount <= 0.5) 
                            OR (LOWER(Measurement) = 'ml' AND Amount <= 100) 
                            OR (LOWER(Measurement) = 'l' AND Amount <= 0.5) 
                            OR (LOWER(Measurement) = 'pcs' AND Amount <= 10)
                        THEN 'Low Stock' 
                        ELSE 'Available' 
                    END,
                    LastStatusChange = GETDATE()
                WHERE IngredientID IN ({placeholders})
                """
                await cursor.execute(update_query, *list(affected_ingredients))

            await conn.commit()           
            
            # send notifs 
            user_id = await get_current_user_id(token)
            await check_and_notify_low_stock(conn, user_id)

            # log to blockchain
            async with httpx.AsyncClient(timeout=10.0) as client:
                for ing_id, (old_values, new_values, amount_deducted, product_name, qty, source) in ingredient_old_new_logs.items():
                    try:
                        blockchain_user_id = await get_user_id_from_token(token)
                        block_payload = {
                            "action": "POS DEDUCTION",
                            "user_id": blockchain_user_id,
                            "IngredientID": ing_id,
                            "IngredientName": new_values["IngredientName"],
                            "Amount": new_values["Amount"],
                            "Measurement": new_values["Measurement"],
                            "BestBeforeDate": new_values["BestBeforeDate"],
                            "ExpirationDate": new_values["ExpirationDate"],
                            "Status": new_values["Status"],
                            "deduction_details": {
                                "product_name": product_name,
                                "quantity_deducted": qty,
                                "amount_deducted": amount_deducted,
                                "source": source
                            },
                            "old_values": old_values,
                            "new_values": new_values
                        }
                        block_payload = convert_decimal_to_float(block_payload)

                        resp = await client.post(
                            BLOCKCHAIN_URL,
                            json=block_payload,
                            headers={"Authorization": f"Bearer {token}"}
                        )

                        entry = {
                            "ingredient_id": ing_id,
                            "status_code": resp.status_code,
                            "response_text": await resp.text()
                        }
                        try:
                            resp_json = resp.json()
                            entry["response_json"] = resp_json
                            entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                        except Exception:
                            entry["response_json"] = None
                        blockchain_logs.append(entry)

                        # log unexpected status
                        if resp.status_code not in (200, 201):
                            logger.warning("Blockchain POST returned %s for IngredientID %s: %s", resp.status_code, ing_id, entry["response_text"])

                    except Exception as e:
                        logger.exception("Blockchain ingredient log failed for IngredientID %s: %s", ing_id, e)
                        blockchain_logs.append({
                            "ingredient_id": ing_id,
                            "error": str(e)
                        })
            
            return {"message": "Inventory deducted and notifications checked.", "blockchain_logs": blockchain_logs}
    except Exception as e:
        if conn: await conn.rollback()
        logger.error(f"Failed to deduct from sale. Transaction rolled back. Error: {e}", exc_info=True)
        if isinstance(e, HTTPException): raise e
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="An internal error occurred while updating inventory.")
    finally:
        if conn:
            conn.autocommit = True
            await conn.close()

# restock from cancelled order
@router.post("/restock-from-cancelled-order", status_code=status.HTTP_200_OK, summary="Restock ingredients from a list of cancelled products and addons")
async def restock_from_cancelled_order(
    request: RestockRequest, 
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "manager", "staff", "cashier"])
    conn = None
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        conn = await get_db_connection()
        
        ingredients_to_restock = {}
        ingredient_old_new_logs = {}

        async with conn.cursor() as cursor:
            all_affected_ids = set()

            # get all affected ingredients
            for item in request.cancelled_items:
                await cursor.execute("""
                    SELECT r.RecipeID 
                    FROM Recipes r
                    JOIN Products p ON r.ProductID = p.ProductID
                    WHERE p.ProductName = ? AND p.ProductCategory = ?
                """, (item.product_name, item.category))
                recipe_row = await cursor.fetchone()

                if not recipe_row:
                    logger.warning(f"No recipe for '{item.product_name}' in category '{item.category}'. Skipping.")
                    continue
                
                recipe_id = recipe_row.RecipeID
                
                await cursor.execute("""
                    SELECT ri.IngredientID, ri.Amount AS RecipeAmount, ri.Measurement AS RecipeUnit,
                           i.Measurement AS StockUnit
                    FROM RecipeIngredients ri
                    JOIN Ingredients i ON ri.IngredientID = i.IngredientID
                    WHERE ri.RecipeID = ?
                """, recipe_id)
                recipe_ingredients = await cursor.fetchall()
                
                for ing in recipe_ingredients:
                    total_to_add_in_recipe_units = ing.RecipeAmount * item.quantity
                    amount_to_add_back = convert_units(
                        amount=total_to_add_in_recipe_units,
                        from_unit=ing.RecipeUnit,
                        to_unit=ing.StockUnit
                    )
                    ingredients_to_restock[ing.IngredientID] = ingredients_to_restock.get(ing.IngredientID, 0) + amount_to_add_back
                    all_affected_ids.add(ing.IngredientID)
            
            # get all affected addons
            if request.cancelled_addons:
                for addon in request.cancelled_addons:
                    # find the add-on recipe
                    await cursor.execute("""
                        SELECT a.IngredientID, a.Amount AS RecipeAmount, a.Measurement AS RecipeUnit, 
                               i.Measurement AS StockUnit
                        FROM AddOns a
                        JOIN Ingredients i ON a.IngredientID = i.IngredientID
                        WHERE a.AddonName = ?
                    """, addon.addon_name)
                    addon_recipe = await cursor.fetchone()

                    if not addon_recipe:
                        logger.warning(f"No recipe found for addon '{addon.addon_name}'. Skipping restock.")
                        continue

                    # calculate total amount to add back
                    total_to_add_in_recipe_units = addon_recipe.RecipeAmount * addon.quantity
                    amount_to_add_back = convert_units(
                        amount=total_to_add_in_recipe_units,
                        from_unit=addon_recipe.RecipeUnit,
                        to_unit=addon_recipe.StockUnit
                    )

                    # add amount to restock dict
                    ing_id = addon_recipe.IngredientID
                    ingredients_to_restock[ing_id] = ingredients_to_restock.get(ing_id, 0) + amount_to_add_back
                    all_affected_ids.add(ing_id)
            
            # get old values for blockchain logging
            old_values_by_id = {}
            for ing_id in all_affected_ids:
                await cursor.execute("SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", ing_id)
                old_row = await cursor.fetchone()
                if old_row:
                    old_values_by_id[ing_id] = {
                        "IngredientName": old_row.IngredientName,
                        "Amount": float(old_row.Amount),
                        "Measurement": old_row.Measurement,
                        "BestBeforeDate": str(old_row.BestBeforeDate),
                        "ExpirationDate": str(old_row.ExpirationDate),
                        "Status": old_row.Status
                    }

            # update ingredient amount
            if ingredients_to_restock:
                for ingredient_id, total_amount in ingredients_to_restock.items():
                    await cursor.execute(
                        "UPDATE Ingredients SET Amount = Amount + ? WHERE IngredientID = ?",
                        total_amount,
                        ingredient_id
                    )
                    logger.info(f"Adding back {total_amount:.3f} to IngredientID {ingredient_id}")

            await cursor.execute("""
                UPDATE Ingredients SET Status = CASE
                WHEN Amount <= 0 THEN 'Not Available'
                WHEN (LOWER(Measurement) = 'g' AND Amount <= 50) OR (LOWER(Measurement) = 'kg' AND Amount <= 0.5) OR
                    (LOWER(Measurement) = 'ml' AND Amount <= 100) OR (LOWER(Measurement) = 'l' AND Amount <= 0.5) OR
                    (LOWER(Measurement) NOT IN ('g', 'kg', 'ml', 'l') AND Amount <= 1)
                THEN 'Low Stock' ELSE 'Available' END,
                LastStatusChange = GETDATE()
            """)

            # get new values for blockchain logging 
            for ingredient_id in ingredients_to_restock:
                await cursor.execute("SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", ingredient_id)
                new_row = await cursor.fetchone()
                if new_row:
                    new_values = {
                        "IngredientName": new_row.IngredientName,
                        "Amount": float(new_row.Amount),
                        "Measurement": new_row.Measurement,
                        "BestBeforeDate": str(new_row.BestBeforeDate),
                        "ExpirationDate": str(new_row.ExpirationDate),
                        "Status": new_row.Status
                    }
                    ingredient_old_new_logs[ingredient_id] = (old_values_by_id.get(ingredient_id), new_values, ingredients_to_restock[ingredient_id])

            await conn.commit()
        # send notifs
        user_id = await get_current_user_id(token)
        await check_and_notify_low_stock(conn, user_id)

        # log to blockchain
        async with httpx.AsyncClient(timeout=10.0) as client:
            for ing_id, (old_values, new_values, amount_restocked) in ingredient_old_new_logs.items():
                try:
                    blockchain_user_id = await get_user_id_from_token(token)
                    block_payload = {
                        "action": "ORDER CANCELLED",
                        "user_id": blockchain_user_id,
                        "IngredientID": ing_id,
                        "IngredientName": new_values["IngredientName"],
                        "Amount": new_values["Amount"],
                        "Measurement": new_values["Measurement"],
                        "BestBeforeDate": new_values["BestBeforeDate"],
                        "ExpirationDate": new_values["ExpirationDate"],
                        "Status": new_values["Status"],
                        "deduction_details": {
                            "amount_restocked": amount_restocked,
                            "source": "Cancelled Order"
                        },
                        "old_values": old_values,
                        "new_values": new_values
                    }
                    block_payload = convert_decimal_to_float(block_payload)

                    resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                    entry = {
                        "ingredient_id": ing_id,
                        "status_code": resp.status_code,
                        "response_text": await resp.text()
                    }
                    try:
                        resp_json = resp.json()
                        entry["response_json"] = resp_json
                        entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                    except Exception:
                        entry["response_json"] = None
                    blockchain_logs.append(entry)

                    if resp.status_code not in (200, 201):
                        logger.warning("Blockchain POST returned %s for IngredientID %s: %s", resp.status_code, ing_id, entry["response_text"])
                except Exception as e:
                    logger.exception("Blockchain ingredient log failed for IngredientID %s: %s", ing_id, e)
                    blockchain_logs.append({"ingredient_id": ing_id, "error": str(e)})

        return {"message": "Ingredients and addons stock successfully updated from cancelled order.", "blockchain_logs": blockchain_logs}

    except ValueError as e:
        if conn: await conn.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        if conn: await conn.rollback()
        logger.error(f"Failed to restock. Transaction rolled back. Error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="An internal error occurred while restocking.")
    finally:
        if conn: await conn.close()

# deduct ingredients from spillage/waste
@router.post("/deduct-from-spillage", status_code=status.HTTP_200_OK)
async def deduct_ingredients_from_spillage(
    spillage_data: DeductSpillageRequest, 
    token: str = Depends(oauth2_scheme)
):
    await validate_token_and_roles(token, ["admin", "cashier", "manager", "staff"])    
    conn = None
    blockchain_logs: List[Dict[str, Any]] = []
    try:
        conn = await get_db_connection()
        conn.autocommit = False  

        affected_ingredients = set()
        ingredient_old_new_logs = {}

        async with conn.cursor() as cursor:
            item = spillage_data.spillage_item
            
            # find recipe for the product based on name and category
            await cursor.execute(
                """
                SELECT r.RecipeID 
                FROM Recipes r 
                JOIN Products p ON r.ProductID = p.ProductID 
                WHERE p.ProductName = ? AND p.ProductCategory = ?
                """, 
                item.product_name,
                item.category
            )
            recipe_row = await cursor.fetchone()
            
            if not recipe_row:
                logger.warning(f"No recipe found for product '{item.product_name}' in category '{item.category}'. No ingredients deducted.")
                return {"message": "No recipe found for this product. No ingredients deducted."}
            
            recipe_id = recipe_row.RecipeID
            
            # get all ingredients for the recipe
            await cursor.execute(
                """
                SELECT ri.IngredientID, ri.Amount AS RecipeAmount, ri.Measurement AS RecipeUnit, 
                       i.Measurement AS StockUnit
                FROM RecipeIngredients ri 
                JOIN Ingredients i ON ri.IngredientID = i.IngredientID
                WHERE ri.RecipeID = ?
                """, 
                recipe_id
            )
            recipe_ingredients = await cursor.fetchall()
            
            if not recipe_ingredients:
                logger.warning(f"Recipe found but no ingredients defined for '{item.product_name}'.")
                return {"message": "No ingredients found in recipe."}
            
            # deduct each ingredient using FIFO
            for ing in recipe_ingredients:
                affected_ingredients.add(ing.IngredientID)

                # get old values before deduction for blockchain logging
                await cursor.execute("SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", ing.IngredientID)
                old_row = await cursor.fetchone()
                if not old_row:
                    raise HTTPException(status_code=404, detail=f"Ingredient with ID {ing.IngredientID} not found.")
                old_values = {
                    "IngredientName": old_row.IngredientName,
                    "Amount": float(old_row.Amount),
                    "Measurement": old_row.Measurement,
                    "BestBeforeDate": str(old_row.BestBeforeDate),
                    "ExpirationDate": str(old_row.ExpirationDate),
                    "Status": old_row.Status
                }
                total_needed = ing.RecipeAmount * item.quantity
                amount_to_deduct = convert_units(total_needed, ing.RecipeUnit, ing.StockUnit)
                await fifo_deduct_ingredient_batches(conn, ing.IngredientID, amount_to_deduct)
                logger.info(f"SPILLAGE: FIFO Deducted {amount_to_deduct:.3f} {ing.StockUnit} of IngredientID {ing.IngredientID} for {item.quantity}x {item.product_name}")

                # get new values after deduction for blockchain logging
                await cursor.execute("SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", ing.IngredientID)
                new_row = await cursor.fetchone()
                new_values = {
                    "IngredientName": new_row.IngredientName,
                    "Amount": float(new_row.Amount),
                    "Measurement": new_row.Measurement,
                    "BestBeforeDate": str(new_row.BestBeforeDate),
                    "ExpirationDate": str(new_row.ExpirationDate),
                    "Status": new_row.Status
                }
                ingredient_old_new_logs[ing.IngredientID] = (old_values, new_values, amount_to_deduct, item.product_name, item.quantity, "Spillage")

                total_needed = ing.RecipeAmount * item.quantity
                amount_to_deduct = convert_units(total_needed, ing.RecipeUnit, ing.StockUnit)
                await fifo_deduct_ingredient_batches(conn, ing.IngredientID, amount_to_deduct)
                logger.info(f"SPILLAGE: FIFO Deducted {amount_to_deduct:.3f} {ing.StockUnit} of IngredientID {ing.IngredientID} for {item.quantity}x {item.product_name}")

            # update status for all ingredients
            await cursor.execute(
                """
                UPDATE Ingredients SET Status = CASE
                    WHEN Amount <= 0 THEN 'Not Available'
                    WHEN (LOWER(Measurement) = 'g' AND Amount <= 50) OR 
                         (LOWER(Measurement) = 'kg' AND Amount <= 0.5) OR
                         (LOWER(Measurement) = 'ml' AND Amount <= 100) OR 
                         (LOWER(Measurement) = 'l' AND Amount <= 0.5) OR
                         (LOWER(Measurement) NOT IN ('g', 'kg', 'ml', 'l') AND Amount <= 1)
                    THEN 'Low Stock' 
                    ELSE 'Available' 
                END,
                LastStatusChange = GETDATE()
                """
            )            
            await conn.commit()           

            # send notifs
            user_id = await get_current_user_id(token)
            await check_and_notify_low_stock(conn, user_id)

            # log to blockchain
            async with httpx.AsyncClient(timeout=10.0) as client:
                for ing_id, (old_values, new_values, amount_deducted, product_name, qty, source) in ingredient_old_new_logs.items():
                    try:
                        blockchain_user_id = await get_user_id_from_token(token)
                        block_payload = {
                            "action": "SPILLAGE",
                            "user_id": blockchain_user_id,
                            "IngredientID": ing_id,
                            "IngredientName": new_values["IngredientName"],
                            "Amount": new_values["Amount"],
                            "Measurement": new_values["Measurement"],
                            "BestBeforeDate": new_values["BestBeforeDate"],
                            "ExpirationDate": new_values["ExpirationDate"],
                            "Status": new_values["Status"],
                            "deduction_details": {
                                "product_name": product_name,
                                "quantity_deducted": qty,
                                "amount_deducted": amount_deducted,
                                "source": source
                            },
                            "old_values": old_values,
                            "new_values": new_values
                        }
                        block_payload = convert_decimal_to_float(block_payload)

                        resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                        entry = {
                            "ingredient_id": ing_id,
                            "status_code": resp.status_code,
                            "response_text": await resp.text()
                        }
                        try:
                            resp_json = resp.json()
                            entry["response_json"] = resp_json
                            entry["tx_hash"] = resp_json.get("tx_hash") or resp_json.get("txHash") or resp_json.get("tx") or resp_json.get("block_hash")
                        except Exception:
                            entry["response_json"] = None
                        blockchain_logs.append(entry)

                        if resp.status_code not in (200, 201):
                            logger.warning("Blockchain POST returned %s for IngredientID %s: %s", resp.status_code, ing_id, entry["response_text"])
                    except Exception as e:
                        logger.exception("Blockchain ingredient log failed for IngredientID %s: %s", ing_id, e)
                        blockchain_logs.append({"ingredient_id": ing_id, "error": str(e)})
            
            return {
                "message": "Ingredients deducted from spillage successfully.",
                "affected_ingredients": list(affected_ingredients),
                "blockchain_logs": blockchain_logs
            }
            
    except Exception as e:
        if conn: await conn.rollback()
        logger.error(f"Failed to deduct ingredients from spillage. Transaction rolled back. Error: {e}", exc_info=True)
        if isinstance(e, HTTPException): 
            raise e
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, 
            detail=f"An internal error occurred while deducting ingredients from spillage: {str(e)}"
        )
    finally:
        if conn:
            conn.autocommit = True
            await conn.close()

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
        conn.autocommit = False  

        affected_ingredients = set()
        ingredient_old_new_logs = {}

        async with conn.cursor() as cursor:
            old_item = spillage_edit_data.old_spillage
            await cursor.execute("""
                SELECT r.RecipeID 
                FROM Recipes r
                JOIN Products p ON r.ProductID = p.ProductID
                WHERE p.ProductName = ? AND p.ProductCategory = ?
            """, old_item.product_name, old_item.category)
            old_recipe_row = await cursor.fetchone()
            
            if old_recipe_row:
                old_recipe_id = old_recipe_row.RecipeID
                
                # get all ingredients for the old recipe
                await cursor.execute("""
                    SELECT ri.IngredientID, ri.Amount AS RecipeAmount, ri.Measurement AS RecipeUnit, 
                           i.Measurement AS StockUnit
                    FROM RecipeIngredients ri 
                    JOIN Ingredients i ON ri.IngredientID = i.IngredientID
                    WHERE ri.RecipeID = ?
                """, old_recipe_id)
                old_recipe_ingredients = await cursor.fetchall()
                
                # restock each ingredient
                for ing in old_recipe_ingredients:
                    affected_ingredients.add(ing.IngredientID)
                    
                    # get old values before restock for blockchain logging
                    await cursor.execute("SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", ing.IngredientID)
                    old_row = await cursor.fetchone()
                    if not old_row:
                        continue
                    old_values = {
                        "IngredientName": old_row.IngredientName,
                        "Amount": float(old_row.Amount),
                        "Measurement": old_row.Measurement,
                        "BestBeforeDate": str(old_row.BestBeforeDate),
                        "ExpirationDate": str(old_row.ExpirationDate),
                        "Status": old_row.Status
                    }
                    
                    total_to_add_back = ing.RecipeAmount * old_item.quantity
                    amount_to_add_back = convert_units(total_to_add_back, ing.RecipeUnit, ing.StockUnit)
                    
                    await cursor.execute(
                        "UPDATE Ingredients SET Amount = Amount + ? WHERE IngredientID = ?",
                        amount_to_add_back,
                        ing.IngredientID
                    )
                    logger.info(f"SPILLAGE EDIT - RESTOCK: Added back {amount_to_add_back:.3f} {ing.StockUnit} of IngredientID {ing.IngredientID} from old spillage {old_item.quantity}x {old_item.product_name}")
                    
                    # get new values after restock for blockchain logging
                    await cursor.execute("SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", ing.IngredientID)
                    new_row = await cursor.fetchone()
                    new_values = {
                        "IngredientName": new_row.IngredientName,
                        "Amount": float(new_row.Amount),
                        "Measurement": new_row.Measurement,
                        "BestBeforeDate": str(new_row.BestBeforeDate),
                        "ExpirationDate": str(new_row.ExpirationDate),
                        "Status": new_row.Status
                    }
                    
                    if ing.IngredientID not in ingredient_old_new_logs:
                        ingredient_old_new_logs[ing.IngredientID] = {
                            "restock": {
                                "old_values": old_values,
                                "new_values": new_values,
                                "amount_restocked": amount_to_add_back,
                                "product_name": old_item.product_name,
                                "quantity": old_item.quantity,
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
                logger.warning(f"No recipe found for new product '{new_item.product_name}' in category '{new_item.category}'.")
            else:
                new_recipe_id = new_recipe_row.RecipeID
                
                # get all ingredients for the new recipe
                await cursor.execute("""
                    SELECT ri.IngredientID, ri.Amount AS RecipeAmount, ri.Measurement AS RecipeUnit, 
                           i.Measurement AS StockUnit
                    FROM RecipeIngredients ri 
                    JOIN Ingredients i ON ri.IngredientID = i.IngredientID
                    WHERE ri.RecipeID = ?
                """, new_recipe_id)
                new_recipe_ingredients = await cursor.fetchall()
                
                # deduct each ingredient using FIFO
                for ing in new_recipe_ingredients:
                    affected_ingredients.add(ing.IngredientID)
                    
                    # get old values before deduction for blockchain logging
                    await cursor.execute("SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", ing.IngredientID)
                    old_row = await cursor.fetchone()
                    if not old_row:
                        raise HTTPException(status_code=404, detail=f"Ingredient with ID {ing.IngredientID} not found.")
                    deduct_old_values = {
                        "IngredientName": old_row.IngredientName,
                        "Amount": float(old_row.Amount),
                        "Measurement": old_row.Measurement,
                        "BestBeforeDate": str(old_row.BestBeforeDate),
                        "ExpirationDate": str(old_row.ExpirationDate),
                        "Status": old_row.Status
                    }
                    
                    total_needed = ing.RecipeAmount * new_item.quantity
                    amount_to_deduct = convert_units(total_needed, ing.RecipeUnit, ing.StockUnit)
                    await fifo_deduct_ingredient_batches(conn, ing.IngredientID, amount_to_deduct)
                    logger.info(f"SPILLAGE EDIT - DEDUCT: FIFO Deducted {amount_to_deduct:.3f} {ing.StockUnit} of IngredientID {ing.IngredientID} for new spillage {new_item.quantity}x {new_item.product_name}")
                    
                    # get new values after deduction for blockchain logging
                    await cursor.execute("SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", ing.IngredientID)
                    new_row = await cursor.fetchone()
                    deduct_new_values = {
                        "IngredientName": new_row.IngredientName,
                        "Amount": float(new_row.Amount),
                        "Measurement": new_row.Measurement,
                        "BestBeforeDate": str(new_row.BestBeforeDate),
                        "ExpirationDate": str(new_row.ExpirationDate),
                        "Status": new_row.Status
                    }
                    
                    if ing.IngredientID not in ingredient_old_new_logs:
                        ingredient_old_new_logs[ing.IngredientID] = {}
                    
                    ingredient_old_new_logs[ing.IngredientID]["deduct"] = {
                        "old_values": deduct_old_values,
                        "new_values": deduct_new_values,
                        "amount_deducted": amount_to_deduct,
                        "product_name": new_item.product_name,
                        "quantity": new_item.quantity,
                        "source": "Spillage Edit - Deduct"
                    }

            # update status for all affected ingredients
            if affected_ingredients:
                placeholders = ', '.join(['?'] * len(affected_ingredients))
                update_query = f"""
                UPDATE Ingredients 
                SET 
                    Status = CASE
                        WHEN Amount <= 0 THEN 'Not Available'
                        WHEN (LOWER(Measurement) = 'g' AND Amount <= 50) 
                            OR (LOWER(Measurement) = 'kg' AND Amount <= 0.5) 
                            OR (LOWER(Measurement) = 'ml' AND Amount <= 100) 
                            OR (LOWER(Measurement) = 'l' AND Amount <= 0.5) 
                            OR (LOWER(Measurement) = 'pcs' AND Amount <= 10)
                        THEN 'Low Stock' 
                        ELSE 'Available' 
                    END,
                    LastStatusChange = GETDATE()
                WHERE IngredientID IN ({placeholders})
                """
                await cursor.execute(update_query, *list(affected_ingredients))

            await conn.commit()           
            
            # send notifs
            user_id = await get_current_user_id(token)
            await check_and_notify_low_stock(conn, user_id)

            # log to blockchain
            async with httpx.AsyncClient(timeout=10.0) as client:
                for ing_id, logs in ingredient_old_new_logs.items():
                    try:
                        blockchain_user_id = await get_user_id_from_token(token)
                        
                        # log restock if exists
                        if "restock" in logs:
                            restock_log = logs["restock"]
                            block_payload = {
                                "action": "SPILLAGE EDIT - RESTOCK",
                                "user_id": blockchain_user_id,
                                "IngredientID": ing_id,
                                "IngredientName": restock_log["new_values"]["IngredientName"],
                                "Amount": restock_log["new_values"]["Amount"],
                                "Measurement": restock_log["new_values"]["Measurement"],
                                "BestBeforeDate": restock_log["new_values"]["BestBeforeDate"],
                                "ExpirationDate": restock_log["new_values"]["ExpirationDate"],
                                "Status": restock_log["new_values"]["Status"],
                                "deduction_details": {
                                    "product_name": restock_log["product_name"],
                                    "quantity_restocked": restock_log["quantity"],
                                    "amount_restocked": restock_log["amount_restocked"],
                                    "source": restock_log["source"]
                                },
                                "old_values": restock_log["old_values"],
                                "new_values": restock_log["new_values"]
                            }
                            block_payload = convert_decimal_to_float(block_payload)
                            resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                            entry = {"ingredient_id": ing_id, "action": "SPILLAGE EDIT - RESTOCK", "status_code": resp.status_code, "response_text": await resp.text()}
                            try:
                                entry["response_json"] = resp.json()
                                entry["tx_hash"] = entry["response_json"].get("tx_hash") or entry["response_json"].get("txHash") or entry["response_json"].get("tx")
                            except Exception:
                                entry["response_json"] = None
                            blockchain_logs.append(entry)

                        # log deduct if exists
                        if "deduct" in logs:
                            deduct_log = logs["deduct"]
                            block_payload = {
                                "action": "SPILLAGE EDIT - DEDUCT",
                                "user_id": blockchain_user_id,
                                "IngredientID": ing_id,
                                "IngredientName": deduct_log["new_values"]["IngredientName"],
                                "Amount": deduct_log["new_values"]["Amount"],
                                "Measurement": deduct_log["new_values"]["Measurement"],
                                "BestBeforeDate": deduct_log["new_values"]["BestBeforeDate"],
                                "ExpirationDate": deduct_log["new_values"]["ExpirationDate"],
                                "Status": deduct_log["new_values"]["Status"],
                                "deduction_details": {
                                    "product_name": deduct_log["product_name"],
                                    "quantity_deducted": deduct_log["quantity"],
                                    "amount_deducted": deduct_log["amount_deducted"],
                                    "source": deduct_log["source"]
                                },
                                "old_values": deduct_log["old_values"],
                                "new_values": deduct_log["new_values"]
                            }
                            block_payload = convert_decimal_to_float(block_payload)
                            resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                            entry = {"ingredient_id": ing_id, "action": "SPILLAGE EDIT - DEDUCT", "status_code": resp.status_code, "response_text": await resp.text()}
                            try:
                                entry["response_json"] = resp.json()
                                entry["tx_hash"] = entry["response_json"].get("tx_hash") or entry["response_json"].get("txHash") or entry["response_json"].get("tx")
                            except Exception:
                                entry["response_json"] = None
                            blockchain_logs.append(entry)

                    except Exception as e:
                        logger.exception("Blockchain ingredient log failed for IngredientID %s: %s", ing_id, e)
                        blockchain_logs.append({"ingredient_id": ing_id, "error": str(e)})
            
            return {
                "message": "Ingredients restocked from old spillage and deducted for new spillage successfully.",
                "affected_ingredients": list(affected_ingredients),
                "blockchain_logs": blockchain_logs
            }
            
    except Exception as e:
        if conn: await conn.rollback()
        logger.error(f"Failed to restock and deduct ingredients from spillage edit. Transaction rolled back. Error: {e}", exc_info=True)
        if isinstance(e, HTTPException): 
            raise e
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, 
            detail=f"An internal error occurred while processing spillage edit: {str(e)}"
        )
    finally:
        if conn:
            conn.autocommit = True
            await conn.close()

# restock from deleted spillage
@router.post("/restock-from-deleted-spillage", status_code=status.HTTP_200_OK)
async def restock_ingredients_from_deleted_spillage(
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

        affected_ingredients = set()
        ingredient_old_new_logs = {}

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
                logger.warning(f"No recipe found for product '{spillage_item['product_name']}' in category '{spillage_item['category']}'. No ingredients restocked.")
                return {"message": "No recipe found for this product. No ingredients restocked."}
            
            recipe_id = recipe_row.RecipeID
            
            # get all ingredients for the recipe
            await cursor.execute("""
                SELECT ri.IngredientID, ri.Amount AS RecipeAmount, ri.Measurement AS RecipeUnit, 
                       i.Measurement AS StockUnit
                FROM RecipeIngredients ri 
                JOIN Ingredients i ON ri.IngredientID = i.IngredientID
                WHERE ri.RecipeID = ?
            """, recipe_id)
            recipe_ingredients = await cursor.fetchall()
            
            if not recipe_ingredients:
                logger.warning(f"Recipe found but no ingredients defined for '{spillage_item['product_name']}'.")
                return {"message": "No ingredients found in recipe."}
            
            # restock each ingredient
            for ing in recipe_ingredients:
                affected_ingredients.add(ing.IngredientID)
                
                # get old values before restock for blockchain logging
                await cursor.execute(
                    "SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", 
                    ing.IngredientID
                )
                old_row = await cursor.fetchone()
                if not old_row:
                    logger.warning(f"Ingredient with ID {ing.IngredientID} not found. Skipping.")
                    continue
                
                old_values = {
                    "IngredientName": old_row.IngredientName,
                    "Amount": float(old_row.Amount),
                    "Measurement": old_row.Measurement,
                    "BestBeforeDate": str(old_row.BestBeforeDate),
                    "ExpirationDate": str(old_row.ExpirationDate),
                    "Status": old_row.Status
                }
                
                # calculate amount to add back
                total_to_add_back = ing.RecipeAmount * spillage_item["quantity"]
                amount_to_add_back = convert_units(total_to_add_back, ing.RecipeUnit, ing.StockUnit)
                
                # restock the ingredient
                await cursor.execute(
                    "UPDATE Ingredients SET Amount = Amount + ? WHERE IngredientID = ?",
                    amount_to_add_back,
                    ing.IngredientID
                )
                
                logger.info(f"SPILLAGE DELETE - RESTOCK: Added back {amount_to_add_back:.3f} {ing.StockUnit} of IngredientID {ing.IngredientID} from deleted spillage {spillage_item['quantity']}x {spillage_item['product_name']}")
                
                # get new values after restock for blockchain logging
                await cursor.execute(
                    "SELECT IngredientName, Amount, Measurement, BestBeforeDate, ExpirationDate, Status FROM Ingredients WHERE IngredientID = ?", 
                    ing.IngredientID
                )
                new_row = await cursor.fetchone()
                new_values = {
                    "IngredientName": new_row.IngredientName,
                    "Amount": float(new_row.Amount),
                    "Measurement": new_row.Measurement,
                    "BestBeforeDate": str(new_row.BestBeforeDate),
                    "ExpirationDate": str(new_row.ExpirationDate),
                    "Status": new_row.Status
                }
                
                ingredient_old_new_logs[ing.IngredientID] = {
                    "old_values": old_values,
                    "new_values": new_values,
                    "amount_restocked": amount_to_add_back,
                    "product_name": spillage_item["product_name"],
                    "quantity": spillage_item["quantity"],
                    "source": "Spillage Deleted - Restock"
                }

            # update status for all affected ingredients
            if affected_ingredients:
                placeholders = ', '.join(['?'] * len(affected_ingredients))
                update_query = f"""
                UPDATE Ingredients 
                SET 
                    Status = CASE
                        WHEN Amount <= 0 THEN 'Not Available'
                        WHEN (LOWER(Measurement) = 'g' AND Amount <= 50) 
                            OR (LOWER(Measurement) = 'kg' AND Amount <= 0.5) 
                            OR (LOWER(Measurement) = 'ml' AND Amount <= 100) 
                            OR (LOWER(Measurement) = 'l' AND Amount <= 0.5) 
                            OR (LOWER(Measurement) = 'pcs' AND Amount <= 10)
                        THEN 'Low Stock' 
                        ELSE 'Available' 
                    END,
                    LastStatusChange = GETDATE()
                WHERE IngredientID IN ({placeholders})
                """
                await cursor.execute(update_query, *list(affected_ingredients))

            await conn.commit()           
            
            # send notifs
            user_id = await get_current_user_id(token)
            await check_and_notify_low_stock(conn, user_id)

            # log to blockchain
            async with httpx.AsyncClient(timeout=10.0) as client:
                for ing_id, log_data in ingredient_old_new_logs.items():
                    try:
                        blockchain_user_id = await get_user_id_from_token(token)
                        block_payload = {
                            "action": "SPILLAGE DELETED - RESTOCK",
                            "user_id": blockchain_user_id,
                            "IngredientID": ing_id,
                            "IngredientName": log_data["new_values"]["IngredientName"],
                            "Amount": log_data["new_values"]["Amount"],
                            "Measurement": log_data["new_values"]["Measurement"],
                            "BestBeforeDate": log_data["new_values"]["BestBeforeDate"],
                            "ExpirationDate": log_data["new_values"]["ExpirationDate"],
                            "Status": log_data["new_values"]["Status"],
                            "deduction_details": {
                                "product_name": log_data["product_name"],
                                "quantity_restocked": log_data["quantity"],
                                "amount_restocked": log_data["amount_restocked"],
                                "source": log_data["source"]
                            },
                            "old_values": log_data["old_values"],
                            "new_values": log_data["new_values"]
                        }
                        block_payload = convert_decimal_to_float(block_payload)

                        resp = await client.post(BLOCKCHAIN_URL, json=block_payload, headers={"Authorization": f"Bearer {token}"})
                        entry = {"ingredient_id": ing_id, "status_code": resp.status_code, "response_text": await resp.text()}
                        try:
                            entry["response_json"] = resp.json()
                            entry["tx_hash"] = entry["response_json"].get("tx_hash") or entry["response_json"].get("txHash") or entry["response_json"].get("tx")
                        except Exception:
                            entry["response_json"] = None
                        blockchain_logs.append(entry)

                        if resp.status_code not in (200, 201):
                            logger.warning("Blockchain POST returned %s for IngredientID %s: %s", resp.status_code, ing_id, entry["response_text"])
                    except Exception as e:
                        logger.exception("Blockchain ingredient log failed for IngredientID %s: %s", ing_id, e)
                        blockchain_logs.append({"ingredient_id": ing_id, "error": str(e)})
            
            return {
                "message": "Ingredients restocked from deleted spillage successfully.",
                "affected_ingredients": list(affected_ingredients),
                "blockchain_logs": blockchain_logs
            }
            
    except Exception as e:
        if conn: 
            await conn.rollback()
        logger.error(f"Failed to restock ingredients from deleted spillage. Transaction rolled back. Error: {e}", exc_info=True)
        if isinstance(e, HTTPException): 
            raise e
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, 
            detail=f"An internal error occurred while restocking ingredients from deleted spillage: {str(e)}"
        )
    finally:
        if conn:
            conn.autocommit = True
            await conn.close()