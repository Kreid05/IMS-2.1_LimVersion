from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

# routers
from routers import blockchain_producttype
from routers import blockchain_products
from routers import blockchain_addons
from routers import blockchain_recipes
from routers import blockchain_ingredients
from routers import blockchain_materials
from routers import blockchain_merchandise
from routers import blockchain_waste
from routers import blockchain_restock

app = FastAPI(title="Blockchain Microservice")

# validation error handler
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc):
    print("VALIDATION ERROR:", exc.errors())
    return JSONResponse(
        status_code=422,
        content={"detail": exc.errors()},
    )

# include routers
app.include_router(blockchain_producttype.router, prefix='/blockchain', tags=['blockchain_producttype'])
app.include_router(blockchain_products.router, prefix='/blockchain', tags=['blockchain_products'])
app.include_router(blockchain_addons.router, prefix='/blockchain', tags=['blockchain_addons'])
app.include_router(blockchain_recipes.router, prefix='/blockchain', tags=['blockchain_recipes'])
app.include_router(blockchain_ingredients.router, prefix='/blockchain', tags=['blockchain_ingredients'])
app.include_router(blockchain_materials.router, prefix='/blockchain', tags=['blockchain_materials'])
app.include_router(blockchain_merchandise.router, prefix='/blockchain', tags=['blockchain_merchandise'])
app.include_router(blockchain_waste.router, prefix='/blockchain', tags=['blockchain_waste'])
app.include_router(blockchain_restock.router, prefix='/blockchain', tags=['blockchain_restock'])

# CORS setup to allow frontend and backend on ports
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:4000", # ums backend
        "http://localhost:4000",
        "http://localhost:4002", # ums frontend

        "http://localhost:3000",  # ims frontend
        "http://127.0.0.1:8001",  # ims products microservice
        "http://localhost:8001", 
        "http://127.0.0.1:8002",  # ims stock microservice
        "http://localhost:8002",  
        "http://127.0.0.1:8003",  # ims restock microservice
        "http://localhost:8003", 
        "http://127.0.0.1:8004",  # ims recipe microservice
        "http://localhost:8004", 
        "http://127.0.0.1:8005",  # ims waste microservice
        "http://localhost:8005", 

        
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# run app
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", port=8006, host="127.0.0.1", reload=True)
