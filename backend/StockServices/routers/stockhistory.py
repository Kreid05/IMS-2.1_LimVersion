from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from typing import List
from datetime import datetime, timedelta
import httpx
from database import get_db_connection
import logging

# configure logging
logger = logging.getLogger(__name__)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="http://localhost:4000/auth/token")
router = APIRouter()

# auth validation
async def validate_token_and_roles(token: str, allowed_roles: List[str]):
    USER_SERVICE_ME_URL = "http://localhost:4000/auth/users/me"
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(USER_SERVICE_ME_URL, headers={"Authorization": f"Bearer {token}"})
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            error_detail = f"Auth service error: {e.response.status_code}"
            try: error_detail += f" - {e.response.json().get('detail', e.response.text)}"
            except: error_detail += f" - {e.response.text}"
            logger.error(error_detail)
            raise HTTPException(status_code=e.response.status_code, detail=error_detail)
        except httpx.RequestError as e:
            logger.error(f"Auth service unavailable: {e}")
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"Auth service unavailable: {e}")

    user_data = response.json()
    user_role = user_data.get("userRole")
    if user_role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access denied. Required role not met. User has role: '{user_role}'"
        )

# get 7-day stock history
@router.get("/")
async def get_7_day_stock_history(token: str = Depends(oauth2_scheme)):
    await validate_token_and_roles(token, ["admin", "manager", "staff"])
    conn = await get_db_connection()
    try:
        async with conn.cursor() as cursor:
            today = datetime.now().date()
            history = []

            for i in range(6, -1, -1):
                day = today - timedelta(days=i)
                day_str = day.strftime("%Y-%m-%d")

                # only non-expired ingredients
                await cursor.execute("""
                    SELECT COALESCE(SUM(ib.Quantity), 0)
                    FROM IngredientBatches ib
                    JOIN Ingredients ing ON ib.IngredientID = ing.IngredientID
                    WHERE CAST(ib.RestockDate AS DATE) <= ?
                    AND ing.ExpirationDate >= ?
                """, day_str, day_str)
                restocked_ing = float((await cursor.fetchone())[0])

                await cursor.execute("""
                    SELECT COALESCE(SUM(wm.Amount), 0)
                    FROM WasteManagement wm
                    JOIN Ingredients ing ON wm.ItemID = ing.IngredientID
                    WHERE wm.ItemType = 'ingredient'
                    AND CAST(wm.WasteDate AS DATE) <= ?
                    AND ing.ExpirationDate >= ?
                """, day_str, day_str)
                wasted_ing = float((await cursor.fetchone())[0])

                total_ing = restocked_ing - wasted_ing

                # materials 
                await cursor.execute("""
                    SELECT COALESCE(SUM(quantity), 0)
                    FROM MaterialBatches
                    WHERE CAST(RestockDate AS DATE) <= ?
                """, day_str)
                restocked_mat = float((await cursor.fetchone())[0])

                await cursor.execute("""
                    SELECT COALESCE(SUM(amount), 0)
                    FROM WasteManagement
                    WHERE ItemType = 'material' AND CAST(WasteDate AS DATE) <= ?
                """, day_str)
                wasted_mat = float((await cursor.fetchone())[0])

                total_mat = restocked_mat - wasted_mat

                # merchandise
                await cursor.execute("""
                    SELECT COALESCE(SUM(quantity), 0)
                    FROM MerchandiseBatches
                    WHERE CAST(RestockDate AS DATE) <= ?
                """, day_str)
                restocked_merch = float((await cursor.fetchone())[0])

                await cursor.execute("""
                    SELECT COALESCE(SUM(amount), 0)
                    FROM WasteManagement
                    WHERE ItemType = 'merchandise' AND CAST(WasteDate AS DATE) <= ?
                """, day_str)
                wasted_merch = float((await cursor.fetchone())[0])

                total_merch = restocked_merch - wasted_merch

                # combine total stock for the day
                total_stock = max(0, total_ing + total_mat + total_merch)

                history.append({
                    "date": day_str,
                    "total_stock": round(total_stock, 2)
                })

            return history
    finally:
        await conn.close()