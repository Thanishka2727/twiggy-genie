from fastapi import FastAPI

from database import check_db_connection

app = FastAPI(title="Twiggy Genie API")


@app.get("/health")
def health_check():
    """Health check endpoint reporting API and database status."""
    return {
        "status": "ok",
        "database": check_db_connection(),
    }
