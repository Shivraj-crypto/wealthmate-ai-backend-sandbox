from asyncio import to_thread
from contextlib import asynccontextmanager

from fastapi import FastAPI, status

from . import account_routes, ai_routes, billing_routes, digest_routes, personal_routes, routes
from .scheduler import start_scheduler, stop_scheduler


@asynccontextmanager
async def lifespan(app: FastAPI):
    handle = start_scheduler()
    try:
        yield
    finally:
        await to_thread(stop_scheduler, handle)


app = FastAPI(lifespan=lifespan)


@app.get("/healthy", status_code=status.HTTP_200_OK)
def health_check():
    return {"status": "Healthy"}


app.include_router(routes.router)
app.include_router(account_routes.router)
app.include_router(ai_routes.router)
app.include_router(personal_routes.router)
app.include_router(billing_routes.router)
app.include_router(digest_routes.router)
