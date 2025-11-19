from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel
from typing import List
from datetime import datetime
from database import get_db_connection
import httpx
import logging

logger = logging.getLogger(__name__)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="http://localhost:4000/auth/token")
router = APIRouter()

# get current user
async def get_current_user_id(token: str):
    USER_SERVICE_ME_URL = "http://localhost:4000/auth/users/me"
    async with httpx.AsyncClient() as client:
        response = await client.get(USER_SERVICE_ME_URL, headers={"Authorization": f"Bearer {token}"})
        response.raise_for_status()
    user_data = response.json()
    return user_data.get("userId") or user_data.get("id")

# models
class NotificationOut(BaseModel):
    notification_id: int
    type: str
    entity_id: int
    name: str
    message: str
    created_at: str
    is_read: bool
    remaining: str | None = None 

# format date time
def format_datetime(dt):
    if isinstance(dt, datetime):
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    return str(dt)

def format_relative_time(dt):
    if isinstance(dt, str):
        try:
            dt = datetime.strptime(dt, "%Y-%m-%d %H:%M:%S")
        except:
            try:
                dt = datetime.strptime(dt, "%Y-%m-%d")
            except:
                return "Unknown"
    now = datetime.utcnow()
    diff = now - dt
    minutes = int(diff.total_seconds() // 60)
    if minutes < 1:
        return "Just now"
    if minutes == 1:
        return "1 minute ago"
    if minutes < 60:
        return f"{minutes} minutes ago"
    hours = minutes // 60
    if hours == 1:
        return "1 hour ago"
    if hours < 24:
        return f"{hours} hours ago"
    days = hours // 24
    if days == 1:
        return "1 day ago"
    return f"{days} days ago"

# create notification
async def create_low_stock_notification(conn, user_id: int, type_: str, entity_id: int, message: str, current_status=None):
    async with conn.cursor() as cursor:
        # check for existing unread notif
        await cursor.execute("""
            SELECT TOP 1 IsRead, Message
            FROM Notifications
            WHERE Type = ? AND EntityID = ? AND UserID = ? AND IsRead = 0
            ORDER BY CreatedAt DESC
        """, type_, entity_id, user_id)
        row = await cursor.fetchone()

        if row:
            is_read, last_message = row
            # if the previous unread notification is for the same status that didn't change, skip
            if message == last_message:
                return  
        # otherwise, create notif
        await cursor.execute(
            "INSERT INTO Notifications (Type, EntityID, Message, UserID) VALUES (?, ?, ?, ?)",
            type_, entity_id, message, user_id
        )
        await conn.commit()

# inventory check function
async def check_and_notify_low_stock(conn, user_id: int):
    async with conn.cursor() as cursor:
        # ingredients
        await cursor.execute("""
            SELECT IngredientID, IngredientName FROM Ingredients
            WHERE Status = 'Low Stock' AND ExpirationDate > GETDATE()
        """)
        for ing_id, name in await cursor.fetchall():
            await create_low_stock_notification(conn, user_id, 'Ingredient', ing_id, f"{name} is low on stock. Please restock soon.")

        # materials
        await cursor.execute("""
            SELECT MaterialID, MaterialName FROM Materials
            WHERE Status = 'Low Stock'
        """)
        for mat_id, name in await cursor.fetchall():
            await create_low_stock_notification(conn, user_id, 'Supplies', mat_id, f"{name} is low on stock. Please restock soon.")

        # merchandise
        await cursor.execute("""
            SELECT MerchandiseID, MerchandiseName FROM Merchandise
            WHERE Status = 'Low Stock'
        """)
        for merch_id, name in await cursor.fetchall():
            await create_low_stock_notification(conn, user_id, 'Merchandise', merch_id, f"{name} is low on stock. Please restock soon.")

# check low stock after waste deduction
@router.post("/check-low-stock-after-waste")
async def check_low_stock_after_waste(token: str = Depends(oauth2_scheme)):
    user_id = await get_current_user_id(token)
    conn = await get_db_connection()
    try:
        await check_and_notify_low_stock(conn, user_id)
        return {"message": "Checked and notified low stock after waste deduction."}
    finally:
        await conn.close()

# get notifications
@router.get("/", response_model=List[NotificationOut])
async def get_notifications(unread_only: bool=False, token: str = Depends(oauth2_scheme)):
    user_id = await get_current_user_id(token)
    conn = await get_db_connection()
    notifs = []
    try:
        async with conn.cursor() as cursor:
            sql = """
                SELECT n.NotificationID, n.Type, n.EntityID, n.Message, n.CreatedAt, n.IsRead,
                    CASE WHEN n.Type = 'Ingredient' THEN i.IngredientName
                         WHEN n.Type = 'Supplies' THEN m.MaterialName
                         WHEN n.Type = 'Merchandise' THEN merch.MerchandiseName
                         ELSE 'Deleted Item' END as Name,
                    CASE WHEN n.Type = 'Ingredient' THEN i.Amount
                         WHEN n.Type = 'Supplies' THEN m.MaterialQuantity
                         WHEN n.Type = 'Merchandise' THEN merch.MerchandiseQuantity
                         ELSE NULL END as Remaining,
                    CASE WHEN n.Type = 'Ingredient' THEN i.Measurement
                         WHEN n.Type = 'Supplies' THEN m.MaterialMeasurement
                         WHEN n.Type = 'Merchandise' THEN 'pcs'
                         ELSE '' END as Unit
                FROM Notifications n
                LEFT JOIN Ingredients i ON n.Type = 'Ingredient' AND n.EntityID = i.IngredientID
                LEFT JOIN Materials m ON n.Type = 'Supplies' AND n.EntityID = m.MaterialID
                LEFT JOIN Merchandise merch ON n.Type = 'Merchandise' AND n.EntityID = merch.MerchandiseID
                WHERE n.UserID = ?
            """
            if unread_only:
                sql += " AND n.IsRead = 0"
            sql += " ORDER BY n.CreatedAt DESC"
            await cursor.execute(sql, user_id)
            for row in await cursor.fetchall():
                notif_id, typ, entity_id, msg, created, is_read, name, remaining, unit = row
                remaining_str = None
                
                # handle deleted items
                name = name or "Deleted Item"
                
                if remaining is not None and unit:
                    try:
                        remaining_val = float(remaining)
                        if remaining_val.is_integer():
                            remaining_str = f"{int(remaining_val)} {unit}"
                        else:
                            remaining_str = f"{remaining_val:.2f} {unit}"
                    except:
                        remaining_str = f"{remaining} {unit}"
                
                notifs.append({
                    "notification_id": notif_id,
                    "type": typ,
                    "entity_id": entity_id,
                    "name": name,  
                    "message": msg,
                    "created_at": format_datetime(created),
                    "is_read": bool(is_read),
                    "remaining": remaining_str
                })
        return notifs
    finally:
        await conn.close()

# get unread notification count
@router.get("/count")
async def get_notification_count(token: str = Depends(oauth2_scheme)):
    user_id = await get_current_user_id(token)
    conn = await get_db_connection()
    try:
        async with conn.cursor() as cursor:
            await cursor.execute("SELECT COUNT(*) FROM Notifications WHERE UserID = ? AND IsRead = 0", user_id)
            row = await cursor.fetchone()
            return {"count": row[0] if row else 0}
    finally:
        await conn.close()

# mark all as read
@router.post("/mark-all-read")
async def mark_all_notifications_as_read(token: str = Depends(oauth2_scheme)):
    user_id = await get_current_user_id(token)
    conn = await get_db_connection()
    try:
        async with conn.cursor() as cursor:
            await cursor.execute("UPDATE Notifications SET IsRead = 1 WHERE UserID = ? AND IsRead = 0", user_id)
            await conn.commit()
        return {"message": "All notifications marked as read."}
    finally:
        await conn.close()