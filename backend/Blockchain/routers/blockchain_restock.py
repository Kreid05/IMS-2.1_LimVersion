from fastapi import APIRouter, HTTPException, status, Depends
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel
from typing import Optional, Dict, Any
from database import get_db_connection
import hashlib
import json
import httpx
from datetime import datetime
import logging
import os
from dotenv import load_dotenv
from web3 import Web3
from eth_account import Account
import traceback

logger = logging.getLogger(__name__)

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
load_dotenv(os.path.join(BASE_DIR, ".env"))
RPC_URL = os.getenv("RPC_URL")
PRIVATE_KEY = os.getenv("PRIVATE_KEY")
WALLET_ADDRESS = os.getenv("WALLET_ADDRESS")
CHAIN_ID_ENV = os.getenv("CHAIN_ID")

# setup web3
w3: Optional[Web3] = None
account: Optional[Account] = None
chain_id: Optional[int] = None

if RPC_URL:
    w3 = Web3(Web3.HTTPProvider(RPC_URL))
    if not w3.is_connected():
        logger.warning("Warning: Web3 provider not connected to RPC_URL: %s", RPC_URL)

    if PRIVATE_KEY:
        try:
            pk = PRIVATE_KEY if PRIVATE_KEY.startswith("0x") else f"0x{PRIVATE_KEY}"
            account = Account.from_key(pk)
        except Exception as e:
            logger.warning("Warning: Invalid PRIVATE_KEY provided: %s", e)
            account = None

    try:
        chain_id = int(CHAIN_ID_ENV) if CHAIN_ID_ENV else (w3.eth.chain_id if w3 else None)
    except Exception:
        chain_id = None

router = APIRouter()
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="http://localhost:4000/auth/token")

# auth check
async def verify_admin(token: str = Depends(oauth2_scheme)):
    USER_SERVICE_ME_URL = "http://localhost:4000/auth/users/me"
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(USER_SERVICE_ME_URL, headers={"Authorization": f"Bearer {token}"})
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            detail = "Invalid or expired token"
            if e.response.status_code == 401:
                detail = "Authentication failed: Invalid or expired token."
            elif e.response.status_code == 403:
                detail = "Authentication failed: You do not have permission."
            else:
                detail = f"Authentication service error: {e.response.status_code}"
            logger.error(detail)
            raise HTTPException(status_code=e.response.status_code, detail=detail)
        except httpx.RequestError:
            logger.error("Authentication service is unavailable.")
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Authentication service is unavailable.")
    user_data = response.json()
    allowed_roles = ["admin", "manager", "staff", "cashier"]
    if user_data.get('userRole') not in allowed_roles:
        logger.error("Access denied: admin/manager/staff/cashier role required.")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied: admin/manager/staff/cashier role required.")
    return user_data

# models
class RestockBlockRequest(BaseModel):
    action: str
    user_id: Optional[int]
    ItemType: Optional[str]
    BatchID: Optional[int]
    ItemID: Optional[int]
    Quantity: Optional[float]
    Unit: Optional[str]
    BatchDate: Optional[str]
    RestockDate: Optional[str]
    LoggedBy: Optional[str]
    Notes: Optional[str]
    Status: Optional[str]
    deduction_details: Optional[Dict] = None
    old_values: Optional[Dict] = None
    new_values: Optional[Dict] = None

async def compute_block_hash(block_data, prev_hash):
    block_string = json.dumps(block_data, sort_keys=True, default=str) + (prev_hash or "")
    return hashlib.sha256(block_string.encode()).hexdigest()

# datetime normalization
def _normalize_datetime_string(ds: Optional[str]) -> Optional[str]:
    if not ds:
        return None
    try:
        if isinstance(ds, str) and ds.endswith("Z"):
            ds = ds[:-1]
        for sep in ("+", "-"):
            idx = ds.find(sep, 10)
            if idx != -1:
                ds = ds[:idx]
                break
        dt = datetime.fromisoformat(ds)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(ds, fmt)
                return dt.strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                continue
    logger.warning(f"Could not normalize datetime '{ds}' for SQL DATETIME insertion.")
    return ds

# receipt serialization
def receipt_to_serializable(receipt):
    if not receipt:
        return None
    d = dict(receipt)
    for k, v in list(d.items()):
        if isinstance(v, (bytes, bytearray)):
            d[k] = w3.to_hex(v) if w3 else v.hex()
        elif isinstance(v, list):
            new_list = []
            for item in v:
                try:
                    item_d = dict(item)
                except Exception:
                    item_d = {}
                    for f in ["address", "topics", "data", "blockNumber", "transactionHash", "logIndex"]:
                        item_d[f] = getattr(item, f, None)
                for fk, fv in item_d.items():
                    if isinstance(fv, (bytes, bytearray)):
                        item_d[fk] = w3.to_hex(fv) if w3 else fv.hex()
                new_list.append(item_d)
            d[k] = new_list
    return d

# send raw tx helper
async def _send_raw_tx_and_maybe_wait(raw_tx, wait_for_receipt=True):
    try:
        tx_hash = w3.eth.send_raw_transaction(raw_tx)
        tx_hash_hex = tx_hash.hex()
        if wait_for_receipt:
            receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=300)
            return tx_hash_hex, receipt_to_serializable(receipt), None
        else:
            return tx_hash_hex, None, None
    except Exception as e:
        return None, None, str(e)

# send blockhash tx
async def send_blockhash_tx(block_hash: str):
    if not w3 or not account or not WALLET_ADDRESS:
        msg = "Web3, account or WALLET_ADDRESS not configured; skipping on-chain send."
        logger.warning(msg)
        return None, None, 0, msg

    try:
        nonce = w3.eth.get_transaction_count(account.address, "pending")
        data_bytes = block_hash.encode("utf-8")
        base_fee = w3.eth.gas_price
        max_priority_fee = int(base_fee * 0.25)
        max_fee = int(base_fee * 2)

        tx = {
            "chainId": int(chain_id) if chain_id else int(w3.eth.chain_id),
            "nonce": nonce,
            "to": account.address,
            "value": 0,
            "data": w3.to_hex(data_bytes),
            "type": 2,
            "maxFeePerGas": max_fee,
            "maxPriorityFeePerGas": max_priority_fee,
            "gas": 100000
        }

        try:
            est = w3.eth.estimate_gas({"from": account.address, "to": tx["to"], "data": tx["data"], "value": tx["value"]})
            tx["gas"] = max(tx["gas"], int(est * 1.3))
        except Exception as e:
            logger.debug("Gas estimate failed: %s", repr(e))

        signed = account.sign_transaction(tx)
        raw = signed.raw_transaction
        tx_hash_hex, receipt_dict, error = await _send_raw_tx_and_maybe_wait(raw, wait_for_receipt=True)

        if tx_hash_hex:
            tx_status = 1 if receipt_dict and receipt_dict.get("status") == 1 else 0
            print(f"TX Hash: {tx_hash_hex}, Status: {tx_status}")
        else:
            tx_status = 0

        return tx_hash_hex, receipt_dict, tx_status, error

    except Exception as e:
        tb = traceback.format_exc()
        logger.error("send_blockhash_tx error: %s", repr(e))
        return None, None, 0, repr(e)

# log restock block
@router.post("/restock")
async def log_restock_block(
    request_model: RestockBlockRequest,
    admin_user: dict = Depends(verify_admin)
):
    conn = await get_db_connection()
    cursor = await conn.cursor()
    try:
        await cursor.execute("SELECT TOP 1 block_hash FROM Blockchain_Restock_Log ORDER BY block_id DESC")
        row = await cursor.fetchone()
        prev_hash = row[0] if row else None
        batch_date_norm = _normalize_datetime_string(request_model.BatchDate)
        restock_date_norm = _normalize_datetime_string(request_model.RestockDate)

        timestamp = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        block_data = {
            "timestamp": timestamp,
            "action": request_model.action,
            "user_id": request_model.user_id,
            "ItemType": request_model.ItemType,
            "BatchID": request_model.BatchID,
            "ItemID": request_model.ItemID,
            "Quantity": request_model.Quantity,
            "Unit": request_model.Unit,
            "BatchDate": batch_date_norm,
            "RestockDate": restock_date_norm,
            "LoggedBy": request_model.LoggedBy,
            "Notes": request_model.Notes,
            "Status": request_model.Status,
            "deduction_details": request_model.deduction_details,
            "old_values": request_model.old_values,
            "new_values": request_model.new_values
        }
        block_hash = await compute_block_hash(block_data, prev_hash)

        sql = """
        INSERT INTO Blockchain_Restock_Log
        (timestamp, action, user_id, ItemType, BatchID, ItemID, Quantity, Unit, BatchDate, RestockDate, LoggedBy, Notes, Status,
         deduction_details, old_values, new_values, previous_hash, block_hash, tx_status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        await cursor.execute(
            sql,
            (
                block_data["timestamp"],
                block_data["action"],
                block_data["user_id"],
                block_data["ItemType"],
                block_data["BatchID"],
                block_data["ItemID"],
                block_data["Quantity"],
                block_data["Unit"],
                block_data["BatchDate"],
                block_data["RestockDate"],
                block_data["LoggedBy"],
                block_data["Notes"],
                block_data["Status"],
                json.dumps(block_data["deduction_details"], default=str) if block_data["deduction_details"] else None,
                json.dumps(block_data["old_values"], default=str) if block_data["old_values"] else None,
                json.dumps(block_data["new_values"], default=str) if block_data["new_values"] else None,
                prev_hash,
                block_hash,
                0  # pending
            )
        )
        await conn.commit()
        logger.info(f"Blockchain Restock log inserted: {block_data['action']} ItemType={block_data['ItemType']} BatchID={block_data['BatchID']} hash={block_hash}")

        # send on-chain
        tx_hash, receipt, tx_status, error = await send_blockhash_tx(block_hash)
        tx_sent_at = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

        sql_update = """
        UPDATE Blockchain_Restock_Log
        SET tx_hash = ?, tx_status = ?, tx_block_number = ?, tx_receipt = ?, tx_sent_at = ?
        WHERE block_hash = ?
        """

        await cursor.execute(
            sql_update,
            (
                tx_hash,
                tx_status,
                receipt.get("blockNumber") if receipt else None,
                json.dumps(receipt) if receipt else None,
                tx_sent_at,
                block_hash
            )
        )
        await conn.commit()

        return {
            "message": "Restock block logged",
            "block_hash": block_hash,
            "tx_hash": tx_hash,
            "tx_status": tx_status,
            "error": error
        }
    except Exception as e:
        logger.error(f"BLOCKCHAIN RESTOCK ERROR: {repr(e)}")
        try:
            await conn.rollback()
        except Exception:
            pass
        if "Conversion failed when converting date and/or time" in str(e) or "22007" in str(e):
            raise HTTPException(status_code=500, detail="Restock block failed: date value could not be converted to SQL DATETIME. Use ISO or 'YYYY-MM-DD HH:MM:SS'.")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if cursor:
            await cursor.close()
        if conn:
            await conn.close()

# get restock blocks
@router.get("/restock")
async def get_restock_blocks(limit: int = 100):
    conn = await get_db_connection()
    cursor = await conn.cursor()
    try:
        await cursor.execute("""
            SELECT TOP (?) block_id, timestamp, action, user_id, ItemType, BatchID, ItemID, Quantity, Unit, BatchDate, RestockDate, LoggedBy, Notes, Status,
                   deduction_details, old_values, new_values, previous_hash, block_hash, tx_hash, tx_status, tx_block_number, tx_receipt, tx_sent_at
            FROM Blockchain_Restock_Log
            ORDER BY block_id DESC
        """, (limit,))
        rows = await cursor.fetchall()
        logs = []
        for row in rows:
            logs.append({
                "block_id": row[0],
                "timestamp": row[1],
                "action": row[2],
                "user_id": row[3],
                "ItemType": row[4],
                "BatchID": row[5],
                "ItemID": row[6],
                "Quantity": row[7],
                "Unit": row[8],
                "BatchDate": str(row[9]) if row[9] else None,
                "RestockDate": str(row[10]) if row[10] else None,
                "LoggedBy": row[11],
                "Notes": row[12],
                "Status": row[13],
                "deduction_details": json.loads(row[14]) if row[14] else None,
                "old_values": json.loads(row[15]) if row[15] else None,
                "new_values": json.loads(row[16]) if row[16] else None,
                "previous_hash": row[17],
                "block_hash": row[18],
                "tx_hash": row[19] if len(row) > 19 else None,
                "tx_status": row[20] if len(row) > 20 else None,
                "tx_blocknumber": row[21] if len(row) > 21 else None,
                "tx_receipt": json.loads(row[22]) if row[22] else None,
                "tx_sent_at": row[23] if len(row) > 23 else None
            })
        return logs
    except Exception as e:
        logger.error(f"BLOCKCHAIN RESTOCK ERROR: {repr(e)}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if cursor:
            await cursor.close()
        if conn:
            await conn.close()